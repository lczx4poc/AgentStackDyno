#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.gate —— TB2 通道版本门禁（v4.2，TB2 基准锚定原则）

与 tasks/loopgate.py 同模式：
  python3 -m tb2.gate --baseline tasks/reports/baseline_tb2.json
      对基线内每题，取 tasks/reports/ 下该题该模式最新 real 通道报告，
      reward 相对基线不许回退（1 -> 0/None 即回归，exit 1）。
  python3 -m tb2.gate --baseline ... --update-baseline \
      --from-summaries /tmp/tb2_oracle_summary.jsonl:/tmp/tb2_agent_summary.jsonl
      从批量汇总重建基线（reward 以最新报告为准，缺失题不收）。

基线结构：
  {"note":..., "updated_from": {...},
   "oracle": {task: "1"|"0"}, "agent": {task: "1"|"0"},
   "agent_sec": {task: sec}}
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(ROOT, "tasks", "reports")


def latest_report(task, mode, channel="real"):
    # 报告名内嵌时间戳（tb2_<task>_<YYYYMMDD_HHMMSS>.json），按文件名取最新——
    # 控制节点文件系统 mtime 粒度粗（秒级同值），mtime 排序不可靠（20261031 实证）。
    # v4.2：只认 real 通道报告（llm_channel 缺失视为 real——时代旧报告
    # 无此字段且均为真跑），防止 replay/record 烟囱批次污染锚点
    # （实证：smoke replay 报告 reward=0 压住 agent 锚点致 gate FAIL）。
    pats = glob.glob(os.path.join(REPORT_DIR, "tb2_%s_*.json" % task))
    for p in sorted(pats, key=lambda x: os.path.basename(x), reverse=True):
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        if d.get("mode") != mode:
            continue
        if channel and (d.get("llm_channel") or "real") != channel:
            continue
        return d, p
    return None, None


def collect_baseline(summary_files):
    """批量汇总 jsonl -> 基线草稿（reward 从最新报告回读）。"""
    base = {"oracle": {}, "agent": {}, "agent_sec": {}, "updated_from": {}}
    for sf in summary_files:
        mode = "agent" if "agent" in os.path.basename(sf) else "oracle"
        for line in open(sf, encoding="utf-8", errors="replace"):
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            task = rec.get("task")
            if not task:
                continue
            d, p = latest_report(task, mode)
            if d is None:
                continue
            base[mode][task] = str(d.get("reward"))
            base["updated_from"][task] = os.path.basename(p)
            if mode == "agent" and d.get("wall"):
                base["agent_sec"][task] = d["wall"]
    return base


def collect_baseline_reports(tasks=None):
    """现有最新报告 -> 基线草稿（控制台「人拍板」刷新通道，v4.2）。

    task 集合缺省 = 报告目录中出现过的全部 tb2_*_*.json 题名；
    传入 tasks（列表）时仅限这些题。reward 从最新报告回读，缺失题不收。
    """
    base = {"oracle": {}, "agent": {}, "agent_sec": {}, "updated_from": {}}
    if not tasks:
        seen = set()
        for p in glob.glob(os.path.join(REPORT_DIR, "tb2_*_*.json")):
            b = os.path.basename(p)
            m = re.match(r"^tb2_(.+)_(\d{8}_\d{6})\.json$", b)
            if m:
                seen.add(m.group(1))
        tasks = sorted(seen)
    for task in tasks:
        for mode in ("oracle", "agent"):
            d, p = latest_report(task, mode)
            if d is None:
                continue
            base[mode][task] = str(d.get("reward"))
            base["updated_from"][task] = os.path.basename(p)
            if mode == "agent" and d.get("wall"):
                base["agent_sec"][task] = d["wall"]
    return base


def check(baseline_path, modes=("oracle", "agent")):
    b = json.load(open(baseline_path, encoding="utf-8"))
    regressions, checked = [], 0
    for mode in modes:
        for task, base_reward in sorted(b.get(mode, {}).items()):
            if base_reward != "1":
                continue  # 基线本就是 0 的题不设锚（登记性条目）
            d, p = latest_report(task, mode)
            checked += 1
            now = str(d.get("reward")) if d else None
            if now != "1":
                regressions.append((mode, task, base_reward, now,
                                    os.path.basename(p) if p else "-"))
    return checked, regressions


def main():
    ap = argparse.ArgumentParser(description="TB2 版本门禁")
    ap.add_argument("--baseline", default=os.path.join(REPORT_DIR, "baseline_tb2.json"))
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--from-summaries", default="",
                    help="逗号分隔的批量汇总 jsonl（oracle,agent 顺序任意）")
    ap.add_argument("--from-reports", action="store_true",
                    help="从 tasks/reports 现有最新报告重建基线（控制台人拍板通道）")
    ap.add_argument("--tasks", default="",
                    help="--from-reports 时仅限这些题（逗号分隔；默认=报告目录全部题）")
    ap.add_argument("--note", default="")
    ap.add_argument("--modes", default="oracle,agent",
                    help="核对哪些通道，逗号分隔（默认 oracle,agent）")
    ap.add_argument("--soft", action="store_true",
                    help="软核对：回归只告警不失败（agent 通道受模型方差影响）")
    args = ap.parse_args()

    if args.update_baseline:
        if args.from_reports:
            tasks = [t for t in args.tasks.split(",") if t]
            base = collect_baseline_reports(tasks or None)
        else:
            files = [s for s in args.from_summaries.split(",") if s]
            if not files:
                print("--update-baseline 需要 --from-summaries 或 --from-reports",
                      file=sys.stderr)
                sys.exit(2)
            base = collect_baseline(files)
        base["note"] = args.note or "TB2 基线（oracle=参考解自检，agent=真模型真跑）"
        json.dump(base, open(args.baseline, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        print("baseline updated: %s" % args.baseline)
        print("oracle: %d 题 | agent: %d 题"
              % (len(base["oracle"]), len(base["agent"])))
        sys.exit(0)

    modes = tuple(m.strip() for m in args.modes.split(",") if m.strip())
    checked, regressions = check(args.baseline, modes)
    print("TB2 gate: %d 个锚点核对完成（通道 %s）" % (checked, ",".join(modes)))
    if regressions:
        for mode, task, was, now, rpt in regressions:
            print("%s [%s] %s: baseline=%s now=%s (%s)"
                  % ("WARN-SOFT-REGRESSION" if args.soft else "REGRESSION",
                     mode, task, was, now, rpt))
        if args.soft:
            print("TB2 gate: 软核对有回退（不阻断），需人工判断是否属模型方差")
            sys.exit(0)
        sys.exit(1)
    print("TB2 gate: 无回退，PASS")


if __name__ == "__main__":
    main()
