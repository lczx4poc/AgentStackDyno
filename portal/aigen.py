#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""portal.aigen —— AI 出题（测试集管理 · 与「题目库」并列的标签页后端）

定位：借助当前接入的模型批量生产 **本系统自己的任务格式** 测试题，落进
`/opt/agentstack/tasks/tasks/<ID>.json`，与手工题同库同构，可直接编辑、
单题试跑、挂套件、进报告——不引入任何外部题集格式。

任务 JSON（与题目库完全一致）：
    {id, name, level, type, tags, timeout, query,
     expected:{behavior:[], judge:[{kind, value, ...}]},
     setup:{code, timeout}}

草稿语义（硬约束，沿用规划 4.2c）：
  - 生成即落库，但带 `ai_draft: true` 与 `ai_meta`；题目库可见并标注「AI 草稿」；
  - 只有人工点「采纳」才去掉标记转正（判据不自动进基线）；
  - 校验复用 portal 的 `_tt_normalize`（十类判据 DSL / ID 规则 / 超时范围），不另造一套。

模型调用：litellm 别名 `agent-main`（与全系统同源），无需额外配置。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from datetime import datetime

AIGEN_LLM_BASE = os.environ.get("AIGEN_LLM_BASE", "http://127.0.0.1:4000/v1")
AIGEN_MODEL = os.environ.get("AIGEN_MODEL", "agent-main")
AIGEN_TIMEOUT = int(os.environ.get("AIGEN_TIMEOUT", "600"))
# 思考型模型会先写几千字推理再给 JSON，预算给小了会把答案截断在半截（finish_reason=length）
AIGEN_MAX_TOKENS = int(os.environ.get("AIGEN_MAX_TOKENS", "8000"))
AIGEN_MAX_TOKENS_RETRY = int(os.environ.get("AIGEN_MAX_TOKENS_RETRY", "12000"))

# 只允许"可确定性判定"的判据类型（llm_judge 有随机性，不入自动起草）
KINDS_ALLOWED = ("answer_contains", "answer_contains_all", "answer_regex",
                 "answer_number", "tool_used", "sandbox_file_exists",
                 "sandbox_file_contains", "sandbox_python", "latency_max")

KIND_DOC = """- answer_contains: value=一个必须出现的子串（字符串）
- answer_contains_all: value=[多个必须全部出现的子串]
- answer_regex: value=正则表达式字符串
- answer_number: value=[必须出现在答案里的数字]（数字按容差匹配，写纯数字不加千分位）
- tool_used: value="run_python" 或 ["工具1","工具2"]（希望 agent 调用的沙箱工具）
- sandbox_file_exists: value="相对 /workspace 的路径"
- sandbox_file_contains: {"value":"相对路径", "any":["包含串1","包含串2"]}
- sandbox_python: {"code":"在沙箱执行的 python 代码", "expect":"期望的标准输出"}
- latency_max: value=秒数（整数）"""

_STATE = {"status": "idle", "total": 0, "done": 0, "log": [], "created": [],
          "errors": [], "started": 0.0}
_LOCK = threading.RLock()


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log(msg):
    with _LOCK:
        _STATE["log"].append("%s %s" % (time.strftime("%H:%M:%S"), msg))
        del _STATE["log"][:-120]


# ---------------- 模型输出解析 ----------------

def _iter_json(s):
    dec = json.JSONDecoder()
    i, n = 0, len(s)
    while i < n:
        if s[i] in "[{":
            try:
                obj, end = dec.raw_decode(s[i:])
            except Exception:
                i += 1
                continue
            yield obj
            i += end
            continue
        i += 1


def _is_task(o):
    return (isinstance(o, dict) and "query" in o
            and ("expected" in o or "judge" in o or "setup" in o))


def _iter_task_candidates(s):
    """按出现顺序产出所有"任务形状"的候选（dict 或元素为任务的 list）。

    思考型模型的输出里常常先出现一堆推理痕迹：示例 JSON、字符串数组
    （端点清单、状态码列表）。这些都不是任务，不能当结果用。
    """
    for o in _iter_json(s):
        if _is_task(o):
            yield o
        elif isinstance(o, list):
            sub = [x for x in o if _is_task(x)]
            if sub:
                yield sub
        elif isinstance(o, dict):
            for k in ("task", "tasks", "items", "result", "data", "questions"):
                v = o.get(k)
                if _is_task(v):
                    yield v
                elif isinstance(v, list):
                    sub = [x for x in v if _is_task(x)]
                    if sub:
                        yield sub


