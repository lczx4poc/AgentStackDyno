"""tb2 组件：TB2 评测通道（v4.2 组件化）

自包含离线安装四件载荷：
  1. code       release/code/tb2.tar.gz      → /opt/agentstack/tb2（通道/评测/控制台）
  2. fixtures   release/code/mock.tar.gz     → /opt/agentstack/mock/fixtures_tb2
                 （回放通道本地 mock 的 fixture 源；REPO 相对推导，与 obs 在役 mock 物理隔离）
  3. taskbody   release/tb2/tb2-home.tgz     → /home/tb2（保留集任务 + uv 二进制）
  4. images     release/tb2/tb2-images.tgz   → docker load（13 任务镜像 + 2 底像，层共享去重）

通道面（install 后即可用，不改任何服务行为）：
  - conf [orchestrator] 登记 tb2_llm_channel（默认 real）/ tb2_real_base（空=由通道模块自动登记）
  - channel.json 按节点生成（docker_host = 本机 IP；主节点手工时代的硬编码在此消除）

强校验纪律（教训）：code/fixtures 检查一律 md5 比对包内成员，
禁止存在性判断——升级场景静默跳过是本轮 测试节点实测暴露的真实缺陷。
"""
import base64
import json
import shlex

from engine.transport import shell_quote as shq

CODE_DIR = "/opt/agentstack/tb2"
MOCK_DIR = "/opt/agentstack/mock"
RELEASE = None  # steps() 内经 ctx.q 解析


def _release(ctx):
    return ctx.q("RELEASE_DIR", "/opt/agentstack/release")


def _tb2_home(ctx):
    return ctx.q("TB2_HOME", "/home/tb2")


# ---------------- 纯函数（单测覆盖面） ----------------

def channel_json_default(tb2_home, server_ip, pip_mirror="https://mirrors.aliyun.com/pypi/simple/"):
    """channel.json 生成（v4.2 组件化：docker_host 不再硬编码构建机）。"""
    return {
        "tasks_dir": tb2_home,
        "uvbin": "%s/uvbin" % tb2_home.rstrip("/"),
        "docker_host": server_ip,
        "pip_mirror": pip_mirror,
        "verify_poll": "",
        "solve_poll": "1500",
    }


def conf_ensure_line(content, key, val, section="orchestrator"):
    """行级登记 conf 键（与 tb2.llm_channel.conf_set 同语义的纯函数版）。

    返回新文件内容；键已存在（同段内）则原位替换，否则段尾/文件尾补插。
    """
    lines = content.splitlines()
    out, in_sec, done = [], False, False
    for l in lines:
        s = l.strip()
        if s.startswith("["):
            if in_sec and not done:
                out.append("%s = %s" % (key, val))
                done = True
            in_sec = (s.strip("[]") == section)
        elif in_sec and not done and s.split("=")[0].strip() == key:
            out.append("%s = %s" % (key, val))
            done = True
            continue
        out.append(l)
    if not done:
        out.append("%s = %s" % (key, val))
    return "\n".join(out) + "\n"


def _remote_conf_py(keys):
    """远端 conf 登记脚本（b64 下发；复用 conf_ensure_line 纯逻辑）。"""
    body = (
        "import sys\n"
        "p = '/etc/agentstack/agentstack.conf'\n"
        "c = open(p, encoding='utf-8').read()\n"
        "pairs = %r\n" % list(keys.items()) +
        "sys.path.insert(0, __import__('os').environ.get('TB2_LIB', '/opt/agentstack'))\n"
        "from engine.components.tb2 import conf_ensure_line\n"
        "for k, v in pairs:\n"
        "    c = conf_ensure_line(c, k, v)\n"
        "open(p + '.tmp_tb2', 'w', encoding='utf-8').write(c)\n"
        "import os; os.replace(p + '.tmp_tb2', p)\n"
        "print('CONF-OK')\n"
    )
    return base64.b64encode(body.encode()).decode()


