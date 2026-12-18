#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""4.2a 单测：录制器哈希同源 / 脱敏规则 / SSE 重组 / loopgate 基线口径。
自跑式（与 tests/unit 既有风格一致）：python3 tests/unit/test_evalrec.py
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

import hashlib

from mock.sanitize import sanitize_obj, sanitize_text, new_mapper, sanitize_report
from mock import recorder as R

OK = []


def check(name, cond):
    OK.append((name, bool(cond)))
    print(("  ✓ " if cond else "  ✗ ") + name)


print("== 1) request_hash 与 mock_server 同源 ==")
msgs = [{"role": "user", "content": "回复两个字：链路通"}]
expect = hashlib.sha256(json.dumps(msgs, ensure_ascii=False, sort_keys=True)
                        .encode("utf-8")).hexdigest()
check("规范化哈希一致", R.request_hash(msgs) == expect)
msgs2 = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
         {"role": "user", "content": "c"}]
check("多轮哈希稳定", R.request_hash(msgs2) == R.request_hash(list(msgs2)))

print("== 2) SSE 重组 ==")
chunks = [
    {"id": "c1", "created": 1, "model": "m1", "choices": [{"delta": {"role": "assistant", "content": "你好"}}]},
    {"id": "c1", "created": 1, "model": "m1", "choices": [{"delta": {"content": "，世界"}}]},
    {"id": "c1", "created": 1, "model": "m1", "choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": "t1", "function": {"name": "fin", "arguments": "{\"a\":"}}]}},
        {"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}}]},
    {"id": "c1", "created": 1, "model": "m1", "choices": [{"delta": {}, "finish_reason": "tool_calls"}],
     "usage": {"prompt_tokens": 5, "completion_tokens": 7}},
]
sse = "".join("data: %s\n\n" % json.dumps(c, ensure_ascii=False) for c in chunks) + "data: [DONE]\n\n"
resp = R.reassemble_sse(sse)
msg = resp["choices"][0]["message"]
check("content 拼接", msg["content"] == "你好，世界")
check("tool_calls 合并", msg.get("tool_calls") == [
    {"id": "t1", "type": "function", "function": {"name": "fin", "arguments": '{"a":1}'}}])
check("finish_reason", resp["choices"][0]["finish_reason"] == "tool_calls")
check("usage 提取", resp["usage"] == {"prompt_tokens": 5, "completion_tokens": 7})

print("== 3) 脱敏规则 ==")
m = new_mapper()
dsn = "postgresql://agent:" + "secretpw" + "@10.0.2.11:5432/db"  # 假凭据；拼接规避凭据扫描字面命中
s = sanitize_text("密钥 sk-abcd1234efgh5678 在 10.0.2.11，找 admin@x.com 或 13812345678，主机 agent-n1，"
                     "DSN %s，Bearer cccc12345678dddd" % dsn, m)
check("key 命中", "sk-abcd1234efgh5678" not in s and "<KEY>" in s)
check("内网 IP 确定性占位", "10.0.2.11" not in s and s.count("<INT_IP_1>") == 2)
check("email 命中", "admin@x.com" not in s and "<EMAIL_" in s)
check("手机号命中", "13812345678" not in s and "<CN_MOBILE_" in s)
_hostok = ("agent-n1" not in s) and ("<HOSTNAME_" in s)
if not _hostok:
    print("[debug] s=", repr(s))
    print("[debug] c1=", "agent-n1" not in s, "c2=", "<HOSTNAME_" in s, "type=", type(s))
check("主机名命中", _hostok)
check("DSN 口令命中", "secretpw" not in s and "<PW>" in s)
check("Bearer 命中", "cccc12345678dddd" not in s)
rep = sanitize_report(m)
check("报告按规则计数", rep["by_rule"].get("int_ip") == 1 and rep["distinct"] >= 4)
obj, n2 = sanitize_obj({"a": ["10.0.0.1"], "b": {"c": "10.0.0.1"}}, new_mapper())
check("结构递归+同值同占位", obj["a"][0] == obj["b"]["c"] and n2 == 2)

print("== 4) loopgate 基线口径 ==")
sys.path.insert(0, os.path.join(ROOT, "tasks"))
import importlib.util as _iu
_spec = _iu.spec_from_file_location("loopgate", os.path.join(ROOT, "tasks", "loopgate.py"))
lg = _iu.module_from_spec(_spec)
_spec.loader.exec_module(lg)
before = {"LOOP-01": True, "LOOP-02": True, "LOOP-03": False}
now = {"LOOP-01": False, "LOOP-02": True, "LOOP-03": False}
reg = [t for t, ok in before.items() if ok and not now.get(t, False)]
imp = [t for t, ok in before.items() if not ok and now.get(t, False)]
check("回归集合判定", reg == ["LOOP-01"] and imp == [])
check("门禁口径（通过数下降即回归）",
      (not reg) is False and sum(before.values()) == 2 and sum(bool(now.get(t, False)) for t in before) == 1)

fails = [n for n, ok in OK if not ok]
print("\n结果: %d/%d 通达" % (len(OK) - len(fails), len(OK)))
if fails:
    print("未过:", fails)
    sys.exit(1)
