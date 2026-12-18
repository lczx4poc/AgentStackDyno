"""sharedstore 组件：NFS 共享存储（server=放置节点，clients=其余节点）

消解技术债：编排节点 fs MCP 的 /opt/agentstack/workspace 与沙箱节点 /workspace 目录漂移——
统一导出编排节点 workspace，各节点挂载同一物理目录。
安装步骤幂等：包 → 导出目录 → /etc/exports → exportfs；客户端：nfs-common → fstab → mount。
"""
import re
import shlex
from engine import transport

EXPORT_PATH_DEFAULT = "/opt/agentstack/workspace"


def _server_node(inv, ctx):
    # server = 本组件放置节点（契约 default_placement=orchestrator）
    return ctx.node


def _client_nodes(inv):
    from engine import planner
    return [n for n in inv["nodes"].values()
            if n["role"] != "orchestrator"]


def steps(ctx):
    export_path = ctx.q("EXPORT_PATH", EXPORT_PATH_DEFAULT)
    subnet = ctx.q("SUBNET", "*")

    def pkg_ready(c):
        rc, out, _ = c.run("dpkg -s nfs-kernel-server 2>/dev/null | grep -c '^Status: install ok'")
        return out.strip() == "1"

    def install_pkg(c):
        c.run(f"dpkg -i {shlex.quote(ctx.q('RELEASE_DIR', '/opt/agentstack/release'))}/debs/nfs-kernel-server*.deb 2>/dev/null || apt-get install -y nfs-kernel-server")

    def exports_ready(c):
        rc, out, _ = c.run(f"grep -c '{export_path} ' /etc/exports 2>/dev/null")
        # 多命令场景取末行判定（双 grep 会输出两行 0，整串比对恒非 0 的存量 bug 已修）
        lines = [x.strip() for x in out.strip().splitlines() if x.strip()]
        if not (bool(lines) and lines[-1] not in ("", "0")):
            return False
        # v3.55：目录属主必须对齐沙箱容器 uid 1000 —— 沙箱以 uid1000 写 /workspace，
        # root:root 755 的服务端目录会 Permission denied，模型被迫把产物落 /tmp（容器局部）
        # → 产物 API 只认 /workspace → 列表为空（测试节点 fresh 实测暴露；主节点系历史手工 chown 掩盖）。
        rc, out, _ = c.run(f"stat -c '%u' {shlex.quote(export_path)} 2>/dev/null")
        return out.strip() == "1000"

    def write_exports(c):
        line = f"{export_path} {subnet}(rw,sync,no_subtree_check,no_root_squash)\n"
        c.run(f"mkdir -p {shlex.quote(export_path)} && chown -R 1000:1000 {shlex.quote(export_path)}")
        c.run(f"grep -qF '{export_path} ' /etc/exports || echo '{line}' >> /etc/exports")

    def exported(c):
        c.run("exportfs -ra; systemctl enable --now nfs-kernel-server")
        # 服务可能因依赖半配置态启动失败（dpkg -i 单包残留），复查并自修复一次
        rc, out, _ = c.run("systemctl is-active nfs-kernel-server")
        if out.strip() != "active":
            c.run("DEBIAN_FRONTEND=noninteractive dpkg --configure -a; "
                  "DEBIAN_FRONTEND=noninteractive apt-get -f install -y; "
                  "exportfs -ra; systemctl enable --now nfs-kernel-server")
        rc, out, _ = c.run(f"exportfs -s | grep -c {shlex.quote(export_path)}; systemctl is-active nfs-kernel-server")
        lines = out.strip().splitlines()
        return len(lines) == 2 and lines[0].strip() not in ("", "0") and lines[1].strip() == "active"

    # v3.55：server_ip 提前取好 —— selffix 步骤（必须排在 export-active 之前）要用它判定自环
    server_ip = ctx.server_ip()          # 含本机归一场景，见 runner.Ctx.server_ip

    # ---- v3.55：清除服务端「自己挂自己」的 fstab 残留 ----
    # 残留（形如 <本机>:/opt/agentstack/workspace /opt/agentstack/workspace nfs ...）会生成
    # opt-agentstack-workspace.mount 单元，与 nfs-kernel-server 的 order-with-mounts 约束
    # 形成 ordering cycle（Transaction order is cyclic）→ 服务 enable 必失败 → 客户端挂不上
    # → 沙箱 /workspace 为空 → Portal 产物列表为空。必须排在 export-active 之前清掉。
    # 需同时覆盖两种历史写法：本机 IP（v3.5 之后）与 127.0.0.1（此前 ctx.node 为 None 时）。
    def _self_re():
        """匹配「服务端自挂载行」的正则。源端属于本机且目标挂载点 == export_path。

        用 grep -E 而非 awk：awk 模式需单引号包裹，而命令要经 c.run → subprocess(shell=True)
        多层 shell 传递，单引号极易被吃掉（实测 Syntax error: "(" unexpected）。
        """
        hosts = [server_ip, "127.0.0.1", "localhost"]
        alts = "|".join(re.escape("%s:%s" % (h, export_path)) for h in hosts)
        return "^([^#]*#)*(%s)[[:space:]]+%s([[:space:]]|$)" % (alts, re.escape(export_path))

    def selffix_ready(c):
        """fstab 里是否还有「服务端挂自己」的 workspace 行（含 127.0.0.1 写法）。"""
        rc, out, _ = c.run("grep -E -c '%s' /etc/fstab || true" % _self_re())
        got = [x.strip() for x in (out or "").splitlines() if x.strip()]
        return not (got and got[-1] not in ("", "0"))

    def fix_selffix(c):
        # 反向过滤：剔除自环行后写回；客户端挂载行（源为其它 IP）保留
        rc, out, err = c.run(
            "cp /etc/fstab /etc/fstab.bak_agentself && "
            "(grep -v -E '%s' /etc/fstab.bak_agentself > /etc/fstab || true) && "
            "systemctl daemon-reload && echo '[selffix] 已清除服务端自挂载残留'"
            % _self_re(), timeout=120)
        if rc != 0:
            raise RuntimeError("清除服务端自挂载残留失败: %s" % (err or out).strip()[:200])
        c.run("systemctl stop opt-agentstack-workspace.mount >/dev/null 2>&1 || true; "
              "systemctl daemon-reload", timeout=60)

    steps = [
        # 必须排在 export-active 之前：自环未清就 enable 服务会撞 ordering cycle 而失败
        {"id": "selffix", "desc": "清除服务端自挂载残留（自环会导致 nfs-kernel-server 事务循环而启不来）",
         "check": selffix_ready, "run": fix_selffix},
        {"id": "pkg", "desc": "nfs-kernel-server 安装（部署载荷 debs 优先）", "check": pkg_ready, "run": install_pkg},
        {"id": "exports", "desc": f"/etc/exports 声明 {export_path}", "check": exports_ready, "run": write_exports},
        {"id": "export-active", "desc": "exportfs -ra 生效并启用服务", "check": exported, "run": lambda c: None},
    ]

    # 客户端步骤：仿 observability daemonset 语义，从控制节点经 transport 逐 worker 节点执行

    def _mounted(n):
        if n.get("ip") == server_ip:
            return True  # all-in-one：物理同机即服务端本地目录，禁自挂（fstab 环教训）
        rc, out, _ = transport.run(n, f"mountpoint -q {shlex.quote(export_path)} && echo yes || echo no")
        return out.strip() == "yes"

    def clients_ready(c):
        # 过滤条件必须与 install_clients 同源：服务端角色 + all-in-one 本机 IP 都不需要客户端挂载。
        # 漏掉任一条都会造成「check 恒 False → run 什么都不做 → 复查不通过」的死循环。
        bad = [n["name"] for n in ctx.inv["nodes"].values()
               if n["role"] != "orchestrator" and n.get("ip") != server_ip and not _mounted(n)]
        return not bad

    def install_clients(c):
        errs = []
        for n in ctx.inv["nodes"].values():
            if n["role"] == "orchestrator":
                continue  # 服务端严禁自挂（loopback 再导出 fsid= required 全拒，E3 教训）
            if n.get("ip") == server_ip:
                continue  # all-in-one：物理同机，同上禁自挂
            rc, _, err = transport.run(n, (
                f"dpkg -s nfs-common >/dev/null 2>&1 || "
                f"(DEBIAN_FRONTEND=noninteractive dpkg --configure -a; "
                f"dpkg -i {shlex.quote(ctx.q('RELEASE_DIR', '/opt/agentstack/release'))}/debs/nfs-common*.deb "
                f"{shlex.quote(ctx.q('RELEASE_DIR', '/opt/agentstack/release'))}/debs/rpcbind*.deb "
                f"{shlex.quote(ctx.q('RELEASE_DIR', '/opt/agentstack/release'))}/debs/libnfsidmap1*.deb 2>/dev/null "
                f"|| DEBIAN_FRONTEND=noninteractive apt-get -f install -y "
                f"|| DEBIAN_FRONTEND=noninteractive apt-get install -y nfs-common); "
                f"mkdir -p {shlex.quote(export_path)}; "
                f"grep -q ':{export_path} ' /etc/fstab || "
                f"echo '{server_ip}:{export_path} {export_path} nfs defaults,_netdev 0 0' >> /etc/fstab; "
                f"mountpoint -q {shlex.quote(export_path)} || mount -a"), timeout=300)
            if rc != 0 or not _mounted(n):
                errs.append(f"{n['name']}: {(err or '').strip()[:150]}")
        if errs:
            raise RuntimeError("客户端挂载失败: " + "; ".join(errs))

    steps.append({"id": "clients", "desc": f"各 worker 节点 nfs-common+fstab+挂载 {server_ip}:{export_path}",
                  "check": clients_ready, "run": install_clients})
    return steps


