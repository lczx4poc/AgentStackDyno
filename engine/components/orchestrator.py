"""orchestrator 组件：编排器 uvicorn :8000（编排节点，systemd agent-orchestrator）

纳管口径：单元 active + /health/ready 200（v4.1 起由契约 healthcheck.readiness 驱动）。
fresh 安装：sysconf 单元 + orchestrator wheels 重建 venv（psycopg2-binary 必含，SKILL_PG_DSN 走 .env）。
destroy：停用单元（代码与 venv 保留）。

v3.3 凭据集中：/opt/agentstack/orchestrator/.env 降级为生成物——
权威源 = agentstack.conf [orchestrator] 段（十项全自含，小写键）；
引擎渲染 .env（大写键、固定键序），check 逐字比对，漂移即重写并重启单元；
段缺失时（仅 fresh）从 release/conf/orchestrator.env 模板导入一次。
"""
import base64
import configparser
import time

from engine.components._fresh import tree_ready


from engine.transport import shell_quote as shq

UNIT = "agent-orchestrator"
CONF_PATH = "/etc/agentstack/agentstack.conf"
ENV_PATH = "/opt/agentstack/orchestrator/.env"
TEMPLATE_ENV = "/opt/agentstack/release/conf/orchestrator.env"

# .env 规范键序：conf [orchestrator] 小写键 → .env 大写键（与 release 模板同序）
ENV_KEYS = [
    ("openai_api_base", "OPENAI_API_BASE"),
    ("openai_api_key", "OPENAI_API_KEY"),
    ("model_name", "MODEL_NAME"),
    ("pg_dsn", "PG_DSN"),
    ("redis_url", "REDIS_URL"),
    ("sandbox_url", "SANDBOX_URL"),
    ("langfuse_public_key", "LANGFUSE_PUBLIC_KEY"),
    ("langfuse_secret_key", "LANGFUSE_SECRET_KEY"),
    ("langfuse_host", "LANGFUSE_HOST"),
    ("skill_pg_dsn", "SKILL_PG_DSN"),
    ("internal_token", "INTERNAL_TOKEN"),
]


def _active(c):
    rc, out, _ = c.run(f"systemctl is-active {UNIT}")
    return out.strip() == "active"


def _read_orch_conf(c):
    """读 conf [orchestrator] 段为 dict；段缺失返回 None"""
    rc, out, _ = c.run(f"cat {CONF_PATH} 2>/dev/null")
    if rc != 0:
        return None
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read_string(out)
    except configparser.Error:
        return None
    if not cp.has_section("orchestrator"):
        return None
    return {k: cp.get("orchestrator", k) for k, _ in ENV_KEYS
            if cp.has_option("orchestrator", k)}


def _render_env(vals):
    return "".join(f"{up}={vals[lo]}\n" for lo, up in ENV_KEYS if lo in vals)


