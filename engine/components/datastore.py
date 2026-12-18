"""datastore 组件：agent-PG（pgvector:pg16）+ Redis 7（数据节点，docker 单容器直跑，数据 bind 到 /opt/agentstack/data）

纳管口径：容器 Up + pg_isready + redis ping 即满足；fresh 环境用发行镜像重建（数据 bind 持久化）。
destroy：删容器、数据卷保留（重置语义中数据处置显式声明）。
"""
import os
import shlex
import time
from engine.transport import shell_quote as shq
from engine.pull import images_step


def _img(ctx, key, default):
    return ctx.q(key, default)


def _containers_up(c):
    rc, out, _ = c.run("docker ps --format '{{.Names}}' | grep -cx -E 'agent-pg|agent-redis'")
    return out.strip() == "2"


def _pg_ready(c):
    # v4.35：fresh 环境首次 initdb 后 PG 需数秒才 accepting；单次探测会让
    # "containers 刚 Up、pg 还在初始化"的窗口误判 FAIL（全新环境安装实测）。改为 60s 轮询。
    rc, out, _ = c.run(
        "for i in $(seq 1 60); do "
        "docker ps --format '{{.Names}}' | grep -qx agent-pg || { echo NOPG; break; }; "
        "docker exec agent-pg pg_isready -U agent 2>&1 | grep -q 'accepting connections' "
        "&& { echo PGRDY; break; }; sleep 1; done; true")
    return "PGRDY" in (out or "")


def _redis_ready(c):
    rc, out, _ = c.run(
        "for i in $(seq 1 60); do "
        "docker ps --format '{{.Names}}' | grep -qx agent-redis || { echo NORD; break; }; "
        "[ \"$(docker exec agent-redis redis-cli ping 2>/dev/null)\" = PONG ] "
        "&& { echo RDRDY; break; }; sleep 1; done; true")
    return "RDRDY" in (out or "")


def _start_containers(c, pg_img, rd_img, pg_pw, data_root):
    cmds = (
        f"docker rm -f agent-pg agent-redis 2>/dev/null; mkdir -p {data_root}/pgdata {data_root}/initdb {data_root}/redisdata; "
        f"docker run -d --name agent-pg --restart always -p 5432:5432 "
        f"-e POSTGRES_USER=agent -e POSTGRES_PASSWORD={shq(pg_pw)} -e POSTGRES_DB=agentdb "
        f"-v {data_root}/pgdata:/var/lib/postgresql/data -v {data_root}/initdb:/docker-entrypoint-initdb.d "
        f"{shq(pg_img)} && "
        f"docker run -d --name agent-redis --restart always -p 6379:6379 "
        f"-v {data_root}/redisdata:/data {shq(rd_img)}"
    )
    rc, out, err = c.run(cmds, timeout=900)
    if rc != 0:
        raise RuntimeError(f"容器启动失败: {err.strip()[:300]}")


def _create_litellm_db(c):
    # LiteLLM Prisma 需要独立业务库；agent 为超级用户，docker exec 本地信任免密
    rc, out, err = c.run("docker exec agent-pg psql -U agent -d postgres -c 'CREATE DATABASE litellm OWNER agent'")
    if rc != 0 and "already exists" not in (out or ""):
        raise RuntimeError(f"创建 litellm 库失败: {(err or out).strip()[:200]}")



CONF_PATH = os.environ.get("AGENTSTACK_CONF", "/etc/agentstack/agentstack.conf")
MCP_ENVF = "/etc/agentstack/mcp-services.env"


def _conf_sections():
    import configparser
    cp = configparser.ConfigParser()
    cp.optionxform = str
    try:
        cp.read(CONF_PATH, encoding="utf-8")
    except Exception:
        return {}
    return {sec: dict(cp[sec]) for sec in cp.sections()}


def _pw_from_dsn(dsn):
    """postgresql://user:pw@host:port/db -> pw（形态不符返回空串）。"""
    try:
        rest = dsn.split("://", 1)[1]
        cred = rest.rsplit("@", 1)[0]
        return cred.split(":", 1)[1]
    except Exception:
        return ""


