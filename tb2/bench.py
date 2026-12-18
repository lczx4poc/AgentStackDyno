#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.bench —— TB2 并发档压测引擎（v4.2，方案文档阶段三）

设计（对齐 Signal65 多进程批方法 + 方案文档 06-阶段三）：
  - 批模式：每档位并发拉起 N 个 worker 线程，每个 trial 一个独立 tb2.run
    进程（进程间零共享状态），不用编排器 vuser——并发变量只来自进程数；
  - 通道：整场扫描只在开头 switch(replay) 一次、结尾恢复 real（省去每档
    ~40s 网关重启）；CPU 采样在控制节点（本机） /proc/stat 1s 差分，
    自足不依赖 Prometheus；
  - 命名：trial-tag = c<档位>w<worker>_<seq>（reps>1 追加 _r<rep>）→ 容器名
    全局唯一；容器清理由 tb2.run 自身 finally 保证；
  - 平台期判据（方案文档阶段三-05）：并发翻倍后墙钟降幅<5% 且利用率
    p95>90% → cpu-ceiling；吞吐增幅<5% → throughput-plateau；
  - 质量门：任何 trial replay miss>0 → 该档位 invalid 计数，报告标红；
  - 单飞：flock /tmp/tb2_bench.lock；开跑前置校验通道必须处于 real 且一致
    （切换 replay 是本工具的第一个动作，与 record_all 天然互斥）。

用法：
  python3 -m tb2.bench --levels 1,2,4 --rounds 1 --reps 1 --tag <batch>
输出：
  tasks/reports/tb2bench_<tag>.json（档位× trials× cpu avg/p95/peak× 平台期判定）
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import queue
import re
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:      # 本地 Windows 开发环境无 fcntl；生产控制节点是 Linux
    fcntl = None

from tb2 import llm_channel

REPO = llm_channel.REPO
REPORTS = os.path.join(REPO, "tasks", "reports")
LOCK = "/tmp/tb2_bench.lock"
TRIAL_TIMEOUT = int(os.environ.get("TB2_TRIAL_TIMEOUT", "2400"))
TASKS_DIR = os.environ.get("TB2_TASKS_DIR", "/home/tb2")  # TB2 任务体（口径）
LOCAL_NODE = "192.0.2.10"   # 控制节点：bench 默认跑在本机
REC_HOST_IP = "192.0.2.10"  # 录制时宿主机 IP（fixture 内嵌，mock 改写基准）


# ---------------- CPU 采样器（/proc/stat 差分，1s 粒度） ----------------

def _cpu_snapshot_local():
    """读本地 /proc/stat 聚合行，返回 (total_jiffies, idle_jiffies)。"""
    with open("/proc/stat", encoding="ascii") as f:
        line = f.readline()
    parts = line.split()
    if parts[0] != "cpu":
        raise RuntimeError("/proc/stat 首行不是聚合 cpu 行")
    vals = [int(x) for x in parts[1:]]
    # Linux 口径：idle = idle + iowait
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals), idle


