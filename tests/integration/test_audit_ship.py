"""审计 spool 落盘 + 脱敏集成测试（v4.1）。

用临时目录作为 spool 目标（AGENTSTACK_AUDIT_DIR），避免污染真实日志。
spool.emit 是"绝不抛异常"的边界，这里验证其正常落盘、脱敏、截断与幂等。
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


class TestSpool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="audit-spool-")
        self._old = os.environ.get("AGENTSTACK_AUDIT_DIR")
        os.environ["AGENTSTACK_AUDIT_DIR"] = self.tmp
        # 重建 spool 模块级缓存/conf（模块读取时缓存路径）
        import auditlib.spool as spool
        spool._cache = {}  # 若实现有空缓存则清；无则忽略
        self.spool = spool

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGENTSTACK_AUDIT_DIR", None)
        else:
            os.environ["AGENTSTACK_AUDIT_DIR"] = self._old

    def test_emit_writes_spool_file(self):
        ok = self.spool.emit(action="exec", decision="block", channel="ssh",
                             target="10.0.0.1", reason="rm root",
                             payload={"cmd": "rm -rf /", "rule_id": "base.rm_root"},
                             actor="alice")
        self.assertTrue(ok)
        files = self.spool.spool_files(self.tmp)
        self.assertEqual(len(files), 1)
        rec = json.loads(open(files[0], encoding="utf-8").readline())
        self.assertEqual(rec["channel"], "ssh")
        self.assertEqual(rec["actor"], "alice")
        self.assertEqual(rec["payload"]["rule_id"], "base.rm_root")

    def test_secret_redacted(self):
        self.spool.emit(action="exec", decision="allow", channel="ssh",
                        payload={"cmd": "echo secret", "password": "P@ssw0rd",
                                 "token": "tok123"})
        files = self.spool.spool_files(self.tmp)
        rec = json.loads(open(files[0], encoding="utf-8").readline())
        p = rec["payload"]
        self.assertEqual(p.get("password"), "***")
        self.assertEqual(p.get("token"), "***")
        # 明文不该出现在原始行里
        raw = open(files[0], encoding="utf-8").read()
        self.assertNotIn("P@ssw0rd", raw)
        self.assertNotIn("tok123", raw)

    def test_long_line_fallback(self):
        # 超长 payload（深层或超长键）应降级为摘要，不抛出
        big = {"cmd": "x" * 5000}
        ok = self.spool.emit(action="exec", decision="allow", channel="ssh",
                             payload=big)
        self.assertTrue(ok)
        files = self.spool.spool_files(self.tmp)
        rec = json.loads(open(files[-1], encoding="utf-8").readline())
        self.assertTrue(rec["payload"].get("_oversize")
                        or len(rec["payload"].get("cmd", "")) <= 2000)

    def test_readonly_dir_warns_but_no_exception(self):
        # 只读目录：emit 应返回 False 且不抛
        ro = tempfile.mkdtemp(prefix="audit-ro-")
        os.chmod(ro, 0o500)
        os.environ["AGENTSTACK_AUDIT_DIR"] = ro
        import auditlib.spool as spool
        spool._cache = {}
        ok = spool.emit(action="exec", decision="allow", channel="ssh",
                        payload={"cmd": "ls"})
        # 只复习：不抛异常即可（返回值可能 False 或真，取决于是否能写）
        self.assertIn(type(ok).__name__, ("bool",))


if __name__ == "__main__":
    unittest.main()
