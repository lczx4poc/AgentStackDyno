"""sandbox 组件：代码执行沙箱容器 + 宿主代码执行桥（沙箱节点）

两部分：
  容器 sandbox-1（agent-sandbox:py311-v24，sandbox-net，bind /opt/agentstack/workspace->/workspace）
    —— v3.1 随工消化技术债：CMD 由沿袭的 sleep 900（15 分钟重启）改为 sleep infinity 常驻。
  宿主桥 agent-sandbox-bridge（uvicorn runner:app :8100，docker SDK 按容器名 exec）
    —— v3.1 纳管：原为 nohup 游离进程（PPID=1，重启不自启），注册为 systemd 单元。

destroy：删容器/网络/桥单元。
"""
import shlex
from engine.transport import shell_quote as shq

from engine.components._fresh import tree_ready


CONTAINER = "sandbox-1"
NET = "sandbox-net"
BRIDGE_UNIT = "agent-sandbox-bridge"


def steps(ctx):
    # v3.5：v25 起沙箱预装办公文档四库（openpyxl/python-docx/pypdf，图表库 v24 已内置）
    image = ctx.q("SANDBOX_IMAGE", "agent-sandbox:py311-v25")
    # v3.55：跨 registry 镜像分发。image_src = 镜像来源 registry（通常是
    # 发行方/中心 registry）；为空时行为与原先一致（只从本集群 reg_host 拉）。
    image_src = (ctx.q("SANDBOX_IMAGE_SRC", "") or "").strip()
    image_src_user = (ctx.q("SANDBOX_IMAGE_SRC_USER", "") or "").strip()
    image_src_pass = (ctx.q("SANDBOX_IMAGE_SRC_PASSWORD", "") or "").strip()
    workspace = ctx.q("WORKSPACE", "/opt/agentstack/workspace")
    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")
    # v4.1：出口管控。egress_mode = open（存量默认，网络可出网）| proxy（新建默认，白名单经 agent-egress）。
    egress_mode = (ctx.q("EGRESS_MODE", "open") or "open").strip().lower()
    egress_proxy_port = int(ctx.q("EGRESS_PROXY_PORT", 3128) or 3128)
    egress_allow_file = ctx.q("EGRESS_ALLOW_FILE", "/etc/agentstack/egress-allow.txt")

    def code_ready(c):
        rc, out, _ = c.run("test -f /opt/agentstack/sandbox/runner.py && "
                           "test -x /opt/agentstack/sandbox/venv/bin/uvicorn && echo yes || echo no")
        return out.strip() == "yes"

    def code_fresh(c):
        # v4.2：桥代码与 sandbox.tar.gz 逐字节强校验（第二集群 stale 实证）
        if not code_ready(c):
            return False
        return tree_ready(release, "sandbox.tar.gz", "/opt/agentstack", "sandbox")(c)

    def install_code(c):
        # 桥接代码（release/code/sandbox.tar.gz）+ 桥 venv（release/wheels/sandbox 离线）
        # venv 解释器优先 python3.11（wheels 以 3.11 口径下载）
        # v4.2 修复：子包自带 sandbox/ 前缀，原 -C /opt/agentstack/sandbox
        # 会嵌套成 sandbox/sandbox/（实证）——改解到 /opt/agentstack
        cmds = (
            f"mkdir -p /opt/agentstack/sandbox && "
            f"tar xzf {shq(release)}/code/sandbox.tar.gz -C /opt/agentstack && "
            f"PY311=$(command -v python3.11 || command -v python3) && "
            f"$PY311 -m venv /opt/agentstack/sandbox/venv && "
            f"/opt/agentstack/sandbox/venv/bin/pip install --no-index --find-links {shq(release)}/wheels/sandbox "
            f"-r {shq(release)}/wheels/sandbox/requirements.txt"
        )
        rc, out, err = c.run(cmds, timeout=900)
        if rc != 0:
            raise RuntimeError(f"沙箱桥代码/venv 部署失败: {err.strip()[:300]}")

    def net_ready(c):
        rc, out, _ = c.run(f"docker network ls --format '{{{{.Name}}}}' | grep -cx {shq(NET)}")
        return out.strip() == "1"

    def create_net(c):
        # v3.5 修复：网段被占（如 all-in-one 下 prometheus_default 抢占默认池）时回退自动分配
        # v4.1：proxy 模式加 --internal 禁止出网；open 模式保持原状（可出网）
        if egress_mode == "proxy":
            c.run(f"docker network create --internal --subnet 172.18.0.0/16 {NET} 2>/dev/null "
                  f"|| docker network create --internal {NET}")
        else:
            c.run(f"docker network create --subnet 172.18.0.0/16 {NET} 2>/dev/null "
                  f"|| docker network create {NET}")

    # v4.1：出口正向代理容器（仅 proxy 模式）。双网卡：一卡挂 sandbox-net（沙箱访问），
    # 一卡挂默认 bridge（访问公网/客户内网）。ACL 白名单写入 /etc/agentstack/egress-allow.txt。
    def egress_ready(c):
        if egress_mode != "proxy":
            return True
        rc, out, _ = c.run("docker ps --format '{{.Names}}' | grep -cx agent-egress")
        return out.strip() == "1"

    def install_egress(c):
        if egress_mode != "proxy":
            return
        # 白名单文件：默认放行 pip 安装所需域；用户追加项来自 [egress] extra_allow / 门户页
        c.run(f"install -d -m 0750 /etc/agentstack; "
              f"[ -f {shq(egress_allow_file)} ] || printf '%s\\n' "
              f"pypi.org files.pythonhosted.org > {shq(egress_allow_file)}; "
              f"chmod 0640 {shq(egress_allow_file)}")
        cmds = (
            f"docker rm -f agent-egress 2>/dev/null; "
            f"docker run -d --name agent-egress --network {NET} --restart always "
            f"--cap-drop ALL --cap-add NET_BIND_SERVICE "
            f"-p 127.0.0.1:{egress_proxy_port}:{egress_proxy_port} "
            f"-v {shq(egress_allow_file)}:/etc/egress-allow.txt:ro "
            f"agent-egress:latest"
        )
        rc, out, err = c.run(cmds, timeout=600)
        if rc != 0:
            raise RuntimeError(f"出口代理创建失败: {err.strip()[:300]}")
        # 第二网卡桥接到宿主默认 bridge，供代理转发（沙箱容器无法直连公网）
        c.run(f"docker network connect bridge agent-egress 2>/dev/null || true")

    def container_resident(c):
        # 必须同时满足：Up + CMD 为 sleep infinity（沿袭 sleep 900 视为不满足，触发重建）
        rc, out, _ = c.run(
            f"docker ps --format '{{{{.Names}}}}' | grep -cx {shq(CONTAINER)}; "
            f"docker inspect {CONTAINER} --format '{{{{json .Config.Cmd}}}}' 2>/dev/null")
        lines = out.strip().splitlines()
        return len(lines) == 2 and lines[0].strip() == "1" and "infinity" in lines[1]

    def recreate_container(c):
        # v4.1：proxy 模式给容器注入 HTTP_PROXY/HTTPS_PROXY（指向 agent-egress），
        # NO_PROXY 保留本机回环；open 模式不带任何代理变量（与 v3.8 行为一致）。
        proxy_env = ""
        if egress_mode == "proxy":
            proxy_env = (
                f"-e HTTP_PROXY=http://agent-egress:{egress_proxy_port} "
                f"-e HTTPS_PROXY=http://agent-egress:{egress_proxy_port} "
                f"-e NO_PROXY=localhost,127.0.0.1 "
            )
        cmds = (
            f"docker rm -f {CONTAINER} 2>/dev/null; "
            f"docker run -d --name {CONTAINER} --network {NET} --restart always "
            f"{proxy_env}"
            f"-v {shq(workspace)}:/workspace {shq(image)} sleep infinity"
        )
        rc, out, err = c.run(cmds, timeout=600)
        if rc != 0:
            raise RuntimeError(f"沙箱容器重建失败: {err.strip()[:300]}")

    def bridge_unit_ready(c):
        rc, out, _ = c.run(f"systemctl cat {BRIDGE_UNIT} >/dev/null 2>&1 && echo unit-yes; systemctl is-active {BRIDGE_UNIT}")
        lines = out.strip().splitlines()
        return len(lines) == 2 and lines[0].strip() == "unit-yes" and lines[1].strip() == "active"

    def register_bridge(c):
        # v4.1：proxy 模式给 bridge 单元注入 SBX_HTTP_PROXY，使用户池容器也走出口代理。
        proxy_env = ""
        if egress_mode == "proxy":
            proxy_env = "Environment=SBX_HTTP_PROXY=http://agent-egress:%d\n" % egress_proxy_port
        unit = (
            "[Unit]\n"
            "Description=AgentStack sandbox code-exec bridge (:8100)\n"
            "After=docker.service\n"
            "Requires=docker.service\n\n"
            "[Service]\n"
            "WorkingDirectory=/opt/agentstack/sandbox\n"
            + proxy_env +
            "ExecStart=/opt/agentstack/sandbox/venv/bin/uvicorn runner:app --host 0.0.0.0 --port 8100\n"
            "Restart=always\n"
            "RestartSec=5\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )
        local = "/tmp/agent-sandbox-bridge.service"
        with open(local, "w", encoding="utf-8") as f:
            f.write(unit)
        c.put_file(local, f"/etc/systemd/system/{BRIDGE_UNIT}.service")
        # 收编游离 nohup 进程：[u]vicorn 字符类避免 pkill 匹配到承载命令的远端 shell 自身
        rc, out, err = c.run(
            f"systemctl daemon-reload; pkill -f '[u]vicorn runner:app' 2>/dev/null; sleep 1; "
            f"systemctl enable --now {BRIDGE_UNIT}; sleep 1; systemctl is-active {BRIDGE_UNIT}")
        if "active" not in [x.strip() for x in out.strip().splitlines()]:
            raise RuntimeError(f"桥接服务纳管失败: {(out + err).strip()[:300]}")

    def bridge_port(c):
        rc, out, _ = c.run("ss -tln | grep -c ':8100 '")
        return out.strip() == "1"

    # 中央 registry 拉取沙箱镜像（fresh 禁外网；与 tracing 同一模式）
    reg_host = ctx.q("REGISTRY_HOST", "")
    reg_user = ctx.q("REGISTRY_USER", "agentstack")
    reg_pass = ctx.q("REGISTRY_PASSWORD", "")

    def image_ready(c):
        if not reg_host:
            return True
        rc, out, _ = c.run(f"docker image inspect {shq(image)} >/dev/null 2>&1 && echo yes || echo no")
        return out.strip() == "yes"

    def pull_image(c):
        if not reg_host:
            return
        import base64 as _b64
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
        bash = f"""set -e
ST=$(echo {py_b64} | base64 -d | python3)
if [ "$ST" = "CHANGED" ]; then systemctl restart docker; sleep 4; docker start $(docker ps -aq) >/dev/null 2>&1 || true; fi
echo {shq(reg_pass)} | docker login {shq(reg_host)} -u {shq(reg_user)} --password-stdin >/dev/null
docker pull "{reg_host}/{image}" && docker tag "{reg_host}/{image}" "{image}"
echo IMAGE-OK
"""
        b64 = _b64.b64encode(bash.encode()).decode()
        rc, out, err = c.run(f"echo {b64} | base64 -d | bash", timeout=1200)
        if rc == 0 and "IMAGE-OK" in out:
            return
        # ---- 中继兜底：从 image_src 拉取 → 打本地 tag → 推入本集群 registry ----
        # v3.55：此前只有「从本集群 registry 拉」一条路，而 fresh 环境该 registry
        # 里没有镜像 → image 步骤失败（多节点环境验证时都需手工预热）。
        if not image_src:
            raise RuntimeError(f"中央 registry 沙箱镜像拉取失败: {(err or out).strip()[:300]}")

        mark = "___AS_IMG_SRC___"
        relay_py = (
            "import json, os\n"
            "addr = %r\n"
            "p = '/etc/docker/daemon.json'\n"
            "d = json.load(open(p)) if os.path.exists(p) else {}\n"
            "d.setdefault('storage-driver', 'overlay2')\n"
            "ir = d.setdefault('insecure-registries', [])\n"
            "if addr not in ir:\n"
            "    ir.append(addr)\n"
            "    json.dump(d, open(p, 'w'), indent=2)\n"
            "    print('CHANGED')\n"
            "else:\n"
            "    print('OK')\n" % image_src
        )
        relay = f"""set -e
ST=$(echo {shq(_b64.b64encode(relay_py.encode()).decode())} | base64 -d | python3)
if [ "$ST" = "CHANGED" ]; then systemctl restart docker; sleep 4; docker start $(docker ps -aq) >/dev/null 2>&1 || true; fi
echo {shq(image_src_pass or reg_pass)} | docker login {shq(image_src)} -u {shq(image_src_user or reg_user)} --password-stdin >/dev/null
docker pull {shq(image_src + "/" + image)}
docker tag {shq(image_src + "/" + image)} {shq(image)}
echo {shq(reg_pass)} | docker login {shq(reg_host)} -u {shq(reg_user)} --password-stdin >/dev/null
docker tag {shq(image_src + "/" + image)} {shq(reg_host + "/" + image)}
docker push {shq(reg_host + "/" + image)} >/dev/null
echo RELAY-OK
"""
        rb64 = _b64.b64encode(relay.encode()).decode()
        rc2, out2, err2 = c.run(f"echo {rb64} | base64 -d | bash", timeout=1800)
        if rc2 != 0 or "RELAY-OK" not in out2:
            raise RuntimeError(
                "沙箱镜像分发失败：registry %s 无该镜像，且从来源 %s 中继也失败: %s"
                % (reg_host, image_src, (err2 or out2).strip()[:260]))
        print("  [镜像中继] 已从 %s 拉取并推入本集群 registry %s" % (image_src, reg_host))

    return [
        {"id": "net", "desc": "docker 网络 sandbox-net", "check": net_ready, "run": create_net},
        {"id": "egress", "desc": "出口代理 agent-egress（proxy 模式；open 跳过）", "check": egress_ready, "run": install_egress},
        {"id": "code", "desc": "桥代码 + venv（强校验：与 code 子包逐字节一致）", "check": code_fresh, "run": install_code},
        {"id": "image", "desc": "沙箱镜像就绪（fresh: 中央 registry 拉取）", "check": image_ready, "run": pull_image},
        {"id": "container", "desc": "sandbox-1 常驻运行（sleep infinity，废除沿袭 sleep 900）", "check": container_resident, "run": recreate_container},
        {"id": "bridge-unit", "desc": "宿主桥注册为 systemd 单元（收编游离进程）", "check": bridge_unit_ready, "run": register_bridge},
        {"id": "bridge-port", "desc": ":8100 桥接监听", "check": bridge_port, "run": lambda c: None},
    ]


def healthcheck(ctx):
    rc, out, _ = ctx.run(
        f"docker exec {CONTAINER} python3 -c 'print(1)'; ss -tln | grep -c ':8100 '; "
        f"mountpoint -q /opt/agentstack/workspace && echo nfs-ok || echo nfs-missing")
    lines = out.strip().splitlines()
    ok = len(lines) >= 3 and lines[0].strip() == "1" and lines[1].strip() == "1"
    nfs = lines[2].strip() if len(lines) > 2 else "?"
    detail = f"容器可执行 + :8100 监听 + workspace={'NFS' if nfs == 'nfs-ok' else nfs}"
    return (ok, detail if ok else f"异常: {out.strip()!r}")


def destroy_steps(ctx):
    def cleaned(c):
        rc, out, _ = c.run(
            f"docker ps -a --format '{{{{.Names}}}}' | grep -cx {shq(CONTAINER)}; "
            f"docker network ls --format '{{{{.Name}}}}' | grep -cx {shq(NET)}; systemctl is-active {BRIDGE_UNIT}")
        lines = out.strip().splitlines()
        return len(lines) == 3 and lines[0].strip() == "0" and lines[1].strip() == "0" and lines[2].strip() != "active"

    def clean(c):
        c.run(f"docker rm -f {CONTAINER}; docker network rm {NET}; systemctl disable --now {BRIDGE_UNIT}")

    return [{"id": "all-off", "desc": "删容器/网络/桥单元（镜像与 workspace 数据保留）", "check": cleaned, "run": clean}]
