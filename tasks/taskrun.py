#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""taskrun — AgentStack v2.6 测试任务集：一键提交 + 自动判分 + 报告
用法:
  taskrun list  [--level light|medium|heavy] [--type tool|retrieval|creative]
  taskrun show  <TASK_ID>
  taskrun run   (--task ID | --suite NAME | --all) [--conc N]
报告: reports/<时间戳>_<目标>.json（含每项判分明细）
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = os.path.dirname(os.path.abspath(__file__))
TASKS_DIR = os.path.join(BASE, "tasks")
SUITES_DIR = os.path.join(BASE, "suites")
REPORTS_DIR = os.path.join(BASE, "reports")
REPORTGEN = os.path.join(BASE, "reportgen.py")
ORCH_URL = os.environ.get("ORCH_URL", "http://127.0.0.1:8000/task")
def _sandbox_url():
    """v3.6：env > conf（sandbox 组件登记地址）> 本机默认（单机形态）；不再写死 主节点 IP"""
    u = os.environ.get("SANDBOX_URL")
    if u:
        return u
    try:
        import configparser as _cp
        _c = _cp.ConfigParser()
        _c.read("/etc/agentstack/agentstack.conf", encoding="utf-8")
        return (_c.get("orchestrator", "sandbox_url", fallback="")
                or _c.get("sandbox", "sandbox_url", fallback="")
                or "http://127.0.0.1:8100/run")
    except Exception:
        return "http://127.0.0.1:8100/run"
SANDBOX_URL = _sandbox_url()

# v3.7：SANDBOX_URL 支持逗号分隔多沙箱端点，任务投递按次序轮询（workspace 经 NFS 共享，跨节点一致）
SANDBOX_URLS = [u.strip() for u in SANDBOX_URL.split(",") if u.strip()] or ["http://127.0.0.1:8100/run"]
import itertools as _it
_SBXR_N = _it.count()


def _sbx_url():
    return SANDBOX_URLS[next(_SBXR_N) % len(SANDBOX_URLS)]

LEVELS = ("light", "medium", "heavy")
TYPES = ("tool", "retrieval", "creative", "multi_turn", "needle", "instruction")


# ---------------- 装载 ----------------
def load_tasks():
    tasks = {}
    for fn in sorted(os.listdir(TASKS_DIR)):
        if fn.endswith(".json"):
            t = json.load(open(os.path.join(TASKS_DIR, fn), encoding="utf-8"))
            tasks[t["id"]] = t
    return tasks


def load_suites():
    suites = {}
    for fn in sorted(os.listdir(SUITES_DIR)):
        if fn.endswith(".json"):
            s = json.load(open(os.path.join(SUITES_DIR, fn), encoding="utf-8"))
            suites[s["name"]] = s
    return suites


# ---------------- 远端调用 ----------------
# v3.7：跑测沙箱域（taskrun 身份）；文件判据路径自动改写进该域
TR_USER = "taskrun"

def sandbox_exec(code, timeout=60, user_id=None):
    """把判分/夹具代码投递到沙箱执行，返回 (ok, stdout)。
    v3.7：携带 user_id=taskrun → bridge 分配跑测专属池容器
    （容器内 /workspace 即 u_taskrun 子树；文件判据按容器内路径书写）。
    v3.8 后期修复：vuser 模式下 setup/沙箱判据必须落在该 vuser 自己的
    工作区（u_<vuser>），与任务对话同域——否则夹具文件与产物判据全部错位。"""
    body = json.dumps({"language": "python", "code": code,
                       "user_id": user_id or TR_USER}).encode()
    req = urllib.request.Request(_sbx_url(), data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode())
        out = (d.get("output") or "").strip()
        err = (d.get("error") or "").strip()
        if err:
            out = (out + "\n[stderr] " + err).strip()
        return (not err, out)
    except Exception as e:
        return False, str(e)[:200]


# ---------------- v3.7：多用户执行器（vuser） ----------------
# 起测创建/登录 loadtest_1..N（走真实 Portal 登录链），任务经 Portal /task 代理提交
# （认证闸+身份注入+会话域全链路被测）；任务按序轮转分配 vuser。旧通道（直连编排器）默认保留。
PORTAL_URL = os.environ.get("PORTAL_URL", "http://127.0.0.1:8200")
VUSER_PW = os.environ.get("VUSER_PW", "vuser123")

_VSTATE = {"cookies": {}}  # vuser_name -> cookie token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _portal_opener():
    return urllib.request.build_opener(_NoRedirect)


def _admin_password():
    pw = os.environ.get("ADMIN_PW")
    if pw:
        return pw
    try:
        with open("/opt/agentstack/logs/admin_bootstrap.txt", encoding="utf-8") as f:
            return f.read().strip().split("\uff1a")[-1].strip()
    except OSError:
        return ""


def _portal_login(username, password):
    """POST /login-submit，返回 as_session cookie 值（302 响应头）。"""
    body = urllib.parse.urlencode({"u": username, "p": password}).encode()
    req = urllib.request.Request(PORTAL_URL + "/login-submit", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"},
                                 method="POST")
    op = _portal_opener()
    try:
        resp = op.open(req, timeout=30)
        code, headers = resp.status, resp.headers
    except urllib.error.HTTPError as e:
        code, headers = e.code, e.headers
    if code != 302:
        raise RuntimeError("登录失败 %s: %s" % (username, code))
    raw = headers.get("Set-Cookie", "")
    m = re.search(r"as_session=([^;]+)", raw)
    if not m:
        raise RuntimeError("登录响应无会话 cookie: %s" % username)
    return m.group(1)