def resolve_pg_pw(ctx):
    """PG 超级用户口令。v4.35 起代码内不再保留任何静态默认口令。"""
    pw = ctx.q("PG_PASSWORD", "") or ""
    if pw:
        return pw
    for _sec, kv in _conf_sections().items():
        if kv.get("PG_PASSWORD"):
            return kv["PG_PASSWORD"]
        for _k, _v in kv.items():
            if _k.lower().endswith("dsn") and isinstance(_v, str) and "://" in _v:
                cand = _pw_from_dsn(_v)
                if len(cand) >= 16:
                    return cand
    raise RuntimeError(
        "conf 缺少 PG_PASSWORD：部署载荷内不再保留静态默认口令。请确认 "
        + CONF_PATH + " 的 [datastore] 段有 PG_PASSWORD，或有可反解口令的 *_dsn")


def resolve_ro_pw(ctx):
    """agent_ro 只读口令；取不到时返回空串（调用方跳过只读角色管理并告警）。"""
    pw = ctx.q("PG_RO_PASSWORD", "") or ""
    if pw:
        return pw
    for kv in _conf_sections().values():
        if kv.get("PG_RO_PASSWORD"):
            return kv["PG_RO_PASSWORD"]
    try:
        for line in open(MCP_ENVF, encoding="utf-8"):
            line = line.strip()
            if line.startswith("PG_RO_PASSWORD="):
                return line.split("=", 1)[1]
            if line.startswith("PG_MCP_DSN="):
                cand = _pw_from_dsn(line.split("=", 1)[1])
                if cand:
                    return cand
    except OSError:
        pass
    return ""

