# -*- coding: utf-8 -*-
"""v4.3：bench_history 批次归档 / 对比 / 回归门禁 单测。"""
import json
import os
import shutil
import tempfile
import unittest

from tb2 import bench_history as bh


def mk_batch(tag, levels=None, channel="replay", node="10.0.2.10",
             rounds=1, reps=1, tasks=("t1", "t2")):
    """造一份最小可用 batch 报告（结构与 tb2/bench.py 输出一致）。"""
    levels = levels or [(1, 2.0, 0), (2, 3.5, 0)]
    result, med = [], {}
    for L, tput, inv in levels:
        lv = {"level": L, "rep": 1, "wall": round(120.0 / tput, 1),
              "n": 9, "trials": [], "throughput": tput,
              "trial_wall_avg": 50.0, "trial_wall_max": 90.0,
              "cpu": {"avg": 12.5, "p95": 40.0, "peak": 88.0},
              "invalid": inv}
        result.append(lv)
        med[str(L)] = {"reps": 1, "wall": lv["wall"], "throughput": tput,
                       "trial_wall_max": 90.0, "cpu": dict(lv["cpu"]),
                       "invalid": inv, "level": L, "verdict": "scaling"}
    return {"batch": tag, "started_at": "2026-11-19T01:00:00Z",
            "finished_at": "2026-11-19T02:00:00Z", "tasks": list(tasks),
            "rounds": rounds, "reps": reps, "levels": [l for l, _t, _i in levels],
            "trial_timeout": 2400, "channel": channel, "node": node,
            "cpu_source": "/proc/stat@%s" % node,
            "result": result, "medians": med}


class TestBenchHistory(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="bh_")
        self.idx = os.path.join(self.dir, "bench_index.jsonl")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_archive_idempotent(self):
        batch = mk_batch("b1")
        bh.archive(batch, self.idx)
        bh.archive(batch, self.idx)                 # 同 tag 再归档
        rows = bh.load_index(self.idx)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tag"], "b1")
        self.assertEqual(rows[0]["levels"]["2"]["throughput"], 3.5)

    def test_archive_from_path(self):
        p = os.path.join(self.dir, "tb2bench_x.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(mk_batch("fromfile"), f)
        rec = bh.archive(p, self.idx)
        self.assertEqual(rec["tag"], "fromfile")
        self.assertEqual(rec["n_tasks"], 2)

    def test_compare_delta(self):
        bh.archive(mk_batch("b1", [(1, 2.0, 0), (2, 4.0, 0)]), self.idx)
        bh.archive(mk_batch("b2", [(1, 2.4, 0), (2, 3.0, 0)]), self.idx)
        rows = bh.compare(bh.get_row("b1", self.idx), bh.get_row("b2", self.idx))
        by = {r["level"]: r for r in rows}
        self.assertEqual(by["1"]["delta_pct"], 20.0)        # 2.0 -> 2.4
        self.assertEqual(by["2"]["delta_pct"], -25.0)       # 4.0 -> 3.0
        self.assertFalse(by["1"]["missing"])

    def test_gate_pass(self):
        bh.archive(mk_batch("base"), self.idx)
        bh.archive(mk_batch("cur", [(1, 2.1, 0), (2, 3.4, 0)]), self.idx)
        res = bh.gate(bh.get_row("base", self.idx), bh.get_row("cur", self.idx))
        self.assertTrue(res["ok"], res["violations"])
        self.assertEqual(res["reason"], "OK")

    def test_gate_fail_on_throughput_drop(self):
        bh.archive(mk_batch("base"), self.idx)
        bh.archive(mk_batch("cur", [(1, 1.2, 0), (2, 3.5, 0)]), self.idx)  # L1 -40%
        res = bh.gate(bh.get_row("base", self.idx), bh.get_row("cur", self.idx),
                      max_drop=20.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "REGRESSION")
        self.assertTrue(any("L1" in v for v in res["violations"]))

    def test_gate_tolerates_small_drop(self):
        bh.archive(mk_batch("base"), self.idx)
        bh.archive(mk_batch("cur", [(1, 1.8, 0), (2, 3.5, 0)]), self.idx)  # L1 -10%
        res = bh.gate(bh.get_row("base", self.idx), bh.get_row("cur", self.idx),
                      max_drop=20.0)
        self.assertTrue(res["ok"], res["violations"])

    def test_gate_fail_on_invalid(self):
        bh.archive(mk_batch("base"), self.idx)
        bh.archive(mk_batch("cur", [(1, 2.0, 1), (2, 3.5, 0)]), self.idx)
        res = bh.gate(bh.get_row("base", self.idx), bh.get_row("cur", self.idx))
        self.assertFalse(res["ok"])
        self.assertTrue(any("invalid" in v for v in res["violations"]))

    def test_gate_refuses_config_mismatch(self):
        bh.archive(mk_batch("base", reps=1), self.idx)
        bh.archive(mk_batch("cur", reps=3), self.idx)
        res = bh.gate(bh.get_row("base", self.idx), bh.get_row("cur", self.idx))
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "CONFIG_MISMATCH")

    def test_gate_missing_batch(self):
        res = bh.gate(None, bh.get_row("nope", self.idx))
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "MISSING_BATCH")

    def test_previous_same_config_only(self):
        bh.archive(mk_batch("a", reps=1), self.idx)
        bh.archive(mk_batch("b", reps=3), self.idx)     # 不同口径
        bh.archive(mk_batch("c", reps=1), self.idx)
        prev = bh.previous("c", self.idx)
        self.assertEqual(prev["tag"], "a")

    def test_cli_gate_exit_code(self):
        bh.archive(mk_batch("base"), self.idx)
        bh.archive(mk_batch("cur", [(1, 1.0, 0), (2, 3.5, 0)]), self.idx)
        rc = bh.main(["--index", self.idx, "--gate", "--base", "base", "--cur", "cur"])
        self.assertEqual(rc, 1)
        rc2 = bh.main(["--index", self.idx, "--gate", "--base", "base", "--cur", "base"])
        self.assertEqual(rc2, 0)

    def test_cli_list_empty(self):
        self.assertEqual(bh.main(["--index", self.idx, "--list"]), 0)


if __name__ == "__main__":
    unittest.main()
