#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""portal.snapshot —— 录制环境快照（4.2c-3）

为什么需要它
------------
回放能成立的隐含前提是"环境没变"：同一模型、同一套工具、同一份技能库、
同一组判据。任何一项漂移，fixture 仍可能命中，但命中的是一段**不该复现的
历史决策**——判分照跑，结论已失真。roadmap 4.2c-3 因此要求：录制时冻结
快照，回放时校验，不一致判 **INVALID**，不做静默 miss。

收录什么（只收可比较、不可泄密的项）
------------------------------------
- model_alias        编排器逻辑别名（业务侧唯一可见的模型标识）
- upstream           网关物理模型与上游地址（去鉴权后的 host:port）
- litellm_models     网关 yaml 里出现的 model 字面量（排序后摘要级比较）
- max_tool_rounds    最大工具轮数（决定 agent 能走多远）
- tools              内置工具名 + MCP server 名（排序清单 + 摘要）
- skills             技能库条数与内容摘要（PG 查询；不可用时降级标记）
- judges             本题判据 JSON 摘要 + 类型清单
- setup              本题夹具代码摘要（夹具变了，同一答案不再等价）

密钥一律不入快照：本模块只读 conf 的模型/地址/轮数键，不读任何 *_KEY /
*_PASSWORD / *_DSN；上游地址经过 _strip_creds 再落盘。

对外接口
--------
    capture(task=None, pg=None)  -> {"version","at","digest","components"}
    digest(components)           -> 16 位摘要
    compare(recorded, current)   -> {"same":bool,"diff":[{"key","recorded","current"}]}

pg 为可选的 PG 查询函数（签名同 settings_api.pg_query），缺省则技能库项
降级为 {"count": None, "digest": "unavailable"}，不影响其余项比较。
"""
from __future__ import annotations

import configparser
import hashlib
import json
import os
import re
import time

CONF = os.environ.get("ASD_CONF", "/etc/agentstack/agentstack.conf")
LITELLM_CFG = os.environ.get("ASD_LITELLM_CFG", "/opt/agentstack/litellm/config.yaml")
GRAPH_PY = os.environ.get("ASD_GRAPH_PY", "/opt/agentstack/orchestrator/app/graph.py")
MCP_JSON = os.environ.get("ASD_MCP_JSON", "/opt/agentstack/orchestrator/app/mcp_config.json")

SNAPSHOT_VERSION = 1


# ---------------- 基础读取 ----------------

def _conf():
    """读取 conf 为 {section: {key: value}}；RawConfigParser 避免 % 插值炸密码。"""
    c = configparser.RawConfigParser()
    c.optionxform = str          # 键名保持原样：[gateway] 的 LLM_UPSTREAM_MODEL 是大写
    try:
        c.read(CONF, encoding="utf-8")
    except Exception:
        return {}
    return {s: dict(c.items(s)) for s in c.sections()}


def _strip_creds(url):
    """去掉 URL 里的 user:pass@，只留 scheme://host:port/path。"""
    s = str(url or "").strip()
    return re.sub(r"^([a-zA-Z]+://)[^/@]*@", r"\1", s)


def _md5(s):
    return hashlib.md5(str(s).encode("utf-8")).hexdigest()


def _file_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return ""


def _litellm_models():
    """网关 yaml 里的 model 字面量（别名与物理模型都会出现，排序去重）。"""
    txt = _file_text(LITELLM_CFG)
    vals = [v.strip().strip("\"'") for v in re.findall(r"^\s*model:\s*(\S+)\s*$", txt, re.M)]
    return sorted(set(v for v in vals if v))


def _tool_names():
    """内置工具 + MCP server 名。

    内置工具从 graph.py 的 `TOOLS = [...]` 列表字面量提取（列表里可能拼
    MCP_TOOLS 变量，大写标识符过滤掉）；MCP server 取 mcp_config.json 的
    mcpServers 键。两者任一不可读都不抛错——工具集空清单本身也是一种可比较状态。
    """
    names = []
    txt = _file_text(GRAPH_PY)
    m = re.search(r"^TOOLS\s*=\s*\[(.*?)\]", txt, re.S | re.M)
    if m:
        names += [n for n in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", m.group(1))
                  if not n.isupper()]
    try:
        with open(MCP_JSON, encoding="utf-8") as f:
            cfg = json.load(f) or {}
        # 两种写法都见：{"mcpServers": {...}} 与顶层直接是 server 名
        servers = cfg.get("mcpServers") if isinstance(cfg.get("mcpServers"), dict) else cfg
        names += [k for k in (servers or {}) if not str(k).startswith("_")]
    except Exception:
        pass
    return sorted(set(names))


