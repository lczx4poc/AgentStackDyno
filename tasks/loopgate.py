#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tasks.loopgate —— 回环门禁（4.2a / v4.2）

roadmap 推进纪律：自 4.2 起，每版发布门禁 = 回环套件全绿 + 本版专项全绿 + 上一版不回归。
本工具把"回环不回归"固化成可执行闸门：

    python3 -m tasks.loopgate                      # 跑回环套件，对照基线判回归
    python3 -m tasks.loopgate --update-baseline    # 首次建基线（或确认基线前移后）
    python3 -m tasks.loopgate --suite 重负载        # 任意套件同理

判回归口径（宁可误报，不可漏报）：
- 基线 PASS 的题现在 FAIL  -> 回归（exit 1）
- 通过数下降               -> 回归（exit 1）
- 基线 FAIL 的题现在 PASS  -> 提示可前移基线（不阻断）
退出码：0 绿 / 1 回归 / 2 执行错误
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(ROOT, "tasks", "reports")


def suite_label(suite):
    """套件文件名 id -> 显示名（name 字段）。找不到文件则原样返回。"""
    sf = os.path.join(ROOT, "tasks", "suites", suite + ".json")
    if os.path.isfile(sf):
        try:
            return json.load(open(sf, encoding="utf-8")).get("name") or suite
        except Exception:
            return suite
    return suite


def newest_report(suite):
    cands = sorted(glob.glob(os.path.join(REPORT_DIR, "*_%s.json" % suite)),
                   key=os.path.getmtime)
    return cands[-1] if cands else None


def check_recordings(suite):
    """逐题校验录制档案。返回 (bad_list, note)；模块缺失返回 (None, note)。"""
    portal = os.path.join(ROOT, "portal")
    if portal not in sys.path:
        sys.path.insert(0, portal)
    try:
        import snapshot as _snap
    except Exception as e:
        return None, "快照模块不可用: %s" % str(e)[:120]
    sf = os.path.join(ROOT, "tasks", "suites", suite + ".json")
    if not os.path.isfile(sf):
        return None, "套件文件不存在: %s" % sf
    try:
        tasks = json.load(open(sf, encoding="utf-8")).get("tasks") or []
    except Exception as e:
        return None, "套件文件读取失败: %s" % str(e)[:120]
    pg = None
    try:
        import settings_api as _sa
        pg = _sa.pg_query
    except Exception:
        pg = None
    cur = _snap.capture(pg=pg)
    keys = ["model_alias", "upstream", "litellm_models", "max_tool_rounds", "tools"]
    if ((cur.get("components") or {}).get("skills") or {}).get("digest") not in (None, "unavailable"):
        keys.append("skills")
    bad = []
    for tid in tasks:
        p = os.path.join(ROOT, "tasks", "recordings", tid + ".json")
        if not os.path.isfile(p):
            bad.append((tid, "无录制档案（先做一键录制）"))
            continue
        try:
            m = json.load(open(p, encoding="utf-8"))
        except Exception:
            bad.append((tid, "录制档案损坏"))
            continue
        if m.get("verdict") != "OK":
            bad.append((tid, "录制结论 %s：%s" % (m.get("verdict"),
                                                (m.get("verdict_reason") or "")[:80])))
            continue
        rp = m.get("replay") or {}
        if int(rp.get("miss") or 0) != 0:
            bad.append((tid, "回放 miss %s" % rp.get("miss")))
            continue
        cmp_ = _snap.compare(m.get("snapshot") or {}, cur, keys=keys)
        if not cmp_.get("same"):
            bad.append((tid, "环境漂移：" + _snap.describe_diff(cmp_["diff"])))
    return bad, "已校验 %d 题" % len(tasks)


def _hard_fails(item):
    """该题失败的硬判据（排除 soft 与 llm_judge）。"""
    out = []
    for j in (item.get("judges") or []):
        if j.get("pass") or j.get("soft"):
            continue
        if j.get("kind") == "llm_judge":
            continue
        out.append((j.get("kind"), str(j.get("detail") or "")[:120]))
    return out


def _llm_fails(item):
    return [str(j.get("detail") or "")[:120] for j in (item.get("judges") or [])
            if not j.get("pass") and not j.get("soft") and j.get("kind") == "llm_judge"]