def steps(ctx):
    pg_img = _img(ctx, "PG_IMAGE", "docker.1ms.run/pgvector/pgvector:pg16")
    rd_img = _img(ctx, "REDIS_IMAGE", "docker.1ms.run/redis:7-alpine")
    pg_pw = resolve_pg_pw(ctx)
    data_root = ctx.q("DATA_ROOT", "/opt/agentstack/data")

    # ---- agentdb 业务 schema 种子（v3.5 fresh/all-in-one 修复）----
    rel_dir = ctx.q("RELEASE_DIR", "/opt/agentstack/release")
    seed_path = rel_dir + "/conf/seed_agentdb.sql"
    ro_pw = resolve_ro_pw(ctx)

    def _seed_file_exists(c):
        rc, out, _ = c.run(f"test -f {shq(seed_path)} && echo yes || echo no")
        return out.strip() == "yes"

    def agentdb_ready(c):
        # 无种子文件视为就绪（旧包兼容，不阻塞安装）
        if not _seed_file_exists(c):
            return True
        rc, out, _ = c.run("docker exec agent-pg psql -U agent -d agentdb -tAc \""
                           "SELECT count(*) FROM information_schema.tables "
                           "WHERE table_schema='public' AND table_name IN ('skills','orders','products')\"")
        if out.strip() != "3":
            return False
        rc, out, _ = c.run("docker exec agent-pg psql -U agent -d agentdb -tAc \""
                           "SELECT 1 FROM pg_roles WHERE rolname='agent_ro'\"")
        if out.strip() != "1":
            return False
        # ---- v3.55 种子完整性（升级路径补种）----
        # 只判「表存在」会导致升级环境永远跳过种子，新增技能/表结构永不落库。
        # 口径：skills 表行数 < 种子文件里的 INSERT 条数 → 判未就绪（种子幂等，可安全重跑）。
        rc, out, _ = c.run("grep -c 'INSERT INTO skills' %s 2>/dev/null || echo 0" % shq(seed_path))
        try:
            want = int((out or "0").strip().splitlines()[-1])
        except (ValueError, IndexError):
            want = 0
        if want > 0:
            rc, out, _ = c.run("docker exec agent-pg psql -U agent -d agentdb -tAc \""
                               "SELECT count(*) FROM skills\"")
            try:
                have = int((out or "0").strip().splitlines()[-1])
            except (ValueError, IndexError):
                have = 0
            if have < want:
                print("  [补种] skills 表 %d 行 < 种子 %d 条 → 重跑幂等种子" % (have, want))
                return False
        return True

    def seed_agentdb(c):
        rc, out, err = c.run(f"docker exec -i agent-pg psql -U agent -d agentdb -q -v ON_ERROR_STOP=1 < {shq(seed_path)}")
        if rc != 0:
            raise RuntimeError(f"agentdb 种子应用失败: {(err or out).strip()[:300]}")
        rc, out, _ = c.run("docker exec agent-pg psql -U agent -d agentdb -tAc \""
                           "SELECT 1 FROM pg_roles WHERE rolname='agent_ro'\"")
        if not ro_pw:
            # 口令未知时不猜测、不落静态串：只读角色保持原状，pg MCP 侧会从
            # /etc/agentstack/mcp-services.env 取同一口令，不影响运行
            print("  [warn] 未取到 agent_ro 口令，跳过只读角色管理（pg MCP 走 env 文件）")
        elif out.strip() != "1":
            rc, out, err = c.run(f"docker exec agent-pg psql -U agent -d postgres -c \""
                                 f"CREATE ROLE agent_ro WITH LOGIN PASSWORD '{ro_pw}'\"")
            if rc != 0 and "already exists" not in (out or ""):
                raise RuntimeError(f"创建 agent_ro 失败: {(err or out).strip()[:200]}")
        else:
            c.run(f"docker exec agent-pg psql -U agent -d postgres -qc \""
                  f"ALTER ROLE agent_ro WITH LOGIN PASSWORD '{ro_pw}'\"")
        rc, out, err = c.run(
            "docker exec agent-pg psql -U agent -d agentdb -c \""
            "GRANT CONNECT ON DATABASE agentdb TO agent_ro; "
            "GRANT USAGE ON SCHEMA public TO agent_ro; "
            "GRANT SELECT ON ALL TABLES IN SCHEMA public TO agent_ro; "
            "GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO agent_ro;\"")
        if rc != 0:
            raise RuntimeError(f"agent_ro 授权失败: {(err or out).strip()[:300]}")
        # v3.7：agent_ro 敏感表收权（GRANT SELECT ALL 会覆盖既有表；逐表判存幂等。
        # users/login_sessions 若尚不存在，由 portal auth_bootstrap 新建——PG 新表默认对其他角色无权限，天然收权）
        rc, out, err = c.run(
            "docker exec agent-pg psql -U agent -d agentdb -q -v ON_ERROR_STOP=1 -c \""
            "DO \$\$ DECLARE t text; BEGIN "
            "FOREACH t IN ARRAY ARRAY['users','login_sessions','model_endpoints','ssh_hosts'] LOOP "
            "IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='public' AND table_name=t) THEN "
            "EXECUTE format('REVOKE SELECT ON public.%I FROM agent_ro', t); END IF; "
            "END LOOP; END \$\$;\"")
        if rc != 0:
            raise RuntimeError(f"agent_ro 敏感表收权失败: {(err or out).strip()[:300]}")


    def run_containers(c):
        _start_containers(c, pg_img, rd_img, pg_pw, data_root)

    def litellm_db_ready(c):
        rc, out, _ = c.run("docker exec agent-pg psql -U agent -d postgres -tAc \"SELECT 1 FROM pg_database WHERE datname='litellm'\"")
        return out.strip() == "1"

    # ---- v3.8：agentdb_main（编排器 conf pg_dsn 指向）建库+种子（修 conf 与组件命名错位） ----
    def main_db_ready(c):
        rc, out, _ = c.run("docker exec agent-pg psql -U agent -d postgres -tAc \"SELECT 1 FROM pg_database WHERE datname='agentdb_main'\"")
        return out.strip() == "1"

    def create_main_db(c):
        rc, out, err = c.run("docker exec agent-pg psql -U agent -d postgres -c 'CREATE DATABASE agentdb_main OWNER agent'")
        if rc != 0 and "already exists" not in (out or ""):
            raise RuntimeError(f"创建 agentdb_main 失败: {(err or out).strip()[:200]}")

    def main_schema_ready(c):
        if not _seed_file_exists(c):
            return True
        rc, out, _ = c.run("docker exec agent-pg psql -U agent -d agentdb_main -tAc \""
                           "SELECT count(*) FROM information_schema.tables "
                           "WHERE table_schema='public' AND table_name IN ('skills','orders','products','model_endpoints')\"")
        try:
            return int((out or "0").strip()) >= 4
        except ValueError:
            return False

    def seed_main_db(c):
        rc, out, err = c.run(f"docker exec -i agent-pg psql -U agent -d agentdb_main -q -v ON_ERROR_STOP=1 < {shq(seed_path)}")
        if rc != 0:
            raise RuntimeError(f"agentdb_main 种子应用失败: {(err or out).strip()[:300]}")

    # v4.1：结构台账 + 审计表（只针对 agentdb——它是 datastore 自己的库；
    # kbdb/agentdb_rag 由各自组件的安装流程登记，避免在这里越权建表）
    def schema_migrated(c):
        # v4.35：migrate 的目标库来自 conf 的 [orchestrator] pg_dsn（All-in-One 与现役
        # 环境都是 agentdb_main），旧实现固定查 agentdb 库 → run_migrate 成功但复查恒 FAIL
        # （全新环境安装实测：4 个版本已 apply，检查却查无表）。这里改为先按 migrate 的
        # 同一解析链取库名，再查表，避免两处口径漂移。
        rc, out, _ = c.run(
            "cd /opt/agentstack && python3 -c \"from engine import migrate as m;"
            "print(m.parse_dsn(m.dsn_for('agentdb', m.DEFAULT_CONF))['dbname'])\" 2>/dev/null | tail -1")
        dbn = (out or "").strip().splitlines()
        dbn = dbn[-1].strip() if dbn else ""
        if not dbn or " " in dbn or "/" in dbn:
            dbn = "agentdb"
        rc, out2, _ = c.run(
            "docker exec agent-pg psql -U agent -d %s -tAc "
            "\"SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema='public' AND table_name IN "
            "('schema_version','ops_audit','config_change')\"" % shq(dbn))
        return (out2 or "").strip() == "3"

    def run_migrate(c):
        pw = ctx.q("PG_PASSWORD", "")
        env = ("PG_PASSWORD=%s " % shq(pw)) if pw else ""
        rc, out, err = c.run(
            "cd /opt/agentstack && %spython3 -m engine.migrate baseline --at 0001 --db agentdb && "
            "cd /opt/agentstack && %spython3 -m engine.migrate apply --db agentdb" % (env, env),
            timeout=900)
        if rc != 0:
            raise RuntimeError("结构迁移失败: %s" % (err or out).strip()[:300])

    return [
        images_step(ctx, [pg_img, rd_img]),
        {"id": "containers", "desc": "agent-pg / agent-redis 容器运行", "check": _containers_up, "run": run_containers},
        {"id": "pg", "desc": "PG 接受连接", "check": _pg_ready, "run": lambda c: c.run("docker start agent-pg")},
        {"id": "redis", "desc": "Redis PONG", "check": _redis_ready, "run": lambda c: c.run("docker start agent-redis")},
        {"id": "litellm-db", "desc": "创建 litellm 业务库（gateway Prisma 用）", "check": litellm_db_ready, "run": _create_litellm_db},
        {"id": "agentdb-schema", "desc": "agentdb 业务 schema 种子（skills/orders/products）+ agent_ro（v3.5）", "check": agentdb_ready, "run": seed_agentdb},
        {"id": "agentdb-main-db", "desc": "创建 agentdb_main（编排器 pg_dsn 指向；v3.8 对齐 conf）", "check": main_db_ready, "run": create_main_db},
        {"id": "agentdb-main-schema", "desc": "agentdb_main 同步业务 schema 种子（v3.8）", "check": main_schema_ready, "run": seed_main_db},
        {"id": "schema-version", "desc": "agentdb 结构台账 + 审计表（v4.1 migrate apply）", "check": schema_migrated, "run": run_migrate},
    ]


