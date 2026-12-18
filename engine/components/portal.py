"""portal 组件：运维门户 + 三大 SSO 反代（编排节点，systemd agent-portal，:8200/:3000/:3400/:4100）

纳管口径：单元 active + :8200 探活。
soft_depends（tracing/observability）缺失时门户自身仍可用，对应 SSO 入口降级——本组件不因此失败。
destroy：停用单元（portal 目录保留）。
"""
import time
from engine.transport import shell_quote as shq

UNIT = "agent-portal"


def _active(c):
    rc, out, _ = c.run(f"systemctl is-active {UNIT}")
    return out.strip() == "active"


def steps(ctx):
    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")

    def code_ready(c):
        """v4.35：改为整份载荷逐文件比对。

        此前只比 portal_server.py / deploy_api.py / taskrun.py 三个文件，
        题库 tasks/tasks/*.json 的变更不会触发刷新——v4.35 只改了题面，
        三个文件都没动，升级时判「已满足，跳过」，已装环境仍是旧题面（含明文口令）。
        """
        rc, out, _ = c.run("test -f /opt/agentstack/portal/portal_server.py && "
                           "test -f /opt/agentstack/tasks/taskrun.py && echo yes || echo no")
        if out.strip() != "yes":
            return False
        _REL = shq(release)
        script = (
            "set -e\n"
            "T=$(mktemp -d)\n"
            "tar xzf __REL__/code/portal.tar.gz -C $T\n"
            "tar xzf __REL__/code/tasks.tar.gz -C $T\n"
            "cd $T\n"
            "find portal tasks -type f ! -name '*.pyc' ! -path '*__pycache__*' "
            "! -path 'tasks/reports/*' -print > $T/.list\n"
            "rc=0\n"
            "n=0\n"
            "while IFS= read -r f; do\n"
            "  n=$((n+1))\n"
            "  cmp -s \"$T/$f\" \"/opt/agentstack/$f\" || rc=1\n"
            "done < $T/.list\n"
            "rm -rf $T\n"
            "if [ $rc -eq 0 ]; then echo \"same:$n\"; else echo differ; fi\n"
        ).replace("__REL__", _REL)
        rc, out, err = c.run(script, timeout=300)
        return "same:" in (out or "")

    def install_code(c):
        # fresh 环境：portal 代码 + tasks 目录（portal sys.path 引入的 taskrun/reportgen）
        rc, out, err = c.run(
            f"tar xzf {shq(release)}/code/portal.tar.gz -C /opt/agentstack && "
            f"tar xzf {shq(release)}/code/tasks.tar.gz -C /opt/agentstack", timeout=300)
        if rc != 0:
            raise RuntimeError(f"portal/tasks 代码部署失败: {err.strip()[:200]}")

    def manual_ready(c):
        """用户手册是否已落地（判目录内标志性文件，幂等）。"""
        rc, out, _ = c.run("test -f /opt/agentstack/manual/index.html && "
                           "test -f /opt/agentstack/manual/guide/03-deploy.html && "
                           "echo yes || echo no")
        return out.strip() == "yes"

    def install_manual(c):
        # fresh：手册随 release/code/manual.tar.gz 落地（只读静态资源，不需重启 Portal）
        rc, out, err = c.run(
            "mkdir -p /opt/agentstack && "
            f"tar xzf {shq(release)}/code/manual.tar.gz -C /opt/agentstack", timeout=300)
        if rc != 0:
            raise RuntimeError("用户手册部署失败: %s" % (err or out).strip()[:200])

    def unit_ready(c):
        rc, out, _ = c.run(f"systemctl cat {UNIT} >/dev/null 2>&1 && echo yes || echo no")
        return out.strip() == "yes" or _active(c)

    def install_unit(c):
        rc, out, err = c.run(
            f"cp {shq(release)}/sysconf/{UNIT}.service /etc/systemd/system/ && systemctl daemon-reload", timeout=120)
        if rc != 0:
            raise RuntimeError(f"单元文件安装失败: {err.strip()[:200]}")

    def started(c):
        if _active(c):
            return True
        c.run(f"systemctl enable --now {UNIT}")
        return _active(c)

    def portal_restart(c):
        """v3.55：安置代码后重启 Portal，使进程加载新版本串（否则 /api/version 仍是旧值，
        verify 的版本一致性检查会判 FAIL）。systemctl restart 失败则直接失败，不静默。"""
        c.run("systemctl restart agent-portal")
        rc, out, _ = c.run("systemctl is-active agent-portal")
        if "active" not in (out or ""):
            raise RuntimeError("Portal 重启后未处于 active")

    def portal_version_ok(c):
        """Portal 对外版本串是否已与 release/VERSION 一致。
        v3.55：restart 后进程监听就绪有秒级延迟，单次 curl 会竞态误判
        （测试节点 fresh 实测：journal 同秒 Started→复查即 FAIL）→ 加 30s 重试窗口。"""
        rc, out, _ = c.run("cat /opt/agentstack/release/VERSION 2>/dev/null")
        want = (out or "").strip()
        if not want:
            return False
        import time as _t
        deadline = _t.time() + 30
        while True:
            rc, out, _ = c.run("curl -s --max-time 8 http://127.0.0.1:8200/api/version")
            got = ""
            try:
                import json as _j
                got = (_j.loads(out).get("version") or "").strip()
            except Exception:
                pass
            if got == want:
                return True
            if _t.time() >= deadline:
                return False
            _t.sleep(3)

    # v3.55：restart 移到 unit/active 之后 —— fresh 场景 unit 步骤才安装单元文件，
    # 先 restart 会作用在不存在的单元上必败（测试节点 fresh 实测暴露；192 升级场景曾掩盖）。
    return [
        {"id": "code", "desc": "portal + tasks 代码部署（fresh: release/code）", "check": code_ready, "run": install_code},
        {"id": "manual", "desc": "用户手册落地（fresh: release/code/manual.tar.gz）",
         "check": manual_ready, "run": install_manual},
        {"id": "unit", "desc": "agent-portal 单元就绪", "check": unit_ready, "run": install_unit},
        {"id": "active", "desc": "单元 enable --now", "check": started, "run": lambda c: None},
        {"id": "restart", "desc": "重启 Portal 并校验对外版本串", "check": portal_version_ok, "run": portal_restart},
    ]