def extract_json(text):
    """只认"任务形状"的 JSON，并取**最后一个**（推理里的示例在前面，最终答案在后面）。

    推理型模型输出被 max_tokens 截断时，末尾 JSON 不完整 → 解析不到任何任务，
    这里必须抛错让上层重试，绝不能退化成"随便给个数组"（曾导致
    `'str' object has no attribute 'get'` 直接把整批生成打断）。
    """
    s = str(text or "")
    s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
    s = re.sub(r"\s*```\s*$", "", s)
    cands = list(_iter_task_candidates(s))
    if not cands:
        raise ValueError("模型输出中找不到完整任务 JSON（可能被 max_tokens 截断，或只给了推理过程）")
    return cands[-1]


def pick_task(obj):
    """把 extract_json 的返回（dict 或 list）统一取成单个任务 dict；取不到返回 None。"""
    if isinstance(obj, dict):
        return obj if _is_task(obj) else None
    if isinstance(obj, list):
        for x in obj:
            if _is_task(x):
                return x
    return None


# ---------------- 提示词 ----------------

_PROMPT = """你是企业级 AI 智能体的测试题设计师。请设计 {n} 道"任务级"测试题，用来评估 agent 在沙箱里调用工具完成真实业务任务的能力。

被测系统的事实（必须遵守）：
- agent 在沙箱 /workspace 目录工作，可用工具包括 run_python（执行 python 代码）、文件读写等。
- 题面 query 会原样发给 agent，agent 看不到任何判据。
- setup.code 是在跑题前注入沙箱的 python 代码（工作目录 /workspace），用来准备数据/文件；只能用 python 标准库，禁止联网、禁止装包、禁止读沙箱外路径。
- 判分只看三样：agent 的最终回答文本、沙箱文件、工具调用记录（以及耗时）。

判据只能用下面这些 kind（参数格式严格照做）：
{kind_doc}

出题要求：
1. 答案必须唯一且可确定：数据由 setup.code 生成，答案能由确定性计算得出（不要"请分析一下"这类无法判定的题）。
2. query 写得像真实业务需求，说清数据在哪、要交付什么、格式要求；不要逐条罗列判据里的期望字符串。
3. 每题 3~6 条判据，必须至少包含一条答案类判据（answer_contains_all / answer_number / answer_regex 之一）和一条 tool_used。
4. setup.code 生成的数字/字符串要与判据里的期望值**严格一致**（自己在代码里算清楚，不要心算）。
5. level 取 light / medium / heavy；type 从 {types} 里选；timeout 建议 180~600 秒。
6. 不要出需要外网、GPU、大文件或人工交互的题。
{avoid}

输出：严格 JSON 数组，不要任何解释或代码围栏。每个元素字段：
{{"id":"AI-001","name":"中文标题","level":"medium","type":"tool","tags":["ai-gen"],
  "timeout":300,"query":"发给 agent 的任务描述",
  "expected":{{"behavior":["期望行为1","期望行为2"],
              "judge":[{{"kind":"tool_used","value":"run_python"}}]}},
  "setup":{{"code":"python 代码","timeout":60}}}}"""


def build_prompt(n, domain="", level="medium", ttype="tool",
                 types=("tool",), existing_names=()):
    avoid = ""
    if existing_names:
        avoid = ("- 避免与已有题目重复：" + "；".join(list(existing_names)[:20]) +
                 "\n（可以换场景、换数据、换问法）")
    p = _PROMPT.format(n=n, kind_doc=KIND_DOC, types=" / ".join(types) or "tool",
                       avoid=avoid)
    p += ("\n本次指定：领域=%s，难度级别=%s，任务类型=%s。"
          % (domain or "综合（自行选择有价值且可验证的业务场景）", level, ttype))
    return p


# ---------------- 模型调用 ----------------

def _llm_key():
    for env in ("AIGEN_LLM_KEY", "OPENAI_API_KEY"):
        if os.environ.get(env):
            return os.environ[env]
    for p in ("/opt/agentstack/litellm/config.yaml",
              "/etc/agentstack/litellm/config.yaml"):
        try:
            with open(p, encoding="utf-8") as f:
                m = re.search(r"master_key:\s*(\S+)", f.read())
            if m:
                return m.group(1).strip()
        except Exception:
            continue
    return "sk-local"


