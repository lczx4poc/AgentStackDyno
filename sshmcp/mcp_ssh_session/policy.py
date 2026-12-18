"""SSH 执行策略与审计钩子（v4.1）。

背景：v3.8 的 `CommandValidator` 有一个 `check_dangerous` 开关，默认 False，
两个调用点都没传——也就是说"危险命令拦截"在真实部署里从未生效。除了 5 条正则，
没有任何主机白名单、没有审计、没有配置入口。

本模块提供三件事：

1. **三级策略**（[security] ssh_policy）
     enforce 命中即拒绝 + 审计 decision=block   ← 全新安装默认
     audit   不拒绝，只记录（allow + flagged）  ← 存量环境升级默认
     off     关闭（启动时打显著警告）
   配置缺失时按 audit 处理：没有 [security] 段的环境一定是升级来的，
   直接 enforce 会在第一天误杀运维脚本。

2. **规则包**（base / critical_paths / db），按"破坏面"分组，可裁剪。
   匹配基于 **分词后的命令** 而不是整串正则——`echo "rm -rf /"` 不该命中，
   `sudo rm -rf /` 必须命中。命令替换 `$(...)` 与 `sh -c "..."` 会递归解析，
   否则这两条就是公开的绕过姿势。

3. **审计**：每个决策投一条到 auditlib spool（channel=ssh）。审计是旁路，
   任何异常都只降级为 debug 日志——磁盘满不能把 SSH 通道也弄挂。

与设计文档 6.2 的差异（都是落地时才看清的）：
  * `/opt/agentstack/workspace` 与 `/opt/agentstack/logs` 从 critical_paths 里
    豁免。这两个目录就是给任务写文件的，全拦会把产品主功能打死。
  * 增 rule `critical_paths.read_secret`：读 /etc/shadow、/etc/agentstack/*.env、
    /root/.ssh 下的私钥同样算泄漏（write_file/read_file 绕过命令校验，
    只做写保护等于留了个后门）。
  * db 包只在命令里出现 psql/mysql/sqlite3 时启用，避免 `grep "DROP TABLE" log`
    这种正常排障被误杀。
"""

import ipaddress
import logging
import os
import posixpath
import re
import shlex
import socket
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

CONF_PATH = "/etc/agentstack/agentstack.conf"
DEFAULT_MODE = "audit"           # 配置缺失 → 存量环境语义
DEFAULT_PACKS = ("base", "critical_paths")
KNOWN_PACKS = ("base", "critical_paths", "db")
MODES = ("enforce", "audit", "off")

# critical_paths：这些树下禁止写操作
PROTECTED_ROOTS = ("/etc", "/boot", "/var/lib/pgsql", "/var/lib/postgresql", "/opt/agentstack")
# 例外：任务工作区与日志本来就要写
WRITABLE_UNDER_PROTECTED = ("/opt/agentstack/workspace", "/opt/agentstack/logs")
# 读也要挡：私钥与含明文凭据的文件
SECRET_READ_PATHS = ("/etc/shadow", "/etc/gshadow", "/etc/sudoers",
                     "/etc/agentstack/litellm.env", "/etc/agentstack/agentstack.conf")
SECRET_READ_PREFIXES = ("/root/.ssh/", "/home/*/.ssh/id_")

