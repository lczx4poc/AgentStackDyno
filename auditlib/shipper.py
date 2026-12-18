"""审计 spool → PG 汇聚器（agentstack-audit-shipper）。

    python3 -m auditlib.shipper ship     # 投递（systemd timer 每 30s 跑一次）
    python3 -m auditlib.shipper status   # 各文件位点 / 待投递行数 / 库内总数
    python3 -m auditlib.shipper prune    # 清理超过保留期的已投递文件

设计要点（设计文档 6.4）：
* 位点文件 `<file>.shipped` 记录字节偏移，投递成功才前移；失败保持原位，
  下个周期重试。库不可用不会丢数据，也不会把 spool 删掉。
* 幂等靠库端唯一键 `(ts, event_sha)` + `ON CONFLICT DO NOTHING`，
  所以"位点丢了/位点回退"最多是重复读一遍文件，不会写重。
* 必须按行完整投递：文件末尾没有换行的那半行不消费（写入端一次 write 一整行，
  出现半行只可能是并发读到中间，留着下轮再读）。
* 走 psql 子进程而不是驱动：引擎与 sshmcp 都在系统 python3 下跑，
  没有 psycopg2（portal/settings_api.py 已写明这一点）。密码只经 PGPASSWORD
  环境变量传递，不出现在命令行（ps 可见）。
"""

import argparse
import errno
import fcntl
import hashlib
import json
import os
import sys
import time
from typing import List, Optional

from auditlib import spool as spoolmod

EX_CONFIG = 78
DEFAULT_BATCH = 500
CONF_PATH = "/etc/agentstack/agentstack.conf"
TABLE = "public.ops_audit"


class MissingTable(RuntimeError):
    """表没建（迁移没跑）——属于"环境未就绪"，与网络抖动区分开。"""


# ------------------------------------------------------------------ 工具
def _lit(v) -> str:
    if v is None:
        return "NULL"
    return "'" + str(v).replace("'", "''") + "'"


def _jsonb(v) -> str:
    return _lit(json.dumps(v, ensure_ascii=False, separators=(",", ":"))) + "::jsonb"


def _state_path(path: str) -> str:
    return path + ".shipped"


def _load_state(path: str) -> dict:
    try:
        with open(_state_path(path), encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st, dict) and isinstance(st.get("offset"), int):
            return st
    except Exception:
        pass
    return {"offset": 0, "lines": 0, "last_id": None}


def _save_state(path: str, st: dict) -> None:
    tmp = _state_path(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _state_path(path))


def _quarantine(path: str, raw: bytes, why: str) -> None:
    """坏行不丢：原样落到 <file>.bad，人工可查；投递位点继续前移，避免堵死后续事件。"""
    try:
        with open(path + ".bad", "ab") as f:
            f.write(raw.rstrip(b"\r\n") + b"\t#" + why.encode("utf-8", "replace")[:120] + b"\n")
    except Exception:
        pass


def _norm(rec: dict, raw: bytes) -> Optional[dict]:
    """校验并补默认值。返回 None 表示这行不可投递（进隔离文件）。"""
    if not isinstance(rec, dict):
        return None
    ts = rec.get("ts")
    action = rec.get("action")
    decision = rec.get("decision")
    if not isinstance(ts, str) or not ts.strip():
        return None
    if not isinstance(action, str) or not action:
        return None
    if decision not in ("allow", "block", "error"):
        return None
    payload = rec.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    return {
        "ts": ts.strip(),
        "actor": str(rec.get("actor") or "unknown"),
        "channel": str(rec.get("channel") or "api"),
        "target": rec.get("target"),
        "action": action,
        "decision": decision,
        "reason": rec.get("reason"),
        "payload": payload,
        "trace_id": rec.get("trace_id"),
        "event_id": rec.get("id"),
        "event_sha": hashlib.sha256(raw).hexdigest(),
        "node": rec.get("node"),
    }


