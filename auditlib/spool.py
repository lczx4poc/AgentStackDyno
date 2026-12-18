"""审计事件本地落盘（append-only JSONL spool）。

    /var/log/agentstack/audit/spool-YYYYMMDD.jsonl
    python3 -m auditlib.shipper ship   →   PG agentdb.public.ops_audit

为什么不是直连 PG：sshmcp 可能部署在没有 PG 客户端、甚至不通数据库的节点上；
而且库挂了不能连带把 SSH 运维通道也弄挂。spool 是缓冲，也是本地证据。

三条硬约束（v4.1 设计 6.4 / 6.5），改代码前先读：

1. **永不抛异常**。审计是旁路能力，不能成为新的故障点。磁盘满、权限错、
   目录被删——只往 stderr 告警（同一条原因 60s 内只报一次，避免刷爆 journal），
   调用方的业务动作照常返回。
2. **单行 < 4KB**。payload 里的 cmd 截断到 2000 字符并附 cmd_sha256（全量哈希，
   用于篡改检测与去重）；整行仍超限时退化为只留摘要，绝不让一行撑爆。
3. **明文密码不落盘**。payload 中 password/secret/token 一类的键统一替换为 ***，
   认证方式只记 auth_type（password / key / agent）。

文件名带日期而不是单文件轮转：sshmcp 是多进程（每个会话一个子进程）、多节点同时
追加，rename 轮转会产生竞态；日期进文件名后每个进程只 append，跨天自然分文件。
"""

import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Dict, Optional

MAX_LINE = 4096          # 单行上限（含换行符），设计约束 4KB
CMD_MAX = 2000           # cmd 字段截断长度
DEFAULT_DIR = "/var/log/agentstack/audit"
CONF_PATH = "/etc/agentstack/agentstack.conf"
WARN_INTERVAL = 60.0

# 编排器在调用 MCP 工具前 set_actor(用户名)；sshmcp 子进程由 orchestrator 注入环境变量
# 而不是 ContextVar（跨进程），所以两条来源都要认。
ACTOR_ENV = "AGENTSTACK_ACTOR"
_actor: ContextVar[Optional[str]] = ContextVar("agentstack_actor", default=None)

_SECRET_KEY = re.compile(
    r"(?i)(pass(word|wd|phrase)?|secret|token|api[_-]?key|access[_-]?key"
    r"|private[_-]?key|authorization|cookie|credential)")
_DATE_FMT = "%Y%m%d"

_fds: Dict[str, int] = {}
_fd_lock = threading.Lock()
_warn_state: Dict[str, float] = {}
_conf_cache: Optional[dict] = None


# ------------------------------------------------------------------ 身份
def set_actor(actor: Optional[str]):
    """在当前上下文设置操作者身份，返回 token 供 reset_actor 还原。"""
    return _actor.set((actor or "").strip() or None)


def reset_actor(token) -> None:
    try:
        _actor.reset(token)
    except Exception:
        pass


def current_actor() -> str:
    """优先级：ContextVar > AGENTSTACK_ACTOR 环境变量 > unknown。

    注意取的是"谁在用这个系统"，不是模型传给 SSH 工具的那个 username。
    后者由调用方放进 payload.target_user，两者都留痕（设计 6.5）。
    """
    a = _actor.get()
    if a:
        return a
    return (os.environ.get(ACTOR_ENV) or "").strip() or "unknown"


# ------------------------------------------------------------------ 配置
def _conf() -> dict:
    """读 [audit] 段；进程内缓存一次（改配置需重启进程，这是已知取舍）。"""
    global _conf_cache
    if _conf_cache is not None:
        return _conf_cache
    out: Dict[str, str] = {}
    try:
        import configparser
        cp = configparser.ConfigParser()
        cp.read(CONF_PATH, encoding="utf-8")
        if cp.has_section("audit"):
            out = {k: (v or "").strip() for k, v in cp.items("audit")}
    except Exception:
        out = {}
    _conf_cache = out
    return out


def spool_dir() -> str:
    """AGENTSTACK_AUDIT_DIR > [audit] spool_dir > 默认路径。"""
    v = (os.environ.get("AGENTSTACK_AUDIT_DIR") or "").strip()
    if v:
        return v
    return _conf().get("spool_dir") or DEFAULT_DIR


def fsync_enabled() -> bool:
    v = (os.environ.get("AGENTSTACK_AUDIT_FSYNC") or "").strip()
    if not v:
        v = _conf().get("fsync", "1")
    return str(v).strip().lower() not in ("0", "false", "no", "off")


def retain_days() -> int:
    v = (os.environ.get("AGENTSTACK_AUDIT_RETAIN_DAYS") or "").strip() or _conf().get("retain_days", "14")
    try:
        return max(1, int(v))
    except (TypeError, ValueError):
        return 14


