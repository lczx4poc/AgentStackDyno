#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.2：tb2.matrix 纯逻辑单测（不触真库；usage_for_window 打桩）。"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tb2 import matrix as m  # noqa: E402


class TestMatrix(unittest.TestCase):

    def test_parse_tstart(self):
        self.assertEqual(m.parse_tstart("2026-10-31T04:05:15Z"),
                         datetime(2026, 10, 31, 4, 5, 15))
        self.assertEqual(m.parse_tstart("2026-10-31 04:05:15+00:00"),
                         datetime(2026, 10, 31, 4, 5, 15))
        self.assertIsNone(m.parse_tstart("20261031_040515"))
        self.assertIsNone(m.parse_tstart(""))
        self.assertIsNone(m.parse_tstart(None))

    def test_windows_of_margin(self):
        reports = {("a", "agent"): {"task": "a", "mode": "agent", "file_ts": "20261031_120000",
                                    "wall": 200.0, "t_start": "2026-10-31T04:00:00Z",
                                    "turns": 8, "reward": "1"},
                   ("b", "oracle"): {"task": "b", "mode": "oracle", "file_ts": "20261031_120001",
                                     "wall": 30.0, "t_start": "2026-10-31T04:05:00Z",
                                     "reward": "1"}}
        wins = m.windows_of(reports)
        self.assertEqual(len(wins), 1)          # oracle 不进窗口
        task, rec, s, e = wins[0]
        self.assertEqual(task, "a")
        self.assertEqual(s, datetime(2026, 10, 31, 4, 0, 0))   # 真实区间不扩边
        self.assertEqual(e, datetime(2026, 10, 31, 4, 3, 20))  # +200s
        qs, qe = m.padded(wins[0])                              # 查询窗才扩边
        self.assertEqual(qs, datetime(2026, 10, 31, 3, 59, 50))
        self.assertEqual(qe, datetime(2026, 10, 31, 4, 4, 5))

    def test_overlap_touch_not_flagged(self):
        """串行衔接（前一题结束=后一题开始，实跑形态）不算重叠。"""
        base = datetime(2026, 10, 31, 4, 0, 0)
        wins = [("a", {}, base, base + timedelta(seconds=300)),
                ("b", {}, base + timedelta(seconds=300), base + timedelta(seconds=600))]
        self.assertEqual(m.overlap_map(wins), {})

    def test_overlap(self):
        base = datetime(2026, 10, 31, 4, 0, 0)
        wins = [("a", {}, base, base + timedelta(seconds=300)),
                ("b", {}, base + timedelta(seconds=100), base + timedelta(seconds=200)),
                ("c", {}, base + timedelta(seconds=400), base + timedelta(seconds=500))]
        ov = m.overlap_map(wins)
        self.assertTrue(ov.get("a") and ov.get("b"))
        self.assertNotIn("c", ov)

    def test_build_with_stub_usage(self):
        reports = {("t1", "agent"): {"task": "t1", "mode": "agent", "file_ts": "20261031_120000",
                                     "wall": 100.0, "t_start": "2026-10-31T04:00:00Z",
                                     "turns": 5, "reward": "1"},
                   ("t2", "oracle"): {"task": "t2", "mode": "oracle", "file_ts": "20261031_120001",
                                      "wall": 40.0, "t_start": "2026-10-31T04:10:00Z",
                                      "reward": "1"},
                   ("t3", "agent"): {"task": "t3", "mode": "agent", "file_ts": "20261031_120002",
                                     "wall": 60.0, "t_start": None, "reward": "0"}}
        orig = m.usage_for_window
        m.usage_for_window = lambda s, e, timeout=20: {
            "calls": 3, "prompt_tokens": 900, "completion_tokens": 100,
            "llm_ms": 20000, "max_ms": 9000}
        try:
            out = m.build(reports=reports, probe_db=False)
        finally:
            m.usage_for_window = orig
        self.assertTrue(out["ok"])
        rows = {r["task"]: r for r in out["rows"]}
        self.assertEqual(rows["t1"]["calls"], 3)
        self.assertEqual(rows["t1"]["total_tokens"], 1000)
        self.assertEqual(rows["t1"]["llm_sec"], 20.0)
        self.assertEqual(rows["t1"]["avg_ms"], 6666)
        self.assertEqual(rows["t1"]["overlap"], 0)
        self.assertNotIn("calls", rows["t2"])                # oracle 行无用用量字段
        self.assertIsNone(rows["t3"]["calls"])               # 无 t_start → 无归因
        s = out["summary"]
        self.assertEqual(s["agent_rows"], 2)
        self.assertEqual(s["agent_with_usage"], 1)
        self.assertEqual(s["total_tokens"], 1000)
        self.assertEqual(s["mean_tokens_per_task"], 1000)
        self.assertEqual(s["mean_llm_ratio"], 0.2)

    def test_build_db_down(self):
        """探测失败（首窗返回 None）→ db_ready=False，rows 用量降级为 null。"""
        orig = m.usage_for_window
        m.usage_for_window = lambda s, e, timeout=20: None
        try:
            out = m.build(reports={("x", "agent"): {
                "task": "x", "mode": "agent", "file_ts": "20261031_120000",
                "wall": 50.0, "t_start": "2026-10-31T04:00:00Z", "reward": "1"}},
                probe_db=True)
        finally:
            m.usage_for_window = orig
        self.assertFalse(out["db_ready"])
        self.assertIsNone(out["rows"][0]["calls"])

    def test_reward_kept_as_string(self):
        """reward 保持字符串口径（'1'），前端 Number() 强转显示。"""
        out = m.build(reports={("y", "agent"): {
            "task": "y", "mode": "agent", "file_ts": "20261031_120000",
            "wall": 50.0, "t_start": "2026-10-31T04:00:00Z", "reward": "1"}},
            probe_db=False)
        self.assertEqual(out["rows"][0]["reward"], "1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
