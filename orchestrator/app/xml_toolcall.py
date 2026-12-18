# -*- coding: utf-8 -*-
"""解析模型误输出的原生 XML 工具调用（v4.3）。

背景（20261119 实测）：切换到 your-model-name 后，编排器 `answer` 节点
是**不绑工具**的调用（设计上防继续调用），该模型在这类请求下会退回自身原生 XML
格式，把工具调用写成普通文本：

    <tool_call>
    <function=mcp_ssh_edit_file>
    <parameter=path>/app/recover.py</parameter>
    <parameter=edits>[{"oldText": ..., "newText": ...}]</parameter>
    </function>
    </tool_call>

结果：工具没被真正执行，模型却把这段标记当最终答案交付 → 任务判分失败
（TB2 sqlite-db-truncate：旧模型 reward=1，新模型 reward=0）。

本模块只做纯文本解析/剥离（仅依赖 re/json，可在系统 python 下单测），
执行与重收尾由 graph.answer 节点负责。
"""
from __future__ import annotations

import json
import re

_TOOL_CALL_RE = re.compile(r"<tool_call>(.*?)</tool_call>", re.S | re.I)
_FUNC_RE = re.compile(r"<function=([^>\s]+)>(.*?)</function>", re.S | re.I)
_PARAM_RE = re.compile(r"<parameter=([^>\s]+)>(.*?)</parameter>", re.S | re.I)
# 残缺/半截块（流被截断、只有一个 function 块）也要能剥离，避免泄漏给用户
_RESIDUAL_RE = re.compile(r"<tool_call>.*?(?:</tool_call>|$)|<function=[^>]*>.*?(?:</function>|$)",
                          re.S | re.I)


def _coerce(raw):
    """参数值：能当 JSON 解析就用结构化值，否则按原文字符串处理。"""
    v = (raw or "").strip()
    if not v:
        return ""
    try:
        return json.loads(v)
    except Exception:                                # noqa: BLE001
        return v


def parse_xml_tool_calls(text):
    """返回 [{"name": str, "args": dict}, ...]；无匹配返回 []。"""
    out = []
    for block in _TOOL_CALL_RE.findall(text or ""):
        for m in _FUNC_RE.finditer(block):
            name = (m.group(1) or "").strip()
            if not name:
                continue
            args = {}
            for pm in _PARAM_RE.finditer(m.group(2) or ""):
                key = (pm.group(1) or "").strip()
                if key:
                    args[key] = _coerce(pm.group(2))
            out.append({"name": name, "args": args})
    # 无 <tool_call> 包裹但直接给了 <function=...>：也认为是工具调用
    if not out:
        for m in _FUNC_RE.finditer(text or ""):
            name = (m.group(1) or "").strip()
            if not name:
                continue
            args = {}
            for pm in _PARAM_RE.finditer(m.group(2) or ""):
                key = (pm.group(1) or "").strip()
                if key:
                    args[key] = _coerce(pm.group(2))
            out.append({"name": name, "args": args})
    return out


def has_xml_tool_calls(text):
    return bool(parse_xml_tool_calls(text))


def strip_xml_tool_calls(text):
    """剥离 XML 工具调用块（含残缺块），返回剩余自然语言。"""
    s = _RESIDUAL_RE.sub("", text or "")
    return s.strip()
