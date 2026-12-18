"""tracing 组件：Langfuse v4 观测栈（观测节点，六容器整体单组件，内嵌 compose 编排）

粒度决议：web/worker/PG17/ClickHouse/MinIO/Redis 整体 1 个组件，装卸原子化；
web/worker 版本必须配对（同为 v4.43.0，此处镜像 tag:4）。
纳管口径：六容器全 Up + /api/public/health 200（探活端口 13000，v3.5 起 langfuse-web 宿主端口全局登记）。
destroy：compose down（数据卷保留；-v 清数据须显式二次确认）。
"""
import shlex
import time
from engine.transport import shell_quote as shq

CONTAINERS = ["langfuse-langfuse-web-1", "langfuse-langfuse-worker-1", "langfuse-postgres-1",
              "langfuse-clickhouse-1", "langfuse-minio-1", "langfuse-redis-1"]


def _probe_cmd(lf_port):
    """Langfuse web 健康探活命令：同时取状态码与响应特征（供 _probe_ok 判定）。

    不能只取状态码：宿主端口若被其他服务占用（如 all-in-one 下grafana 占 3000），
    对方也可能回 200，导致假通过。
    """
    return ("curl -s -D - --max-time 8 http://127.0.0.1:%s/api/public/health "
            "| tr -d '\r'" % lf_port)


def _probe_ok(out):
    """判定探活输出是否确为 Langfuse 且状态码 200。

    实测口径（勿凭印象改）：
      真 Langfuse 4.43.0 响应体为 {"status":"OK","version":"4.43.0"}，**不含 langfuse 字样**；
      Grafana 响应头含 Server: BaseHTTP/0.6 Python/3.10.12，且对任意路径回 200。
    因此先用 Server 头排除 Grafana（它的 200 是假通过），再认Langfuse 的 JSON 特征。
    """
    t = out or ""
    low = t.lower()
    if "200" not in t:
        return False
    # 1) 排除已知会对任意路径回 200 的服务（Grafana 内置 BaseHTTP）
    if "basehttp" in low:
        return False
    # 2) Langfuse health 的 JSON 特征（最可靠）
    if '"status":"ok"' in low.replace(" ", "") or '"version":"' in low.replace(" ", ""):
        return True
    # 3) 兜底：出现 langfuse 标识
    if "langfuse" in low:
        return True
    # 4) 无特征可判时，仅当状态码确实为 200 才放行（保持与旧行为兼容）
    return "200 ok" in low or t.strip().endswith("200")


_RENDER_LF_ENV = r'''
import os
import re
import secrets

P = "/opt/agentstack/langfuse/.env"
s = open(P, encoding="utf-8").read()
if "change_me_langfuse_pg" not in s:
    print("ENV-ALREADY-RENDERED")
    raise SystemExit(0)

pg = secrets.token_hex(16)
ch = secrets.token_hex(16)
rd = secrets.token_hex(16)
mn = secrets.token_hex(16)
enc = secrets.token_hex(32)   # Langfuse 要求 64 位 hex

s = re.sub(r"(postgresql://postgres:)[^@]*(@)",
           lambda m: m.group(1) + pg + m.group(2), s)


def setkey(text, key, val):
    pat = r"(?m)^%s=.*$" % re.escape(key)
    if re.search(pat, text):
        return re.sub(pat, "%s=%s" % (key, val), text)
    return text.rstrip("\n") + "\n%s=%s\n" % (key, val)


s = setkey(s, "LANGFUSE_PG_PASSWORD", pg)
s = setkey(s, "CLICKHOUSE_PASSWORD", ch)
s = setkey(s, "REDIS_AUTH", rd)
s = setkey(s, "MINIO_ROOT_PASSWORD", mn)
s = setkey(s, "ENCRYPTION_KEY", enc)
with open(P, "w", encoding="utf-8") as f:
    f.write(s)
os.chmod(P, 0o600)
print("ENV-RENDERED")
'''