def steps(ctx):
    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")

    def conf_ready(c):
        rc, out, _ = c.run(f"grep -q '^\\[orchestrator\\]' {CONF_PATH} && echo yes || echo no")
        return out.strip() == "yes"

    def install_conf(c):
        # 仅 fresh 路径：从 release 模板导入十项为权威源（模板为环境基线值）。
        # 现役环境迁移时应预置 [orchestrator] 段（check 直接通过，不会走到这里）。
        rc, out, _ = c.run(f"cat {TEMPLATE_ENV}")
        if rc != 0 or "=" not in out:
            raise RuntimeError("orchestrator.env 模板读取失败，无法导入 [orchestrator] 段")
        vals = {}
        for line in out.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            vals[k.strip().lower()] = v.strip()
        missing = [lo for lo, _ in ENV_KEYS if lo not in vals]
        if missing:
            raise RuntimeError(f"模板缺项，无法导入 [orchestrator] 段: {missing}")
        block = "\n[orchestrator]\n" + "".join(f"{lo} = {vals[lo]}\n" for lo, _ in ENV_KEYS)
        b64 = base64.b64encode(block.encode()).decode()
        rc2, _, err = c.run(f"echo {b64} | base64 -d >> {CONF_PATH}")
        if rc2 != 0:
            raise RuntimeError(f"conf [orchestrator] 段写入失败: {err.strip()[:300]}")

    def env_ready(c):
        vals = _read_orch_conf(c)
        if vals is None or len(vals) != len(ENV_KEYS):
            return False
        rc, out, _ = c.run(f"cat {ENV_PATH} 2>/dev/null")
        return rc == 0 and out == _render_env(vals)

    def install_env(c):
        vals = _read_orch_conf(c)
        if vals is None:
            raise RuntimeError("conf [orchestrator] 段缺失，无法生成 .env（应先完成 conf 步骤）")
        missing = [lo for lo, _ in ENV_KEYS if lo not in vals]
        if missing:
            raise RuntimeError(f"conf [orchestrator] 段缺项: {missing}")
        b64 = base64.b64encode(_render_env(vals).encode()).decode()
        rc, _, err = c.run(f"mkdir -p {shq(ENV_PATH.rsplit('/', 1)[0])} && echo {b64} | base64 -d > {ENV_PATH}", timeout=60)
        if rc != 0:
            raise RuntimeError(f".env 生成失败: {err.strip()[:300]}")
        # 漂移重写后，运行中的单元须重启才吃到新配置（幂等路径下文件未变不会走到这里）
        c.run(f"systemctl is-active --quiet {UNIT} && systemctl restart {UNIT} || true")

    def app_ready(c):
        rc, out, _ = c.run("test -f /opt/agentstack/orchestrator/app/main.py && "
                           "test -d /opt/agentstack/chatui && "
                           "test -f /opt/agentstack/orchestrator/.env && echo yes || echo no")
        return out.strip() == "yes"

    def app_fresh(c):
        # v4.2：存在性 + 子包逐字节强校验（升级场景漂移即重装，第二集群 stale 实证）
        if not app_ready(c):
            return False
        t1 = tree_ready(release, "orchestrator-app.tar.gz",
                        "/opt/agentstack/orchestrator", "app")
        t2 = tree_ready(release, "chatui.tar.gz", "/opt/agentstack", "chatui")
        return t1(c) and t2(c)

    def install_app(c):
        # 代码本体（release/code/orchestrator-app.tar.gz）+ chatui 静态目录。
        # v4.2：覆盖式解包（去掉 fresh-only 守卫）——app_fresh 检出漂移即重解；
        # 覆盖不删运行时生成物（.env/reports 等）。.env 由 env 步骤按 conf 生成。
        cmds = (
            f"mkdir -p /opt/agentstack/orchestrator; "
            f"tar xzf {shq(release)}/code/orchestrator-app.tar.gz -C /opt/agentstack/orchestrator; "
            f"tar xzf {shq(release)}/code/chatui.tar.gz -C /opt/agentstack"
        )
        rc, out, err = c.run(cmds, timeout=300)
        if rc != 0:
            raise RuntimeError(f"编排器代码/配置部署失败: {err.strip()[:300]}")

    def unit_ready(c):
        rc, out, _ = c.run(f"systemctl cat {UNIT} >/dev/null 2>&1 && echo yes || echo no")
        if out.strip() != "yes":
            return False
        # 修复（2026-09-30 v3.5）：只看单元存在会导致 venv 已在时 pip 补装被跳过，
        # 幂等重装补不上 main.py 新增依赖（实锤：多轮修复新增 import redis 后 b 升级部署失败）。
        # 现要求 venv 内关键依赖全部可 import，缺任一则触发 install_unit 重跑 pip 补装。
        rc2, out2, _ = c.run(
            "/opt/agentstack/orchestrator/venv/bin/python -c "
            "'import fastapi, uvicorn, langgraph, redis, psycopg2' >/dev/null 2>&1"
            " && echo deps-ok || echo deps-missing"
        )
        return out2.strip() == "deps-ok"

    def install_unit(c):
        # 修复（2026-09-30 v3.5）：原逻辑把 pip 安装整体包在 [ ! -x uvicorn ] 内，
        # venv 半残（uvicorn 在、新增依赖缺）时 run 执行了却不装包。现改为：
        # venv 缺则建；pip -r 无条件幂等补装（已装包 no-op，缺失包补上），失败走回退清单。
        cmds = (
            f"cp {shq(release)}/sysconf/{UNIT}.service /etc/systemd/system/ && systemctl daemon-reload; "
            f"if [ ! -x /opt/agentstack/orchestrator/venv/bin/uvicorn ]; then "
            f"PY311=$(command -v python3.11 || command -v python3); "
            f"$PY311 -m venv /opt/agentstack/orchestrator/venv; fi; "
            f"/opt/agentstack/orchestrator/venv/bin/pip install --no-index --find-links {shq(release)}/wheels/orchestrator "
            f"-r {shq(release)}/wheels/orchestrator/requirements.txt || "
            f"/opt/agentstack/orchestrator/venv/bin/pip install --no-index --find-links {shq(release)}/wheels/orchestrator fastapi uvicorn langgraph langchain-openai psycopg2-binary redis async-timeout"
        )
        rc, out, err = c.run(cmds, timeout=1800)
        if rc != 0:
            raise RuntimeError(f"编排器安装失败: {err.strip()[:300]}")

    def started(c):
        if _active(c):
            return True
        c.run(f"systemctl enable --now {UNIT}")
        return _active(c)

    # v4.1：审计汇聚跑在编排节点（sshmcp 是编排器的子进程，spool 也在这里）
    def audit_ready(c):
        rc, out, _ = c.run("systemctl is-enabled agent-audit-shipper.timer 2>/dev/null || true")
        return out.strip() == "enabled"

    def install_audit(c):
        rc, out, err = c.run(
            "install -d -m 0750 /var/log/agentstack/audit; "
            f"cp {shq(release)}/sysconf/agent-audit-shipper.service "
            f"{shq(release)}/sysconf/agent-audit-shipper.timer /etc/systemd/system/ && "
            "systemctl daemon-reload && systemctl enable --now agent-audit-shipper.timer",
            timeout=120)
        if rc != 0:
            # 汇聚失败不该阻断编排器上线：spool 仍在本地累积，可事后补装
            print(f"  [WARN] 审计汇聚 timer 安装失败（业务不受影响）: {err.strip()[:200]}")

    return [
        {"id": "conf", "desc": "agentstack.conf [orchestrator] 段（权威凭据源，fresh 从模板导入）", "check": conf_ready, "run": install_conf},
        {"id": "env", "desc": "orchestrator/.env（由 conf 段渲染生成，漂移即重写+重启）", "check": env_ready, "run": install_env},
        {"id": "app", "desc": "编排器代码+chatui（强校验：与 code 子包逐字节一致）", "check": app_fresh, "run": install_app},
        {"id": "unit", "desc": "agent-orchestrator 单元就绪（fresh: sysconf+wheels）", "check": unit_ready, "run": install_unit},
        {"id": "audit", "desc": "审计 spool 目录 + 汇聚 timer（30s）", "check": audit_ready, "run": install_audit},
        {"id": "active", "desc": "单元 enable --now", "check": started, "run": lambda c: None},
    ]


