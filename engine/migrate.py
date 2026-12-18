#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""engine.migrate —— schema 版本迁移框架（v4.1）

为什么需要它
------------
v3.8 的库结构只有两条路：全新安装灌一份 `deploy/sql/<db>-schema.sql` 全量 dump，
或者人工上去改表。没有版本台账，于是：
  - 升级包无法判断"这个库到底到哪一版了"；
  - 改过表的环境和没改过的环境看起来一样，出了问题只能靠猜；
  - 4.2 之后要加的评测表、4.4 的队列表都没有地方挂。
本模块给出最小可用的版本台账 + 增量执行 + 漂移检测。

实现约束（与设计文档的偏差，都是被现网逼出来的）
------------------------------------------------
1) **不用 psycopg2**。引擎跑在系统 python3 下，而 `portal/settings_api.py` 里已经写明
   "Portal 跑 /usr/bin/python3 无 psycopg2 → PG 操作统一走 knowledge venv 的 python oneshot"。
   给迁移器单独装依赖只会多一个会失效的前提，所以统一走 `psql` 子进程。
   宿主机没有 psql 时回退 `docker exec -i agent-pg psql`（installer 本来就是这么灌 schema 的，
   干净机器上不能假设有客户端）。
2) **一个库一次 psql 会话**。psql 每次调用都是新会话，会话级 advisory lock 拿不住。
   因此把该库所有待执行迁移拼成一个脚本，单个 psql 进程顺序执行：
       SELECT pg_advisory_lock(hashtext('agentstack'), hashtext('migrate'));
       BEGIN; <file A> ... INSERT 版本行 COMMIT;
       BEGIN; <file B> ... COMMIT;
       SELECT pg_advisory_unlock(...);
   锁覆盖整个脚本；ON_ERROR_STOP=1 保证任何一条失败就整体中止，
   后续语句不再执行（已提交的文件保留，与"逐文件推进"语义一致）。
3) **baseline 存真实校验和**。设计文档写的是 checksum='baseline'，但那样 verify 无法
   校验基线文件本身（改了就发现不了）。这里存文件真实 sha256，用 name 前缀 `baseline:`
   标记来源，信息量更大且不牺牲校验。

用法
----
    python3 -m engine.migrate status [--db agentdb] [--json]
    python3 -m engine.migrate plan   [--db agentdb]
    python3 -m engine.migrate apply  [--db agentdb] [--to 0005] [--dry]
    python3 -m engine.migrate baseline --at 0001 [--db agentdb] [--all] [--force]
    python3 -m engine.migrate verify [--db agentdb] [--update-fingerprint]

DSN 解析（每个库独立）
    AGENTSTACK_PG_DSN_<DB>  >  conf 段落  >  PG_PASSWORD+PG_HOST 拼装  >  报错(exit 78)
        agentdb      ← [orchestrator] pg_dsn
        kbdb         ← [knowledge]    kb_pg_dsn
        agentdb_main ← [orchestrator] pg_dsn 的库名替换
        agentdb_rag  同上
退出码：0 成功 / 1 失败或漂移 / 78 配置缺失
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

EX_CONFIG = 78
DEFAULT_MIGRATIONS_CANDIDATES = (
    "release/migrations",                      # 发行目录布局（/opt/agentstack/release/migrations）
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "release", "migrations"),
)
DEFAULT_CONF = "/etc/agentstack/agentstack.conf"

# 受管库：迁移器负责建表/改表
MANAGED_DBS = ("agentdb", "kbdb", "agentdb_main", "agentdb_rag")
# 外部库：结构由各自的组件自己演进（Prisma / Langfuse 内置迁移），
# 迁移器只允许对它们做 baseline 登记，禁止执行任何 DDL。
EXTERNAL_DBS = {
    "litellm": "LiteLLM 使用 Prisma 自管 schema",
    "langfuse": "Langfuse 自带迁移，禁止外部改表",
}

