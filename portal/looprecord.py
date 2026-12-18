#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""portal.looprecord —— 一键录制（4.2c-3：入库 + 一键录制 + 绑定快照）

做什么
------
把"一条草稿题"变成"一条可回放的题"，全程无需改代码：

    冻结快照 -> 切录制通道跑一遍真实题 -> 切回放通道再跑一遍 -> 统计 miss -> 恢复真实通道

回放 miss 为 0 才算录成；判据逐条 pass 与录制态比对，暴露"判分链路漂移"。
两次尝试仍 miss 则判 FAILED，fixture 与日志保留供查。

三条不可让的边界
----------------
1. **fixture 物理隔离**：落 mock/fixtures_ai/，label=ai-<题号>，mock 侧 --only-label
   过滤。TB2 权威集的 mock/fixtures_tb2 一个字节都不碰。
2. **快照不一致判 INVALID**：回放前重新采集快照与录制时比对，不一致直接终止
   并给出差异项，不跑回放、不做静默 miss（roadmap 4.2c-3 硬约束）。
3. **通道必然复原**：任何异常/取消都走 finally 恢复 real 通道并落 conf，
   宁可录制失败，不可把整个平台留在 mock/record 通道上。

状态机对外只有四个动作：start / state / cancel / manifest。
录制是全局动作（切 LiteLLM api_base），调用方须保证与套件跑测、单题试跑互斥。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
# taskrun 不在包内（tasks/ 无 __init__.py），与 portal_server 同口径按目录加入 path
_TASKS = os.path.join(_ROOT, "tasks")
if _TASKS not in sys.path:
    sys.path.insert(0, _TASKS)

import snapshot as _snap  # noqa: E402

try:
    import tb2.llm_channel as _ch  # noqa: E402
except Exception as _e:          # 非控制节点环境（单测/离线）不致命
    _ch = None
    _CH_ERR = str(_e)[:120]
else:
    _CH_ERR = ""

try:
    import taskrun as _tr        # noqa: E402
except Exception as _e:
    _tr = None
    _TR_ERR = str(_e)[:120]
else:
    _TR_ERR = ""

FIX_DIR = os.environ.get("ASD_AI_FIXTURES") or os.path.join(_ROOT, "mock", "fixtures_ai")
REC_DIR = os.environ.get("ASD_RECORD_DIR") or os.path.join(_ROOT, "tasks", "recordings")
MAX_ATTEMPTS = int(os.environ.get("ASD_RECORD_ATTEMPTS", "2"))
KEEP = int(os.environ.get("ASD_RECORD_KEEP", "5"))
LABEL_PREFIX = "ai-"

STEPS = ("冻结快照", "录制跑题", "回放校验", "落档")

_LOCK = threading.RLock()
_CANCEL = threading.Event()
_THREAD = None
_STATE = {
    "status": "idle",          # idle|running|done|invalid|failed|cancelled
    "id": None,
    "step": 0,                 # 0..4，对应 STEPS 的下标 +1
    "step_name": "",
    "attempt": 0,
    "miss": None,
    "hits": None,
    "task_passed": None,
    "verdict": None,
    "error": None,
    "result": None,
    "started": None,
    "finished": None,
    "log": [],
}


class _Cancelled(Exception):
    pass


# ---------------- 工具 ----------------

def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _log(msg):
    with _LOCK:
        _STATE["log"].append({"ts": _now(), "msg": str(msg)[:300]})
        if len(_STATE["log"]) > 200:
            del _STATE["log"][:-200]


def _step(i, name=None):
    with _LOCK:
        _STATE["step"] = i
        _STATE["step_name"] = name or (STEPS[i - 1] if 0 < i <= len(STEPS) else "")


def _check_cancel():
    if _CANCEL.is_set():
        raise _Cancelled()


def _safe(tid):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(tid or "unknown"))[:80]


def _md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _label(task_id):
    return LABEL_PREFIX + str(task_id)


def _fixtures_of(label):
    """本次 label 的 fixture 文件与条数（只认本命名空间）。"""
    out = {"dir": FIX_DIR, "files": [], "records": 0, "md5": {}}
    if not os.path.isdir(FIX_DIR):
        return out
    for fn in sorted(os.listdir(FIX_DIR)):
        if not fn.endswith(".jsonl"):
            continue
        p = os.path.join(FIX_DIR, fn)
        n = 0
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if rec.get("label") == label:
                        n += 1
        except Exception:
            continue
        if n:
            out["files"].append(fn)
            out["records"] += n
            out["md5"][fn] = _md5_file(p)
    return out


