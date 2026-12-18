# -*- coding: utf-8 -*-
"""契约校验器单测（v4.3）。

覆盖：合规 v2 通过、stdio 缺健康判据被拒、streamable_http 缺 port/path 被拒、
replicas>1 未登记被拒、v1 带 service 被拒、依赖缺失与端口冲突被报。
"""
import io
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from engine import contract_check as cc  # noqa: E402


BASE = """apiVersion: {av}
name: {name}
version: 1.0.0
depends: {deps}
multi_instance: false
default_placement: {node}
{extra}
"""


def _write(d, name, text):
    p = os.path.join(d, name + ".yaml")
    io.open(p, "w", encoding="utf-8").write(text)


def _svc(kind="mcp", ttype="streamable_http", port=9303, path="/mcp",
         health="http", lifecycle=None, replicas=None, register=True):
    lc = lifecycle if lifecycle is not None else ["install", "start", "stop", "destroy"]
    rp = replicas if replicas is not None else {"min": 1, "max": 1}
    lines = ["service:", "  kind: %s" % kind,
             "  lifecycle: [%s]" % ", ".join(lc)]
    if ttype == "streamable_http":
        lines.append("  transport: {type: streamable_http, port: %d, path: %s}" % (port, path))
    else:
        lines.append("  transport: {type: stdio}")
    if health == "http":
        lines.append('  health: {type: http, url: "http://127.0.0.1:%d/health"}' % port)
    elif health == "exec":
        lines.append('  health: {type: exec, target: "probe"}')
    lines.append("  discovery: {register: %s, tools: [kb_search]}" % ("true" if register else "false"))
    lines.append("  replicas: {min: %d, max: %d}" % (rp["min"], rp["max"]))
    return "\n".join(lines)


class TestContractCheck(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()

    def _run(self, **kw):
        rp, cons = cc.check(self.td)
        return rp, {e["code"] for e in rp.errors}

    def test_clean_v2_passes(self):
        _write(self.td, "kb", BASE.format(av="contract/v2", name="kb", deps="[]",
                                          node="orchestrator", extra=_svc()))
        rp, cons = cc.check(self.td)
        self.assertTrue(rp.ok, [e["msg"] for e in rp.errors])

    def test_stdio_without_health_rejected(self):
        _write(self.td, "fs", BASE.format(av="contract/v2", name="fs", deps="[]",
                                          node="orchestrator",
                                          extra=_svc(ttype="stdio", health=None)))
        _, codes = self._run()
        self.assertIn("S6", codes)

    def test_stdio_with_exec_health_ok(self):
        _write(self.td, "fs", BASE.format(av="contract/v2", name="fs", deps="[]",
                                          node="orchestrator",
                                          extra=_svc(ttype="stdio", health="exec")))
        rp, _ = cc.check(self.td)
        self.assertTrue(rp.ok, [e["msg"] for e in rp.errors])

    def test_http_without_port_rejected(self):
        block = _svc().replace("port: 9303, ", "")
        _write(self.td, "kb", BASE.format(av="contract/v2", name="kb", deps="[]",
                                          node="orchestrator", extra=block))
        _, codes = self._run()
        self.assertIn("S5", codes)

    def test_http_without_path_rejected(self):
        block = _svc().replace(", path: /mcp", "")
        _write(self.td, "kb", BASE.format(av="contract/v2", name="kb", deps="[]",
                                          node="orchestrator", extra=block))
        _, codes = self._run()
        self.assertIn("S5", codes)

    def test_http_requires_http_health(self):
        block = _svc(health=None)
        _write(self.td, "kb", BASE.format(av="contract/v2", name="kb", deps="[]",
                                          node="orchestrator", extra=block))
        _, codes = self._run()
        self.assertIn("S7", codes)

    def test_v1_with_service_rejected(self):
        _write(self.td, "kb", BASE.format(av="contract/v1", name="kb", deps="[]",
                                          node="orchestrator", extra=_svc()))
        _, codes = self._run()
        self.assertIn("S1", codes)

    def test_missing_lifecycle_action(self):
        _write(self.td, "kb", BASE.format(av="contract/v2", name="kb", deps="[]",
                                          node="orchestrator",
                                          extra=_svc(lifecycle=["install", "start"])))
        _, codes = self._run()
        self.assertIn("S3", codes)

    def test_bad_kind(self):
        _write(self.td, "kb", BASE.format(av="contract/v2", name="kb", deps="[]",
                                          node="orchestrator", extra=_svc(kind="agent")))
        _, codes = self._run()
        self.assertIn("S2", codes)

    def test_multi_replica_needs_registration(self):
        _write(self.td, "kb", BASE.format(av="contract/v2", name="kb", deps="[]",
                                          node="orchestrator",
                                          extra=_svc(replicas={"min": 1, "max": 3},
                                                     register=False)))
        _, codes = self._run()
        self.assertIn("S8", codes)

    def test_dep_missing(self):
        _write(self.td, "kb", BASE.format(av="contract/v2", name="kb", deps="[ghost]",
                                          node="orchestrator", extra=_svc()))
        _, codes = self._run()
        self.assertIn("C2", codes)

    def test_port_conflict_same_node(self):
        _write(self.td, "kb", BASE.format(av="contract/v2", name="kb", deps="[]",
                                          node="orchestrator", extra=_svc(port=9303)))
        _write(self.td, "kb2", BASE.format(av="contract/v2", name="kb2", deps="[]",
                                           node="orchestrator", extra=_svc(port=9303)))
        _, codes = self._run()
        self.assertIn("C3", codes)

    def test_same_port_different_node_ok(self):
        _write(self.td, "kb", BASE.format(av="contract/v2", name="kb", deps="[]",
                                          node="orchestrator", extra=_svc(port=9303)))
        _write(self.td, "kb2", BASE.format(av="contract/v2", name="kb2", deps="[]",
                                           node="sandbox", extra=_svc(port=9303)))
        rp, _ = cc.check(self.td)
        self.assertTrue(rp.ok, [e["msg"] for e in rp.errors])

    def test_real_contracts_pass(self):
        rp, cons = cc.check(os.path.join(ROOT, "contracts"))
        self.assertTrue(rp.ok, [e["msg"] for e in rp.errors])
        self.assertIn("knowledge", cons)


if __name__ == "__main__":
    unittest.main()