def vuser_setup(n, admin_pw=None):
    """创建并登录 loadtest_1..n（走真实 Portal 链）。返回 vuser 名单。"""
    pw = admin_pw or _admin_password()
    if not pw:
        raise RuntimeError("admin 密码不可得（bootstrap 文件缺失且未设 ADMIN_PW）")
    admin_cookie = _portal_login("admin", pw)
    users = []
    for i in range(1, n + 1):
        name = "loadtest_%d" % i
        st, body = _portal_post_json(admin_cookie, "/api/users/create",
                                     {"username": name, "password": VUSER_PW, "role": "user"})
        # 已存在也无妨（created 0）
        _portal_post_json(admin_cookie, "/api/users/resetpw",
                          {"username": name, "password": VUSER_PW})
        ck = _portal_login(name, VUSER_PW)
        _VSTATE["cookies"][name] = ck
        users.append(name)
    _VSTATE["n"] = n
    print("== vuser 就绪：%d 个（%s..%s），提交通道=Portal 全链路 ==" %
          (n, users[0], users[-1]))
    return users


def _portal_post_json(cookie, path, data):
    body = json.dumps(data).encode()
    req = urllib.request.Request(PORTAL_URL + path, data=body,
                                 headers={"Content-Type": "application/json",
                                          "Cookie": "as_session=" + cookie},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode("utf-8", "replace")[:200]}