def _cpu_snapshot_remote(node):
    """读远端节点 /proc/stat 聚合行（ssh 单次往返；1s 粒度下开销可接受）。"""
    p = subprocess.run(["ssh", "-o", "StrictHostKeyChecking=no",
                        "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                        "root@%s" % node, "head -1 /proc/stat"],
                       capture_output=True, text=True, timeout=15)
    parts = p.stdout.split()
    if parts and parts[0] == "cpu":
        vals = [int(x) for x in parts[1:]]
        return sum(vals), vals[3] + (vals[4] if len(vals) > 4 else 0)
    raise RuntimeError("远端 /proc/stat 读取失败: %s" % p.stderr[-120:])


def _make_snapshot_fn(node):
    if node == LOCAL_NODE:
        return _cpu_snapshot_local
    return lambda: _cpu_snapshot_remote(node)


def cpu_util_from_snapshots(a, b):
    """两个 (total, idle) 快照 → 利用率 0~1；窗口无效返回 None。"""
    dt, di = b[0] - a[0], b[1] - a[1]
    if dt <= 0:
        return None
    return round(max(0.0, min(1.0, 1.0 - di / dt)), 4)


class CPUSampler(threading.Thread):
    """1s 粒度采样线程；window()/close_window() 圈定档位窗口。"""

    def __init__(self, interval=1.0, node=LOCAL_NODE):
        super().__init__(daemon=True)
        self.interval = interval
        self._snapshot = _make_snapshot_fn(node)
        self._stop = threading.Event()
        self._win = None            # 当前档位窗口名
        self.windows = {}           # name -> [util, ...]

    def window(self, name):
        self._win = name

    def close_window(self):
        self._win = None

    def run(self):
        try:
            prev = self._snapshot()
        except Exception as e:
            print("CPU 采样器启动失败: %s" % e, flush=True)
            return
        while not self._stop.wait(self.interval):
            try:
                cur = self._snapshot()
            except Exception:
                continue
            u = cpu_util_from_snapshots(prev, cur)
            prev = cur
            if u is None:
                continue
            if self._win is not None:
                self.windows.setdefault(self._win, []).append(u)

    def stop(self):
        self._stop.set()

    @staticmethod
    def stats(utils):
        if not utils:
            return {"avg": None, "p95": None, "peak": None, "n": 0}
        s = sorted(utils)
        k = max(0, min(len(s) - 1, int(round(0.95 * (len(s) - 1)))))
        return {"avg": round(statistics.fmean(s), 4),
                "p95": s[k], "peak": s[-1], "n": len(s)}


# ---------------- 负载构造与平台期判据 ----------------

def load_tasks():
    """从 manifest.json 取 9 题清单，并校验 fixture 在场。"""
    mf = os.path.join(llm_channel.FIXTURES_DIR, "manifest.json")
    with open(mf, encoding="utf-8") as f:
        m = json.load(f)
    tasks = sorted((m.get("tasks") or {}).keys())
    if not tasks:
        raise RuntimeError("manifest 无 tasks——先跑 tb2.record_all 建基准")
    missing = [t for t in tasks
               if not glob.glob(os.path.join(llm_channel.FIXTURES_DIR,
                                             "rec_*_tb2-%s.jsonl" % t))]
    if missing:
        raise RuntimeError("fixture 缺失: %s" % missing)
    return tasks


def build_worklist(tasks, rounds):
    """9 题 × rounds 轮 → [(task, seq)]；seq 全档唯一。"""
    out, seq = [], 0
    for _ in range(rounds):
        for t in tasks:
            out.append((t, seq))
            seq += 1
    return out


def plateau(prev, cur):
    """平台期判据（方案文档阶段三-05）：
    并发翻倍后墙钟降幅<5% 且利用率 p95>90% → 'cpu-ceiling'；
    吞吐增幅<5% → 'throughput-plateau'；否则 'scaling'。
    """
    if not prev or not cur:
        return None
    pt, ct = prev.get("wall"), cur.get("wall")
    pg, cg = prev.get("throughput"), cur.get("throughput")
    p95 = (cur.get("cpu") or {}).get("p95")
    verdict = "scaling"
    if pt and ct and pt > 0 and (pt - ct) / pt < 0.05:
        verdict = "wall-plateau"
    if pg and cg and pg > 0 and (cg - pg) / pg < 0.05:
        verdict = ("throughput-plateau" if verdict == "scaling"
                   else "wall+throughput-plateau")
    if verdict != "scaling" and p95 is not None and p95 > 0.90:
        verdict = verdict + "+cpu-ceiling"
    return verdict


# ---------------- trial 执行 ----------------

def _trial_env(node):
    """trial 进程环境：远端节点时注入 DOCKER_HOST（docker CLI 原生远端化，
    harness 全部 docker 子调用透明生效）+ TB2_DOCKER_HOST（提示词宿主 IP）。"""
    env = dict(os.environ)
    if node and node != LOCAL_NODE:
        env["DOCKER_HOST"] = "ssh://root@%s" % node
        env["TB2_DOCKER_HOST"] = node
    return env


def _run_trial(task, tag, log, node=LOCAL_NODE, channel="replay"):
    """单 trial：独立 tb2.run 进程。channel=replay（默认，确定性回放负载）
    或 real（真跑对照点——LLM 打真 vLLM，衡量含模型时延的全链路）。"""
    cmd = [sys.executable, "-m", "tb2.run", "--task", task, "--tasks-dir",
           TASKS_DIR, "--mode", "agent",
           "--llm-channel", channel, "--trial-tag", tag]
    tenv = _trial_env(node)
    t0 = time.monotonic()
    try:
        p = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True,
                           timeout=TRIAL_TIMEOUT, env=tenv)
        rc = p.returncode
        if rc != 0:
            tail = ((p.stderr or "") + (p.stdout or ""))[-300:].strip()
            log("trial 失败: %s %s rc=%s | %s" % (task, tag, rc,
                                                  tail.replace("\n", " | ")))
    except subprocess.TimeoutExpired:
        rc = -9
        log("trial 超时（%ds）: %s %s" % (TRIAL_TIMEOUT, task, tag))
    wall = round(time.monotonic() - t0, 1)
    # 报告定位：该 task 最新一份 replay 报告（llm_channel=replay 且为本 trial
    # 启动后新写——防止旧报告串档）
    cands = []
    for rp in glob.glob(os.path.join(REPORTS, "tb2_%s_*.json" % task)):
        try:
            if os.path.getmtime(rp) < time.time() - wall - 5:
                continue
            r = json.load(open(rp))
        except Exception:
            continue
        if r.get("llm_channel") == channel:
            cands.append((rp, r))
    rep = max(cands, key=lambda x: x[0])[1] if cands else {}
    rs = rep.get("replay_stats") or {}
    return {"task": task, "tag": tag, "rc": rc, "wall": wall,
            "reward": rep.get("reward"), "valid": rep.get("valid"),
            "miss": rs.get("miss"), "hits": rs.get("hits"),
            "agent_turns": rep.get("agent_turns"),
            "orch_thread_id": rep.get("orch_thread_id")}


