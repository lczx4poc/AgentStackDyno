"""evalscope 组件：评测环境（编排节点，独立 venv，按需运行无常驻端口）

纳管口径：evalscope --help 可用 + tau_bench 可导入。
fresh 安装：python venv + 部署载荷 wheels 离线安装（144 whl + 7 sdist）+ tau-bench-main.zip。
destroy：删安装目录（output 报告保留建议人工迁移）。
"""
from engine.transport import shell_quote as shq

HOME_DEFAULT = "/opt/agentstack/evalscope"


def steps(ctx):
    home = ctx.q("EVALSCOPE_HOME", HOME_DEFAULT)
    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")

    def venv_ready(c):
        rc, out, _ = c.run(f"test -x {shq(home)}/venv/bin/evalscope && echo yes || echo no")
        return out.strip() == "yes"

    def install_venv(c):
        # venv 解释器优先 python3.11（wheels 以 3.11 口径下载）
        cmds = (
            f"PY311=$(command -v python3.11 || command -v python3); "
            f"$PY311 -m venv {shq(home)}/venv && "
            f"{shq(home)}/venv/bin/pip install --no-index --find-links {shq(release)}/wheels/evalscope evalscope; "
            f"if [ -f {shq(release)}/wheels/evalscope/tau-bench-main.zip ]; then "
            f"{shq(home)}/venv/bin/pip install --no-index --find-links {shq(release)}/wheels/evalscope {shq(release)}/wheels/evalscope/tau-bench-main.zip; fi"
        )
        rc, out, err = c.run(cmds, timeout=3600)
        if rc != 0:
            raise RuntimeError(f"evalscope venv 安装失败: {err.strip()[:300]}")

    def tau_ready(c):
        rc, out, _ = c.run(f"{shq(home)}/venv/bin/python -c 'import tau_bench' 2>/dev/null && echo yes || echo no")
        return out.strip() == "yes"

    def install_tau(c):
        rc, out, err = c.run(
            f"{shq(home)}/venv/bin/pip install --no-index --find-links {shq(release)}/wheels/evalscope "
            f"{shq(release)}/wheels/evalscope/tau-bench-main.zip", timeout=600)
        if rc != 0:
            raise RuntimeError(f"tau-bench 离线安装失败: {err.strip()[:300]}")

    return [
        {"id": "venv", "desc": "evalscope venv（部署载荷 wheels 离线）", "check": venv_ready, "run": install_venv},
        {"id": "tau-bench", "desc": "tau_bench 可导入", "check": tau_ready, "run": install_tau},
    ]


def healthcheck(ctx):
    home = ctx.q("EVALSCOPE_HOME", HOME_DEFAULT)
    rc, out, _ = ctx.run(
        f"{shq(home)}/venv/bin/evalscope --help >/dev/null 2>&1 && echo es-ok; "
        f"{shq(home)}/venv/bin/python -c 'import tau_bench' >/dev/null 2>&1 && echo tau-ok")
    lines = out.strip().splitlines()
    ok = "es-ok" in lines and "tau-ok" in lines
    return (ok, "evalscope CLI + tau_bench 就绪" if ok else f"异常: {out.strip()!r}")


def destroy_steps(ctx):
    home = ctx.q("EVALSCOPE_HOME", HOME_DEFAULT)

    def gone(c):
        rc, out, _ = c.run(f"test -d {shq(home)} && echo yes || echo no")
        return out.strip() == "no"

    def remove(c):
        c.run(f"rm -rf {shq(home)}")

    return [{"id": "dir-off", "desc": "删除安装目录（output 报告请先人工迁移）", "check": gone, "run": remove}]
