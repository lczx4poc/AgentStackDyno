#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
settings_api.py — AgentStackDyno v3.5 系统配置服务层（Portal ↔ 配置存储/生效）

三分区：
1. 模型接入 model_endpoints：CRUD + 连通性自检 + 设默认 + 热生效
   生效链路 = 写 litellm config.yaml 的 model_list（别名恒为 agent-main）→ 重启 agent-litellm
   → 轮询 /v1/models 至就绪。编排器侧零改动（它只认 agent-main 别名）。
2. 技能管理 skills：CRUD + 启停 + 保存后自动重算 bge 向量
   （实测坑：向量为 NULL 的技能永远检索不到，保存即回填）
3. 主机凭据 ssh_hosts：CRUD + 密码脱敏（仅此版本做资产登记，对话链路仍走自由提供）
4. 推理模式 inference（v3.6 mock 化回环）：real | mock 双模式切换
   mock = 特殊模式：litellm api_base 配置级切到模拟推理服务（fixture 剧本回放），
   正常模式恒为真实推理；切换须 confirm=true 二次确认 + mock 健康预检，conf 记 inference_mode。

实现约定（沿用 v3.5 既有范式，零新依赖）：
- Portal 跑 /usr/bin/python3 无 psycopg2 → PG 操作统一走 knowledge venv 的 python oneshot
  （与 knowledge 组件 _py_oneshot 同一手法）
- litellm 重启 ~35-40s → 热生效放后台 job，前端轮询 /api/settings/apply/state
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

# ---------------- 路径与常量 ----------------
KVENV_PY = "/opt/agentstack/knowledge/venv/bin/python"
LITELLM_CFG = "/opt/agentstack/litellm/config.yaml"
LITELLM_UNIT = "agent-litellm"
LITELLM_URL = "http://127.0.0.1:4000"
DEFAULT_ALIAS = "agent-main"
CONF = "/etc/agentstack/agentstack.conf"
EMB_URL = "http://127.0.0.1:8081/v1/embeddings"

# PG 连接串：从集中配置 skill_pg_dsn 段取（与编排器技能检索同库同凭据）
def _pg_dsn():
    dsn = os.environ.get("SKILL_PG_DSN", "")
    if not dsn:
        try:
            import configparser
            cp = configparser.ConfigParser()
            cp.read(CONF, encoding="utf-8")
            dsn = cp.get("orchestrator", "skill_pg_dsn", fallback="")
        except Exception:
            dsn = ""
    return dsn


# ---------------- PG oneshot 通道 ----------------
def pg_query(sql, args=None, fetch=True, timeout=60):
    """在 knowledge venv 里跑一段 psycopg2 脚本，返回 rows(list[dict]) 或行数。

    统一用 JSON 回传，避免列类型/中文在子进程 stdout 上的转义问题。
    """
    if not KVENV_PY or not os.path.exists(KVENV_PY):
        return {"ok": False, "error": "knowledge venv 不可用，无法访问 PG"}
    dsn = _pg_dsn()
    if not dsn:
        return {"ok": False, "error": "未配置 skill_pg_dsn（/etc/agentstack/agentstack.conf [orchestrator]）"}
    payload = json.dumps({"sql": sql, "args": args or [], "fetch": bool(fetch), "dsn": dsn},
                         ensure_ascii=False)
    runner = r'''
import json, sys
import psycopg2
import psycopg2.extras
spec = json.loads(sys.stdin.read())
conn = psycopg2.connect(spec["dsn"])
cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
cur.execute(spec["sql"], spec["args"])
out = {"ok": True}
if spec["fetch"]:
    out["rows"] = [dict(r) for r in cur.fetchall()]
else:
    out["rows"] = []
    out["rowcount"] = cur.rowcount
conn.commit()
cur.close(); conn.close()
sys.stdout.write("@@JSON@@" + json.dumps(out, ensure_ascii=False, default=str))
'''
    cmd = [KVENV_PY, "-c", runner]
    try:
        p = subprocess.run(cmd, input=payload.encode("utf-8"), capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "PG 操作超时"}
    raw = (p.stdout or b"").decode("utf-8", "replace")
    if "@@JSON@@" in raw:
        try:
            return json.loads(raw.split("@@JSON@@", 1)[1])
        except Exception as e:
            return {"ok": False, "error": "回传解析失败: %s" % e}
    return {"ok": False, "error": (p.stderr or raw)[-300:]}


