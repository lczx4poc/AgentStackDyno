#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.gate 单测（v4.2）。"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import tb2.gate as gate  # 主干树上的包形态
except ModuleNotFoundError:  # 本地平铺副本（tb2_gate.py）
    import importlib.util as _ilu
    _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tb2_gate.py")
    _spec = _ilu.spec_from_file_location("gate", _p)
    gate = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(gate)


class Tb2GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tb2gate_")
        self.old_report_dir = gate.REPORT_DIR
        gate.REPORT_DIR = self.tmp

    def tearDown(self):
        gate.REPORT_DIR = self.old_report_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _report(self, task, mode, reward, ts="20261031_000000"):
        rec = {"task": task, "mode": mode, "reward": str(reward),
               "wall": 12.3, "passed": str(reward) == "1"}
        p = os.path.join(self.tmp, "tb2_%s_%s.json" % (task, ts))
        json.dump(rec, open(p, "w", encoding="utf-8"))
        return p

    def test_check_no_regression(self):
        self._report("alpha", "oracle", 1, ts="20261031_000001")
        self._report("alpha", "agent", 1, ts="20261031_000002")
        base = {"oracle": {"alpha": "1"}, "agent": {"alpha": "1"}}
        bp = os.path.join(self.tmp, "baseline_tb2.json")
        json.dump(base, open(bp, "w", encoding="utf-8"))
        checked, regs = gate.check(bp)
        self.assertEqual((checked, regs), (2, []))

    def test_check_regression_detected(self):
        # 基线 1，最新报告 0 -> 回归
        self._report("beta", "oracle", 1, ts="20261031_000000")
        self._report("beta", "oracle", 0, ts="20261031_010000")
        bp = os.path.join(self.tmp, "baseline_tb2.json")
        json.dump({"oracle": {"beta": "1"}}, open(bp, "w", encoding="utf-8"))
        checked, regs = gate.check(bp, modes=("oracle",))
        self.assertEqual(checked, 1)
        self.assertEqual(len(regs), 1)
        self.assertEqual(regs[0][:2], ("oracle", "beta"))

    def test_check_missing_report_counts_as_regression(self):
        bp = os.path.join(self.tmp, "baseline_tb2.json")
        json.dump({"agent": {"gamma": "1"}}, open(bp, "w", encoding="utf-8"))
        checked, regs = gate.check(bp, modes=("agent",))
        self.assertEqual(checked, 1)
        self.assertIsNone(regs[0][3])

    def test_baseline_zero_not_anchored(self):
        # 基线为 0 的题只是登记，不设回归锚
        self._report("delta", "oracle", 0)
        bp = os.path.join(self.tmp, "baseline_tb2.json")
        json.dump({"oracle": {"delta": "0"}}, open(bp, "w", encoding="utf-8"))
        checked, regs = gate.check(bp, modes=("oracle",))
        self.assertEqual((checked, regs), (0, []))

    def test_latest_report_picks_newest_same_mode(self):
        self._report("eps", "oracle", 0, ts="20261031_000000")
        self._report("eps", "oracle", 1, ts="20261031_020000")
        self._report("eps", "agent", 1, ts="20261031_010000")
        d, p = gate.latest_report("eps", "oracle")
        self.assertEqual(d["reward"], "1")
        d2, _ = gate.latest_report("eps", "agent")
        self.assertEqual(d2["mode"], "agent")


if __name__ == "__main__":
    unittest.main()
