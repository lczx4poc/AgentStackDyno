#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kb_search.py — AgentStackDyno knowledge 组件读取侧 MCP server（第 4 个 stdio MCP，v3.2 K3）

与 fs / fetch / pg 完全同构：mcp_config.json 顶层 kb 键 → 编排器 MultiServerMCPClient 拉起。
依赖：knowledge venv（mcp==1.30.0 + psycopg2-binary）。配置复用 kbctl 同一 [knowledge] 段。
"""
import configparser
import json
import os
import re
import socket
import sys
import threading
import urllib.request

import psycopg2
from mcp.server.fastmcp import FastMCP

CONF_PATH = "/etc/agentstack/agentstack.conf"
MIN_SCORE_DEFAULT = 0.35  # K2 实测分离度：相关 0.53-0.62 / 无关 0.25-0.28


def _cfg():
    c = {
        "kb_pg_dsn": os.environ.get("KB_PG_DSN", ""),
        "embed_url": os.environ.get("KB_EMBED_URL", "http://127.0.0.1:8081"),
        "topk": int(os.environ.get("KB_TOPK", "5")),
        "min_score": float(os.environ.get("KB_MIN_SCORE", str(MIN_SCORE_DEFAULT))),
    }
    if os.path.exists(CONF_PATH):
        cp = configparser.ConfigParser()
        cp.read(CONF_PATH, encoding="utf-8")
        if cp.has_section("knowledge"):
            for k in list(c):
                if cp.has_option("knowledge", k):
                    v = cp.get("knowledge", k)
                    c[k] = float(v) if k == "min_score" else (int(v) if k == "topk" else v)
    if not c["kb_pg_dsn"]:
        print("[kb_search] 缺少 KB_PG_DSN", file=sys.stderr)
        sys.exit(1)
    return c


C = _cfg()
mcp = FastMCP("kb")


def _embed(text: str) -> list:
    body = json.dumps({"input": [text], "model": "bge"}).encode("utf-8")
    req = urllib.request.Request(
        C["embed_url"].rstrip("/") + "/v1/embeddings", data=body,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))["data"][0]["embedding"]


def _to_vec(vec) -> str:
    return "[" + ",".join("%.7g" % x for x in vec) + "]"


@mcp.tool()
def kb_search(query: str, top_k: int = 0, user_id: str = "") -> str:
    """企业知识库语义检索（RAG）。对私有文档库做向量检索，返回最相关的原文片段及来源
    （source_path / 标题 / chunk 序号 / 章节·页码·幻灯片）。回答知识类问题时应优先调用本工具；
    若返回"未找到相关内容"，请如实告知用户，不要编造。
    （user_id 由编排器注入：返回 global 公共域 + 该用户私有域的命中，客户端传入无效。）"""
    try:
        k = max(1, min(top_k or C["topk"], 10))
        user_id = (user_id or "").strip()
        if user_id and not re.match(r"^[A-Za-z0-9_]{1,32}$", user_id):
            user_id = ""
        owner_cond = "WHERE d.owner = 'global'"
        params = [_to_vec(vec_placeholder) for vec_placeholder in ()]  # placeholder
        params = []
        if user_id:
            owner_cond = "WHERE d.owner = 'global' OR d.owner = %s"
        vec = _embed(query)
        params = [_to_vec(vec)]
        if user_id:
            params.append(user_id)
        params.append(_to_vec(vec))
        params.append(k)
        with psycopg2.connect(C["kb_pg_dsn"]) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT d.source_path, d.title, ch.chunk_index, ch.content, ch.meta, "
                "1 - (ch.embedding <=> %s::vector) AS score "
                "FROM chunks ch JOIN documents d ON d.doc_id = ch.doc_id "
                + owner_cond +
                " ORDER BY ch.embedding <=> %s::vector LIMIT %s",
                params)
            rows = cur.fetchall()
        hits = [r for r in rows if r[5] >= C["min_score"]]
        if not hits:
            return ("知识库中未找到与该问题相关的内容（共查 %d 条候选，相关度阈值 %.2f）。"
                    "可建议用户：①换一种问法；②确认相关文档已通过 kbctl ingest 入库。" % (len(rows), C["min_score"]))
        out = ["知识库命中 %d 条（阈值 %.2f）：" % (len(hits), C["min_score"])]
        for i, (sp, title, idx, content, meta, score) in enumerate(hits, 1):
            loc = "chunk#%d" % idx
            if meta.get("page"):
                loc += " 第%s页" % meta["page"]
            if meta.get("slide"):
                loc += " 第%s页(幻灯片)" % meta["slide"]
            if meta.get("heading"):
                loc += " 章节「%s」" % meta["heading"]
            out.append("\n[%d] 相关度 %.2f｜来源：%s｜标题：%s｜%s\n%s" % (i, score, sp, title, loc, content))
        return "\n".join(out)
    except Exception as e:  # 故障时返回文本而非崩溃，让模型与用户可见
        return "kb_search 执行异常：%s（请检查 embedding 服务与 kbdb 可用性）" % e


# ---------------- v4.3 服务化：Streamable-HTTP + 注册中心自注册 ----------------
MCP_SERVICE_NAME = "kb"
MCP_DEFAULT_PORT = 9303
MCP_TOOLS = ["kb_search"]


def _agentdb_dsn():
    """注册中心在 agentdb；与 engine.registry 同一口径（[orchestrator] pg_dsn）。"""
    dsn = os.environ.get("AGENTSTACK_PG_DSN_AGENTDB", "")
    if not dsn and os.path.exists(CONF_PATH):
        cp = configparser.ConfigParser()
        cp.read(CONF_PATH, encoding="utf-8")
        if cp.has_section("orchestrator") and cp.has_option("orchestrator", "pg_dsn"):
            dsn = cp.get("orchestrator", "pg_dsn")
    return dsn


def _node_name():
    return os.environ.get("KB_MCP_NODE") or os.environ.get("ASD_NODE") or socket.gethostname()


def _advertise(port):
    host = os.environ.get("KB_MCP_ADVERTISE", "")
    if host:
        return "http://%s:%d/mcp" % (host, port)
    return "http://127.0.0.1:%d/mcp" % port


def _reg_upsert(port, ttl=45):
    """启动自注册。失败只告警——注册中心挂了不该拦住检索能力本身。"""
    dsn = _agentdb_dsn()
    if not dsn:
        print("[kb_search] 无 agentdb DSN，跳过注册", file=sys.stderr)
        return False
    import json as _j
    sql = """