VERSION_DDL = """
CREATE TABLE IF NOT EXISTS public.schema_version (
  db_name     text        NOT NULL,
  version     integer     NOT NULL,
  name        text        NOT NULL,
  checksum    text        NOT NULL,
  applied_at  timestamptz NOT NULL DEFAULT now(),
  applied_by  text        NOT NULL DEFAULT current_user,
  duration_ms integer,
  PRIMARY KEY (db_name, version)
);
COMMENT ON TABLE public.schema_version IS 'AgentStackDyno schema 版本台账；禁止手工写入';

CREATE TABLE IF NOT EXISTS public.schema_meta (
  db_name     text        PRIMARY KEY,
  fingerprint text        NOT NULL,
  taken_at    timestamptz NOT NULL DEFAULT now(),
  note        text
);
COMMENT ON TABLE public.schema_meta IS 'v4.1 结构指纹：用于发现"有人手工改过表"';
"""

# 结构指纹：列 + 索引 + 约束 + 表，排序后 md5。
# 用内置 md5() 而不是 digest()，免得依赖 pgcrypto 扩展（现网没装）。
FINGERPRINT_SQL = """
SELECT md5(string_agg(x, E'\\n' ORDER BY x)) FROM (
  SELECT format('col %s.%s %s %s', table_name, column_name, data_type,
                coalesce(character_maximum_length::text, '')) AS x
    FROM information_schema.columns WHERE table_schema = 'public'
  UNION ALL
  SELECT format('idx %s', indexdef) FROM pg_indexes WHERE schemaname = 'public'
  UNION ALL
  SELECT format('con %s %s', conname, pg_get_constraintdef(oid))
    FROM pg_constraint WHERE connamespace = 'public'::regnamespace
  UNION ALL
  SELECT format('tbl %s', tablename) FROM pg_tables WHERE schemaname = 'public'
) s
"""


# ------------------------------------------------------------------ 迁移文件
class Migration:
    __slots__ = ("path", "version", "name", "checksum", "body", "no_tx", "dbs", "raw")

    def __init__(self, path: str):
        self.path = path
        base = os.path.basename(path)
        m = re.match(r"^(\d{4})_([A-Za-z0-9_\-]+)\.sql$", base)
        if not m:
            raise ValueError("迁移文件名不合规（应为 NNNN_snake_case.sql）: %s" % base)
        self.version = int(m.group(1))
        self.name = m.group(2)
        with open(path, "rb") as f:
            raw = f.read()
        self.raw = raw
        self.checksum = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8")
        self.no_tx = "-- +migration:no-transaction" in text[:2000]
        self.dbs = self._parse_dbs(text)
        self.body = text

    @staticmethod
    def _parse_dbs(text: str) -> Tuple[str, ...]:
        m = re.search(r"--\s*\+migration:dbs\s+([A-Za-z0-9_,\s]+)", text[:2000])
        if not m:
            return ()          # 空 = 全部受管库
        return tuple(x.strip() for x in m.group(1).split(",") if x.strip())

    def applies_to(self, db: str) -> bool:
        return (not self.dbs) or (db in self.dbs)

    def __repr__(self) -> str:
        return "<%04d %s>" % (self.version, self.name)


def load_migrations(root: str) -> List[Migration]:
    if not os.path.isdir(root):
        raise SystemExit("[migrate] 迁移目录不存在: %s" % root)
    out = []
    for fn in sorted(os.listdir(root)):
        if not fn.endswith(".sql") or fn.startswith("."):
            continue
        out.append(Migration(os.path.join(root, fn)))
    seen = {}
    for m in out:
        if m.version in seen:
            raise SystemExit("[migrate] 版本号重复: %04d（%s / %s）"
                             % (m.version, seen[m.version].name, m.name))
        seen[m.version] = m
    return out


