"""4.2c-2 稳定性检测：同题多次试跑后，逐条比对判据通过情况。

判定口径（与会话口径一致，写死在代码里以免解释漂移）
------------------------------------------------------
- 全部通过            → stable（稳定，可进基线门禁）
- 全部不通过          → always_fail（恒不过：判据过严或题面没说清，需人看）
- 通过情况不一致      → unstable（可能不稳定：附三次实际 detail，允许入库但不计门禁）
- 某次缺该条记录      → incomplete（判据在两次跑之间被改过，不可比）

为什么"不稳定也允许入库"：模型本身有采样随机性，一条判据时过时不过，
把它剔掉会掩盖真实的波动；标出来、不进基线，比删掉更有信息量。
"""
import json


def _key(j):
    return (j.get("kind"), json.dumps(j.get("value"), ensure_ascii=False, sort_keys=True),
            j.get("check"))


def _find(judges, j, idx):
    """优先按位置对齐（同一份题目判据顺序不变），kind 不符时按 kind+value 兜底搜索。"""
    if idx < len(judges):
        rec = judges[idx]
        if rec.get("kind") == j.get("kind"):
            return rec
    k = _key(j)
    for rec in judges:
        if _key(rec) == k:
            return rec
    return None


def compare(task, runs):
    """返回逐条判定结果。

    runs：试跑档案列表（新在前或旧在前均可，内部会按 epoch 升序重排）。
    """
    runs = [r for r in (runs or []) if isinstance(r, dict)]
    runs.sort(key=lambda r: r.get("epoch") or 0)
    judges = (task.get("expected") or {}).get("judge") or []
    rows = []
    for idx, j in enumerate(judges):
        marks, details, missing = [], [], 0
        for r in runs:
            rec = _find(r.get("judges") or [], j, idx)
            if rec is None:
                marks.append(None)
                details.append("（该次试跑未记录此判据）")
                missing += 1
            else:
                marks.append(bool(rec.get("pass")))
                details.append(str(rec.get("detail") or "")[:160])
        ok = [m for m in marks if m is True]
        bad = [m for m in marks if m is False]
        if missing:
            verdict = "incomplete"
        elif not bad:
            verdict = "stable"
        elif not ok:
            verdict = "always_fail"
        else:
            verdict = "unstable"
        rows.append({
            "index": idx,
            "kind": j.get("kind"),
            "value": j.get("value"),
            "check": j.get("check"),
            "marks": [("✓" if m is True else "✗" if m is False else "?") for m in marks],
            "pass_count": len(ok),
            "total": len(marks),
            "verdict": verdict,
            "details": details,
        })

    order = {"unstable": 0, "always_fail": 1, "incomplete": 2, "stable": 3}
    rows.sort(key=lambda r: (order.get(r["verdict"], 9), r["index"]))
    counts = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    return {
        "n_runs": len(runs),
        "n_judges": len(judges),
        "counts": counts,
        "rows": rows,
        # 整体结论：只要有 unstable/always_fail/incomplete 就不能算稳定
        "verdict": ("stable" if rows and counts.get("stable") == len(rows)
                    else "unstable" if (counts.get("unstable") or counts.get("always_fail"))
                    else "incomplete" if counts.get("incomplete")
                    else "no_judge"),
        "runs": [{"ts": r.get("ts"), "passed": r.get("passed"),
                  "wall": r.get("wall"), "turns": r.get("turns"),
                  "error": (r.get("error") or "")[:100]} for r in runs],
    }


def gateable(result):
    """能否计入基线门禁：全部判据稳定且至少 3 次有效试跑。"""
    return bool(result) and result.get("verdict") == "stable" and result.get("n_runs", 0) >= 3
