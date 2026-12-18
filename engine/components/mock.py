"""mock 组件：v3.6 mock 推理服务（obs 节点常驻 systemd；all-in-one=本机即观测节点）

标准功能（v3.6 用户口径：非主节点专属调试件）——部署载荷 code/mock.tar.gz 自带
mock_server.py（纯 stdlib，argparse）+ 初始 fixtures（回环测试集剧本录制）。
安装动作：解包 /opt/agentstack/mock → 渲染 systemd 单元 agent-mock（端口 9301）
→ enable --now → 探活 /health → 向控制节点 conf [orchestrator] 行级登记
inference_mock_base=http://<本节点IP>:9301/v1（Portal 推理开关与 taskrun 报告消费）。
单机形态（all-in-one）：控制节点=本机，conf 经本地通道写入（不依赖 ssh 自连免密）。
destroy：stop/disable + 目录清理；conf 行保留（重装幂等回填同值）。
"""
import base64

from engine.components._fresh import tree_ready


import shlex
import time
from engine import transport
from engine.transport import shell_quote as shq

MOCK_DIR = "/opt/agentstack/mock"

_UNIT_TMPL = """[Unit]
Description=AgentStack Mock Inference (:{port})
After=network.target

[Service]
ExecStart=/usr/bin/python3 {mock_dir}/mock_server.py --bind 0.0.0.0 --port {port} --fixtures {mock_dir}/fixtures
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
"""


def _conf_reg_script(ip, port):
    """conf 行级登记脚本（值烘焙，python 源 b64 下发；不重排不丢注释）。"""
    src = (
        "import io\n"
        "p = '/etc/agentstack/agentstack.conf'\n"
        "val = 'http://%s:%d/v1'\n"
        "try:\n"
        "    lines = io.open(p, encoding='utf-8').read().splitlines()\n"
        "except OSError:\n"
        "    lines = []\n"
        "sec, replaced = -1, False\n"
        "out = []\n"
        "for l in lines:\n"
        "    if l.strip() == '[orchestrator]':\n"
        "        sec = len(out)\n"
        "    if l.split('=')[0].strip() == 'inference_mock_base':\n"
        "        if sec >= 0:\n"
        "            out.append('inference_mock_base = ' + val)\n"
        "            replaced = True\n"
        "        continue\n"
        "    out.append(l)\n"
        "if not replaced:\n"
        "    if sec >= 0:\n"
        "        j = len(out)\n"
        "        for k in range(sec + 1, len(out)):\n"
        "            if out[k].startswith('['):\n"
        "                j = k\n"
        "                break\n"
        "        out.insert(j, 'inference_mock_base = ' + val)\n"
        "    else:\n"
        "        if out and out[-1].strip():\n"
        "            out.append('')\n"
        "        out.append('[orchestrator]')\n"
        "        out.append('inference_mock_base = ' + val)\n"
        "io.open(p, 'w', encoding='utf-8').write('\\n'.join(out) + '\\n')\n"
        "print('CONF-OK')\n"
    ) % (ip, port)
    return base64.b64encode(src.encode()).decode()


def _health_cmd(port):
    return "curl -s --max-time 5 http://127.0.0.1:%d/health" % port


def _health_ok(out):
    t = (out or "")
    return '"fixtures"' in t and '"ok"' in t and '"reqs"' in t


def _ctrl_node(ctx):
    """控制节点 = inventory 里 role=orchestrator 的节点。"""
    for n in ctx.inv.get("nodes", {}).values():
        if n.get("role") == "orchestrator":
            return n
    return None


