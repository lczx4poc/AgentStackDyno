"""cli 组件：agentstack CLI + taskrun（编排节点，/opt/agentstack/bin，无守护进程）

纳管口径：两个可执行存在 + agentstack status 可跑 + agentstack.conf 存在。
destroy：删 bin（/etc/agentstack/agentstack.conf 保留——其中含 registry 等组件凭据，
删除属数据处置显式动作，交由全栈重置流程二次确认）。
"""
from engine.transport import shell_quote as shq

BIN_DIR = "/opt/agentstack/bin"
CONF = "/etc/agentstack/agentstack.conf"


def steps(ctx):
    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")

    def bins_ready(c):
        rc, out, _ = c.run(f"test -x {BIN_DIR}/agentstack && test -x {BIN_DIR}/taskrun && echo yes || echo no")
        return out.strip() == "yes"

    def conf_ready(c):
        rc, out, _ = c.run(f"test -f {CONF} && echo yes || echo no")
        return out.strip() == "yes"

    def install_bins(c):
        rc, out, err = c.run(
            f"mkdir -p {BIN_DIR} /etc/agentstack && "
            f"cp {shq(release)}/sysconf/agentstack {BIN_DIR}/ 2>/dev/null; "
            f"cp {shq(release)}/code_conf/bin/* {BIN_DIR}/ 2>/dev/null; true", timeout=120)
        if not (bins_ready(c) and conf_ready(c)):
            raise RuntimeError(f"CLI 安装失败（部署载荷 {release} 缺 sysconf/code_conf/bin？）: {err.strip()[:200]}")

    return [
        {"id": "bins", "desc": "agentstack / taskrun 可执行", "check": bins_ready, "run": install_bins},
        {"id": "conf", "desc": "/etc/agentstack/agentstack.conf 集中配置", "check": conf_ready, "run": install_bins},
    ]


def healthcheck(ctx):
    rc, out, _ = ctx.run(f"{BIN_DIR}/agentstack status >/dev/null 2>&1 && echo cli-ok || echo cli-fail")
    ok = out.strip() == "cli-ok"
    return (ok, "agentstack status 通过" if ok else f"status 异常: {out.strip()!r}")


def destroy_steps(ctx):
    def gone(c):
        rc, out, _ = c.run(f"test -d {BIN_DIR} && echo yes || echo no")
        return out.strip() == "no"

    def remove(c):
        c.run(f"rm -rf {BIN_DIR}")  # conf 保留：凭据集中地，删除交由全栈重置显式确认

    return [{"id": "bins-off", "desc": "删除 bin 目录（agentstack.conf 凭据保留）", "check": gone, "run": remove}]
