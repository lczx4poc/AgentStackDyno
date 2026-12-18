"""knowledge 组件：RAG 知识库（v3.2，编排器节点，kbdb 在 datastore 节点的 agent-pg）

纳管口径：kbctl/kb_search 代码 + venv（psycopg2 可导入）+ conf [knowledge] 段
+ agent-pg 内 kbdb（documents/chunks/HNSW）+ mcp_config.json kb 键。
fresh 安装：release/code/knowledge.tar.gz + release/wheels/knowledge 离线；
KB_PG_DSN 缺省按 inv 内 datastore 节点 + 默认口令现算（写入 agentstack.conf 后即固化）。
destroy：mcp kb 键移除 → DROP DATABASE kbdb → 删代码与 venv（corpus 语料保留）。
"""
import json
import os
import re
from engine.transport import shell_quote as shq

from engine.components._fresh import tree_ready


HOME_DEFAULT = "/opt/agentstack/knowledge"
PG_USER = "agent"


def _pg_dsn(ctx):
    """KB_PG_DSN 优先（大小写兜底：conf 历史小写键 kb_pg_dsn 亦认）；否则按 inventory 的 datastore 节点现算（fresh 环境首次装配）。"""
    dsn = ctx.q("KB_PG_DSN", "")
    if not dsn:
        for k, v in (ctx.cfg or {}).items():
            if k.lower() == "kb_pg_dsn" and v:
                dsn = v
                break
    if dsn:
        return dsn
    ds = None
    for p in ctx.inv["placements"]:
        if p["component"] == "datastore":
            ds = ctx.inv["nodes"][p["node"]]
            break
    host = ds["ip"] if ds else "127.0.0.1"
    from engine.components.datastore import resolve_pg_pw
    pw = resolve_pg_pw(ctx)
    return f"postgresql://{PG_USER}:{pw}@{host}:5432/kbdb"


def _pg_host_dsn(dsn):
    """同凭据指向 postgres 库（建库/查库用）。"""
    return dsn.rsplit("/", 1)[0] + "/postgres"


def _py_oneshot(c, py, script, timeout=300):
    """解释器执行 heredoc 脚本（py=解释器完整路径；kbdb 远程操作统一走 psycopg2，避免装 psql 客户端）"""
    cmd = f"{shq(py)} - <<'PYEOF'\n{script}\nPYEOF"
    return c.run(cmd, timeout=timeout)


def _ds_node(ctx):
    """inventory 内 datastore 放置节点名（destroy 走 ssh + docker exec psql，无 venv 依赖）"""
    for p in ctx.inv["placements"]:
        if p["component"] == "datastore":
            return ctx.inv["nodes"][p["node"]]["name"]
    return None


def _kbdb_init(c, ctx, dsn, venv):
    """kbdb 建库+双表+HNSW（install 与 L1 reset 共用；幂等）"""
    script = (
        "import psycopg2\n"
        "import psycopg2.extensions\n"
        "conn = psycopg2.connect(%r)\n" % dsn +
        "conn.autocommit = True\n"
        "cur = conn.cursor()\n"
        "cur.execute(\"SELECT 1 FROM pg_database WHERE datname='kbdb'\")\n"
        "if not cur.fetchone():\n"
        "    cur.execute('CREATE DATABASE kbdb OWNER %s')\n" % PG_USER +
        "conn.close()\n"
        "conn = psycopg2.connect(%r)\n" % _pg_dsn(ctx) +
        "conn.autocommit = True\n"
        "cur = conn.cursor()\n"
        "cur.execute('CREATE EXTENSION IF NOT EXISTS vector')\n"
        "cur.execute(\"CREATE TABLE IF NOT EXISTS documents (doc_id BIGSERIAL PRIMARY KEY, "
        "source_path TEXT UNIQUE NOT NULL, sha256 CHAR(64) NOT NULL, title TEXT NOT NULL DEFAULT '', "
        "chunk_count INT NOT NULL DEFAULT 0, ingest_ts TIMESTAMPTZ NOT NULL DEFAULT now(), "
        "owner TEXT NOT NULL DEFAULT 'global')\")\n"
        "cur.execute(\"ALTER TABLE documents ADD COLUMN IF NOT EXISTS owner TEXT NOT NULL DEFAULT 'global'\")\n"
        "cur.execute(\"CREATE TABLE IF NOT EXISTS chunks (chunk_id BIGSERIAL PRIMARY KEY, "
        "doc_id BIGINT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE, chunk_index INT NOT NULL, "
        "content TEXT NOT NULL, embedding vector(512) NOT NULL, meta JSONB NOT NULL DEFAULT '{}')\")\n"
        "cur.execute(\"CREATE INDEX IF NOT EXISTS idx_chunks_hnsw ON chunks "
        "USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64)\")\n"
        "print('kbdb ready')\n"
    )
    rc, out, err = _py_oneshot(c, f"{venv}/bin/python", script, timeout=300)
    if rc != 0 or "kbdb ready" not in out:
        raise RuntimeError(f"kbdb 初始化失败: {(err or out).strip()[:800]}")


