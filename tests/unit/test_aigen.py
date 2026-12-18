# -*- coding: utf-8 -*-
"""v4.3-C1：AI 出题（portal/aigen）解析与规整单测。

不触网、不写库：只验证「模型输出 → 可入库任务」这一段的结构契约。
"""
import json
import os
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(_ROOT, "portal"))

import aigen  # noqa: E402


GOOD = {
    "id": "AI-001", "name": "日志统计", "level": "light", "type": "tool",
    "timeout": 180, "query": "统计 /workspace/a.log 中 500 的次数并写入 /workspace/r.txt",
    "expected": {"behavior": ["用 run_python"], "judge": [
        {"kind": "tool_used", "value": "run_python"},
        {"kind": "answer_number", "value": "[11, 520, 6]"},
        {"kind": "sandbox_file_exists", "value": "/workspace/r.txt"},
        {"kind": "latency_max", "value": 60},
        {"kind": "llm_judge", "value": "回答是否专业"},
    ]},
    "setup": {"code": "open('/workspace/a.log','w').write('x')", "timeout": 30},
}


class AigenTest(unittest.TestCase):

    def test_extract_skips_reasoning(self):
        raw = ("让我想想 [1,2] 这个思路。\n示例：{\"a\": 1}\n"
               '```json\n[{"id":"AI-1","query":"做点什么","expected":{"judge":[]}}]\n```\n')
        got = aigen.extract_json(raw)
        self.assertEqual(got[0]["id"], "AI-1")

    def test_extract_prefers_task_shape(self):
        raw = '{"foo": 1}\n{"query": "q", "expected": {"judge": []}}'
        self.assertEqual(aigen.extract_json(raw)["query"], "q")

    def test_extract_raises(self):
        with self.assertRaises(ValueError):
            aigen.extract_json("完全没有 JSON")

    # ---------- 思考型模型退化场景（2026-11-19 线上报障 'str' object has no attribute 'get'） ----------

    def test_extract_ignores_reasoning_string_array(self):
        """推理里出现字符串数组（端点清单）时，不能把它当结果。"""
        raw = ('思路：端点有 ["/api/users", "/api/orders", "/api/search"]，'
               '我先设计数据。\n'
               '最终答案：\n'
               '[{"id":"AI-7","query":"统计日志","expected":{"judge":[]},'
               '"setup":{"code":""}}]')
        got = aigen.extract_json(raw)
        task = aigen.pick_task(got)
        self.assertIsInstance(task, dict)
        self.assertEqual(task["id"], "AI-7")

    def test_extract_only_string_array_raises(self):
        """只有字符串数组（完整 JSON 被截断）时必须抛错，而不是返回它。"""
        with self.assertRaises(ValueError):
            aigen.extract_json('方案：["/api/users", "/api/orders", "/api/search"]')

    def test_extract_takes_last_task(self):
        """推理里的示例任务在前，最终答案在后 → 取最后一个。"""
        raw = ('示例：[{"query":"示例题","expected":{"judge":[]}}]\n'
               '正式：[{"query":"正式题","expected":{"judge":[]}}]')
        got = aigen.pick_task(aigen.extract_json(raw))
        self.assertEqual(got["query"], "正式题")

    def test_extract_nested_tasks_key(self):
        raw = '{"tasks":[{"query":"嵌套题","expected":{"judge":[]}}]}'
        got = aigen.pick_task(aigen.extract_json(raw))
        self.assertEqual(got["query"], "嵌套题")

    def test_pick_task_shapes(self):
        t = {"query": "q", "expected": {"judge": []}}
        self.assertIs(aigen.pick_task(t), t)
        self.assertEqual(aigen.pick_task([{"x": 1}, t])["query"], "q")
        self.assertIsNone(aigen.pick_task(["a", "b"]))
        self.assertIsNone(aigen.pick_task(None))

    def test_chat_raises_on_truncation(self):
        payload = {"choices": [{"message": {"content": "半截 JSON"},
                                "finish_reason": "length"}]}

        class R:
            def read(self):
                return json.dumps(payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch("aigen.urllib.request.urlopen", return_value=R()):
            with self.assertRaises(RuntimeError) as cm:
                aigen.chat("p", max_tokens=16)
        self.assertIn("截断", str(cm.exception))

    def test_generate_isolates_single_error(self):
        """单道题失败（含解析不出任务）不能拖垮整批。"""
        seq = {"n": 0}

        def fake_chat(prompt, timeout=None, max_tokens=None):
            seq["n"] += 1
            if seq["n"] <= 2:          # 第 1 道的两次尝试都只有推理
                return "我先想想，端点有 [\"/a\", \"/b\"]"
            return ('[{"id":"AI-9","name":"好题","query":"q",'
                    '"expected":{"judge":[]},"setup":{"code":""}}]')

        saved = []
        old = aigen.chat
        aigen.chat = fake_chat
        try:
            r = aigen.generate(2, "d", "light", "tool", ["tool"], [], [],
                               lambda t: (dict(t), ""),
                               lambda c, m: saved.append(c["id"]),
                               log=lambda m: None)
        finally:
            aigen.chat = old
        self.assertEqual(r["created"], ["AI-9"])
        self.assertEqual(len(r["errors"]), 1)
        self.assertEqual(saved, ["AI-9"])

    def test_coerce_answer_number_string_to_list(self):
        t = aigen.coerce_task({"timeout": 180, "expected": {"judge": [
            {"kind": "answer_number", "value": "[11, 520, 6]"}]}})
        self.assertEqual(t["expected"]["judge"][0]["value"], [11.0, 520.0, 6.0])

    def test_coerce_strips_workspace_prefix(self):
        t = aigen.coerce_task({"timeout": 180, "expected": {"judge": [
            {"kind": "sandbox_file_exists", "value": "/workspace/r.txt"},
            {"kind": "sandbox_file_contains", "value": "/workspace/r.txt",
             "any": ["OK"]}]}})
        js = t["expected"]["judge"]
        self.assertEqual(js[0]["value"], "r.txt")
        self.assertEqual(js[1]["value"], "r.txt")

    def test_coerce_drops_weak_judges(self):
        """llm_judge 不在白名单；latency_max 比任务超时还紧 → 冗余去掉。"""
        t = aigen.coerce_task(dict(GOOD))
        kinds = [j["kind"] for j in t["expected"]["judge"]]
        self.assertNotIn("llm_judge", kinds)
        self.assertNotIn("latency_max", kinds)
        self.assertIn("answer_number", kinds)

    def test_coerce_keeps_sane_latency(self):
        t = aigen.coerce_task({"timeout": 60, "expected": {"judge": [
            {"kind": "latency_max", "value": 600}]}})
        self.assertEqual(t["expected"]["judge"][0]["value"], 600)

    def test_coerce_drops_vacuous_answer_number(self):
        """没有任何数字的 answer_number 会空转（判分端 float 全失败→永远通过），必须丢弃。"""
        t = aigen.coerce_task({"timeout": 60, "expected": {"judge": [
            {"kind": "answer_number", "value": "无数字字段"}]}})
        self.assertEqual(t["expected"]["judge"], [])
        # 带单位的字符串仍能抽出数字 —— 保留（这是模型常见的表达偏差）
        t2 = aigen.coerce_task({"timeout": 60, "expected": {"judge": [
            {"kind": "answer_number", "value": "11 条、520 毫秒"}]}})
        self.assertEqual(t2["expected"]["judge"][0]["value"], [11.0, 520.0])

    def test_unique_id(self):
        self.assertEqual(aigen._unique_id("AI-001", set()), "AI-001")
        self.assertEqual(aigen._unique_id("AI-001", {"AI-001"}), "AI-001-2")
        self.assertEqual(aigen._unique_id("AI-001", {"AI-001", "AI-001-2"}), "AI-001-3")
        self.assertTrue(aigen._unique_id("中文标题", set()).startswith("AI-"))
        self.assertTrue(aigen._unique_id("bad id!", set()).strip())

    def test_prompt_contains_contract(self):
        p = aigen.build_prompt(1, "日志分析", "easy", "tool", ["tool"], ["已有题"])
        self.assertIn("answer_number", p)
        self.assertIn("setup.code", p)
        self.assertIn("已有题", p)


if __name__ == "__main__":
    unittest.main()
