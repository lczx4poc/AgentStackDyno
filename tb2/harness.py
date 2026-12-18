#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.harness —— Harbor 语义三阶段的 docker 落地（4.2b / v4.2）

阶段映射（与 TB2/Harbor 对齐，2026-10-30 试点实证）：
  build    docker build -t tb2/<task> <task>/environment
  run      docker run -d --cpus/--memory 按 task.toml，sleep infinity 常驻
  agent    oracle 模式=容器内执行 solution/solve.sh（参考解，仅维护者用）；
           agent 模式=由 run.py 经编排器提交任务，agent 通过 ssh 工具在
           docker 宿主机上 docker exec <container> <cmd> 操作容器（桥接层）
  verify   docker cp tests -> /tests，执行 /tests/test.sh（判分入口不动），
           收 /logs/verifier/reward.txt（0/1）

判分期镜像源替换（试点实证的离线路径，不改判分文件）：
  1) uv 引导：test.sh 固定 `curl astral.sh | sh` 装 uv（跳转 GitHub，控制节点不可达）。
     处置=uv 0.9.5 二进制取自 PyPI 官方 wheel，docker cp 预置 ~/.local/bin 并写
     env 文件（与安装器产物同布局）；verify 时以 bash 函数 shim 容器内 curl，
     令 astral.sh 安装器空转——test.sh 的 source/uvx 路径不受影响。
  2) 解释器：uvx -p 3.13 优先发现容器内 python3.13（仅 py313 底题成立，
     ubuntu 底题会触发受管 cpython 下载——选型清单已把这类排除出首批）。
  3) pytest 8.4.1 由 uvx 从 pypi.org 拉取（控制节点可达）；后续离线镜像化时预热带入。
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import time

UVBIN_DIR = os.environ.get("TB2_UVBIN", "/home/tb2/uvbin")
# env 显式设置 = 覆盖上限（可高于任务 verifier_timeout_sec）；未设置 = 用任务值
VERIFY_POLL_SEC = int(os.environ["TB2_VERIFY_POLL"]) \
    if os.environ.get("TB2_VERIFY_POLL") else None
SOLVE_POLL_SEC = int(os.environ.get("TB2_SOLVE_POLL", "900"))
REWARD_PATH = "/logs/verifier/reward.txt"
PIP_MIRROR = os.environ.get("TB2_PIP_MIRROR",
                            "https://mirrors.aliyun.com/pypi/simple/")

# curl shim：astral.sh 安装器空转（uv 已预置），其余 curl 调用照常透传。
# 经 export -f 传入 test.sh 子进程；不改动 /tests 内任何文件。
_CURL_SHIM = ('curl() { case "$*" in *astral.sh*) return 0;; esac; '
              'command curl "$@"; }; export -f curl')


def _run(cmd, timeout=300, input_bytes=None):
    p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                       input=input_bytes)
    return p.returncode, p.stdout.decode("utf-8", "replace"), \
        p.stderr.decode("utf-8", "replace")


def build_image(task_dir, image):
    env_dir = os.path.join(task_dir, "environment")
    rc, out, err = _run(["docker", "build", "-q", "-t", image, env_dir], timeout=600)
    if rc != 0:
        raise RuntimeError("build %s 失败: %s" % (image, err[-300:]))
    return out.strip()


def run_container(name, image, cpus=1, memory_mb=2048):
    _run(["docker", "rm", "-f", name])
    rc, out, err = _run(["docker", "run", "-d", "--name", name,
                         "--cpus", str(cpus), "-m", "%dm" % int(memory_mb),
                         image, "sleep", "infinity"], timeout=120)
    if rc != 0:
        raise RuntimeError("run %s 失败: %s" % (name, err[-300:]))
    return out.strip()


def exec_ct(container, cmd, timeout=300, workdir=None, detach=False):
    argv = ["docker", "exec"]
    if detach:
        argv.append("-d")
    if workdir:
        argv += ["-w", workdir]
    argv += [container, "bash", "-c", cmd]
    return _run(argv, timeout=timeout)


def exec_stdin(container, script_path, timeout=300):
    """把宿主机脚本喂给容器内 bash（oracle 求解路径）。

    v4.2 起仅作后备；默认走 run_solution（分离执行）——docker exec -i
    的会话会被 solve.sh 后台化（setsid ... &）的存活子进程拖住不返回
    （kv-store-grpc 实证），同步 exec 语义对含常驻服务的参考解不可用。
    """
    data = open(script_path, "rb").read()
    return _run(["docker", "exec", "-i", container, "bash"],
                timeout=timeout, input_bytes=data)


def ensure_cv2_deps(container, task_dir):
    """判分层 opencv 依赖预热（libGL.so.1 系，实测实证）：

    tests 引用 cv2/opencv 的题（pytorch-model-cli），其 test.sh 的 apt 清单
    只装 libsm6/libxext6 不含 libgl1，cv2 import 即 pytest collection error
    （此前能 PASS 属镜像源 ffmpeg 依赖解析的侥幸）。best-effort 预热，
    不改判分文件；tests 无 cv2 引用的题零开销跳过。
    """
    try:
        rc, out, _ = _run(["grep", "-rilE", r"import cv2|opencv",
                           os.path.join(task_dir, "tests")], timeout=30)
        if rc != 0 or not out.strip():
            return "cv2 deps: not needed"
        rc, out, err = exec_ct(
            container,
            "ldconfig -p | grep -q libGL.so.1 || "
            "(apt-get update -qq && DEBIAN_FRONTEND=noninteractive "
            "apt-get install -y -qq libgl1 libglib2.0-0)", timeout=300)
        return "cv2 deps: %s" % ("ok" if rc == 0 else ("fail " + (err or out)[-120:]))
    except Exception as e:
        return "cv2 deps skip: %s" % str(e)[:120]