def steps(ctx):
    port = ctx.q("MOCK_PORT", 9301)
    release = ctx.q("RELEASE_DIR", "/opt/agentstack/release")
    mock_ip = ctx.server_ip()
    unit_b64 = base64.b64encode(
        _UNIT_TMPL.format(port=port, mock_dir=MOCK_DIR).encode()).decode()

    def files_fresh(c):
        # v4.2：mock.tar.gz（server+fixtures+fixtures_tb2）逐字节强校验
        if not files_ready(c):
            return False
        return tree_ready(release, "mock.tar.gz", "/opt/agentstack", "mock")(c)

    def files_ready(c):
        rc, out, _ = c.run(
            f"test -f {shq(MOCK_DIR)}/mock_server.py && "
            f"test -d {shq(MOCK_DIR)}/fixtures && "
            f"test -f /etc/systemd/system/agent-mock.service && echo yes || echo no")
        return out.strip() == "yes"

    def deploy(c):
        cmds = (
            f"mkdir -p {shq(MOCK_DIR)} && "
            f"tar xzf {shq(release)}/code/mock.tar.gz -C /opt/agentstack && "
            f"echo {unit_b64} | base64 -d > /etc/systemd/system/agent-mock.service && "
            f"systemctl daemon-reload && "
            f"(systemctl restart agent-mock >/dev/null 2>&1 || true) && "
            f"echo DEPLOY-OK"
        )
        rc, out, err = c.run(cmds, timeout=180)
        if rc != 0 or "DEPLOY-OK" not in out:
            raise RuntimeError(f"mock 分发失败: {(err or out).strip()[:200]}")

    def service_sync(c):
        """v4.35：探活之外还要对齐「内存里的录制」与磁盘。

        mock 进程只在启动时载入 fixtures；包内 fixtures 更新后若只跑
        `enable --now`，进程仍是旧录制（全新环境实测：磁盘已脱敏，内存还是 11-20 的旧数据）。
        """
        c.run("systemctl enable agent-mock >/dev/null 2>&1; "
              "systemctl restart agent-mock", timeout=180)
        deadline = time.time() + 60
        while True:
            rc, out, _ = c.run(_health_cmd(port))
            if _health_ok(out):
                return True
            if time.time() >= deadline:
                return False
            time.sleep(3)

    def service_up(c):
        rc, out, _ = c.run("systemctl is-active agent-mock 2>/dev/null || echo inactive")
        if out.strip() != "active":
            return False
        rc, out, _ = c.run(_health_cmd(port))
        if not _health_ok(out):
            return False
        # fixtures 比进程启动时间新 → 内存是旧录制
        rc, out, _ = c.run(
            "ts=$(date -d \"$(systemctl show agent-mock -p ActiveEnterTimestamp --value)\" "
            "+%s 2>/dev/null || echo 0); "
            "new=$(find /opt/agentstack/mock/fixtures -name '*.jsonl' -printf '%T@\\n' "
            "2>/dev/null | sort -n | tail -1 | cut -d. -f1); "
            "[ -n \"$new\" ] && [ \"$new\" -gt \"$ts\" ] && echo STALE || echo FRESH")
        return "FRESH" in (out or "")

    def conf_registered(c):
        """conf 登记在控制节点执行；all-in-one（控制节点=本机）走本地通道。"""
        ctrl = _ctrl_node(ctx) or {}
        script = _conf_reg_script(mock_ip, port)
        cmd = "echo %s | base64 -d | python3" % script
        if ctrl.get("ip") == mock_ip:
            rc, out, err = c.run(cmd, timeout=30)
        else:
            rc, out, err = transport.run(ctrl, cmd, 30)
        return rc == 0 and "CONF-OK" in (out or "")

    def conf_write(c):
        ctrl = _ctrl_node(ctx) or {}
        script = _conf_reg_script(mock_ip, port)
        cmd = "echo %s | base64 -d | python3" % script
        if ctrl.get("ip") == mock_ip:
            rc, out, err = c.run(cmd, timeout=30)
        else:
            rc, out, err = transport.run(ctrl, cmd, 30)
        if rc != 0 or "CONF-OK" not in (out or ""):
            raise RuntimeError(f"conf 登记失败: {(err or out).strip()[:200]}")

    return [
        {"id": "files", "desc": "mock.tar.gz 分发（server+fixtures）+ systemd 单元渲染（强校验）",
         "check": files_fresh, "run": deploy},
        {"id": "service", "desc": "agent-mock enable + 重启对齐 fixtures + /health 探活",
         "check": service_up, "run": service_sync},
        {"id": "conf", "desc": "控制节点 conf 登记 inference_mock_base（行级）",
         "check": conf_registered, "run": conf_write},
    ]


def healthcheck(ctx):
    port = ctx.q("MOCK_PORT", 9301)
    rc, out, _ = ctx.run(_health_cmd(port))
    ok = _health_ok(out)
    return (ok, "mock /health OK" if ok else "异常: %r" % (out or "")[:120])


def destroy_steps(ctx):
    def stopped(c):
        rc, out, _ = c.run("systemctl is-active agent-mock 2>/dev/null || echo inactive")
        return out.strip() != "active"

    def stop(c):
        c.run("systemctl disable --now agent-mock >/dev/null 2>&1; "
              "rm -f /etc/systemd/system/agent-mock.service; systemctl daemon-reload; "
              f"rm -rf {shq(MOCK_DIR)}")

    return [{"id": "mock-down", "desc": "停用 agent-mock 并清理目录（conf 行保留）",
             "check": stopped, "run": stop}]