# ---------------- 强校验（md5 对比包内成员） ----------------

_MD5_PROBE = (
    "set -e\n"
    "T=$(mktemp -d)\n"
    "rc=0\n"
    "{script}\n"
    "rm -rf $T\n"
    "[ $rc -eq 0 ] && echo same || echo differ\n"
)


def _md5_script(tarball, members_live):
    """members_live: [(tar_member, live_path), ...] → shell 脚本片段。"""
    rel = "$T"
    lines = []
    for i, (member, live) in enumerate(members_live):
        lines.append("tar xzf %s -C %s %s 2>/dev/null || rc=1" % (shq(tarball), rel, shq(member)))
        lines.append(
            "a%d=$(md5sum %s/%s 2>/dev/null | cut -d' ' -f1); "
            "b%d=$(md5sum %s 2>/dev/null | cut -d' ' -f1); "
            '[ "$a%d" = "$b%d" ] && [ -n "$a%d" ] || rc=1'
            % (i, rel, member, i, shq(live), i, i, i))
    return "\n".join(lines)


# ---------------- steps ----------------

def steps(ctx):
    release = _release(ctx)
    home = _tb2_home(ctx)

    def code_ready(c):
        script = _MD5_PROBE.format(script=_md5_script(
            "%s/code/tb2.tar.gz" % release,
            [("tb2/llm_channel.py", "%s/llm_channel.py" % CODE_DIR),
             ("tb2/run.py", "%s/run.py" % CODE_DIR),
             ("tb2/bench.py", "%s/bench.py" % CODE_DIR)]))
        rc, out, err = c.run(script, timeout=300)
        return "same" in (out or "")

    def install_code(c):
        rc, out, err = c.run("tar xzf %s/code/tb2.tar.gz -C /opt/agentstack && "
                             "find %s -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null; echo CODE-OK"
                             % (shq(release), shq(CODE_DIR)), timeout=300)
        if rc != 0 or "CODE-OK" not in (out or ""):
            raise RuntimeError("tb2 代码部署失败: %s" % (err or out).strip()[:300])

    def fixtures_ready(c):
        script = _MD5_PROBE.format(script=_md5_script(
            "%s/code/mock.tar.gz" % release,
            [("mock/fixtures_tb2/manifest.json", "%s/fixtures_tb2/manifest.json" % MOCK_DIR)]))
        rc, out, err = c.run(script, timeout=300)
        return "same" in (out or "")

    def install_fixtures(c):
        rc, out, err = c.run("tar xzf %s/code/mock.tar.gz -C /opt/agentstack && "
                             "find %s -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null; echo FIX-OK"
                             % (shq(release), shq(MOCK_DIR)), timeout=300)
        if rc != 0 or "FIX-OK" not in (out or ""):
            raise RuntimeError("tb2 fixtures 部署失败: %s" % (err or out).strip()[:300])

    def taskbody_ready(c):
        rc, out, _ = c.run("test -x %s/uvbin && [ $(ls -1 %s | wc -l) -ge 10 ] && echo yes || echo no"
                           % (shq(home), shq(home)))
        return out.strip() == "yes"

    def install_taskbody(c):
        rc, out, err = c.run("tar xzf %s/tb2/tb2-home.tgz -C /home && echo HOME-OK"
                             % shq(release), timeout=600)
        if rc != 0 or "HOME-OK" not in (out or ""):
            raise RuntimeError("tb2 任务体部署失败: %s" % (err or out).strip()[:300])

    def images_ready(c):
        rc, out, _ = c.run(
            "docker image inspect tb2/kv-store-grpc >/dev/null 2>&1 && "
            "docker image inspect python:3.13-slim-bookworm >/dev/null 2>&1 && "
            "docker image inspect ubuntu:24.04 >/dev/null 2>&1 && echo yes || echo no")
        return out.strip() == "yes"

    def install_images(c):
        rc, out, err = c.run("docker load -i %s/tb2/tb2-images.tgz && echo IMG-OK"
                             % shq(release), timeout=1800)
        if rc != 0 or "IMG-OK" not in (out or ""):
            raise RuntimeError("tb2 镜像装载失败: %s" % (err or out).strip()[:300])

    def channel_ready(c):
        rc, out, _ = c.run(
            "grep -q '^tb2_llm_channel' /etc/agentstack/agentstack.conf && "
            "test -f %s/channel.json && echo yes || echo no" % shq(CODE_DIR))
        return out.strip() == "yes"

    def install_channel(c):
        cfg = {"tb2_llm_channel": (ctx.q("TB2_CHANNEL", "real") or "real").strip().lower()}
        real_base = (ctx.q("TB2_REAL_BASE", "") or "").strip()
        if real_base:
            cfg["tb2_real_base"] = real_base
        b64 = _remote_conf_py(cfg)
        rc, out, err = c.run("echo %s | base64 -d | python3" % b64, timeout=60)
        if rc != 0 or "CONF-OK" not in (out or ""):
            raise RuntimeError("conf 登记失败: %s" % (err or out).strip()[:300])
        rc, out, _ = c.run("test -f %s/channel.json && echo yes || echo no" % shq(CODE_DIR))
        if out.strip() != "yes":
            cj = channel_json_default(home, ctx.server_ip())
            local = "/tmp/tb2_channel.json"
            with open(local, "w", encoding="utf-8") as f:
                json.dump(cj, f, ensure_ascii=False, indent=1)
            c.put_file(local, "%s/channel.json" % CODE_DIR)

    return [
        {"id": "code", "desc": "tb2 代码（md5 强校验 vs code/tb2.tar.gz）",
         "check": code_ready, "run": install_code},
        {"id": "fixtures", "desc": "fixtures_tb2（md5 强校验 vs code/mock.tar.gz manifest）",
         "check": fixtures_ready, "run": install_fixtures},
        {"id": "taskbody", "desc": "保留集任务体 + uv（tb2-home.tgz → /home/tb2）",
         "check": taskbody_ready, "run": install_taskbody},
        {"id": "images", "desc": "13 任务镜像 + 2 底像（docker load tb2-images.tgz）",
         "check": images_ready, "run": install_images},
        {"id": "channel", "desc": "conf 通道键登记 + channel.json 节点化生成",
         "check": channel_ready, "run": install_channel},
    ]