def _judge_pairs(rec):
    return [{"kind": j.get("kind"), "pass": bool(j.get("pass")),
             "detail": str(j.get("detail") or "")[:160]}
            for j in ((rec or {}).get("judges") or [])]


def _drift(a, b):
    """录制态与回放态的判据通过情况差异（链路漂移的直接证据）。"""
    pa = {x["kind"]: x["pass"] for x in a}
    pb = {x["kind"]: x["pass"] for x in b}
    return [{"kind": k, "record": pa[k], "replay": pb[k]}
            for k in sorted(set(pa) & set(pb)) if pa[k] != pb[k]]


# ---------------- manifest ----------------

def manifest_path(task_id):
    return os.path.join(REC_DIR, _safe(task_id) + ".json")


def manifest(task_id):
    try:
        with open(manifest_path(task_id), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def load_all():
    out = {}
    if not os.path.isdir(REC_DIR):
        return out
    for fn in sorted(os.listdir(REC_DIR)):
        if not fn.endswith(".json") or fn.startswith("gate_"):
            continue
        try:
            with open(os.path.join(REC_DIR, fn), encoding="utf-8") as f:
                m = json.load(f)
        except Exception:
            continue
        tid = m.get("task_id")
        if not tid:
            continue
        cur = out.get(tid)
        if not cur or str(m.get("recorded_at") or "") >= str(cur.get("recorded_at") or ""):
            out[tid] = m
    return out


def _save_manifest(m):
    os.makedirs(REC_DIR, exist_ok=True)
    p = manifest_path(m["task_id"])
    with open(p, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1)
    # 归档一份（保留最近 KEEP 份），供"上次是什么时候录的"追溯
    try:
        ts = time.strftime("%Y%m%d_%H%M%S")
        arch = os.path.join(REC_DIR, "%s_%s.json" % (_safe(m["task_id"]), ts))
        with open(arch, "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=1)
        files = sorted(f for f in os.listdir(REC_DIR)
                       if f.startswith(_safe(m["task_id"]) + "_") and f.endswith(".json"))
        for old in files[:-KEEP]:
            try:
                os.remove(os.path.join(REC_DIR, old))
            except OSError:
                pass
    except Exception:
        pass
    return p


# ---------------- 对外状态 ----------------

def state():
    with _LOCK:
        st = dict(_STATE)
        st["log"] = list(_STATE["log"])
        st["steps"] = list(STEPS)
        st["busy"] = st["status"] == "running"
        return st


def busy():
    with _LOCK:
        return _STATE["status"] == "running"


def cancel():
    _CANCEL.set()
    _log("收到取消请求，将在当前步骤结束后终止")


# ---------------- 录制主流程 ----------------

def _gate_path(label):
    return os.path.join(REC_DIR, "gate_%s.json" % _safe(label))


def _record_once(task, label, attempt, pg):
    """一次完整尝试：录制 -> 回放 -> 统计。返回 dict（含 verdict 素材）。"""
    res = {"attempt": attempt, "snapshot": None, "fixtures": None,
           "record": None, "replay": None, "miss": None, "hits": None,
           "verdict": "FAILED", "reason": ""}

    _check_cancel()
    _step(1, "冻结快照")
    snap = _snap.capture(task=task, pg=pg)
    res["snapshot"] = snap
    _log("快照 %s（%s / %s / 工具 %d 个）"
         % (snap["digest"], snap["components"]["model_alias"],
            snap["components"]["upstream"].get("model"),
            snap["components"]["tools"]["count"]))
    # 录制前的快照就是本次的契约：写入 gate 文件，回放前重新采集比对
    os.makedirs(REC_DIR, exist_ok=True)
    with open(_gate_path(label), "w", encoding="utf-8") as f:
        json.dump({"label": label, "task_id": task["id"], "digest": snap["digest"],
                   "components": snap["components"]}, f, ensure_ascii=False, indent=1)

    _check_cancel()
    _step(2, "录制跑题")
    _log("切录制通道（label=%s，fixtures=%s）" % (label, FIX_DIR))
    _ch.switch("record", label=label, fixtures_dir=FIX_DIR, only_label=label, log=_log)
    t = dict(task)
    t["user_id"] = "rec-%s-%d" % (task["id"], attempt)
    rec = _tr.run_one(t, verbose=False, keep_trace=True)
    res["record"] = {"passed": bool(rec.get("passed")), "wall": rec.get("wall"),
                     "error": rec.get("error"), "judges": _judge_pairs(rec),
                     "turns": rec.get("turns")}
    res["fixtures"] = _fixtures_of(label)
    _log("录制完成：%s，%s 条 fixture（%s）"
         % ("PASS" if rec.get("passed") else "FAIL",
            res["fixtures"]["records"], rec.get("wall")))
    if res["fixtures"]["records"] <= 0:
        res["reason"] = "录制未产出 fixture（recorder 未收到请求或题目未真正调用模型）"
        return res

    _check_cancel()
    _step(3, "回放校验")
    # 回放前重新采集：环境漂移直接 INVALID，不跑回放
    cur = _snap.capture(task=task, pg=pg)
    cmp_ = _snap.compare(snap, cur)
    if not cmp_["same"]:
        res["verdict"] = "INVALID"
        res["reason"] = "环境快照不一致：" + _snap.describe_diff(cmp_["diff"])
        res["snapshot_diff"] = cmp_["diff"]
        _log("快照不一致，判 INVALID：%s" % res["reason"])
        return res
    _log("快照一致，切回放通道")
    _ch.switch("replay", label=label, fixtures_dir=FIX_DIR, only_label=label, log=_log)
    s0 = _ch.mock_health() or {}
    t2 = dict(task)
    t2["user_id"] = "rep-%s-%d" % (task["id"], attempt)
    rep = _tr.run_one(t2, verbose=False, keep_trace=True)
    s1 = _ch.mock_health() or {}
    res["miss"] = int(s1.get("miss") or 0) - int(s0.get("miss") or 0)
    res["hits"] = int(s1.get("hits") or 0) - int(s0.get("hits") or 0)
    res["replay"] = {"passed": bool(rep.get("passed")), "wall": rep.get("wall"),
                     "error": rep.get("error"), "judges": _judge_pairs(rep),
                     "miss": res["miss"], "hits": res["hits"],
                     "exact": s1.get("exact"), "skeleton": s1.get("skeleton"),
                     "deep": s1.get("deep"), "answer": (rep.get("answer") or "")[:800]}
    res["drift"] = _drift(res["record"]["judges"], res["replay"]["judges"])
    _log("回放命中 %d / miss %d，判据漂移 %d 条" % (res["hits"], res["miss"], len(res["drift"])))
    if res["miss"] > 0:
        res["verdict"] = "MISS"
        res["reason"] = "回放 miss %d 次：录制脚本未覆盖全部请求" % res["miss"]
        return res
    if res["hits"] <= 0:
        res["verdict"] = "MISS"
        res["reason"] = "回放零命中：回放请求与录制请求无匹配"
        return res
    res["verdict"] = "OK"
    res["reason"] = "回放零 miss"
    return res


def _worker(task, opts, pg):
    global _THREAD
    label = _label(task["id"])
    manifest_rec = None
    try:
        if _ch is None or _tr is None:
            raise RuntimeError("录制依赖不可用：%s%s" % (_CH_ERR, _TR_ERR))
        attempts = []
        for i in range(1, MAX_ATTEMPTS + 1):
            _check_cancel()
            with _LOCK:
                _STATE["attempt"] = i
            _log("—— 第 %d 次尝试（最多 %d 次）" % (i, MAX_ATTEMPTS))
            r = _record_once(task, label, i, pg)
            attempts.append(r)
            if r["verdict"] in ("OK", "INVALID"):
                break
            if i < MAX_ATTEMPTS:
                _log("本次未通过（%s），重新录制" % r["reason"])
        last = attempts[-1]
        with _LOCK:
            _STATE["miss"] = last.get("miss")
            _STATE["hits"] = last.get("hits")
            _STATE["task_passed"] = (last.get("record") or {}).get("passed")
            _STATE["verdict"] = last.get("verdict")

        _step(4, "落档")
        manifest_rec = {
            "task_id": task["id"], "task_name": task.get("name"),
            "label": label, "recorded_at": _now(),
            "attempts": len(attempts),
            "verdict": last["verdict"], "verdict_reason": last.get("reason"),
            "snapshot": last.get("snapshot"),
            "snapshot_diff": last.get("snapshot_diff"),
            "fixtures": last.get("fixtures"),
            "record": last.get("record"), "replay": last.get("replay"),
            "judge_drift": last.get("drift"),
            "options": opts or {},
            "history": [{"attempt": a["attempt"], "verdict": a["verdict"],
                         "reason": a.get("reason"), "miss": a.get("miss"),
                         "hits": a.get("hits")} for a in attempts],
        }
        p = _save_manifest(manifest_rec)
        _log("manifest 落盘 %s（verdict=%s）" % (p, last["verdict"]))
        with _LOCK:
            # 终态等 finally 恢复完真实通道再对外可见（否则前端一看到 done 就去跑任务，
            # 网关还在重启窗口里）
            _STATE["_final_status"] = ("done" if last["verdict"] == "OK"
                                       else ("invalid" if last["verdict"] == "INVALID" else "failed"))
            _STATE["result"] = {"verdict": last["verdict"], "reason": last.get("reason"),
                                "miss": last.get("miss"), "hits": last.get("hits"),
                                "attempts": len(attempts),
                                "manifest": manifest_rec, "manifest_path": p}
    except _Cancelled:
        with _LOCK:
            _STATE["_final_status"] = "cancelled"
            _STATE["error"] = "用户取消"
        _log("已取消（通道将在收尾时恢复）")
    except Exception as e:
        with _LOCK:
            _STATE["_final_status"] = "failed"
            _STATE["error"] = "%s: %s" % (type(e).__name__, str(e)[:200])
        _log("异常：%s" % _STATE["error"])
    finally:
        # 无论成败：恢复真实通道，且清掉 gate 文件（回放凭据只对本次有效）
        try:
            if _ch is not None:
                _ch.switch("real", log=_log)
                _log("已恢复 real 通道")
        except Exception as e:
            _log("!! 恢复 real 通道失败：%s（请手动检查 %s）" % (e, "tb2.llm_channel"))
            with _LOCK:
                _STATE["error"] = (_STATE["error"] or "") + " / 通道恢复失败：%s" % e
        try:
            if os.path.exists(_gate_path(label)):
                os.remove(_gate_path(label))
        except OSError:
            pass
        with _LOCK:
            _STATE["finished"] = _now()
            _fs = _STATE.pop("_final_status", None)
            if _fs:
                _STATE["status"] = _fs
            elif _STATE["status"] == "running":
                _STATE["status"] = "done"
        _THREAD = None


def heal_channel(log=None):
    """启动自检：api_base 指向本机通道但通道进程不在 → 恢复真实通道。

    为什么必须有：录制线程是进程内的，门户重启/被杀时 finally 不会执行，
    api_base 会永久停在 recorder:9302 或 mock:9301 上，而那两个进程已随
    旧进程消失——整个平台的推理就此断掉（4.2c-3 施工期真实撞到过）。
    只在「通道进程缺失」时介入：TB2 正常录制/回放时进程在跑，不受影响。
    """
    if _ch is None:
        return {"ok": False, "skipped": "channel module unavailable"}
    try:
        st = _ch.state_full()
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}
    yb = str(st.get("yaml_base") or "")
    rec_ok = bool((st.get("recorder") or {}).get("ok"))
    mock_ok = bool((st.get("mock") or {}).get("ok"))
    stuck = ((":%d" % _ch.RECORDER_PORT) in yb and not rec_ok) or \
            ((":%d" % _ch.MOCK_PORT) in yb and not mock_ok)
    if not stuck:
        # yaml 已在真实 base、只是通道标记没清（上次收尾中断）→ 只修标记
        if str(st.get("channel") or "") != "real" and st.get("real_base") and \
                yb == st.get("real_base"):
            try:
                _ch.conf_set("tb2_llm_channel", "real")
            except Exception:
                pass
            return {"ok": True, "healed": False, "flag_fixed": True}
        return {"ok": True, "healed": False, "state": st}
    if log:
        log("通道进程缺失但 api_base 仍指向 %s，恢复真实通道" % yb)
    _ch.switch("real", log=log)
    return {"ok": True, "healed": True, "yaml_base": _ch.yaml_api_base()}


def start(task, opts=None, pg=None):
    """启动一键录制（异步）。调用方负责与跑测互斥。返回 (ok, error)。"""
    global _THREAD
    if busy():
        return False, "已有录制在进行中（%s）" % (_STATE.get("id") or "?")
    if not isinstance(task, dict) or not task.get("id"):
        return False, "任务无效"
    if not ((task.get("expected") or {}).get("judge") or []):
        return False, "该题没有判据，无法录制（录制产物必须能判分）"
    if _ch is None:
        return False, "录制通道不可用：%s" % _CH_ERR
    _CANCEL.clear()
    with _LOCK:
        _STATE.update({"status": "running", "id": task["id"], "step": 0,
                       "step_name": "", "attempt": 0, "miss": None, "hits": None,
                       "task_passed": None, "verdict": None, "error": None,
                       "result": None, "started": _now(), "finished": None, "log": []})
    _THREAD = threading.Thread(target=_worker, args=(task, opts or {}, pg),
                               daemon=True, name="looprecord-%s" % task["id"])
    _THREAD.start()
    return True, None
