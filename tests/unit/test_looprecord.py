# -*- coding: utf-8 -*-
"""4.2c-3：一键录制的纯逻辑单测。

不起通道、不跑题（切 LiteLLM 是全局动作，只能在真机验），只验证：
fixture 命名空间过滤、判据漂移比对、manifest 落档与归档、入口校验。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(_ROOT, "portal"))

import looprecord as lr  # noqa: E402


def _rec(label, turn=0, status=200):
    return {"fixture_version": 2, "label": label, "turn": turn,
            "meta": {"status": status},
            "request": {"messages": [{"role": "user", "content": "q"}]},
            "response": {"choices": [{"message": {"content": "a"}}]}}


class TestLoopRecord(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rec_")
        self.fix = os.path.join(self.d, "fixtures_ai")
        self.rec = os.path.join(self.d, "recordings")
        os.makedirs(self.fix)
        self._bak = (lr.FIX_DIR, lr.REC_DIR)
        lr.FIX_DIR, lr.REC_DIR = self.fix, self.rec

    def tearDown(self):
        lr.FIX_DIR, lr.REC_DIR = self._bak
        shutil.rmtree(self.d, ignore_errors=True)

    # ---------- fixture 命名空间 ----------
    def test_fixtures_of_filters_label(self):
        with open(os.path.join(self.fix, "rec_a.jsonl"), "w", encoding="utf-8") as f:
            for r in (_rec("ai-T-1", 0), _rec("ai-T-1", 1), _rec("tb2-x", 0)):
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        info = lr._fixtures_of("ai-T-1")
        self.assertEqual(info["records"], 2)
        self.assertEqual(info["files"], ["rec_a.jsonl"])
        self.assertEqual(len(info["md5"]["rec_a.jsonl"]), 32)

    def test_fixtures_of_empty_dir(self):
        info = lr._fixtures_of("ai-T-1")
        self.assertEqual(info["records"], 0)
        self.assertEqual(info["files"], [])

    # ---------- 判据漂移 ----------
    def test_drift_detects_flip(self):
        a = [{"kind": "tool_used", "pass": True}, {"kind": "answer_number", "pass": True}]
        b = [{"kind": "tool_used", "pass": True}, {"kind": "answer_number", "pass": False}]
        d = lr._drift(a, b)
        self.assertEqual(len(d), 1)
        self.assertEqual(d[0]["kind"], "answer_number")

    def test_drift_ignores_missing_side(self):
        a = [{"kind": "tool_used", "pass": True}]
        b = [{"kind": "answer_number", "pass": False}]
        self.assertEqual(lr._drift(a, b), [])

    def test_judge_pairs_shape(self):
        rec = {"judges": [{"kind": "tool_used", "pass": 1, "detail": "ok", "soft": False}]}
        p = lr._judge_pairs(rec)
        self.assertEqual(p, [{"kind": "tool_used", "pass": True, "detail": "ok"}])

    # ---------- manifest ----------
    def test_manifest_roundtrip(self):
        m = {"task_id": "T-1", "verdict": "OK", "recorded_at": "2026-11-19 20:00:00",
             "snapshot": {"digest": "abc"}, "replay": {"miss": 0, "hits": 7},
             "fixtures": {"records": 7}}
        p = lr._save_manifest(m)
        self.assertTrue(os.path.isfile(p))
        got = lr.manifest("T-1")
        self.assertEqual(got["verdict"], "OK")
        self.assertEqual(got["replay"]["miss"], 0)

    def test_load_all_latest_and_skip_gate(self):
        lr._save_manifest({"task_id": "T-1", "verdict": "MISS",
                           "recorded_at": "2026-11-19 10:00:00"})
        lr._save_manifest({"task_id": "T-1", "verdict": "OK",
                           "recorded_at": "2026-11-19 12:00:00"})
        lr._save_manifest({"task_id": "T-2", "verdict": "OK",
                           "recorded_at": "2026-11-19 11:00:00"})
        with open(os.path.join(self.rec, "gate_ai-T-9.json"), "w", encoding="utf-8") as f:
            json.dump({"task_id": "T-9", "digest": "x"}, f)
        ms = lr.load_all()
        self.assertEqual(set(ms), {"T-1", "T-2"})
        self.assertEqual(ms["T-1"]["verdict"], "OK")

    def test_archive_keep(self):
        import time as _t
        for i in range(4):
            lr._save_manifest({"task_id": "T-3", "verdict": "OK",
                               "recorded_at": "2026-11-19 0%d:00:00" % i})
            _t.sleep(0.01)
        files = [f for f in os.listdir(self.rec) if f.startswith("T-3_")]
        self.assertLessEqual(len(files), lr.KEEP + 1)   # 归档保留 KEEP 份（+ 主档）

    def test_safe_name(self):
        self.assertEqual(lr._safe("AI-001/a b"), "AI-001_a_b")

    def test_label_prefix(self):
        self.assertEqual(lr._label("AI-001"), "ai-AI-001")

    # ---------- 入口校验 ----------
    def test_start_rejects_without_judge(self):
        ok, err = lr.start({"id": "T-1", "expected": {"judge": []}})
        self.assertFalse(ok)
        self.assertIn("判据", err)

    def test_start_rejects_bad_task(self):
        ok, err = lr.start({"name": "x"})
        self.assertFalse(ok)
        self.assertIn("无效", err)

    def test_initial_state(self):
        st = lr.state()
        self.assertFalse(st["busy"])
        self.assertEqual(st["steps"], list(lr.STEPS))


if __name__ == "__main__":
    unittest.main()