# --------------------------------------------------------------- SQL 语句切分
def split_sql(text: str) -> List[str]:
    """把 SQL 文件切成单条语句。

    必须处理的坑（都是现网 dump 里真实出现的）：
      - `--` 行注释、`/* */` 块注释
      - 单引号里的 `;` 与 `''` 转义
      - 双引号标识符
      - `$$ ... $$` / `$tag$ ... $tag$`（函数体里全是分号）
      - 反斜杠开头的 psql 元命令（pg_dump 16 的 `\\restrict` 等）——整行丢弃
    """
    stmts: List[str] = []
    buf: List[str] = []
    i, n = 0, len(text)
    state = "normal"          # normal | line_comment | block_comment | single | double | dollar
    dollar_tag = ""

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""

        if state == "normal":
            # psql 元命令（pg_dump 16 的 \restrict / \unrestrict 等）只在行首生效，
            # 整行丢弃。**必须在扫描阶段处理**：若留给收尾过滤，它会把紧随其后的
            # 真实语句一起吞掉（实测 \restrict\nSELECT 1; 会整条消失）。
            if ch == "\\" and (not buf or "".join(buf).endswith("\n")):
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if ch == "-" and nxt == "-":
                state = "line_comment"
                i += 2
                continue
            if ch == "/" and nxt == "*":
                state = "block_comment"
                i += 2
                continue
            if ch == "'":
                state = "single"
                buf.append(ch)
                i += 1
                continue
            if ch == '"':
                state = "double"
                buf.append(ch)
                i += 1
                continue
            if ch == "$":
                m = re.match(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$", text[i:])
                if m:
                    dollar_tag = m.group(0)
                    state = "dollar"
                    buf.append(dollar_tag)
                    i += len(dollar_tag)
                    continue
            if ch == ";":
                s = "".join(buf).strip()
                if s:
                    stmts.append(s)
                buf = []
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue

        if state == "line_comment":
            if ch == "\n":
                state = "normal"
                buf.append(ch)
            i += 1
            continue

        if state == "block_comment":
            if ch == "*" and nxt == "/":
                state = "normal"
                i += 2
                continue
            i += 1
            continue

        if state == "single":
            buf.append(ch)
            if ch == "'":
                if nxt == "'":          # '' 转义
                    buf.append(nxt)
                    i += 2
                    continue
                state = "normal"
            i += 1
            continue

        if state == "double":
            buf.append(ch)
            if ch == '"':
                state = "normal"
            i += 1
            continue

        if state == "dollar":
            if text.startswith(dollar_tag, i):
                buf.append(dollar_tag)
                i += len(dollar_tag)
                state = "normal"
                continue
            buf.append(ch)
            i += 1
            continue

    tail = "".join(buf).strip()
    if tail:
        stmts.append(tail)

    # 兜底：扫描阶段已丢弃行首元命令；这里再筛一遍，防止拼接残留
    return [s for s in stmts if not s.lstrip().startswith("\\")]


# ------------------------------------------------------------------ DSN 解析
def _conf_get(conf_path: str, section: str, key: str) -> Optional[str]:
    if not os.path.exists(conf_path):
        return None
    import configparser
    cp = configparser.ConfigParser()
    try:
        cp.read(conf_path, encoding="utf-8")
        if cp.has_section(section) and cp.has_option(section, key):
            v = (cp.get(section, key) or "").strip()
            return v or None
    except Exception:
        return None
    return None


def _swap_dbname(dsn: str, db: str) -> str:
    if dsn.startswith(("postgresql://", "postgres://")):
        return dsn.rsplit("/", 1)[0] + "/" + db
    return re.sub(r"dbname=\S+", "dbname=" + db, dsn)


def dsn_for(db: str, conf_path: str) -> str:
    env_key = "AGENTSTACK_PG_DSN_" + re.sub(r"[^A-Z0-9]", "_", db.upper())
    v = (os.environ.get(env_key) or "").strip()
    if v:
        return v

    if db == "agentdb":
        v = _conf_get(conf_path, "orchestrator", "pg_dsn")
        if v:
            return v
    if db == "kbdb":
        v = _conf_get(conf_path, "knowledge", "kb_pg_dsn")
        if v:
            return v
    if db in ("agentdb_main", "agentdb_rag"):
        base = _conf_get(conf_path, "orchestrator", "pg_dsn")
        if base:
            return _swap_dbname(base, db)

    pw = (os.environ.get("PG_PASSWORD") or "").strip()
    if not pw:
        pw = (_conf_get(conf_path, "datastore", "pg_password") or "").strip()
    host = (os.environ.get("PG_HOST") or "").strip() or "127.0.0.1"
    port = (os.environ.get("PG_PORT") or "").strip() or "5432"
    user = (os.environ.get("PG_USER") or "").strip() or "agent"
    if not pw:
        raise SystemExit(
            "[migrate][%d] 无法解析 %s 的连接串：设置 %s 或 PG_PASSWORD，"
            "或在 %s 的 [orchestrator]/[knowledge] 段提供 dsn"
            % (EX_CONFIG, db, env_key, conf_path))
    return "postgresql://%s:%s@%s:%s/%s" % (user, pw, host, port, db)


def parse_dsn(dsn: str) -> dict:
    """只解析 migrate 需要的字段；不做完整 URI 支持（够用即可，失败由 psql 报）。"""
    out = {"host": "127.0.0.1", "port": "5432", "user": "agent", "password": "", "dbname": ""}
    if dsn.startswith(("postgresql://", "postgres://")):
        body = dsn.split("://", 1)[1]
        if "@" in body:
            cred, hostpart = body.rsplit("@", 1)
            if ":" in cred:
                out["user"], out["password"] = cred.split(":", 1)
            else:
                out["user"] = cred
        else:
            hostpart = body
        hostpart, _, dbname = hostpart.partition("/")
        out["dbname"] = dbname.split("?")[0]
        if ":" in hostpart:
            out["host"], out["port"] = hostpart.rsplit(":", 1)
        else:
            out["host"] = hostpart
        return out
    # libpq 关键字串
    for m in re.finditer(r"(\w+)=('(?:[^']|'')*'|\S+)", dsn):
        k, v = m.group(1), m.group(2).strip("'").replace("''", "'")
        if k in out:
            out[k] = v
    return out


# ------------------------------------------------------------------- psql 封装
class Psql:
    """通过 psql 子进程执行；密码只走 PGPASSWORD 环境变量，不出现在命令行（ps 可见）。

    两种执行方式，按宿主机能力自动选：

    * 宿主机装了 psql → 直连（多机/外部库场景）。
    * 宿主机没有 psql，但本机跑着 agent-pg 容器 → `docker exec -i agent-pg psql`
      走容器内 unix socket。installer 一直是 `docker exec ... psql` 灌 schema 的
      （prepare_components.sh Stage 4），说明真实宿主机不保证有客户端；不补这条
      回退，migrate 在干净机器上必然失败。
    """

    def __init__(self, dsn: str, db: str):
        self.db = db
        self.c = parse_dsn(dsn)
        if not self.c["dbname"]:
            self.c["dbname"] = db
        self.mode, self.prefix = self._choose_cli()
        self.env = dict(os.environ)
        if self.mode == "psql" and self.c["password"]:
            self.env["PGPASSWORD"] = self.c["password"]
        # 凭据不留在子进程环境之外：这里只覆盖 PGPASSWORD，其它继承

    def _host_is_local(self) -> bool:
        """DSN 主机是否指向本机（回环或本机任一网卡 IP）。

        v4.35：All-in-One 安装时 conf 里的 PG DSN 主机是节点自身 IP（如
        192.0.2.20）而不是 127.0.0.1，旧逻辑只认回环 → 裸系统无 psql 客户端时
        直接 EX_CONFIG 失败（全新环境安装实测踩到）。容器内 unix socket 与
        该 IP:5432 是同一实例，故按本机处理是安全的。
        """
        host = (self.c["host"] or "").strip()
        if host in ("127.0.0.1", "localhost", "::1", ""):
            return True
        try:
            import socket
            addrs = {socket.gethostbyname(socket.gethostname())}
        except Exception:
            addrs = set()
        try:
            p = subprocess.run(["hostname", "-I"], capture_output=True, text=True)
            addrs |= {a for a in (p.stdout or "").split() if a}
        except Exception:
            pass
        return host in addrs

    def _choose_cli(self) -> Tuple[str, List[str]]:
        if shutil.which("psql"):
            return "psql", ["psql"]
        box = (os.environ.get("AGENTSTACK_PG_CONTAINER") or "agent-pg").strip()
        if self._host_is_local() and shutil.which("docker") and box:
            p = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", box],
                               capture_output=True, text=True)
            if p.returncode == 0 and p.stdout.strip() == "true":
                return "docker", ["docker", "exec", "-i", box, "psql"]
        raise SystemExit(
            "[migrate][%d] 找不到 psql 客户端，也没有运行中的本机容器 %r。"
            "装 postgresql-client，或用 AGENTSTACK_PG_CONTAINER 指定容器名" % (EX_CONFIG, box))

    def _base(self) -> List[str]:
        args = list(self.prefix) + ["-X", "-q", "-v", "ON_ERROR_STOP=1"]
        if self.mode == "psql":
            args += ["-h", self.c["host"], "-p", self.c["port"]]
        # docker 模式不带 -h：走容器内 unix socket（官方镜像 local 连接默认 trust），
        # 也就不用把 PGPASSWORD 塞进 docker exec 的环境
        args += ["-U", self.c["user"], "-d", self.c["dbname"]]
        return args

    def scalar(self, sql: str, timeout: int = 60) -> str:
        p = subprocess.run(self._base() + ["-tAc", sql], capture_output=True,
                           text=True, env=self.env, timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout).strip()[:400])
        return p.stdout.strip()

    def run_script(self, script: str, timeout: int = 1800) -> Tuple[int, str, str]:
        p = subprocess.run(self._base() + ["-f", "-"], input=script,
                           capture_output=True, text=True, env=self.env, timeout=timeout)
        return p.returncode, p.stdout, p.stderr

    def available(self) -> bool:
        try:
            return self.scalar("SELECT 1") == "1"
        except Exception:
            return False


