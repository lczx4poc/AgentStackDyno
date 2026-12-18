#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""kbctl — AgentStackDyno knowledge 组件摄取/管理 CLI（v3.2 K2）

管道：摄取 → 解析（md/txt/pdf/docx/pptx 纯 Python）→ 标题感知分块
     → 向量化（gateway embedding bge-small-zh 512 维）→ kbdb(pgvector HNSW)

用法:
  kbctl ingest <path>... [--recursive]   摄取文件或目录（幂等：sha256 变更才重灌）
  kbctl list                             列出已入库文档
  kbctl delete <source_path>             删除文档及其分块
  kbctl rebuild                          按台账全量重灌（源文件须仍在原路径）
  kbctl search <query> [-k N]            检索冒烟（开发辅助，正式读取侧走 kb_search MCP）

配置优先级: 环境变量 > /etc/agentstack/agentstack.conf [knowledge] 段 > 内置默认
  KB_PG_DSN      kbdb 连接串（必填其一）
  KB_EMBED_URL   默认 http://127.0.0.1:8081
  KB_DOC_FORMATS 默认 md,txt,pdf,docx,pptx
  KB_CHUNK_SIZE  默认 500（字符）
  KB_CHUNK_OVERLAP 默认 64
"""
import argparse
import configparser
import datetime
import hashlib
import json
import os
import sys
import urllib.request

import psycopg2

CONF_PATH = "/etc/agentstack/agentstack.conf"
BATCH = 16          # embedding 批大小（bge -c 512，防超上下文）
MAX_EMBED_CHARS = 1000  # 单条送嵌入前保险截断（远小于 llama-server 512 token 上限时也安全）


def cfg():
    c = {
        "kb_pg_dsn": os.environ.get("KB_PG_DSN", ""),
        "embed_url": os.environ.get("KB_EMBED_URL", "http://127.0.0.1:8081"),
        "doc_formats": os.environ.get("KB_DOC_FORMATS", "md,txt,pdf,docx,pptx"),
        "chunk_size": int(os.environ.get("KB_CHUNK_SIZE", "500")),
        "chunk_overlap": int(os.environ.get("KB_CHUNK_OVERLAP", "64")),
        "topk": int(os.environ.get("KB_TOPK", "5")),
    }
    if os.path.exists(CONF_PATH):
        cp = configparser.ConfigParser()
        cp.read(CONF_PATH, encoding="utf-8")
        if cp.has_section("knowledge"):
            for k in c:
                if cp.has_option("knowledge", k):
                    v = cp.get("knowledge", k)
                    c[k] = int(v) if k in ("chunk_size", "chunk_overlap", "topk") else v
    if not c["kb_pg_dsn"]:
        sys.exit("[kbctl] 缺少 KB_PG_DSN（环境变量或 %s [knowledge] 段）" % CONF_PATH)
    return c


# ---------------------------------------------------------------- 解析
def parse_file(path, fmt):
    """返回 blocks: [(text, meta), ...]，meta 至少含 heading/page/slide"""
    blocks = []
    if fmt in ("md", "txt"):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        if fmt == "md":
            heading = ""
            buf = []
            def flush():
                nonlocal buf
                t = "\n\n".join(buf).strip()
                if t:
                    blocks.append((t, {"heading": heading}))
                buf = []
            for line in raw.splitlines():
                if line.startswith("#"):
                    flush()
                    heading = line.lstrip("#").strip()
                else:
                    buf.append(line)
            flush()
        else:
            t = raw.strip()
            if t:
                blocks.append((t, {"heading": ""}))
    elif fmt == "pdf":
        from pypdf import PdfReader
        reader = PdfReader(path)
        for i, page in enumerate(reader.pages, 1):
            t = (page.extract_text() or "").strip()
            if t:
                blocks.append((t, {"page": i}))
    elif fmt == "docx":
        import docx
        d = docx.Document(path)
        heading = ""
        buf = []
        def flush():
            nonlocal buf
            t = "\n".join(buf).strip()
            if t:
                blocks.append((t, {"heading": heading}))
            buf = []
        for p in d.paragraphs:
            txt = p.text.strip()
            if not txt:
                continue
            if p.style.name.lower().startswith(("heading", "标题")):
                flush()
                heading = txt
            else:
                buf.append(txt)
        flush()
    elif fmt == "pptx":
        from pptx import Presentation
        prs = Presentation(path)
        for i, slide in enumerate(prs.slides, 1):
            parts = []
            for shape in slide.shapes:
                if shape.has_text_frame:
                    t = shape.text_frame.text.strip()
                    if t:
                        parts.append(t)
            if parts:
                blocks.append(("\n".join(parts), {"slide": i}))
    return blocks


# ---------------------------------------------------------------- 分块
def split_long(text, size, overlap):
    """超长段落硬切，带 overlap 尾部重叠"""
    out = []
    step = size - overlap
    i = 0
    while i < len(text):
        out.append(text[i:i + size])
        if i + size >= len(text):
            break
        i += step
    return out


def chunk_blocks(blocks, size, overlap):
    """标题感知贪心打包：按 block 内空行/换行切段落，凑满 size 即成块"""
    chunks = []
    for text, meta in blocks:
        paras = [p.strip() for p in text.replace("\r\n", "\n").split("\n") if p.strip()]
        cur, cur_len = [], 0
        def emit(parts):
            content = "\n".join(parts).strip()
            if content:
                m = dict(meta)
                chunks.append((content, m))
        for p in paras:
            if len(p) > size:
                emit(cur); cur, cur_len = [], 0
                for piece in split_long(p, size, overlap):
                    chunks.append((piece, dict(meta)))
                continue
            if cur_len + len(p) + 1 > size and cur:
                emit(cur)
                tail = "\n".join(cur)[-overlap:]
                cur, cur_len = ([tail] if overlap > 0 else []), len(tail)
            cur.append(p); cur_len += len(p) + 1
        emit(cur)
    return chunks


# ---------------------------------------------------------------- 嵌入
def embed_texts(texts, embed_url):
    vecs = []
    for i in range(0, len(texts), BATCH):
        part = [t[:MAX_EMBED_CHARS] for t in texts[i:i + BATCH]]
        body = json.dumps({"input": part, "model": "bge"}).encode("utf-8")
        req = urllib.request.Request(
            embed_url.rstrip("/") + "/v1/embeddings", data=body,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            resp = json.loads(r.read().decode("utf-8"))
        items = sorted(resp["data"], key=lambda d: d["index"])
        vecs.extend([d["embedding"] for d in items])
    return vecs


# ---------------------------------------------------------------- 数据面
def db_connect(dsn):
    return psycopg2.connect(dsn)


def to_vec(vec):
    return "[" + ",".join("%.7g" % x for x in vec) + "]"


def cmd_ingest(c, args):
    fmts = [f.strip().lower() for f in c["doc_formats"].split(",") if f.strip()]
    paths = []
    for p in args.path:
        if os.path.isdir(p):
            if not args.recursive:
                sys.exit("[kbctl] %s 是目录，需 --recursive" % p)
            for root, _dirs, files in os.walk(p):
                for fn in files:
                    if fn.rsplit(".", 1)[-1].lower() in fmts:
                        paths.append(os.path.join(root, fn))
        else:
            paths.append(p)
    if not paths:
        sys.exit("[kbctl] 未找到可摄取文件（格式白名单: %s）" % ",".join(fmts))

    conn = db_connect(c["kb_pg_dsn"])
    ok = skipped = failed = 0
    for path in sorted(paths):
        fmt = path.rsplit(".", 1)[-1].lower()
        if fmt not in fmts:
            print("  skip（格式不在白名单）: %s" % path); continue
        try:
            with open(path, "rb") as f:
                sha = hashlib.sha256(f.read()).hexdigest()
            with conn, conn.cursor() as cur:
                cur.execute("SELECT sha256 FROM documents WHERE source_path=%s", (path,))
                row = cur.fetchone()
                if row and row[0] == sha and not getattr(args, "force", False):
                    print("  skip（内容未变）: %s" % path); skipped += 1; continue
                blocks = parse_file(path, fmt)
                chunks = chunk_blocks(blocks, c["chunk_size"], c["chunk_overlap"])
                if not chunks:
                    print("  skip（无可解析文本）: %s" % path); skipped += 1; continue
                title = blocks[0][1].get("heading") or os.path.basename(path)
                texts = [t for t, _m in chunks]
                vecs = embed_texts(texts, c["embed_url"])
                if len(vecs) != len(chunks):
                    raise RuntimeError("嵌入数 %d != 分块数 %d" % (len(vecs), len(chunks)))
                if row:  # 变更：删旧重插（ON DELETE CASCADE 带走 chunks）
                    cur.execute("DELETE FROM documents WHERE source_path=%s", (path,))
                cur.execute(
                    "INSERT INTO documents(source_path, sha256, title, chunk_count) "
                    "VALUES(%s,%s,%s,%s) RETURNING doc_id",
                    (path, sha, title, len(chunks)))
                doc_id = cur.fetchone()[0]
                for idx, ((content, meta), vec) in enumerate(zip(chunks, vecs)):
                    cur.execute(
                        "INSERT INTO chunks(doc_id, chunk_index, content, embedding, meta) "
                        "VALUES(%s,%s,%s,%s::vector,%s)",
                        (doc_id, idx, content, to_vec(vec), json.dumps(meta, ensure_ascii=False)))
            print("  ingested: %s（%d 块）" % (path, len(chunks))); ok += 1
        except Exception as e:
            print("  FAILED: %s → %s" % (path, e)); failed += 1
    print("[kbctl] ingest 完成: 成功 %d / 跳过 %d / 失败 %d" % (ok, skipped, failed))
    sys.exit(1 if failed else 0)


def cmd_list(c, args):
    with db_connect(c["kb_pg_dsn"]) as conn, conn.cursor() as cur:
        cur.execute("SELECT doc_id, source_path, title, chunk_count, ingest_ts, sha256 "
                    "FROM documents ORDER BY doc_id")
        rows = cur.fetchall()
    docs = [{"doc_id": r[0], "source_path": r[1], "title": r[2], "chunks": r[3],
             "ingest_ts": r[4].strftime("%F %T"), "sha8": r[5][:8]} for r in rows]
    if getattr(args, "json", False):
        print(json.dumps(docs, ensure_ascii=False))
        return
    if not rows:
        print("[kbctl] 知识库为空")
        return
    print("%-6s %-14s %-8s %-22s %s" % ("doc_id", "chunks", "sha8", "ingest_ts", "source_path / title"))
    for d in docs:
        print("%-6s %-14d %-8s %-22s %s [%s]" % (
            d["doc_id"], d["chunks"], d["sha8"], d["ingest_ts"], d["source_path"], d["title"]))
    print("[kbctl] 共 %d 篇文档" % len(docs))


def cmd_delete(c, args):
    with db_connect(c["kb_pg_dsn"]) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM documents WHERE source_path=%s RETURNING doc_id", (args.source_path,))
        row = cur.fetchone()
    ok = bool(row)
    if getattr(args, "json", False):
        print(json.dumps({"ok": ok, "doc_id": row[0] if row else None}, ensure_ascii=False))
        return
    print("[kbctl] %s: %s" % ("已删除 doc_id=%s" % row[0] if row else "不存在", args.source_path))


def cmd_rebuild(c, _args):
    """全量强制重灌（忽略 sha 跳过）——解析/分块逻辑升级后用；delete 掉的文档不在台账，需重新 ingest"""
    with db_connect(c["kb_pg_dsn"]) as conn, conn.cursor() as cur:
        cur.execute("SELECT source_path FROM documents ORDER BY doc_id")
        sources = [r[0] for r in cur.fetchall()]
    missing = [s for s in sources if not os.path.exists(s)]
    if missing:
        print("[kbctl] 以下源文件不在原路径，跳过：")
        for s in missing:
            print("  %s" % s)
    targets = [s for s in sources if os.path.exists(s)]
    print("[kbctl] rebuild 强制重灌 %d 篇" % len(targets))
    ns = argparse.Namespace(path=targets, recursive=False, force=True)
    cmd_ingest(c, ns)


def cmd_search(c, args):
    vec = embed_texts([args.query], c["embed_url"])[0]
    with db_connect(c["kb_pg_dsn"]) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT d.source_path, d.title, ch.chunk_index, ch.content, ch.meta, "
            "1 - (ch.embedding <=> %s::vector) AS score "
            "FROM chunks ch JOIN documents d ON d.doc_id = ch.doc_id "
            "ORDER BY ch.embedding <=> %s::vector LIMIT %s",
            (to_vec(vec), to_vec(vec), args.k))
        rows = cur.fetchall()
    hits = [{"source_path": sp, "title": title, "chunk_index": idx,
             "content": content, "meta": meta if isinstance(meta, dict) else json.loads(meta or "{}"),
             "score": round(float(score), 4)}
            for sp, title, idx, content, meta, score in rows]
    if getattr(args, "json", False):
        print(json.dumps(hits, ensure_ascii=False))
        return
    if not hits:
        print("[kbctl] 无命中（空库或全部低分）")
        return
    for i, h in enumerate(hits, 1):
        print("── #%d score=%.4f  %s [%s] chunk#%d %s" % (
            i, h["score"], h["source_path"], h["title"], h["chunk_index"], h["meta"]))
        print("   %s" % h["content"][:200].replace("\n", " ⏎ "))


def main():
    if os.name == "posix":
        import signal
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # 管道截断（| head）时静默退出
    ap = argparse.ArgumentParser(prog="kbctl", description="AgentStackDyno 知识库摄取/管理 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ingest"); p.add_argument("path", nargs="+")
    p.add_argument("-r", "--recursive", action="store_true"); p.set_defaults(fn=cmd_ingest)
    p = sub.add_parser("list"); p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_list)
    p = sub.add_parser("delete"); p.add_argument("source_path")
    p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_delete)
    p = sub.add_parser("rebuild"); p.set_defaults(fn=cmd_rebuild)
    p = sub.add_parser("search"); p.add_argument("query")
    p.add_argument("-k", type=int, default=None)
    p.add_argument("--json", action="store_true"); p.set_defaults(fn=cmd_search)
    args = ap.parse_args()
    c = cfg()
    if args.cmd == "search" and args.k:
        c["topk"] = args.k
        args.k = c["topk"]
    args.fn(c, args)


if __name__ == "__main__":
    main()