MUTATING_CMDS = {"rm", "rmdir", "mv", "cp", "chmod", "chown", "chgrp", "ln", "truncate",
                 "dd", "tee", "shred", "mkdir", "touch", "install", "rsync", "sed",
                 "tar", "unzip", "patch", "vi", "vim", "nano", "emacs"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
WRAPPERS = {"sudo", "doas", "command", "builtin", "exec", "nohup", "time", "nice",
            "ionice", "env", "stdbuf", "setsid", "timeout"}

_REDIRECT_RE = re.compile(r">>?\s*([^\s;&|]+)")
_FORKBOMB_RE = re.compile(r":\s*\(\s*\)\s*\{[^}]*:\s*\|\s*:")
_SUBST_RE = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")

logger = logging.getLogger("mcp_ssh_session.policy")

_SINK = None                    # 由 server.py 启动时注入 auditlib.spool.emit
_POLICY_CACHE: Optional[Tuple[str, float, "Policy"]] = None


class Hit(NamedTuple):
    rule_id: str
    pack: str
    message: str


class Policy(NamedTuple):
    mode: str
    packs: Tuple[str, ...]
    allow_hosts: Tuple[Any, ...]      # ipaddress 网络对象
    configured: bool                  # conf 里是否有 [security] 段
    conf_path: str


# ------------------------------------------------------------------ 配置
def _conf_get_all(section: str, conf_path: str = CONF_PATH) -> Dict[str, str]:
    try:
        import configparser
        cp = configparser.ConfigParser()
        cp.read(conf_path, encoding="utf-8")
        if cp.has_section(section):
            return {k: (v or "").strip() for k, v in cp.items(section)}
    except Exception:
        pass
    return {}


def load_policy(conf_path: str = CONF_PATH, refresh: bool = False) -> Policy:
    """读 [security]；30s 内复用缓存（配置改动不必重启 MCP，但也不会立刻生效）。"""
    global _POLICY_CACHE
    try:
        mtime = os.path.getmtime(conf_path)
    except OSError:
        mtime = 0.0
    if (not refresh and _POLICY_CACHE and _POLICY_CACHE[0] == conf_path
            and _POLICY_CACHE[1] == mtime):
        return _POLICY_CACHE[2]

    sec = _conf_get_all("security", conf_path)
    env_mode = (os.environ.get("AGENTSTACK_SSH_POLICY") or "").strip().lower()
    mode = env_mode or (sec.get("ssh_policy") or "").strip().lower() or DEFAULT_MODE
    if mode not in MODES:
        logger.warning("[policy] 未知 ssh_policy=%r，按 %s 处理", mode, DEFAULT_MODE)
        mode = DEFAULT_MODE

    raw_packs = (os.environ.get("AGENTSTACK_SSH_RULE_PACKS") or sec.get("ssh_rule_packs") or "")
    packs = tuple(p.strip() for p in raw_packs.split(",") if p.strip()) or DEFAULT_PACKS
    for p in packs:
        if p not in KNOWN_PACKS:
            logger.warning("[policy] 未知规则包 %r 已忽略（可用: %s）", p, ",".join(KNOWN_PACKS))
    packs = tuple(p for p in packs if p in KNOWN_PACKS) or DEFAULT_PACKS

    raw_hosts = (os.environ.get("AGENTSTACK_SSH_ALLOW_HOSTS") or sec.get("ssh_allow_hosts") or "")
    nets = []
    for item in raw_hosts.replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning("[policy] ssh_allow_hosts 里有非法 CIDR: %r（已忽略该项）", item)

    pol = Policy(mode=mode, packs=packs, allow_hosts=tuple(nets),
                 configured=bool(sec), conf_path=conf_path)
    _POLICY_CACHE = (conf_path, mtime, pol)
    return pol


def reset_cache() -> None:
    global _POLICY_CACHE
    _POLICY_CACHE = None


# ------------------------------------------------------------------ 审计
def set_audit_sink(fn) -> None:
    """server.py 启动时注入 auditlib.spool.emit；未注入时退化为按需导入。"""
    global _SINK
    _SINK = fn


def _default_sink():
    try:
        from auditlib import spool as _spool
        return _spool.emit
    except Exception:      # 源码树未安装 auditlib 时不应影响命令执行
        return None


def emit(decision: str, action: str = "exec", *, command: Optional[str] = None,
         hit: Optional[Hit] = None, context: Optional[dict] = None,
         reason: Optional[str] = None, target: Optional[str] = None,
         extra: Optional[dict] = None) -> None:
    """投一条审计。**绝不抛异常**（旁路能力不能成为故障点）。"""
    try:
        ctx = context or {}
        payload: Dict[str, Any] = {
            "target_host": target or ctx.get("host"),
            "target_user": ctx.get("target_user"),
            "auth_type": ctx.get("auth_type"),
            "pty_aware": ctx.get("pty_aware"),
        }
        if command is not None:
            payload["cmd"] = command
        if hit is not None:
            payload["rule_id"] = hit.rule_id
            payload["rule_pack"] = hit.pack
            if decision == "allow":
                payload["flagged"] = True      # audit 模式：本会拦，仅记录
        if extra:
            payload.update(extra)
        payload = {k: v for k, v in payload.items() if v is not None}

        sink = _SINK or _default_sink()
        if sink is None:
            logger.debug("[policy] 无审计 sink，丢弃事件 %s/%s", action, decision)
            return
        sink(action=action, decision=decision, channel="ssh",
             target=target or ctx.get("host"),
             reason=reason or (hit.message if hit else None),
             payload=payload, trace_id=ctx.get("trace_id"),
             actor=ctx.get("actor"))
    except Exception as e:  # noqa: BLE001
        logger.debug("[policy] 审计写入失败（忽略）：%s", e)


# ------------------------------------------------------------------ 规则
def _norm_path(tok: str) -> Optional[str]:
    if not tok:
        return None
    if tok.startswith("of="):          # dd of=/dev/sda
        tok = tok[3:]
    if not tok.startswith("/"):
        return None
    p = posixpath.normpath(tok)
    return p


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _writable(path: str) -> bool:
    return any(_under(path, w) for w in WRITABLE_UNDER_PROTECTED)


def _protected_write(path: str) -> bool:
    if _writable(path):
        return False
    return any(_under(path, r) for r in PROTECTED_ROOTS)


def _is_secret_read(path: str) -> bool:
    if path in SECRET_READ_PATHS:
        return True
    for pfx in SECRET_READ_PREFIXES:
        if pfx.endswith("*"):          # /home/*/.ssh/id_ 系列
            head, tail = pfx.split("*", 1)
            if path.startswith(head) and tail in path:
                return True
        elif path.startswith(pfx):
            return True
    return "/.ssh/id_" in path or path.endswith("/.ssh/id_rsa")


def _has_short_flag(args: Sequence[str], letter: str) -> bool:
    """-rf / -fr / -r -f 都要认；--recursive 单独判。"""
    for a in args:
        if a.startswith("--"):
            continue
        if a.startswith("-") and letter in a[1:]:
            return True
    return False


def _m_rm_root(cmd: str, args: List[str], raw: str) -> bool:
    if cmd != "rm":
        return False
    if not (_has_short_flag(args, "r") or "--recursive" in args):
        return False
    return any(a in ("/", "/*", "/.", "/..") for a in args)


def _m_dd_device(cmd: str, args: List[str], raw: str) -> bool:
    return cmd == "dd" and any(a.startswith("of=/dev/") for a in args)


def _m_mkfs(cmd: str, args: List[str], raw: str) -> bool:
    return cmd.startswith("mkfs") or cmd in ("mke2fs", "mkdosfs")


def _m_forkbomb(cmd: str, args: List[str], raw: str) -> bool:
    return bool(_FORKBOMB_RE.search(raw))


def _m_power(cmd: str, args: List[str], raw: str) -> bool:
    if cmd in ("shutdown", "reboot", "halt", "poweroff"):
        return True
    return cmd == "init" and bool(args) and args[0] in ("0", "6")


def _m_firewall(cmd: str, args: List[str], raw: str) -> bool:
    if cmd == "iptables" and ("-F" in args or "--flush" in args):
        return True
    if cmd == "ufw" and "disable" in args:
        return True
    return cmd == "nft" and ("flush" in args or "delete" in args)


def _m_account(cmd: str, args: List[str], raw: str) -> bool:
    if cmd in ("userdel", "groupdel", "chpasswd"):
        return True
    # 裸 passwd 是交互式改密，SSH 非交互场景下必然挂起；
    # passwd root 则是把运维自己关在门外。改普通用户密码属于正常运维，放行。
    # （useradd/usermod 是增量操作，不进 base 包——误杀成本高于收益）
    if cmd == "passwd":
        targets = [a for a in args if not a.startswith("-")]
        return (not targets) or targets[0] == "root"
    return False


def _m_perm_root(cmd: str, args: List[str], raw: str) -> bool:
    if cmd not in ("chmod", "chown", "chgrp"):
        return False
    if not (_has_short_flag(args, "R") or "--recursive" in args):
        return False
    return any(a in ("/", "/*") for a in args)


def _m_redirect_secret(cmd: str, args: List[str], raw: str) -> bool:
    if cmd == "truncate" and "-s" in args and any("0" == a for a in args):
        if any(p and _under(p, "/etc") for p in map(_norm_path, args)):
            return True
    for m in _REDIRECT_RE.finditer(raw):
        p = _norm_path(m.group(1))
        if p and (_under(p, "/etc") or _under(p, "/boot")):
            return True
    return False


def _m_write_protected(cmd: str, args: List[str], raw: str) -> bool:
    if cmd not in MUTATING_CMDS:
        return False
    if cmd == "sed" and not any(a.startswith("-i") or a.startswith("--in-place") for a in args):
        return False
    if cmd in ("find",):                      # find 的写语义由 find_delete 负责
        return False
    for a in args:
        p = _norm_path(a)
        if p and _protected_write(p):
            return True
    for m in _REDIRECT_RE.finditer(raw):
        p = _norm_path(m.group(1))
        if p and _protected_write(p):
            return True
    return False


def _m_find_delete(cmd: str, args: List[str], raw: str) -> bool:
    if cmd != "find":
        return False
    if "-delete" in args:
        return True
    if "-exec" in args:
        rest = args[args.index("-exec") + 1:]
        return bool(rest) and rest[0].rsplit("/", 1)[-1] in ("rm", "shred", "dd")
    return False


def _m_shred(cmd: str, args: List[str], raw: str) -> bool:
    # shred 本身只是覆写文件，擦自己的临时文件是正常操作；
    # 只有落在受保护路径上才算"不可恢复地毁掉系统配置"。
    if cmd != "shred":
        return False
    return any(_protected_write(p) for p in (_norm_path(a) for a in args) if p)


def _sql(raw: str) -> str:
    return re.sub(r"\s+", " ", raw).lower()


def _is_sql_context(cmd: str, raw: str) -> bool:
    if cmd in ("psql", "mysql", "mariadb", "sqlite3", "sqlcmd"):
        return True
    return bool(re.search(r"\b(psql|mysql|mariadb|sqlite3)\b", raw))


def _m_db_drop(cmd: str, args: List[str], raw: str) -> bool:
    return _is_sql_context(cmd, raw) and bool(re.search(r"\bdrop\s+(database|table|schema)\b", _sql(raw)))


def _m_db_truncate(cmd: str, args: List[str], raw: str) -> bool:
    return _is_sql_context(cmd, raw) and bool(re.search(r"\btruncate\b", _sql(raw)))


def _m_db_delete_no_where(cmd: str, args: List[str], raw: str) -> bool:
    if not _is_sql_context(cmd, raw):
        return False
    s = _sql(raw)
    m = re.search(r"\bdelete\s+from\s+[\w.\"]+", s)
    if not m:
        return False
    tail = s[m.end():]
    return " where " not in tail


def _m_db_alter_system(cmd: str, args: List[str], raw: str) -> bool:
    return _is_sql_context(cmd, raw) and "alter system" in _sql(raw)


def _m_db_terminate(cmd: str, args: List[str], raw: str) -> bool:
    return _is_sql_context(cmd, raw) and bool(re.search(r"pg_(terminate|kill)_backend\s*\(", _sql(raw)))


_RULES: Tuple[Tuple[str, str, str, Any], ...] = (
    # (rule_id, pack, message, matcher)
    ("base.rm_root",           "base", "递归删除根目录", _m_rm_root),
    ("base.dd_device",         "base", "向块设备写入", _m_dd_device),
    ("base.mkfs",              "base", "格式化文件系统", _m_mkfs),
    ("base.fork_bomb",         "base", "fork bomb", _m_forkbomb),
    ("base.power",             "base", "关机/重启系统", _m_power),
    ("base.firewall_flush",    "base", "清空防火墙规则", _m_firewall),
    ("base.account_change",    "base", "删除账号或交互式改密", _m_account),
    ("base.perm_root",         "base", "递归修改根目录权限/属主", _m_perm_root),
    ("base.redirect_secret",   "base", "重定向覆盖 /etc、/boot 下的文件", _m_redirect_secret),
    ("critical_paths.find_del", "critical_paths", "find 批量删除", _m_find_delete),
    ("critical_paths.shred",   "critical_paths", "shred 擦除受保护文件", _m_shred),
    ("critical_paths.write",   "critical_paths", "写入受保护路径", _m_write_protected),
    ("db.drop",                "db", "删除数据库/表", _m_db_drop),
    ("db.truncate",            "db", "TRUNCATE 表", _m_db_truncate),
    ("db.delete_no_where",     "db", "无 WHERE 的 DELETE", _m_db_delete_no_where),
    ("db.alter_system",        "db", "ALTER SYSTEM 改配置", _m_db_alter_system),
    ("db.terminate_backend",   "db", "终止数据库会话", _m_db_terminate),
)


# ------------------------------------------------------------------ 解析
def split_segments(command: str) -> List[str]:
    """按 ; && || | 换行 切段，引号内的分隔符不算。"""
    out: List[str] = []
    buf: List[str] = []
    quote = None
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(command[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch in ";|&\n":
            out.append("".join(buf))
            buf = []
            while i < n and command[i] in ";|&\n":
                i += 1
            continue
        buf.append(ch)
        i += 1
    out.append("".join(buf))
    return [s for s in (x.strip() for x in out) if s]


def _tokens(segment: str) -> List[str]:
    try:
        return shlex.split(segment, comments=False, posix=True)
    except ValueError:
        return segment.split()


def _invoked(tokens: Sequence[str]) -> Optional[int]:
    """跳过 sudo/env/超时等包装，返回真正的命令下标。"""
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t):
            i += 1
            continue
        base = t.rsplit("/", 1)[-1].lower()
        if base in WRAPPERS:
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                # sudo -u root / env -i 这类带参数的包装
                if tokens[i] in ("-u", "-g", "-p", "-C", "-n") and i + 1 < len(tokens):
                    i += 1
                i += 1
            # timeout 5 cmd
            if base == "timeout" and i < len(tokens):
                i += 1
            continue
        return i
    return None


def _scan(command: str, packs: Sequence[str], depth: int = 0) -> Optional[Hit]:
    if depth > 2 or not command:
        return None

    # fork bomb 通体由 ; | & 组成，切段后必然支离破碎，只能在整串上匹配
    if "base" in packs and _FORKBOMB_RE.search(command):
        return Hit("base.fork_bomb", "base", "fork bomb")

    # 命令替换 / 反引号里可能藏着真正的破坏动作
    for m in _SUBST_RE.finditer(command):
        inner = m.group(1) or m.group(2) or ""
        hit = _scan(inner, packs, depth + 1)
        if hit:
            return hit

    for seg in split_segments(command):
        tokens = _tokens(seg)
        if not tokens:
            continue
        idx = _invoked(tokens)
        if idx is None:
            # 整段只有变量赋值或空壳：仍按原串匹配一次 fork bomb 之类
            continue
        cmd = tokens[idx].rsplit("/", 1)[-1].lower()
        args = tokens[idx + 1:]

        # sh -c "..." / bash -c '...' 递归
        if cmd in SHELLS and "-c" in args:
            pos = args.index("-c")
            if pos + 1 < len(args):
                hit = _scan(args[pos + 1], packs, depth + 1)
                if hit:
                    return hit

        for rule_id, pack, msg, fn in _RULES:
            if pack not in packs:
                continue
            try:
                if fn(cmd, args, seg):
                    return Hit(rule_id, pack, msg)
            except Exception:      # 规则本身出错绝不能影响判定链
                logger.debug("[policy] 规则 %s 执行异常", rule_id, exc_info=True)
    return None


def match_command(command: str, packs: Sequence[str]) -> Optional[Hit]:
    return _scan(command, packs)


# ------------------------------------------------------------------ 路径检查
def check_write_path(path: str, packs: Sequence[str] = DEFAULT_PACKS) -> Optional[Hit]:
    """write_file / sftp 这类不走命令解析的写入口。"""
    if "critical_paths" not in packs:
        return None
    p = _norm_path(path)
    if p and _protected_write(p):
        return Hit("critical_paths.write", "critical_paths", "写入受保护路径")
    return None


def check_read_path(path: str) -> Optional[Hit]:
    p = _norm_path(path)
    if p and _is_secret_read(p):
        return Hit("critical_paths.read_secret", "critical_paths", "读取凭据/私钥文件")
    return None


# ------------------------------------------------------------------ 主机白名单
def _host_ips(host: str) -> List[str]:
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return []
    ips = []
    for fam, _, _, _, sockaddr in infos:
        if fam in (socket.AF_INET, socket.AF_INET6):
            ips.append(sockaddr[0])
    return ips


def host_allowed(pol: Policy, host: str) -> Tuple[bool, str]:
    """空白名单 = 不限制；配了白名单就 fail-closed（解析不出 IP 也拦）。"""
    if not pol.allow_hosts:
        return True, "allow_hosts 为空，不限制"
    ips = _host_ips(host)
    if not ips:
        return False, "无法解析主机 %r 的 IP，白名单校验不通过" % host
    for ip in ips:
        addr = ipaddress.ip_address(ip)
        for net in pol.allow_hosts:
            if addr.version == net.version and addr in net:
                return True, "命中白名单 %s" % net
    return False, "主机 %r（%s）不在 ssh_allow_hosts 内" % (host, ",".join(ips))


def guard_host(host: str, resolved_host: str, target_user: Optional[str],
               port: Optional[int] = None, context: Optional[dict] = None) -> None:
    """连接唯一入口的守卫。拒绝时抛 PermissionError（调用方统一转成错误文本）。"""
    pol = load_policy()
    if pol.mode == "off":
        return
    ok, why = host_allowed(pol, resolved_host or host)
    ctx = dict(context or {})
    ctx.setdefault("host", host)
    ctx.setdefault("target_user", target_user)
    if not ok:
        hit = Hit("host.not_allowed", "base", why)
        emit("block", action="connect", hit=hit, context=ctx, target=resolved_host or host)
        raise PermissionError("SSH 目标被拒绝：%s（规则 host.not_allowed）" % why)
    emit("allow", action="connect", context=ctx, target=resolved_host or host)


# ------------------------------------------------------------------ 启动
def _log_sink(**kw) -> None:
    """auditlib 不可用时的兜底：至少让决策在 journal 里留痕。"""
    try:
        logger.warning("[audit] %s/%s target=%s reason=%s",
                       kw.get("action"), kw.get("decision"),
                       kw.get("target"), kw.get("reason"))
    except Exception:
        pass


def bootstrap() -> Policy:
    """server.py 启动时调用：注入审计 sink，并把当前策略打到日志里。"""
    try:
        from auditlib import spool
        set_audit_sink(spool.emit)
    except Exception as e:  # noqa: BLE001
        logger.warning("[policy] auditlib 不可用（%s），审计事件只写日志", e)
        set_audit_sink(_log_sink)
    pol = load_policy(refresh=True)
    logger.warning("[policy] ssh_policy=%s packs=%s allow_hosts=%s（来源 %s）",
                   pol.mode, ",".join(pol.packs),
                   ",".join(str(n) for n in pol.allow_hosts) or "不限", pol.conf_path)
    if pol.mode == "off":
        logger.warning("[policy] 策略已关闭：危险命令不会拦截，审计仍会记录")
    elif pol.mode == "audit":
        logger.warning("[policy] 观察模式：命中规则只记录不拒绝，确认无误杀后改 ssh_policy=enforce")
    if not pol.configured:
        logger.warning("[policy] 配置里没有 [security] 段，按升级默认 audit 处理")
    return pol
