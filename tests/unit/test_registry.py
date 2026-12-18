# -*- coding: utf-8 -*-
"""服务注册中心单测（v4.3）：解析选择、存活判定、能力筛选、缓存命中。

不连真库：把 registry._rows 换成内存假数据，验证的是判定逻辑与缓存语义。
"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
from engine import registry as rg  # noqa: E402


def _row(node="a1", age=3, ttl=45, status="up", tools=None, ep=None):
    return {"service": "kb", "node": node,
            "endpoint": ep or ("http://%s:9303/mcp" % node),
            "transport": "streamable_http", "tools": tools if tools is not None else ["kb_search"],
            "version": "1", "status": status, "age_sec": age, "ttl_sec": ttl}


class TestResolve(unittest.TestCase):
    def setUp(self):
        rg.cache_clear()

    def test_picks_alive_instance(self):
        rows = [_row("a1", age=9), _row("a2", age=2)]
        with mock.patch.object(rg, "_rows", return_value=rows):
            got = rg.resolve("kb", use_cache=False)
        self.assertEqual(got["node"], "a2")  # 心跳更新鲜的优先

    def test_ignores_stale_heartbeat(self):
        rows = [_row("a1", age=120, ttl=45)]
        with mock.patch.object(rg, "_rows", return_value=rows):
            self.assertIsNone(rg.resolve("kb", use_cache=False))

    def test_ignores_down_status(self):
        rows = [_row("a1", status="down")]
        with mock.patch.object(rg, "_rows", return_value=rows):
            self.assertIsNone(rg.resolve("kb", use_cache=False))

    def test_capability_filter(self):
        rows = [_row("a1", tools=["kb_search"]), _row("a2", tools=["kb_search", "kb_ingest"])]
        with mock.patch.object(rg, "_rows", return_value=rows):
            got = rg.resolve("kb", need_tools=["kb_ingest"], use_cache=False)
        self.assertEqual(got["node"], "a2")
        with mock.patch.object(rg, "_rows", return_value=rows):
            self.assertIsNone(rg.resolve("kb", need_tools=["nope"], use_cache=False))

    def test_cache_avoids_second_query(self):
        rows = [_row("a1")]
        calls = []

        def _fake(service=None, dsn=None):
            calls.append(service)
            return rows

        with mock.patch.object(rg, "_rows", side_effect=_fake):
            rg.resolve("kb")
            rg.resolve("kb")
            rg.resolve("kb")
        self.assertEqual(len(calls), 1, "缓存期内不应重复查库")

    def test_cache_key_includes_need(self):
        rows = [_row("a1", tools=["kb_search", "kb_ingest"])]
        calls = []

        def _fake(service=None, dsn=None):
            calls.append(service)
            return rows

        with mock.patch.object(rg, "_rows", side_effect=_fake):
            rg.resolve("kb")
            rg.resolve("kb", need_tools=["kb_ingest"])
        self.assertEqual(len(calls), 2, "不同能力要求的解析结果不能共用缓存")

    def test_empty_result_is_cached_too(self):
        calls = []

        def _fake(service=None, dsn=None):
            calls.append(service)
            return []

        with mock.patch.object(rg, "_rows", side_effect=_fake):
            self.assertIsNone(rg.resolve("ghost"))
            self.assertIsNone(rg.resolve("ghost"))
        self.assertEqual(len(calls), 1)


class TestSqlLiteral(unittest.TestCase):
    def test_quote_escaped(self):
        self.assertEqual(rg._sql_lit("a'b"), "'a''b'")

    def test_injection_attempt_is_contained(self):
        lit = rg._sql_lit("x'; DROP TABLE service_registry; --")
        self.assertTrue(lit.startswith("'") and lit.endswith("'"))
        self.assertIn("''", lit)


if __name__ == "__main__":
    unittest.main()