def _insert_sql(rows: List[dict]) -> str:
    vals = ",\n".join(
        "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)" % (
            _lit(r["ts"]), _lit(r["actor"]), _lit(r["channel"]), _lit(r["target"]),
            _lit(r["action"]), _lit(r["decision"]), _lit(r["reason"]),
            _jsonb(r["payload"]), _lit(r["trace_id"]), _lit(r["event_id"]),
            _lit(r["event_sha"]), _lit(r["node"]))
        for r in rows)
    return ("INSERT INTO %s (ts, actor, channel, target, action, decision, reason,"
            " payload, trace_id, event_id, event_sha, node)\nVALUES\n%s\n"
            "ON CONFLICT (ts, event_sha) DO NOTHING;\n" % (TABLE, vals))


# ------------------------------------------------------------------ 连接
def _connect(conf: str):
    """复用 migrate 的 DSN 解析与 psql 封装：连接串规则只允许存在一份。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for root in (os.environ.get("AGENTSTACK_HOME") or "", here, "/opt/agentstack"):
        # sshmcp 的 venv 里也有一份 auditlib（site-packages），从那里跑时
        # 要回到安装根目录才找得到 engine 包
        if root and os.path.isdir(os.path.join(root, "engine")) and root not in sys.path:
            sys.path.insert(0, root)
    try:
        from engine.migrate import Psql, dsn_for
    except Exception as e:  # noqa: BLE001
        raise SystemExit("[shipper][%d] 无法导入 engine.migrate（需在 /opt/agentstack 下运行）：%s"
                         % (EX_CONFIG, e))
    return Psql(dsn_for("agentdb", conf), "agentdb")


def _check_table(psql) -> None:
    n = psql.scalar(
        "SELECT count(*) FROM information_schema.columns WHERE table_schema='public' "
        "AND table_name='ops_audit' AND column_name IN ('ts','event_sha','payload')")
    if int(n or 0) < 3:
        raise MissingTable(
            "表 %s 不存在或结构过旧；先执行 `agentstack-ctl migrate apply`（或 "
            "`python3 -m engine.migrate apply`）" % TABLE)


# ------------------------------------------------------------------ 核心
def ship_file(psql, path: str, batch: int = DEFAULT_BATCH, dry: bool = False) -> dict:
    """投递单个 spool 文件，返回 {read, ok, bad, batches, offset}。

    ok 是"已交给数据库的行数"，不是"新增行数"：重复投递由库端
    ON CONFLICT DO NOTHING 丢掉，真实新增量用 `shipper status` 看表内计数。
    """
    st = _load_state(path)
    size = os.path.getsize(path)
    if st["offset"] > size:
        # 文件被替换/截断（运维手工清过），位点作废，靠库端幂等兜住重复
        st = {"offset": 0, "lines": 0, "last_id": None}

    out = {"read": 0, "ok": 0, "bad": 0, "batches": 0, "offset": st["offset"]}
    if st["offset"] == size:
        return out

    with open(path, "rb") as f:
        f.seek(st["offset"])
        chunk = f.read()

    # 只消费到最后一个完整行；尾部半行留到下轮
    end = chunk.rfind(b"\n")
    if end < 0:
        return out
    body = chunk[:end + 1]
    out["read"] = body.count(b"\n")
    cursor = st["offset"]
    rows: List[dict] = []

    def flush():
        nonlocal rows
        if not rows:
            return
        if not dry:
            code, so, se = psql.run_script(_insert_sql(rows), timeout=120)
            if code != 0:
                raise RuntimeError((se or so).strip()[:500])
        out["batches"] += 1
        out["ok"] += len(rows)
        rows = []

    for raw in body.split(b"\n")[:-1]:
        cursor += len(raw) + 1
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw.decode("utf-8", "replace"))
            row = _norm(rec, raw)
        except Exception:
            row = None
        if row is None:
            out["bad"] += 1
            _quarantine(path, raw, "invalid-json-or-fields")
            continue
        rows.append(row)
        if len(rows) >= batch:
            flush()

    flush()
    out["offset"] = cursor
    if not dry:
        _save_state(path, {"offset": cursor, "lines": st["lines"] + out["read"],
                           "last_id": None, "updated": int(time.time())})
    return out


def _pending_any(files: List[str]) -> bool:
    for p in files:
        if _load_state(p)["offset"] < os.path.getsize(p):
            return True
    return False


def ship(spool_dir: Optional[str] = None, conf: str = CONF_PATH,
         batch: int = DEFAULT_BATCH, dry: bool = False, quiet: bool = False,
         prune_days: Optional[int] = None) -> int:
    files = spoolmod.spool_files(spool_dir)
    if not files:
        if not quiet:
            print("[shipper] %s 下没有 spool 文件" % (spool_dir or spoolmod.spool_dir()))
        return 0
    if not _pending_any(files):
        # 没东西可投就不碰数据库：PG 停着不该让 timer 每 30s 记一次失败
        if prune_days:
            _prune(files, prune_days, dry=dry, quiet=quiet)
        if not quiet:
            print("[shipper] 无待投递事件")
        return 0
    try:
        psql = _connect(conf)
        _check_table(psql)
    except SystemExit as e:
        print(str(e), file=sys.stderr)
        return EX_CONFIG
    except Exception as e:  # noqa: BLE001
        print("[shipper] 无法连接 %s：%s" % (TABLE, e), file=sys.stderr)
        # 缺表/结构过旧是"部署没走到位"，用 78 与网络故障区分（配置守卫同一约定）
        return EX_CONFIG if isinstance(e, MissingTable) else 1

    rc, total = 0, {"read": 0, "ok": 0, "bad": 0}
    for p in files:
        try:
            r = ship_file(psql, p, batch=batch, dry=dry)
        except Exception as e:  # noqa: BLE001
            # 单文件失败不影响其它文件；位点没前移，下轮重试
            print("[shipper][FAIL] %s: %s" % (os.path.basename(p), e), file=sys.stderr)
            rc = 1
            continue
        for k in total:
            total[k] += r[k]
        if r["read"] and not quiet:
            print("[shipper] %s 读 %d / 交库 %d / 隔离 %d（位点 %d）"
                  % (os.path.basename(p), r["read"], r["ok"], r["bad"], r["offset"]))
    if prune_days:
        _prune(files, prune_days, dry=dry, quiet=quiet)
    if not quiet:
        print("[shipper] 合计：读 %d 行，交库 %d 行（重复投递由库端丢弃），隔离 %d 行%s"
              % (total["read"], total["ok"], total["bad"], "（dry-run，未落库）" if dry else ""))
    return rc


def _prune(files: List[str], days: int, dry: bool = False, quiet: bool = False) -> int:
    """删掉超过保留期且已全部投递的 spool 文件（含 .shipped / .bad）。"""
    cutoff = time.time() - days * 86400
    removed = 0
    for p in files:
        try:
            if os.path.getmtime(p) >= cutoff:
                continue
            st = _load_state(p)
            if st["offset"] < os.path.getsize(p):
                continue  # 还有没投递的行，不能删
            if not dry:
                for ext in ("", ".shipped", ".bad", ".shipped.tmp"):
                    try:
                        os.unlink(p + ext)
                    except OSError as e:
                        if e.errno != errno.ENOENT:
                            raise
            removed += 1
        except Exception as e:  # noqa: BLE001
            print("[shipper][WARN] 清理 %s 失败：%s" % (p, e), file=sys.stderr)
    if removed and not quiet:
        print("[shipper] 已清理 %d 个超过 %d 天的 spool 文件%s"
              % (removed, days, "（dry-run）" if dry else ""))
    return removed


def status(spool_dir: Optional[str] = None, conf: str = CONF_PATH, as_json: bool = False) -> int:
    files = spoolmod.spool_files(spool_dir)
    rows = []
    pending_total = 0
    for p in files:
        st = _load_state(p)
        size = os.path.getsize(p)
        pending = 0
        try:
            with open(p, "rb") as f:
                f.seek(st["offset"])
                pending = f.read().count(b"\n")
        except Exception:
            pass
        pending_total += pending
        rows.append({"file": os.path.basename(p), "size": size,
                     "shipped_bytes": st["offset"], "shipped_lines": st["lines"],
                     "pending": pending})

    db = {"rows": None, "error": None}
    try:
        psql = _connect(conf)
        _check_table(psql)
        db["rows"] = int(psql.scalar("SELECT count(*) FROM %s" % TABLE) or 0)
    except SystemExit as e:
        db["error"] = str(e)
    except Exception as e:  # noqa: BLE001
        db["error"] = str(e)

    if as_json:
        print(json.dumps({"spool_dir": spool_dir or spoolmod.spool_dir(),
                          "files": rows, "pending": pending_total, "db": db},
                         ensure_ascii=False, indent=2))
        return 0 if db["rows"] is not None else 1

    print("spool: %s（fsync=%s，保留 %d 天）"
          % (spool_dir or spoolmod.spool_dir(),
             "on" if spoolmod.fsync_enabled() else "off", spoolmod.retain_days()))
    if not rows:
        print("  （无 spool 文件）")
    else:
        print("  %-26s %10s %10s %8s" % ("文件", "大小", "已投递", "待投递"))
        for r in rows:
            print("  %-26s %10d %10d %8d" % (r["file"], r["size"], r["shipped_lines"], r["pending"]))
    if db["rows"] is None:
        print("库: 不可用 —— %s" % db["error"])
        return 1
    print("库: %s → %d 行" % (TABLE, db["rows"]))
    return 0


def _lock_or_exit(spool_dir: str) -> Optional[int]:
    """同时只允许一个汇聚进程（timer 与手工执行撞车时，后者直接退出）。"""
    try:
        os.makedirs(spool_dir, exist_ok=True)
        fd = os.open(os.path.join(spool_dir, ".shipper.lock"), os.O_CREAT | os.O_RDWR, 0o640)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError as e:
        if e.errno in (errno.EAGAIN, errno.EACCES):
            print("[shipper] 已有实例在运行，跳过本轮", file=sys.stderr)
            return None
        raise


def main(argv: Optional[List[str]] = None) -> int:
    # 公共参数挂到每个子命令上：systemd 里写 `ship --quiet` 更自然，
    # 不必记住"全局参数必须放在子命令前面"这种 argparse 脾气
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--spool-dir", default=None, help="覆盖 [audit] spool_dir")
    common.add_argument("--conf", default=CONF_PATH, help="agentstack.conf 路径")
    common.add_argument("--json", action="store_true", help="JSON 输出（status）")
    common.add_argument("--quiet", action="store_true", help="只在出错时输出（systemd 用）")
    common.add_argument("--dry", action="store_true", help="只解析不落库")

    ap = argparse.ArgumentParser(prog="auditlib.shipper", parents=[common],
                                 description="审计 spool 汇聚器（v4.1）")
    ap.add_argument("--batch", type=int, default=DEFAULT_BATCH, help="每批 INSERT 行数")
    sub = ap.add_subparsers(dest="cmd")
    sp = sub.add_parser("ship", parents=[common], help="投递（默认）")
    sp.add_argument("--prune", action="store_true", help="投递后清理超期文件")
    sub.add_parser("status", parents=[common], help="位点与库内行数")
    pp = sub.add_parser("prune", parents=[common], help="只清理超期文件")
    pp.add_argument("--days", type=int, default=None, help="覆盖 [audit] retain_days")
    args = ap.parse_args(argv)

    cmd = args.cmd or "ship"
    d = args.spool_dir or spoolmod.spool_dir()

    if cmd == "status":
        return status(args.spool_dir, args.conf, as_json=args.json)

    if cmd == "prune":
        p = args.spool_dir
        _prune(spoolmod.spool_files(p), args.days or spoolmod.retain_days(),
               dry=args.dry, quiet=args.quiet)
        return 0

    fd = _lock_or_exit(d)
    if fd is None:
        return 0
    try:
        return ship(args.spool_dir, args.conf, batch=max(1, args.batch),
                    dry=args.dry, quiet=args.quiet,
                    prune_days=(spoolmod.retain_days() if getattr(args, "prune", False) else None))
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