INSERT INTO service_registry (service,node,endpoint,transport,tools,version,status,heartbeat_at,ttl_sec,meta)
VALUES (%s,%s,%s,'streamable_http',%s::jsonb,%s,'up',now(),%s,'{}'::jsonb)
ON CONFLICT (service,node) DO UPDATE SET endpoint=EXCLUDED.endpoint, tools=EXCLUDED.tools,
  version=EXCLUDED.version, status='up', heartbeat_at=now(), ttl_sec=EXCLUDED.ttl_sec
"""
    try:
        with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(sql, (MCP_SERVICE_NAME, _node_name(), _advertise(port),
                              _j.dumps(MCP_TOOLS), os.environ.get("KB_MCP_VERSION", ""),
                              int(ttl)))
        return True
    except Exception as e:
        print("[kb_search] 注册失败（不阻断服务）：%s" % e, file=sys.stderr)
        return False


def _heartbeat_loop(port, ttl=45):
    import time as _t
    dsn = _agentdb_dsn()
    if not dsn:
        return

    def _run():
        while True:
            _t.sleep(max(5, int(ttl / 3)))
            try:
                with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
                    cur.execute("UPDATE service_registry SET heartbeat_at=now(), status='up' "
                                "WHERE service=%s AND node=%s",
                                (MCP_SERVICE_NAME, _node_name()))
            except Exception as e:
                print("[kb_search] 心跳失败：%s" % e, file=sys.stderr)
                # 单次失败继续重试：DB 短暂不可达不该永久失去寻址

    threading.Thread(target=_run, daemon=True).start()


if __name__ == "__main__":
    if "--probe" in sys.argv:
        # 引擎 healthcheck 自检：embedding 可达 + kbdb 可查即 PASS（空库属正常初态）
        try:
            vec = _embed("部署引擎核心原则探针")
            with psycopg2.connect(C["kb_pg_dsn"]) as conn, conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.chunks') IS NOT NULL")
                has_table = cur.fetchone()[0]
                cur.execute(
                    "SELECT 1 - (ch.embedding <=> %s::vector) FROM chunks ch "
                    "ORDER BY ch.embedding <=> %s::vector LIMIT 1",
                    (_to_vec(vec), _to_vec(vec)))
                row = cur.fetchone()
            top = "empty" if row is None else "%.3f" % row[0]
            print("[kb_search] probe OK: vector(%d) table=%s top=%s" %
                  (len(vec), has_table, top))
            sys.exit(0 if has_table else 2)
        except Exception as e:
            print("[kb_search] probe FAIL: %s" % e)
            sys.exit(1)
    port = int(os.environ.get("KB_MCP_PORT") or MCP_DEFAULT_PORT)
    if "--http" in sys.argv:
        # v4.3：独立服务形态。host 0.0.0.0 是为了后续迁节点；健康判据走 /health。
        try:
            from starlette.responses import JSONResponse

            @mcp.custom_route("/health", methods=["GET"])
            async def _health(_request):
                return JSONResponse({"ok": True, "service": MCP_SERVICE_NAME,
                                     "tools": MCP_TOOLS})
        except Exception as e:
            print("[kb_search] /health 路由注册失败：%s" % e, file=sys.stderr)
        mcp.settings.host = os.environ.get("KB_MCP_HOST", "0.0.0.0")
        mcp.settings.port = port
        _reg_upsert(port)
        _heartbeat_loop(port)
        print("[kb_search] streamable-http 启动 %s:%d/mcp" % (mcp.settings.host, port),
              file=sys.stderr)
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")
