# -*- coding: utf-8 -*-
"""tb2.bench 纯逻辑单测（v4.2）：不碰网关、不碰 docker。
双模式：仓库内直接 `from tb2 import bench`；本地（无包结构）用 stub 导入文件。
"""
import importlib.util
import os
import sys
import types
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
try:
    from tb2 import bench  # 仓库内
except ImportError:
    _stub = types.ModuleType("tb2")
    _stub.__path__ = []
    _lc = types.ModuleType("tb2.llm_channel")
    _lc.REPO = "/repo"
    _lc.FIXTURES_DIR = "/fx"
    _stub.llm_channel = _lc
    sys.modules["tb2"] = _stub
    sys.modules["tb2.llm_channel"] = _lc
    _spec = importlib.util.spec_from_file_location(
        "tb2.bench", os.path.join(_HERE, "tb2_bench.py"))
    bench = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(bench)


class TestCpuUtil(unittest.TestCase):
    def test_basic(self):
        # total+100, idle+80 → util=0.2
        self.assertEqual(bench.cpu_util_from_snapshots((0, 0), (100, 80)), 0.2)
        # 全忙
        self.assertEqual(bench.cpu_util_from_snapshots((0, 0), (100, 0)), 1.0)
        # 全闲（含 iowait 计入 idle）
        self.assertEqual(bench.cpu_util_from_snapshots((0, 0), (100, 100)), 0.0)
        self.assertEqual(bench.cpu_util_from_snapshots((0, 0), (100, 95)), 0.05)
        # 无效窗口
        self.assertIsNone(bench.cpu_util_from_snapshots((10, 5), (10, 5)))
        # 负 delta（现实中不会出现）→ None
        self.assertIsNone(bench.cpu_util_from_snapshots((100, 90), (90, 100)))

    @unittest.skipUnless(os.path.exists("/proc/stat"), "非 Linux 无 /proc/stat")
    def test_snapshot_shape(self):
        t, i = bench._cpu_snapshot_local()
        self.assertGreater(t, 0)
        self.assertGreaterEqual(t, i)
        self.assertGreater(i, 0)

    def test_stats(self):
        s = bench.CPUSampler.stats([0.1] * 19 + [0.9])
        self.assertEqual(s["n"], 20)
        self.assertAlmostEqual(s["peak"], 0.9)
        self.assertAlmostEqual(s["p95"], 0.1)  # 19/20 都是 0.1
        self.assertAlmostEqual(s["avg"], 0.14)
        self.assertEqual(bench.CPUSampler.stats([])["n"], 0)


class TestPlateau(unittest.TestCase):
    def test_none_cases(self):
        self.assertIsNone(bench.plateau(None, {"wall": 10}))
        self.assertIsNone(bench.plateau({"wall": 10}, None))

    def test_scaling(self):
        prev = {"wall": 100, "throughput": 5, "cpu": {"p95": 0.5}}
        cur = {"wall": 60, "throughput": 8.5, "cpu": {"p95": 0.7}}
        self.assertEqual(bench.plateau(prev, cur), "scaling")

    def test_wall_plateau_no_cpu(self):
        # 墙钟降幅<5%、吞吐增幅≥5%、p95 未超 90% → wall-plateau 不加 +cpu-ceiling
        prev = {"wall": 100, "throughput": 9, "cpu": {"p95": 0.8}}
        cur = {"wall": 97, "throughput": 10.0, "cpu": {"p95": 0.85}}
        self.assertEqual(bench.plateau(prev, cur), "wall-plateau")

    def test_cpu_ceiling(self):
        # 墙钟降幅<5%、吞吐增幅≥5%、p95>90% → wall-plateau+cpu-ceiling
        prev = {"wall": 100, "throughput": 9, "cpu": {"p95": 0.88}}
        cur = {"wall": 98, "throughput": 9.5, "cpu": {"p95": 0.95}}
        self.assertEqual(bench.plateau(prev, cur), "wall-plateau+cpu-ceiling")

    def test_throughput_plateau(self):
        # 墙钟降幅≥5%（不触发 wall 平台）、吞吐增幅<5% → throughput-plateau
        prev = {"wall": 50, "throughput": 10, "cpu": {"p95": 0.7}}
        cur = {"wall": 40, "throughput": 10.2, "cpu": {"p95": 0.75}}
        self.assertEqual(bench.plateau(prev, cur), "throughput-plateau")


class TestWorklist(unittest.TestCase):
    def test_rounds(self):
        tasks = ["a", "b", "c"]
        w = bench.build_worklist(tasks, 2)
        self.assertEqual(len(w), 6)
        self.assertEqual([x[0] for x in w], ["a", "b", "c", "a", "b", "c"])
        self.assertEqual([x[1] for x in w], [0, 1, 2, 3, 4, 5])


class TestMedianLevel(unittest.TestCase):
    def test_median_aggregates(self):
        """3 次重复取中位数：wall/throughput/cpu 各分量取中位，invalid 累加。"""
        def rep(wall, tp, avg, p95, peak, invalid):
            return {"wall": wall, "throughput": tp, "trial_wall_max": wall,
                    "invalid": invalid,
                    "cpu": {"avg": avg, "p95": p95, "peak": peak}}
        reps = [rep(100, 5.0, 0.10, 0.30, 0.50, 0),
                rep(120, 4.5, 0.12, 0.35, 0.60, 1),
                rep(300, 2.0, 0.30, 0.80, 0.95, 0)]
        m = bench._median_level(reps)
        self.assertEqual(m["reps"], 3)
        self.assertEqual(m["wall"], 120)
        self.assertEqual(m["throughput"], 4.5)
        self.assertEqual(m["cpu"]["avg"], 0.12)
        self.assertEqual(m["cpu"]["p95"], 0.35)
        self.assertEqual(m["cpu"]["peak"], 0.60)
        self.assertEqual(m["invalid"], 1)

    def test_median_chain_verdict(self):
        """中位数链上的平台期判定：wall 降幅<5% 且吞吐增幅<5% → 组合判定。"""
        prev = {"wall": 100, "throughput": 10.0, "cpu": {"p95": 0.6}}
        cur = {"wall": 99, "throughput": 10.2, "cpu": {"p95": 0.65}}
        self.assertEqual(bench.plateau(prev, cur), "wall+throughput-plateau")


class TestRunLevel(unittest.TestCase):
    def test_parallel_speedup_and_tags(self):
        """2 档位跑 4 个假 trial：tag 唯一、并发生效（总墙钟≈单 trial 而非 4x）。"""
        calls = []

        def fake_run(task, tag, log, node="10.0.2.10", channel="replay"):
            calls.append(tag)
            import time as _t
            _t.sleep(0.5)
            return {"task": task, "tag": tag, "rc": 0, "wall": 0.5,
                    "reward": "1", "valid": True, "miss": 0, "hits": 7,
                    "agent_turns": 5, "orch_thread_id": "x"}

        with mock.patch.object(bench, "_run_trial", fake_run):
            lv = bench.run_level(2, 1, 1, [("a", 0), ("b", 1), ("c", 2), ("d", 3)],
                                 lambda m: None)
        self.assertEqual(lv["n"], 4)
        self.assertEqual(len(set(calls)), 4)
        # 4 个 0.5s 任务 / 2 worker ≈ 1s；串行要 2s
        self.assertLess(lv["wall"], 1.8)
        self.assertEqual(lv["throughput"], round(4 / (lv["wall"] / 60.0), 3))
        # trial 均带档位 worker 前缀
        for t in lv["trials"]:
            self.assertRegex(t["tag"], r"^c2w[01]_\d+$")


if __name__ == "__main__":
    unittest.main()
