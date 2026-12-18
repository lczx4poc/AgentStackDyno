"""gateway 组件：LiteLLM 网关（:4000）+ embedding（llama-server bge，127.0.0.1:8081）（编排节点，systemd）

纳管口径：agent-litellm / agent-embedding 两单元 active + 双端点探活。
fresh 安装：单元文件取部署载荷 sysconf，venv 用部署载荷 wheels 重建（litellm 148 包，prisma/libatomic 前置）。
destroy：停用两单元（/opt/agentstack/litellm 目录与模型文件保留）。
"""
import shlex
import time
from engine.transport import shell_quote as shq

UNITS = ["agent-litellm", "agent-embedding"]


def _all_active(c):
    rc, out, _ = c.run("; ".join(f"systemctl is-active {u}" for u in UNITS))
    lines = out.strip().splitlines()
    return len(lines) == len(UNITS) and all(x.strip() == "active" for x in lines)


def steps(ctx):
    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")

    def runtime_ready(c):
        rc, out, _ = c.run("test -x /opt/agentstack/llama-server-cpu-v0.3.0 && "
                           "test -f /opt/agentstack/models/bge-small-zh-v1.5-q8_0.gguf && echo yes || echo no")
        return out.strip() == "yes"

    def install_runtime(c):
        # fresh 环境：embedding 推理二进制 + bge 模型从部署载荷解包（models-bge.tgz 含两者）
        # llama.cpp 依赖 OpenMP 运行时 libgomp1
        rc, out, err = c.run(
            f"tar xzf {shq(release)}/models-bge.tgz -C /opt/agentstack && "
            f"chmod +x /opt/agentstack/llama-server-cpu-v0.3.0 && "
            f"ldd /opt/agentstack/llama-server-cpu-v0.3.0 | grep -q 'libgomp' && "
            f"ldconfig -p | grep -q libgomp.so.1 || "
            f"(apt-get install -y -qq libgomp1 || "
            f"dpkg -i {shq(release)}/debs/libgomp1*.deb)", timeout=600)
        if rc != 0:
            raise RuntimeError(f"embedding 运行时解包失败: {err.strip()[:300]}")

    def units_ready(c):
        # 单元文件存在且 venv 可执行才算就绪（仅 systemctl cat 存在会漏掉 venv 半安装态）
        # v4.2 复核：gateway 载荷为宽松文件（sysconf/wheels/gen_litellm_env.py），
        # config.yaml 被 llm 通道切换器运行时改写（通道机制）、venv 运行时构建——
        # 不适用 tree_ready 逐字节校验，维持存在性+active 判据（有意为之，非遗漏）。
        rc, out, _ = c.run("test -x /opt/agentstack/litellm/venv/bin/litellm && "
                           "systemctl cat agent-litellm >/dev/null 2>&1 && systemctl cat agent-embedding >/dev/null 2>&1 && echo yes || echo no")
        return out.strip() == "yes" or _all_active(c)

    def install_units(c):
        # fresh 环境：部署载荷 sysconf 单元文件 + venv wheels（约定 release/sysconf、release/wheels/litellm）
        # mcp-server-fetch 必须随 litellm venv 安装（mcp-fs 组件的 fetch server 依赖）
        # venv 解释器优先 python3.11（wheels 以 3.11 口径下载，与编排节点现役 venv 一致）
        mk = ctx.q("LITELLM_MASTER_KEY", "")
        # v4.1：凭据不再往 unit 里 sed 插行，改为统一走 gen_litellm_env.py
        # 写 /etc/agentstack/litellm.env（0600）。脚本幂等，缺项才补。
        env_cmd = f"python3 {shq(release)}/gen_litellm_env.py"
        if mk:
            env_cmd += " --master-key " + shq(mk)
        cmds = (
            f"for u in {' '.join(UNITS)}; do cp {shq(release)}/sysconf/$u.service /etc/systemd/system/ 2>/dev/null; done; "
            f"{env_cmd}; "
            f"systemctl daemon-reload; "
            f"mkdir -p /opt/agentstack/litellm; "
            f"[ -f /opt/agentstack/litellm/config.yaml ] || "
            f"cp {shq(release)}/conf/litellm-config.yaml /opt/agentstack/litellm/config.yaml; "
            f"if [ ! -x /opt/agentstack/litellm/venv/bin/litellm ]; then "
            f"PY311=$(command -v python3.11 || command -v python3); "
            f"$PY311 -m venv /opt/agentstack/litellm/venv && "
            f"/opt/agentstack/litellm/venv/bin/pip install --no-index --find-links {shq(release)}/wheels/litellm "
            f"-r {shq(release)}/wheels/litellm/requirements.txt; fi"
        )
        rc, out, err = c.run(cmds, timeout=1800)
        if rc != 0:
            raise RuntimeError(f"单元/venv 安装失败: {err.strip()[:300]}")

    def started(c):
        if _all_active(c):
            return True
        c.run(f"systemctl enable --now {' '.join(UNITS)}")
        rc, out, _ = c.run("; ".join(f"systemctl is-active {u}" for u in UNITS))
        lines = out.strip().splitlines()
        return len(lines) == len(UNITS) and all(x.strip() == "active" for x in lines)

    # DATABASE_URL 动态渲染（sysconf 为静态模板，含旧环境密码/主机，fresh 环境必须按 conf 重写）
    # 注意：ctx.q 只读本组件 conf 段，PG 凭据经 [gateway] 段下发（跨段不可见）
    # v4.1：落点从 unit 文件改为 /etc/agentstack/litellm.env
    LITELLM_ENV = "/etc/agentstack/litellm.env"
    pg_pw = ctx.q("PG_PASSWORD", "")
    data_ip = ctx.q("DATA_HOST", "") or "127.0.0.1"
    if not pg_pw:
        try:
            for pl in ctx.inv["placements"]:
                if pl["component"] == "datastore":
                    n = ctx.inv["nodes"].get(pl["node"]) or {}
                    data_ip = n.get("ip", data_ip)
                    break
        except Exception:
            pass

    def dburl_ready(c):
        if not pg_pw:
            return True  # 无凭据纳管场景降级
        # 只比对 DSN 行本身；env 文件里还有其它键，不能整文件比对
        want = "DATABASE_URL=postgresql://agent:%s@%s:5432/litellm" % (pg_pw, data_ip)
        rc, out, _ = c.run(f"grep -qxF {shq(want)} {LITELLM_ENV}")
        return rc == 0

    def render_dburl(c):
        if not pg_pw:
            return
        # 交给 gen_litellm_env.py 统一写（0600 + 原子替换）；--force-db 才能覆盖已有值
        dsn = "postgresql://agent:%s@%s:5432/litellm" % (pg_pw, data_ip)
        rc, out, err = c.run(
            f"python3 {shq(release)}/gen_litellm_env.py --db-url {shq(dsn)} --force-db && "
            f"systemctl restart agent-litellm")
        if rc != 0:
            raise RuntimeError(f"DATABASE_URL 渲染失败: {(err or out).strip()[:200]}")

    # Prisma 客户端生成（fresh venv 无生成物；引擎二进制由 release/prisma-cache.tgz 预置到 /root/.cache/prisma）
    def prisma_ready(c):
        rc, out, _ = c.run("test -f /opt/agentstack/litellm/venv/lib/python3.11/site-packages/prisma/client.py && "
                           "test -d /opt/agentstack/litellm/venv/lib/python3.11/site-packages/prisma/binaries && echo yes || echo no")
        return out.strip() == "yes"

    def prisma_generate(c):
        rc, out, err = c.run(
            f"[ -d /root/.cache/prisma ] || tar xzf {shq(release)}/prisma-cache.tgz -C /root/.cache; "
            f"cd /opt/agentstack/litellm && "
            f"PATH=/opt/agentstack/litellm/venv/bin:$PATH "
            f"venv/bin/prisma generate --schema=$(find venv -name schema.prisma -path '*litellm*' | head -1)",
            timeout=600)
        if rc != 0 or "Generated" not in (out or ""):
            raise RuntimeError(f"prisma generate 失败: {(err or out).strip()[:300]}")
        c.run("systemctl restart agent-litellm")

    # prisma 全局符号链接：litellm 启动时 subprocess.run(["prisma"]) 探测 + 自动迁移依赖 PATH 可达
    def prisma_path_ready(c):
        rc, out, _ = c.run("test -e /usr/local/bin/prisma && test -e /usr/local/bin/prisma-client-py && echo yes || echo no")
        return out.strip() == "yes"

    def prisma_path(c):
        rc, out, err = c.run("ln -sf /opt/agentstack/litellm/venv/bin/prisma /usr/local/bin/prisma && "
                             "ln -sf /opt/agentstack/litellm/venv/bin/prisma-client-py /usr/local/bin/prisma-client-py")
        if rc != 0:
            raise RuntimeError(f"prisma 全局链接失败: {(err or out).strip()[:200]}")
        c.run("systemctl restart agent-litellm")

    # v3.8：LLM 上游按 conf [gateway] LLM_UPSTREAM_* 渲染（修 fresh 部署 litellm 模板坏端点/旧模型名）
    def upstream_ready(c):
        chk = ("M=$(awk '/^\\[gateway\\]/{f=1;next} /^\\[/{f=0} f&&/^LLM_UPSTREAM_MODEL/{print $NF}' /etc/agentstack/agentstack.conf 2>/dev/null); "
               "[ -z \"$M\" ] && exit 0; "
               "grep -qF \"openai/$M\" /opt/agentstack/litellm/config.yaml 2>/dev/null")
        rc, out, _ = c.run(chk)
        return rc == 0

    def render_upstream(c):
        import base64 as _b64
        py = (
            "import configparser, re\n"
            "cp = configparser.RawConfigParser()\n"
            "cp.read('/etc/agentstack/agentstack.conf')\n"
            "m = (cp.get('gateway', 'LLM_UPSTREAM_MODEL', fallback='') or '').strip()\n"
            "b = (cp.get('gateway', 'LLM_UPSTREAM_BASE', fallback='') or '').strip()\n"
            "k = (cp.get('gateway', 'LLM_UPSTREAM_KEY', fallback='') or '').strip()\n"
            "if not m:\n"
            "    print('no-upstream-keys'); raise SystemExit(0)\n"
            "if b and not b.rstrip('/').endswith('/v1'):\n"
            "    b = b.rstrip('/') + '/v1'\n"
            "p = '/opt/agentstack/litellm/config.yaml'\n"
            "s = open(p).read()\n"
            "s = re.sub(r'(model:\\s*)openai/\\S+', lambda mo: mo.group(1) + 'openai/' + m, s, count=1)\n"
            "if b:\n"
            "    s = re.sub(r'(api_base:\\s*)\\S+', lambda mo: mo.group(1) + b, s, count=1)\n"
            "if k:\n"
            "    s = re.sub(r'(api_key:\\s*)\\S+', lambda mo: mo.group(1) + k, s, count=1)\n"
            "open(p, 'w').write(s)\n"
            "print('upstream-rendered', m, b)\n"
        )
        b64 = _b64.b64encode(py.encode()).decode()
        rc, out, err = c.run("echo %s | base64 -d | python3 -" % b64)
        if rc != 0:
            raise RuntimeError(f"LLM 上游渲染失败: {(err or out).strip()[:300]}")
        c.run("systemctl restart agent-litellm 2>/dev/null; true")

    return [
        {"id": "runtime", "desc": "embedding 运行时就绪（fresh: models-bge.tgz 解包二进制+模型）", "check": runtime_ready, "run": install_runtime},
        {"id": "units", "desc": "agent-litellm / agent-embedding 单元就绪（fresh: sysconf+wheels，含 mcp-server-fetch）", "check": units_ready, "run": install_units},
        {"id": "llm-upstream", "desc": "LLM 上游模型/端点按 conf 渲染（v3.8，params 传导）", "check": upstream_ready, "run": render_upstream},
        {"id": "dburl", "desc": "DATABASE_URL 按 conf 渲染（防旧 sysconf 残留旧密码）", "check": dburl_ready, "run": render_dburl},
        {"id": "prisma", "desc": "Prisma 客户端生成（fresh: release/prisma-cache.tgz 预置引擎）", "check": prisma_ready, "run": prisma_generate},
        {"id": "prisma-path", "desc": "prisma 全局链接（自动迁移依赖 PATH 可达）", "check": prisma_path_ready, "run": prisma_path},
        {"id": "active", "desc": "两单元 enable --now", "check": started, "run": lambda c: None},
    ]