def chat(prompt, timeout=None, max_tokens=None):
    mt = int(max_tokens or AIGEN_MAX_TOKENS)
    body = json.dumps({
        "model": AIGEN_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.7,
        "max_tokens": mt,
    }).encode("utf-8")
    req = urllib.request.Request(
        AIGEN_LLM_BASE.rstrip("/") + "/chat/completions", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer %s" % _llm_key()})
    with urllib.request.urlopen(req, timeout=timeout or AIGEN_TIMEOUT) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    ch = (d.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    content = msg.get("content")
    finish = ch.get("finish_reason")
    if not content or not str(content).strip():
        raise RuntimeError("模型返回空 content（推理型模型可能吃满 max_tokens）")
    if finish == "length":
        raise RuntimeError("模型输出被截断（finish_reason=length，max_tokens=%d）" % mt)
    return content


# ---------------- 生成主流程 ----------------

def _isnum(x):
    try:
        float(str(x).replace(",", "").strip())
        return True
    except (TypeError, ValueError):
        return False


def coerce_task(task):
    """模型常见偏差就地规整（不改语义，只把表达收拾成判分端能吃的形状）：

    - answer_number 写成字符串 "[20, 200]" → 数字列表（否则判分端 float 全失败、
      判据空转必然通过，是最危险的一种"假绿"）；
    - sandbox_file_* 路径带了 /workspace 前缀 → 去掉（判分端会自己拼 /workspace）；
    - 非白名单 kind（如 llm_judge）→ 丢弃。
    """
    if not isinstance(task, dict):
        return task
    exp = task.get("expected")
    if not isinstance(exp, dict):
        return task
    out = []
    for j in (exp.get("judge") if isinstance(exp.get("judge"), list) else []):
        if not isinstance(j, dict):
            continue
        k = j.get("kind")
        if k not in KINDS_ALLOWED:
            continue
        if k == "answer_number":
            v = j.get("value")
            if isinstance(v, str):
                # 模型常把列表写成字符串（"[11, 520]"）或带单位（"11 条、520 毫秒"），
                # 一律按数字提取，避免判分端 float 全失败导致判据空转必通过。
                nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", v)]
            elif isinstance(v, list):
                nums = [float(str(x).replace(",", "")) for x in v if _isnum(x)]
            else:
                nums = [float(v)] if _isnum(v) else []
            if not nums:
                continue
            j["value"] = nums
        if k in ("sandbox_file_exists", "sandbox_file_contains"):
            j["value"] = str(j.get("value") or "").replace("/workspace/", "").lstrip("/")
        if k == "latency_max":
            # 判据给的上限若比任务超时还紧，等于让题必挂；这种冗余判据直接去掉
            # （任务 timeout 本身已由执行端强制）。
            try:
                lv = float(j.get("value") or 0)
            except (TypeError, ValueError):
                continue
            if lv < float(task.get("timeout") or 0):
                continue
            j["value"] = int(lv)
        out.append(j)
    exp["judge"] = out
    return task


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$")


def _unique_id(raw, taken):
    """把模型给的 id 规整成合法且唯一的 ID（冲突加 -2/-3）。"""
    base = re.sub(r"[^A-Za-z0-9_-]", "", str(raw or "")).strip("-_")
    if not base or not base[0].isalnum():
        base = "AI-" + datetime.now().strftime("%m%d%H%M%S")
    base = base[:36]
    if base not in taken and _ID_RE.match(base):
        return base
    n = 2
    while True:
        cand = ("%s-%d" % (base[:34], n))
        if cand not in taken and _ID_RE.match(cand):
            return cand
        n += 1


def generate(n, domain, level, ttype, types, existing_ids, existing_names,
             validate, save_draft, log=_log):
    """逐道生成（进度可见、单道失败不拖垮整批）。

    validate(task) -> (clean, err)  复用 portal 的任务规整器
    save_draft(clean, meta) -> path  带 ai_draft 标记落库
    """
    created, errors = [], []
    taken = set(existing_ids)
    for i in range(max(1, int(n))):
        log("第 %d/%d 道：请求模型…" % (i + 1, n))
        prompt = build_prompt(1, domain, level, ttype, types, existing_names)
        raw, task, err = "", None, None
        for attempt in (1, 2):
            mt = AIGEN_MAX_TOKENS if attempt == 1 else AIGEN_MAX_TOKENS_RETRY
            p = prompt if attempt == 1 else (
                prompt + "\n\n注意：不要写任何思考过程或解释，直接输出 JSON 数组本身。")
            try:
                raw = chat(p, max_tokens=mt)
            except Exception as e:
                err = "调用模型失败: %s" % str(e)[:200]
                if attempt == 1:
                    log("第 %d 道模型返回异常（%s），加大输出预算重试…"
                        % (i + 1, str(e)[:60]))
                    continue
                break
            try:
                task = pick_task(extract_json(raw))
                if task is None:
                    raise ValueError("解析结果不是任务形状")
                break
            except Exception as e:
                task = None
                err = "解析失败: %s" % str(e)[:160]
                if attempt == 1:
                    log("第 %d 道解析失败，重试一次…" % (i + 1))
        if task is None:
            errors.append({"step": i + 1, "error": err or "未知错误",
                           "raw": str(raw)[-200:]})
            log("第 %d 道失败：%s" % (i + 1, str(err)[:110]))
            continue
        # 单道题的任何处理异常都只影响这一道，不能把整批打断
        try:
            task["id"] = _unique_id(task.get("id"), taken)
            task = coerce_task(task)
            clean, verr = validate(task)
        except Exception as e:
            clean, verr = None, "规整/校验异常: %s" % str(e)[:160]
        if verr or not clean:
            errors.append({"step": i + 1, "error": verr or "校验未返回结果",
                           "title": str(task.get("name", ""))[:60]})
            log("第 %d 道校验不通过：%s" % (i + 1, str(verr)[:110]))
            continue
        try:
            meta = {"model": AIGEN_MODEL, "domain": domain, "created_at": _now()}
            save_draft(clean, meta)
        except Exception as e:
            errors.append({"step": i + 1, "error": "入库失败: %s" % str(e)[:160]})
            log("第 %d 道入库失败：%s" % (i + 1, str(e)[:110]))
            continue
        taken.add(clean["id"])
        created.append(clean)
        log("第 %d 道已入库（草稿）：%s（%s，%d 条判据）"
            % (i + 1, clean.get("name") or clean["id"], clean["id"],
               len((clean.get("expected") or {}).get("judge") or [])))
    return {"created": [c["id"] for c in created], "errors": errors}


def start_async(n, domain, level, ttype, types, existing_ids, existing_names,
                validate, save_draft):
    with _LOCK:
        if _STATE["status"] == "running":
            return False, "已有出题任务在执行"
        _STATE.update({"status": "running", "total": int(n), "done": 0, "log": [],
                       "created": [], "errors": [], "started": time.time()})

    def worker():
        try:
            r = generate(n, domain, level, ttype, types, existing_ids,
                         existing_names, validate, save_draft)
            with _LOCK:
                _STATE.update({"status": "done", "created": r["created"],
                               "errors": r["errors"], "done": len(r["created"])})
            _log("完成：新增 %d 道，失败 %d 道"
                 % (len(r["created"]), len(r["errors"])))
        except Exception as e:
            with _LOCK:
                _STATE.update({"status": "failed", "errors": [{"error": str(e)[:200]}]})
            _log("异常：%s" % str(e)[:150])

    threading.Thread(target=worker, daemon=True).start()
    return True, {"total": int(n)}


def state():
    with _LOCK:
        s = dict(_STATE)
    if s.get("status") == "running" and s.get("started"):
        s["elapsed"] = round(time.time() - s["started"], 1)
    return s


# ---------------- 自检 / 调试用 ----------------

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="AI 出题（调试：直接看模型原始输出）")
    ap.add_argument("--probe", action="store_true", help="打印一次原始输出与解析结果")
    ap.add_argument("--n", type=int, default=1)
    ap.add_argument("--domain", default="")
    ap.add_argument("--level", default="medium")
    ap.add_argument("--type", default="tool")
    a = ap.parse_args()
    if a.probe:
        raw = chat(build_prompt(1, a.domain or "日志分析", a.level, a.type, ["tool"]))
        print("RAW %d chars\n%s" % (len(raw), raw[:3000]))
        print("\nEXTRACT:", json.dumps(extract_json(raw), ensure_ascii=False)[:800])
