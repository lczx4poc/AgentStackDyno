#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""registry.py — 服务注册中心（v4.3 服务契约范式）

范围与取舍：4~8 节点规模，PG 一张表 + 心跳足够，不引 etcd / consul。
寻址语义按「能力」而不按「服务名」硬编码：登记时上报 tools 清单，
解析时可要求 need_tools 全含，编排器据此挑实例。

表 service_registry 一行 = 一个 (service, node) 实例：

    service     服务名（与契约 name 对齐，如 kb）
    node        节点标识（hostname 或台账节点名）
    endpoint    可寻址地址（streamable_http 为 URL；stdio 为空）
    transport   stdio | streamable_http
    tools       能力清单（JSON 数组）
    version     实例版本
    status      up | down
    heartbeat_at 最后一次心跳（解析时按 ttl_sec 判活）

resolve 带进程内缓存（默认 3s），缓存命中是纯内存查表 —— M5 验收「解析延迟
< 50ms（本地缓存命中）」就是这个路径；缓存未命中才会走一次 psql。

CLI::

    python3 -m engine.registry init
    python3 -m engine.registry register --service kb --node agent-01 --port 9303 \
        --tools kb_search --transport streamable_http
    python3 -m engine.registry heartbeat --service kb --node agent-01
    python3 -m engine.registry resolve --service kb [--need kb_search] [--no-cache]
    python3 -m engine.registry list
    python3 -m engine.registry deregister --service kb --node agent-01
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from engine.migrate import Psql, dsn_for  # noqa: E402

DEFAULT_CONF = os.environ.get("AGENTSTACK_CONF", "/etc/agentstack/agentstack.conf")
DB = "agentdb"
CACHE_TTL = float(os.environ.get("ASD_REGISTRY_CACHE_TTL", "3"))

DDL = """
CREATE TABLE IF NOT EXISTS service_registry (
  service      text        NOT NULL,
  node         text        NOT NULL,
  endpoint     text        NOT NULL DEFAULT '',
  transport    text        NOT NULL DEFAULT 'streamable_http',
  tools        jsonb       NOT NULL DEFAULT '[]'::jsonb,
  version      text        NOT NULL DEFAULT '',
  status       text        NOT NULL DEFAULT 'up',
  heartbeat_at timestamptz NOT NULL DEFAULT now(),
  ttl_sec      integer     NOT NULL DEFAULT 45,
  meta         jsonb       NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (service, node)
);
CREATE INDEX IF NOT EXISTS idx_service_registry_service ON service_registry (service);
"""

_CACHE = {}


def _psql(dsn=None, db=DB):
    return Psql(dsn or dsn_for(db, DEFAULT_CONF), db)


def _sql_lit(s):
    """单引号字面量转义（psql 子进程路径，参数不能占位）。"""
    return "'" + str(s).replace("'", "''") + "'"


def ensure_schema(dsn=None):
    p = _psql(dsn)
    rc, out, err = p.run_script(DDL)
    if rc != 0:
        raise RuntimeError("建表失败：%s" % (err or out).strip()[:300])
    return True


def register(service, node, endpoint="", transport="streamable_http",
             tools=None, version="", ttl_sec=45, meta=None, dsn=None, status="up"):
    tools = list(tools or [])
    sql = (
        "INSERT INTO service_registry "
        "(service,node,endpoint,transport,tools,version,status,heartbeat_at,ttl_sec,meta) "
        "VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,now(),%d,%s::jsonb) "
        "ON CONFLICT (service,node) DO UPDATE SET "
        "endpoint=EXCLUDED.endpoint, transport=EXCLUDED.transport, tools=EXCLUDED.tools, "
        "version=EXCLUDED.version, status=EXCLUDED.status, heartbeat_at=now(), "
        "ttl_sec=EXCLUDED.ttl_sec, meta=EXCLUDED.meta "
        "RETURNING service||'@'||node"
    ) % (_sql_lit(service), _sql_lit(node), _sql_lit(endpoint), _sql_lit(transport),
         _sql_lit(json.dumps(tools, ensure_ascii=False)), _sql_lit(version),
         _sql_lit(status), int(ttl_sec),
         _sql_lit(json.dumps(meta or {}, ensure_ascii=False)))
    _psql(dsn).scalar(sql)
    _CACHE.pop(service, None)
    return {"service": service, "node": node, "endpoint": endpoint}


def heartbeat(service, node, dsn=None, status="up"):
    sql = ("UPDATE service_registry SET heartbeat_at=now(), status=%s "
           "WHERE service=%s AND node=%s RETURNING service||'@'||node"
           % (_sql_lit(status), _sql_lit(service), _sql_lit(node)))
    got = _psql(dsn).scalar(sql)
    _CACHE.pop(service, None)
    return bool(got and got != "")


