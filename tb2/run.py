#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.run —— TB2 单题执行 CLI（4.2b / v4.2，扩回放基准）

用法（在 docker 宿主机上，默认控制节点）：
    python3 -m tb2.run --task sqlite-db-truncate --tasks-dir /home/tb2 --mode oracle
    python3 -m tb2.run --task sqlite-db-truncate --tasks-dir /home/tb2 --mode agent
    # v4.2 回放基准（通道切换由控制台 / tb2.record_all 负责，本命令只校验）：
    python3 -m tb2.run --task log-summary --mode agent --llm-channel record
    python3 -m tb2.run --task log-summary --mode agent --llm-channel replay

模式：
  oracle  容器内执行 solution/solve.sh 参考解（管线自检，仅维护者用；
          TB2 纪律：参考解与判分对 agent 不可见）
  agent   经编排器提交真任务：query = 桥接说明（容器名/宿主机/docker exec 用法）
          + instruction.md 原文；agent 通过 ssh 工具执行 docker exec 操作容器

LLM 通道（v4.2，--llm-channel，仅 agent 模式生效）：
  real    现状（默认）：编排器推理走真实 vLLM
  record  录制：编排器推理经 recorder(:9302) 旁录 fixture 后转真实 vLLM
  replay  回放：编排器推理走 mock_server(:9301) 按 fixture 确定性回放；
          质量门 = replay miss == 0（miss>0 该 trial 记 INVALID，rec.valid=False）

产物：tasks/reports/tb2_<task>_<ts>.json（reward / 各阶段耗时 / 判分日志尾部 /
orch_thread_id（预留的 Langfuse session join 键）/ llm_channel / 回放统计）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tb2 import harness
from tb2.manifest import load_task

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(ROOT, "tasks", "reports")
DOCKER_HOST_IP = os.environ.get("TB2_DOCKER_HOST", "192.0.2.10")


def _agent_query(manifest, container):
    return (
        "你在 docker 宿主机 %s 上有一个已启动的容器，容器名：%s。\n"
        "通过 SSH 工具连接 %s，用 `docker exec %s <命令>` 的方式在容器内完成下面的任务。\n"
        "容器内的工作目录是 /app；只操作该容器，不要动宿主机其他内容；"
        "任务完成即结束，不要重启容器。\n"
        "\n===== 任务书（TB2 instruction.md 原文）=====\n%s"
        % (DOCKER_HOST_IP, container, DOCKER_HOST_IP, container,
           manifest["instruction"])
    )


# ---------------- v4.2：LLM 通道校验与回放/录制统计 ----------------

def _check_channel(channel):
    """agent 模式跑题前校验通道一致性（不擅自切网关——切换是通道级显式操作）。"""
    from tb2 import llm_channel
    st = llm_channel.state_full()
    if not st["consistent"]:
        raise RuntimeError(
            "LLM 通道与预期不符（channel=%s, yaml=%s, recorder_ok=%s, mock_ok=%s）；"
            "请先经控制台 / tb2.record_all 切换通道"
            % (st["channel"], st["yaml_base"],
               st["recorder"].get("ok"), st["mock"].get("ok")))
    return st


def _mock_stats_snapshot(label=None):
    """v4.2：label 级快照（tb2-<task>）——并发回放时全局计数器会被其他
    trial 串染，per_label 才是本 trial 的真实口径；旧 mock 无 per_label 回退全局。"""
    from tb2 import llm_channel
    h = llm_channel.mock_health()
    keys = ("hits", "miss", "exact", "skeleton", "deep")
    if label:
        if "per_label" not in h:      # 旧 mock（无 per_label 字段）才回退全局
            return {k: int(h.get(k) or 0) for k in keys}
        pl = (h.get("per_label") or {}).get(label) or {}   # 键未建立=本 trial 零计数
        return {k: int(pl.get(k) or 0) for k in keys}
    return {k: int(h.get(k) or 0) for k in keys}


def _mock_stats_delta(before, after):
    """回放门禁统计：delta>0 的 miss 即整批重跑信号（方案文档阶段二-03）。
    键集取并集——before 缺失（异常路径）时仍能暴露 after 侧 miss。"""
    keys = set(before) | set(after)
    return {k: after.get(k, 0) - before.get(k, 0) for k in keys}


def _recorder_snapshot():
    from tb2 import llm_channel
    h = llm_channel.recorder_health()
    return {"records": int(h.get("records") or 0), "stream": int(h.get("stream") or 0)}


