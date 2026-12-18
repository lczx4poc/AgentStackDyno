#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.matrix —— TB2 质量×性能矩阵（4.2c 执行层融合 / v4.2，对标 Signal65 方法论）

把 TB2 报告（reward / wall / agent_turns）与网关侧 LLM 用量（LiteLLM SpendLogs，
数据节点）按时间窗 join 成"质量 × 性能"矩阵：
    每题一行：reward（质量）+ wall / LLM 请求数 / tokens / LLM 净耗时（性能）。

归因口径（v4.2）：
  · 时间窗归因 = [t_start - 前 ≥10s, t_start + wall + 后 ≥45s]（UTC；SpendLogs
    startTime 为 UTC——已在 2026-10-31 sqlite-db-truncate 真跑报告上验证吻合）；
    前提是控制台单飞锁保证串行，若窗口重叠则标记 overlap=1（该行数字仅供参考）。
  · 精确归因（trace_session → Langfuse session_id）为 v4.2 范围；
    agent 报告已记录编排 thread_id（orch_thread_id），为升级预留 join 键。

oracle 行不产生 LLM 用量（solve.sh 容器内执行），矩阵只列 wall。

仅 Python3 标准库；psql 走 subprocess（与 portal._obs_psql 同一通道口径）。
"""
from __future__ import annotations

import glob
import json
import os
import re
import subprocess
from datetime import datetime, timedelta

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(REPO, "tasks", "reports")

# 连接参数：env 优先，其次 tb2/matrix.env（运行期凭据文件，gitignored，不随部署载荷走）；
# 均缺失 → db_ready=False 优雅降级（矩阵仅含质量/耗时列）。口令不进代码（secret_scan 纪律）。
PG_HOST = os.environ.get("TB2_LITELLM_PG_HOST", "192.0.2.11")
PG_PORT = os.environ.get("TB2_LITELLM_PG_PORT", "5432")
PG_USER = os.environ.get("TB2_LITELLM_PG_USER", "agent")
PG_DB = os.environ.get("TB2_LITELLM_PG_DB", "litellm")

WIN_PRE_SEC = 10     # 查询窗前扩（clock skew 余量）
WIN_POST_SEC = 45    # 查询窗后扩（verify 判分期在 LLM 调用结束后）


def pg_password():
    """口令：环境变量 > tb2/matrix.env；缺失返回空串。"""
    v = os.environ.get("TB2_LITELLM_PG_PASSWORD")
    if v:
        return v
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "matrix.env"), encoding="utf-8") as f:
            for line in f:
                if line.startswith("TB2_LITELLM_PG_PASSWORD="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def parse_tstart(s):
    """报告 t_start（ISO 8601 UTC，如 2026-10-31T04:05:15Z）→ naive UTC datetime。"""
    if not s:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})", str(s))
    if not m:
        return None
    try:
        return datetime.strptime("%s %s" % (m.group(1), m.group(2)), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def load_reports():
    """扫描 tb2 报告，每个 (task, mode) 取文件名时间戳最新；保留矩阵所需字段。"""
    out = {}
    for p in glob.glob(os.path.join(REPORT_DIR, "tb2_*_*.json")):
        b = os.path.basename(p)
        m = re.match(r"^tb2_(.+)_(\d{8}_\d{6})\.json$", b)
        if not m:
            continue
        task, ts = m.group(1), m.group(2)
        try:
            d = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        mode = d.get("mode")
        if mode not in ("oracle", "agent"):
            continue
        key = (task, mode)
        cur = out.get(key)
        if cur is None or ts > cur["file_ts"]:
            out[key] = {"task": task, "mode": mode, "file_ts": ts,
                        "reward": str(d.get("reward")) if d.get("reward") is not None else None,
                        "wall": d.get("wall"),
                        "turns": d.get("agent_turns"),
                        "t_start": d.get("t_start"),
                        "thread_id": d.get("orch_thread_id") or "",
                        "error": (d.get("error") or "")[:120]}
    return out


def windows_of(reports):
    """agent 报告 → [(task, rec, t0, t1)]（未扩边的真实运行区间，UTC）。"""
    wins = []
    for (task, mode), rec in sorted(reports.items()):
        if mode != "agent":
            continue
        t0 = parse_tstart(rec.get("t_start"))
        wall = rec.get("wall")
        if t0 is None or not isinstance(wall, (int, float)):
            continue
        wins.append((task, rec, t0,
                     t0 + timedelta(seconds=float(wall))))
    return wins


def padded(win, pre=WIN_PRE_SEC, post=WIN_POST_SEC):
    """运行区间 → 查询窗（前扩 pre 后扩 post；扩边只用于取数，不参与重叠判定）。"""
    _, _, t0, t1 = win
    return t0 - timedelta(seconds=pre), t1 + timedelta(seconds=post)


def overlap_map(wins):
    """真实运行区间（未扩边）重叠检测：串行衔接（t1==s2）不算重叠。"""
    bad = {}
    for i, w1 in enumerate(wins):
        for j, w2 in enumerate(wins):
            if i != j and w1[2] < w2[3] and w2[2] < w1[3]:
                bad[w1[0]] = True
    return bad


def _q(literal):
    return literal.strftime("%Y-%m-%d %H:%M:%S")


def usage_for_window(start_dt, end_dt, timeout=20):
    """单窗口 LLM 用量聚合（SpendLogs.startTime 为 UTC）。失败返回 None。"""
    sql = ("SELECT count(*), coalesce(sum(prompt_tokens),0), coalesce(sum(completion_tokens),0), "
           "coalesce(sum(request_duration_ms),0), coalesce(max(request_duration_ms),0) "
           "FROM \"LiteLLM_SpendLogs\" WHERE \"startTime\" >= '%s' AND \"startTime\" <= '%s'"
           % (_q(start_dt), _q(end_dt)))
    try:
        env = dict(os.environ, PGPASSWORD=pg_password())
        p = subprocess.run(
            ["psql", "-h", PG_HOST, "-p", PG_PORT, "-U", PG_USER, "-d", PG_DB,
             "-A", "-F", "|", "-t", "-c", sql],
            capture_output=True, text=True, timeout=timeout, env=env)
        if p.returncode != 0 or not p.stdout.strip():
            return None
        f = p.stdout.strip().split("|")
        return {"calls": int(f[0]), "prompt_tokens": int(f[1]),
                "completion_tokens": int(f[2]), "llm_ms": int(f[3]),
                "max_ms": int(f[4])}
    except Exception:
        return None


def build(reports=None, probe_db=True):
    """矩阵构建主入口。db_ready=False 时 rows 的用量字段为 null（页面降级显示）。"""
    reports = reports if reports is not None else load_reports()
    wins = windows_of(reports)
    ov = overlap_map(wins)
    usage = {}
    db_ready = False
    if wins:
        if probe_db:
            qs, qe = padded(wins[0])
            sample = usage_for_window(qs, qe, timeout=8)
            db_ready = sample is not None
        else:
            db_ready = True  # 跳过探测（单测打桩/调用方已知库可用）
    for win in wins:
        task = win[0]
        qs, qe = padded(win)
        u = usage_for_window(qs, qe) if db_ready else None
        if u is not None:
            usage[task] = u
    rows = []
    for (task, mode), rec in sorted(reports.items()):
        row = {"task": task, "mode": mode, "reward": rec.get("reward"),
               "wall": rec.get("wall"), "ts": rec.get("file_ts"),
               "t_start": rec.get("t_start"), "thread_id": rec.get("thread_id")}
        if mode == "agent":
            row["turns"] = rec.get("turns")
            u = usage.get(task)
            row.update({"calls": u["calls"] if u else None,
                        "prompt_tokens": u["prompt_tokens"] if u else None,
                        "completion_tokens": u["completion_tokens"] if u else None,
                        "total_tokens": (u["prompt_tokens"] + u["completion_tokens"]) if u else None,
                        "llm_sec": round(u["llm_ms"] / 1000.0, 1) if u else None,
                        "avg_ms": int(u["llm_ms"] / u["calls"]) if u and u["calls"] else None,
                        "overlap": 1 if ov.get(task) else 0})
        rows.append(row)
    ag = [r for r in rows if r["mode"] == "agent" and r.get("calls") is not None]
    tot_calls = sum(r["calls"] for r in ag)
    tot_tokens = sum(r["total_tokens"] for r in ag)
    summary = {
        "agent_rows": len([r for r in rows if r["mode"] == "agent"]),
        "agent_with_usage": len(ag),
        "total_calls": tot_calls,
        "total_tokens": tot_tokens,
        "mean_tokens_per_task": int(tot_tokens / len(ag)) if ag else None,
        "mean_wall": round(sum(r["wall"] for r in ag
                               if isinstance(r.get("wall"), (int, float))) / len(ag), 1) if ag else None,
        "mean_llm_ratio": None,
    }
    ratios = [r["llm_sec"] / r["wall"] for r in ag
              if r.get("llm_sec") and isinstance(r.get("wall"), (int, float)) and r["wall"]]
    if ratios:
        summary["mean_llm_ratio"] = round(sum(ratios) / len(ratios), 3)
    return {"ok": True, "db_ready": db_ready,
            "attribution": ("time-window(UTC, pre+%ds/post+%ds) over LiteLLM SpendLogs @ %s；"
                            "控制台单飞串行前提下窗口归因精确，overlap 行仅供参考"
                            % (WIN_PRE_SEC, WIN_POST_SEC, PG_HOST))
                           if db_ready else
                           "用量库凭据未配置（env 或 tb2/matrix.env 缺 TB2_LITELLM_PG_PASSWORD）",
            "rows": rows, "summary": summary}


_MX = {"ts": 0.0, "data": None}


def cached(ttl=60.0, force=False):
    """60s 缓存（控制台 /api/matrix 用）。"""
    import time
    if force or _MX["data"] is None or time.time() - _MX["ts"] > ttl:
        try:
            _MX["data"] = build()
        except Exception as e:
            _MX["data"] = {"ok": False, "error": str(e)[:200]}
        _MX["ts"] = time.time()
    return _MX["data"]
