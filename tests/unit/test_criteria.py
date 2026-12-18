# -*- coding: utf-8 -*-
"""4.2c-2：判据起草 / 试跑档案 / 稳定性比对 单测。

不触网、不跑题：只验证「试跑档案 → 判据草稿 → 题目判据」与
「多次试跑 → 稳定性结论」这两段结构契约。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(_ROOT, "portal"))

import criteria  # noqa: E402
import dryruns  # noqa: E402
import stability  # noqa: E402


TASK = {
    "id": "T-1", "name": "日志统计", "level": "light", "type": "tool",
    "query": "统计 /workspace/app.log 中 ERROR 的条数，写入 /workspace/out/report.md，答案不超过 80 字",
    "expected": {"behavior": [], "judge": []},
}


def _run(answer, tools=None, trace=None, passed=True, epoch=0, judges=None):
    return {"task_id": "T-1", "epoch": epoch, "ts": "2026-11-19 10:00:0%d" % epoch,
            "passed": passed, "wall": 12.0, "turns": 5,
            "answer": answer, "tools": tools or [], "skills": [],
            "trace": trace or [], "judges": judges or [], "error": ""}


class TestDraft(unittest.TestCase):
    def test_tools_intersection_when_multiple_runs(self):
        runs = [_run("a", tools=["run_python", "read_file"], epoch=1),
                _run("b", tools=["run_python", "write_file"], epoch=2)]
        items = criteria.draft(TASK, runs)
        tu = [i for i in items if i["kind"] == "tool_used"]
        self.assertEqual(len(tu), 1)
        self.assertEqual(tu[0]["value"], ["run_python"])   # 交集
        self.assertGreaterEqual(tu[0]["confidence"], 0.85)
        any_items = [i for i in items if i["kind"] == "tool_used_any"]
        self.assertTrue(any_items)
        self.assertEqual(sorted(any_items[0]["value"]), ["read_file", "write_file"])

    def test_tools_single_run_low_confidence(self):
        items = criteria.draft(TASK, [_run("a", tools=["run_python"])])
        tu = [i for i in items if i["kind"] == "tool_used"][0]
        self.assertLess(tu["confidence"], 0.7)
        self.assertTrue(tu["review"])

    def test_files_from_write_tool_args(self):
        trace = [{"t": "ai", "content": "", "calls": [
            {"name": "mcp_ssh_write_file", "args": {"path": "/workspace/out/report.md"}}]},
            {"t": "tool", "name": "mcp_ssh_write_file", "content": "ok"}]
        items = criteria.draft(TASK, [_run("done", trace=trace)])
        fs = [i for i in items if i["kind"] == "sandbox_file_exists"]
        self.assertEqual(len(fs), 1)
        self.assertEqual(fs[0]["value"], "out/report.md")   # 去掉 /workspace/ 前缀

    def test_files_from_tool_result_when_no_tool_calls(self):
        """编排器回传的 AI 消息不带 tool_calls，写文件路径只能从工具结果里认。"""
        trace = [{"t": "tool", "name": "mcp_fs_write_file",
                  "content": "File written successfully: /workspace/out/report.md"}]
        items = criteria.draft(TASK, [_run("done", trace=trace)])
        fs = [i for i in items if i["kind"] == "sandbox_file_exists"]
        self.assertEqual([x["value"] for x in fs], ["out/report.md"])

    def test_files_ignores_read_tools(self):
        trace = [{"t": "ai", "content": "", "calls": [
            {"name": "mcp_ssh_read_file", "args": {"path": "/workspace/app.log"}}]}]
        items = criteria.draft(TASK, [_run("x", trace=trace)])
        self.assertEqual([i for i in items if i["kind"] == "sandbox_file_exists"], [])

    def test_numbers_from_answer_with_units(self):
        items = criteria.draft(TASK, [_run("共 37 条错误日志，涉及 5 个模块")])
        an = [i for i in items if i["kind"] == "answer_number"]
        self.assertEqual(len(an), 1)
        self.assertEqual(an[0]["value"], [37.0, 5.0])

    def test_numbers_skip_zero_and_one(self):
        items = criteria.draft(TASK, [_run("0 条错误，1 个模块，共 12 条")])
        an = [i for i in items if i["kind"] == "answer_number"][0]
        self.assertEqual(an["value"], [12.0])

    def test_numbers_inconsistent_between_runs_lower_confidence(self):
        runs = [_run("共 37 条", epoch=1), _run("共 41 条", epoch=2)]
        an = [i for i in criteria.draft(TASK, runs) if i["kind"] == "answer_number"][0]
        self.assertLess(an["confidence"], 0.4)
        self.assertTrue(an["review"])

    def test_table_structure(self):
        ans = "| 模块 | 条数 |\n|---|---|\n| a | 3 |\n| b | 4 |"
        items = criteria.draft(TASK, [_run(ans)])
        st = [i for i in items if i["kind"] == "answer_structure" and i.get("check") == "table"]
        self.assertEqual(len(st), 1)
        self.assertEqual(st[0]["rows"], 4)

    def test_wordcount_from_query(self):
        items = criteria.draft(TASK, [_run("x")])
        wc = [i for i in items if i.get("check") == "wordcount"]
        self.assertEqual(len(wc), 1)
        self.assertEqual(wc[0]["max"], 80)
        self.assertFalse(wc[0]["review"])

    def test_wordcount_min(self):
        t = dict(TASK, query="请给出结论，不少于 60 字")
        wc = [i for i in criteria.draft(t, [_run("x")]) if i.get("check") == "wordcount"][0]
        self.assertEqual(wc["min"], 60)

    def test_entities_excludes_query_text(self):
        ans = "报告已写入 out/report.md，错误类型为 ERR_CODE_501，涉及模块 auth"
        items = criteria.draft(TASK, [_run(ans)])
        ents = [i["value"] for i in items if i["kind"] == "answer_contains"]
        self.assertIn("ERR_CODE_501", "".join(ents))
        self.assertNotIn("app.log", "".join(ents))   # 题面已有的不复用

    def test_draft_sorted_and_capped(self):
        ans = "| a | b |\n|---|---|\n| 1 | 2 |\n共 37 条 5 个 ERR_CODE_501 out/x.md"
        items = criteria.draft(TASK, [_run(ans, tools=["run_python", "write_file"])], limit=3)
        self.assertLessEqual(len(items), 3)
        confs = [i["confidence"] for i in items]
        self.assertEqual(confs, sorted(confs, reverse=True))

    def test_no_runs_returns_wordcount_only(self):
        items = criteria.draft(TASK, [])
        self.assertEqual([i["kind"] for i in items], ["answer_structure"])


class TestParseText(unittest.TestCase):
    def test_list_kind_split(self):
        it = criteria.parse_text({"kind": "tool_used", "value": ["a"]}, "run_python, write_file")
        self.assertEqual(it["value"], ["run_python", "write_file"])

    def test_single_value_stays_scalar(self):
        it = criteria.parse_text({"kind": "answer_contains", "value": "a"}, "唯一串")
        self.assertEqual(it["value"], "唯一串")

    def test_answer_number_to_floats(self):
        it = criteria.parse_text({"kind": "answer_number", "value": [1]}, "3，4.5")
        self.assertEqual(it["value"], [3.0, 4.5])

    def test_answer_number_rejects_non_numeric(self):
        with self.assertRaises(ValueError):
            criteria.parse_text({"kind": "answer_number", "value": [1]}, "很多")

    def test_structure_json_merges_and_clears_stale(self):
        it = criteria.parse_text({"kind": "answer_structure", "check": "table", "rows": 3},
                                 '{"check":"wordcount","max":40}')
        self.assertEqual(it["check"], "wordcount")
        self.assertNotIn("rows", it)     # 换 check 时旧口径字段必须清掉
        self.assertEqual(it["max"], 40)

    def test_structure_bad_json(self):
        with self.assertRaises(ValueError):
            criteria.parse_text({"kind": "answer_structure"}, "not json")

    def test_empty_text_keeps_original(self):
        it = criteria.parse_text({"kind": "answer_contains", "value": "k"}, "  ")
        self.assertEqual(it["value"], "k")


class TestMerge(unittest.TestCase):
    def test_merge_adds_and_dedups(self):
        existing = [{"kind": "tool_used", "value": ["a"]}]
        picked = [{"kind": "tool_used", "value": ["a"], "confidence": 0.9},
                  {"kind": "answer_contains", "value": "x", "confidence": 0.4}]
        merged, added = criteria.merge_judges(existing, picked)
        self.assertEqual(added, 1)
        self.assertEqual(len(merged), 2)
        self.assertNotIn("confidence", merged[1])   # 元字段不得写进题目

    def test_to_judge_keeps_structure_params(self):
        j = criteria.to_judge({"kind": "answer_structure", "check": "heading",
                               "levels": [1, 2], "min_each": 1,
                               "confidence": 0.8, "source": "s"})
        self.assertEqual(j["check"], "heading")
        self.assertEqual(j["levels"], [1, 2])
        self.assertNotIn("confidence", j)


class TestStability(unittest.TestCase):
    def _task(self, kinds):
        return {"id": "T-1", "expected": {"judge": [{"kind": k} for k in kinds]}}

    def test_all_pass_is_stable(self):
        runs = [_run("a", epoch=i, judges=[{"kind": "answer_contains", "pass": True, "detail": "ok"}])
                for i in range(3)]
        r = stability.compare(self._task(["answer_contains"]), runs)
        self.assertEqual(r["verdict"], "stable")
        self.assertTrue(stability.gateable(r))

    def test_partial_pass_is_unstable(self):
        runs = [_run("a", epoch=0, judges=[{"kind": "answer_contains", "pass": True, "detail": "ok"}]),
                _run("b", epoch=1, judges=[{"kind": "answer_contains", "pass": False, "detail": "miss"}])]
        r = stability.compare(self._task(["answer_contains"]), runs)
        self.assertEqual(r["verdict"], "unstable")
        self.assertEqual(r["rows"][0]["marks"], ["✓", "✗"])   # 按 epoch 升序
        self.assertFalse(stability.gateable(r))

    def test_all_fail_is_always_fail(self):
        runs = [_run("a", epoch=i, judges=[{"kind": "answer_contains", "pass": False, "detail": "no"}])
                for i in range(3)]
        r = stability.compare(self._task(["answer_contains"]), runs)
        self.assertEqual(r["verdict"], "unstable")
        self.assertEqual(r["rows"][0]["verdict"], "always_fail")

    def test_missing_record_is_incomplete(self):
        runs = [_run("a", epoch=0, judges=[{"kind": "answer_contains", "pass": True, "detail": "ok"}]),
                _run("b", epoch=1, judges=[])]
        r = stability.compare(self._task(["answer_contains"]), runs)
        self.assertEqual(r["rows"][0]["verdict"], "incomplete")

    def test_gate_requires_three_runs(self):
        runs = [_run("a", epoch=i, judges=[{"kind": "answer_contains", "pass": True, "detail": "ok"}])
                for i in range(2)]
        r = stability.compare(self._task(["answer_contains"]), runs)
        self.assertEqual(r["verdict"], "stable")
        self.assertFalse(stability.gateable(r))   # 两次稳定还不够

    def test_judge_added_later_is_incomplete(self):
        """判据在两次跑之间被追加：老档案缺该条 → 不可比，而不是误判为不过。"""
        runs = [_run("a", epoch=0, judges=[{"kind": "tool_used", "pass": True, "detail": "ok"}]),
                _run("b", epoch=1, judges=[{"kind": "tool_used", "pass": True, "detail": "ok"},
                                           {"kind": "answer_contains", "pass": True, "detail": "ok"}])]
        r = stability.compare(self._task(["tool_used", "answer_contains"]), runs)
        by_kind = {x["kind"]: x["verdict"] for x in r["rows"]}
        self.assertEqual(by_kind["tool_used"], "stable")
        self.assertEqual(by_kind["answer_contains"], "incomplete")


class TestDryruns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dryrun_")
        self._old = dryruns.DIR
        dryruns.DIR = self.tmp

    def tearDown(self):
        dryruns.DIR = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_save_and_read_back(self):
        rec = {"passed": True, "wall": 9.5, "answer": "完整答案", "tools": ["run_python"],
               "trace": [{"t": "ai", "content": "x"}]}
        p = dryruns.save("T-1", rec)
        self.assertTrue(os.path.exists(p))
        got = dryruns.latest("T-1")
        self.assertEqual(got["answer"], "完整答案")
        self.assertEqual(got["trace"][0]["content"], "x")
        self.assertTrue(got["passed"])

    def test_list_newest_first(self):
        for i in range(3):
            dryruns.save("T-1", {"passed": i % 2 == 0, "answer": str(i)})
        runs = dryruns.list_runs("T-1")
        self.assertEqual(len(runs), 3)
        self.assertGreaterEqual(runs[0]["epoch"], runs[-1]["epoch"])

    def test_prune_keeps_limit(self):
        for i in range(6):
            dryruns.save("T-1", {"passed": True, "answer": str(i)}, )
        dryruns.prune("T-1", keep=2)
        self.assertEqual(dryruns.count("T-1"), 2)

    def test_summarize(self):
        dryruns.save("T-1", {"passed": True, "wall": 3})
        dryruns.save("T-1", {"passed": False, "wall": 4})
        s = dryruns.summarize("T-1")
        self.assertEqual(s["n"], 2)
        self.assertEqual(s["pass_rate"], 0.5)

    def test_isolated_by_task_id(self):
        dryruns.save("T-1", {"passed": True})
        dryruns.save("T-2", {"passed": True})
        self.assertEqual(dryruns.count("T-1"), 1)
        self.assertEqual(dryruns.count("T-2"), 1)

    def test_empty_is_safe(self):
        self.assertEqual(dryruns.list_runs("none"), [])
        self.assertIsNone(dryruns.latest("none"))


if __name__ == "__main__":
    unittest.main()