def steps(ctx):
    compose_dir = ctx.q("COMPOSE_DIR", "/opt/agentstack/langfuse")
    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")

    def files_ready(c):
        rc, out, _ = c.run(f"test -f {shq(compose_dir)}/docker-compose.yml && "
                           f"test -f {shq(compose_dir)}/.env && echo yes || echo no")
        return out.strip() == "yes"

    def deploy_files(c):
        # fresh 环境：compose（conf/langfuse-compose.yml）+ .env（conf/langfuse.env，含 INIT key 预置）
        # v4.35：模板落地后必须就地渲染口令占位符。此前 .env 里 postgres 口令是
        # change_me_langfuse_pg，而 compose 里 POSTGRES_PASSWORD 是写死的另一条口令，
        # 全新安装时 web 连库 P1000 认证失败、worker 反复重启（全新环境实测）。
        # 渲染口径：.env 为唯一真理源（DATABASE_URL 与 LANGFUSE_PG_PASSWORD 同值），
        # compose 侧改引用 ${LANGFUSE_PG_PASSWORD}。
        cmds = (
            f"mkdir -p {shq(compose_dir)} && "
            f"cp {shq(release)}/conf/langfuse-compose.yml {shq(compose_dir)}/docker-compose.yml && "
            f"cp {shq(release)}/conf/langfuse.env {shq(compose_dir)}/.env && "
            f"chmod 600 {shq(compose_dir)}/.env"
        )
        rc, out, err = c.run(cmds, timeout=120)
        if rc != 0:
            raise RuntimeError(f"langfuse compose 目录部署失败: {err.strip()[:200]}")
        import base64 as _b
        _r = _b.b64encode(_RENDER_LF_ENV.encode()).decode()
        rc2, out2, err2 = c.run(f"echo {_r} | base64 -d | python3", timeout=120)
        if rc2 != 0 or ("ENV-RENDERED" not in out2 and "ENV-ALREADY-RENDERED" not in out2):
            raise RuntimeError(f"langfuse .env 口令渲染失败: {(err2 or out2).strip()[:300]}")

    def all_up(c):
        names = " ".join(CONTAINERS)
        rc, out, _ = c.run(f"docker ps --format '{{{{.Names}}}}' | grep -cx -E '{names.replace(' ', '|')}'")
        return out.strip() == "6"

    def compose_up(c):
        rc, out, err = c.run(f"cd {shq(compose_dir)} && docker compose up -d", timeout=1200)
        if rc != 0:
            raise RuntimeError(f"langfuse compose 启动失败: {err.strip()[:300]}")

    # 中央 registry（fresh 冷启动唯一镜像来源；compose 内为 DockerHub 原名，须拉取后回填）
    reg_host = ctx.q("REGISTRY_HOST", "")
    reg_user = ctx.q("REGISTRY_USER", "agentstack")
    reg_pass = ctx.q("REGISTRY_PASSWORD", "")

    def images_ready(c):
        if not reg_host:
            return True  # 未配置中央 registry：沿用节点本地镜像（现役纳管场景）
        # compose 内全部 image 须已存在于本地（防个别镜像缺失被单图检查蒙混）
        rc, out, _ = c.run(
            f"missing=0; for img in $(grep -E '^[[:space:]]*image:' {shq(compose_dir)}/docker-compose.yml | awk '{{print $2}}'); do "
            "docker image inspect \"$img\" >/dev/null 2>&1 || missing=$((missing+1)); done; echo $missing")
        return out.strip() == "0"

    def pull_registry_images(c):
        if not reg_host:
            return
        import base64 as _b64
        # 内层：daemon.json 追加 insecure-registries（python，值烘焙，零引号嵌套）
        py = (
            "import json, os\n"
            f"addr = {reg_host!r}\n"
            "p = '/etc/docker/daemon.json'\n"
            "d = json.load(open(p)) if os.path.exists(p) else {}\n"
            "d.setdefault('storage-driver', 'overlay2')\n"
            "ir = d.setdefault('insecure-registries', [])\n"
            "if addr not in ir:\n"
            "    ir.append(addr)\n"
            "    json.dump(d, open(p, 'w'), indent=2)\n"
            "    print('CHANGED')\n"
            "else:\n"
            "    print('OK')\n"
        )
        py_b64 = _b64.b64encode(py.encode()).decode()
        # 外层：bash（值烘焙，整体 b64 下发，规避 ssh 引号嵌套）
        bash = f"""set -e
ST=$(echo {py_b64} | base64 -d | python3)
if [ "$ST" = "CHANGED" ]; then systemctl restart docker; sleep 4; docker start $(docker ps -aq) >/dev/null 2>&1 || true; fi
echo {shq(reg_pass)} | docker login {shq(reg_host)} -u {shq(reg_user)} --password-stdin >/dev/null
grep -E '^[[:space:]]*image:' {shq(compose_dir)}/docker-compose.yml | awk '{{print $2}}' | while read img; do
  case "$img" in
    langfuse/*) base="${{img#langfuse/}}" ;;
    clickhouse/clickhouse-server:*) base="clickhouse-server:${{img##*:}}" ;;
    minio/minio:*) base="minio:${{img##*:}}" ;;
    *) base="$img" ;;
  esac
  if ! docker image inspect "$img" >/dev/null 2>&1; then
    docker pull "{reg_host}/$base" && docker tag "{reg_host}/$base" "$img"
  fi
done
# 逐镜像验证（防个别拉取失败被流水线吞掉）
grep -E '^[[:space:]]*image:' {shq(compose_dir)}/docker-compose.yml | awk '{{print $2}}' | while read img; do
  docker image inspect "$img" >/dev/null 2>&1 || {{ echo "MISSING $img" >&2; exit 1; }}
done
echo IMAGES-OK
"""
        b64 = _b64.b64encode(bash.encode()).decode()
        rc, out, err = c.run(f"echo {b64} | base64 -d | bash", timeout=1800)
        if rc != 0 or "IMAGES-OK" not in out:
            raise RuntimeError(f"中央 registry 镜像拉取失败: {(err or out).strip()[:300]}")

    lf_port = ctx.q("LF_PORT", 13000)  # 模板默认（13000:3000 映射自 v3.5）；旧映射环境由 conf [tracing] LF_PORT 覆盖（v3.55）

    def web_health(c):
        # compose 刚拉起（destroy→install 循环）时 web 启动+迁移需 1~3 分钟，加 180s 等待窗口（v3.3 实测修正）
        deadline = time.time() + 180
        while True:
            rc, out, _ = c.run(_probe_cmd(lf_port))
            if _probe_ok(out):
                return True
            if time.time() >= deadline:
                return False
            time.sleep(10)

    return [
        {"id": "compose-files", "desc": "compose + .env 部署（fresh: release conf，含 INIT key）", "check": files_ready, "run": deploy_files},
        {"id": "registry-images", "desc": "中央 registry 拉取六镜像并回填原名（fresh 环境禁外网）", "check": images_ready, "run": pull_registry_images},
        {"id": "compose", "desc": "六容器 compose up -d（版本配对）", "check": all_up, "run": compose_up},
        {"id": "web", "desc": "web /api/public/health 200", "check": web_health, "run": lambda c: None},
    ]


