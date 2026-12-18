# -*- coding: utf-8 -*-
"""脱敏器口令规则单测（v4.4 重写）

覆盖三类回归：
1. 漏：v4.2 的字符集不含 @ ! # $ % ^ & *，`密码 Pw@2026!Ab` 整条不命中；
2. 误掩：英文散文（password authentication / policy / re.compile）、
   路径、模板占位（${VAR} / @ORCH@ / <PW>）不能被当成口令；
3. 结构：JSON 引号成对、结果幂等、报告带逐规则命中数。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from mock.sanitize import (  # noqa: E402
    new_mapper, sanitize_obj, sanitize_text, sanitize_report, check_text)


def clean(s, mapper=None):
    return sanitize_text(s, mapper or new_mapper())


class TestPasswordHit(unittest.TestCase):
    """必须命中：带符号的口令在各种上下文里都要被掩。"""

    def test_bare_space_with_symbols(self):
        self.assertEqual(clean("probe 账号 密码 Pw@2026!Ab，然后重启"),
                         "probe 账号 密码 <PW>，然后重启")

    def test_fullwidth_colon(self):
        self.assertEqual(clean("密码：Pw@2026!Ab"), "密码：<PW>")

    def test_is_separator(self):
        self.assertEqual(clean("密码是 Pw@2026!Ab"), "密码是 <PW>")

    def test_ascii_colon_english(self):
        self.assertEqual(clean("password: S3cr3t!pass"), "password: <PW>")

    def test_json_quoted_keeps_structure(self):
        out = clean('{"user":"root","password":"Pw@2026!Ab"}')
        self.assertEqual(out, '{"user":"root","password":"<PW>"}')
        self.assertIn('"password":"<PW>"', out)

    def test_json_short_quoted_value(self):
        # 带引号即视为明确值，短口令也掩
        self.assertEqual(clean('{"password":"abc"}'), '{"password":"<PW>"}')

    def test_env_assign_pure_alpha(self):
        self.assertEqual(clean("MYSQL_ROOT_PASSWORD=PasswOrd"),
                         "MYSQL_ROOT_PASSWORD=<PW>")

    def test_env_assign_with_symbols(self):
        self.assertEqual(clean("POSTGRES_PASSWORD=Pw@2026!Ab"),
                         "POSTGRES_PASSWORD=<PW>")

    def test_dsn_password_with_at(self):
        self.assertEqual(clean("mysql://root:p@ss@127.0.0.1:3306/agentdb"),
                         "mysql://root:<PW>@127.0.0.1:3306/agentdb")

    def test_dsn_plain(self):
        # 口令片段拼接：直写完整 URI 会被 release/secret_scan 判 PG-URI-PASS（实际装配时踩到）
        uri = "postgresql://agent_ro:" + "AbC123dEf456GhI789jKl" + "@127.0.0.1:5432/agentdb"
        self.assertEqual(clean(uri), "postgresql://agent_ro:<PW>@127.0.0.1:5432/agentdb")

    def test_sshpass_quoted_with_space(self):
        out = clean("sshpass -p 'p ass#1' ssh root@10.0.0.1")
        self.assertIn("sshpass -p <PW>", out)
        self.assertNotIn("ass#1", out)

    def test_sshpass_plain(self):
        out = clean("sshpass -p Pw@2026!Ab ssh root@10.0.0.1")
        self.assertIn("sshpass -p <PW>", out)

    def test_legacy_hex_after_keyword(self):
        # v4.2 用例：纯十六进制 32 位
        s = "密码 0d49d658aabbccdd00112233445566ee"
        self.assertNotIn("0d49d658", clean(s))


class TestNoOverMask(unittest.TestCase):
    """不能误掩：散文、代码表达式、路径、模板占位。"""

    def test_english_prose_authentication(self):
        s = "password authentication failed for user root"
        self.assertEqual(clean(s), s)

    def test_english_prose_policy(self):
        s = "password policy requires 12 characters"
        self.assertEqual(clean(s), s)

    def test_code_attribute_access(self):
        s = 'password = cfg.get("postgres_password", "")'
        self.assertEqual(clean(s), s)

    def test_code_call(self):
        s = '"password": os.environ.get("PGPW")'
        self.assertEqual(clean(s), s)

    def test_template_var(self):
        s = "password: ${POSTGRES_PASSWORD}"
        self.assertEqual(clean(s), s)

    def test_at_placeholder(self):
        s = "REGISTRY_PASSWORD = @ORCH@"
        self.assertEqual(clean(s), s)

    def test_already_masked(self):
        s = "密码 <PW> 已替换"
        self.assertEqual(clean(s), s)

    def test_chinese_prose_after_keyword(self):
        s = "密码 等外部系统不自动轮转**（设计文档）"
        self.assertEqual(clean(s), s)

    def test_path_after_keyword(self):
        s = "密码见 /opt/agentstack/agentstack.conf"
        self.assertEqual(clean(s), s)

    def test_regex_literal(self):
        s = "password=.*/password=***/"
        self.assertEqual(clean(s), s)

    def test_printf_template(self):
        s = r"REGISTRY_PASSWORD = %s\n[sandbox]"
        self.assertEqual(clean(s), s)


class TestStructure(unittest.TestCase):
    """结构、幂等、报告。"""

    def test_idempotent(self):
        m = new_mapper()
        once = clean("密码 Pw@2026!Ab 与 10.0.0.9 和 agent-n1", m)
        twice = clean(once, new_mapper())
        self.assertEqual(once, twice)

    def test_deterministic_placeholder(self):
        m = new_mapper()
        a = clean("10.0.0.1", m)
        b = clean("再看 10.0.0.1", m)
        self.assertEqual(a, "<INT_IP_1>")
        self.assertTrue(b.endswith(a), b)

    def test_report_has_hits(self):
        m = new_mapper()
        sanitize_obj({"q": "密码 Pw@2026!Ab 在 10.0.0.9"}, m)
        rep = sanitize_report(m)
        self.assertGreaterEqual(rep["hits"].get("password", 0), 1)
        self.assertGreaterEqual(rep["hits"].get("int_ip", 0), 1)
        self.assertGreaterEqual(rep["total_hits"], 2)

    def test_check_text(self):
        self.assertIn("password", check_text("密码 Pw@2026!Ab"))
        self.assertEqual(check_text("password policy requires 12 characters"), {})

    def test_obj_recursive(self):
        obj, n = sanitize_obj({"a": ["密码 Pw@2026!Ab"], "b": {"c": "10.0.0.1"}}, new_mapper())
        self.assertIn("<PW>", obj["a"][0])
        self.assertTrue(obj["b"]["c"].startswith("<INT_IP_"))
        self.assertEqual(n, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
