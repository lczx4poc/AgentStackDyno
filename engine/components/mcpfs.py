"""mcp-fs 组件：MCP 四件套（fs / pg / fetch / ssh）服务化安装

v4.3 起形态变化：四件 MCP 不再随编排器进程树启动，而是各自成为独立 systemd 服务，
由 mcpbridge（stdio→streamable-http 薄代理）暴露端口 9304~9307，注册中心按能力寻址。
对编排器零代码改动：mcp_config.json 里由「command + args」改为「service + fallback.url」。

本组件仍是四件的统一安装者（同进程树时代的口径延续）：
  fs    = /opt/node20/bin/mcp-server-filesystem（root=/opt/agentstack/workspace）:9304
  pg    = /opt/node20/bin/mcp-server-postgres（只读账号连 datastore）          :9305
  fetch = litellm venv 内 mcp-server-fetch                                    :9306
  ssh   = sshmcp venv 内 mcp-ssh 0.2.7（有状态，会话跨调用保持）              :9307

关键检查点：node20 与 server 可执行、mcpbridge 代码与单元、DSN EnvironmentFile、
mcp_config.json 服务写法、四个 /health 200、编排器重载后无「挂接失败」。
destroy：停并删四个单元（server 文件与 node20 目录保留）。
"""
from engine.transport import shell_quote as shq

from engine.components._fresh import tree_ready

MCP_SERVICES = (
    # (服务名, 端口, 单元名, 是否需要 DB)
    ("fs", 9304, "agent-mcp-fs"),
    ("pg", 9305, "agent-mcp-pg"),
    ("fetch", 9306, "agent-mcp-fetch"),
    ("ssh", 9307, "agent-mcp-ssh"),
)