def _skill_sig(pg=None):
    """技能库摘要：条数 + 内容 md5（name:body 按 name 排序聚合）。"""
    if pg is None:
        return {"count": None, "digest": "unavailable"}
    try:
        r = pg("SELECT count(*) AS n, md5(coalesce(string_agg(name || ':' || body, '|' "
               "ORDER BY name), '')) AS d FROM skills WHERE enabled")
        if not isinstance(r, dict) or not r.get("ok"):
            raise RuntimeError(str((r or {}).get("error"))[:60])
        row = (r.get("rows") or [{}])[0]
        return {"count": int(row.get("n") or 0), "digest": str(row.get("d") or "")[:16]}
    except Exception as e:
        return {"count": None, "digest": "unavailable", "note": str(e)[:80]}


def _judge_sig(task):
    js = ((task or {}).get("expected") or {}).get("judge") or []
    kinds = sorted({str(j.get("kind")) for j in js if isinstance(j, dict)})
    raw = json.dumps(js, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"count": len(js), "kinds": kinds, "digest": _md5(raw)[:16]}


def _setup_sig(task):
    code = ((task or {}).get("setup") or {}).get("code") or ""
    return {"present": bool(code.strip()), "digest": _md5(code)[:16] if code.strip() else ""}


# ---------------- 组装与比较 ----------------

def components(task=None, pg=None):
    """采集当前环境快照分量（不含时间戳，保证同一环境 digest 恒定）。"""
    conf = _conf()
    o = conf.get("orchestrator", {})
    g = conf.get("gateway", {})
    tools = _tool_names()
    comp = {
        "model_alias": str(o.get("model_name") or ""),
        "upstream": {
            "model": str(g.get("LLM_UPSTREAM_MODEL") or ""),
            "base": _strip_creds(g.get("LLM_UPSTREAM_BASE") or ""),
        },
        "litellm_models": _litellm_models(),
        "max_tool_rounds": int(o.get("max_tool_rounds") or 0),
        "tools": {"count": len(tools), "names": tools},
        "skills": _skill_sig(pg),
        "judges": _judge_sig(task),
        "setup": _setup_sig(task),
    }
    return comp


def digest(comp):
    raw = json.dumps(comp, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def capture(task=None, pg=None):
    comp = components(task=task, pg=pg)
    return {"version": SNAPSHOT_VERSION,
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "digest": digest(comp),
            "components": comp}


def _short(v):
    s = json.dumps(v, ensure_ascii=False, sort_keys=True)
    return s if len(s) <= 160 else s[:157] + "..."


def compare(recorded, current, keys=None):
    """比较两份快照。recorded/current 可为 capture() 结果或纯 components。"""
    a = (recorded or {}).get("components") if "components" in (recorded or {}) else (recorded or {})
    b = (current or {}).get("components") if "components" in (current or {}) else (current or {})
    a, b = a or {}, b or {}
    use = keys or sorted(set(a) | set(b))
    diff = []
    for k in use:
        if k not in a or k not in b:
            diff.append({"key": k, "recorded": _short(a.get(k)), "current": _short(b.get(k)),
                         "why": "缺失"})
            continue
        if a.get(k) != b.get(k):
            diff.append({"key": k, "recorded": _short(a.get(k)),
                         "current": _short(b.get(k)), "why": "不一致"})
    return {"same": not diff, "diff": diff}


def describe_diff(diff):
    """人话版差异（面板/报表用）。"""
    if not diff:
        return "环境一致"
    return "；".join("%s 由 %s 变为 %s" % (d["key"], d["recorded"], d["current"])
                     for d in diff[:4])
