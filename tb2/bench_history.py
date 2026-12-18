#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.bench_history —— TB2 并发批次的归档与回归门禁（v4.3）

v4.2 的 bench 只产出"一次性扫描"报告，无法回答三个日常问题：
  1) 这次和上次比，吞吐/CPU/invalid 变好还是变差？
  2) 换了模型、换了包、换了机器之后，有没有性能回退？
  3) 能不能像 gate.py 对 reward 那样，对"性能"也设一道自动门禁？

本模块提供三件事：
  - archive：把 bench 批次报告摘要写入 tasks/reports/bench_index.jsonl（按 tag 幂等）；
  - compare：同配置两个批次的逐档位对比（吞吐 / 墙钟 / CPU avg·p95·peak / invalid）；
  - gate   ：回归判定——吞吐跌幅超阈值、出现 invalid、档位缺失、配置不一致均 FAIL。

用法：
  python3 -m tb2.bench_history --list
  python3 -m tb2.bench_history --archive tasks/reports/tb2bench_<tag>.json
  python3 -m tb2.bench_history --compare d10baseline d10med1
  python3 -m tb2.bench_history --gate --base d10baseline --cur d10med1 --max-drop 20

设计纪律（对齐 gate.py 的锚定原则）：
  - 对比只允许同配置：rounds / reps / tasks 集合 / channel / node 必须一致，
    否则判为 CONFIG_MISMATCH，不做数字比较（不同口径的差值毫无意义）；
  - 档位取交集比较，当前批次缺基础批次的档位算 violation（少测了不等于没退化）；
  - invalid（replay miss>0）任何一档出现即 FAIL——质量不达标时性能数字无意义。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORTS = os.path.join(REPO, "tasks", "reports")
INDEX = os.path.join(REPORTS, "bench_index.jsonl")

DEFAULT_MAX_DROP = 20.0      # 吞吐允许的最大跌幅（%）
DEFAULT_MAX_INVALID = 0      # 允许的 invalid trial 数（质量门）


# ---------------- 基础读写 ----------------

def _medians(batch):
    """取 medians；老报告（早期）可能只有 result，则按档位取最后一次重复。"""
    med = batch.get("medians") or {}
    if med:
        return med
    out = {}
    for lv in batch.get("result") or []:
        out[str(lv.get("level"))] = lv
    return out


def config_sig(batch):
    """对比口径的配置指纹——不一致就不许比。"""
    return {
        "rounds": batch.get("rounds"),
        "reps": batch.get("reps"),
        "channel": batch.get("channel"),
        "node": batch.get("node"),
        "tasks": sorted(batch.get("tasks") or []),
    }


def summarize(batch):
    """把一份 batch 报告压缩成索引记录（只留对比要用的字段）。"""
    med = _medians(batch)
    levels = {}
    for k, v in med.items():
        cpu = v.get("cpu") or {}
        levels[str(k)] = {
            "wall": v.get("wall"),
            "throughput": v.get("throughput"),
            "invalid": v.get("invalid") or 0,
            "cpu_avg": cpu.get("avg"),
            "cpu_p95": cpu.get("p95"),
            "cpu_peak": cpu.get("peak"),
            "verdict": v.get("verdict"),
        }
    return {
        "tag": batch.get("batch"),
        "started_at": batch.get("started_at"),
        "finished_at": batch.get("finished_at"),
        "channel": batch.get("channel"),
        "node": batch.get("node"),
        "rounds": batch.get("rounds"),
        "reps": batch.get("reps"),
        "n_tasks": len(batch.get("tasks") or []),
        "levels": levels,
        "config": config_sig(batch),
    }


def load_index(path=INDEX):
    """读索引（JSONL）；坏行跳过，不让一行脏数据毁掉整个索引。"""
    if not os.path.isfile(path):
        return []
    rows = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def write_index(rows, path=INDEX):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def archive(batch_or_path, path=INDEX):
    """归档一份批次；同 tag 覆盖（幂等），返回索引记录。"""
    if isinstance(batch_or_path, str):
        with open(batch_or_path, encoding="utf-8") as f:
            batch = json.load(f)
    else:
        batch = batch_or_path
    rec = summarize(batch)
    if not rec.get("tag"):
        raise ValueError("批次报告缺 batch 字段，无法归档")
    rows = [r for r in load_index(path) if r.get("tag") != rec["tag"]]
    rows.append(rec)
    rows.sort(key=lambda r: r.get("finished_at") or r.get("started_at") or "")
    write_index(rows, path)
    return rec