def client_steps(ctx, server_ip, export_path):
    """客户端节点步骤（在 worker 节点上执行）"""

    def pkg_ready(c):
        rc, out, _ = c.run("dpkg -s nfs-common 2>/dev/null | grep -c '^Status: install ok'")
        return out.strip() == "1"

    def install_pkg(c):
        c.run(f"dpkg -i {shlex.quote(ctx.q('RELEASE_DIR', '/opt/agentstack/release'))}/debs/nfs-common*.deb 2>/dev/null || apt-get install -y nfs-common")

    def fstab_ready(c):
        rc, out, _ = c.run(f"grep -c ':{export_path} ' /etc/fstab 2>/dev/null")
        return out.strip() not in ("", "0")

    def write_fstab(c):
        line = f"{server_ip}:{export_path} {export_path} nfs defaults,_netdev 0 0\n"
        c.run(f"mkdir -p {shlex.quote(export_path)}")
        c.run(f"grep -q ':{export_path} ' /etc/fstab || echo '{line}' >> /etc/fstab")

    def mounted(c):
        c.run("mountpoint -q " + shlex.quote(export_path) + " || mount -a")
        rc, out, _ = c.run("mountpoint -q " + shlex.quote(export_path) + " && echo yes || echo no")
        return out.strip() == "yes"

    return [
        {"id": "pkg", "desc": "nfs-common 安装", "check": pkg_ready, "run": install_pkg},
        {"id": "fstab", "desc": f"fstab 声明 {server_ip}:{export_path}", "check": fstab_ready, "run": write_fstab},
        {"id": "mount", "desc": "挂载生效", "check": mounted, "run": lambda c: None},
    ]