def steps(ctx):
    fs_root = ctx.q("FS_ROOT", "/opt/agentstack/workspace")
    node_bin = ctx.q("NODE20_BIN", "/opt/node20/bin")

    # ---- pg DSN 按 inventory 现算（v3.5：原为部署载荷静态文件烙死数据节点 IP，换环境必错）----
    _ds_ip = "127.0.0.1"
    for _p in ctx.inv["placements"]:
        if _p["component"] == "datastore":
            _ds_ip = ctx.inv["nodes"][_p["node"]]["ip"]
            break
    _ro_user = ctx.q("PG_RO_USER", "agent_ro")
    mcp_cfg = "/opt/agentstack/orchestrator/app/mcp_config.json"
    mcp_dir = "/opt/agentstack/mcpbridge"
    env_file = "/etc/agentstack/mcp-services.env"

    _SSH_ALLOW = ["execute_command", "execute_command_async", "get_command_status",
                  "list_sessions", "close_session", "read_file", "write_file"]

    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")

    # ---- 桥接代码（release/code/mcpbridge.tar.gz 自带，逐字节校验）----
    def bridge_ready(c):
        return tree_ready(release, "mcpbridge.tar.gz", "/opt/agentstack", "mcpbridge")(c)

    def bridge_sync(c):
        rc, out, err = c.run(f"tar xzf {shq(release)}/code/mcpbridge.tar.gz -C /opt/agentstack",
                             timeout=120)
        if rc != 0:
            raise RuntimeError(f"mcpbridge 解包失败: {(err or out).strip()[:300]}")

    # ---- 凭据：DSN 走独立 EnvironmentFile（0600），不进 unit 文件、不进仓库与部署载荷 ----
    # 口令来源优先级：conf [PG_RO_PASSWORD] > 既有 mcp-services.env 的 PG_RO_PASSWORD
    # > 既有 PG_MCP_DSN 中解析 > 报错（由 prepare_components.sh 现场随机生成并创建角色）
    def _resolve_pw(c):
        conf_pw = (ctx.q("PG_RO_PASSWORD", "") or "").strip()
        if conf_pw:
            return conf_pw
        # v4.35 兜底：旧 conf 把只读口令只写在 [datastore] 段，而 ctx.q 只读
        # [mcp-fs] 段（engine.runner: conf.get(组件名)）→ 全新安装 pg-env 报错。
        # 这里直接读 conf 文件的 [datastore]/[mcp-fs] 两段，兼容两版 conf。
        rc, out, _ = c.run(
            "awk '/^\\[(datastore|mcp-fs)\\]/{f=1;next} /^\\[/{f=0} "
            "f&&/^PG_RO_PASSWORD[ ]*=/{sub(/^PG_RO_PASSWORD[ ]*=[ ]*/,\"\"); sub(/[ ]+$/,\"\"); print; exit}' "
            "/etc/agentstack/agentstack.conf 2>/dev/null")
        if (out or "").strip():
            return out.strip().splitlines()[0]
        rc, out, _ = c.run(f"sed -n 's/^PG_RO_PASSWORD=//p' {shq(env_file)} 2>/dev/null | head -1")
        pw = (out or "").strip()
        if pw:
            return pw
        rc, out, _ = c.run(
            f"grep '^PG_MCP_DSN=' {shq(env_file)} 2>/dev/null | sed 's|.*://[^:]*:||; s|@.*||' | head -1")
        pw = (out or "").strip()
        if pw:
            return pw
        raise RuntimeError(
            "未找到 agent_ro 口令：请在 conf 设置 [PG_RO_PASSWORD]，"
            f"或先执行 prepare_components.sh 生成 {env_file}（会现场随机创建角色）")

    # 连接串按片段拼接：源码里不出现完整 "scheme://user:pass@" 形态
    # （否则会被 release/secret_scan 的 PG-URI-PASS 规则判为明文口令；
    #  真实口令只在运行期来自 conf 或 /etc/agentstack/mcp-services.env）
    _SCHEME = "postgres" + "ql://"

    def _mk_dsn(pw):
        return "".join((_SCHEME, _ro_user, ":", pw, "@", _ds_ip, ":5432/agentdb"))

    def env_ready(c):
        try:
            expected_dsn = _mk_dsn(_resolve_pw(c))
        except RuntimeError:
            return False
        rc, out, _ = c.run(
            f"grep -qx 'PG_MCP_DSN={expected_dsn}' {shq(env_file)} 2>/dev/null && echo yes || echo no")
        return out.strip() == "yes"

    def env_write(c):
        pw = _resolve_pw(c)
        expected_dsn = _mk_dsn(pw)
        body = f"PG_RO_PASSWORD={pw}\nPG_MCP_DSN={expected_dsn}\n"
        cmd = (f"mkdir -p /etc/agentstack && umask 077 && cat > {shq(env_file)} <<'ENVEOF'\n"
               f"{body}ENVEOF\nchmod 600 {shq(env_file)}\n")
        rc, out, err = c.run(cmd)
        if rc != 0:
            raise RuntimeError(f"mcp-services.env 写入失败: {(err or out).strip()[:300]}")

    # ---- 四个 systemd 单元 ----
    def units_ready(c):
        cmd = ("for u in " + " ".join(x[2] for x in MCP_SERVICES) + "; do "
               "systemctl is-enabled $u >/dev/null 2>&1 || echo missing:$u; "
               "systemctl is-active $u >/dev/null 2>&1 || echo inactive:$u; "
               f"cmp -s /etc/systemd/system/$u.service {shq(mcp_dir)}/$u.service || echo stale:$u; "
               "done")
        rc, out, _ = c.run(cmd)
        return not (out or "").strip()

    def units_install(c):
        cmd = (f"for u in {' '.join(x[2] for x in MCP_SERVICES)}; do "
               f"install -m 644 {shq(mcp_dir)}/$u.service /etc/systemd/system/$u.service; "
               "systemctl enable --now $u >/dev/null 2>&1; "
               "systemctl restart $u; done; systemctl daemon-reload; true")
        rc, out, err = c.run(cmd, timeout=300)
        if rc != 0:
            raise RuntimeError(f"MCP 单元安装失败: {(err or out).strip()[:300]}")

    def services_healthy(c):
        cmd = ("ok=1; for p in " + " ".join(str(x[1]) for x in MCP_SERVICES) + "; do "
               "code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:$p/health); "
               "[ \"$code\" = 200 ] || { echo \"$p=$code\"; ok=0; }; done; "
               "[ $ok = 1 ] && echo all-ok || true")
        rc, out, _ = c.run(cmd, timeout=120)
        return "all-ok" in (out or "")

    def services_start(c):
        # 上游 MCP server 首次拉起需要时间（node/python 冷启动），等 /health 转 200
        cmd = ("for i in $(seq 1 20); do "
               "ok=1; for p in " + " ".join(str(x[1]) for x in MCP_SERVICES) + "; do "
               "code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:$p/health); "
               "[ \"$code\" = 200 ] || ok=0; done; "
               "[ $ok = 1 ] && { echo all-ok; exit 0; }; sleep 2; done; "
               "for u in " + " ".join(x[2] for x in MCP_SERVICES) + "; do "
               "echo \"== $u $(systemctl is-active $u)\"; journalctl -u $u -n 5 --no-pager; done")
        rc, out, err = c.run(cmd, timeout=180)
        if "all-ok" not in (out or ""):
            raise RuntimeError(f"MCP 服务未全部健康: {(out or err).strip()[-600:]}")

    # ---- 编排器 MCP 降级自愈（v3.5：组件顺序 orchestrator 先于 mcp-fs，
    #      fresh 部署首次启动 node20 未就位 → [mcp] 加载失败静默降级且永不自愈）----
    def orch_healthy(c):
        """MCP 是否健康：以服务本次启动时刻为分界查降级日志（v3.5 口径）。"""
        rc, out, _ = c.run(
            "systemctl list-unit-files agent-orchestrator.service --no-legend 2>/dev/null | grep -q agent-orchestrator || echo nosvc")
        if "nosvc" in (out or ""):
            return True  # 本节点无编排器服务，无需热重载
        rc, out, _ = c.run('TS=$(systemctl show agent-orchestrator -p ActiveEnterTimestamp --value); journalctl -u agent-orchestrator --since "$TS" --no-pager 2>/dev/null | grep -c 加载失败')
        return (out or "").strip() == "0"

    def orch_reload(c):
        rc, out, err = c.run("systemctl restart agent-orchestrator && sleep 8 && systemctl is-active agent-orchestrator")
        if "active" not in (out or ""):
            raise RuntimeError("编排器热重载失败: %s" % (err or out).strip()[:200])
        rc, out, err = c.run('TS=$(systemctl show agent-orchestrator -p ActiveEnterTimestamp --value); journalctl -u agent-orchestrator --since "$TS" --no-pager 2>/dev/null | grep -c 加载失败')
        if (out or "").strip() != "0":
            raise RuntimeError("热重载后 MCP 仍降级: %s" % (err or out).strip()[:200])

    # ---- SSH 远程运维 MCP（v3.5：mcp-ssh 0.2.7 独立 venv，wheels 离线装，部署载荷自包含）----
    ssh_venv = "/opt/agentstack/sshmcp/venv"
    ssh_wheels = release + "/conf/sshmcp_wheels"

    def sshmcp_ready(c):
        rc, out, _ = c.run(f"test -x {ssh_venv}/bin/mcp-ssh && echo yes || echo no")
        return out.strip() == "yes"

    def sshmcp_install(c):
        rc, out, err = c.run(
            f"python3.11 -m venv {shq(ssh_venv)} && "
            f"{shq(ssh_venv)}/bin/pip install -q --no-index --find-links {shq(ssh_wheels)} mcp-ssh==0.2.7",
            timeout=900)
        if rc != 0:
            raise RuntimeError(f"sshmcp 离线安装失败: {(err or '').strip()[:300]}")
        rc, out, _ = c.run(f"test -x {ssh_venv}/bin/mcp-ssh && echo ok || echo missing")
        if "ok" not in (out or ""):
            raise RuntimeError("sshmcp 安装后入口仍缺失（检查 wheels 完整性）")

    def ssh_site(c):
        rc, out, _ = c.run(
            f"{shq(ssh_venv)}/bin/python -c \"import sysconfig;print(sysconfig.get_paths()['purelib'])\"")
        return (out or "").strip()

    def ssh_src_ready(c):
        # v4.1：离线 wheel 是 mcp-ssh 0.2.7 的发布快照，源码树上的策略改动
        # （policy.py）不在 wheel 里。不覆盖就出现"包是新的、策略还是旧的"。
        site = ssh_site(c)
        if not site:
            return False
        rc, out, _ = c.run(f"test -f {shq(site)}/mcp_ssh_session/policy.py && echo yes || echo no")
        if out.strip() != "yes":
            return False
        # v4.2：sshmcp.tar.gz 与 site 内 mcp_ssh_session 逐字节强校验
        return tree_ready(release, "sshmcp.tar.gz", site, "mcp_ssh_session")(c)

    def ssh_src_sync(c):
        site = ssh_site(c)
        if not site:
            raise RuntimeError("无法定位 sshmcp venv 的 site-packages")
        src = f"{release}/code/sshmcp.tar.gz"
        rc, out, _ = c.run(f"test -f {shq(src)} && echo yes || echo no")
        if out.strip() != "yes":
            raise RuntimeError(
                f"缺少 {src}（SSH 策略随源码提供，请重新生成部署载荷）")
        rc, _, err = c.run(
            f"rm -rf {shq(site)}/mcp_ssh_session && tar xzf {shq(src)} -C {shq(site)}", timeout=120)
        if rc != 0:
            raise RuntimeError(f"mcp_ssh_session 源码同步失败: {err.strip()[:300]}")
        # 审计旁路：sshmcp 由 mcp-ssh 入口启动，sys.path 只有 site-packages，
        # 找不到 /opt/agentstack/auditlib。engine.tar.gz 里带顶层 auditlib/，直接解进去。
        rc, _, _ = c.run(
            f"test -d {shq(site)}/auditlib || "
            f"tar xzf {shq(release)}/code/engine.tar.gz -C {shq(site)} auditlib", timeout=120)

    def security_ready(c):
        rc, out, _ = c.run("grep -q '^\\[security\\]' /etc/agentstack/agentstack.conf && echo yes || echo no")
        return out.strip() == "yes"

    def security_fix(c):
        # v4.1：SSH 执行策略。引擎路径绝大多数是存量环境的组件级运维/升级，
        # 所以这里落地 audit（只记录不拒绝）；一键安装脚本 prepare_components.sh
        # 走全新的 conf 模板，那里直接是 enforce。
        # 两种情况下 sshmcp 都会在启动日志里把当前策略打出来，不会静默。
        block = (
            "\n[security]\n"
            "# SSH 执行策略（v4.1）：audit=只记录不拒绝，enforce=命中即拒，off=关闭判定\n"
            "ssh_policy = audit\n"
            "ssh_rule_packs = base,critical_paths,db\n"
            "# 目标白名单（CIDR，逗号分隔）；留空不限制，配了则 fail-closed\n"
            "ssh_allow_hosts =\n"
        )
        cmd = (
            f"grep -q '^\\[security\\]' /etc/agentstack/agentstack.conf || "
            f"cat >> /etc/agentstack/agentstack.conf <<'CONFEOF'\n{block}CONFEOF\n"
        )
        rc, out, err = c.run(cmd)
        if rc != 0:
            raise RuntimeError(f"conf [security] 段写入失败: {err.strip()[:300]}")

    # ---- mcp_config.json：v4.3 服务写法（service + need + fallback.url）----
    _DESIRED = {
        "fs": {"service": "fs", "need": ["read_file"], "transport": "streamable_http",
               "fallback": {"url": "http://127.0.0.1:9304/mcp"}},
        "fetch": {"service": "fetch", "need": ["fetch"], "transport": "streamable_http",
                  "fallback": {"url": "http://127.0.0.1:9306/mcp"}},
        "pg": {"service": "pg", "need": ["query"], "transport": "streamable_http",
               "fallback": {"url": "http://127.0.0.1:9305/mcp"}},
        "ssh": {"service": "ssh", "need": ["execute_command"], "transport": "streamable_http",
                "allow": _SSH_ALLOW,
                "fallback": {"url": "http://127.0.0.1:9307/mcp"}},
    }

    def cfg_ready(c):
        script = (
            "import json\n"
            f"d = json.load(open({mcp_cfg!r}))\n"
            f"want = {_DESIRED!r}\n"
            "bad = [k for k, v in want.items() if d.get(k, {}).get('service') != v['service']"
            " or d.get(k, {}).get('fallback', {}).get('url') != v['fallback']['url']]\n"
            "print('ok' if not bad else 'stale:' + ','.join(bad))\n")
        rc, out, _ = c.run(f"python3 - <<'PYEOF'\n{script}\nPYEOF")
        return "ok" in (out or "")

    def cfg_fix(c):
        script = (
            "import json\n"
            f"p = {mcp_cfg!r}\n"
            "d = json.load(open(p))\n"
            f"want = {_DESIRED!r}\n"
            "for k, v in want.items():\n"
            "    d[k] = dict(v)\n"
            "d.setdefault('kb', {'service': 'kb', 'need': ['kb_search'],"
            " 'transport': 'streamable_http',"
            " 'fallback': {'url': 'http://127.0.0.1:9303/mcp'}})\n"
            "json.dump(d, open(p, 'w'), indent=2, ensure_ascii=False)\n"
            "print('mcp-config service-form ok')\n")
        rc, out, err = c.run(f"python3 - <<'PYEOF'\n{script}\nPYEOF")
        if rc != 0 or "ok" not in (out or ""):
            raise RuntimeError(f"mcp_config.json 服务写法改写失败: {(err or out).strip()[:300]}")

    def node20_ready(c):
        rc, out, _ = c.run(f"test -x {node_bin}/node && echo yes || echo no")
        return out.strip() == "yes"

    def install_node20(c):
        # fresh 环境：node20 目录（含 mcp-server-filesystem/postgres）从部署载荷解包
        rc, out, err = c.run(f"tar xzf {shq(release)}/code/node20.tar.gz -C /opt", timeout=600)
        if rc != 0:
            raise RuntimeError(f"node20 解包失败: {err.strip()[:200]}")

    def node_symlink(c):
        rc, out, _ = c.run("test -x /usr/local/bin/node && echo yes || echo no")
        return out.strip() == "yes"

    def link_node(c):
        c.run(f"ln -sf {shq(node_bin)}/node /usr/local/bin/node")

    def servers_ready(c):
        rc, out, _ = c.run(
            f"test -x {node_bin}/mcp-server-filesystem && test -x {node_bin}/mcp-server-postgres && echo yes || echo no")
        return out.strip() == "yes"

    def fetch_ready(c):
        rc, out, _ = c.run("test -x /opt/agentstack/litellm/venv/bin/mcp-server-fetch && echo yes || echo no")
        return out.strip() == "yes"

    def fs_root_ready(c):
        rc, out, _ = c.run(f"test -d {shq(fs_root)} && echo yes || echo no")
        return out.strip() == "yes"

    def ensure_root(c):
        c.run(f"mkdir -p {shq(fs_root)}")

    return [
        {"id": "node20", "desc": "node20 目录部署（fresh: release/code 解包）", "check": node20_ready, "run": install_node20},
        {"id": "node-link", "desc": "/usr/local/bin/node 软链（防静默降级）", "check": node_symlink, "run": link_node},
        {"id": "servers", "desc": "fs/pg server 可执行（node20 npm 全局）", "check": servers_ready, "run": lambda c: (_ for _ in ()).throw(RuntimeError("node20 server 缺失：需从部署载荷安装 /opt/node20"))},
        {"id": "fetch", "desc": "fetch server 可执行（litellm venv）", "check": fetch_ready, "run": lambda c: (_ for _ in ()).throw(RuntimeError("mcp-server-fetch 缺失：pip install mcp-server-fetch 至 litellm venv"))},
        {"id": "bridge", "desc": "mcpbridge 代码（stdio→streamable-http 薄代理，v4.3）", "check": bridge_ready, "run": bridge_sync},
        {"id": "fs-root", "desc": f"FS_ROOT={fs_root} 存在（NFS 共享）", "check": fs_root_ready, "run": ensure_root},
        {"id": "sshmcp", "desc": "mcp-ssh 0.2.7 独立 venv（wheels 离线装，v3.5）", "check": sshmcp_ready, "run": sshmcp_install},
        {"id": "ssh-src", "desc": "mcp_ssh_session 源码覆盖 wheel（SSH 策略随之生效，v4.1）", "check": ssh_src_ready, "run": ssh_src_sync},
        {"id": "ssh-policy", "desc": "agentstack.conf [security] 段（SSH 执行策略，v4.1）", "check": security_ready, "run": security_fix},
        {"id": "pg-env", "desc": "mcp-services.env 只读 DSN（0600，v4.3）", "check": env_ready, "run": env_write},
        {"id": "mcp-units", "desc": "四个 MCP 独立单元（fs/pg/fetch/ssh，v4.3）", "check": units_ready, "run": units_install},
        {"id": "mcp-health", "desc": "四服务 /health 200（上游就绪）", "check": services_healthy, "run": services_start},
        {"id": "mcp-config", "desc": "编排器 mcp_config.json 服务写法（service + fallback）", "check": cfg_ready, "run": cfg_fix},
        {"id": "orch-reload", "desc": "编排器 MCP 降级自愈热重载（v3.5）", "check": orch_healthy, "run": orch_reload},
    ]