def main():
    ap = argparse.ArgumentParser(description="TB2 单题执行（4.2b / 回放基准）")
    ap.add_argument("--task", required=True)
    ap.add_argument("--tasks-dir", default="/home/tb2")
    ap.add_argument("--mode", choices=["oracle", "agent"], default="oracle")
    ap.add_argument("--llm-channel", choices=["real", "record", "replay"],
                    default="real", help="LLM 通道（仅 agent 模式；切换在控制台完成）")
    ap.add_argument("--trial-tag", default=str(int(time.time())),
                    help="trial 标签（进容器名）。v4.2 关键：录制与回放共用同一 tag "
                         "→ 容器名一致 → 录制响应里的 docker exec 命令在回放侧直接有效"
                         "（否则旧容器名 + skeleton 常数化 = 轨迹同构但副作用为零，"
                         "20261031 试点实证）。并发档每 trial 用不同 tag。")
    ap.add_argument("--keep", action="store_true", help="保留容器（排障用）")
    args = ap.parse_args()

    task_dir = os.path.join(args.tasks_dir, args.task)
    manifest = load_task(task_dir)
    image = "tb2/%s" % args.task
    container = "tb2_agent_%s_%s" % (args.task, args.trial_tag)
    rec = {"task": args.task, "mode": args.mode, "category": manifest["category"],
           "difficulty": manifest["difficulty"],
           "llm_channel": args.llm_channel if args.mode == "agent" else "real",
           "t_start": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    t0 = time.time()
    mock_before = None
    try:
        if args.mode == "agent" and args.llm_channel != "real":
            _check_channel(args.llm_channel)
            if args.llm_channel == "replay":
                mock_before = _mock_stats_snapshot("tb2-%s" % args.task)
        rec["build"] = harness.build_image(task_dir, image)
        harness.run_container(container, image, cpus=manifest["cpus"],
                              memory_mb=manifest["memory_mb"])
        rec["uv"] = harness.uv_bootstrap(container)
        rec["cv2_deps"] = harness.ensure_cv2_deps(container, task_dir)
        if args.mode == "oracle":
            solve_sec = max(manifest["agent_timeout_sec"],
                            int(os.environ.get("TB2_SOLVE_POLL", "0")))
            solve_rc, solve_tail = harness.run_solution(
                container, os.path.join(task_dir, "solution", "solve.sh"),
                timeout_sec=solve_sec)
            rec["oracle_rc"] = solve_rc
            rec["oracle_tail"] = solve_tail
        else:
            from tasks.taskrun import submit  # 复用统一提交（内部令牌/超时口径同源）
            resp = submit(_agent_query(manifest, container), "tb2-runner",
                          manifest["agent_timeout_sec"] + 30)
            # v4.2：记录编排 thread_id——Langfuse trace session_id 与之
            # 全等（main.py metadata.langfuse_session_id），归因由时间窗升级为精确 join
            rec["orch_thread_id"] = str(resp.get("thread_id") or "")
            msgs = resp.get("messages", [])
            rec["agent_answer"] = (msgs[-1].get("content") or "")[-400:] if msgs else ""
            rec["agent_turns"] = len(msgs)
        rec["verify"] = harness.verify(container,
                                       os.path.join(task_dir, "tests"),
                                       timeout_sec=manifest["verifier_timeout_sec"])
        rec["reward"] = rec["verify"].get("reward")
        rec["passed"] = rec["reward"] == "1"
        # 通道统计收尾（放 verify 后，覆盖 agent 全部 LLM 调用）
        if args.mode == "agent" and args.llm_channel != "real":
            if args.llm_channel == "replay":
                from tb2 import llm_channel
                delta = _mock_stats_delta(
                    mock_before or {},
                    _mock_stats_snapshot("tb2-%s" % args.task))
                rec["replay_stats"] = delta
                # 质量门：miss>0 即 INVALID（防止部分真调用混入污染对比）
                rec["valid"] = delta.get("miss", 0) == 0
            else:  # record
                snap = _recorder_snapshot()
                rec["recorded"] = snap  # 批次累计计数（差值由 record_all 按 label 估算）
    except Exception as e:
        rec["passed"] = False
        rec["valid"] = False
        rec["error"] = str(e)[:300]
    finally:
        rec["wall"] = round(time.time() - t0, 1)
        if not args.keep:
            try:
                harness.cleanup(container)
            except Exception:
                pass
    os.makedirs(REPORT_DIR, exist_ok=True)
    out = os.path.join(REPORT_DIR, "tb2_%s_%s.json"
                       % (args.task, datetime.now().strftime("%Y%m%d_%H%M%S")))
    json.dump(rec, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(json.dumps({k: rec.get(k) for k in
                      ("task", "mode", "llm_channel", "reward", "passed", "valid",
                       "wall", "error")},
                     ensure_ascii=False))
    print("report: %s" % out)
    # 回放态质量门：reward=1 但 miss>0 也算失败（exit 1）
    ok = rec.get("passed") and rec.get("valid", True)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