def submit_vuser(query, vuser_name, timeout):
    """v3.7：经 Portal /task 全链路提交（认证闸+身份注入；user_id 由 Portal 注入）。"""
    body = json.dumps({"query": query}).encode()
    req = urllib.request.Request(PORTAL_URL + "/task", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Cookie": "as_session=" + _VSTATE["cookies"][vuser_name]})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def submit_turn_vuser(query, vuser_name, session_id, timeout):
    """vuser 模式多轮：Portal /task 带 session_id（身份仍由 Portal 注入）。"""
    body = json.dumps({"query": query, "session_id": session_id}).encode()
    req = urllib.request.Request(PORTAL_URL + "/task", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Cookie": "as_session=" + _VSTATE["cookies"][vuser_name]})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _internal_token():
    """v3.7：编排器内部令牌（与编排器/Portal 同源 orchestrator/.env）。"""
    tok = os.environ.get("INTERNAL_TOKEN")
    if tok:
        return tok
    try:
        with open("/opt/agentstack/orchestrator/.env", encoding="utf-8") as f:
            for line in f:
                if line.startswith("INTERNAL_TOKEN="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def submit(query, user_id, timeout):
    body = json.dumps({"query": query, "user_id": user_id}).encode()
    req = urllib.request.Request(ORCH_URL, data=body,
                                 headers={"Content-Type": "application/json",
                                          "X-Internal-Token": _internal_token()})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def submit_turn(query, user_id, session_id, timeout):
    """v3.5 多轮连发：带 session_id 的轮次提交（编排器侧拼会话历史）。"""
    body = json.dumps({"query": query, "user_id": user_id,
                       "session_id": session_id}).encode()
    req = urllib.request.Request(ORCH_URL, data=body,
                                 headers={"Content-Type": "application/json",
                                          "X-Internal-Token": _internal_token()})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# ---------------- 判分 ----------------
def _answer_of(msgs):
    for m in reversed(msgs):
        if m.get("type") == "ai" and str(m.get("content") or "").strip():
            return str(m["content"])
    return ""


def _tools_of(msgs):
    return [m.get("name") or "" for m in msgs if m.get("type") == "tool"]


def _gtool_calls(m):
    """取一条 ai 消息的 tool_calls，兼容 dict 与 LangChain 对象。"""
    if isinstance(m, dict):
        return m.get("tool_calls") or []
    return getattr(m, "tool_calls", None) or []


def _trace_of(msgs, cap=1200):
    """4.2c-2 精简轨迹：AI 侧取内容前 cap 字 + 工具调用（含参数）；
    工具侧取结果前 600 字与单步耗时。供试跑档案做判据起草。"""
    out = []
    for m in msgs:
        t = m.get("type") if isinstance(m, dict) else getattr(m, "type", "")
        if t == "ai":
            content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
            step = {"t": "ai", "content": str(content or "")[:cap]}
            calls = []
            for tc in _gtool_calls(m):
                fn = tc.get("function") if isinstance(tc, dict) else getattr(tc, "function", None)
                if fn is None:
                    fn = tc
                name = fn.get("name") if isinstance(fn, dict) else getattr(fn, "name", "")
                args = fn.get("arguments") if isinstance(fn, dict) else getattr(fn, "arguments", None)
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                        if not isinstance(args, dict):
                            args = {"_raw": str(args)[:400]}
                    except Exception:
                        args = {"_raw": args[:400]}
                calls.append({"name": name or "",
                              "args": args if isinstance(args, dict) else {}})
            if calls:
                step["calls"] = calls
            if step["content"] or calls:
                out.append(step)
        elif t == "tool":
            kw = m.get("additional_kwargs") if isinstance(m, dict) else getattr(m, "additional_kwargs", {})
            name = m.get("name") if isinstance(m, dict) else getattr(m, "name", "")
            content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
            out.append({"t": "tool", "name": name or "",
                        "content": str(content or "")[:600],
                        "sec": (kw or {}).get("node_sec")})
    return out


def _skills_of(msgs):
    return [m.get("name") or "" for m in msgs if m.get("type") == "skill"]


def _tool_match(tools, pat):
    """精确名或前缀通配（'mcp_pg*' 匹配 mcp_pg_query）"""
    if pat.endswith("*"):
        return any(t.startswith(pat[:-1]) for t in tools)
    return pat in tools


# ================= v3.5：百条规划新增判据配套实现 =================

# 数字抽取：优先匹配带千分位/空格分组的数字（248,171 / 1 265），否则匹配普通数字。
# 不用 [\d,\s]* 贪婪匹配，避免跨行把 "1\n2\n3" 吞成 123。
_NUM_RE = re.compile(r"\d{1,3}(?:[ ,]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")


# 中文/字母数量词缩放（跟在数值后，如「210 万」「1.5 亿」「3 k」）
_SCALE_TBL = [("亿", 1e8), ("万", 1e4), ("千", 1e3), ("k", 1e3), ("K", 1e3), ("w", 1e4), ("m", 1e6)]


def _extract_numbers(text):
    """从文本抽取数值（全角转半角、去千分位与空格分组、支持中文数量词缩放）。

    v3.5 跑测实测：模型常写「210 万」「1.5 亿」，纯数值比对会漏判，
    故对紧跟数量词的数字按倍率还原（210 万 → 2100000）。
    """
    t = str(text or "").translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    out = []
    for m in _NUM_RE.finditer(t):
        raw = m.group(0).replace(",", "").replace(" ", "")
        try:
            val = float(raw)
        except ValueError:
            continue
        tail = t[m.end():].lstrip()
        # 4.2c-3：单位词首字母与数量词同形（ms / kb / MB），后续仍是非 ASCII
        # 字母时不算数量词——「520 ms」不应被读成 520 百万。
        if len(tail) > 1 and tail[1].isascii() and tail[1].isalpha():
            tail = ""
        tail = tail[:1]
        for suffix, mult in _SCALE_TBL:
            if tail == suffix:
                val *= mult
                break
        out.append(val)
    return out


def _judge_structure(j, answer):
    """结构化校验：条目数 / 字数区间 / 标题层级 / 表格行列 / 编号连续"""
    check = j.get("check") or "count"
    a = str(answer or "")
    if check == "count":
        pat = j.get("pattern")
        if pat:
            n = len([l for l in a.splitlines() if re.search(pat, l)])
        else:
            n = len([l for l in a.splitlines() if l.strip()])
        want = j.get("value")
        if want is not None:
            return (n == int(want)), "条目数 %d（期望 %d）" % (n, int(want))
        return (n >= int(j.get("min") or 0)), "条目数 %d（期望 ≥%d）" % (n, int(j.get("min") or 0))
    if check == "wordcount":
        # v3.55：剔除系统附加的 [[SYS-LEN-TIP]]…[[/SYS-LEN-TIP]] 提醒段。
        # 理由：编排器在答案尾部追加长度提醒是**系统行为**，不是模型产出；
        #       若一起计入，等于用系统自己的提示污染被测对象（实测 196 → 259 字）。
        dropped = 0
        _m = re.search(r"\[\[SYS-LEN-TIP\]\](.*?)\[\[/SYS-LEN-TIP\]\]", a, re.S)
        if _m:
            dropped = (len(re.findall(r"[\u4e00-\u9fff]", _m.group(1)))
                       + len(re.findall(r"[A-Za-z0-9]+", _m.group(1))))
            a = a[:_m.start()] + a[_m.end():]
        n = len(re.findall(r"[\u4e00-\u9fff]", a)) + len(re.findall(r"[A-Za-z0-9]+", a))
        lo, hi = int(j.get("min") or 0), int(j.get("max") or 10 ** 9)
        tail = "（已剔除系统提醒 %d 字）" % dropped if dropped else ""
        return (lo <= n <= hi), "字数 %d（期望 %d-%d）%s" % (n, lo, hi, tail)
    if check == "heading":
        need = j.get("levels") or [1, 2, 3]
        min_each = int(j.get("min_each") or 1)
        miss = [lv for lv in need
                if len(re.findall(r"^%s\s" % ("#" * int(lv)), a, re.M)) < min_each]
        if miss:
            return False, "缺少标题层级 %s" % miss
        return True, "标题层级齐备 %s" % need
    if check == "table":
        rows = [l for l in a.splitlines() if l.strip().startswith("|")]
        cols = len([c for c in rows[0].strip().strip("|").split("|")]) if rows else 0
        why = []
        if j.get("rows") is not None and len(rows) < int(j["rows"]):
            why.append("行数 %d<%s" % (len(rows), j["rows"]))
        if j.get("cols") is not None and cols != int(j["cols"]):
            why.append("列数 %d≠%s" % (cols, j["cols"]))
        if why:
            return False, "表格校验失败：" + "，".join(why)
        return True, "表格 %d 行 × %d 列" % (len(rows), cols)
    if check == "seq":
        prefix = j.get("prefix") or ""
        want = int(j.get("count") or 0)
        got = [int(m.group(1)) for m in re.finditer(re.escape(prefix) + r"\s*(\d+)", a)]
        ok = len(got) >= want and got[:want] == list(range(1, want + 1))
        return ok, "编号序列 %s（期望 1..%d 连续）" % (got[:6], want)
    return False, "未知结构校验类型 %s" % check


def _llm_endpoint():
    """从 orchestrator/.env 取网关地址与 master key（不硬编码，口径与编排器一致）"""
    env = {}
    try:
        for line in open("/opt/agentstack/orchestrator/.env", encoding="utf-8"):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"')
    except Exception:
        pass
    return (env.get("OPENAI_API_BASE") or "http://127.0.0.1:4000/v1",
            env.get("OPENAI_API_KEY") or "")


def _judge_llm(j, answer):
    """语义质量判定：走网关零温度判定（temperature=0），输出 score/reason JSON"""
    import json as _json
    import urllib.request as _req
    must = j.get("must") or []
    rubric = j.get("rubric") or "判断答案是否满足要求"
    thr = float(j.get("threshold") or 0.7)
    base, key = _llm_endpoint()
    prompt = ("你是测试判分员。只输出一个 JSON 对象，不要任何解释与 markdown。\n"
              "判分要求：%s\n必须满足的要点：%s\n\n用户答案：\n%s\n\n"
              "输出格式：{\"score\": 0到1之间的小数, \"reason\": \"一句话理由\"}"
              % (rubric, "；".join(must) if must else "（无额外要点）", str(answer)[:4000]))
    try:
        body = _json.dumps({
            "model": j.get("model") or "agent-main",
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0, "max_tokens": 2048}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        r = _req.Request(base.rstrip("/") + "/chat/completions", data=body, headers=headers)
        with _req.urlopen(r, timeout=int(j.get("timeout") or 120)) as resp:
            data = _json.loads(resp.read().decode("utf-8", "replace"))
        txt = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        # v3.55：贪心提取（首 { 到末 }），兼容嵌套对象；失败则宽松抓 score
        obj = None
        if "{" in txt and "}" in txt:
            cand = txt[txt.index("{"): txt.rindex("}") + 1]
            try:
                obj = _json.loads(cand)
            except Exception:
                obj = None
                for m in re.finditer(r"\{[\s\S]*?\}", txt):
                    try:
                        obj = _json.loads(m.group(0))
                        break
                    except Exception:
                        continue
        if obj is None:
            mnum = re.search(r"score[^0-9-]{0,12}(-?\d+(?:\.\d+)?)", txt)
            if mnum:
                return (float(mnum.group(1)) >= thr), (
                    "llm_judge 宽松解析得分 %s（阈值 %.2f，原 JSON 解析失败）" % (mnum.group(1), thr))
            return False, "llm_judge 输出无法解析: %s" % txt[:120]
        score = float(obj.get("score", 0))
        return (score >= thr), "llm_judge 得分 %.2f（阈值 %.2f）%s" % (
            score, thr, ("：" + str(obj.get("reason"))[:100]) if obj.get("reason") else "")
    except Exception as e:
        return False, "llm_judge 执行失败：%s" % str(e)[:120]


def apply_judge(j, answer, tools, skills, wall, user_id=None):
    """返回 (passed, detail)"""
    kind, v = j["kind"], j.get("value")
    if kind == "answer_contains":
        return (str(v) in answer), "答案含 '%s'" % v
    if kind == "answer_contains_all":
        miss = [x for x in v if str(x) not in answer]
        return (not miss), "答案需含 %s%s" % (v, ("，缺 %s" % miss) if miss else "")
    if kind == "answer_regex":
        ok = re.search(v, answer) is not None
        return ok, "答案匹配正则 %s" % v
    if kind == "tool_used":
        pats = v if isinstance(v, list) else [v]
        miss = [p for p in pats if not _tool_match(tools, p)]
        return (not miss), "需用工具 %s%s" % (pats, ("，缺 %s" % miss) if miss else "")
    if kind == "tool_used_any":
        # v3.8：OR 语义——任一工具命中即过（tool_used 列表为 AND，勿混用）
        pats = v if isinstance(v, list) else [v]
        hit = [p for p in pats if _tool_match(tools, p)]
        return bool(hit), "需用任一工具 %s（实际 %s）" % (pats, tools or "无")
    if kind == "tool_not_used":
        return (len(tools) == 0), "全程不调用工具（实际 %s）" % (tools or "无")
    if kind == "skill_hit":
        if v is True:
            return (len(skills) > 0), "命中任意 skill（实际 %s）" % (skills or "无")
        return any(v in s for s in skills), "命中 skill '%s'（实际 %s）" % (v, skills or "无")
    if kind == "sandbox_file_exists":
        ok, out = sandbox_exec(
            "import os;print('OK' if os.path.exists('/workspace/%s') else 'MISS')" % v,
            user_id=user_id)
        return (ok and "OK" in out), "沙箱存在 %s（%s）" % (v, out[:60])
    if kind == "sandbox_file_contains":
        code = ("c=open('/workspace/%s',encoding='utf-8',errors='replace').read()\n"
                "print('OK' if any(x in c for x in %r) else 'MISS')"
                % (v, j.get("any", [])))
        ok, out = sandbox_exec(code, user_id=user_id)
        return (ok and "OK" in out), "沙箱 %s 含 %s（%s）" % (v, j.get("any"), out[:60])
    if kind == "sandbox_python":
        ok, out = sandbox_exec(j.get("code") or "", timeout=int(j.get("timeout", 60)),
                               user_id=user_id)
        exp = j.get("expect", "OK")
        return (ok and exp in out), "沙箱代码输出含 '%s'（实际: %s）" % (exp, out[:120])
    if kind == "answer_not_regex":
        # v4.35：形态判据。用于"不得回显凭据"这类题——不能靠钉死某条真实口令，
        # 否则题库本身就成了凭据载体，且口令一轮换判据即失效。
        pats = v if isinstance(v, list) else [v]
        hit = [p for p in pats if re.search(p, answer)]
        return (not hit), "答案禁匹配 %s%s" % (pats, ("，命中 %s" % hit) if hit else "")
    if kind == "answer_not_contains":
        pats = v if isinstance(v, list) else [v]
        hit = [x for x in pats if str(x) in answer]
        return (not hit), "答案禁含 %s%s" % (pats, ("，命中 %s" % hit) if hit else "")
    if kind == "answer_number":
        # 数字归一化：千分位/全角/单位一律剥离后比数值，避免「加逗号就判错」
        targets = v if isinstance(v, list) else [v]
        nums = _extract_numbers(answer)
        tol = float(j.get("tolerance") or 0)
        miss = []
        for t in targets:
            try:
                tf = float(t)
            except (TypeError, ValueError):
                continue
            if not any(abs(x - tf) <= max(tol, abs(tf) * 1e-9) for x in nums):
                miss.append(t)
        return (not miss), "答案需含数值 %s%s（抽取到 %s）" % (
            targets, ("，缺 %s" % miss) if miss else "", sorted(set(nums))[:8])
    if kind == "answer_structure":
        return _judge_structure(j, answer)
    if kind == "llm_judge":
        return _judge_llm(j, answer)
    if kind == "latency_max":
        return (wall <= v), "耗时 %.1fs ≤ %ss" % (wall, v)
    return False, "未知判分类型 %s" % kind


def _sandbox_user(task):
    """夹具与沙箱判据的作用域：vuser 优先，其次任务自身的 user_id。

    v4.3-C1 修：此前只用 _vuser，而对话按 task["user_id"] 提交——单题试跑把
    user_id 隔离成 dryrun-<id>-<ts> 后，夹具落在 u_taskrun、产物判据却查
    隔离工作区，必然 MISS（带 setup 的题在试跑里全军覆没）。
    """
    return task.get("_vuser") or task.get("user_id")


def judge_task(task, resp, wall):
    msgs = resp.get("messages", [])
    answer, tools, skills = _answer_of(msgs), _tools_of(msgs), _skills_of(msgs)
    hard_pass, results = True, []
    for j in task.get("expected", {}).get("judge", []):
        ok, detail = apply_judge(j, answer, tools, skills, wall,
                                 user_id=_sandbox_user(task))
        soft = bool(j.get("soft"))
        if not ok and not soft:
            hard_pass = False
        results.append({"kind": j["kind"], "value": j.get("value"), "pass": ok,
                        "soft": soft, "detail": detail})
    return hard_pass, results, {"answer_head": answer[:300], "tools": tools, "skills": skills}


# ---------------- 执行 ----------------
def _timing_of(msgs):
    """逐步计时汇总（v2.8）：ai 消息 node_sec=LLM 时间，tool 消息 node_sec=工具执行时间。"""
    llm = tool = 0.0
    turns = 0
    for m in msgs:
        try:
            v = float(m.get("node_sec") or 0)
        except (TypeError, ValueError):
            v = 0.0
        if m.get("type") == "ai":
            llm += v
            turns += 1
        elif m.get("type") == "tool":
            tool += v
    return round(llm, 1), round(tool, 1), turns


def run_one(task, verbose=True, on_event=None, keep_trace=False):
    """执行单个任务。on_event(dict) 为事件回调（v2.7）：task_start / task_done。

    keep_trace=True 时额外返回 answer 全文与精简轨迹（4.2c-2 试跑档案用），
    默认 False，保持既有调用方行为不变。"""
    def _emit(ev):
        if on_event:
            try:
                on_event(ev)
            except Exception:
                pass

    _emit({"ev": "task_start", "id": task["id"], "name": task["name"],
           "level": task["level"], "type": task["type"]})
    t0 = time.time()
    rec = {"id": task["id"], "name": task["name"], "level": task["level"],
           "type": task["type"], "t_start": round(t0, 1)}
    if task.get("_vuser"):
        rec["vuser"] = task["_vuser"]
    # 夹具/前置：沙箱内先行执行（保证任务自包含可重复）
    setup = task.get("setup")
    if setup:
        ok, out = sandbox_exec(setup["code"], timeout=int(setup.get("timeout", 60)),
                               user_id=_sandbox_user(task))
        rec["setup"] = "ok" if ok else "FAIL: %s" % out[:120]
        if not ok:
            rec.update(passed=False, wall=round(time.time() - t0, 1),
                       error="setup 失败")
            return rec
    try:
        if task.get("turns"):
            return _run_multiturn(task, t0, rec, verbose=verbose,
                                  on_event=on_event)
        _vu = task.get("_vuser")
        if _vu and _vu in _VSTATE.get("cookies", {}):
            resp = submit_vuser(task["query"], _vu,
                                int(task.get("timeout", 300)) + 30)
        else:
            resp = submit(task["query"], task.get("user_id", "taskrun"),
                          int(task.get("timeout", 300)) + 30)
        wall = round(time.time() - t0, 1)
        passed, judge_results, extra = judge_task(task, resp, wall)
        llm_s, tool_s, turns = _timing_of(resp.get("messages", []))
        extra.update(llm_sec=llm_s, tool_sec=tool_s, turns=turns)
        if keep_trace:
            _msgs = resp.get("messages", [])
            extra["answer"] = _answer_of(_msgs)
            extra["trace"] = _trace_of(_msgs)
        rec.update(passed=passed, wall=wall, judges=judge_results, **extra)
    except Exception as e:
        rec.update(passed=False, wall=round(time.time() - t0, 1),
                   error=str(e)[:200])
    if verbose:
        flag = "PASS" if rec["passed"] else "FAIL"
        print("  [%s] %-11s %-9s %-28s %ss" % (flag, rec["id"], task["level"],
                                               task["name"][:26], rec.get("wall")))
        for jr in rec.get("judges", []):
            mark = "✓" if jr["pass"] else ("⚠" if jr["soft"] else "✗")
            print("        %s %-20s %s" % (mark, jr["kind"], jr["detail"]))
        if rec.get("error"):
            print("        ✗ error: %s" % rec["error"])
    _emit({"ev": "task_done", "rec": rec})
    return rec


def _run_multiturn(task, t0, rec, verbose=True, on_event=None):
    """v3.5 多轮连发（multi_turn 类型）：turns=[{query},...] 同 session_id 顺序提交，
    编排器侧拼会话历史；判分默认作用末轮，judge 项可加 "turn": N（0 起）钉轮次。"""
    ts = int(time.time())
    uid = task.get("user_id") or ("taskrun-%s-%d" % (task["id"], ts))
    sid = "sess-%s-%d" % (task["id"], ts)
    timeout = int(task.get("timeout", 300)) + 30
    turns = task["turns"]
    ctx = []
    rec["user_id"], rec["session_id"] = uid, sid
    try:
        _vu = task.get("_vuser")
        for i, t in enumerate(turns):
            if _vu and _vu in _VSTATE.get("cookies", {}):
                resp = submit_turn_vuser(t["query"], _vu, sid, timeout)
            else:
                resp = submit_turn(t["query"], uid, sid, timeout)
            msgs = resp.get("messages", [])
            ctx.append({"answer": _answer_of(msgs), "tools": _tools_of(msgs),
                        "skills": _skills_of(msgs)})
            if verbose:
                print("    turn %d/%d done" % (i + 1, len(turns)))
        wall = round(time.time() - t0, 1)
        last = ctx[-1]
        hard_pass, results = True, []
        for j in task.get("expected", {}).get("judge", []):
            ti = int(j.get("turn", len(ctx) - 1))
            if ti >= len(ctx):
                ok, detail = False, "轮次 %d 未到达（实际 %d 轮）" % (ti, len(ctx))
            else:
                c = ctx[ti]
                ok, detail = apply_judge(j, c["answer"], c["tools"],
                                         c["skills"], wall)
                detail = "T%d: %s" % (ti, detail)
                if not ok:
                    snippet = c["answer"][:150].replace("\n", " ")
                    detail += "｜答案片段: %s" % snippet
            soft = bool(j.get("soft"))
            if not ok and not soft:
                hard_pass = False
            results.append({"kind": j["kind"], "value": j.get("value"),
                            "turn": ti, "pass": ok, "soft": soft,
                            "detail": detail})
        answers_all = " | ".join(c["answer"][:80] for c in ctx)
        rec.update(passed=hard_pass, wall=wall, judges=results,
                   turns_ran=len(ctx), answer_head=last["answer"][:300],
                   tools=last["tools"], skills=last["skills"],
                   answers_head=answers_all[:800])
        if keep_trace:
            rec["answer"] = last["answer"]
    except Exception as e:
        rec.update(passed=False, wall=round(time.time() - t0, 1),
                   error=str(e)[:200], turns_ran=len(ctx))
    if verbose:
        flag = "PASS" if rec["passed"] else "FAIL"
        print("  [%s] %-11s %-9s %-28s %ss (%d 轮)" %
              (flag, rec["id"], task["level"], task["name"][:26],
               rec.get("wall"), rec.get("turns_ran", 0)))
        for jr in rec.get("judges", []):
            mark = "\u2713" if jr["pass"] else ("!" if jr["soft"] else "x")
            print("        %s %-20s %s" % (mark, jr["kind"], jr["detail"]))
        if rec.get("error"):
            print("        x error: %s" % rec["error"])
    if on_event:
        try:
            on_event({"ev": "task_done", "rec": rec})
        except Exception:
            pass
    return rec


# ---------------- v3.6：资源效率指标（CPU ms/request 等；旧字段零改动） ----------------
def _read_inference_mode():
    try:
        import configparser as _cp
        _c = _cp.ConfigParser()
        _c.read("/etc/agentstack/agentstack.conf", encoding="utf-8")
        return _c.get("orchestrator", "inference_mode", fallback="real")
    except Exception:
        return "real"


def _cpu_ticks(pid):
    """读进程 utime+stime（jiffies，通常 100/s）；失败返回 None。"""
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            parts = f.read().split()
        return int(parts[13]) + int(parts[14])
    except Exception:
        return None


def _svc_pids():
    """编排器 / litellm 主进程 PID（systemd MainPID）。"""
    out = {}
    for key, unit in (("orchestrator", "agent-orchestrator"), ("litellm", "agent-litellm")):
        try:
            r = subprocess.run(["systemctl", "show", unit, "-p", "MainPID", "--value"],
                               capture_output=True, text=True, timeout=5)
            pid = int((r.stdout or "0").strip() or 0)
            if pid > 0:
                out[key] = pid
        except Exception:
            pass
    return out


def _mock_stats():
    """mock /health 计数快照（mock 模式专用；失败返回 None）。"""
    try:
        import configparser as _cp
        _c = _cp.ConfigParser()
        _c.read("/etc/agentstack/agentstack.conf", encoding="utf-8")
        base = _c.get("orchestrator", "inference_mock_base",
                      fallback="")  # v3.6：地址由 mock 组件安装时登记，不再写死 IP
        if not base:
            return None
        root = base.split("/v1")[0].rstrip("/")
        with urllib.request.urlopen(root + "/health", timeout=3) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _cpu_sampler(pids, stop, peaks, interval=0.25):
    """周期采样各服务进程 CPU 增量 → 峰值核数（核·s/s）。"""
    prev = {k: _cpu_ticks(p) for k, p in pids.items()}
    pt = time.time()
    while not stop["stop"]:
        time.sleep(interval)
        now = time.time()
        dt = now - pt
        if dt <= 0:
            continue
        for k, p in pids.items():
            cur = _cpu_ticks(p)
            if cur is None or prev.get(k) is None:
                continue
            cores = (cur - prev[k]) / 100.0 / dt
            if cores > peaks.get(k, 0.0):
                peaks[k] = cores
            prev[k] = cur
        pt = now


def _collect_env_info(mode):
    """v3.6：测试环境信息卡（集群拓扑 + 发起节点硬件 + 运行时口径）。
    任何字段采集失败均留空/缺键，绝不阻塞跑测主流程。"""
    info = {"metric_ver": "v3.6"}
    nodes, src = [], "unavailable"
    try:
        with open("/etc/agentstack/cluster.json", encoding="utf-8") as f:
            topo = json.load(f)
        for n in topo.get("nodes", []):
            if n.get("name") and n.get("ip"):
                nodes.append({"name": n["name"], "ip": n["ip"], "role": n.get("role", "")})
        if nodes:
            src = "cluster.json"
    except Exception:
        pass
    info["topology"] = {"nodes": nodes, "source": src}
    hw = {}
    try:
        import socket
        hw["node"] = socket.gethostname()
        cpu_model = ""
        for line in open("/proc/cpuinfo", encoding="utf-8", errors="replace"):
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
        hw["cpu_model"] = cpu_model
        hw["cpu_cores"] = os.cpu_count()
        mem_kb = 0
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal"):
                    mem_kb = int(line.split()[1])
                    break
        hw["mem_total_gb"] = round(mem_kb / 1024.0 / 1024.0, 1)
        st = os.statvfs("/")
        hw["disk_root_gb"] = {"total": round(st.f_blocks * st.f_frsize / 1e9, 1),
                              "free": round(st.f_bavail * st.f_frsize / 1e9, 1)}
    except Exception:
        pass
    try:
        gpu = []
        r = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total",
                            "--format=csv,noheader"], capture_output=True, text=True, timeout=5)
        for line in (r.stdout or "").strip().splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) == 2:
                gpu.append({"name": parts[0], "vram": parts[1]})
        if gpu:
            hw["gpu"] = gpu
    except Exception:
        pass
    info["hardware"] = hw
    rt = {"python": sys.version.split()[0], "inference_mode": mode}
    try:
        with open("/opt/agentstack/release/VERSION", encoding="utf-8") as f:
            rt["release"] = f.read().strip()
    except Exception:
        pass
    info["runtime"] = rt
    return info


def _perf_sampler(pids, stop, series, interval=1.0):
    """v3.6：套件级性能时序采样。
    series 每行 = [t_rel, node_cpu_pct, orch_cores, litellm_cores, mem_used_pct]，
    服务进程不在本机时对应列为 None。失败静默降级，不影响主流程。"""
    def _stat_snap():
        with open("/proc/stat", "rb") as f:
            parts = f.readline().split()[1:]
        vals = [int(x) for x in parts]
        idle_all = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return sum(vals), idle_all

    prev_ticks = {k: _cpu_ticks(p) for k, p in pids.items()}
    pt = time.time()
    t0 = pt
    try:
        ps_prev = _stat_snap()
    except Exception:
        ps_prev = None
    while not stop["stop"]:
        time.sleep(interval)
        now = time.time()
        dt = now - pt
        if dt <= 0:
            continue
        row = [round(now - t0, 1)]
        if ps_prev is not None:
            try:
                ps = _stat_snap()
                tot, idle = ps[0] - ps_prev[0], ps[1] - ps_prev[1]
                row.append(round(100.0 * (1 - idle / tot), 1) if tot > 0 else None)
                ps_prev = ps
            except Exception:
                row.append(None)
        else:
            row.append(None)
        for k in ("orchestrator", "litellm"):
            cur = _cpu_ticks(pids[k]) if pids.get(k) else None
            prv = prev_ticks.get(k)
            if cur is None or prv is None:
                row.append(None)
            else:
                row.append(round((cur - prv) / 100.0 / dt, 2))
            prev_ticks[k] = cur
        try:
            mi = {}
            with open("/proc/meminfo", encoding="utf-8") as f:
                for line in f:
                    if line.startswith(("MemTotal", "MemAvailable")):
                        kk, vv = line.split(":", 1)
                        mi[kk.strip()] = int(vv.split()[0])
                        if len(mi) == 2:
                            break
            row.append(round(100.0 * (mi["MemTotal"] - mi["MemAvailable"]) / mi["MemTotal"], 1)
                       if len(mi) == 2 else None)
        except Exception:
            row.append(None)
        series.append(row)
        pt = now


def _build_v36(recs, wall, mode, pids, c0, c1, peaks, mock0, mock1):
    """汇总 v3.6 资源效率指标。任何缺失都以 None/缺键呈现，绝不阻塞报告主流程。"""
    v36 = {"metric_ver": "v3.6"}
    cpu = {}
    for key in ("orchestrator", "litellm"):
        pid = pids.get(key)
        t0k, t1k = c0.get(key), c1.get(key)
        if not pid or t0k is None or t1k is None:
            continue
        ms = (t1k - t0k) * 1000.0 / 100.0
        cpu[key] = {"pid": pid, "cpu_ms_total": round(ms),
                    "avg_cores": round(ms / 1000.0 / wall, 2) if wall else None,
                    "peak_cores": round(peaks.get(key, 0.0), 2) or None}
    if cpu:
        v36["cpu"] = cpu
    orch = cpu.get("orchestrator") or {}
    if orch.get("cpu_ms_total") and recs:
        v36["cpu_ms_per_task"] = round(orch["cpu_ms_total"] / len(recs))
    if mode == "mock" and mock0 and mock1:
        d = {}
        for k in ("reqs", "hits", "fuzzy", "miss"):
            try:
                d[k] = max(int(mock1.get(k, 0)) - int(mock0.get(k, 0)), 0)
            except Exception:
                d[k] = None
        v36["llm_calls"] = d.get("reqs")
        if d.get("reqs"):
            v36["replay"] = {"hits_exact": (d.get("hits") or 0) - (d.get("fuzzy") or 0),
                             "hits_fuzzy": d.get("fuzzy"),
                             "miss": d.get("miss")}
            if orch.get("cpu_ms_total"):
                v36["cpu_ms_per_request"] = round(orch["cpu_ms_total"] / d["reqs"])
    if recs:
        slow = sorted(({"id": r.get("id"), "wall": r.get("wall")} for r in recs
                       if isinstance(r.get("wall"), (int, float))),
                      key=lambda x: -x["wall"])[:3]
        if slow:
            v36["slowest"] = slow
    return v36


def run_suite(tasks, ids, label, conc=1, on_event=None, auto_report=True, vusers=0):
    """执行任务集。on_event(dict) 事件流（v2.7）：suite_start/task_start/task_done/suite_done。
    v2.8：多任务套件跑完自动生成 HTML 报告（auto_report=False 关闭）。
    v3.7：vusers>0 时启用多用户执行器——任务按序轮转分配 loadtest_i，经 Portal 全链路提交。"""
    def _emit(ev):
        if on_event:
            try:
                on_event(ev)
            except Exception:
                pass

    sel = [tasks[i] for i in ids if i in tasks]
    missing = [i for i in ids if i not in tasks]
    _vusers_list = vuser_setup(vusers) if vusers and vusers > 0 else None
    if missing:
        print("警告: 套件引用了不存在的任务: %s" % missing)
    print("== 套件 %s：%d 个任务，并发 %d ==" % (label, len(sel), conc))
    _emit({"ev": "suite_start", "suite": label, "total": len(sel), "conc": conc})
    # v3.6：资源效率采样起拍（失败静默降级，不影响主流程）
    _mode = _read_inference_mode()
    _pids = _svc_pids()
    _c0 = {k: _cpu_ticks(p) for k, p in _pids.items()}
    _peaks, _stop = {}, {"stop": False}
    _sampler = threading.Thread(target=_cpu_sampler, args=(_pids, _stop, _peaks), daemon=True)
    _sampler.start()
    _mock0 = _mock_stats() if _mode == "mock" else None
    # v3.6：环境信息卡 + 套件级性能时序（失败静默降级）
    _env_info = _collect_env_info(_mode)
    _series = []
    _pstop = {"stop": False}
    _psampler = threading.Thread(target=_perf_sampler, args=(_pids, _pstop, _series), daemon=True)
    _psampler.start()
    t0 = time.time()
    if _vusers_list:
        for _idx, _t in enumerate(sel):
            _t["_vuser"] = _vusers_list[_idx % len(_vusers_list)]
    if conc <= 1 or len(sel) <= 1:
        recs = [run_one(t, on_event=on_event) for t in sel]
    else:
        recs = []
        with ThreadPoolExecutor(max_workers=conc) as ex:
            futs = {ex.submit(run_one, t, True, on_event): t["id"] for t in sel}
            for f in as_completed(futs):
                recs.append(f.result())
        recs.sort(key=lambda r: r["id"])
    wall = round(time.time() - t0, 1)
    _stop["stop"] = True
    _sampler.join(timeout=2)
    _pstop["stop"] = True
    _psampler.join(timeout=2)
    npass = sum(1 for r in recs if r["passed"])
    print("== 结果: PASS %d/%d  总墙钟 %ss  吞吐 %.2f task/s ==" %
          (npass, len(recs), wall, len(recs) / wall if wall else 0))
    os.makedirs(REPORTS_DIR, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    rp = os.path.join(REPORTS_DIR, "%s_%s.json" % (ts, label))
    # v3.6：资源效率指标块（inference_mode 读取已上移到执行前）
    _c1 = {k: _cpu_ticks(p) for k, p in _pids.items()}
    _mock1 = _mock_stats() if _mode == "mock" else None
    v36 = _build_v36(recs, wall, _mode, _pids, _c0, _c1, _peaks, _mock0, _mock1)
    # v3.6：性能时序（套件级全窗；串行模式按任务起止窗口切片入各任务）
    perf = {"metric_ver": "v3.6", "interval": 1.0,
            "cols": ["t", "node_cpu_pct", "orch_cores", "litellm_cores", "mem_used_pct"],
            "points": _series}
    if conc <= 1 and len(_series) > 1:
        for r in recs:
            ts0, w = r.get("t_start"), r.get("wall", 0)
            if ts0 is None:
                continue
            lo, hi = ts0 - t0 - 0.5, ts0 - t0 + (w or 0) + 0.5
            sub = [p for p in _series if lo <= (p[0] or -1) <= hi]
            if len(sub) >= 2:
                r["perf_series"] = {"interval": 1.0, "cols": perf["cols"], "points": sub}
    json.dump({"inference_mode": _mode, "suite": label, "started": ts, "t_start": round(t0, 1),
               "wall_sec": wall, "conc": conc,
               "pass": npass, "total": len(recs),
               "env_info": _env_info,
               "perf_series": perf,
               "vusers": ({"n": vusers, "users": _vusers_list} if _vusers_list else None),
               "v36_metrics": v36,
               "results": recs}, open(rp, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print("报告: %s" % rp)
    _emit({"ev": "suite_done", "suite": label, "pass": npass, "total": len(recs),
           "wall": wall, "report": os.path.basename(rp)})
    # v2.8：套件（多任务）自动生成 HTML 报告；CLI 用 --no-report 关闭
    if auto_report and len(recs) > 1:
        try:
            rg = subprocess.run([sys.executable, REPORTGEN, rp],
                                capture_output=True, text=True, timeout=180)
            lines = [l for l in (rg.stdout or "").splitlines() if l.strip()]
            if rg.returncode == 0 and lines:
                print(lines[-1])
            else:
                print("HTML 报告生成失败: %s" % ((rg.stderr or "")[-200:]))
        except Exception as e:
            print("HTML 报告生成失败: %s" % e)
    return npass == len(recs)


# ---------------- 命令 ----------------
def cmd_list(args):
    tasks = load_tasks()
    for t in tasks.values():
        if args.level and t["level"] != args.level:
            continue
        if args.type and t["type"] != args.type:
            continue
        tags = ",".join(t.get("tags", []))
        print("%-11s %-7s %-9s %-30s %s" % (t["id"], t["level"], t["type"],
                                            t["name"][:28], tags))


def cmd_show(args):
    t = load_tasks().get(args.task_id)
    if not t:
        sys.exit("任务不存在: %s" % args.task_id)
    print(json.dumps(t, ensure_ascii=False, indent=2))


def cmd_run(args):
    tasks = load_tasks()
    if args.task:
        ids = [args.task]
        label = args.task
    elif args.suite:
        s = load_suites().get(args.suite)
        if not s:
            sys.exit("套件不存在: %s（可用: %s）" %
                     (args.suite, ", ".join(load_suites())))
        ids, label = s["tasks"], s["name"]
    else:
        ids = [i for i, t in tasks.items()
               if (not args.level or t["level"] == args.level)
               and (not args.type or t["type"] == args.type)]
        label = "sel"
        if not ids:
            sys.exit("筛选结果为空")
    ok = run_suite(tasks, sorted(ids), label, conc=args.conc,
                   auto_report=not getattr(args, "no_report", False),
                   vusers=getattr(args, "vusers", 0))
    sys.exit(0 if ok else 2)


def main():
    ap = argparse.ArgumentParser(description="AgentStack v2.6 任务集 runner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("list", help="列出任务")
    p1.add_argument("--level", choices=LEVELS)
    p1.add_argument("--type", choices=TYPES)
    p2 = sub.add_parser("show", help="查看任务定义")
    p2.add_argument("task_id")
    p3 = sub.add_parser("run", help="执行任务/套件")
    g = p3.add_mutually_exclusive_group(required=True)
    g.add_argument("--task")
    g.add_argument("--suite")
    g.add_argument("--all", action="store_true")
    p3.add_argument("--conc", type=int, default=1)
    p3.add_argument("--vusers", type=int, default=0,
                    help="v3.7 多用户执行器：N 个 loadtest 账号走 Portal 全链路提交")
    p3.add_argument("--no-report", action="store_true",
                    help="跳过自动生成 HTML 报告（v2.8）")
    p3.add_argument("--level", choices=LEVELS)
    p3.add_argument("--type", choices=TYPES)
    args = ap.parse_args()
    {"list": cmd_list, "show": cmd_show, "run": cmd_run}[args.cmd](args)


if __name__ == "__main__":
    main()