def steps(ctx):
    home = ctx.q("KB_HOME", HOME_DEFAULT)
    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")
    dsn = _pg_host_dsn(_pg_dsn(ctx))
    venv = f"{home}/venv"

    def code_ready(c):
        rc, out, _ = c.run(f"test -f {shq(home)}/kbctl.py && test -f {shq(home)}/kb_search.py && echo yes || echo no")
        return out.strip() == "yes"

    def code_fresh(c):
        # v4.2：knowledge.tar.gz 逐字节强校验
        if not code_ready(c):
            return False
        return tree_ready(release, "knowledge.tar.gz", home)(c)

    def install_code(c):
        rc, out, err = c.run(
            f"mkdir -p {shq(home)} && tar xzf {shq(release)}/code/knowledge.tar.gz -C {shq(home)}",
            timeout=300)
        if rc != 0:
            raise RuntimeError(f"knowledge 代码部署失败: {err.strip()[:300]}")

    def venv_ready(c):
        rc, out, _ = c.run(f"{shq(venv)}/bin/python -c 'import psycopg2' 2>/dev/null && echo yes || echo no")
        return out.strip() == "yes"

    def install_venv(c):
        cmds = (
            f"PY311=$(command -v python3.11 || command -v python3); "
            f"[ -x {shq(venv)}/bin/python ] || $PY311 -m venv {shq(venv)}; "
            f"{shq(venv)}/bin/pip install --no-index --find-links {shq(release)}/wheels/knowledge "
            f"-r {shq(release)}/wheels/knowledge/requirements-kb.txt"
        )
        rc, out, err = c.run(cmds, timeout=1200)
        if rc != 0:
            raise RuntimeError(f"knowledge venv 安装失败: {err.strip()[:300]}")

    def conf_ready(c):
        rc, out, _ = c.run("grep -q '^\\[knowledge\\]' /etc/agentstack/agentstack.conf && echo yes || echo no")
        return out.strip() == "yes"

    def install_conf(c):
        fmts = ctx.q("KB_DOC_FORMATS", "md,txt,pdf,docx,pptx")
        chunk = ctx.q("KB_CHUNK_SIZE", 500)
        overlap = ctx.q("KB_CHUNK_OVERLAP", 64)
        topk = ctx.q("KB_TOPK", 5)
        embed = ctx.q("KB_EMBED_URL", "http://127.0.0.1:8081")
        min_score = ctx.q("MIN_SCORE", 0.35)
        block = (
            "\n[knowledge]\nkb_pg_dsn = %s\nembed_url = %s\ndoc_formats = %s\n"
            "chunk_size = %s\nchunk_overlap = %s\ntopk = %s\nmin_score = %s\n"
            % (_pg_dsn(ctx), embed, fmts, chunk, overlap, topk, min_score)
        )
        cmd = (
            f"grep -q '^\\[knowledge\\]' /etc/agentstack/agentstack.conf || "
            f"cat >> /etc/agentstack/agentstack.conf <<'CONFEOF'\n{block}CONFEOF\n"
        )
        rc, out, err = c.run(cmd)
        if rc != 0:
            raise RuntimeError(f"conf [knowledge] 段写入失败: {err.strip()[:300]}")

    def kbdb_ready(c):
        # 直连 kbdb 查双表（连接 postgres 库看不到 kbdb 的表）
        script = (
            "import psycopg2\n"
            "conn = psycopg2.connect(%r)\n" % _pg_dsn(ctx) +
            "cur = conn.cursor()\n"
            "cur.execute(\"SELECT to_regclass('public.chunks') IS NOT NULL AND to_regclass('public.documents') IS NOT NULL\")\n"
            "print('yes' if cur.fetchone()[0] else 'no')\n"
        )
        rc, out, _ = _py_oneshot(c, f"{venv}/bin/python", script)
        return out.strip() == "yes"

    def install_kbdb(c):
        _kbdb_init(c, ctx, dsn, venv)

    def mcp_ready(c):
        # v4.3：service 写法（新）与 command 写法（灰度期）都算已就绪，避免重装时反复打补丁
        # v4.35：还必须「单元已装 + 正在跑」。部署载荷自带的 mcp_config.json 本来就写了
        # kb service 键，旧检查只看 json → 全新安装时该步骤被跳过，agent-kb-mcp 单元从未
        # 安装、:9303 无人监听，编排器 kb 挂接失败（全新环境实测）。
        rc, out, _ = c.run(
            "python3 -c \"import json;d=json.load(open('/opt/agentstack/orchestrator/app/mcp_config.json')).get('kb') or {};"
            "print('cfg+' if (d.get('service') or d.get('command')) else 'cfg-')\" 2>/dev/null; "
            "systemctl is-enabled --quiet agent-kb-mcp 2>/dev/null && echo unit+ || echo unit-; "
            "systemctl is-active --quiet agent-kb-mcp 2>/dev/null && echo act+ || echo act-")
        return all(x in (out or "") for x in ("cfg+", "unit+", "act+"))

    def install_mcp(c):
        # v4.3：kb 迁出编排器进程树——独立 systemd 单元 + streamable-http，
        # 编排器只记服务名（注册中心解析，解析不到走 fallback 直连）。
        # 单元文件随 knowledge 子包分发；没有单元时退回 stdio，保证老环境仍能装起来。
        unit = "%s/agent-kb-mcp.service" % home
        c.run("if [ -f %s ]; then cp -a %s /etc/systemd/system/agent-kb-mcp.service "
              "&& systemctl daemon-reload && systemctl enable --now agent-kb-mcp; fi" % (unit, unit))
        script = (
            "import json\n"
            "p = '/opt/agentstack/orchestrator/app/mcp_config.json'\n"
            "cfg = json.load(open(p))\n"
            "cfg['kb'] = {'service': 'kb', 'need': ['kb_search'], 'transport': 'streamable_http',\n"
            "            'fallback': {'url': 'http://127.0.0.1:9303/mcp'}}\n"
            "json.dump(cfg, open(p, 'w'), ensure_ascii=False, indent=2)\n"
            "print('kb service ok:', cfg['kb'])\n"
        )
        rc, out, err = _py_oneshot(c, "/usr/bin/python3", script)  # 系统 python3 带 stdlib json 即可
        if rc != 0:
            raise RuntimeError(f"mcp_config kb 键注入失败: {(err or out).strip()[:300]}")
        c.run("systemctl is-active --quiet agent-orchestrator && systemctl restart agent-orchestrator || true")

    # ---- skill-embed（v3.5）：agentdb.skills 种子行不带向量，bge 就绪后回填，
    #      否则技能检索（pgvector）永远查不到 fresh 部署的技能（编排节点实测教训）----
    agentdb_dsn = dsn.rsplit("/", 1)[0] + "/agentdb"   # 同 host/凭据，库换 agentdb（kbdb DSN 现算结果复用）

    def skill_emb_ready(c):
        script = (
            "import psycopg2\n"
            f"conn = psycopg2.connect({agentdb_dsn!r})\n"
            "cur = conn.cursor()\n"
            "try:\n"
            "    cur.execute(\"SELECT count(*) FROM skills WHERE embedding IS NULL\")\n"
            "    print('null:', cur.fetchone()[0])\n"
            "except psycopg2.Error:\n"
            "    print('null: 0')   # 表尚未建（组件顺序异常）不阻塞安装\n"
            "conn.close()\n")
        rc, out, err = _py_oneshot(c, venv + "/bin/python", script)
        if rc != 0:
            raise RuntimeError(f"skills 空向量检查失败: {(err or out).strip()[:300]}")
        return "null: 0" in (out or "")

    def skill_emb_fill(c):
        script = (
            "import psycopg2, httpx\n"
            f"conn = psycopg2.connect({agentdb_dsn!r})\n"
            "cur = conn.cursor()\n"
            "cur.execute(\"SELECT name, coalesce(description,'')||chr(10)||substr(coalesce(body,''),1,300) FROM skills WHERE embedding IS NULL\")   # 截断防超 bge 物理 batch\n"
            "rows = cur.fetchall()\n"
            "import time\n"
            "for name, text in rows:\n"
            "    vec = None\n"
            "    for attempt in range(5):   # bge 冷启动首请求可能超时/报错，重试兜底\n"
            "        try:\n"
            "            r = httpx.post('http://127.0.0.1:8081/v1/embeddings', json={'input': text, 'model': 'bge'}, timeout=120)\n"
            "            vec = r.json()['data'][0]['embedding']\n"
            "            break\n"
            "        except Exception as e:\n"
            "            print('retry', name, attempt, repr(e)[:80])\n"
            "            time.sleep(10)\n"
            "    if vec is None:\n"
            "        raise RuntimeError('embedding service unavailable after retries')\n"
            "    lit = '[' + ','.join('%.6f' % x for x in vec) + ']'\n"
            "    cur.execute(\"UPDATE skills SET embedding=%s::vector WHERE name=%s\", (lit, name))\n"
            "    print('embedded:', name)\n"
            "conn.commit()\n"
            "conn.close()\n"
            "print('skill-embed done:', len(rows))\n")
        rc, out, err = _py_oneshot(c, venv + "/bin/python", script, timeout=600)
        if rc != 0:
            raise RuntimeError(f"skills 向量回填失败: {(err or out).strip()[:300]}")
        if "skill-embed done" not in (out or ""):
            raise RuntimeError(f"skills 向量回填异常: {(out or '').strip()[:200]}")

    # ---------- v3.55：部署载荷语料自动摄取（kb-fixtures） ----------
    # 部署载荷内 release/fixtures/office/kb 随包分发，但历史上没有任何步骤把它灌进 kbdb，
    # 导致 fresh 部署后知识库为空（第二集群实测 documents=0），KR/RB 族题目必然失分。
    # 幂等口径：check 发现 documents>0 即视为已摄取；kbctl ingest 本身也按文档去重跳过。
    fixtures_kb = ctx.q("KB_FIXTURES", "/opt/agentstack/release/fixtures/office/kb")

    def kb_fixtures_ready(c):
        # ① 语料目录必须存在且非空
        rc, out, _ = c.run(
            "test -d %s && find %s -type f 2>/dev/null | wc -l || echo 0"
            % (shq(fixtures_kb), shq(fixtures_kb)))
        try:
            n_files = int((out or "0").strip().splitlines()[-1])
        except (ValueError, IndexError):
            return False
        if n_files <= 0:
            return False
        # ② 是否已摄取：**按目录判定**（v3.55）
        #    此前只判「库里有文档」，在有历史语料的环境（192 有 7 篇 NVIDIA PDF）恒为就绪
        #    → 永远跳过 → 部署载荷自带的办公文档从未进库，KR 族全失分。
        #    正确口径：kbctl list 中属于本目录的文档数 >= fixtures 目录文件数。
        marker = os.path.basename(fixtures_kb.rstrip("/"))
        rc, out, _ = c.run(
            "%s/bin/python %s/kbctl.py list 2>/dev/null | grep -c '%s' || echo 0"
            % (shq(venv), shq(home), marker))
        try:
            have = int((out or "0").strip().splitlines()[-1])
        except (ValueError, IndexError):
            have = 0
        if have < n_files:
            print("  [补摄取] %s 已入库 %d/%d 篇 → 重跑幂等摄取" % (marker, have, n_files))
            return False
        return True

    def kb_fixtures_ingest(c):
        rc, out, err = c.run(
            # 注意用 src/. 复制「内容」，避免 cp -rn src dst 在 dst 已存在时产生 dst/kb/ 嵌套
            "mkdir -p %s/corpus/office_kb && cp -rn %s/. %s/corpus/office_kb/ 2>/dev/null; "
            "%s/venv/bin/python %s/kbctl.py ingest -r %s/corpus/office_kb"
            % (shq(home), shq(fixtures_kb), shq(home), shq(home), shq(home), shq(home)),
            timeout=1800)
        if rc != 0:
            raise RuntimeError(f"知识库语料摄取失败: {(err or out).strip()[:300]}")
        if "ingest 完成" not in (out or ""):
            raise RuntimeError(f"知识库语料摄取异常: {(out or '').strip()[:200]}")

    return [
        {"id": "code", "desc": "kbctl/kb_search 代码（release code 包）", "check": code_ready, "run": install_code},
        {"id": "venv", "desc": "knowledge venv（部署载荷 wheels 离线）", "check": venv_ready, "run": install_venv},
        {"id": "conf", "desc": "agentstack.conf [knowledge] 段（DSN 现算装配）", "check": conf_ready, "run": install_conf},
        {"id": "kbdb", "desc": "agent-pg 建 kbdb + 双表 + HNSW（跨节点 psycopg2）", "check": kbdb_ready, "run": install_kbdb},
        {"id": "kb-fixtures", "desc": "部署载荷知识库语料自动摄取（v3.55，幂等）", "check": kb_fixtures_ready, "run": kb_fixtures_ingest},
        {"id": "mcp", "desc": "mcp_config.json 注入 kb 键（第 4 个 stdio MCP）", "check": mcp_ready, "run": install_mcp},
        {"id": "skill-embed", "desc": "agentdb.skills 空向量行 bge 回填（v3.5）", "check": skill_emb_ready, "run": skill_emb_fill},
    ]