def today_path(now: Optional[float] = None) -> str:
    d = time.strftime(_DATE_FMT, time.gmtime(now if now is not None else time.time()))
    return os.path.join(spool_dir(), "spool-%s.jsonl" % d)


# ------------------------------------------------------------------ 脱敏 / 截断
def _scrub(value: Any, depth: int = 0) -> Any:
    """递归脱敏：命中敏感键名的值替换为 ***；深度上限 4，防止异常结构拖死。"""
    if depth > 4:
        return "***"
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = str(k)
            if _SECRET_KEY.search(key):
                out[key] = "***"
            else:
                out[key] = _scrub(v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_scrub(v, depth + 1) for v in value[:50]]
    if isinstance(value, bytes):
        return "<%d bytes>" % len(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)


def _prepare_payload(payload: Optional[dict]) -> dict:
    out = _scrub(payload or {})
    if not isinstance(out, dict):
        out = {"value": out}
    cmd = out.get("cmd")
    if isinstance(cmd, str):
        full_sha = hashlib.sha256(cmd.encode("utf-8", "replace")).hexdigest()
        if len(cmd) > CMD_MAX:
            out["cmd"] = cmd[:CMD_MAX]
            out["truncated"] = True
        else:
            out["truncated"] = bool(out.get("truncated", False))
        out.setdefault("cmd_sha256", full_sha)
    # 其它字段的超长字符串截断（不断行内 JSON 结构）
    for k, v in list(out.items()):
        if isinstance(v, str) and len(v) > CMD_MAX:
            out[k] = v[:CMD_MAX]
            out.setdefault("truncated", True)
    return out


# ------------------------------------------------------------------ 写盘
def _warn(msg: str) -> None:
    """同一条原因 60s 内只报一次：磁盘满时不可能刷出几十万行 journal。"""
    now = time.time()
    if now - _warn_state.get(msg, 0.0) < WARN_INTERVAL:
        return
    _warn_state[msg] = now
    try:
        sys.stderr.write("[audit][WARN] %s\n" % msg)
        sys.stderr.flush()
    except Exception:
        pass


def _open_fd(path: str) -> int:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640)


def _append(path: str, data: bytes) -> None:
    global _fds
    with _fd_lock:
        fd = _fds.get(path)
        if fd is None:
            fd = _open_fd(path)
            # 跨天：关掉昨天的 fd，避免长驻进程攒一堆描述符
            for old in [k for k in _fds if k != path]:
                try:
                    os.close(_fds.pop(old))
                except OSError:
                    pass
            _fds[path] = fd
        # 单次 write + O_APPEND：多进程追加不会互相截断（Linux 对普通文件保证）
        os.write(fd, data)
        if fsync_enabled():
            os.fsync(fd)


def emit(action: str,
         decision: str,
         channel: str = "ssh",
         target: Optional[str] = None,
         reason: Optional[str] = None,
         payload: Optional[dict] = None,
         trace_id: Optional[str] = None,
         actor: Optional[str] = None,
         ts: Optional[str] = None) -> bool:
    """写一条审计。**永不抛异常**，返回是否落盘成功（仅便于测试与自检）。

    action   : exec / rotate / config_change / read / write / block / probe
    decision : allow / block / error
    """
    try:
        rec = {
            "v": 1,
            "id": os.urandom(8).hex(),
            "ts": ts or datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            "actor": (actor or current_actor()),
            "channel": channel or "api",
            "target": target,
            "action": action,
            "decision": decision,
            "reason": reason,
            "payload": _prepare_payload(payload),
            "trace_id": trace_id,
            "node": socket.gethostname(),
        }
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        data = (line + "\n").encode("utf-8", "replace")
        if len(data) > MAX_LINE:
            # 兜底：payload 结构异常（深层嵌套/超长键）时只留摘要，不能丢整条事件
            rec["payload"] = {"_oversize": True, "_line_sha256": hashlib.sha256(data).hexdigest()}
            if isinstance(rec.get("reason"), str):
                rec["reason"] = rec["reason"][:200]
            if isinstance(rec.get("target"), str):
                rec["target"] = rec["target"][:200]
            line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            data = (line + "\n").encode("utf-8", "replace")
        _append(today_path(), data)
        return True
    except Exception as e:  # noqa: BLE001 —— 这里是"绝不能抛"的边界
        _warn("spool 写入失败（业务不受影响）：%s: %s" % (type(e).__name__, e))
        return False


def spool_files(directory: Optional[str] = None) -> list:
    """按日期升序返回 spool 文件（跳过 .shipped / .bad）。"""
    d = directory or spool_dir()
    try:
        names = sorted(n for n in os.listdir(d)
                       if n.startswith("spool-") and n.endswith(".jsonl"))
    except OSError:
        return []
    return [os.path.join(d, n) for n in names]
