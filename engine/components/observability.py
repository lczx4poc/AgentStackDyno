"""observability 组件：Prometheus + Grafana（主节点）+ cAdvisor/node-exporter 全节点必装（daemonset 语义）
+ Locust 压测服务（obs 节点常驻 systemd，v3.4）

主服务经 compose 编排（prom-compose.tar.gz 模板自带 4 个 GF_AUTH_PROXY_* env——Grafana SSO
免登录依赖，portal :3400 代理注入 X-WEBAUTH-USER 后直达；勿删）。
Grafana 管理口令不进模板：compose 以 ${GF_ADMIN_PASSWORD} 注入，由本组件在
compose 目录生成 .env(0600)；老环境的 grafana.db 里存着部署载荷时代的旧口令，
env 改不动它，故首次生成后留标记、compose up 成功后用 grafana cli 重置一次。
全节点代理：从引擎进程所在控制节点经 transport 逐节点执行（依赖控制节点免密，控制节点公钥已分发）。
验收口径：Prometheus /api/v1/targets 中 up 的 target 数 >= 节点数×2。
destroy：主 compose down + 各节点删代理容器 + Locust 服务停用与目录清理。
"""
import base64
import secrets
import shlex
import time
from engine import transport
from engine.transport import shell_quote as shq
from engine.pull import images_step
from engine.components._fresh import tree_ready

CADVISOR_IMG = "gcr.m.daocloud.io/cadvisor/cadvisor:v0.52.1"
NODEX_IMG = "docker.1ms.run/prom/node-exporter:v1.8.1"

# 主 compose 内镜像（与 prom-compose.tar.gz 的 docker-compose.yml 保持一致）
PROM_IMG = "docker.1ms.run/prom/prometheus:v2.53.0"
GRAFANA_IMG = "docker.1ms.run/grafana/grafana:11.1.0"

# Grafana 管理口令的载体（相对 compose 目录）。
# 去掉了易混字符（0/O/1/l/I），24 位，只含字母数字——省掉 shell 转义问题。
_GF_ENV = ".env"
_GF_PENDING = ".env.pending-reset"
_GF_ALNUM = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"

LOCUST_UNIT = """[Unit]
Description=Agent Locust (:8089)
After=network.target docker.service

[Service]
WorkingDirectory=/opt/agentstack/locust
Environment=LOCUST_HOST=http://{orch_ip}:8000
ExecStart=/opt/agentstack/locust/venv/bin/locust -f locustfile.py --host http://{orch_ip}:8000 --web-port 8089
Restart=always
RestartSec=5
LimitNOFILE=65535

[Install]
WantedBy=multi-user.target
"""


def _agents_up(n):
    rc, out, _ = transport.run(n, "docker ps --format '{{.Names}}' | grep -cx -E 'cadvisor|node-exporter'")
    return out.strip() == "2"