def deregister(service, node, dsn=None):
    sql = ("DELETE FROM service_registry WHERE service=%s AND node=%s RETURNING node"
           % (_sql_lit(service), _sql_lit(node)))
    got = _psql(dsn).scalar(sql)
    _CACHE.pop(service, None)
    return bool(got and got != "")


def _rows(service=None, dsn=None):
    where = ("WHERE service=%s" % _sql_lit(service)) if service else ""
    sql = (
        "SELECT COALESCE(json_agg(t),'[]'::json) FROM ("
        " SELECT service,node,endpoint,transport,tools,version,status,"
        "        EXTRACT(EPOCH FROM (now()-heartbeat_at))::int AS age_sec, ttl_sec"
        " FROM service_registry %s"
        " ORDER BY service, age_sec) t" % where)
    raw = _psql(dsn).scalar(sql) or "[]"
    try:
        return json.loads(raw)
    except ValueError:
        return []


def _alive(r, now=None):
    return (r.get("status") == "up") and (int(r.get("age_sec") or 0) <= int(r.get("ttl_sec") or 45))


def resolve(service, need_tools=None, dsn=None, use_cache=True, now=None):
    """返回最先心跳的存活实例；无存活实例返回 None。

    多实例时按心跳年龄升序取第一个（最健康的），need_tools 要求能力全含。
    """
    ck = (service, tuple(sorted(need_tools or ())))
    if use_cache and not dsn:
        hit = _CACHE.get(ck)
        if hit and hit[0] > time.time():
            return hit[1]
    # 排序放在这里而不是只依赖 SQL 的 ORDER BY：调用方可能换成任何数据源
    # （缓存快照、测试桩、4.4 的多副本视图），选择语义必须由本函数自己保证。
    cands = sorted((r for r in _rows(service, dsn) if _alive(r, now)),
                   key=lambda r: int(r.get("age_sec") or 0))
    if need_tools:
        cands = [r for r in cands if set(need_tools) <= set(r.get("tools") or [])]
    val = cands[0] if cands else None
    if not dsn:
        _CACHE[ck] = (time.time() + CACHE_TTL, val)
    return val


def list_all(dsn=None):
    return _rows(None, dsn)


def cache_clear():
    _CACHE.clear()


def main(argv=None):
    ap = argparse.ArgumentParser(description="服务注册中心（v4.3）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="建表（幂等）")

    r = sub.add_parser("register")
    r.add_argument("--service", required=True)
    r.add_argument("--node", required=True)
    r.add_argument("--endpoint", default="")
    r.add_argument("--host", default="")
    r.add_argument("--port", type=int, default=0)
    r.add_argument("--path", default="/mcp")
    r.add_argument("--transport", default="streamable_http",
                   choices=("stdio", "streamable_http"))
    r.add_argument("--tools", default="")
    r.add_argument("--version", default="")
    r.add_argument("--ttl", type=int, default=45)

    h = sub.add_parser("heartbeat")
    h.add_argument("--service", required=True)
    h.add_argument("--node", required=True)

    d = sub.add_parser("deregister")
    d.add_argument("--service", required=True)
    d.add_argument("--node", required=True)

    s = sub.add_parser("resolve")
    s.add_argument("--service", required=True)
    s.add_argument("--need", default="")
    s.add_argument("--no-cache", action="store_true")

    sub.add_parser("list")
    a = ap.parse_args(argv)

    if a.cmd == "init":
        ensure_schema()
        print("service_registry 就绪")
        return 0
    if a.cmd == "register":
        ep = a.endpoint
        if not ep and a.port:
            ep = "http://%s:%d%s" % (a.host or "127.0.0.1", a.port, a.path)
        tools = [x.strip() for x in a.tools.split(",") if x.strip()]
        print(json.dumps(register(a.service, a.node, ep, a.transport, tools,
                                  a.version, a.ttl), ensure_ascii=False))
        return 0
    if a.cmd == "heartbeat":
        ok = heartbeat(a.service, a.node)
        print("heartbeat %s@%s %s" % (a.service, a.node, "OK" if ok else "MISS"))
        return 0 if ok else 1
    if a.cmd == "deregister":
        ok = deregister(a.service, a.node)
        print("deregister %s@%s %s" % (a.service, a.node, "OK" if ok else "MISS"))
        return 0 if ok else 1
    if a.cmd == "resolve":
        need = [x.strip() for x in a.need.split(",") if x.strip()]
        t0 = time.time()
        got = resolve(a.service, need, use_cache=not a.no_cache)
        ms = (time.time() - t0) * 1000
        print(json.dumps({"service": a.service, "resolved": got, "ms": round(ms, 2)},
                         ensure_ascii=False))
        return 0 if got else 2
    if a.cmd == "list":
        print(json.dumps(list_all(), ensure_ascii=False, indent=1))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