def ensure_meta(psql: Psql) -> None:
    rc, out, err = psql.run_script(VERSION_DDL)
    if rc != 0:
        raise RuntimeError("建 schema_version/schema_meta 失败: %s" % (err or out).strip()[:300])


def applied_rows(psql: Psql) -> Dict[int, dict]:
    raw = psql.scalar(
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM ("
        " SELECT version, name, checksum, applied_at::text AS applied_at,"
        "        applied_by, duration_ms FROM public.schema_version) t")
    rows = json.loads(raw or "[]")
    return {int(r["version"]): r for r in rows}


def fingerprint(psql: Psql) -> str:
    return psql.scalar(FINGERPRINT_SQL)


def stored_fingerprint(psql: Psql, db: str) -> Optional[str]:
    raw = psql.scalar("SELECT coalesce((SELECT fingerprint FROM public.schema_meta "
                      "WHERE db_name=%s), '')" % _sql_lit(db))
    return raw or None


def _sql_lit(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


# ------------------------------------------------------------------ 核心动作
def pending_for(db: str, migs: List[Migration], applied: Dict[int, dict]) -> List[Migration]:
    return [m for m in migs if m.applies_to(db) and m.version not in applied]


def check_drift(db: str, migs: List[Migration], applied: Dict[int, dict]) -> List[str]:
    """已登记版本的文件被改过 → 必须立刻中止（历史迁移文件不可变）。"""
    problems = []
    by_ver = {m.version: m for m in migs}
    for ver, row in applied.items():
        if str(row.get("name", "")).startswith("baseline:"):
            continue
        m = by_ver.get(ver)
        if not m:
            problems.append("%s: 台账有 %04d 但部署载荷里没有对应文件（包回退了？）" % (db, ver))
            continue
        if row["checksum"] != m.checksum:
            problems.append("%s: %04d_%s 校验和与台账不一致（文件被改过）" % (db, ver, m.name))
    return problems


def build_apply_script(db: str, todo: List[Migration], dry: bool = False) -> str:
    lines = ["SELECT pg_advisory_lock(hashtext('agentstack'), hashtext('migrate'));"]
    for m in todo:
        stmts = split_sql(m.body)
        if not stmts:
            stmts = ["SELECT 1"]
        if m.no_tx:
            lines.append("-- %04d_%s (no-transaction)" % (m.version, m.name))
            lines.extend(s + ";" for s in stmts)
            lines.append(
                "INSERT INTO public.schema_version(db_name, version, name, checksum, duration_ms) "
                "VALUES (%s, %d, %s, %s, NULL) ON CONFLICT (db_name, version) DO NOTHING;"
                % (_sql_lit(db), m.version, _sql_lit(m.name), _sql_lit(m.checksum)))
        else:
            lines.append("BEGIN;")
            lines.append("-- %04d_%s" % (m.version, m.name))
            lines.extend(s + ";" for s in stmts)
            lines.append(
                "INSERT INTO public.schema_version(db_name, version, name, checksum) "
                "VALUES (%s, %d, %s, %s);" % (_sql_lit(db), m.version, _sql_lit(m.name),
                                              _sql_lit(m.checksum)))
            lines.append("COMMIT;")
    lines.append("SELECT pg_advisory_unlock(hashtext('agentstack'), hashtext('migrate'));")
    return "\n".join(lines) + "\n"


def cmd_status(dbs: List[str], migs: List[Migration], conf: str, as_json: bool) -> int:
    out = []
    rc = 0
    for db in dbs:
        rec = {"db": db, "external": db in EXTERNAL_DBS}
        try:
            psql = Psql(dsn_for(db, conf), db)
            if not psql.available():
                rec.update(error="连接失败（psql 不可用或库未起）")
                rc = 1
                out.append(rec)
                continue
            ensure_meta(psql)
            applied = applied_rows(psql)
            pend = pending_for(db, migs, applied)
            drift = check_drift(db, migs, applied)
            rec.update(current=max(applied) if applied else 0,
                       applied=len(applied), pending=[m.version for m in pend],
                       drift=len(drift))
        except SystemExit as e:
            rec.update(error=str(e))
            rc = max(rc, EX_CONFIG)
        except Exception as e:
            rec.update(error=str(e)[:300])
            rc = 1
        out.append(rec)

    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return rc
    print("%-14s %-6s %-9s %-8s %s" % ("DB", "外部", "当前版本", "待执行", "状态"))
    for r in out:
        if r.get("error"):
            print("%-14s %-6s %-9s %-8s %s" % (r["db"], "是" if r["external"] else "否",
                                               "-", "-", "ERROR " + r["error"]))
            continue
        st = "干净" if not r["drift"] and not r["pending"] else (
            "漂移 %d" % r["drift"] if r["drift"] else "待执行 %d" % len(r["pending"]))
        print("%-14s %-6s %04d      %-8d %s" % (r["db"], "是" if r["external"] else "否",
                                                r["current"], len(r["pending"]), st))
    return rc


def cmd_plan(dbs: List[str], migs: List[Migration], conf: str) -> int:
    for db in dbs:
        if db in EXTERNAL_DBS:
            print("[%s] 外部库（%s），不执行 DDL" % (db, EXTERNAL_DBS[db]))
            continue
        try:
            psql = Psql(dsn_for(db, conf), db)
            ensure_meta(psql)
            applied = applied_rows(psql)
        except Exception as e:
            print("[%s] 不可用: %s" % (db, e))
            continue
        pend = pending_for(db, migs, applied)
        print("[%s] 待执行 %d 个" % (db, len(pend)))
        for m in pend:
            print("   %04d_%s  %s%s" % (m.version, m.name,
                                        "（no-tx）" if m.no_tx else "",
                                        "" if not m.dbs else "  仅: " + ",".join(m.dbs)))
    return 0


def cmd_apply(dbs: List[str], migs: List[Migration], conf: str,
              only_db: Optional[str], to: Optional[int], dry: bool) -> int:
    rc = 0
    for db in dbs:
        if db in EXTERNAL_DBS:
            print("[%s] 跳过：%s" % (db, EXTERNAL_DBS[db]))
            continue
        try:
            psql = Psql(dsn_for(db, conf), db)
            ensure_meta(psql)
            applied = applied_rows(psql)
        except SystemExit as e:
            print(str(e), file=sys.stderr)
            rc = max(rc, EX_CONFIG)
            continue
        except Exception as e:
            print("[%s] 准备失败: %s" % (db, e), file=sys.stderr)
            rc = 1
            continue

        drift = check_drift(db, migs, applied)
        if drift:
            print("[%s] 拒绝执行：历史迁移文件被改动" % db, file=sys.stderr)
            for d in drift:
                print("  - " + d, file=sys.stderr)
            rc = 1
            continue

        todo = pending_for(db, migs, applied)
        if to is not None:
            todo = [m for m in todo if m.version <= to]
        if not todo:
            print("[%s] 已是最新（%04d），无待执行" % (db, max(applied) if applied else 0))
            continue

        script = build_apply_script(db, todo)
        print("[%s] 待执行 %d 个：%s" % (db, len(todo),
                                        ", ".join("%04d_%s" % (m.version, m.name) for m in todo)))
        if dry:
            print(script)
            continue
        t0 = __import__("time").time()
        code, out, err = psql.run_script(script)
        if code != 0:
            print("[%s][FAIL] 迁移中止：%s" % (db, (err or out).strip()[:600]), file=sys.stderr)
            rc = 1
            continue
        print("[%s] 完成，用时 %.2fs" % (db, __import__("time").time() - t0))

        # 迁移会改变结构，指纹随之更新到"迁移后"状态
        fp = fingerprint(psql)
        psql.run_script(
            "INSERT INTO public.schema_meta(db_name, fingerprint, note) VALUES (%s, %s, %s) "
            "ON CONFLICT (db_name) DO UPDATE SET fingerprint=EXCLUDED.fingerprint, "
            "taken_at=now(), note=EXCLUDED.note;"
            % (_sql_lit(db), _sql_lit(fp), _sql_lit("migrate apply 后自动更新")))
    return rc


def cmd_baseline(dbs: List[str], migs: List[Migration], conf: str,
                 at: str, force: bool) -> int:
    if at == "latest":
        target = max(m.version for m in migs) if migs else 0
    else:
        try:
            target = int(str(at).lstrip("0") or "0")
        except ValueError:
            print("[migrate] --at 需要 0001 这类版本号或 latest", file=sys.stderr)
            return 2

    rc = 0
    for db in dbs:
        try:
            psql = Psql(dsn_for(db, conf), db)
            ensure_meta(psql)
            applied = applied_rows(psql)
        except SystemExit as e:
            print(str(e), file=sys.stderr)
            rc = max(rc, EX_CONFIG)
            continue
        except Exception as e:
            print("[%s] 准备失败: %s" % (db, e), file=sys.stderr)
            rc = 1
            continue

        if applied and not force:
            print("[%s] 已有 %d 条版本记录（当前 %04d），跳过（幂等）；"
                  "确实要补登记请加 --force" % (db, len(applied), max(applied)))
            continue

        rows = [m for m in migs if m.version <= target and m.applies_to(db)]
        if not rows:
            print("[%s] 没有 <= %04d 的迁移可登记" % (db, target))
            continue
        stmts = []
        for m in rows:
            stmts.append(
                "INSERT INTO public.schema_version(db_name, version, name, checksum) "
                "VALUES (%s, %d, %s, %s) ON CONFLICT (db_name, version) DO UPDATE "
                "SET name=EXCLUDED.name, checksum=EXCLUDED.checksum;"
                % (_sql_lit(db), m.version, _sql_lit("baseline:" + m.name), _sql_lit(m.checksum)))
        fp = fingerprint(psql)
        stmts.append(
            "INSERT INTO public.schema_meta(db_name, fingerprint, note) VALUES (%s, %s, %s) "
            "ON CONFLICT (db_name) DO UPDATE SET fingerprint=EXCLUDED.fingerprint, "
            "taken_at=now(), note=EXCLUDED.note;"
            % (_sql_lit(db), _sql_lit(fp), _sql_lit("baseline@%04d" % target)))
        code, out, err = psql.run_script("\n".join(stmts))
        if code != 0:
            print("[%s][FAIL] baseline 失败：%s" % (db, (err or out).strip()[:400]), file=sys.stderr)
            rc = 1
            continue
        print("[%s] 已登记 %d 条版本（至 %04d），结构指纹 %s"
              % (db, len(rows), target, fp[:12]))
    return rc


def cmd_verify(dbs: List[str], migs: List[Migration], conf: str, update: bool) -> int:
    rc = 0
    for db in dbs:
        try:
            psql = Psql(dsn_for(db, conf), db)
            ensure_meta(psql)
            applied = applied_rows(psql)
            fp_now = fingerprint(psql)
            fp_old = stored_fingerprint(psql, db)
        except SystemExit as e:
            print(str(e), file=sys.stderr)
            rc = max(rc, EX_CONFIG)
            continue
        except Exception as e:
            print("[%s] 校验失败: %s" % (db, e), file=sys.stderr)
            rc = 1
            continue

        drift = check_drift(db, migs, applied)
        for d in drift:
            print("[%s][FAIL] %s" % (db, d), file=sys.stderr)
        if drift:
            rc = 1

        if fp_old is None:
            print("[%s] 无结构指纹（未 baseline？），补写 %s" % (db, fp_now[:12]))
            psql.run_script(
                "INSERT INTO public.schema_meta(db_name, fingerprint, note) VALUES (%s, %s, %s) "
                "ON CONFLICT (db_name) DO NOTHING;"
                % (_sql_lit(db), _sql_lit(fp_now), _sql_lit("verify 首次补写")))
        elif fp_old != fp_now:
            if update:
                psql.run_script(
                    "UPDATE public.schema_meta SET fingerprint=%s, taken_at=now(), "
                    "note=%s WHERE db_name=%s"
                    % (_sql_lit(fp_now), _sql_lit("verify --update-fingerprint 接受漂移"),
                       _sql_lit(db)))
                print("[%s][WARN] 结构指纹已更新（人工改表被显式接受）" % db)
            else:
                print("[%s][FAIL] 结构指纹漂移：台账 %s ≠ 实际 %s —— "
                      "有人手工改过表，或迁移未按预期执行"
                      % (db, fp_old[:12], fp_now[:12]), file=sys.stderr)
                rc = 1
        else:
            print("[%s] %s（%d 个版本，指纹 %s）"
                  % (db, "校验通过" if not drift else "版本台账有漂移（见上）",
                     len(applied), fp_now[:12]))
    return rc


# ---------------------------------------------------------------------- 入口
def resolve_migrations_dir(explicit: Optional[str]) -> str:
    if explicit:
        return os.path.abspath(explicit)
    env = os.environ.get("AGENTSTACK_MIGRATIONS")
    if env:
        return os.path.abspath(env)
    for c in DEFAULT_MIGRATIONS_CANDIDATES:
        if os.path.isdir(c):
            return os.path.abspath(c)
    raise SystemExit("[migrate] 找不到 release/migrations（可用 --migrations 指定）")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="engine.migrate", description="schema 版本迁移（v4.1）")
    ap.add_argument("command", choices=["status", "plan", "apply", "baseline", "verify"])
    ap.add_argument("--db", default=None, help="只处理某个库")
    ap.add_argument("--all", action="store_true", help="连同外部库一起（仅 status/verify 有意义）")
    ap.add_argument("--to", default=None, help="apply 的上限版本，如 0005")
    ap.add_argument("--at", default="0001", help="baseline 的版本上限（默认 0001，或 latest）")
    ap.add_argument("--force", action="store_true", help="baseline 已有记录时强制补登记")
    ap.add_argument("--dry", action="store_true", help="apply 只打印将执行的 SQL")
    ap.add_argument("--json", action="store_true", help="status 输出 JSON")
    ap.add_argument("--update-fingerprint", action="store_true",
                    help="verify 时接受当前结构为新基线")
    ap.add_argument("--migrations", default=None)
    ap.add_argument("--conf", default=os.environ.get("AGENTSTACK_CONF") or DEFAULT_CONF)
    a = ap.parse_args(argv)

    migs = load_migrations(resolve_migrations_dir(a.migrations))

    if a.db:
        dbs = [a.db]
    elif a.all:
        dbs = list(MANAGED_DBS) + list(EXTERNAL_DBS)
    else:
        dbs = list(MANAGED_DBS)

    to = None
    if a.to:
        try:
            to = int(str(a.to).lstrip("0") or "0")
        except ValueError:
            print("--to 需要 0005 这类版本号", file=sys.stderr)
            return 2

    if a.command == "status":
        return cmd_status(dbs, migs, a.conf, a.json)
    if a.command == "plan":
        return cmd_plan(dbs, migs, a.conf)
    if a.command == "apply":
        return cmd_apply(dbs, migs, a.conf, a.db, to, a.dry)
    if a.command == "baseline":
        return cmd_baseline(dbs, migs, a.conf, a.at, a.force)
    if a.command == "verify":
        return cmd_verify(dbs, migs, a.conf, a.update_fingerprint)
    return 2


if __name__ == "__main__":
    sys.exit(main())
