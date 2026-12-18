#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tb2.llm_channel —— TB2 LLM 通道三态开关（v4.2，方案文档阶段二-01）

通道定义（LiteLLM config.yaml 的 api_base 指向谁）：
  real    -> 真实 vLLM（基线态，恢复目标）
  record  -> recorder（控制节点本地 :9302，写通道）-> 真实 vLLM 旁录 fixture
  replay  -> mock_server（控制节点本地 :9301，读通道，fixtures=mock/fixtures_tb2）

为什么这样做
------------
TB2 的 agent 模式经编排器提交，编排器 LLM 固定走 LiteLLM(:4000)，端点来自
graph.py 模块级构造（.env），进程内无法按任务切换。既有杠杆是 Portal「推理
开关」（settings_api.set_inference）：改 yaml api_base + systemctl restart
agent-litellm + 就绪轮询。本模块与其完全同构，但用**独立 conf 键与独立
fixture 目录**，互不踩踏：

  隔离边界（方案文档硬约束）：
  - Portal 开关：inference_mode / inference_mock_base（指向 187/191 观测
    节点在役 mock，RB/OPS 回放用）——本模块一律不读写这两个键；
  - TB2 通道：conf [orchestrator] tb2_llm_channel（real/record/replay）+
    tb2_real_base（真实 vLLM base 快照，首次切换时登记，恢复零漂移）；
  - fixture 命名空间：mock/fixtures_tb2/（git 管理、脱敏后入库），与 RB/OPS
    的 /opt/mock_dev/fixtures 物理隔离。

安全设计：
  - 真实 base 登记：仅当当前 yaml api_base 不是本模块管理的 recorder/mock
    地址时才允许登记（防止错把通道地址当真实 base 固化）；
  - yaml 替换：备份 .bak_tb2 -> re.sub count=1 -> tmp + os.replace（同 Portal）；
  - 重启就绪：40x3s 轮询 /v1/models（200/401/403 均视为就绪）；
  - recorder/mock 生命周期由本模块托管（pid 文件 + 日志落 /tmp），switch 前
    先停旧实例再起新实例，避免端口占用与 label 残留。

