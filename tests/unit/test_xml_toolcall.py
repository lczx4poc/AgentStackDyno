# -*- coding: utf-8 -*-
"""v4.3：answer 节点 XML 工具调用解析/剥离 单测（纯标准库，系统 python 可跑）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "orchestrator", "app"))

from xml_toolcall import (has_xml_tool_calls, parse_xml_tool_calls,   # noqa: E402
                          strip_xml_tool_calls)

SINGLE = """<tool_call>
<function=mcp_ssh_run_command>
<parameter=command>
ls -la /app
</parameter>
</function>
</tool_call>"""

EDIT = """<tool_call>
<function=mcp_ssh_edit_file>
<parameter=path>
/app/recover.py
</parameter>
<parameter=edits>
[{"oldText": "SRC = 1", "newText": "SRC = 2"}]
</parameter>
</function>
</tool_call>"""


class TestXmlToolCall(unittest.TestCase):
    def test_parse_single_string_param(self):
        calls = parse_xml_tool_calls(SINGLE)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "mcp_ssh_run_command")
        self.assertEqual(calls[0]["args"]["command"], "ls -la /app")

    def test_parse_json_param(self):
        calls = parse_xml_tool_calls(EDIT)
        self.assertEqual(calls[0]["name"], "mcp_ssh_edit_file")
        self.assertEqual(calls[0]["args"]["path"], "/app/recover.py")
        self.assertIsInstance(calls[0]["args"]["edits"], list)
        self.assertEqual(calls[0]["args"]["edits"][0]["oldText"], "SRC = 1")

    def test_parse_multiple_calls(self):
        calls = parse_xml_tool_calls(SINGLE + "\n" + EDIT)
        self.assertEqual([c["name"] for c in calls],
                         ["mcp_ssh_run_command", "mcp_ssh_edit_file"])

    def test_parse_without_wrapper(self):
        calls = parse_xml_tool_calls("<function=mcp_ssh_read_file>\n"
                                     "<parameter=path>/app/a.py</parameter>\n</function>")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["args"]["path"], "/app/a.py")

    def test_plain_text_has_no_call(self):
        self.assertFalse(has_xml_tool_calls("任务已完成，输出文件在 /app/recover.json"))
        self.assertEqual(parse_xml_tool_calls("普通回答"), [])

    def test_strip_keeps_prose(self):
        text = "先说明一下：\n" + SINGLE + "\n以上就是结果。"
        out = strip_xml_tool_calls(text)
        self.assertNotIn("<tool_call>", out)
        self.assertNotIn("<function=", out)
        self.assertIn("先说明一下", out)
        self.assertIn("以上就是结果", out)

    def test_strip_truncated_block(self):
        text = "结果如下：\n<tool_call>\n<function=mcp_ssh_run_command>\n<parameter=command>ls"
        out = strip_xml_tool_calls(text)
        self.assertNotIn("<tool_call>", out)
        self.assertNotIn("<function=", out)
        self.assertIn("结果如下", out)


if __name__ == "__main__":
    unittest.main()
