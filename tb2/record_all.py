#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.record_all —— tier1 保留集回放基准构建（v4.2，方案文档阶段二-02/03）

对每道 tier1 题执行「录制 → 回放验证」闭环（质量门在闭环内）：

    switch(record, label=tb2-<task>)          # recorder 旁录 + litellm 重启热身
    tb2.run --mode agent --llm-channel record # 真跑录制（agent 真实轨迹）
    switch(replay)                            # mock_server 回放 + litellm 重启热身
    tb2.run --mode agent --llm-channel replay # 确定性回放
    门禁：replay miss == 0 且 reward 与录制一致；不过 -> 作废 fixture 重录一次

全部完成后：switch(real) 恢复基线态 + manifest 落盘
（mock/fixtures_tb2/manifest.json：题名 / 模型 / 日期 / fixture 文件 MD5 清单，
对齐 Signal65「回放文件 MD5 固化」纪律；此后任何环境开跑前先校验 MD5）。

用法（控制节点宿主机）：
    python3 -m tb2.record_all                     # 全部 tier1（selection.json）
    python3 -m tb2.record_all --tasks log-summary # 指定题（调试/补录）
    python3 -m tb2.record_all --dry-run           # 只打印计划不执行

注意：运行期间 LiteLLM 上游在 record/replay 间切换（每题 2 次重启热身，
各约 40s），期间在役对话业务推理质量受影响——须在维护窗口执行。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tb2 import llm_channel
from tb2.manifest import load_task

REPO = llm_channel.REPO
REPORT_DIR = os.path.join(REPO, "tasks", "reports")
RUN_TIMEOUT = int(os.environ.get("TB2_RECORD_TIMEOUT", "2400"))


def _log(msg):
    print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg), flush=True)


def _fixtures_diff():
    """FIXTURES_DIR 当前 .jsonl 集合（文件名 -> md5）。"""
    out = {}
    d = llm_channel.FIXTURES_DIR
    if not os.path.isdir(d):
        return out
    for fn in os.listdir(d):
        if fn.endswith(".jsonl"):
            p = os.path.join(d, fn)
            out[fn] = hashlib.md5(open(p, "rb").read()).hexdigest()
    return out


def _latest_report(task, channel):
    """取该题该通道最新报告（文件名时间戳序）。"""
    best = None
    for fn in os.listdir(REPORT_DIR):
        if fn.startswith("tb2_%s_" % task) and fn.endswith(".json"):
            try:
                d = json.load(open(os.path.join(REPORT_DIR, fn), encoding="utf-8"))
            except Exception:
                continue
            if d.get("llm_channel") == channel and d.get("mode") == "agent":
                key = fn  # tb2_<task>_<YYYYMMDD_HHMMSS>.json 字典序即时间序
                if best is None or key > best[0]:
                    best = (key, d)
    return best[1] if best else None


def _run_agent(task, tasks_dir, channel, tag):
    _log("tb2.run --task %s --mode agent --llm-channel %s --trial-tag %s"
         % (task, channel, tag))
    t0 = time.time()
    try:
        r = subprocess.run(
            [sys.executable, "-m", "tb2.run", "--task", task,
             "--tasks-dir", tasks_dir, "--mode", "agent",
             "--llm-channel", channel, "--trial-tag", tag],
            cwd=REPO, capture_output=True, text=True, timeout=RUN_TIMEOUT)
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-3:]
        for l in tail:
            _log("  | " + l[:160])
        return r.returncode, round(time.time() - t0, 1)
    except subprocess.TimeoutExpired:
        _log("  超时（%ds）" % RUN_TIMEOUT)
        return 124, round(time.time() - t0, 1)