def steps(ctx):
    compose_dir = ctx.q("COMPOSE_DIR", "/opt/agentstack/prometheus")
    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")

    def files_ready(c):
        rc, out, _ = c.run(f"test -f {shq(compose_dir)}/docker-compose.yml && "
                           f"test -f {shq(compose_dir)}/prometheus.yml && echo yes || echo no")
        return out.strip() == "yes"

    def deploy_files(c):
        # fresh 环境：compose 编排（code 包）+ 按 inventory 动态生成 scrape 配置
        # （v3.5 修复：原样拷贝 conf/prometheus.yml 烙死 测试节点 targets，换环境 targets 全错必挂 healthcheck）
        # 数据目录须预建并授予容器运行时属主（prometheus=nobody 65534 / grafana=472），否则崩溃循环
        _lines = ["global:", "  scrape_interval: 5s", "scrape_configs:"]
        for _n in ctx.inv["nodes"].values():
            _lines.append(f'  - job_name: node-{_n["name"]}')
            _lines.append(f'    static_configs: [{{ targets: ["{_n["ip"]}:9100"] }}]')
        for _n in ctx.inv["nodes"].values():
            _lines.append(f'  - job_name: cadvisor-{_n["name"]}')
            _lines.append(f'    static_configs: [{{ targets: ["{_n["ip"]}:8080"] }}]')
        _prom_body = chr(10).join(_lines) + chr(10)
        cmds = (
            f"mkdir -p {shq(compose_dir)} && "
            f"tar xzf {shq(release)}/code/prom-compose.tar.gz -C {shq(compose_dir)} && "
            f"mkdir -p {shq(compose_dir)}/promdata {shq(compose_dir)}/gfdata && "
            f"chown 65534:65534 {shq(compose_dir)}/promdata && "
            f"chown 472:472 {shq(compose_dir)}/gfdata && "
            f"cat > {shq(compose_dir)}/prometheus.yml << 'PROMEOF'\n"
            f"{_prom_body}PROMEOF"
        )
        rc, out, err = c.run(cmds, timeout=120)
        if rc != 0:
            raise RuntimeError(f"prometheus compose 目录部署失败: {err.strip()[:200]}")

    def main_up(c):
        rc, out, _ = c.run("docker ps --format '{{.Names}}' | grep -cx -E 'prometheus|grafana'")
        return out.strip() == "2"

    def gf_env_ready(c):
        # .env 里有非空口令即视为就绪（不比对值，避免把口令带到 check 的返回值里）
        rc, out, _ = c.run(f"grep -qs '^GF_ADMIN_PASSWORD=..' "
                           f"{shq(compose_dir)}/{_GF_ENV} && echo yes || echo no")
        return out.strip() == "yes"

    def ensure_gf_env(c):
        pw = "".join(secrets.choice(_GF_ALNUM) for _ in range(24))
        rc, out, err = c.run(
            f"umask 077; printf 'GF_ADMIN_PASSWORD=%s\\n' {shq(pw)} > "
            f"{shq(compose_dir)}/{_GF_ENV} && chmod 600 {shq(compose_dir)}/{_GF_ENV} && "
            f"touch {shq(compose_dir)}/{_GF_PENDING}")
        if rc != 0:
            raise RuntimeError(f"Grafana 管理口令生成失败: {(err or out).strip()[:200]}")
        # 升级场景：grafana 容器已在跑，main 步骤的 check 会直接放过、不会执行
        # compose up，所以轮换必须在这里做；容器没起来时留给 compose_up 收尾。
        rc, out, _ = c.run("docker ps --format '{{.Names}}' | grep -qx grafana && echo yes || echo no")
        if out.strip() == "yes":
            rotate_gf_admin(c)

    def rotate_gf_admin(c):
        """存量环境把旧口令存在 grafana.db 里，env 改不动它——首次生成后重置一次。"""
        rc, out, _ = c.run(f"test -f {shq(compose_dir)}/{_GF_PENDING} && echo yes || echo no")
        if out.strip() != "yes":
            return
        cmd = ("docker exec grafana grafana cli admin reset-admin-password "
               f"\"$(sed -n 's/^GF_ADMIN_PASSWORD=//p' {shq(compose_dir)}/{_GF_ENV})\"")
        last = ""
        for _ in range(20):  # grafana 首次启动要 10~30s 才可用，给 60s 窗口
            rc, out, err = c.run(cmd, timeout=120)
            if rc == 0:
                c.run(f"rm -f {shq(compose_dir)}/{_GF_PENDING}")
                return
            last = (err or out).strip()[:200]
            time.sleep(3)
        raise RuntimeError(f"Grafana 管理口令重置失败（grafana.db 仍是旧口令）: {last}")

    def compose_up(c):
        rc, out, err = c.run(f"cd {shq(compose_dir)} && docker compose up -d", timeout=900)
        if rc != 0:
            raise RuntimeError(f"prom compose 启动失败: {err.strip()[:300]}")
        rotate_gf_admin(c)

    def agents_ready(c):
        bad = [n["name"] for n in ctx.inv["nodes"].values() if not _agents_up(n)]
        return not bad

    def install_agents(c):
        from engine.pull import _pull_bash
        # 全节点代理镜像：REGISTRY_HOST 已配置时逐节点内网拉取；未配置则跳过（沿用本地/公网）
        reg_host = ctx.q("REGISTRY_HOST", "")
        reg_user = ctx.q("REGISTRY_USER", "agentstack")
        reg_pass = ctx.q("REGISTRY_PASSWORD", "")
        errs = []
        for n in ctx.inv["nodes"].values():
            if reg_host:
                pull_b64 = _pull_bash(reg_host, reg_user, reg_pass, [CADVISOR_IMG, NODEX_IMG])
                rc, out, err = transport.run(n, f"echo {pull_b64} | base64 -d | bash", timeout=1800)
                if rc != 0 or "IMAGES-OK" not in out:
                    errs.append(f"{n['name']}: 镜像拉取失败 {(err or out).strip()[:150]}")
                    continue
            rc, out, err = transport.run(n, (
                f"docker rm -f cadvisor node-exporter 2>/dev/null; "
                f"docker run -d --name cadvisor --restart always -p 8080:8080 "
                f"-v /:/rootfs:ro -v /var/run:/var/run:ro -v /sys:/sys:ro -v /var/lib/docker/:/var/lib/docker:ro "
                f"{shq(CADVISOR_IMG)} && "
                f"docker run -d --name node-exporter --restart always -p 9100:9100 "
                f"-v /:/rootfs:ro -v /proc:/host/proc:ro -v /sys:/host/sys:ro "
                f"--pid host {shq(NODEX_IMG)}"), timeout=900)
            if rc != 0:
                errs.append(f"{n['name']}: {err.strip()[:150]}")
        if errs:
            raise RuntimeError("代理安装失败: " + "; ".join(errs))

    # ---- Locust 压测服务（obs 节点常驻，v3.4；对齐观测节点权威形态 agent-locust.service）----
    def _orch_ip():
        return next((n["ip"] for n in ctx.inv["nodes"].values()
                     if n.get("role") in ("orchestrator", "orch")), "")

    def locust_ready(c):
        rc, out, _ = c.run("systemctl is-active agent-locust")
        return out.strip() == "active"

    def locust_fresh(c):
        # v4.2：locustfile.py 强校验（venv 为运行时构建物不参与）；漂移即重装
        if not locust_ready(c):
            return False
        return tree_ready(release, "locust.tar.gz",
                          "/opt/agentstack/locust")(c)

    def compose_files_fresh(c):
        # v4.2：prom-compose.tar.gz 逐字节强校验；prometheus.yml 运行时按
        # inventory 再生成，入 ignore 白名单（原则：运行时生成物不校验）
        if not files_ready(c):
            return False
        return tree_ready(release, "prom-compose.tar.gz",
                          compose_dir, "", ignore=("prometheus.yml",))(c)

    def install_locust(c):
        orch_ip = _orch_ip()
        if not orch_ip:
            raise RuntimeError("inventory 无 orchestrator 节点，Locust 压测目标无法确定")
        loc_dir = "/opt/agentstack/locust"
        unit_b64 = base64.b64encode(LOCUST_UNIT.format(orch_ip=orch_ip).encode()).decode()
        cmds = (
            f"mkdir -p {shq(loc_dir)} && "
            f"tar xzf {shq(release)}/code/locust.tar.gz -C {shq(loc_dir)} && "
            f"[ -x {shq(loc_dir)}/venv/bin/locust ] || python3.11 -m venv {shq(loc_dir)}/venv && "
            f"{shq(loc_dir)}/venv/bin/pip install -q --no-index "
            f"--find-links {shq(release)}/wheels/locust locust && "
            f"echo {unit_b64} | base64 -d > /etc/systemd/system/agent-locust.service && "
            f"systemctl daemon-reload && systemctl enable --now agent-locust && systemctl restart agent-locust"
        )
        rc, out, err = c.run(cmds, timeout=600)
        if rc != 0:
            raise RuntimeError(f"Locust 安装失败: {(err or out).strip()[:300]}")

    return [
        {"id": "compose-files", "desc": "compose + prometheus.yml 部署（v4.2 强校验，yml 运行时再生成入 ignore）", "check": compose_files_fresh, "run": deploy_files},
        {"id": "grafana-cred", "desc": "Grafana 管理口令（compose 目录现场生成 .env 0600，不入包）", "check": gf_env_ready, "run": ensure_gf_env},
        images_step(ctx, [PROM_IMG, GRAFANA_IMG, CADVISOR_IMG, NODEX_IMG]),
        {"id": "main", "desc": "prometheus + grafana（compose，含 GF_AUTH_PROXY env）", "check": main_up, "run": compose_up},
        {"id": "agents", "desc": "全节点 cadvisor + node-exporter（daemonset 语义）", "check": agents_ready, "run": install_agents},
        {"id": "locust", "desc": "Locust 压测服务（:8089 常驻，压 orchestrator :8000；v4.2 locustfile 强校验）", "check": locust_fresh, "run": install_locust},
    ]


