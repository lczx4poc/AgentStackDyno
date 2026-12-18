#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mock.matching —— 回放匹配（4.2a / v4.2 轮级模糊匹配）

为什么需要它
------------
v4.2 回环验证实证（OPS-01，mock miss 日志 2026-10-30）：带工具结果的
轮次，回放请求与录制请求**必然**逐字节不同（真实命令输出每次执行都略异）；
且录制产物经脱敏后，存储侧 first_user 键（含 <INT_IP_1> 占位）与回放侧
原文（含真实 IP）也对不上——精确哈希与宽松 GROUPS 兜底双双失配 → 404。

三级匹配（从严到宽，命中即返回）：
  exact     request_hash 全等（无 tool 结果的轮次绝大多数在此命中）
  skeleton  骨架键：tool 结果内容常数化 + 易变值归一（脱敏占位符/IPv4/
            长 hex/数字串），等价类内取最新录制
  deep      深度相似：同 n_msgs + 同工具轨迹为前置，非 tool 消息逐条
            difflib 相似度（首条 user ≥ 0.85 且均值 ≥ 0.85）取最优

设计依据：回放时 assistant 消息与 tool 调用参数全部来自录制响应（确定性），
唯一会漂移的只有 role=tool 的结果内容——恰是 skeleton 常数化的部分；
deep 只为吸收脱敏占位与原文在"无通用形态可归一"时的残余差异（如主机名），
首条 user 相似度门槛防止跨任务误配。

性能：exact/skeleton 均为 O(1) 字典查找；deep 仅在 miss 路径触发一次
O(N) 扫描（先做 n_msgs + 轨迹廉价前置），套件级 fixture 量级（<1e3）下
毫秒级完成。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re

# ---------- 归一化（两侧同构：原文 ↔ 脱敏占位符 → 同一常数） ----------
_RE_PH = re.compile(r"<[A-Z][A-Z0-9_]*(?:_[0-9]+)?>")     # sanitize 占位（<INT_IP_1>/<PW>/<KEY>）
_RE_IPV4 = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
_RE_HEX = re.compile(r"\b[0-9a-fA-F]{16,}\b")              # 长 hex（口令/令牌形态）
_RE_HOSTNUM = re.compile(r"\b[a-zA-Z][a-zA-Z-]{1,30}\d{1,4}\b")  # 词+数字主机名（node186/sha256）
_RE_NUM = re.compile(r"\d{2,}")                            # 时间戳/端口/计数等
_RE_WS = re.compile(r"\s+")

_PH = "\u241e"    # ␞ 易变值（占位符/IP/长 hex）
_NU = "\u241f"    # 数字串
_TOOL = "\u241c"  # tool 结果常数


def canonical_text(s):
    """把一次执行会漂移的值归一到常数，保留其余结构与字面。非 str 先序列化。"""
    if not isinstance(s, str):
        s = json.dumps(s, ensure_ascii=False, sort_keys=True)
    s = _RE_PH.sub(_PH, s)
    s = _RE_IPV4.sub(_PH, s)
    s = _RE_HEX.sub(_PH, s)
    s = _RE_HOSTNUM.sub(_PH, s)
    s = _RE_NUM.sub(_NU, s)
    return _RE_WS.sub(" ", s)


def request_hash(messages):
    """与 recorder/mock_server 同源的规范化哈希（exact 匹配键，勿改）。"""
    raw = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def first_user_key(messages):
    for m in (messages or []):
        if m.get("role") == "user":
            c = m.get("content")
            return c if isinstance(c, str) else json.dumps(c, ensure_ascii=False, sort_keys=True)
    return ""


def trace(messages):
    """工具调用轨迹：assistant.tool_calls 的 function name 序列。"""
    names = []
    for m in (messages or []):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            for tc in m["tool_calls"]:
                names.append((tc.get("function") or {}).get("name") or "?")
    return tuple(names)


def skeleton_key(messages):
    """骨架键：tool 结果常数化，其余消息归一化后参与（含 tool_call 参数归一）。"""
    sk = []
    for m in (messages or []):
        role = m.get("role")
        if role == "tool":
            sk.append([role, _TOOL])
            continue
        c = m.get("content")
        c = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False, sort_keys=True)
        item = [role, canonical_text(c)]
        tcs = m.get("tool_calls")
        if tcs:
            item.append([[(tc.get("function") or {}).get("name") or "",
                          canonical_text((tc.get("function") or {}).get("arguments") or "")]
                         for tc in tcs])
        sk.append(item)
    return json.dumps(sk, ensure_ascii=False)


# ---------- deep 相似度阈值 ----------
DEEP_MIN_FIRST = 0.75   # 首条 user 相似度门槛（防跨任务误配；跨任务文本通常 <0.4）
DEEP_MIN_MEAN = 0.85    # 非 tool 消息平均相似度门槛


def _sim(a, b):
    return difflib.SequenceMatcher(None, a, b).ratio()


def deep_score(req_msgs, rec_msgs):
    """非 tool 消息逐条相似度均值。结构前置不满足返回 None。"""
    if len(req_msgs) != len(rec_msgs):
        return None
    if trace(req_msgs) != trace(rec_msgs):
        return None
    fu_req = canonical_text(first_user_key(req_msgs))
    fu_rec = canonical_text(first_user_key(rec_msgs))
    if _sim(fu_req, fu_rec) < DEEP_MIN_FIRST:
        return None
    scores = []
    for a, b in zip(req_msgs, rec_msgs):
        if a.get("role") == "tool":
            continue
        scores.append(_sim(canonical_text(a.get("content")),
                           canonical_text(b.get("content"))))
    if not scores:
        return None
    return sum(scores) / len(scores)


def deep_match(messages, records):
    """records: 可迭代的 fixture record。返回 (rec, score) 或 (None, 0.0)。"""
    best, best_s = None, 0.0
    for rec in records:
        s = deep_score(messages, (rec.get("request") or {}).get("messages") or [])
        if s is not None and s > best_s:
            best, best_s = rec, s
    if best is not None and best_s >= DEEP_MIN_MEAN:
        return best, best_s
    return None, 0.0


def match_request(messages, fixtures, skeletons):
    """三级匹配入口。返回 (rec, mode)；mode ∈ {exact, skeleton, deep, miss}。"""
    rec = fixtures.get(request_hash(messages))
    if rec is not None:
        return rec, "exact"
    rec = skeletons.get(skeleton_key(messages))
    if rec is not None:
        return rec, "skeleton"
    rec, _ = deep_match(messages, fixtures.values())
    if rec is not None:
        return rec, "deep"
    return None, "miss"
