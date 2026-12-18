# -*- coding: utf-8 -*-
"""单测：gate.latest_report 通道过滤。控制节点无 pytest，用 unittest。"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tb2 import gate  # noqa: E402


def _write_report(d, task, ts, mode="agent", channel=None, reward="1"):
    rec = {"mode": mode, "reward": reward, "wall": 100.0}
    if channel is not None:
        rec["llm_channel"] = channel
    p = os.path.join(gate.REPORT_DIR, "tb2_%s_%s.json" % (task, ts))
    json.dump(rec, open(p, "w", encoding="utf-8"))
    return p


class TestLatestReportChannel(unittest.TestCase):
    def setUp(self):
        self._olddir = gate.REPORT_DIR
        gate.REPORT_DIR = tempfile.mkdtemp(prefix="tb2gate_t_")

    def tearDown(self):
        gate.REPORT_DIR = self._olddir

    def test_replay_report_skipped(self):
        _write_report(None, "t1", "20261101_100000", channel="replay", reward="0")
        _write_report(None, "t1", "20261101_090000", channel="real", reward="1")
        d, p = gate.latest_report("t1", "agent")
        self.assertIsNotNone(d)
        self.assertEqual(d["reward"], "1")
        self.assertTrue("090000" in p)

    def test_no_real_report_returns_none(self):
        _write_report(None, "t2", "20261101_100000", channel="replay", reward="0")
        d, p = gate.latest_report("t2", "agent")
        self.assertIsNone(d)
        self.assertIsNone(p)

    def test_legacy_report_without_field_treated_real(self):
        _write_report(None, "t3", "20261101_100000", channel=None, reward="1")
        d, _ = gate.latest_report("t3", "agent")
        self.assertIsNotNone(d)

    def test_mode_mismatch_still_filtered(self):
        _write_report(None, "t4", "20261101_100000", mode="oracle", channel="real")
        d, _ = gate.latest_report("t4", "agent")
        self.assertIsNone(d)

    def test_check_passes_with_replay_pollution(self):
        # 场景复现：replay 烟囱 reward=0 时间上更新，
        # real 锚点 reward=1 稍旧 —— 修复后 gate 应 PASS。
        _write_report(None, "t5", "20261101_100000", channel="replay", reward="0")
        _write_report(None, "t5", "20261101_090000", channel="real", reward="1")
        base = os.path.join(gate.REPORT_DIR, "baseline.json")
        json.dump({"oracle": {}, "agent": {"t5": "1"}, "agent_sec": {}},
                  open(base, "w", encoding="utf-8"))
        checked, reg = gate.check(base)
        self.assertEqual(checked, 1)
        self.assertEqual(reg, [])

    def test_check_fails_on_real_regression(self):
        _write_report(None, "t6", "20261101_100000", channel="real", reward="0")
        base = os.path.join(gate.REPORT_DIR, "baseline.json")
        json.dump({"oracle": {}, "agent": {"t6": "1"}, "agent_sec": {}},
                  open(base, "w", encoding="utf-8"))
        _, reg = gate.check(base)
        self.assertEqual(len(reg), 1)


if __name__ == "__main__":
    unittest.main()