def healthcheck(ctx):
    # v4.1：契约驱动探活。优先读 healthcheck.readiness.path（/health/ready），
    # 只有旧契约（只有 target）才回退 /docs，并打印一次弃用提示。
    import engine.probe as probe
    hc = ctx.contract.get("healthcheck") or {}
    rdy = hc.get("readiness") or {}
    path = rdy.get("path")
    legacy = hc.get("target") or hc.get("legacy_target")
    if path:
        timeout = rdy.get("timeout", "3s")
        if isinstance(timeout, str) and timeout.endswith("s"):
            timeout = int(timeout[:-1])
        deadline = time.time() + 60
        while True:
            ok, code = probe.http_probe(path, port=8000, expect=int(rdy.get("expect", 200)),
                                        timeout=int(timeout) if not isinstance(timeout, str) else timeout)
            if ok or time.time() >= deadline:
                return (ok, f"{path} → {code}")
            time.sleep(5)
    if legacy:
        deadline = time.time() + 60
        while True:
            rc, out, _ = ctx.run("curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/docs")
            ok = out.strip() == "200"
            if ok or time.time() >= deadline:
                return (ok, f"/docs {out.strip()}")
            time.sleep(5)
    return (False, "契约未声明 readiness.path 或 legacy target")


def destroy_steps(ctx):
    def stopped(c):
        return not _active(c)

    def stop(c):
        c.run(f"systemctl disable --now {UNIT}")

    return [{"id": "unit-off", "desc": "停用并禁用编排器（代码与 venv 保留）", "check": stopped, "run": stop}]


def reset_steps(ctx):
    """v3.4-T2 L1 轻量重置：agentdb 已随 pgdata 清空重建 → 重启编排器。
    应用自启时建表/检查点初始化（fresh 首装同样自空库起步，已实证）；60s 重试窗口。"""
    def up(c):
        rc, out, _ = c.run("curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/docs")
        return out.strip() == "200"

    def restart(c):
        c.run(f"systemctl restart {UNIT}")
        deadline = time.time() + 90
        while True:
            rc, out, _ = c.run("curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/docs")
            if out.strip() == "200":
                return
            if time.time() >= deadline:
                raise RuntimeError("清库后编排器重启 90s 未就绪（/docs）")
            time.sleep(5)

    return [{"id": "restart", "desc": "agentdb 已重建 → 重启编排器（自建表/检查点）", "check": up, "run": restart}]