def get_row(tag, path=INDEX, rows=None):
    for r in rows if rows is not None else load_index(path):
        if r.get("tag") == tag:
            return r
    return None


# ---------------- 对比与门禁 ----------------

def compare(base, cur):
    """逐档位对比（base/cur 均为索引记录）。返回行列表。"""
    rows = []
    bl, cl = base.get("levels") or {}, cur.get("levels") or {}
    for lv in sorted(set(bl) | set(cl), key=lambda x: int(x) if str(x).isdigit() else 0):
        b, c = bl.get(lv) or {}, cl.get(lv) or {}
        bt, ct = b.get("throughput"), c.get("throughput")
        delta = None
        if bt and ct is not None:
            delta = round((ct - bt) / bt * 100.0, 1)
        bp, cp = b.get("cpu_p95"), c.get("cpu_p95")
        rows.append({
            "level": lv,
            "base_throughput": bt, "cur_throughput": ct, "delta_pct": delta,
            "base_wall": b.get("wall"), "cur_wall": c.get("wall"),
            "cpu_p95_base": bp, "cpu_p95_cur": cp,
            "invalid_base": b.get("invalid"), "invalid_cur": c.get("invalid"),
            "missing": b == {} or c == {},
        })
    return rows


def gate(base, cur, max_drop=DEFAULT_MAX_DROP, max_invalid=DEFAULT_MAX_INVALID):
    """回归判定。返回 {"ok": bool, "reason": str, "rows": [...], "violations": [...]}"""
    violations = []
    if base is None or cur is None:
        return {"ok": False, "reason": "MISSING_BATCH",
                "rows": [], "violations": ["找不到指定批次（先用 --list 确认 tag）"]}

    if config_sig({"rounds": base.get("rounds"), "reps": base.get("reps"),
                   "channel": base.get("channel"), "node": base.get("node"),
                   "tasks": (base.get("config") or {}).get("tasks")}) != \
       config_sig({"rounds": cur.get("rounds"), "reps": cur.get("reps"),
                   "channel": cur.get("channel"), "node": cur.get("node"),
                   "tasks": (cur.get("config") or {}).get("tasks")}):
        return {"ok": False, "reason": "CONFIG_MISMATCH", "rows": [],
                "violations": ["两批次配置口径不一致（rounds/reps/channel/node/tasks 必须相同）"]}

    rows = compare(base, cur)
    for r in rows:
        if r["missing"]:
            violations.append("档位 L%s 仅一侧存在" % r["level"])
            continue
        if r["invalid_cur"]:
            violations.append("档位 L%s 出现 %d 个 invalid trial"
                              % (r["level"], r["invalid_cur"]))
        if r["delta_pct"] is not None and r["delta_pct"] < -abs(max_drop):
            violations.append("档位 L%s 吞吐回退 %.1f%%（阈值 -%.0f%%）"
                              % (r["level"], r["delta_pct"], abs(max_drop)))
    return {"ok": not violations, "reason": "OK" if not violations else "REGRESSION",
            "rows": rows, "violations": violations}


# ---------------- 报表 ----------------

def format_rows(rows):
    lines = ["档位 | 基础吞吐 | 当前吞吐 | 变化% | 墙钟(s) 基础→当前 | CPU p95 基础→当前 | invalid",
             "-----|---------|---------|-------|-------------------|---------------------|--------"]
    for r in rows:
        lines.append("L%-3s | %-7s | %-7s | %-5s | %s→%s | %s→%s | %s→%s" % (
            r["level"], r["base_throughput"], r["cur_throughput"],
            ("%+.1f" % r["delta_pct"]) if r["delta_pct"] is not None else "-",
            r["base_wall"], r["cur_wall"], r["cpu_p95_base"], r["cpu_p95_cur"],
            r["invalid_base"], r["invalid_cur"]))
    return "\n".join(lines)


