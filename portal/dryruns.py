"""4.2c-2 试跑档案：把每次单题试跑落盘，供判据起草与三连跑稳定性比对。

为什么需要：判据起草要看答案全文、工具调用序列（含参数）、沙箱产物路径、
各环节耗时；而 run_one 的返回值只有 answer_head（前 300 字）与工具名列表，
且页内 _DR 是单槽内存态，下一次试跑即覆盖。档案层把这些留下来。

留存策略：每道题最多保留 KEEP 次，超出按时间淘汰（默认 10）。
"""
import glob
import json
import os
import re
import time

_HERE = os.path.dirname(os.path.abspath(__file__))

# portal/ 的兄弟目录即 tasks/（在役 /opt/agentstack/portal → /opt/agentstack/tasks）
DIR = os.environ.get("ASD_DRYRUN_DIR") or os.path.join(
    os.path.dirname(_HERE), "tasks", "dryruns")
KEEP = int(os.environ.get("ASD_DRYRUN_KEEP", "10"))


def _safe(tid):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(tid or "unknown"))[:80]


def _path(tid, epoch_ms):
    return os.path.join(DIR, "%s_%d.json" % (_safe(tid), int(epoch_ms)))


def save(task_id, rec, trace=None):
    """落一份试跑档案。rec 为 run_one 的返回；trace 为精简轨迹（可选）。

    返回档案路径；任何异常只吞掉并返回 None（档案是增强能力，不能影响跑测）。
    """
    if not task_id:
        return None
    try:
        now = time.time()
        ms = int(now * 1000)      # 毫秒：连续试跑（如三连跑）不会因同秒而互相覆盖
        doc = {
            "task_id": task_id,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "epoch": ms,
            "passed": bool(rec.get("passed")),
            "wall": rec.get("wall"),
            "turns": rec.get("turns"),
            "llm_sec": rec.get("llm_sec"),
            "tool_sec": rec.get("tool_sec"),
            "error": (rec.get("error") or "")[:300],
            "answer": str(rec.get("answer") or ""),
            "answer_head": str(rec.get("answer_head") or ""),
            "tools": list(rec.get("tools") or []),
            "skills": list(rec.get("skills") or []),
            "judges": list(rec.get("judges") or []),
            "trace": trace if trace is not None else list(rec.get("trace") or []),
        }
        os.makedirs(DIR, exist_ok=True)
        while os.path.exists(_path(task_id, ms)):   # 同毫秒连跑时顺延，避免覆盖
            ms += 1
        doc["epoch"] = ms
        p = _path(task_id, ms)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=1)
        prune(task_id)
        return p
    except Exception:
        return None


def list_runs(task_id, limit=None):
    """按时间倒序返回该题的试跑档案（新在前）。"""
    out = []
    try:
        for p in glob.glob(os.path.join(DIR, "%s_*.json" % _safe(task_id))):
            try:
                with open(p, encoding="utf-8") as f:
                    out.append(json.load(f))
            except Exception:
                continue
    except Exception:
        return []
    out.sort(key=lambda d: d.get("epoch") or 0, reverse=True)
    return out[:limit] if limit else out


def latest(task_id):
    r = list_runs(task_id, 1)
    return r[0] if r else None


def count(task_id):
    try:
        return len(glob.glob(os.path.join(DIR, "%s_*.json" % _safe(task_id))))
    except Exception:
        return 0


def prune(task_id, keep=None):
    """只留最近 keep 份。"""
    keep = KEEP if keep is None else int(keep)
    try:
        paths = []
        for p in glob.glob(os.path.join(DIR, "%s_*.json" % _safe(task_id))):
            try:
                paths.append((os.path.getmtime(p), p))
            except OSError:
                continue
        paths.sort(reverse=True)
        for _, p in paths[keep:]:
            try:
                os.remove(p)
            except OSError:
                pass
    except Exception:
        pass


def delete_all(task_id):
    """删除该题全部档案（题目被删/采纳重跑时清理）。"""
    n = 0
    try:
        for p in glob.glob(os.path.join(DIR, "%s_*.json" % _safe(task_id))):
            try:
                os.remove(p)
                n += 1
            except OSError:
                pass
    except Exception:
        pass
    return n


def summarize(task_id):
    """给前端的一行摘要：次数、最近结果、最近耗时。"""
    runs = list_runs(task_id)
    if not runs:
        return {"n": 0, "last": None}
    last = runs[0]
    return {"n": len(runs),
            "last": {"ts": last.get("ts"), "passed": last.get("passed"),
                     "wall": last.get("wall"), "turns": last.get("turns")},
            "pass_rate": round(sum(1 for r in runs if r.get("passed")) / len(runs), 2)}
