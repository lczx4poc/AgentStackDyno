#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""portal.publishing —— 自制题入库（4.2c-3）

入库不是"把草稿标记为正式"这么简单，它要同时钉住四件事：

1. **判据就位**：没有判据的题无法判分，拒绝入库（roadmap：判据不自动入库，
   机器起草人拍板；入的是人确认过的那份 judge）。
2. **跑过才算数**：至少有一次试跑档案或录制 manifest，杜绝"抱着模板直接转正"。
3. **进自制套件**：追加到 suites/selfmade.json——这是能力标尺，与 TB2 权威集、
   LOOP/OPS/RB 自产题库并列，互不覆盖。
4. **捆录制结论**：把最近一次一键录制的 verdict / miss / 快照摘要写进
   publish_meta，门禁据此判断"回放是否还能信"。

任务文件仍是 tasks/tasks/<ID>.json，靠 origin 字段区分自制题与手工题；
ai_draft 标记在这里被摘掉，此后该题在题目库里就是一条正式题。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)

TASK_DIR = os.environ.get("ASD_TASK_DIR") or os.path.join(_ROOT, "tasks", "tasks")
SUITE_DIR = os.environ.get("ASD_SUITE_DIR") or os.path.join(_ROOT, "tasks", "suites")
SUITE = "selfmade"
SUITE_NAME = "自制题集"
SUITE_DESC = "AI 出题 + 人工确认判据的自持题集（能力标尺：换模型同口径前后对比）"

_LOCK = threading.RLock()  # publish 内会调 add_to_suite，同线程重入
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$")


def suite_path(name=SUITE):
    return os.path.join(SUITE_DIR, name + ".json")


def load_suite(name=SUITE):
    try:
        with open(suite_path(name), encoding="utf-8") as f:
            s = json.load(f) or {}
    except Exception:
        s = {}
    s.setdefault("name", SUITE_NAME if name == SUITE else name)
    s.setdefault("desc", SUITE_DESC)
    s.setdefault("conc", 1)
    s.setdefault("tasks", [])
    return s


def add_to_suite(tid, name=SUITE):
    """幂等追加：已在套件内不重复、不打乱既有顺序。"""
    with _LOCK:
        s = load_suite(name)
        if tid not in s["tasks"]:
            s["tasks"].append(tid)
        os.makedirs(SUITE_DIR, exist_ok=True)
        tmp = suite_path(name) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
        os.replace(tmp, suite_path(name))
        return s["tasks"]


def remove_from_suite(tid, name=SUITE):
    with _LOCK:
        s = load_suite(name)
        if tid in s["tasks"]:
            s["tasks"] = [x for x in s["tasks"] if x != tid]
            with open(suite_path(name), "w", encoding="utf-8") as f:
                json.dump(s, f, ensure_ascii=False, indent=2)
        return s["tasks"]


def read_task(tid):
    p = os.path.join(TASK_DIR, tid + ".json")
    if not os.path.isfile(p):
        return None, p
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f), p
    except Exception:
        return None, p


def _recording_brief(manifest):
    if not manifest:
        return None
    snap = manifest.get("snapshot") or {}
    return {"verdict": manifest.get("verdict"),
            "reason": manifest.get("verdict_reason"),
            "miss": manifest.get("replay", {}).get("miss") if manifest.get("replay") else None,
            "attempts": manifest.get("attempts"),
            "recorded_at": manifest.get("recorded_at"),
            "snapshot_digest": snap.get("digest"),
            "label": manifest.get("label")}


def publish(tid, opts=None, manifest=None, dryrun_count=0):
    """入库。返回 (code, payload)。opts 可带 stability 结论（三连跑摘要）。"""
    opts = opts or {}
    tid = str(tid or "").strip()
    if not _ID_RE.match(tid):
        return 400, {"ok": False, "error": "非法任务ID"}
    task, path = read_task(tid)
    if task is None:
        return 404, {"ok": False, "error": "任务不存在: %s" % tid}
    judges = ((task.get("expected") or {}).get("judge")) or []
    if not judges:
        return 400, {"ok": False, "error": "该题没有判据，不能入库（先起草并确认判据）"}
    rec = _recording_brief(manifest)
    if not rec and not dryrun_count:
        return 400, {"ok": False,
                     "error": "该题还没有试跑记录或录制结果，请先试跑（或用一键录制验证）再入库"}
    if rec and rec.get("verdict") == "INVALID":
        return 409, {"ok": False,
                     "error": "最近一次录制判 INVALID（环境快照不一致），请重录后再入库"}

    was_draft = bool(task.get("ai_draft"))
    task.pop("ai_draft", None)
    task.pop("ai_meta", None)
    task["origin"] = task.get("origin") or "ai"
    kinds = sorted({str(j.get("kind")) for j in judges if isinstance(j, dict)})
    task["publish_meta"] = {
        "published_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "judges": len(judges),
        "judge_kinds": kinds,
        "suite": SUITE,
        "stability": opts.get("stability"),
        "recording": rec,
        "first_publish": was_draft,
    }
    with _LOCK:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(task, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    members = add_to_suite(tid, SUITE)
    return 200, {"ok": True, "id": tid, "suite": SUITE, "suite_tasks": members,
                 "publish_meta": task["publish_meta"]}
