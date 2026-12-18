#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.manifest 单测（4.2b / v4.2）：task.toml 轻量解析 + manifest 装载"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tb2.manifest import parse_task_toml, load_task

SAMPLE = """
schema_version = "1.2"

[task]
name = "terminal-bench/sqlite-db-truncate"
description = "Recover a truncated sqlite database"

[metadata]
difficulty = "medium"
category = "debugging"
tags = ["sqlite"]

[verifier]
timeout_sec = 600

[agent]
timeout_sec = 900

[environment]
build_timeout_sec = 600
docker_image = "alexgshaw/sqlite-db-truncate:20251031"
cpus = 1
memory_mb = 2048
gpus = 0
"""


class TestParseToml(unittest.TestCase):
    def test_sections_and_scalars(self):
        t = parse_task_toml(SAMPLE)
        self.assertEqual(t["metadata"]["difficulty"], "medium")
        self.assertEqual(t["metadata"]["category"], "debugging")
        self.assertEqual(t["agent"]["timeout_sec"], 900)
        self.assertEqual(t["environment"]["cpus"], 1)
        self.assertEqual(t["environment"]["memory_mb"], 2048)
        self.assertEqual(t["environment"]["gpus"], 0)
        self.assertEqual(t["verifier"]["timeout_sec"], 600)

    def test_string_with_colon(self):
        t = parse_task_toml(SAMPLE)
        self.assertEqual(t["task"]["name"], "terminal-bench/sqlite-db-truncate")

    def test_comments_and_blank(self):
        t = parse_task_toml("# comment\n\n[a]\nx = 5\n")
        self.assertEqual(t["a"]["x"], 5)

    def test_array_value(self):
        t = parse_task_toml('[a]\nx = ["p", "q"]\n')
        self.assertEqual(t["a"]["x"], ["p", "q"])


class TestLoadTask(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "environment"))
        open(os.path.join(self.tmp, "task.toml"), "w", encoding="utf-8").write(SAMPLE)
        open(os.path.join(self.tmp, "instruction.md"), "w", encoding="utf-8").write(
            "Fix the database at /app/data.db.\n")

    def test_load_manifest(self):
        m = load_task(self.tmp)
        self.assertEqual(m["difficulty"], "medium")
        self.assertEqual(m["agent_timeout_sec"], 900)
        self.assertEqual(m["docker_image"], "alexgshaw/sqlite-db-truncate:20251031")
        self.assertIn("data.db", m["instruction"])

    def test_missing_instruction_fails(self):
        os.remove(os.path.join(self.tmp, "instruction.md"))
        with self.assertRaises(FileNotFoundError):
            load_task(self.tmp)


if __name__ == "__main__":
    unittest.main()