def healthcheck(ctx):
    # 验收口径：prom targets up 数 >= 节点数 x 2；
    # compose 刚拉起（destroy→install 循环）时 targets 爬坡需时，加 90s 重试窗口（v3.3 实测修正）
    expect = len(ctx.inv["nodes"]) * 2
    deadline = time.time() + 90
    while True:
        rc, out, _ = ctx.run(
            "curl -s http://127.0.0.1:9090/api/v1/targets | grep -o '\"health\":\"up\"' | wc -l; "
            "curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:3300/login")
        lines = out.strip().splitlines()
        up = int(lines[0]) if lines and lines[0].strip().isdigit() else 0
        gf = lines[1].strip() if len(lines) > 1 else "?"
        ok = up >= expect and gf == "200"
        detail = f"targets up {up}/{expect} + grafana {gf}" if ok else f"targets up {up}/{expect}, grafana {gf}"
        if ok or time.time() >= deadline:
            return (ok, detail)
        time.sleep(10)


def destroy_steps(ctx):
    compose_dir = ctx.q("COMPOSE_DIR", "/opt/agentstack/prometheus")

    def cleaned(c):
        rc, out, _ = c.run("docker ps -a --format '{{.Names}}' | grep -cx -E 'prometheus|grafana'")
        main_gone = out.strip() == "0"
        rc, out, _ = c.run("systemctl is-active agent-locust")
        locust_gone = out.strip() != "active"
        return (main_gone and locust_gone
                and not [_agents_up(n) for n in ctx.inv["nodes"].values() if _agents_up(n)])

    def clean(c):
        c.run(f"cd {shq(compose_dir)} && docker compose down")
        for n in ctx.inv["nodes"].values():
            transport.run(n, "docker rm -f cadvisor node-exporter")
        # Locust 常驻服务下线 + 目录清理（v3.4，销毁对称性：回裸系统）
        c.run("systemctl disable --now agent-locust 2>/dev/null; "
              "rm -f /etc/systemd/system/agent-locust.service; systemctl daemon-reload; "
              "rm -rf /opt/agentstack/locust")

    return [{"id": "all-off", "desc": "主 compose down + 全节点删代理（promdata/gfdata 保留）", "check": cleaned, "run": clean}]