# ---------------- 密钥脱敏 ----------------
def mask_key(k):
    k = (k or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return k[0] + "*" * (len(k) - 1)
    return k[:4] + "*" * 6 + k[-4:]


# ---------------- 1) 模型接入 ----------------
def list_endpoints():
    r = pg_query("SELECT id, name, provider, model, api_base, api_key, timeout, is_default, enabled, note,"
                 " created_at, updated_at FROM model_endpoints ORDER BY is_default DESC, id")
    if not r.get("ok"):
        return r
    for row in r["rows"]:
        row["api_key_masked"] = mask_key(row.pop("api_key", ""))
    # 当前实际生效的别名指向（读 litellm 配置，与表对照）
    r["litellm_model"] = _litellm_model()
    return r


def _litellm_model():
    """读 litellm config.yaml 中 alias 指向的 model（仅取 alias 第一个条目）"""
    try:
        with open(LITELLM_CFG, encoding="utf-8") as f:
            txt = f.read()
        m = re.search(r"model:\s*(\S+)", txt)
        return m.group(1) if m else ""
    except Exception:
        return ""


def save_endpoint(data):
    """新增或更新（按 name 唯一）。返回 dict。"""
    name = (data.get("name") or "").strip()
    model = (data.get("model") or "").strip()
    api_base = (data.get("api_base") or "").strip()
    provider = (data.get("provider") or "openai").strip() or "openai"
    api_key = (data.get("api_key") or "").strip()
    note = (data.get("note") or "").strip()
    try:
        timeout = int(data.get("timeout") or 120)
    except Exception:
        timeout = 120
    if not name or not model or not api_base:
        return {"ok": False, "error": "名称 / 模型 / API 地址为必填"}
    if not api_base.startswith(("http://", "https://")):
        return {"ok": False, "error": "API 地址需以 http:// 或 https:// 开头"}
    if not re.match(r"^[A-Za-z0-9_.\-]+$", name):
        return {"ok": False, "error": "名称仅允许字母数字与 _ . -"}
    exist = pg_query("SELECT id, api_key FROM model_endpoints WHERE name=%s", [name])
    if not exist.get("ok"):
        return exist
    if exist["rows"]:
        old_key = exist["rows"][0].get("api_key") or ""
        key = api_key if api_key else old_key          # 留空 = 保持原密钥
        r = pg_query(
            "UPDATE model_endpoints SET provider=%s, model=%s, api_base=%s, api_key=%s,"
            " timeout=%s, note=%s, updated_at=now() WHERE name=%s",
            [provider, model, api_base, key, timeout, note, name], fetch=False)
    else:
        key = api_key
        r = pg_query(
            "INSERT INTO model_endpoints (name, provider, model, api_base, api_key, timeout, note)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s)",
            [name, provider, model, api_base, key, timeout, note], fetch=False)
    return {"ok": True, "name": name} if r.get("ok") else r


def delete_endpoint(name):
    name = (name or "").strip()
    d = pg_query("SELECT is_default FROM model_endpoints WHERE name=%s", [name])
    if d.get("ok") and d["rows"] and d["rows"][0]["is_default"]:
        return {"ok": False, "error": "默认端点不可删除，请先将其他端点设为默认"}
    r = pg_query("DELETE FROM model_endpoints WHERE name=%s", [name], fetch=False)
    return {"ok": True} if r.get("ok") else r


def set_default_endpoint(name):
    """设默认：先清旧默认再置新默认（partial unique index 保证唯一）。"""
    name = (name or "").strip()
    e = pg_query("SELECT id FROM model_endpoints WHERE name=%s", [name])
    if not e.get("ok"):
        return e
    if not e["rows"]:
        return {"ok": False, "error": "端点不存在：%s" % name}
    a = pg_query("UPDATE model_endpoints SET is_default=false, updated_at=now() WHERE is_default", [], fetch=False)
    if not a.get("ok"):
        return a
    b = pg_query("UPDATE model_endpoints SET is_default=true, updated_at=now() WHERE name=%s", [name], fetch=False)
    return {"ok": True} if b.get("ok") else b


def probe_endpoint(name):
    """连通性自检：/v1/models 探活 + 一次最小补全（真调一次才算通）。"""
    r = pg_query("SELECT model, api_base, api_key FROM model_endpoints WHERE name=%s", [name])
    if not r.get("ok"):
        return r
    if not r["rows"]:
        return {"ok": False, "error": "端点不存在：%s" % name}
    ep = r["rows"][0]
    base = ep["api_base"].rstrip("/")
    hdr = {"Content-Type": "application/json"}
    if ep["api_key"]:
        hdr["Authorization"] = "Bearer " + ep["api_key"]
    out = {"ok": True, "name": name, "model": ep["model"], "api_base": base}
    # 1) 模型列表
    try:
        req = urllib.request.Request(base + "/models", headers=hdr)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        ids = [m.get("id") for m in (data.get("data") or [])]
        out["models_ok"] = True
        out["model_ids"] = ids[:8]
    except Exception as e:
        out["models_ok"] = False
        out["models_error"] = str(e)[:200]
        return out
    # 2) 最小补全
    try:
        body = json.dumps({"model": ep["model"], "messages": [{"role": "user", "content": "回复两个字：正常"}],
                           "max_tokens": 2048}).encode("utf-8")
        req = urllib.request.Request(base + "/chat/completions", data=body, headers=hdr)
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        txt = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        out["chat_ok"] = bool(txt.strip())
        out["chat_tail"] = txt.strip()[-40:]
    except Exception as e:
        out["chat_ok"] = False
        out["chat_error"] = str(e)[:200]
    return out


# ---------------- litellm 配置渲染与热生效 ----------------
def render_litellm_yaml(ep):
    """从表里取默认端点渲染 config.yaml（保留 master_key / 全局设置）。"""
    txt = ""
    if os.path.exists(LITELLM_CFG):
        with open(LITELLM_CFG, encoding="utf-8") as f:
            txt = f.read()
    m = re.search(r"master_key:\s*(\S+)", txt)
    master = m.group(1) if m else ""
    def y(v):
        return '"%s"' % str(v).replace("\\", "\\\\").replace('"', '\\"')
    return (
        "model_list:\n"
        "  - model_name: %s\n"
        "    litellm_params:\n"
        "      model: %s/%s\n"
        "      api_base:  %s\n"
        "      api_key: %s\n"
        "      timeout: %d\n"
        "      max_retries: 2\n"
        "litellm_settings:\n"
        "  drop_params: true\n"
        "  request_timeout: 120\n"
        "general_settings:\n"
        "  master_key: %s\n"
        % (DEFAULT_ALIAS, ep["provider"], ep["model"], ep["api_base"], ep["api_key"],
           int(ep.get("timeout") or 120), master)
    )


# 热生效 job（单例，Portal 进程内）
_JOB = {"status": "idle", "rc": None, "log": [], "started": 0, "ended": 0, "name": ""}
_JOB_LOCK = threading.Lock()


def job_state():
    with _JOB_LOCK:
        return dict(_JOB, log=list(_JOB["log"][-30:]))


def start_apply(name=""):
    """把默认端点渲染进 litellm 配置并重启（后台线程）。"""
    with _JOB_LOCK:
        if _JOB["status"] == "running":
            return {"ok": False, "error": "已有生效任务在运行"}
        _JOB.update(status="running", rc=None, log=[], started=time.time(), ended=0, name=name)
    th = threading.Thread(target=_apply_worker, args=(name,), daemon=True)
    th.start()
    return {"ok": True}


def _log(msg):
    with _JOB_LOCK:
        _JOB["log"].append("[%s] %s" % (time.strftime("%H:%M:%S"), msg))


def _apply_worker(name):
    rc_all = 0
    try:
        q = pg_query("SELECT name, provider, model, api_base, api_key, timeout FROM model_endpoints"
                     " WHERE is_default AND enabled ORDER BY id LIMIT 1")
        if not q.get("ok"):
            raise RuntimeError(q.get("error") or "查询默认端点失败")
        if not q["rows"]:
            raise RuntimeError("未设置默认端点，无法生效")
        ep = q["rows"][0]
        ep["name"] = name or ep["name"]
        _log("渲染 litellm 配置：%s（%s）" % (ep["model"], ep["api_base"]))
        bak = LITELLM_CFG + ".bak_d4apply"
        if os.path.exists(LITELLM_CFG):
            with open(LITELLM_CFG, "rb") as fsrc, open(bak, "wb") as fdst:
                fdst.write(fsrc.read())
        with open(LITELLM_CFG + ".tmp", "w", encoding="utf-8") as f:
            f.write(render_litellm_yaml(ep))
        os.replace(LITELLM_CFG + ".tmp", LITELLM_CFG)
        _log("配置已写入（备份 %s）" % os.path.basename(bak))
        _log("重启 %s（首次初始化约 35-40s）" % LITELLM_UNIT)
        p = subprocess.run(["systemctl", "restart", LITELLM_UNIT], capture_output=True, timeout=120)
        if p.returncode != 0:
            raise RuntimeError("重启失败: " + (p.stderr or b"").decode("utf-8", "replace")[:200])
        ready = False
        for i in range(40):
            time.sleep(3)
            try:
                req = urllib.request.Request(LITELLM_URL + "/v1/models")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except urllib.error.HTTPError as e:
                # 401/403 = 网关活着只是要鉴权，同样算就绪
                if e.code in (401, 403):
                    ready = True
                    break
            except Exception:
                pass
            if i in (5, 15, 30):
                _log("等待网关就绪…（%ds）" % ((i + 1) * 3))
        if not ready:
            raise RuntimeError("网关 120s 内未就绪")
        _log("网关就绪，alias=%s 生效" % DEFAULT_ALIAS)
    except Exception as e:
        rc_all = 1
        _log("失败：%s" % str(e)[:200])
    with _JOB_LOCK:
        _JOB.update(status="done" if rc_all == 0 else "failed", rc=rc_all, ended=time.time())


def litellm_status():
    """网关当前状态：active + /v1/models 探活 + 配置指向。"""
    out = {"model": _litellm_model(), "config_exists": os.path.exists(LITELLM_CFG)}
    try:
        p = subprocess.run(["systemctl", "is-active", LITELLM_UNIT], capture_output=True, timeout=10)
        out["service"] = (p.stdout or b"").decode().strip()
    except Exception:
        out["service"] = "unknown"
    try:
        with urllib.request.urlopen(LITELLM_URL + "/v1/models", timeout=5) as resp:
            out["gateway"] = resp.status == 200
    except urllib.error.HTTPError as e:
        # 401/403 说明网关活着只是要鉴权，同样算就绪
        out["gateway"] = e.code in (401, 403)
    except Exception:
        out["gateway"] = False
    return out


# ---------------- 2) 技能管理 ----------------
def list_skills():
    r = pg_query("SELECT id, name, description, left(body, 160) AS body_head, length(body) AS body_len,"
                 " (embedding IS NOT NULL) AS embedded, enabled, created_at FROM skills ORDER BY id")
    if not r.get("ok"):
        return r
    for row in r["rows"]:
        row["body_head"] = (row.get("body_head") or "").replace("\n", " ")
    return r


def get_skill(name):
    r = pg_query("SELECT name, description, body, enabled FROM skills WHERE name=%s", [name])
    return r["rows"][0] if r.get("ok") and r["rows"] else None


def save_skill(data):
    name = (data.get("name") or "").strip()
    desc = (data.get("description") or "").strip()
    body = data.get("body") or ""
    if not name or not desc:
        return {"ok": False, "error": "技能名称 / 描述为必填"}
    if not re.match(r"^[A-Za-z0-9_.\-]+$", name):
        return {"ok": False, "error": "名称仅允许字母数字与 _ . -"}
    exist = get_skill(name)
    if exist:
        # skills 表无 updated_at 列（v3.5 seed 建表口径），仅更新文本字段
        r = pg_query("UPDATE skills SET description=%s, body=%s WHERE name=%s",
                     [desc, body, name], fetch=False)
    else:
        r = pg_query("INSERT INTO skills (name, description, body) VALUES (%s,%s,%s)", [name, desc, body], fetch=False)
    if not r.get("ok"):
        return r
    # 关键：embedding 为空或技能文本变更后，回填向量（教训）
    return embed_skill(name)


def _bge_embed(text):
    """调本机 bge :8081，返回向量 list 或 None（截断防超物理 batch）"""
    text = (text or "")[:1200]
    try:
        req = urllib.request.Request(
            EMB_URL, data=json.dumps({"input": text, "model": "bge"}).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return (data.get("data") or [{}])[0].get("embedding")
    except Exception:
        return None


def embed_skill(name):
    s = get_skill(name)
    if not s:
        return {"ok": False, "error": "技能不存在"}
    vec = _bge_embed((s["description"] or "") + "\n" + (s["body"] or "")[:300])
    if not vec:
        return {"ok": False, "error": "向量服务不可用（bge :8081），技能已保存但暂不可被检索；"
                                      "服务恢复后点“重建向量”即可"}
    lit = "[" + ",".join("%.6f" % x for x in vec) + "]"
    r = pg_query("UPDATE skills SET embedding=%s::vector WHERE name=%s", [lit, name], fetch=False)
    return {"ok": True, "embedded": True} if r.get("ok") else r


def delete_skill(name):
    r = pg_query("DELETE FROM skills WHERE name=%s", [name], fetch=False)
    return {"ok": True} if r.get("ok") else r


def toggle_skill(name, enabled):
    r = pg_query("UPDATE skills SET enabled=%s WHERE name=%s", [bool(enabled), name], fetch=False)
    return {"ok": True} if r.get("ok") else r


# ---------------- 3) 主机凭据 ----------------
def list_hosts():
    r = pg_query("SELECT id, name, host, port, username, password, note, created_at FROM ssh_hosts ORDER BY id")
    if not r.get("ok"):
        return r
    for row in r["rows"]:
        row["password_masked"] = mask_key(row.pop("password", ""))
    return r


def save_host(data):
    name = (data.get("name") or "").strip()
    host = (data.get("host") or "").strip()
    user = (data.get("username") or "").strip()
    pwd = data.get("password") or ""
    note = (data.get("note") or "").strip()
    try:
        port = int(data.get("port") or 22)
    except Exception:
        port = 22
    if not name or not host or not user:
        return {"ok": False, "error": "名称 / 主机地址 / 账号为必填"}
    if not re.match(r"^[A-Za-z0-9_.\-]+$", name):
        return {"ok": False, "error": "名称仅允许字母数字与 _ . -"}
    if not (1 <= port <= 65535):
        return {"ok": False, "error": "端口需在 1-65535"}
    exist = pg_query("SELECT id, password FROM ssh_hosts WHERE name=%s", [name])
    if not exist.get("ok"):
        return exist
    if exist["rows"]:
        old = exist["rows"][0].get("password") or ""
        pwd = pwd if pwd else old
        r = pg_query("UPDATE ssh_hosts SET host=%s, port=%s, username=%s, password=%s, note=%s,"
                     " updated_at=now() WHERE name=%s", [host, port, user, pwd, note, name], fetch=False)
    else:
        r = pg_query("INSERT INTO ssh_hosts (name, host, port, username, password, note) VALUES (%s,%s,%s,%s,%s,%s)",
                     [name, host, port, user, pwd, note], fetch=False)
    return {"ok": True, "name": name} if r.get("ok") else r


def delete_host(name):
    r = pg_query("DELETE FROM ssh_hosts WHERE name=%s", [name], fetch=False)
    return {"ok": True} if r.get("ok") else r


# ---------------- 4) 推理模式（v3.6 mock 化回环） ----------------
MOCK_BASE_DEFAULT = ""  # v3.6：mock 地址由 mock 组件安装时登记 conf，不再写死集群 IP


def _conf_get(section, key, fallback=""):
    try:
        import configparser
        cp = configparser.ConfigParser()
        cp.read(CONF, encoding="utf-8")
        return cp.get(section, key, fallback=fallback)
    except Exception:
        return fallback


def _conf_set(section, key, value):
    """行级替换写入 conf（不走 configparser 重写，避免丢注释/重排既有内容）。"""
    with open(CONF, encoding="utf-8") as f:
        lines = f.read().splitlines()
    out, cur, done = [], None, False
    for ln in lines:
        st = ln.strip()
        if st.startswith("[") and st.endswith("]"):
            if cur == section and not done:
                out.append("%s = %s" % (key, value))
                done = True
            cur = st[1:-1].strip()
        elif cur == section and not done:
            if re.match(r"\s*%s\s*=" % re.escape(key), ln):
                out.append("%s = %s" % (key, value))
                done = True
                continue
        out.append(ln)
    if not done:
        if cur == section:
            out.append("%s = %s" % (key, value))
        else:
            out += ["[%s]" % section, "%s = %s" % (key, value)]
    tmp = CONF + ".tmp_inf"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, CONF)


def _yaml_api_base():
    try:
        with open(LITELLM_CFG, encoding="utf-8") as f:
            txt = f.read()
        m = re.search(r"api_base:\s*(\S+)", txt)
        return m.group(1) if m else ""
    except Exception:
        return ""


def _mock_health():
    base = _conf_get("orchestrator", "inference_mock_base", MOCK_BASE_DEFAULT).rstrip("/")
    if not base:
        return None  # mock 组件未安装（conf 未登记）
    health = base.rsplit("/v1", 1)[0] + "/health"
    try:
        with urllib.request.urlopen(health, timeout=3) as resp:
            return json.loads(resp.read())
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def inference_state():
    """当前推理模式状态：conf 记录值 + config.yaml 实际指向交叉校验 + mock 健康。"""
    mode = _conf_get("orchestrator", "inference_mode", "real")
    mock_base = _conf_get("orchestrator", "inference_mock_base", MOCK_BASE_DEFAULT)
    ybase = _yaml_api_base()
    mh = _mock_health()
    return {"ok": True, "mode": mode, "mock_base": mock_base, "yaml_base": ybase,
            "litellm_up": litellm_status().get("gateway", False),
            "mock_health": mh,
            "consistent": (mode == "mock") == (mock_base in ybase)}


def set_inference(data):
    """切换推理模式（特殊模式：须 confirm=true 二次确认；后台执行，前端轮询 apply/state）。"""
    if not data.get("confirm"):
        return {"ok": False, "error": "这是特殊模式切换，需要 confirm=true 二次确认"}
    target = (data.get("mode") or "").strip()
    if target not in ("real", "mock"):
        return {"ok": False, "error": "mode 仅支持 real | mock"}
    with _JOB_LOCK:
        if _JOB["status"] == "running":
            return {"ok": False, "error": "已有生效任务在运行"}
        _JOB.update(status="running", rc=None, log=[], started=time.time(), ended=0,
                    name="inference->%s" % target)
    threading.Thread(target=_inference_worker, args=(target,), daemon=True).start()
    return {"ok": True, "mode": target}


def _restart_and_wait():
    """重启 agent-litellm 并轮询就绪（与模型热生效同一判定口径）。"""
    _log("重启 %s（首次初始化约 35-40s）" % LITELLM_UNIT)
    p = subprocess.run(["systemctl", "restart", LITELLM_UNIT], capture_output=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError("重启失败: " + (p.stderr or b"").decode("utf-8", "replace")[:200])
    for i in range(40):
        time.sleep(3)
        try:
            req = urllib.request.Request(LITELLM_URL + "/v1/models")
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    return True
        except urllib.error.HTTPError as e:
            # 401/403 = 网关活着只是要鉴权，同样算就绪
            if e.code in (401, 403):
                return True
        except Exception:
            pass
        if i in (5, 15, 30):
            _log("等待网关就绪…（%ds）" % ((i + 1) * 3))
    raise RuntimeError("网关 120s 内未就绪")


def _inference_worker(target):
    rc_all = 0
    try:
        if target == "mock":
            base = _conf_get("orchestrator", "inference_mock_base", MOCK_BASE_DEFAULT).rstrip("/")
            if not base:
                return 400, {"ok": False, "error": "mock 组件未安装（conf 未登记 inference_mock_base）"}
            mh = _mock_health()
            if not mh.get("ok") or not mh.get("fixtures"):
                raise RuntimeError("mock 服务不可用或无 fixture，拒绝切换: "
                                   + json.dumps(mh, ensure_ascii=False)[:120])
            with open(LITELLM_CFG, encoding="utf-8") as f:
                txt = f.read()
            bak = LITELLM_CFG + ".bak_inf"
            with open(bak, "w", encoding="utf-8") as f:
                f.write(txt)
            new = re.sub(r"(api_base:\s*)\S+", lambda m: m.group(1) + base, txt, count=1)
            if base not in new:
                raise RuntimeError("api_base 替换失败")
            with open(LITELLM_CFG + ".tmp", "w", encoding="utf-8") as f:
                f.write(new)
            os.replace(LITELLM_CFG + ".tmp", LITELLM_CFG)
            _log("config.yaml api_base -> %s（备份 %s）" % (base, os.path.basename(bak)))
            _restart_and_wait()
            _conf_set("orchestrator", "inference_mode", "mock")
            _log("conf inference_mode=mock 已写入。对话流量走模拟推理（fixture 剧本回放）")
        else:
            q = pg_query("SELECT name, provider, model, api_base, api_key, timeout FROM model_endpoints"
                         " WHERE is_default AND enabled ORDER BY id LIMIT 1")
            if not q.get("ok"):
                raise RuntimeError(q.get("error") or "查询默认端点失败")
            if not q["rows"]:
                # v3.6 兜底：PG 无端点记录（fresh 环境未在模型接入页登记）时，
                # 从切 mock 前的 yaml 备份恢复（备份即切换前原文件，零漂移）
                bak = LITELLM_CFG + ".bak_inf"
                if not os.path.exists(bak):
                    raise RuntimeError("未设置默认端点且无切换前备份，无法恢复真实推理"
                                       "（请先在模型接入页添加端点并设为默认）")
                with open(bak, "r", encoding="utf-8") as f:
                    _bak_data = f.read()
                with open(LITELLM_CFG + ".tmp", "w", encoding="utf-8") as f:
                    f.write(_bak_data)
                os.replace(LITELLM_CFG + ".tmp", LITELLM_CFG)
                _log("模型接入表无端点记录：已从切换前备份恢复真实配置（建议登记端点后以表为准）")
                _restart_and_wait()
                _conf_set("orchestrator", "inference_mode", "real")
                _log("conf inference_mode=real 已写入。对话流量走真实推理")
                with _JOB_LOCK:
                    _JOB.update(status="done", rc=0, ended=time.time())
                return
            ep = q["rows"][0]
            _log("恢复真实推理：%s（%s）——以模型接入表为唯一真源渲染" % (ep["model"], ep["api_base"]))
            with open(LITELLM_CFG + ".tmp", "w", encoding="utf-8") as f:
                f.write(render_litellm_yaml(ep))
            os.replace(LITELLM_CFG + ".tmp", LITELLM_CFG)
            _restart_and_wait()
            _conf_set("orchestrator", "inference_mode", "real")
            _log("conf inference_mode=real 已写入。对话流量走真实推理")
    except Exception as e:
        rc_all = 1
        _log("失败：%s" % str(e)[:200])
    with _JOB_LOCK:
        _JOB.update(status="done" if rc_all == 0 else "failed", rc=rc_all, ended=time.time())


# ---------------- 路由分发（Portal 侧调用） ----------------
def dispatch(path, body):
    """path 形如 /api/settings/models/probe；body 为 dict。返回 (status, payload)"""
    body = body or {}
    try:
        if path == "/api/settings/models":
            return 200, list_endpoints()
        if path == "/api/settings/models/save":
            return 200, save_endpoint(body)
        if path == "/api/settings/models/delete":
            return 200, delete_endpoint(body.get("name"))
        if path == "/api/settings/models/default":
            return 200, set_default_endpoint(body.get("name"))
        if path == "/api/settings/models/probe":
            return 200, probe_endpoint(body.get("name"))
        if path == "/api/settings/gateway":
            return 200, litellm_status()
        if path == "/api/settings/apply":
            return 200, start_apply(body.get("name"))
        if path == "/api/settings/apply/state":
            return 200, job_state()
        if path == "/api/settings/skills":
            return 200, list_skills()
        if path == "/api/settings/skills/save":
            return 200, save_skill(body)
        if path == "/api/settings/skills/get":
            s = get_skill(body.get("name"))
            return 200, ({"ok": True, "skill": s} if s else {"ok": False, "error": "技能不存在"})
        if path == "/api/settings/skills/delete":
            return 200, delete_skill(body.get("name"))
        if path == "/api/settings/skills/toggle":
            return 200, toggle_skill(body.get("name"), body.get("enabled"))
        if path == "/api/settings/skills/embed":
            return 200, embed_skill(body.get("name"))
        if path == "/api/settings/hosts":
            return 200, list_hosts()
        if path == "/api/settings/hosts/save":
            return 200, save_host(body)
        if path == "/api/settings/hosts/delete":
            return 200, delete_host(body.get("name"))
        if path == "/api/settings/inference":
            return 200, inference_state()
        if path == "/api/settings/inference/set":
            return 200, set_inference(body)
    except Exception as e:
        return 500, {"ok": False, "error": "服务层异常: %s" % str(e)[:200]}
    return 404, {"ok": False, "error": "未知接口 %s" % path}


if __name__ == "__main__":
    # 自测：python3 settings_api.py list_models
    print(json.dumps(list_endpoints(), ensure_ascii=False, default=str)[:600])


# ================= v3.7：用户认证与会话（PBKDF2 + 随机令牌，PG 存储） =================
import hashlib as _hashlib
import secrets as _secrets

AUTH_COOKIE = "as_session"
AUTH_TTL_SEC = 7 * 86400
_BOOT_FILE = "/opt/agentstack/logs/admin_bootstrap.txt"

_DDL = """
CREATE TABLE IF NOT EXISTS users (
  id SERIAL PRIMARY KEY,
  username TEXT UNIQUE NOT NULL,
  pw_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user',
  created_at TIMESTAMPTZ DEFAULT now()
);
CREATE TABLE IF NOT EXISTS login_sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INT NOT NULL REFERENCES users(id),
  created_at TIMESTAMPTZ DEFAULT now(),
  expires_at TIMESTAMPTZ NOT NULL
);
ALTER TABLE ssh_hosts ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT 'global';
"""


def _now_sql():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def auth_bootstrap():
    """建表（幂等）+ 首启创建 admin/taskrun 账号。任何失败只记返回，不抛出。"""
    out = {"ddl": None, "bootstrap": None}
    r = pg_query(_DDL, fetch=False)
    out["ddl"] = r
    if not r.get("ok"):
        return out
    r = pg_query("SELECT count(*) AS n FROM users")
    n = (r.get("rows") or [{}])[0].get("n", 0) if r.get("ok") else 0
    if not n:
        admin_pw = _secrets.token_urlsafe(9)
        srv_pw = _secrets.token_urlsafe(24)
        ok1 = auth_create_user("admin", admin_pw, role="admin")
        ok2 = auth_create_user("taskrun", srv_pw, role="service")
        if ok1.get("ok") and ok2.get("ok"):
            try:
                os.makedirs(os.path.dirname(_BOOT_FILE), exist_ok=True)
                with open(_BOOT_FILE, "w", encoding="utf-8") as f:
                    f.write("admin 初始密码（首启自动生成，登录后请在用户管理中修改）：%s\n" % admin_pw)
                os.chmod(_BOOT_FILE, 0o600)
                out["bootstrap"] = _BOOT_FILE
            except Exception as e:
                out["bootstrap"] = "write-fail: %s" % e
    return out


def auth_create_user(username, password, role="user"):
    username = str(username or "").strip()
    if not re.match(r"^[a-zA-Z0-9_]{2,32}$", username):
        return {"ok": False, "error": "用户名限 2-32 位字母数字下划线"}
    if role not in ("admin", "user", "service"):
        return {"ok": False, "error": "role 非法"}
    if len(str(password or "")) < 6:
        return {"ok": False, "error": "密码至少 6 位"}
    salt = _secrets.token_hex(16)
    h = "pbkdf2$200000$%s$%s" % (salt, _pbkdf2(password, salt))
    r = pg_query("INSERT INTO users(username, pw_hash, role) VALUES (%s,%s,%s) "
                 "ON CONFLICT (username) DO NOTHING", [username, h, role], fetch=False)
    if not r.get("ok"):
        return r
    return {"ok": True, "created": r.get("rowcount", 0)}


def auth_reset_password(username, new_password):
    if len(str(new_password or "")) < 6:
        return {"ok": False, "error": "密码至少 6 位"}
    salt = _secrets.token_hex(16)
    h = "pbkdf2$200000$%s$%s" % (salt, _pbkdf2(new_password, salt))
    r = pg_query("UPDATE users SET pw_hash=%s WHERE username=%s", [h, username], fetch=False)
    if not r.get("ok"):
        return r
    pg_query("DELETE FROM login_sessions WHERE user_id=(SELECT id FROM users WHERE username=%s)",
             [username], fetch=False)  # 改密后踢掉所有会话
    return {"ok": True}


def auth_verify(username, password):
    r = pg_query("SELECT id, pw_hash, role FROM users WHERE username=%s", [username or ""])
    rows = r.get("rows") or []
    if not r.get("ok") or not rows:
        return None
    u = rows[0]
    try:
        _, iters, salt, want = (u["pw_hash"] or "").split("$")
        got = _pbkdf2(password or "", salt)
        if int(iters) != 200000 or not _secrets.compare_digest(got, want):
            return None
    except Exception:
        return None
    return {"uid": int(u["id"]), "username": username, "role": u["role"]}


def auth_session_create(uid, ttl=None):
    token = _secrets.token_urlsafe(32)
    th = _hashlib.sha256(token.encode()).hexdigest()
    exp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + (ttl or AUTH_TTL_SEC)))
    r = pg_query("INSERT INTO login_sessions(token_hash, user_id, expires_at) VALUES (%s,%s,%s)",
                 [th, uid, exp], fetch=False)
    return token if r.get("ok") else None