def healthcheck(ctx):
    # LiteLLM 重建后（destroy→install 循环）启动需数十秒，加 90s 重试窗口（v3.3 实测修正）
    deadline = time.time() + 90
    while True:
        rc, out, _ = ctx.run(
            "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:4000/health/liveliness; echo; "
            "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8081/health; echo")
        codes = [x.strip() for x in out.strip().splitlines()]
        ok = len(codes) == 2 and codes[0] == "200" and codes[1] == "200"
        detail = f"litellm={codes[0] if codes else '?'} embedding={codes[1] if len(codes) > 1 else '?'}" if codes else f"探活失败: {out.strip()!r}"
        if ok or time.time() >= deadline:
            return (ok, detail)
        time.sleep(10)


def destroy_steps(ctx):
    def stopped(c):
        return not _all_active(c)

    def stop(c):
        c.run(f"systemctl disable --now {' '.join(UNITS)}")

    return [{"id": "units-off", "desc": "停用并禁用两单元（litellm 目录与模型文件保留）", "check": stopped, "run": stop}]


def reset_steps(ctx):
    """v3.4-T2 L1 轻量重置：litellm 业务库已随 pgdata 清空 → 重启两单元。
    litellm 启动时经 PATH 探测 prisma 并自动迁移（空库重建全表）；master key 走 env 与库无关。
    90s 窗口等迁移完成（v3.3 实测：destroy→install 循环后启动需数十秒）。"""
    def restarted(c):
        rc, out, _ = c.run("; ".join(f"systemctl is-active {u}" for u in UNITS))
        lines = out.strip().splitlines()
        if not (len(lines) == len(UNITS) and all(x.strip() == "active" for x in lines)):
            return False
        rc2, out2, _ = c.run("curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:4000/health/liveliness")
        return out2.strip() == "200"

    def restart(c):
        c.run(f"systemctl restart {' '.join(UNITS)}")
        deadline = time.time() + 180
        while True:
            rc, out, _ = c.run("curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:4000/health/liveliness")
            if out.strip() == "200":
                return
            if time.time() >= deadline:
                raise RuntimeError("清库后 litellm 自动迁移未在 180s 内就绪")
            time.sleep(10)

    return [{"id": "db-reinit", "desc": "litellm 库已随 pgdata 清空 → 重启自动迁移重建", "check": restarted, "run": restart}]
