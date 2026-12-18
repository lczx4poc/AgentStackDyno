# -*- coding: utf-8 -*-
"""4.2c-3：入库单测。

只验证结构契约：判据门槛、跑过才算数、INVALID 拒收、套件幂等追加、
publish_meta 四件套（判据/稳定性/录制/首发布）。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(_ROOT, "portal"))

import publishing as pub  # noqa: E402


TASK = {
    "id": "T-1", "name": "日志统计", "level": "light", "type": "tool",
    "query": "统计 /workspace/a.log", "timeout": 120,
    "expected": {"behavior": ["读文件"], "judge": [
        {"kind": "tool_used", "value": "run_python"},
        {"kind": "answer_number", "value": 11}]},
    "ai_draft": True, "ai_meta": {"model": "agent-main"},
}

OK_MANIFEST = {"task_id": "T-1", "verdict": "OK", "verdict_reason": "回放零 miss",
               "attempts": 1, "recorded_at": "2026-11-19 20:00:00", "label": "ai-T-1",
               "replay": {"miss": 0, "hits": 7}, "fixtures": {"records": 7},
               "snapshot": {"digest": "abc123"}}


class TestPublishing(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="pub_")
        self.td = os.path.join(self.d, "tasks")
        self.sd = os.path.join(self.d, "suites")
        os.makedirs(self.td)
        os.makedirs(self.sd)
        self._bak = (pub.TASK_DIR, pub.SUITE_DIR)
        pub.TASK_DIR, pub.SUITE_DIR = self.td, self.sd
        self._write("T-1", TASK)

    def tearDown(self):
        pub.TASK_DIR, pub.SUITE_DIR = self._bak
        shutil.rmtree(self.d, ignore_errors=True)

    def _write(self, tid, obj):
        with open(os.path.join(self.td, tid + ".json"), "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)

    def _read(self, tid):
        with open(os.path.join(self.td, tid + ".json"), encoding="utf-8") as f:
            return json.load(f)

    # ---------- 门槛 ----------
    def test_reject_no_judge(self):
        t = dict(TASK)
        t["expected"] = {"judge": []}
        self._write("T-2", t)
        rc, r = pub.publish("T-2", manifest=OK_MANIFEST, dryrun_count=1)
        self.assertEqual(rc, 400)
        self.assertIn("判据", r["error"])

    def test_reject_not_run(self):
        rc, r = pub.publish("T-1", manifest=None, dryrun_count=0)
        self.assertEqual(rc, 400)
        self.assertIn("试跑", r["error"])

    def test_reject_invalid_recording(self):
        bad = json.loads(json.dumps(OK_MANIFEST))
        bad["verdict"] = "INVALID"
        rc, r = pub.publish("T-1", manifest=bad, dryrun_count=1)
        self.assertEqual(rc, 409)
        self.assertIn("INVALID", r["error"])

    def test_reject_missing_task(self):
        rc, r = pub.publish("NOPE", manifest=OK_MANIFEST, dryrun_count=1)
        self.assertEqual(rc, 404)

    def test_reject_bad_id(self):
        rc, r = pub.publish("../etc/passwd", manifest=OK_MANIFEST)
        self.assertEqual(rc, 400)

    # ---------- 转正 ----------
    def test_publish_success(self):
        rc, r = pub.publish("T-1", {"stability": {"verdict": "stable"}},
                            manifest=OK_MANIFEST, dryrun_count=2)
        self.assertEqual(rc, 200)
        t = self._read("T-1")
        self.assertNotIn("ai_draft", t)
        self.assertNotIn("ai_meta", t)
        self.assertEqual(t["origin"], "ai")
        pm = t["publish_meta"]
        self.assertEqual(pm["judges"], 2)
        self.assertEqual(pm["judge_kinds"], ["answer_number", "tool_used"])
        self.assertEqual(pm["suite"], "selfmade")
        self.assertEqual(pm["stability"]["verdict"], "stable")
        self.assertEqual(pm["recording"]["miss"], 0)
        self.assertEqual(pm["recording"]["snapshot_digest"], "abc123")
        self.assertTrue(pm["first_publish"])

    def test_publish_by_dryrun_only(self):
        rc, _ = pub.publish("T-1", manifest=None, dryrun_count=1)
        self.assertEqual(rc, 200)
        pm = self._read("T-1")["publish_meta"]
        self.assertIsNone(pm["recording"])

    # ---------- 套件 ----------
    def test_suite_idempotent(self):
        pub.publish("T-1", manifest=OK_MANIFEST, dryrun_count=1)
        pub.publish("T-1", manifest=OK_MANIFEST, dryrun_count=1)
        s = pub.load_suite()
        self.assertEqual(s["tasks"], ["T-1"])
        self.assertEqual(s["name"], pub.SUITE_NAME)

    def test_suite_append_and_remove(self):
        pub.add_to_suite("T-1")
        pub.add_to_suite("T-2")
        self.assertEqual(pub.load_suite()["tasks"], ["T-1", "T-2"])
        pub.remove_from_suite("T-1")
        self.assertEqual(pub.load_suite()["tasks"], ["T-2"])

    def test_republish_keeps_first_flag_false(self):
        pub.publish("T-1", manifest=OK_MANIFEST, dryrun_count=1)
        rc, _ = pub.publish("T-1", manifest=OK_MANIFEST, dryrun_count=1)
        self.assertEqual(rc, 200)
        self.assertFalse(self._read("T-1")["publish_meta"]["first_publish"])


if __name__ == "__main__":
    unittest.main()
