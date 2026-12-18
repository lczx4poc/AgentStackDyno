#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.2 tb2.llm_channel / tb2.run 回放门禁 单元测试（纯逻辑，零 DB/零 systemctl）"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tb2 import llm_channel  # noqa: E402
from tb2.run import _mock_stats_delta  # noqa: E402

YAML_TMPL = """model_list:
  - model_name: agent-main
    litellm_params:
      model: openai/agent-main
      api_base:  %s
      api_key: os.environ/OPENAI_API_KEY
"""


class TestMockStatsDelta(unittest.TestCase):
    def test_delta_basic(self):
        before = {"hits": 10, "miss": 0, "exact": 8, "skeleton": 2, "deep": 0}
        after = {"hits": 25, "miss": 3, "exact": 20, "skeleton": 2, "deep": 3}
        d = _mock_stats_delta(before, after)
        self.assertEqual(d["miss"], 3)
        self.assertEqual(d["hits"], 15)

    def test_delta_zero(self):
        before = {"hits": 5, "miss": 0, "exact": 5, "skeleton": 0, "deep": 0}
        self.assertEqual(_mock_stats_delta(before, dict(before)),
                         {k: 0 for k in before})

    def test_delta_missing_keys(self):
        d = _mock_stats_delta({}, {"miss": 2})
        self.assertEqual(d["miss"], 2)


class TestConfLineLevel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False)
        self.tmp.write(
            "[ssh]\nuser = root\nport = 22\n\n"
            "[orchestrator]\nmodel_name = agent-main\ninference_mode = real\n"
            "tb2_llm_channel = real\n\n"
            "[langfuse]\norigin = http://10.0.2.13:3000\n")
        self.tmp.close()
        self._p1 = mock.patch.object(llm_channel, "CONF", self.tmp.name)
        self._p1.start()
        self.addCleanup(self._p1.stop)
        self.addCleanup(lambda: os.unlink(self.tmp.name))

    def test_conf_get(self):
        self.assertEqual(llm_channel.conf_get("inference_mode"), "real")
        self.assertEqual(llm_channel.conf_get("tb2_llm_channel"), "real")
        self.assertEqual(llm_channel.conf_get("not_exist", "dft"), "dft")

    def test_conf_set_replace_keeps_format(self):
        llm_channel.conf_set("tb2_llm_channel", "record")
        txt = open(self.tmp.name, encoding="utf-8").read()
        self.assertIn("tb2_llm_channel = record", txt)
        # 其他段与键不动
        self.assertIn("inference_mode = real", txt)
        self.assertIn("origin = http://10.0.2.13:3000", txt)
        self.assertEqual(llm_channel.conf_get("tb2_llm_channel"), "record")

    def test_conf_set_insert_at_section_end(self):
        llm_channel.conf_set("tb2_real_base", "http://10.0.2.50:8001/v1")
        txt = open(self.tmp.name, encoding="utf-8").read()
        lines = txt.splitlines()
        i_mode = next(i for i, l in enumerate(lines) if "inference_mode" in l)
        i_new = next(i for i, l in enumerate(lines) if "tb2_real_base" in l)
        i_lf = next(i for i, l in enumerate(lines) if l.strip() == "[langfuse]")
        # 插在 [orchestrator] 段内（langfuse 段之前）
        self.assertTrue(i_mode < i_new < i_lf)
        self.assertEqual(llm_channel.conf_get("tb2_real_base"),
                         "http://10.0.2.50:8001/v1")


class TestYamlApiBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
        self.tmp.write(YAML_TMPL % "http://10.0.2.50:8001/v1")
        self.tmp.close()
        self._p = mock.patch.object(llm_channel, "LITELLM_CFG", self.tmp.name)
        self._p.start()
        self.addCleanup(self._p.stop)
        self.addCleanup(lambda: os.unlink(self.tmp.name))
        bak = self.tmp.name + ".bak_tb2"
        if os.path.exists(bak):
            os.unlink(bak)
        self.addCleanup(lambda: os.path.exists(bak) and os.unlink(bak))

    def test_read(self):
        self.assertEqual(llm_channel.yaml_api_base(), "http://10.0.2.50:8001/v1")

    def test_set_and_backup(self):
        llm_channel.set_yaml_api_base("http://127.0.0.1:9302/v1")
        self.assertEqual(llm_channel.yaml_api_base(), "http://127.0.0.1:9302/v1")
        bak = self.tmp.name + ".bak_tb2"
        self.assertTrue(os.path.exists(bak))
        self.assertIn("http://10.0.2.50:8001/v1", open(bak, encoding="utf-8").read())
        # 再切一次：备份保持首切内容（真实 base 零漂移）
        llm_channel.set_yaml_api_base("http://127.0.0.1:9301/v1")
        self.assertIn("http://10.0.2.50:8001/v1", open(bak, encoding="utf-8").read())


class TestConsistent(unittest.TestCase):
    def test_real(self):
        st = {"channel": "real", "yaml_base": "http://10.0.2.50:8001/v1",
              "real_base": "http://10.0.2.50:8001/v1",
              "recorder": {"ok": False}, "mock": {"ok": False}}
        self.assertTrue(llm_channel.consistent(st))
        st["yaml_base"] = "http://127.0.0.1:9302/v1"
        self.assertFalse(llm_channel.consistent(st))  # yaml 在通道地址上必不一致
        st["real_base"] = ""
        st["yaml_base"] = "http://10.0.2.50:8001/v1"
        # 未登记快照 + yaml 不在通道地址 = 初始 real 态，视为一致
        self.assertTrue(llm_channel.consistent(st))

    def test_record(self):
        st = {"channel": "record", "yaml_base": llm_channel.RECORDER_BASE,
              "real_base": "http://10.0.2.50:8001/v1",
              "recorder": {"ok": True}, "mock": {"ok": False}}
        self.assertTrue(llm_channel.consistent(st))
        st["recorder"] = {"ok": False}
        self.assertFalse(llm_channel.consistent(st))

    def test_replay(self):
        st = {"channel": "replay", "yaml_base": llm_channel.MOCK_BASE,
              "real_base": "http://10.0.2.50:8001/v1",
              "recorder": {"ok": False}, "mock": {"ok": True, "fixtures": 3}}
        self.assertTrue(llm_channel.consistent(st))
        st["mock"] = {"ok": False}
        self.assertFalse(llm_channel.consistent(st))

    def test_unknown_channel(self):
        st = {"channel": "bogus", "yaml_base": "", "real_base": "",
              "recorder": {}, "mock": {}}
        self.assertFalse(llm_channel.consistent(st))


class TestEnsureRealBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.mkdtemp()
        self.conf = os.path.join(td, "a.conf")
        self.yaml = os.path.join(td, "a.yaml")
        open(self.conf, "w").write("[orchestrator]\n")
        self._pc = mock.patch.object(llm_channel, "CONF", self.conf)
        self._py = mock.patch.object(llm_channel, "LITELLM_CFG", self.yaml)
        self._pc.start(); self._py.start()
        self.addCleanup(self._pc.stop); self.addCleanup(self._py.stop)

    def test_register_from_real_yaml(self):
        open(self.yaml, "w").write(YAML_TMPL % "http://10.0.2.50:8001/v1")
        real = llm_channel.ensure_real_base()
        self.assertEqual(real, "http://10.0.2.50:8001/v1")
        self.assertEqual(llm_channel.conf_get("tb2_real_base"), real)

    def test_refuse_channel_addr(self):
        open(self.yaml, "w").write(YAML_TMPL % llm_channel.RECORDER_BASE)
        with self.assertRaises(RuntimeError):
            llm_channel.ensure_real_base()
        open(self.yaml, "w").write(YAML_TMPL % llm_channel.MOCK_BASE)
        with self.assertRaises(RuntimeError):
            llm_channel.ensure_real_base()

    def test_registered_wins(self):
        open(self.conf, "w").write(
            "[orchestrator]\ntb2_real_base = http://10.0.2.50:8001/v1\n")
        open(self.yaml, "w").write(YAML_TMPL % llm_channel.RECORDER_BASE)
        self.assertEqual(llm_channel.ensure_real_base(),
                         "http://10.0.2.50:8001/v1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
