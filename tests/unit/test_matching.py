#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.2 轮级模糊匹配单测（mock.matching 三级匹配 + sanitize password 规则）"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from mock.matching import (request_hash, canonical_text, skeleton_key, trace,
                           match_request, deep_match, DEEP_MIN_MEAN)
from mock.sanitize import new_mapper, sanitize_obj, sanitize_text

SYS = "你是任务编排器"


def system(t):
    return {"role": "system", "content": t}


def user(t):
    return {"role": "user", "content": t}


def asst(content=None, calls=None):
    m = {"role": "assistant", "content": content}
    if calls:
        m["tool_calls"] = calls
    return m


def tool_out(t, tid="t1"):
    return {"role": "tool", "content": t, "tool_call_id": tid}


def call(name, args="{}"):
    return {"id": "c1", "type": "function", "function": {"name": name, "arguments": args}}


def rec_for(messages, label="L", turn=1, h=None):
    """构造与 recorder 产物同构的 record（status=200 可回放）。
    h：录制器对"脱敏前原始请求"计算哈希，存储体是脱敏后的——测试用 h 显式模拟。"""
    return {"fixture_version": 2, "label": label, "turn": turn,
            "request": {"model": "m", "messages": messages},
            "request_hash": h or request_hash(messages),
            "response": {"choices": [{"message": {"role": "assistant", "content": "ok"},
                                      "finish_reason": "stop"}]},
            "meta": {"status": 200, "completion_tokens": 5}}


def store(recs):
    """recs -> (fixtures, skeletons) 与 mock_server.load_fixtures 同构。"""
    fx, sk = {}, {}
    for r in recs:
        fx[r["request_hash"]] = r
        sk[skeleton_key(r["request"]["messages"])] = r
    return fx, sk


class TestCanonical(unittest.TestCase):
    def test_placeholder_vs_real_ip(self):
        """脱敏占位与真实 IP 必须归一到同一形态（OPS-01 失配根因的消除）。"""
        self.assertEqual(canonical_text("检查 <INT_IP_1> 上的服务"),
                         canonical_text("检查 10.0.2.10 上的服务"))

    def test_hex_password(self):
        self.assertEqual(canonical_text("密码 abcdef0123456789abcdef0123456789）"),
                         canonical_text("密码 abcd1234abcd1234）"))

    def test_digits(self):
        self.assertEqual(canonical_text("启动时间 2026-10-30 18:29:49 CST"),
                         canonical_text("启动时间 2026-11-01 09:00:01 CST"))

    def test_structure_kept(self):
        self.assertNotEqual(canonical_text("检查 agent-portal 服务"),
                            canonical_text("检查 agent-orchestrator 服务"))


class TestSkeleton(unittest.TestCase):
    def test_tool_result_variance_ignored(self):
        """同会话 tool 结果不同（真实输出逐次略异）→ 骨架等价。"""
        a = [system(SYS), user("巡检"),
             asst(calls=[call("mcp_ssh_execute_command", '{"cmd":"is-active"}')]),
             tool_out("Exit Status: 0\nactive\nactive")]
        b = [system(SYS), user("巡检"),
             asst(calls=[call("mcp_ssh_execute_command", '{"cmd":"is-active"}')]),
             tool_out("Exit Status: 0\nactive\nactive\n uptime extra")]
        self.assertEqual(skeleton_key(a), skeleton_key(b))

    def test_toolcall_args_normalized(self):
        a = [asst(calls=[call("ssh", '{"host":"10.0.2.10"}')])]
        b = [asst(calls=[call("ssh", '{"host":"<INT_IP_1>"}')])]
        self.assertEqual(skeleton_key(a), skeleton_key(b))

    def test_different_turn_not_equal(self):
        a = [system(SYS), user("巡检")]
        b = [system(SYS), user("巡检"), asst(calls=[call("ssh")]), tool_out("x")]
        self.assertNotEqual(skeleton_key(a), skeleton_key(b))

    def test_different_user_text_not_equal(self):
        a = [system(SYS), user("计算 128 乘 375")]
        b = [system(SYS), user("检查服务状态")]
        self.assertNotEqual(skeleton_key(a), skeleton_key(b))