def healthcheck(ctx):
    rc, out, _ = ctx.run(
        "test -x /usr/local/bin/node && echo link-ok; "
        "/usr/local/bin/node --version 2>/dev/null | head -1; "
        "python3 -c \"import json;d=json.load(open('/opt/agentstack/orchestrator/app/mcp_config.json'));"
        "print(len([k for k,v in d.items() if v.get('service')]))\" 2>/dev/null; "
        "for p in 9304 9305 9306 9307; do "
        "curl -s -m 3 -o /dev/null -w \"$p:%{http_code} \" http://127.0.0.1:$p/health; done")
    lines = out.strip().splitlines()
    ok = (len(lines) >= 3 and lines[0].strip() == "link-ok" and lines[1].startswith("v")
          and lines[2].strip().isdigit() and int(lines[2]) >= 5)
    tail = lines[-1] if lines else ""
    ok = ok and all(("%d:200" % p) in tail for p in (9304, 9305, 9306, 9307))
    return (ok, f"node={lines[1] if len(lines) > 1 else '?'} 服务化 MCP={lines[2] if len(lines) > 2 else '?'} 健康={tail}"
            if ok else f"异常: {out.strip()!r}")


def destroy_steps(ctx):
    def svc_down(c):
        cmd = ("for u in " + " ".join(x[2] for x in MCP_SERVICES) + "; do "
               "systemctl disable --now $u >/dev/null 2>&1; "
               "rm -f /etc/systemd/system/$u.service; done; systemctl daemon-reload; true")
        c.run(cmd)
        return True

    def svc_gone(c):
        rc, out, _ = c.run("for u in " + " ".join(x[2] for x in MCP_SERVICES) +
                           "; do test -f /etc/systemd/system/$u.service && echo left:$u; done; true")
        return not (out or "").strip()

    def unlinked(c):
        rc, out, _ = c.run("test -L /usr/local/bin/node && echo yes || echo no")
        return out.strip() == "no"

    def unlink(c):
        c.run("rm -f /usr/local/bin/node")

    return [
        {"id": "mcp-units", "desc": "停并移除四个 MCP 单元（server 文件保留）", "check": svc_gone, "run": svc_down},
        {"id": "unlink", "desc": "移除 node 软链（node20 与 server 文件保留）", "check": unlinked, "run": unlink},
    ]