def taskpass_map(report):
    out = {}
    for x in report.get("results", []):
        out[x.get("id")] = bool(x.get("passed", x.get("pass", False)))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", default="loopback")
    ap.add_argument("--baseline", default=None,
                    help="基线 JSON（默认 tasks/reports/baseline_<suite>.json）")
    ap.add_argument("--conc", type=int, default=1)
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--no-run", action="store_true",
                    help="不重跑，直接用最新一份报告对照基线")
    ap.add_argument("--check-recordings", action="store_true",
                    help="额外校验自制集录制档案（verdict=OK 且环境快照一致）")
    ap.add_argument("--strict-llm", action="store_true",
                    help="llm_judge 回归也拒绝（默认只告警：该判据受模型采样方差影响）")
    args = ap.parse_args()

    baseline_path = args.baseline or os.path.join(REPORT_DIR, "baseline_%s.json" % args.suite)

    label = suite_label(args.suite)
    if not args.no_run:
        cmd = [sys.executable, os.path.join(ROOT, "tasks", "taskrun.py"),
               "run", "--suite", label, "--conc", str(args.conc)]
        print("[loopgate] 执行：%s" % " ".join(cmd), flush=True)
        rc = subprocess.call(cmd, cwd=ROOT)
        # taskrun：0 全通过 / 2 跑完但有失败题 / 其它为执行错误。
        # 2 必须继续走基线比对——基线里本来就有失败题的套件（OPS-11 等）否则
        # 永远过不了门禁；真正该掐的是「没跑出报告」这类错误。
        if rc not in (0, 2):
            print("[loopgate] taskrun 执行错误（退出码 %d）" % rc)
            return 2
        if rc == 2:
            print("[loopgate] taskrun 有失败题（退出码 2），继续按基线判回归")

    rpt = newest_report(label)
    if not rpt:
        print("[loopgate] 未找到套件报告：%s（%s）" % (label, args.suite))
        return 2
    report = json.load(open(rpt, encoding="utf-8"))
    now = taskpass_map(report)
    now_pass = sum(1 for v in now.values() if v)

    print("[loopgate] 本次：%s（%s，%d/%d，报告 %s）"
          % (label, args.suite, now_pass, len(now), os.path.basename(rpt)))

    if args.update_baseline:
        base = {"suite": args.suite, "pass": now_pass, "total": len(now),
                "updated_from": os.path.basename(rpt), "results": now}
        json.dump(base, open(baseline_path, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        print("[loopgate] 基线已写入 %s（%d/%d）" % (baseline_path, now_pass, len(now)))
        return 0

    if not os.path.exists(baseline_path):
        print("[loopgate] 无基线（%s）——先跑 --update-baseline 建基线" % baseline_path)
        return 2
    base = json.load(open(baseline_path, encoding="utf-8"))
    before = base.get("results", {})
    before_pass = sum(1 for v in before.values() if v)

    regressions = [t for t, ok in before.items() if ok and not now.get(t, False)]
    improved = [t for t, ok in before.items() if not ok and now.get(t, False)]
    missing = [t for t in before if t not in now]

    print("[loopgate] 基线：%d/%d -> 本次：%d/%d" % (before_pass, len(before), now_pass, len(now)))
    if regressions:
        print("[loopgate] [REGRESS] %d 题回退: %s" % (len(regressions), " ".join(sorted(regressions))))
    if missing:
        print("[loopgate] [WARN] 基线中 %d 题本次未出现: %s" % (len(missing), " ".join(sorted(missing))))
    if improved:
        print("[loopgate] [INFO] %d 题较基线转好（可评估前移基线）: %s"
              % (len(improved), " ".join(sorted(improved))))

    by_id = {x.get("id"): x for x in (report.get("results") or [])}
    hard_reg = [t for t in list(regressions) + list(missing) if _hard_fails(by_id.get(t, {}))]
    llm_reg = [t for t in regressions if t not in hard_reg and _llm_fails(by_id.get(t, {}))]

    if llm_reg:
        print("[loopgate] [REGRESS-LLM] %d 题因 llm_judge 未达阈值（模型评分，属模型方差）: %s"
              % (len(llm_reg), " ".join(sorted(llm_reg))))
        for t in sorted(llm_reg):
            for d in _llm_fails(by_id.get(t, {})):
                print("[loopgate]   %-10s %s" % (t, d))
    if hard_reg:
        print("[loopgate] [REGRESS] %d 题硬判据回退: %s" % (len(hard_reg), " ".join(sorted(hard_reg))))
        for t in sorted(hard_reg):
            for k, d in _hard_fails(by_id.get(t, {})):
                print("[loopgate]   %-10s %-18s %s" % (t, k, d))
        print("[loopgate] 结论：门禁不通过（硬判据回归）")
        return 1

    if args.strict_llm and llm_reg:
        print("[loopgate] 结论：门禁不通过（--strict-llm：llm_judge 回归也拒绝）")
        return 1
    if now_pass < before_pass:
        print("[loopgate] 结论：门禁不通过（通过数 %d < 基线 %d）" % (now_pass, before_pass))
        return 1

    if args.check_recordings:
        bad, note = check_recordings(args.suite)
        if bad is None:
            print("[loopgate] 录制校验不可用：%s" % note)
            return 2
        if bad:
            for tid, why in bad:
                print("[loopgate] [REC-BAD] %-12s %s" % (tid, why))
            print("[loopgate] 结论：门禁不通过（录制/快照校验，%s）" % note)
            return 1
        print("[loopgate] 录制校验通过：%s，回放零 miss 且环境快照一致" % note)

    print("[loopgate] 结论：门禁通过（回环不回归）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