def healthcheck(ctx):
    export_path = ctx.q("EXPORT_PATH", EXPORT_PATH_DEFAULT)
    rc, out, _ = ctx.run(f"exportfs -s 2>/dev/null | grep -F {shlex.quote(export_path)}")
    ok = export_path in out
    return (ok, f"exportfs 含 {export_path}" if ok else f"exportfs 未含 {export_path}: {out.strip()!r}")


def destroy_steps(ctx):
    export_path = ctx.q("EXPORT_PATH", EXPORT_PATH_DEFAULT)
    server_ip = ctx.server_ip()          # 含本机归一场景，见 runner.Ctx.server_ip

    def _unmounted(n):
        if n.get("ip") == server_ip:
            return True  # all-in-one：物理同机无客户端挂载
        rc, out, _ = transport.run(n, f"mountpoint -q {shlex.quote(export_path)} && echo yes || echo no")
        return out.strip() != "yes"

    def clients_clean(c):
        bad = [n["name"] for n in ctx.inv["nodes"].values() if n["role"] != "orchestrator" and not _unmounted(n)]
        return not bad

    def umount_clients(c):
        for n in ctx.inv["nodes"].values():
            if n["role"] == "orchestrator" or n.get("ip") == server_ip:
                continue
            transport.run(n, (f"mountpoint -q {shlex.quote(export_path)} && umount {shlex.quote(export_path)}; "
                              f"sed -i '\\|:{export_path} |d' /etc/fstab"))

    def unexported(c):
        rc, out, _ = c.run(f"grep -c '^{export_path} ' /etc/exports 2>/dev/null")
        return out.strip() in ("", "0")

    def unexport(c):
        c.run(f"sed -i '\\|^{export_path} |d' /etc/exports; exportfs -ra")

    return [
        {"id": "clients-off", "desc": "各 worker 卸载并清理 fstab（数据保留）", "check": clients_clean, "run": umount_clients},
        {"id": "unexport", "desc": "移除导出声明（数据保留）", "check": unexported, "run": unexport},
    ]


def reset_steps(ctx):
    """v3.4-T2 L1 轻量重置：清空 workspace 导出内容（任务文件/上传物），导出声明与挂载不动。
    各节点挂载仍指向同一物理目录，清空即全集群业务文件归零。"""
    export_path = ctx.q("EXPORT_PATH", EXPORT_PATH_DEFAULT)

    def cleared(c):
        rc, out, _ = c.run(f"find {shlex.quote(export_path)} -mindepth 1 -maxdepth 1 2>/dev/null | wc -l")
        return out.strip() in ("", "0")

    def clear(c):
        c.run(f"find {shlex.quote(export_path)} -mindepth 1 -maxdepth 1 -exec rm -rf {{}} + 2>/dev/null; true")

    return [{"id": "workspace-clear", "desc": f"workspace 导出内容清空（{export_path}）", "check": cleared, "run": clear}]
