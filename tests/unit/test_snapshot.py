# -*- coding: utf-8 -*-
"""4.2c-3：环境快照单测。

不触网、不读真实系统配置：全部用临时文件伪造 conf / graph.py / mcp_config.json /
litellm yaml，验证「采集什么、怎么摘要、怎么判不一致、密钥是否泄漏」。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(_ROOT, "portal"))

import snapshot  # noqa: E402

CONF = """[orchestrator]
model_name = agent-main
max_tool_rounds = 20
openai_api_key = sk-secret-orch
[gateway]
LLM_UPSTREAM_MODEL = your-model-name
LLM_UPSTREAM_BASE = http://user:pw@10.0.2.50:8001/v1
LLM_UPSTREAM_KEY = sk-secret-gw
"""

GRAPH = """import os
TOOLS = [run_python, read_file, write_file] + MCP_TOOLS
"""

MCP = json.dumps({"fs": {"command": "x"}, "kb": {"command": "y"}})

YAML = """model_list:
  - model_name: agent-main
    litellm_params:
      model: openai/your-model-name
      api_base:  http://10.0.2.50:8001/v1
      api_key: sk-secret-litellm
"""

TASK = {
    "id": "T-1", "name": "日志统计",
    "query": "统计 /workspace/a.log",
    "expected": {"judge": [{"kind": "tool_used", "value": "run_python"},
                           {"kind": "answer_number", "value": 11}]},
    "setup": {"code": "open('/workspace/a.log','w').write('x')"},
}


class TestSnapshot(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="snap_")
        self.p_conf = os.path.join(self.d, "agentstack.conf")
        self.p_graph = os.path.join(self.d, "graph.py")
        self.p_mcp = os.path.join(self.d, "mcp_config.json")
        self.p_yaml = os.path.join(self.d, "config.yaml")
        open(self.p_conf, "w", encoding="utf-8").write(CONF)
        open(self.p_graph, "w", encoding="utf-8").write(GRAPH)
        open(self.p_mcp, "w", encoding="utf-8").write(MCP)
        open(self.p_yaml, "w", encoding="utf-8").write(YAML)
        self._bak = (snapshot.CONF, snapshot.GRAPH_PY, snapshot.MCP_JSON, snapshot.LITELLM_CFG)
        snapshot.CONF = self.p_conf
        snapshot.GRAPH_PY = self.p_graph
        snapshot.MCP_JSON = self.p_mcp
        snapshot.LITELLM_CFG = self.p_yaml

    def tearDown(self):
        (snapshot.CONF, snapshot.GRAPH_PY, snapshot.MCP_JSON, snapshot.LITELLM_CFG) = self._bak
        shutil.rmtree(self.d, ignore_errors=True)

    def test_components_basic(self):
        c = snapshot.components(TASK)
        self.assertEqual(c["model_alias"], "agent-main")
        self.assertEqual(c["upstream"]["model"], "your-model-name")
        self.assertEqual(c["max_tool_rounds"], 20)
        self.assertEqual(c["judges"]["count"], 2)
        self.assertEqual(c["judges"]["kinds"], ["answer_number", "tool_used"])
        self.assertTrue(c["setup"]["present"])

    def test_upstream_creds_stripped(self):
        c = snapshot.components(TASK)
        self.assertEqual(c["upstream"]["base"], "http://10.0.2.50:8001/v1")

    def test_no_secret_leak(self):
        blob = json.dumps(snapshot.capture(TASK), ensure_ascii=False)
        for bad in ("sk-secret", "user:pw@"):
            self.assertNotIn(bad, blob)

    def test_tools_union(self):
        c = snapshot.components(TASK)
        self.assertEqual(c["tools"]["names"], ["fs", "kb", "read_file", "run_python", "write_file"])
        self.assertEqual(c["tools"]["count"], 5)

    def test_digest_stable_and_sensitive(self):
        a = snapshot.capture(TASK)
        b = snapshot.capture(TASK)
        self.assertEqual(a["digest"], b["digest"])
        open(self.p_conf, "w", encoding="utf-8").write(CONF.replace("max_tool_rounds = 20",
                                                                    "max_tool_rounds = 8"))
        c = snapshot.capture(TASK)
        self.assertNotEqual(a["digest"], c["digest"])
        cmp_ = snapshot.compare(a, c)
        self.assertFalse(cmp_["same"])
        self.assertIn("max_tool_rounds", [x["key"] for x in cmp_["diff"]])

    def test_judge_change_detected(self):
        a = snapshot.capture(TASK)
        t2 = json.loads(json.dumps(TASK))
        t2["expected"]["judge"].append({"kind": "latency_max", "value": 60})
        c = snapshot.capture(t2)
        self.assertFalse(snapshot.compare(a, c)["same"])

    def test_setup_change_detected(self):
        a = snapshot.capture(TASK)
        t2 = json.loads(json.dumps(TASK))
        t2["setup"]["code"] += "\nprint(1)"
        self.assertFalse(snapshot.compare(a, snapshot.capture(t2))["same"])

    def test_skills_downgrade(self):
        c = snapshot.components(TASK)
        self.assertEqual(c["skills"]["digest"], "unavailable")
        state = {"calls": 0}

        def pg(sql):
            state["calls"] += 1
            return {"ok": True, "rows": [{"n": 29, "d": "abc123" * 4}]}

        c2 = snapshot.components(TASK, pg=pg)
        self.assertEqual(c2["skills"]["count"], 29)
        self.assertEqual(len(c2["skills"]["digest"]), 16)
        self.assertEqual(state["calls"], 1)

    def test_skills_pg_failure_downgrade(self):
        def pg(sql):
            raise RuntimeError("pg down")

        c = snapshot.components(TASK, pg=pg)
        self.assertEqual(c["skills"]["digest"], "unavailable")

    def test_compare_missing_key(self):
        cmp_ = snapshot.compare({"components": {"a": 1}},
                                {"components": {"a": 1, "b": 2}})
        self.assertFalse(cmp_["same"])
        self.assertEqual(cmp_["diff"][0]["why"], "缺失")

    def test_describe_diff(self):
        self.assertEqual(snapshot.describe_diff([]), "环境一致")
        d = [{"key": "upstream", "recorded": "x", "current": "y"}]
        self.assertIn("upstream", snapshot.describe_diff(d))


if __name__ == "__main__":
    unittest.main()
