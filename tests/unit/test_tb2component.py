"""tb2 组件单元测试（v4.2 组件化；控制节点无 pytest，unittest 口径）

覆盖纯函数面：channel_json_default / conf_ensure_line / steps 结构 /
destroy_steps / _md5_script 生成，不触网不触 docker。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from engine.components import tb2 as comp  # noqa: E402


class FakeCtx:
    """最小 ctx 桩：q() 走契约默认；run() 返回脚本化输出；put_file 落内存。"""

    def __init__(self, outputs=None, contract=None):
        self._out = outputs or {}
        self._contract = contract or {}
        self.puts = []
        self.calls = []

    def q(self, key, default=None):
        for item in self._contract.get("config_schema", []):
            if item["key"] == key:
                return self._contract.get("cfg", {}).get(key, item.get("default", default))
        return default

    def run(self, cmd, timeout=600):
        self.calls.append((cmd, timeout))
        for pat, resp in self._out.items():
            if pat in cmd:
                rc, out, err = resp
                return rc, out, err
        return 1, "", "no-stub:%s" % cmd[:60]

    def put_file(self, local, remote):
        self.puts.append((local, remote))

    def server_ip(self, default="127.0.0.1"):
        return "10.0.2.21"


CONTRACT = {"config_schema": [
    {"key": "RELEASE_DIR", "default": "/opt/agentstack/release"},
    {"key": "TB2_HOME", "default": "/home/tb2"},
    {"key": "TB2_CHANNEL", "default": "real"},
    {"key": "TB2_REAL_BASE", "default": ""},
]}


class TestChannelJson(unittest.TestCase):
    def test_docker_host_is_node_ip(self):
        cj = comp.channel_json_default("/home/tb2", "10.0.2.21")
        self.assertEqual(cj["docker_host"], "10.0.2.21")
        self.assertEqual(cj["tasks_dir"], "/home/tb2")
        self.assertEqual(cj["uvbin"], "/home/tb2/uvbin")
        self.assertIn("pip_mirror", cj)

    def test_home_trailing_slash(self):
        cj = comp.channel_json_default("/home/tb2/", "10.0.0.1")
        self.assertEqual(cj["uvbin"], "/home/tb2/uvbin")


class TestConfEnsureLine(unittest.TestCase):
    def test_insert_into_section(self):
        c = "[registry]\nA = 1\n[orchestrator]\nB = 2\n"
        out = comp.conf_ensure_line(c, "tb2_llm_channel", "real")
        self.assertIn("[orchestrator]\nB = 2\ntb2_llm_channel = real\n", out)
        self.assertNotIn("tb2_llm_channel = real\n[registry]", out)

    def test_replace_existing(self):
        c = "[orchestrator]\ntb2_llm_channel = replay\nX = 9\n"
        out = comp.conf_ensure_line(c, "tb2_llm_channel", "real")
        self.assertIn("tb2_llm_channel = real", out)
        self.assertNotIn("replay", out)
        self.assertIn("X = 9", out)

    def test_append_when_no_section(self):
        out = comp.conf_ensure_line("[registry]\nA = 1\n", "tb2_llm_channel", "real")
        self.assertTrue(out.rstrip().endswith("tb2_llm_channel = real"))

    def test_idempotent(self):
        c = "[orchestrator]\ntb2_llm_channel = real\n"
        out = comp.conf_ensure_line(c, "tb2_llm_channel", "real")
        self.assertEqual(out.count("tb2_llm_channel"), 1)


class TestSteps(unittest.TestCase):
    def test_step_ids_and_shape(self):
        ctx = FakeCtx(contract=CONTRACT)
        steps = comp.steps(ctx)
        ids = [s["id"] for s in steps]
        self.assertEqual(ids, ["code", "fixtures", "taskbody", "images", "channel"])
        for s in steps:
            self.assertIn("check", s)
            self.assertIn("run", s)
            self.assertIn("desc", s)

    def test_code_check_strong_md5(self):
        ctx = FakeCtx(
            outputs={"md5sum": (0, "same\n", "")},
            contract=CONTRACT)
        steps = comp.steps(ctx)
        self.assertTrue(steps[0]["check"](ctx))
        cmd = ctx.calls[0][0]
        self.assertIn("tb2.tar.gz", cmd)
        self.assertIn("md5sum", cmd)

    def test_code_check_stale_fails(self):
        ctx = FakeCtx(outputs={"md5sum": (0, "differ\n", "")}, contract=CONTRACT)
        steps = comp.steps(ctx)
        self.assertFalse(steps[0]["check"](ctx))

    def test_images_check(self):
        ctx = FakeCtx(outputs={"docker image inspect": (0, "yes\n", "")}, contract=CONTRACT)
        steps = comp.steps(ctx)
        self.assertTrue(steps[3]["check"](ctx))
        ctx2 = FakeCtx(outputs={"docker image inspect": (1, "no\n", "")}, contract=CONTRACT)
        self.assertFalse(steps[3]["check"](ctx2))

    def test_channel_install_writes_channel_json_once(self):
        ctx = FakeCtx(
            outputs={"base64 -d | python3": (0, "CONF-OK\n", ""),
                     "channel.json && echo": (0, "no\n", "")},
            contract=CONTRACT)
        steps = comp.steps(ctx)
        steps[4]["run"](ctx)
        self.assertEqual(len(ctx.puts), 1)
        self.assertTrue(ctx.puts[0][1].endswith("/tb2/channel.json"))
        import base64 as _b64
        cmd = ctx.calls[0][0]
        b64 = cmd.split("|", 1)[0].split()[-1]
        decoded = _b64.b64decode(b64).decode()
        self.assertEqual(decoded.count("tb2_llm_channel"), 1)


class TestDestroy(unittest.TestCase):
    def test_destroy_steps(self):
        ctx = FakeCtx(contract=CONTRACT)
        ds = comp.destroy_steps(ctx)
        self.assertEqual([s["id"] for s in ds], ["tb2-down"])
        ds[0]["run"](ctx)
        self.assertIn("rm -rf", ctx.calls[0][0])
        self.assertIn("/home/tb2", ctx.calls[0][0])


class TestMd5Script(unittest.TestCase):
    def test_generated_pairs(self):
        s = comp._md5_script("/rel/code/tb2.tar.gz",
                             [("tb2/run.py", "/opt/agentstack/tb2/run.py")])
        # 路径经 shq() 单引号包裹，这里只断关键子串
        self.assertIn("tar xzf", s)
        self.assertIn("/rel/code/tb2.tar.gz", s)
        self.assertIn("'tb2/run.py' 2>/dev/null || rc=1", s)
        self.assertIn("md5sum $T/tb2/run.py", s)
        self.assertIn("/opt/agentstack/tb2/run.py", s)
        self.assertIn('[ "$a0" = "$b0" ]', s)


if __name__ == "__main__":
    unittest.main(verbosity=2)
