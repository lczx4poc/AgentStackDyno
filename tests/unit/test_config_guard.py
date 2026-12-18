"""配置分级守卫单元测试（v4.1）。

config_guard.py 是 orchestrator 应用内模块，其纯函数（占位符识别、校验器、
守卫状态机）可在不拉起 FastAPI 的情况下独立测。为避免 import 时读全局 env
引发副作用，这里只聚焦纯函数，并在临时目录/环境变量下用例隔离。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..",
                                "orchestrator", "app"))

from config_guard import (_looks_like_placeholder, _v_any, _v_url, _v_dsn,  # noqa: E402
                          _v_redis, _v_token_24, Guard, Item)
import config_guard as _cg  # noqa: E402


class TestPlaceholder(unittest.TestCase):
    def test_known_values(self):
        for v in ("change_me", "Change_Me@2026", "ExampleWeakPwd2026",  # secret-scan: ignore（测试数据：断言占位符识别）
                  "change_me_internal_token", "changeme"):
            self.assertTrue(_looks_like_placeholder(v))

    def test_template_prefix(self):
        self.assertTrue(_looks_like_placeholder("<PG_PASSWORD>"))
        self.assertTrue(_looks_like_placeholder("${INTERNAL_TOKEN}"))
        self.assertTrue(_looks_like_placeholder("{{ var }}"))

    def test_real_values_not_placeholder(self):
        for v in ("sk-realMasterK3y", "postgres://u:p@h/db", "0.5"):
            self.assertFalse(_looks_like_placeholder(v))


class TestValidators(unittest.TestCase):
    def test_any(self):
        self.assertIsNone(_v_any("hello"))
        self.assertIsNotNone(_v_any("   "))

    def test_url(self):
        self.assertIsNone(_v_url("http://127.0.0.1:4000"))
        self.assertIsNotNone(_v_url("ftp://x"))

    def test_dsn(self):
        self.assertIsNone(_v_dsn("postgresql://u:p@h/db"))
        self.assertIsNone(_v_dsn("host=h dbname=d"))
        self.assertIsNotNone(_v_dsn("mysql://u@h/db"))

    def test_redis(self):
        self.assertIsNone(_v_redis("redis://127.0.0.1:6379/0"))
        self.assertIsNotNone(_v_redis("http://x"))

    def test_token_length(self):
        self.assertIsNone(_v_token_24("a" * 24))
        self.assertIsNotNone(_v_token_24("short"))


class TestGuardMinimal(unittest.TestCase):
    def test_missing_required_raises(self):
        g = Guard()
        source = {"MODEL_NAME": "agent-main"}
        # orchestrator 规格里 OPENAI_API_BASE 为 A 级，缺失应计入 problems
        rep = g.enforce("orchestrator", source=source, strict=False, quiet=True)
        names = {it["name"] for it in rep.rows if it["status"] == "missing"}
        self.assertIn("OPENAI_API_BASE", names)
        self.assertIn("OPENAI_API_KEY", names)
        self.assertTrue(rep.problems)

    def test_default_applied_for_c_level(self):
        g = Guard()
        source = {
            "MODEL_NAME": "agent-main",
            "OPENAI_API_BASE": "http://127.0.0.1:4000/v1",
            "OPENAI_API_KEY": "k" * 24,
            "INTERNAL_TOKEN": "t" * 24,
            "SKILL_PG_DSN": "postgresql://u:p@h/db",
        }
        rep = g.enforce("orchestrator", source=source, strict=False, quiet=True)
        # C 级项拿到默认值
        self.assertEqual(g.get("AGENT_TEMPERATURE"), "0")
        self.assertEqual(g.get("REDIS_URL"), "redis://127.0.0.1:6379/0")
        self.assertFalse(rep.problems)

    def test_placeholder_fails_prod(self):
        g = Guard()
        source = {
            "MODEL_NAME": "agent-main",
            "OPENAI_API_BASE": "http://127.0.0.1:4000/v1",
            "OPENAI_API_KEY": "k" * 24,
            "INTERNAL_TOKEN": "change_me_internal_token",
            "SKILL_PG_DSN": "postgresql://u:p@h/db",
        }
        rep = g.enforce("orchestrator", source=source, profile="prod",
                        strict=False, quiet=True)
        self.assertTrue(rep.problems)
        self.assertTrue(any("占位符" in p for p in rep.problems))


if __name__ == "__main__":
    unittest.main()