def run_solution(container, solve_host_path, timeout_sec=None):
    """参考解分离执行：docker cp 进容器 -> -d 后台跑 -> 轮询 rc 标记文件。
    返回 (solve_rc, log_tail)。solve.sh 末行 setsid 后台化服务也能正常收尾。"""
    timeout_sec = int(timeout_sec or SOLVE_POLL_SEC)
    rc, _, err = _run(["docker", "cp", solve_host_path,
                       "%s:/tmp/.tb2_solve.sh" % container])
    if rc != 0:
        raise RuntimeError("docker cp solve.sh 失败: %s" % err[-200:])
    exec_ct(container,
            "rm -f /tmp/.tb2_solve_rc; bash /tmp/.tb2_solve.sh "
            "> /tmp/.tb2_solve.log 2>&1; echo $? > /tmp/.tb2_solve_rc",
            timeout=10, detach=True)
    t0 = time.time()
    solve_rc, log_tail = None, ""
    while time.time() - t0 < timeout_sec:
        time.sleep(10)
        rc, out, _ = exec_ct(container, "cat /tmp/.tb2_solve_rc 2>/dev/null",
                             timeout=30)
        if rc == 0 and out.strip():
            solve_rc = int(out.strip().splitlines()[-1])
        rc, out, _ = exec_ct(container, "tail -5 /tmp/.tb2_solve.log 2>/dev/null",
                             timeout=30)
        log_tail = out
        if solve_rc is not None:
            break
    return solve_rc, log_tail[-400:]


def uv_bootstrap(container):
    """判分预检（镜像源替换，见模块说明）：
    1) apt 源换国内镜像（test.sh 判分前 apt-get update；deb.debian.org/
       archive.ubuntu.com 从控制节点访问慢，2026-10-30 实证会导致判分超时）；
    2) uv/uvx 预置（PyPI 官方 wheel 0.9.5，与 test.sh 固定版本一致）。"""
    exec_ct(container,
            "sed -i 's|deb.debian.org|mirrors.aliyun.com|g; "
            "s|archive.ubuntu.com|mirrors.aliyun.com|g; "
            "s|security.ubuntu.com|mirrors.aliyun.com|g' "
            "/etc/apt/sources.list /etc/apt/sources.list.d/* 2>/dev/null; "
            "pip config set global.index-url %s 2>/dev/null; true" % PIP_MIRROR,
            timeout=60)
    rc, out, err = exec_ct(container, "mkdir -p /root/.local/bin", timeout=60)
    if rc != 0:
        raise RuntimeError("mkdir 失败: %s" % err[-200:])
    for f in ("uv", "uvx"):
        src = os.path.join(UVBIN_DIR, f)
        if not os.path.isfile(src):
            raise FileNotFoundError("缺 uv 引导二进制: %s（TB2_UVBIN=%s）" % (src, UVBIN_DIR))
        rc, _, err = _run(["docker", "cp", src, "%s:/root/.local/bin/%s" % (container, f)])
        if rc != 0:
            raise RuntimeError("docker cp %s 失败: %s" % (f, err[-200:]))
    env_line = ("export PATH=/root/.local/bin:/usr/local/sbin:/usr/local/bin:"
                "/usr/sbin:/usr/bin:/sbin:/bin; export UV_HTTP_TIMEOUT=180; "
                "export PIP_INDEX_URL=%s" % PIP_MIRROR)
    exec_ct(container, "chmod +x /root/.local/bin/uv /root/.local/bin/uvx; "
                       "echo %s > /root/.local/bin/env" % shlex.quote(env_line),
            timeout=60)
    rc, out, _ = exec_ct(container, "/root/.local/bin/uv --version", timeout=60)
    if rc != 0:
        raise RuntimeError("uv 引导后不可执行")
    return out.strip()


def verify(container, tests_dir, timeout_sec=600):
    """Harbor verify 阶段：docker cp tests -> /tests -> /tests/test.sh -> reward。"""
    rc, _, err = _run(["docker", "cp", tests_dir, "%s:/tests" % container])
    if rc != 0:
        raise RuntimeError("docker cp tests 失败: %s" % err[-200:])
    t0 = time.time()
    cmd = "%s; bash /tests/test.sh > /tmp/tb2_verify.log 2>&1" % _CURL_SHIM
    exec_ct(container, cmd, timeout=10, detach=True)  # 后台跑，轮询收尾
    deadline = t0 + (VERIFY_POLL_SEC if VERIFY_POLL_SEC else timeout_sec)
    reward, log_tail = None, ""
    while time.time() < deadline:
        time.sleep(10)
        rc, out, _ = exec_ct(container, "cat %s 2>/dev/null" % REWARD_PATH, timeout=30)
        if rc == 0 and out.strip():
            reward = out.strip().splitlines()[-1].strip()
        rc, out, _ = exec_ct(container, "tail -5 /tmp/tb2_verify.log 2>/dev/null",
                             timeout=30)
        log_tail = out
        if reward is not None:
            break
    return {"reward": reward, "wall": round(time.time() - t0, 1),
            "log_tail": log_tail[-500:]}


def cleanup(container):
    _run(["docker", "rm", "-f", container])
