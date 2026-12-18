# -*- coding: utf-8 -*-
"""v4.35：界面双语词典的自检。

为什么要这几条：
1. 词典是「以渲染文本为键」的，写成 Python dict 后重复键会被静默覆盖，肉眼很难发现——
   用 ast 数一遍字面量里的键数，和 len(ZH2EN) 对不上就说明有重复。
2. 规则写错正则在浏览器里只会静默不生效（try/catch 吞掉），所以在这里先编译一遍。
3. 英文值里残留中文，只会在界面上露一半，机器检查比翻页面可靠。
"""
import ast
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "..", "portal", "i18n_ui.py")

import sys
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "portal")))
import i18n_ui  # noqa: E402

CJK = re.compile(r"[\u4e00-\u9fff]")
# 允许英文值里保留中文的白名单（对照原文用的括注、示例、术语行）
WHITELIST = set()


class TestDict(unittest.TestCase):
    def test_source_exists(self):
        self.assertTrue(os.path.isfile(SRC), "找不到 portal/i18n_ui.py")

    def test_no_duplicate_keys(self):
        tree = ast.parse(open(SRC, encoding="utf-8").read())
        for node in tree.body:
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "ZH2EN":
                keys = [k.value for k in node.value.keys]
                dup = {k for k in keys if keys.count(k) > 1}
                self.assertEqual(dup, set(), "重复键（后者会静默覆盖前者）: %s" % sorted(dup)[:5])
                self.assertEqual(len(keys), len(i18n_ui.ZH2EN))
                return
        self.fail("源码里没有 ZH2EN 赋值")

    def test_keys_are_clean(self):
        for k in i18n_ui.ZH2EN:
            self.assertTrue(k.strip(), "空键")
            self.assertEqual(k, k.strip(), "键有首尾空白，永远匹配不上: %r" % k)
            self.assertNotIn("  ", k, "键里有连续空格，渲染文本已折叠为单空格: %r" % k)

    def test_values_are_english(self):
        bad = [k for k, v in i18n_ui.ZH2EN.items()
               if CJK.search(str(v)) and k not in WHITELIST]
        self.assertEqual(bad, [], "英文值里仍有中文: %s" % bad[:5])

    def test_rules_compile(self):
        self.assertGreater(len(i18n_ui.RULES), 40, "规则太少，多半是文件没接上")
        for pat, rep in i18n_ui.RULES:
            try:
                rx = re.compile(pat)
            except re.error as e:
                self.fail("规则正则写错 %r: %s" % (pat, e))
            self.assertTrue(pat.startswith("^"), "规则应整段匹配（^ 开头）: %r" % pat)
            self.assertIsInstance(rep, str)
            # 占位符不能超过正则分组数
            groups = rx.groups
            for m in re.finditer(r"\$(\d+)", rep):
                self.assertLessEqual(int(m.group(1)), groups,
                                     "替换串引用了不存在的分组 $%s: %r" % (m.group(1), rep))

    def test_rules_are_ordered_specific_first(self):
        """宽松规则不能排在具体规则前面，否则具体规则永远不生效。"""
        pats = [p for p, _ in i18n_ui.RULES]
        for i, p in enumerate(pats):
            if p == r"^环境：(.*)$":
                for q in pats[i + 1:]:
                    self.assertFalse(q.startswith("^环境："),
                                     "具体的环境规则排在了通配之后，不会生效: %r" % q)


class TestCoverage(unittest.TestCase):
    """页面壳/导航/登录页这些服务端产出的文案必须有译名。"""

    MUST = ["总览", "部署与运维", "测试中心", "智能对话", "知识库", "观测分析", "系统配置",
            "测试向导", "测试集管理", "权威套件", "集群伸缩", "模型接入", "技能管理", "用户管理",
            "登录 · AgentStack Portal", "立即登录", "验证码", "记住我（登录会话延长至 30 天）",
            "帮助", "退出登录", "用户手册", "收起", "加载中…", "保存", "取消", "删除"]

    def test_must_have(self):
        miss = [k for k in self.MUST if k not in i18n_ui.ZH2EN]
        self.assertEqual(miss, [], "缺少关键界面文案译名: %s" % miss)


if __name__ == "__main__":
    unittest.main()
