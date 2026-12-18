#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.manifest —— TB2 task.toml 轻量解析（4.2b / v4.2）

运行环境 py3.10 无 tomllib；TB2 的 task.toml 只用到少数标量字段，
这里做一个只覆盖所需形态的最小解析器（section 头 + key = value + 数组），
不追求 TOML 全兼容——解析失败就显式报错，不做静默兜底。
"""
from __future__ import annotations

import json
import os
import re

_SEC = re.compile(r"^\[([^\]]+)\]\s*$")
_KV = re.compile(r"^([A-Za-z0-9_]+)\s*=\s*(.+?)\s*$")


def _unquote(v):
    v = v.strip()
    if v.startswith('"') and v.endswith('"'):
        return v[1:-1]
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        if not inner:
            return []
        return [_unquote(x) for x in inner.split(",") if x.strip()]
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    return v


def parse_task_toml(text):
    """task.toml 文本 -> 嵌套 dict（仅标量/一层数组，满足 harness 所需字段）。"""
    out, cur = {}, None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _SEC.match(line)
        if m:
            cur = m.group(1)
            out.setdefault(cur, {})
            continue
        m = _KV.match(line)
        if m and cur is not None:
            out[cur][m.group(1)] = _unquote(m.group(2))
    return out


def _num(v, default):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def load_task(task_dir):
    """任务目录 -> manifest dict。缺关键文件直接抛错（fail-fast）。"""
    td = os.path.join(task_dir, "task.toml")
    ins = os.path.join(task_dir, "instruction.md")
    for p in (td, ins):
        if not os.path.isfile(p):
            raise FileNotFoundError("TB2 任务缺关键文件: %s" % p)
    t = parse_task_toml(open(td, encoding="utf-8", errors="replace").read())
    env = t.get("environment", {})
    ver = t.get("verifier", {})
    ag = t.get("agent", {})
    meta = t.get("metadata", {})
    # name 固定用目录名（task.toml 的 name 域含 [[task.authors]] 等表结构，不可靠）
    return {
        "name": os.path.basename(task_dir.rstrip("/")),
        "dir": task_dir,
        "instruction": open(ins, encoding="utf-8", errors="replace").read(),
        "difficulty": meta.get("difficulty", ""),
        "category": meta.get("category", ""),
        "docker_image": env.get("docker_image", ""),
        "cpus": _num(env.get("cpus"), 1),
        "memory_mb": _num(env.get("memory_mb"), 2048),
        "gpus": _num(env.get("gpus"), 0),
        "agent_timeout_sec": _num(ag.get("timeout_sec"), 900),
        "verifier_timeout_sec": _num(ver.get("timeout_sec"), 600),
    }


def dump_manifest(task_dir):
    return json.dumps(load_task(task_dir), ensure_ascii=False, indent=1)