def build_task(task, tasks_dir, attempts=2):
    """单题录+放闭环。返回 {task, ok, detail}。"""
    detail = {"task": task, "attempts": []}
    for i in range(1, attempts + 1):
        _log("=== %s 第 %d/%d 次尝试 ===" % (task, i, attempts))
        # v4.2 关键：录制与回放共用同一 trial-tag → 同一容器名。
        # 否则回放侧 skeleton 匹配返回的响应带录制容器名，agent 对旧容器执行、
        # 错误输出被骨架常数化吸收 → 轨迹同构但副作用为零（20261031 试点实证）。
        tag = "%s_a%d" % (task, i)
        try:
            llm_channel.switch("record", label="tb2-%s" % task, log=_log)
        except Exception as e:
            detail["attempts"].append({"attempt": i, "stage": "switch-record",
                                       "ok": False, "error": str(e)[:200]})
            continue
        rc_r, wall_r = _run_agent(task, tasks_dir, "record", tag)
        rec_rep = _latest_report(task, "record")

        try:
            llm_channel.switch("replay", log=_log)
        except Exception as e:
            detail["attempts"].append({"attempt": i, "stage": "switch-replay",
                                       "ok": False, "error": str(e)[:200]})
            continue
        rc_p, wall_p = _run_agent(task, tasks_dir, "replay", tag)
        rep_rep = _latest_report(task, "replay")

        ok = False
        why = []
        if rec_rep is None or rep_rep is None:
            why.append("报告缺失")
        else:
            miss = (rep_rep.get("replay_stats") or {}).get("miss")
            if miss is None or miss > 0:
                why.append("replay miss=%s" % miss)
            if rep_rep.get("reward") != rec_rep.get("reward"):
                why.append("reward 不一致（录 %s / 放 %s）"
                           % (rec_rep.get("reward"), rep_rep.get("reward")))
            if not rec_rep.get("recorded"):
                why.append("录制产物为空")
            ok = not why
        detail["attempts"].append({
            "attempt": i, "ok": ok, "why": why,
            "record": {"reward": rec_rep.get("reward") if rec_rep else None,
                       "wall": rec_rep.get("wall") if rec_rep else wall_r},
            "replay": {"reward": rep_rep.get("reward") if rep_rep else None,
                       "wall": rep_rep.get("wall") if rep_rep else wall_p,
                       "replay_stats": (rep_rep or {}).get("replay_stats")}})
        if ok:
            detail["ok"] = True
            _log("%s 闭环通过（reward=%s）" % (task, rec_rep.get("reward")))
            return detail
        _log("%s 第 %d 次尝试未过门禁：%s" % (task, i, "; ".join(why) or "未知"))
    detail["ok"] = False
    return detail


def write_manifest(results):
    """manifest 固化：题/模型/日期/全目录 fixture MD5 清单。"""
    model = ""
    try:
        model = llm_channel.conf_get("model_name", "")
    except Exception:
        pass
    # v4.2 修复：合并语义——载入既有 manifest，本次 results 只覆盖同名题，
    # 其余题的数据保留（单题重跑不得抹掉整批记录）。
    manifest = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": model,
        "fixture_version": 2,
        "namespace": "tb2-<task>（recorder label；mock_server --only-label 单题回放）",
        "tasks": {},
        "fixture_md5": _fixtures_diff(),
    }
    p = os.path.join(llm_channel.FIXTURES_DIR, "manifest.json")
    if os.path.exists(p):
        try:
            prev = json.load(open(p, encoding="utf-8"))
            manifest["tasks"].update(prev.get("tasks") or {})
            for k in ("note_merge",):
                if k in prev:
                    manifest[k] = prev[k]
        except Exception as e:
            _log("  WARN 读取既有 manifest 失败（按空表处理）: %s" % e)
    manifest["tasks"].update({t: {"ok": r.get("ok"), "attempts": r.get("attempts")}
                              for t, r in results.items()})
    os.makedirs(llm_channel.FIXTURES_DIR, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    _log("manifest 已固化: %s（fixture 文件 %d 个）" % (p, len(manifest["fixture_md5"])))
    return p


def main():
    ap = argparse.ArgumentParser(description="TB2 tier1 回放基准构建（v4.2）")
    ap.add_argument("--tasks", default="", help="逗号分隔题名；空=selection.json tier1")
    ap.add_argument("--tasks-dir", default="/home/tb2")
    ap.add_argument("--attempts", type=int, default=2, help="每题最大尝试次数")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.tasks:
        tasks = [t.strip() for t in args.tasks.split(",") if t.strip()]
    else:
        sel = json.load(open(os.path.join(REPO, "tb2", "selection.json"),
                             encoding="utf-8"))
        tasks = [t["task"] for t in sel.get("tier1_offline", [])]
    _log("计划：%d 题 -> %s" % (len(tasks), tasks))
    if args.dry_run:
        return

    results = {}
    for t in tasks:
        results[t] = build_task(t, args.tasks_dir, attempts=args.attempts)
    _log("恢复 real 通道…")
    try:
        llm_channel.switch("real", log=_log)
    except Exception as e:
        _log("恢复 real 失败（需人工处理！）： %s" % e)

    n_ok = sum(1 for r in results.values() if r.get("ok"))
    _log("闭环结果：%d/%d 通过" % (n_ok, len(results)))
    write_manifest(results)
    print(json.dumps({"ok": n_ok == len(results), "passed": n_ok,
                      "total": len(results), "detail": results},
                     ensure_ascii=False, indent=1))
    sys.exit(0 if n_ok == len(results) else 1)


if __name__ == "__main__":
    main()