def _cleanup_containers(level, suffix, log, node=LOCAL_NODE):
    """批后清容器：trial 超时被 SIGKILL 时 tb2.run 的 finally 不会执行，
    按 tag 模式 docker rm -f 兜底，杜绝容器残留（方案文档阶段三-02 命名与清理）。"""
    try:
        p = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"],
                           capture_output=True, text=True, timeout=30,
                           env=_trial_env(node))
        pat = re.compile(r"^tb2_agent_.*_c%dw\d+_\d+%s$" % (level, suffix))
        stale = [n for n in p.stdout.split() if pat.match(n)]
        for n in stale:
            subprocess.run(["docker", "rm", "-f", n], capture_output=True,
                           timeout=60)
        if stale:
            log("  批后清理残留容器 %d 个: %s" % (len(stale), stale[:3]))
    except Exception as e:
        log("  WARN 批后清容器失败: %s" % e)


def _check_node_images(node, tasks, log):
    """跨节点前置：校验远端节点已有全部 tb2/<task> 镜像（不自动分发——
    镜像分发是部署动作，用 tools/tb2_dist_images.py 单独执行）。"""
    if node == LOCAL_NODE:
        return
    p = subprocess.run(["ssh", "-o", "StrictHostKeyChecking=no",
                        "-o", "BatchMode=yes", "root@%s" % node,
                        "docker images --format '{{.Repository}}'"],
                       capture_output=True, text=True, timeout=30)
    have = set(p.stdout.split())
    missing = ["tb2/%s" % t for t in tasks if "tb2/%s" % t not in have]
    if missing:
        raise RuntimeError(
            "节点 %s 缺镜像 %d 个（先跑 tools/tb2_dist_images.py --node %s）: %s"
            % (node, len(missing), node, missing[:3]))
    log("节点 %s 镜像齐备（%d 个）" % (node, len(tasks)))