def healthcheck(ctx):
    rc, out, _ = ctx.run("docker exec agent-pg pg_isready -U agent; docker exec agent-redis redis-cli ping; ss -tln | grep -c -E ':(5432|6379) '")
    lines = out.strip().splitlines()
    ok = len(lines) >= 3 and "accepting connections" in lines[0] and lines[1].strip() == "PONG" and lines[2].strip().isdigit() and int(lines[2]) >= 2
    return (ok, "pg_isready + PONG + 双端口监听" if ok else f"异常: {out.strip()!r}")


def destroy_steps(ctx):
    def gone(c):
        rc, out, _ = c.run("docker ps -a --format '{{.Names}}' | grep -cx -E 'agent-pg|agent-redis'")
        return out.strip() == "0"

    def remove(c):
        c.run("docker rm -f agent-pg agent-redis")

    return [{"id": "containers-off", "desc": "删除 agent-pg / agent-redis 容器（/opt/agentstack/data 数据保留）",
             "check": gone, "run": remove}]


def reset_steps(ctx):
    """v3.4-T2 L1 轻量重置：数据面全清（数据观纪律：旧数据直接删）→ 空库重建。
    pgdata/redisdata 物理删除，容器重建（POSTGRES_DB=agentdb 随首启重建）+ litellm 库重建。
    上层业务（gateway/orchestrator/knowledge）在各自 reset_steps 中重建 schema。"""
    pg_img = _img(ctx, "PG_IMAGE", "docker.1ms.run/pgvector/pgvector:pg16")
    rd_img = _img(ctx, "REDIS_IMAGE", "docker.1ms.run/redis:7-alpine")
    pg_pw = resolve_pg_pw(ctx)
    data_root = ctx.q("DATA_ROOT", "/opt/agentstack/data")

    def wiped(c):
        rc, out, _ = c.run("docker ps -a --format '{{.Names}}' | grep -cx -E 'agent-pg|agent-redis'")
        gone = out.strip() == "0"
        rc2, out2, _ = c.run(f"ls {data_root}/pgdata 2>/dev/null | wc -l")
        return gone and out2.strip() == "0"

    def wipe(c):
        c.run("docker rm -f agent-pg agent-redis 2>/dev/null; true")
        c.run(f"rm -rf {shq(data_root)}/pgdata {shq(data_root)}/redisdata")

    def recreated(c):
        rc, out, _ = c.run("docker exec agent-pg psql -U agent -d postgres -tAc "
                           "\"SELECT 1 FROM pg_database WHERE datname='litellm'\"")
        return _containers_up(c) and _pg_ready(c) and _redis_ready(c) and out.strip() == "1"

    def recreate(c):
        _start_containers(c, pg_img, rd_img, pg_pw, data_root)
        # 空 pgdata 首启要 initdb（10~30s），等待 PG/redis 就绪再建 litellm 库（T2 第二集群实测竞态修正）
        deadline = time.time() + 120
        while True:
            if _pg_ready(c) and _redis_ready(c):
                break
            if time.time() >= deadline:
                raise RuntimeError("重建后 agent-pg/agent-redis 120s 未就绪")
            time.sleep(5)
        _create_litellm_db(c)

    return [
        {"id": "wipe", "desc": "清空业务数据（pgdata/redisdata 物理删除）", "check": wiped, "run": wipe},
        {"id": "recreate", "desc": "重建 agent-pg/agent-redis（空数据）+ litellm 库", "check": recreated, "run": recreate},
    ]