def healthcheck(ctx):
    lf_port = ctx.q("LF_PORT", 13000)  # v3.55：默认对齐 compose 模板 13000
    rc, out, _ = ctx.run(
        "docker ps --format '{{.Names}}' | grep -c '^langfuse-'; " + _probe_cmd(lf_port))
    lines = out.strip().splitlines()
    ok = len(lines) >= 2 and lines[0].strip() == "6" and _probe_ok(chr(10).join(lines[1:]))
    return (ok, f"容器 6/6 + web health 200 (端口 {lf_port})" if ok else f"异常: {out.strip()!r}")


def destroy_steps(ctx):
    compose_dir = ctx.q("COMPOSE_DIR", "/opt/agentstack/langfuse")

    def downed(c):
        rc, out, _ = c.run("docker ps --format '{{.Names}}' | grep -c '^langfuse-'")
        return out.strip() in ("", "0")

    def down(c):
        c.run(f"cd {shq(compose_dir)} && docker compose down")

    return [{"id": "compose-down", "desc": "compose down（数据卷保留，清数据须显式 -v 二次确认）",
             "check": downed, "run": down}]


def reset_steps(ctx):
    lf_port = ctx.q("LF_PORT", 13000)  # v3.55：默认对齐 compose 模板 13000
    """v3.4-T2 L1 轻量重置：观测数据全清（用户拍板口径）→ compose down + 删全部 langfuse 卷
    （命名卷 langfuse_langfuse_*，.env 保留 → INIT key 重启即按原值重建）→ compose up + health。"""
    compose_dir = ctx.q("COMPOSE_DIR", "/opt/agentstack/langfuse")

    def wiped(c):
        rc, out, _ = c.run("docker volume ls -q --filter name=langfuse | wc -l; "
                           "docker ps --format '{{.Names}}' | grep -c '^langfuse-'")
        lines = out.strip().splitlines()
        return len(lines) >= 2 and lines[0].strip() == "0" and lines[1].strip() in ("", "0")

    def wipe(c):
        c.run(f"cd {shq(compose_dir)} && docker compose down")
        c.run("docker volume ls -q --filter name=langfuse | xargs -r docker volume rm")

    def all_up(c):
        names = " ".join(CONTAINERS)
        rc, out, _ = c.run(f"docker ps --format '{{{{.Names}}}}' | grep -cx -E '{names.replace(' ', '|')}'")
        if out.strip() != "6":
            return False
        rc2, out2, _ = c.run(_probe_cmd(lf_port))
        return _probe_ok(out2)

    def bring_up(c):
        rc, out, err = c.run(f"cd {shq(compose_dir)} && docker compose up -d", timeout=1200)
        if rc != 0:
            raise RuntimeError(f"langfuse compose 启动失败: {err.strip()[:300]}")
        deadline = time.time() + 180
        while True:
            rc2, out2, _ = c.run(_probe_cmd(lf_port))
            if _probe_ok(out2):
                return
            if time.time() >= deadline:
                raise RuntimeError("清卷后 langfuse 重启 180s 未就绪（/api/public/health）")
            time.sleep(10)

    return [
        {"id": "wipe", "desc": "观测数据全清（compose down + 删 langfuse 数据卷，.env/INIT key 保留）", "check": wiped, "run": wipe},
        {"id": "up", "desc": "compose up（空库重初始化，INIT key 按原值重建）", "check": all_up, "run": bring_up},
    ]