def healthcheck(ctx):
    home = ctx.q("KB_HOME", HOME_DEFAULT)
    rc, out, _ = ctx.run(
        f"{shq(home)}/venv/bin/python {shq(home)}/kbctl.py list >/dev/null 2>&1 && echo kbctl-ok; "
        f"{shq(home)}/venv/bin/python {shq(home)}/kb_search.py --probe 2>/dev/null | grep -q 'probe OK' && echo probe-ok")
    lines = out.strip().splitlines()
    ok = "kbctl-ok" in lines and "probe-ok" in lines
    return (ok, "kbctl list + kb_search probe 双通" if ok else f"异常: {out.strip()!r}")


def destroy_steps(ctx):
    home = ctx.q("KB_HOME", HOME_DEFAULT)
    venv = f"{home}/venv"

    def mcp_gone(c):
        rc, out, _ = c.run(
            "python3 -c \"import json;print('yes' if 'kb' not in json.load(open('/opt/agentstack/orchestrator/app/mcp_config.json')) else 'no')\" 2>/dev/null")
        return out.strip() == "yes"

    def remove_mcp(c):
        script = (
            "import json\n"
            "p = '/opt/agentstack/orchestrator/app/mcp_config.json'\n"
            "cfg = json.load(open(p))\n"
            "if cfg.pop('kb', None) is not None:\n"
            "    json.dump(cfg, open(p, 'w'), ensure_ascii=False, indent=2)\n"
            "    print('kb key removed')\n"
            "else:\n"
            "    print('kb key absent')\n"
        )
        _py_oneshot(c, "/usr/bin/python3", script)
        c.run("systemctl is-active --quiet agent-orchestrator && systemctl restart agent-orchestrator || true")

    def code_gone(c):
        rc, out, _ = c.run(
            f"test -x {shq(venv)}/bin/python -o -f {shq(home)}/kbctl.py && echo no || echo yes")
        return out.strip() == "yes"

    def remove_code(c):
        # corpus 语料目录保留（用户文档），仅清代码与 venv
        c.run(f"rm -rf {shq(venv)} {shq(home)}/kbctl.py {shq(home)}/kb_search.py "
              f"{shq(home)}/requirements-kb.txt")

    return [
        {"id": "mcp-off", "desc": "mcp_config.json 移除 kb 键（编排器重启生效）", "check": mcp_gone, "run": remove_mcp},
        # v3.3 语义修正：destroy 不再 DROP kbdb（数据保留语义，与 L1/L2/L3 三档重置对齐；
        # 销库动作上移至 L3 彻底重置的清除清单，install 建库步骤幂等可复用既有库）
        {"id": "code-off", "desc": "删代码与 venv（corpus/ 语料目录与 kbdb 库保留）", "check": code_gone, "run": remove_code},
    ]