def destroy_steps(ctx):
    home = _tb2_home(ctx)

    def tb2_down(c):
        c.run("rm -rf %s %s %s/channel.json" % (shq(CODE_DIR), shq(home), shq(CODE_DIR)))

    return [{"id": "tb2-down", "desc": "移除 tb2 代码 + 任务体 + channel.json（conf 键与镜像保留）",
             "check": lambda c: False, "run": tb2_down}]


def healthcheck(ctx):
    """import 冒烟 + 通道 state() + 关键镜像在位。"""
    script = (
        "cd /opt/agentstack && python3 -c \"\n"
        "import sys, json\n"
        "sys.path.insert(0, '/opt/agentstack')\n"
        "from tb2 import llm_channel\n"
        "st = llm_channel.state()\n"
        "import subprocess\n"
        "r = subprocess.run(['docker', 'image', 'inspect', 'tb2/kv-store-grpc'],\n"
        "                   capture_output=True)\n"
        "print(json.dumps({'ok': bool(st.get('ok')) and r.returncode == 0,\n"
        "                  'channel': st.get('channel'),\n"
        "                  'real_base': st.get('real_base', '')}))\n"
        "\""
    )
    rc, out, err = ctx.run(script, timeout=60)
    if rc != 0:
        return False, (err or out).strip()[:200]
    try:
        d = json.loads(out.strip().splitlines()[-1])
        return bool(d["ok"]), "channel=%s real=%s" % (d.get("channel"), d.get("real_base", ""))
    except Exception as e:
        return False, "解析失败: %s | %s" % (e, out.strip()[:120])