职责边界：本模块只做通道管理与状态报告；试跑（tb2.run）只校验一致性不擅自
切网关（单题试跑的切换动作在控制台完成，批量建基准走 tb2.record_all）。
"""
from __future__ import annotations

import configparser
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF = os.environ.get("TB2_CONF", "/etc/agentstack/agentstack.conf")
LITELLM_CFG = os.environ.get("TB2_LITELLM_CFG", "/opt/agentstack/litellm/config.yaml")
LITELLM_UNIT = os.environ.get("TB2_LITELLM_UNIT", "agent-litellm")

RECORDER_PORT = int(os.environ.get("TB2_RECORDER_PORT", "9302"))
MOCK_PORT = int(os.environ.get("TB2_MOCK_PORT", "9301"))
# api_base 带 /v1（与真实 base 同形；实战口径）
RECORDER_BASE = "http://127.0.0.1:%d/v1" % RECORDER_PORT
MOCK_BASE = "http://127.0.0.1:%d/v1" % MOCK_PORT
FIXTURES_DIR = os.path.join(REPO, "mock", "fixtures_tb2")

_CHANNELS = ("real", "record", "replay")
_PID = "/tmp/tb2_llm_channel_%s.pid"
_LOG = "/tmp/tb2_llm_channel_%s.log"


# ---------------- conf（行级读写，保持文件格式零重排） ----------------

def conf_get(key, default=""):
    try:
        c = configparser.ConfigParser()
        c.read(CONF, encoding="utf-8")
        return c.get("orchestrator", key, fallback=default)
    except Exception:
        return default


def conf_set(key, val):
    """行级替换/插入 [orchestrator] 段的键，保留其余内容与顺序。"""
    with open(CONF, encoding="utf-8") as f:
        lines = f.read().splitlines()
    out, in_sec, done = [], False, False
    for l in lines:
        s = l.strip()
        if s.startswith("["):
            if in_sec and not done and key not in ("",):
                out.append("%s = %s" % (key, val))   # 段尾补插
                done = True
            in_sec = (s == "[orchestrator]")
        elif in_sec and not done and s.split("=")[0].strip() == key:
            out.append("%s = %s" % (key, val))
            done = True
            continue
        out.append(l)
    if not done:
        out.append("%s = %s" % (key, val))
    tmp = CONF + ".tmp_tb2"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, CONF)


# ---------------- yaml api_base ----------------

def _read_yaml():
    with open(LITELLM_CFG, encoding="utf-8") as f:
        return f.read()


def yaml_api_base():
    try:
        m = re.search(r"api_base:\s*(\S+)", _read_yaml())
        return m.group(1) if m else ""
    except Exception:
        return ""


def set_yaml_api_base(base):
    """替换第一个 api_base（同 Portal 口径）：备份 -> sub count=1 -> 原子替换。"""
    txt = _read_yaml()
    bak = LITELLM_CFG + ".bak_tb2"
    if not os.path.exists(bak):
        with open(bak, "w", encoding="utf-8") as f:
            f.write(txt)
    new = re.sub(r"(api_base:\s*)\S+", lambda m: m.group(1) + base, txt, count=1)
    if base not in new:
        raise RuntimeError("api_base 替换失败（%s）" % base)
    tmp = LITELLM_CFG + ".tmp_tb2"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new)
    os.replace(tmp, LITELLM_CFG)


# ---------------- 真实 base 快照 ----------------

def ensure_real_base():
    """返回并保证 conf tb2_real_base 已登记（登记前提：当前 yaml 不在通道地址上）。"""
    real = conf_get("tb2_real_base", "").strip()
    if real:
        return real
    cur = yaml_api_base()
    if not cur:
        raise RuntimeError("无法登记真实 base：yaml 无 api_base")
    if "127.0.0.1:%d" % RECORDER_PORT in cur or "127.0.0.1:%d" % MOCK_PORT in cur:
        raise RuntimeError("当前 api_base 是通道地址（%s），拒绝登记为真实 base；"
                           "请先从备份 %s.bak_tb2 恢复" % (cur, LITELLM_CFG))
    conf_set("tb2_real_base", cur)
    return cur


# ---------------- 本地 recorder / mock 进程托管 ----------------

def _http_json(url, timeout=3):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def recorder_health():
    h = _http_json("http://127.0.0.1:%d/health" % RECORDER_PORT)
    return h if h.get("ok") else {"ok": False}


def mock_health():
    h = _http_json("http://127.0.0.1:%d/health" % MOCK_PORT)
    return h if h.get("ok") else {"ok": False}


def _stop(name):
    """停托管进程（pid 文件）；进程不存在则清理残留 pid。"""
    pf = _PID % name
    try:
        pid = int(open(pf).read().strip())
    except Exception:
        return
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            time.sleep(0.2)
            try:
                os.kill(pid, 0)
            except OSError:
                break
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        os.remove(pf)
    except OSError:
        pass


def _start(name, argv):
    _stop(name)
    os.makedirs(FIXTURES_DIR, exist_ok=True)
    logf = open(_LOG % name, "a")
    proc = subprocess.Popen(argv, stdout=logf, stderr=subprocess.STDOUT,
                            start_new_session=True, cwd=REPO)
    with open(_PID % name, "w") as f:
        f.write(str(proc.pid))
    # 就绪轮询（10s）
    port = RECORDER_PORT if name == "recorder" else MOCK_PORT
    for _ in range(20):
        time.sleep(0.5)
        h = _http_json("http://127.0.0.1:%d/health" % port, timeout=2)
        if h.get("ok"):
            return True
    raise RuntimeError("%s 启动后 10s 未就绪（日志 %s）" % (name, _LOG % name))


def start_recorder(real_base, label, fixtures_dir=None):
    # v4.2：TB2 录制必须 --no-sanitize——sanitize 把 tool_calls 参数里的
    # 内网 IP（192.0.2.10）换成 <INT_IP_1> 占位，回放响应带着占位符，agent
    # 全程 ssh 连接失败、错误输出又被 skeleton 常数化吸收 → 轨迹同构但副作用
    # 为零（20261031 试点实证）。TB2 fixture 只含内网 IP/容器名（无口令密钥，
    # secret_scan 兜底），关闭 sanitize 是回放有效性的必要条件。
    outdir = fixtures_dir or FIXTURES_DIR
    os.makedirs(outdir, exist_ok=True)
    return _start("recorder", [sys.executable, "-m", "mock.recorder",
                               "--upstream", real_base, "--bind", "127.0.0.1",
                               "--port", str(RECORDER_PORT), "--label", label,
                               "--outdir", outdir, "--no-sanitize"])


def start_mock(fixtures_dir=None, only_label=None):
    """起回放通道。only_label 非空时只载入该 label 的 fixture（命名空间隔离，
    防止自制题与 TB2 权威集在同一个 mock 进程里互相 deep 匹配）。"""
    outdir = fixtures_dir or FIXTURES_DIR
    os.makedirs(outdir, exist_ok=True)
    argv = [sys.executable, "-m", "mock.mock_server",
            "--bind", "127.0.0.1", "--port", str(MOCK_PORT), "--fixtures", outdir]
    if only_label:
        argv += ["--only-label", only_label]
    return _start("mock", argv)


# ---------------- litellm 重启与就绪 ----------------

def restart_litellm(log=None):
    def _log(m):
        if log is not None:
            log(m)
    _log("重启 %s（首次初始化约 35-40s）" % LITELLM_UNIT)
    p = subprocess.run(["systemctl", "restart", LITELLM_UNIT],
                       capture_output=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError("重启失败: " + (p.stderr or b"").decode("utf-8", "replace")[:200])
    for i in range(40):
        time.sleep(3)
        try:
            req = urllib.request.Request("http://127.0.0.1:4000/v1/models")
            with urllib.request.urlopen(req, timeout=5) as r:
                if r.status == 200:
                    _log("网关就绪（%ds）" % ((i + 1) * 3))
                    return True
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                _log("网关就绪（%ds，鉴权口径）" % ((i + 1) * 3))
                return True
        except Exception:
            pass
        if i in (5, 15, 30):
            _log("等待网关就绪…（%ds）" % ((i + 1) * 3))
    raise RuntimeError("网关 120s 内未就绪")


def litellm_up():
    try:
        with urllib.request.urlopen("http://127.0.0.1:4000/health/liveliness",
                                    timeout=4) as r:
            return r.status == 200
    except Exception:
        return False


# ---------------- 一致性判定 / 状态 / 切换 ----------------

def consistent(st=None):
    st = st or state()
    ch, yb = st["channel"], st["yaml_base"]
    if ch == "real":
        if not st["real_base"]:
            # 从未切换过（未登记快照）= 初始 real 态：yaml 只要不在通道地址上即一致
            return yb not in (RECORDER_BASE, MOCK_BASE)
        return yb == st["real_base"]
    if ch == "record":
        return yb == RECORDER_BASE and st["recorder"].get("ok") is True
    if ch == "replay":
        return yb == MOCK_BASE and st["mock"].get("ok") is True
    return False


def state():
    return {"ok": True, "channel": conf_get("tb2_llm_channel", "real") or "real",
            "yaml_base": yaml_api_base(), "real_base": conf_get("tb2_real_base", ""),
            "recorder_base": RECORDER_BASE, "mock_base": MOCK_BASE,
            "fixtures_dir": conf_get("tb2_fixtures_dir", "") or FIXTURES_DIR,
            "only_label": conf_get("tb2_only_label", ""),
            "recorder": recorder_health(), "mock": mock_health(),
            "litellm_up": litellm_up()}


def state_full():
    """state() + consistent（分开写避免递归；外部消费统一走本函数）。"""
    st = state()
    st["consistent"] = consistent(st)
    return st


def switch(channel, label="tb2-batch", log=None, fixtures_dir=None,
           only_label=None):
    """切换通道；每次切换都重启 agent-litellm 并等待就绪。"""
    def _log(m):
        if log is not None:
            log(m)
    if channel not in _CHANNELS:
        raise RuntimeError("channel 只支持 real | record | replay")
    real = ensure_real_base()
    if channel == "real":
        _log("api_base -> %s（真实 vLLM）" % real)
        set_yaml_api_base(real)
        _stop("recorder")
        _stop("mock")
    elif channel == "record":
        _stop("mock")
        _log("启动 recorder :%d（label=%s, outdir=%s）"
             % (RECORDER_PORT, label, fixtures_dir or FIXTURES_DIR))
        start_recorder(real, label, fixtures_dir)
        _log("api_base -> %s（recorder 旁录）" % RECORDER_BASE)
        set_yaml_api_base(RECORDER_BASE)
    else:  # replay
        _stop("recorder")
        _log("启动 mock_server :%d（fixtures=%s%s）"
             % (MOCK_PORT, fixtures_dir or FIXTURES_DIR,
                ("，only_label=" + only_label) if only_label else ""))
        start_mock(fixtures_dir, only_label)
        _log("api_base -> %s（回放）" % MOCK_BASE)
        set_yaml_api_base(MOCK_BASE)
    restart_litellm(log=_log)
    conf_set("tb2_llm_channel", channel)
    conf_set("tb2_fixtures_dir", fixtures_dir or "")
    conf_set("tb2_only_label", only_label or "")
    _log("通道已切换: %s" % channel)
    return {"ok": True, "channel": channel}


if __name__ == "__main__":
    print(json.dumps(state_full(), ensure_ascii=False, indent=1))