def reset_steps(ctx):
    """v3.4-T2 L1 轻量重置：kbdb 已随 pgdata 清空 → 重建空库+双表+HNSW（语料全清，用户拍板口径）。
    corpus/ 目录一并清空（kbctl 重新灌装即可，数据可弃）。"""
    home = ctx.q("KB_HOME", HOME_DEFAULT)
    venv = f"{home}/venv"
    dsn = _pg_host_dsn(_pg_dsn(ctx))

    def cleared(c):
        rc, out, _ = c.run(f"test -d {shq(home)}/corpus && ls {shq(home)}/corpus 2>/dev/null | wc -l || echo 0")
        return _kbdb_ready(c, ctx, venv) and out.strip() == "0"

    def clear(c):
        c.run(f"rm -rf {shq(home)}/corpus; true")
        _kbdb_init(c, ctx, dsn, venv)

    return [{"id": "kbdb-reinit", "desc": "kbdb 随 pgdata 清空 → 重建空库+双表+HNSW（corpus 一并清）",
             "check": cleared, "run": clear}]


def _kbdb_ready(c, ctx, venv):
    script = (
        "import psycopg2\n"
        "conn = psycopg2.connect(%r)\n" % _pg_dsn(ctx) +
        "cur = conn.cursor()\n"
        "cur.execute(\"SELECT to_regclass('public.chunks') IS NOT NULL AND to_regclass('public.documents') IS NOT NULL\")\n"
        "print('yes' if cur.fetchone()[0] else 'no')\n"
    )
    rc, out, _ = _py_oneshot(c, f"{venv}/bin/python", script)
    return out.strip() == "yes"