def healthcheck(ctx):
    # v4.1：契约驱动探活。优先 healthcheck.readiness.path（/health/ready），
    # 只有旧契约（只有 target）才回退 :8200 根路径 + 三 SSO 端口探活。
    import engine.probe as probe
    hc = ctx.contract.get("healthcheck") or {}
    rdy = hc.get("readiness") or {}
    path = rdy.get("path")
    if path:
        timeout = rdy.get("timeout", "3s")
        if isinstance(timeout, str) and timeout.endswith("s"):
            timeout = int(timeout[:-1])
        deadline = time.time() + 60
        while True:
            ok, code = probe.http_probe(path, port=8200, expect=int(rdy.get("expect", 200)),
                                        timeout=timeout)
            if ok or time.time() >= deadline:
                return (ok, f"{path} → {code}")
            time.sleep(5)
    deadline = time.time() + 60
    while True:
        rc, out, _ = ctx.run("curl -s -o /dev/null -w '%{http_code}\\n' http://127.0.0.1:8200/; ss -tln | grep -c -E ':(3000|3400|4100) '")
        lines = out.strip().splitlines()
        ok = len(lines) >= 2 and lines[0].strip() in ("200", "302", "301") and lines[1].strip() == "3"
        detail = f"portal={lines[0] if lines else '?'} SSO端口={lines[1] if len(lines) > 1 else '?'}" if lines else f"探活失败: {out.strip()!r}"
        if ok or time.time() >= deadline:
            return (ok, detail)
        time.sleep(5)


def destroy_steps(ctx):
    def stopped(c):
        return not _active(c)

    def stop(c):
        c.run(f"systemctl disable --now {UNIT}")

    return [{"id": "unit-off", "desc": "停用并禁用门户（portal 目录保留）", "check": stopped, "run": stop}]


def reset_steps(ctx):
    """v3.4-T2 L1 轻量重置：停门户 → 清报告/上传产物（reportgen 报告与 taskrun 产物目录）→ 重启。
    代码与配置不动。"""
    def cleared(c):
        rc, out, _ = c.run("ls /opt/agentstack/tasks/reports 2>/dev/null | wc -l; "
                           "ls /opt/agentstack/portal/reports 2>/dev/null | wc -l")
        lines = out.strip().splitlines()
        return len(lines) >= 2 and all(x.strip() in ("", "0") for x in lines)

    def clear(c):
        c.run(f"systemctl stop {UNIT}")
        c.run("rm -rf /opt/agentstack/tasks/reports /opt/agentstack/portal/reports; true")
        c.run(f"systemctl start {UNIT}")

    return [{"id": "reports-clear", "desc": "报告/任务产物清空（门户重启生效）", "check": cleared, "run": clear}]