def auth_user_for_token(token):
    """令牌 → 用户；带进程内缓存（pg_query 是子进程 oneshot，逐请求跑不起）。"""
    if not token:
        return None
    th = _hashlib.sha256(token.encode()).hexdigest()
    cache = getattr(auth_user_for_token, "_cache", None)
    if cache is None:
        cache = auth_user_for_token._cache = {}
    hit = cache.get(th)
    if hit and hit["exp"] > time.time():
        return hit["user"]
    r = pg_query("SELECT u.id, u.username, u.role FROM login_sessions s "
                 "JOIN users u ON u.id=s.user_id WHERE s.token_hash=%s AND s.expires_at > now()",
                 [th])
    rows = r.get("rows") or []
    user = None
    if r.get("ok") and rows:
        user = {"uid": int(rows[0]["id"]), "username": rows[0]["username"], "role": rows[0]["role"]}
        if len(cache) > 512:
            cache.clear()
        cache[th] = {"user": user, "exp": time.time() + 120}
    return user


def auth_logout(token):
    if not token:
        return
    th = _hashlib.sha256(token.encode()).hexdigest()
    pg_query("DELETE FROM login_sessions WHERE token_hash=%s", [th], fetch=False)
    cache = getattr(auth_user_for_token, "_cache", {})
    cache.pop(th, None)


def users_list():
    r = pg_query("SELECT id, username, role, created_at FROM users ORDER BY id")
    return {"ok": r.get("ok", False), "rows": r.get("rows", []),
            "error": r.get("error")}


def _pbkdf2(password, salt_hex):
    return _hashlib.pbkdf2_hmac("sha256", str(password).encode(),
                                bytes.fromhex(salt_hex), 200000).hex()