def run_level(level, rep, reps, work, log, node=LOCAL_NODE, channel="replay"):
    """一个档位（或重复）：work 分发给 level 个 worker。"""
    q = queue.Queue()
    for it in work:
        q.put(it)
    trials, tl = [], threading.Lock()
    suffix = ("_r%d" % rep) if reps > 1 else ""

    def worker(w):
        while True:
            try:
                task, seq = q.get_nowait()
            except queue.Empty:
                return
            tag = "c%dw%d_%d%s" % (level, w, seq, suffix)
            r = _run_trial(task, tag, log, node, channel)
            r["worker"] = w
            with tl:
                trials.append(r)
                log("  [%s] %s rc=%s wall=%ss reward=%s miss=%s"
                    % (tag, task, r["rc"], r["wall"], r["reward"], r["miss"]))
            q.task_done()

    t0 = time.monotonic()
    ths = [threading.Thread(target=worker, args=(w,)) for w in range(level)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    _cleanup_containers(level, suffix, log, node)
    wall = round(time.monotonic() - t0, 1)
    n = len(trials)
    walls = [t["wall"] for t in trials]
    return {"trials": sorted(trials, key=lambda x: x["tag"]), "wall": wall,
            "n": n,
            "throughput": round(n / (wall / 60.0), 3) if wall > 0 else None,
            "trial_wall_avg": round(statistics.fmean(walls), 1) if walls else None,
            "trial_wall_max": max(walls) if walls else None}


# ---------------- 主流程 ----------------

def _median_level(reps_results):
    """一个档位 N 次重复的中位数代表值（Signal65 口径：每配置 3 次取中位）。"""
    def med(key):
        vals = [r[key] for r in reps_results if r.get(key) is not None]
        return round(statistics.median(vals), 3) if vals else None

    cpu = {}
    for k in ("avg", "p95", "peak"):
        vals = [r["cpu"][k] for r in reps_results
                if (r.get("cpu") or {}).get(k) is not None]
        cpu[k] = round(statistics.median(vals), 4) if vals else None
    return {"reps": len(reps_results), "wall": med("wall"),
            "throughput": med("throughput"),
            "trial_wall_max": med("trial_wall_max"), "cpu": cpu,
            "invalid": sum(r.get("invalid") or 0 for r in reps_results)}


def main():
    ap = argparse.ArgumentParser(description="TB2 并发档压测（v4.2）")
    ap.add_argument("--levels", default="1,2,4",
                    help="逗号分隔并发档位（默认 1,2,4）")
    ap.add_argument("--rounds", type=int, default=1,
                    help="9 题 × rounds = 每档位 trial 总数（默认 1）")
    ap.add_argument("--reps", type=int, default=1,
                    help="每档位重复次数取中位数（默认 1）")
    ap.add_argument("--tag", default=datetime.now().strftime("%Y%m%d_%H%M%S"),
                    help="批次标签（进报告名与 trial-tag 前置语境）")
    ap.add_argument("--node", default=LOCAL_NODE,
                    help="沙箱节点 IP（默认控制节点本机 %s；远端需先分发镜像）" % LOCAL_NODE)
    ap.add_argument("--channel", choices=["replay", "real"], default="replay",
                    help="负载通道：replay=录制回放（确定性，默认）；"
                         "real=真跑对照点（要求起点为 real 态，不切网关）")
    args = ap.parse_args()

    def log(m):
        print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), m), flush=True)

    if fcntl is None:
        print("WARN: 无 fcntl（非 Linux），跳过单飞锁")
        return _main(args, log)
    with open(LOCK, "w") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("另一场 bench 正在进行（%s 被占）" % LOCK)
            return 1
        return _main(args, log)