def format_index(rows):
    lines = ["tag | 时间 | 通道 | 档位 | 吞吐(trials/min) | invalid"]
    for r in rows:
        lv = r.get("levels") or {}
        tput = ", ".join("L%s=%s" % (k, v.get("throughput")) for k, v in sorted(
            lv.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0))
        inv = sum((v.get("invalid") or 0) for v in lv.values())
        lines.append("%s | %s | %s | %s | %s | %d" % (
            r.get("tag"), (r.get("finished_at") or r.get("started_at") or "")[:19],
            r.get("channel"), ",".join(sorted(lv)), tput, inv))
    return "\n".join(lines)


def latest(path=INDEX, channel=None):
    rows = [r for r in load_index(path) if not channel or r.get("channel") == channel]
    return rows[-1] if rows else None


def previous(tag, path=INDEX):
    """取同一配置口径下、该 tag 之前的一个批次（用于"和上次比"）。"""
    rows = load_index(path)
    cur = get_row(tag, path, rows)
    if not cur:
        return None
    same = [r for r in rows[:rows.index(cur)]
            if r.get("config") == cur.get("config")]
    return same[-1] if same else None


# ---------------- CLI ----------------

def main(argv=None):
    ap = argparse.ArgumentParser(description="TB2 批次归档 / 对比 / 回归门禁（v4.3）")
    ap.add_argument("--index", default=INDEX, help="索引文件路径")
    ap.add_argument("--list", action="store_true", help="列出已归档批次")
    ap.add_argument("--archive", metavar="REPORT_JSON", help="归档一份批次报告")
    ap.add_argument("--archive-all", action="store_true", help="把 reports 下所有 tb2bench_*.json 归档")
    ap.add_argument("--compare", nargs=2, metavar=("BASE", "CUR"), help="对比两个批次")
    ap.add_argument("--gate", action="store_true", help="执行回归门禁")
    ap.add_argument("--base", help="门禁基础批次 tag")
    ap.add_argument("--cur", help="门禁当前批次 tag（缺省取最新；'prev' 取同配置上一批）")
    ap.add_argument("--max-drop", type=float, default=DEFAULT_MAX_DROP, help="吞吐最大跌幅%%，默认 20")
    ap.add_argument("--max-invalid", type=int, default=DEFAULT_MAX_INVALID, help="允许 invalid 数，默认 0")
    a = ap.parse_args(argv)

    if a.archive_all:
        import glob
        n = 0
        for p in sorted(glob.glob(os.path.join(REPORTS, "tb2bench_*.json"))):
            try:
                archive(p, a.index)
                n += 1
            except Exception as e:                      # noqa: BLE001
                print("SKIP %s: %s" % (os.path.basename(p), e))
        print("ARCHIVED %d" % n)

    if a.archive:
        rec = archive(a.archive, a.index)
        print("ARCHIVED %s (levels=%s)" % (rec["tag"], ",".join(sorted(rec["levels"]))))

    if a.list:
        rows = load_index(a.index)
        print(format_index(rows) if rows else "（索引为空，先 --archive / --archive-all）")

    if a.compare:
        b, c = get_row(a.compare[0], a.index), get_row(a.compare[1], a.index)
        g = gate(b, c, max_drop=10 ** 9)     # 对比不判罚，只看数字；配置不一致仍拦
        if g["reason"] == "MISSING_BATCH":
            print("MISSING_BATCH"); return 2
        if g["reason"] == "CONFIG_MISMATCH":
            print("CONFIG_MISMATCH（口径不同，拒绝比较）"); return 2
        print(format_rows(g["rows"]))
        if a.compare[1]:
            print("\n（变化% = 当前相对基础；负值=吞吐下降）")

    if a.gate:
        base = get_row(a.base, a.index) if a.base else None
        cur_tag = a.cur or None
        if cur_tag in (None, "latest"):
            cur = latest(a.index)
        elif cur_tag == "prev":
            cur = previous(a.base, a.index)
        else:
            cur = get_row(cur_tag, a.index)
        res = gate(base, cur, a.max_drop, a.max_invalid)
        print("基础批次: %s" % (base or {}).get("tag"))
        print("当前批次: %s" % (cur or {}).get("tag"))
        if res["rows"]:
            print(format_rows(res["rows"]))
        if res["ok"]:
            print("\nGATE PASS（%s）" % res["reason"])
            return 0
        print("\nGATE FAIL（%s）" % res["reason"])
        for v in res["violations"]:
            print("  - %s" % v)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