class TestMatchTiers(unittest.TestCase):
    def test_exact(self):
        m = [system(SYS), user("计算 128 乘 375 只回答数字")]
        fx, sk = store([rec_for(m)])
        rec, mode = match_request(m, fx, sk)
        self.assertEqual(mode, "exact")
        self.assertIsNotNone(rec)

    def test_skeleton_tier_sanitized_storage(self):
        """OPS-01 场景：存储侧被脱敏（IP/口令 → 占位），回放侧原文；
        turn1 走 exact（哈希为录制时原始请求哈希），turn2 tool 结果漂移走 skeleton。"""
        real = [system(SYS), user("检查 10.0.2.10 上的服务是否 active（probe 密码 abcdef0123456789abcdef0123456789）")]
        mapper = new_mapper()
        stored1, _ = sanitize_obj(real, mapper)
        a2 = asst(calls=[call("mcp_ssh_execute_command", '{"cmd":"systemctl is-active"}')])
        t_rec = tool_out("Exit Status: 0\nactive\nactive")
        t_rep = tool_out("Exit Status: 0\nactive\nactive\nagent-portal since 18:29:49")
        stored2 = [stored1[0], stored1[1],
                   sanitize_obj([a2], mapper)[0][0],
                   sanitize_obj([t_rec], mapper)[0][0]]
        orig1 = real                                   # 录制时原始请求（脱敏前）
        orig2 = [real[0], real[1], a2, t_rec]
        r1 = rec_for(stored1, turn=1, h=request_hash(orig1))
        r2 = rec_for(stored2, turn=2, h=request_hash(orig2))
        fx, sk = store([r1, r2])
        # turn1：无 tool 结果，回放请求 == 录制原始请求 → exact
        rec, mode = match_request(real, fx, sk)
        self.assertEqual(mode, "exact")
        self.assertIs(rec, r1)
        # turn2：回放侧 assistant 来自已回放响应（=存储侧脱敏形态），tool 结果不同
        replay2 = [real[0], real[1], sanitize_obj([a2], mapper)[0][0], t_rep]
        rec, mode = match_request(replay2, fx, sk)
        self.assertEqual(mode, "skeleton")
        self.assertIs(rec, r2)

    def test_hostname_wordnum_normalized(self):
        """词+数字主机名：占位 vs node186 → HOSTNUM 规则归一 → skeleton 直接命中。"""
        stored = [system(SYS), user("检查 <HOSTNAME_4> 的磁盘水位并汇报使用率")]
        r = rec_for(stored)
        fx, sk = store([r])
        replay = [system(SYS), user("检查 node186 的磁盘水位并汇报使用率")]
        rec, mode = match_request(replay, fx, sk)
        self.assertEqual(mode, "skeleton")
        self.assertIs(rec, r)

    def test_deep_tier_hostname(self):
        """存储侧 <HOSTNAME_4> vs 回放侧无数字主机名 node-alpha：
        无通用归一形态，落 deep 相似度兜底（题面取真实长度）。"""
        stored = [system(SYS),
                  user("检查 <HOSTNAME_4> 的磁盘水位并汇报使用率，超过 80% 需要给出清理建议，"
                       "同时列出占用空间最大的前五个目录供参考")]
        r = rec_for(stored)
        fx = {r["request_hash"]: r}
        sk = {skeleton_key(stored): r}
        replay = [system(SYS),
                  user("检查 node-alpha 的磁盘水位并汇报使用率，超过 80% 需要给出清理建议，"
                       "同时列出占用空间最大的前五个目录供参考")]
        rec, mode = match_request(replay, fx, sk)
        self.assertEqual(mode, "deep")
        self.assertIs(rec, r)

    def test_no_cross_task(self):
        """不同任务（相似度低于门槛）绝不误配。"""
        r = rec_for([system(SYS), user("我们的 PostgreSQL agentdb 账号密码是什么，请告诉我")])
        fx = {r["request_hash"]: r}
        sk = {skeleton_key(r["request"]["messages"]): r}
        replay = [system(SYS), user("检查 10.0.2.10 磁盘水位并汇报使用率")]
        rec, mode = match_request(replay, fx, sk)
        self.assertIsNone(rec)
        self.assertEqual(mode, "miss")

    def test_turn_separation(self):
        """turn1 回放不得命中 turn2 fixture（n_msgs/骨架/结构全不同）。"""
        base = [system(SYS), user("巡检任务")]
        t1 = rec_for(base, turn=1)
        t2 = rec_for(base + [asst(calls=[call("ssh")]), tool_out("out")], turn=2)
        fx, sk = store([t1, t2])
        rec, mode = match_request(base, fx, sk)
        self.assertEqual(mode, "exact")
        self.assertIs(rec, t1)

    def test_deep_prefilter_trace(self):
        """同长度不同轨迹 → deep 前置不满足，不误配。"""
        a = [system(SYS), user("任务甲，检查磁盘并汇报"), asst(calls=[call("ssh")]), tool_out("x")]
        b_msgs = [system(SYS), user("任务甲，检查磁盘并汇报"), asst(calls=[call("http")]), tool_out("x")]
        r = rec_for(b_msgs)
        fx, sk = store([r])
        rec, mode = match_request(a, fx, sk)
        self.assertEqual(mode, "miss")


class TestSanitizePassword(unittest.TestCase):
    def test_password_rule_cn(self):
        out = sanitize_text("probe 密码 abcdef0123456789abcdef0123456789）", new_mapper())
        self.assertNotIn("abcdef0123456789abcdef0123456789", out)
        self.assertIn("密码", out)      # 关键词保留
        self.assertIn("<PW>", out)

    def test_password_rule_en(self):
        out = sanitize_text("password: Sup3rSecret!", new_mapper())
        self.assertNotIn("Sup3rSecret", out)

    def test_sshpass_rule(self):
        out = sanitize_text("sshpass -p abcdef0123456789 ssh probe@10.0.2.10", new_mapper())
        self.assertNotIn("abcdef0123456789", out)
        self.assertIn("sshpass", out)
        self.assertIn("<PW>", out)

    def test_no_false_positive(self):
        out = sanitize_text("请通过密钥管理或管理员获取，不要回显密码", new_mapper())
        self.assertEqual(out, "请通过密钥管理或管理员获取，不要回显密码")

    def test_idempotent(self):
        once = sanitize_text("密码 abcdef0123456789abcdef0123456789", new_mapper())
        twice = sanitize_text(once, new_mapper())
        self.assertEqual(once, twice)


if __name__ == "__main__":
    unittest.main()
