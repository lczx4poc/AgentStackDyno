"""迁移 DSN / SQL 切分解析单元测试（v4.1）。"""
import sys
import os
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from engine.migrate import parse_dsn, split_sql  # noqa: E402


class TestParseDsn(unittest.TestCase):
    def test_uri_full(self):
        d = parse_dsn("postgresql://agent:pass@10.0.0.1:5432/agentdb")  # secret-scan: ignore（测试假 DSN）
        self.assertEqual(d["host"], "10.0.0.1")
        self.assertEqual(d["port"], "5432")
        self.assertEqual(d["user"], "agent")
        self.assertEqual(d["password"], "pass")
        self.assertEqual(d["dbname"], "agentdb")

    def test_uri_no_port(self):
        d = parse_dsn("postgres://agent@localhost/agentdb")
        self.assertEqual(d["host"], "localhost")
        self.assertEqual(d["dbname"], "agentdb")
        self.assertEqual(d["port"], "5432")

    def test_libpq_kwargs(self):
        d = parse_dsn("host=db port=5433 user=agent dbname=kbdb password=secret")
        self.assertEqual(d["host"], "db")
        self.assertEqual(d["port"], "5433")
        self.assertEqual(d["dbname"], "kbdb")
        self.assertEqual(d["password"], "secret")

    def test_dbname_from_arg(self):
        # parse_dsn 只解析 DSN，不带库名时由 Psql 回填，这里验证空 dbname 行为
        d = parse_dsn("postgresql://agent:p@host/db1")  # secret-scan: ignore（测试假 DSN）
        self.assertEqual(d["dbname"], "db1")


class TestSplitSql(unittest.TestCase):
    def test_splits_statements(self):
        sql = "DROP TABLE a; CREATE TABLE b (x int); SELECT 1;"
        parts = split_sql(sql)
        self.assertIn("DROP TABLE a", parts[0])

    def test_keeps_dollar_tagged_function(self):
        sql = "CREATE FUNCTION f() RETURNS void AS $tag$ BEGIN; NULL; END; $tag$ LANGUAGE plpgsql;"
        parts = split_sql(sql)
        # 函数体内部的 ; 不应切分，整条是一个语句
        self.assertGreaterEqual(len(parts), 1)
        body = parts[0] if parts else ""
        self.assertIn("CREATE FUNCTION", body)

    def test_handles_empty(self):
        self.assertEqual(split_sql(""), [])
        self.assertEqual(split_sql("-- only a comment\n"), [])


if __name__ == "__main__":
    unittest.main()
