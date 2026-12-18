#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.channel 配置 + tb2.gate --from-reports 单测（v4.2，roadmap 4.2c）。"""
import json
import os
import sys
import tempfile
import unittest

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _REPO)

try:
    import tb2.channel as channel
    import tb2.gate as gate
except ModuleNotFoundError:  # 本地平铺副本（tb2_channel.py / tb2_gate.py）
    import importlib.util as _ilu
    _here = os.path.dirname(os.path.abspath(__file__))

    def _load(name, flat):
        p = os.path.join(_here, flat)
        if not os.path.exists(p):
            p = os.path.join(os.path.dirname(_here), flat)
        spec = _ilu.spec_from_file_location(name, p)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    channel = _load("channel", "tb2_channel.py")
    gate = _load("gate", "tb2_gate.py")


class ChannelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tb2chan_")
        self.old_path = channel.PATH
        channel.PATH = os.path.join(self.tmp, "channel.json")

    def tearDown(self):
        channel.PATH = self.old_path

    def test_load_defaults_when_missing(self):
        self.assertFalse(os.path.exists(channel.PATH))
        cfg = channel.load()
        self.assertEqual(cfg, channel.DEFAULTS)
        self.assertEqual(cfg["tasks_dir"], "/home/tb2")

    def test_save_load_roundtrip_and_whitelist(self):
        data = channel.save({"tasks_dir": "/data/tb2", "hack": "x",
                             "verify_poll": ""})
        self.assertNotIn("hack", data)
        self.assertEqual(data["verify_poll"], "")
        self.assertEqual(json.load(open(channel.PATH, encoding="utf-8"))["tasks_dir"],
                         "/data/tb2")
        cfg = channel.load()
        self.assertEqual(cfg["tasks_dir"], "/data/tb2")
        self.assertEqual(cfg["uvbin"], channel.DEFAULTS["uvbin"])

    def test_blank_value_falls_back_to_default(self):
        channel.save({"tasks_dir": "  "})
        self.assertEqual(channel.load()["tasks_dir"], channel.DEFAULTS["tasks_dir"])

    def test_envmap_omits_empty(self):
        channel.save({"tasks_dir": "/data/tb2", "verify_poll": ""})
        env = channel.envmap()
        self.assertEqual(env.get("TB2_TASKS"), "/data/tb2")
        self.assertNotIn("TB2_VERIFY_POLL", env)
        self.assertIn("TB2_SOLVE_POLL", env)

    def test_envmap_verify_poll_set(self):
        channel.save({"verify_poll": "700"})
        self.assertEqual(channel.envmap().get("TB2_VERIFY_POLL"), "700")


class GateFromReportsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tb2gate_")
        self.old_report_dir = gate.REPORT_DIR
        gate.REPORT_DIR = self.tmp

    def tearDown(self):
        gate.REPORT_DIR = self.old_report_dir

    @staticmethod
    def _w(task, ts, mode, reward, wall=None):
        rec = {"task": task, "mode": mode, "reward": reward}
        if wall is not None:
            rec["wall"] = wall
        p = os.path.join(gate.REPORT_DIR, "tb2_%s_%s.json" % (task, ts))
        json.dump(rec, open(p, "w", encoding="utf-8"))

    def test_collect_all_tasks_latest_by_filename(self):
        # 同题两份 oracle 报告：文件名时间戳新的生效（mtime 同值坑的防线）
        self._w("t-one", "20261030_000001", "oracle", "0")
        self._w("t-one", "20261031_000002", "oracle", "1")
        self._w("t-two", "20261031_000003", "agent", "0", wall=123.4)
        base = gate.collect_baseline_reports()
        self.assertEqual(base["oracle"], {"t-one": "1"})
        self.assertEqual(base["agent"], {"t-two": "0"})
        self.assertEqual(base["agent_sec"], {"t-two": 123.4})
        self.assertTrue(base["updated_from"]["t-one"].endswith("20261031_000002.json"))

    def test_collect_tasks_filter(self):
        self._w("a", "20261031_000001", "oracle", "1")
        self._w("b", "20261031_000002", "oracle", "1")
        base = gate.collect_baseline_reports(tasks=["a"])
        self.assertEqual(base["oracle"], {"a": "1"})

    def test_collect_mode_mismatched_report_ignored(self):
        # 只有 agent 报告的题，oracle 侧不收（latest_report 按 mode 过滤）
        self._w("c", "20261031_000001", "agent", "1")
        base = gate.collect_baseline_reports()
        self.assertEqual(base["oracle"], {})
        self.assertEqual(base["agent"], {"c": "1"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