def _main(args, log):
    levels = [int(x) for x in str(args.levels).split(",") if x.strip()]
    tasks = load_tasks()
    log("批次 %s：档位 %s × 9题×%d 轮 × %d 次重复（trial 上限 %ds）"
        % (args.tag, levels, args.rounds, args.reps, TRIAL_TIMEOUT))

    st = llm_channel.state_full()
    if args.channel == "replay":
        if st["channel"] != "real" or not st["consistent"]:
            raise RuntimeError("当前通道 %s/一致=%s —— replay 批次要求从 real 态出发"
                               % (st["channel"], st["consistent"]))
    else:
        if st["channel"] != "real" or not st["consistent"]:
            raise RuntimeError("real 对照批次要求当前即 real 态（不切网关），"
                               "实际 %s/一致=%s" % (st["channel"], st["consistent"]))
    _check_node_images(args.node, tasks, log)

    sampler = CPUSampler(node=args.node)
    sampler.start()
    batch = {"batch": args.tag,
             "started_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "tasks": tasks, "rounds": args.rounds, "reps": args.reps,
             "levels": levels, "trial_timeout": TRIAL_TIMEOUT,
             "channel": args.channel, "node": args.node,
             "cpu_source": "/proc/stat@%s" % args.node,
             "result": [], "medians": {}}
    try:
        if args.channel == "replay":
            log("切换 replay 通道…")
            llm_channel.switch("replay", log=log)
        else:
            log("real 对照批次：不切网关，trial 直打真 vLLM")
        prev_med = None
        for L in levels:
            reps_results = []
            for rep in range(1, args.reps + 1):
                name = "L%d_r%d" % (L, rep)
                work = build_worklist(tasks, args.rounds)
                log("=== 档位 %d（重复 %d/%d，%d trials）==="
                    % (L, rep, args.reps, len(work)))
                sampler.window(name)
                lv = run_level(L, rep, args.reps, work, log,
                               args.node, args.channel)
                sampler.close_window()
                lv.update({"level": L, "rep": rep, "window": name,
                           "cpu": CPUSampler.stats(sampler.windows.get(name, []))})
                lv["invalid"] = sum(1 for t in lv["trials"]
                                    if t["miss"] not in (0, None))
                reps_results.append(lv)
                batch["result"].append(lv)
                log("档位 %d 重复 %d/%d 完成：wall=%ss 吞吐=%s trials/min cpu=%s"
                    % (L, rep, args.reps, lv["wall"], lv["throughput"],
                       json.dumps(lv["cpu"])))
            # 每配置 N 次取中位数（方案文档阶段三-06），verdict 走中位数链
            med = _median_level(reps_results)
            med.update({"level": L, "verdict": plateau(prev_med, med)})
            if med["verdict"] and med["verdict"] != "scaling":
                log("  档位 %d 中位数平台期判定: %s" % (L, med["verdict"]))
            prev_med = med
            batch["medians"][str(L)] = med
    finally:
        if args.channel == "replay":
            try:
                log("恢复 real 通道…")
                llm_channel.switch("real", log=log)
            except Exception as e:
                log("!! 恢复 real 失败（须人工核查）: %s" % e)
        sampler.stop()

    batch["finished_at"] = datetime.now(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    os.makedirs(REPORTS, exist_ok=True)
    out = os.path.join(REPORTS, "tb2bench_%s.json" % args.tag)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(batch, f, ensure_ascii=False, indent=1)
    log("批次报告: %s" % out)
    # v4.3：批次自动入索引（bench_history），供 --compare / --gate 使用。
    # 归档失败不影响压测结果本身（索引是附加产物，不是判据）。
    try:
        from tb2 import bench_history
        bench_history.archive(batch)
        log("批次已入索引: tasks/reports/bench_index.jsonl")
    except Exception as e:                       # noqa: BLE001
        log("!! 批次入索引失败（不影响本批次结果）: %s" % e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
