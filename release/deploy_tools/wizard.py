#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wizard.py — AgentStackDyno 从 0 部署向导（deploy_tools 微型 Web 服务，v3.3）
================================================================================
场景：4 台刚装完 OS 的空白服务器（基础配置：hosts / SSH 互信 / docker；python3.11 由向导自动铺设，
Ubuntu22.04 自带 3.10 与 wheels 的 3.11 口径不一致，必须部署过程自处理，不属于用户手备项），
release 部署载荷已拷贝到节点 1。此时引擎、门户、CLI 均不存在，唯一入口就是本向导。

启动：bash deploy_tools/start.sh   →  浏览器访问 http://<节点1 IP>:8300

定位（与 portal /deploy 运维台的关系）：
  - 本向导 = Day-0 冷启动：选节点、选角色 → 自动生成 inventory yaml + agentstack.conf
    → 安置引擎 → 调 deployctl install 完成首装 → 交接门户。
  - portal /deploy = Day-2 运维：幂等 install/destroy、三档重置、凭据漂移自愈。

设计纪律：
  - 零第三方依赖（python3 标准库；yaml 经 vendor/ 兜底，见 _pyenv()）
  - 单一安装真理源：向导不实现任何组件安装逻辑，组件安装全部走引擎 deployctl
  - 向导经 systemd-run 瞬态单元运行（start.sh），独立 cgroup 不被部署动作连带
  - 密码自动生成并落盘 wizard_state/secrets.json；配置生成前有备份
"""
import json
import os
import re
import secrets as _secrets
import socket
import string as _string
import subprocess
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("WIZARD_PORT", "8300"))
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # release 根
TOOLS = os.path.join(BASE, "deploy_tools")
STATE_DIR = os.path.join(TOOLS, "wizard_state")
LOG_DIR = os.path.join(TOOLS, "wizard_logs")
STATE_FILE = os.path.join(STATE_DIR, "wizard.json")
SECRETS_FILE = os.path.join(STATE_DIR, "secrets.json")
VENDOR = os.path.join(TOOLS, "vendor")
AGENTSTACK = os.environ.get("WIZARD_ROOT", "/opt/agentstack")          # 引擎与 inventory 安置根
CONF_PATH = os.environ.get("WIZARD_CONF", "/etc/agentstack/agentstack.conf")
LEDGER_PATH = os.path.join(AGENTSTACK, "deploy_ledger.json")           # v3.4-T2 环境判别信号
CLUSTER_JSON = "/etc/agentstack/cluster.json"
ENGINE_TAR = os.path.join(BASE, "code", "engine.tar.gz")
DEBS311_DIR = os.path.join(BASE, "debs-python311")
LANGFUSE_ENV_SRC = os.path.join(BASE, "conf", "langfuse.env")
PY = "/usr/bin/python3.11" if os.path.exists("/usr/bin/python3.11") else "/usr/bin/python3"

# v3.4 防旧包：release 根 VERSION 文件（与部署载荷名一致，如 v3.4）；缺失=旧现场
RELEASE_VERSION = ""
try:
    with open(os.path.join(BASE, "VERSION"), encoding="utf-8") as _fv:
        RELEASE_VERSION = _fv.read().strip()
except Exception:
    RELEASE_VERSION = ""

# 角色套餐 → 组件放置（镜像 four-node 现役拓扑；note 与现役 inventory 保持一致）
ROLE_TITLES = {
    "orch": "编排面（网关/编排器/门户/CLI/评测/知识库/仓库/NFS）",
    "data": "数据（PostgreSQL+Redis）",
    "sandbox": "沙箱（容器池+runner）",
    "obs": "观测（Langfuse/Prometheus/Grafana）",
}
ROLE_COMPONENTS = {
    "orch": [("orchestrator", None), ("gateway", None), ("portal", None), ("mcp-fs", None),
             ("evalscope", None), ("cli", None), ("registry", "debs 离线安装"),
             ("sharedstore", "NFS 服务端；客户端引擎自动挂载"), ("knowledge", "v3.2 知识库"),
             ("tb2", "TB2 评测通道（可选，默认 real 通道）")],
    "data": [("datastore", None)],
    "sandbox": [("sandbox", "instance: 1")],
    "obs": [("tracing", None), ("observability", None),
            ("mock", "mock 推理服务（v3.6 回环标准功能）")],
}

_JOB = {"status": "idle", "rc": None, "started": 0, "ended": 0, "log": None, "kind": None,
        "selfcheck": None}


def _key_selfcheck():
    """install 成功后自检（v3.4 T1.3）：orchestrator 的 key 试调 litellm /v1/models。
    401/连接失败 = virtual key 未入库或 prisma 迁移未执行，避免 rc=0 假绿。"""
    try:
        cfg = {}
        p = os.path.join(AGENTSTACK, "orchestrator", ".env")
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    cfg[k.strip()] = v.strip().strip('"').strip("'")
        base = (cfg.get("OPENAI_API_BASE") or "").rstrip("/")
        key = cfg.get("OPENAI_API_KEY") or ""
        if not (base and key):
            return {"ok": False, "detail": "orchestrator .env 缺 OPENAI_API_BASE/OPENAI_API_KEY"}
        # v3.4 修复：base 常见形态为 http://localhost:4000/v1（已含 /v1），
        # 原实现再拼 /v1 → /v1/v1/models 404 假 FAIL；按是否以 /v1 结尾归一化
        url = base + "/models" if base.endswith("/v1") else base + "/v1/models"
        req = urllib.request.Request(url,
                                     headers={"Authorization": "Bearer " + key})
        with urllib.request.urlopen(req, timeout=20) as r:
            return {"ok": r.status == 200, "detail": "HTTP %s @ %s" % (r.status, url)}
    except urllib.error.HTTPError as e:
        return {"ok": False, "detail": "HTTP %s（key 未入库或 litellm 迁移未执行）" % e.code}
    except Exception as e:
        return {"ok": False, "detail": str(e)[:200]}
_JOB_LOCK = threading.Lock()


# ---------------- 状态与日志 ----------------

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
    return {"nodes": [], "params": {}, "generated": None, "probe": {}}


def save_state(st):
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def log_write(name, text):
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(os.path.join(LOG_DIR, name + ".log"), "a", encoding="utf-8") as f:
        f.write(text)


def log_tail(name, n=120):
    p = os.path.join(LOG_DIR, name + ".log")
    if not os.path.exists(p):
        return []
    with open(p, "rb") as f:
        data = f.read()
    return data.decode("utf-8", "replace").splitlines()[-n:]


def gen_password(n=24):
    alphabet = _string.ascii_letters + _string.digits
    return "".join(_secrets.choice(alphabet) for _ in range(n))


def load_secrets(regen=False):
    # v3.8：internal_token 收编进 secrets（build_conf 生成 [orchestrator] internal_token，
    # 修复 fresh 部署 orchestrator env 检查 FAIL：conf 段缺项 internal_token）
    sec = None
    if not regen and os.path.exists(SECRETS_FILE):
        try:
            with open(SECRETS_FILE, encoding="utf-8") as f:
                sec = json.load(f)
        except (OSError, ValueError):
            sec = None
    dirty = False
    if not isinstance(sec, dict) or "pg_pwd" not in sec:
        sec = {"pg_pwd": gen_password(24),
               "registry_pwd": gen_password(20),
               "litellm_master_key": "sk-" + gen_password(28),
               "generated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        dirty = True
    if "internal_token" not in sec:
        sec["internal_token"] = gen_password(48)
        dirty = True
    if "pg_ro_pwd" not in sec:
        # v4.35：agent_ro 只读口令纳入 secrets。此前该口令以静态默认值写在
        # engine/components/datastore.py 里，等于把在役口令随部署载荷分发。
        sec["pg_ro_pwd"] = gen_password(20)
        dirty = True
    if "lf_sso_pwd" not in sec:
        # Langfuse SSO 口令改为现场生成并持久化。此前该值以固定串
        # 写死在 build_conf 的 conf 模板里，等于把在役口令随部署载荷分发；且与
        # langfuse.env 的 INIT_USER_PASSWORD 不是同一个值，SSO 登录必然失败。
        sec["lf_sso_pwd"] = gen_password(20)
        dirty = True
    if dirty:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(SECRETS_FILE, "w", encoding="utf-8") as f:
            json.dump(sec, f, ensure_ascii=False, indent=2)
    return sec


# ---------------- 远程执行（互信 ssh；本机直跑） ----------------

def _is_local(ip):
    try:
        return ip in set(socket.gethostbyname_ex(socket.gethostname())[2]) | {"127.0.0.1"}
    except OSError:
        return False


def _b64sh(script):
    import base64
    b64 = base64.b64encode(script.encode("utf-8")).decode()
    return "echo %s | base64 -d | bash" % b64


def node_run(ip, script, timeout=120):
    """在节点上执行脚本（本机直跑，远端互信 ssh + base64 防引号嵌套）。返回 (rc, out)"""
    if _is_local(ip):
        try:
            p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=timeout)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired:
            return 124, "[timeout]"
    try:
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ip,
                            _b64sh(script)], capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "[timeout] ssh 超时"
    except OSError as e:
        return -1, "[oserror] %s" % e


PROBE_SCRIPT = (
    "echo \"host=$(hostname)\"; "
    "echo \"py311=$(" + PY.replace("/usr/bin/", "") + " --version 2>/dev/null || echo MISSING)\"; "
    "echo \"docker=$(docker --version 2>/dev/null | awk '{print $3}' || echo MISSING)\"; "
    "echo \"disk=$(df -h / | awk 'NR==2{print $4}')\"; "
    "echo \"cores=$(nproc) mem=$(free -h | awk 'NR==2{print $2}')\""
)


def probe_node(ip):
    rc, out = node_run(ip, PROBE_SCRIPT, timeout=30)
    info = {"ip": ip, "ok": rc == 0, "hostname": "", "py311": "?", "docker": "?",
            "disk": "?", "hw": "", "err": ""}
    if rc != 0:
        info["err"] = (out or "连接失败")[:200].strip()
        if "Permission denied" in out:
            info["err"] = "SSH 互信未配置（Permission denied）"
        return info
    for line in out.splitlines():
        if "=" not in line:
            continue
        k, _, v = line.strip().partition("=")
        if k == "host":
            info["hostname"] = v.strip()
        elif k == "py311":
            info["py311"] = "MISSING" in v and "缺失" or v.replace("Python ", "")
        elif k == "docker":
            info["docker"] = "MISSING" in v and "缺失" or v
        elif k == "disk":
            info["disk"] = v.strip()
        elif k == "cores":
            info["hw"] = v.strip()
    return info


# ---------------- 基础依赖铺设：python3.11（wheels 为 3.11 口径，3.10 装不上） ----------------

def ensure_py311(nodes):
    """全节点铺设 python3.11：本机缺失→dpkg 离线安装；远端缺失→scp debs 后 dpkg。
    返回 (ok, msgs)。release/debs-python311 为必要发行物。"""
    msgs = []
    if not os.path.isdir(DEBS311_DIR) or not os.listdir(DEBS311_DIR):
        return False, ["release/debs-python311 缺失（部署载荷不完整，无法自动铺设）"]
    for n in nodes:
        ip = n["ip"]
        rc, out = node_run(ip, "command -v python3.11 >/dev/null 2>&1 && echo HAS || echo NO", timeout=30)
        if "HAS" in out:
            msgs.append("%s 已有 python3.11，跳过" % ip)
            continue
        if _is_local(ip):
            r, o = node_run(ip, "dpkg -i %s/*.deb >/dev/null 2>&1; command -v python3.11 >/dev/null && echo PYOK" % DEBS311_DIR, timeout=300)
        else:
            p = subprocess.run(["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-r",
                                DEBS311_DIR, "root@%s:/tmp/" % ip],
                               capture_output=True, text=True, timeout=600)
            if p.returncode != 0:
                ok = False
                msgs.append("%s 推送 debs 失败: %s" % (ip, (p.stderr or "")[:120]))
                continue
            r, o = node_run(ip, "dpkg -i /tmp/debs-python311/*.deb >/dev/null 2>&1; command -v python3.11 >/dev/null && echo PYOK", timeout=300)
        if r == 0 and "PYOK" in o:
            msgs.append("%s python3.11 已离线安装" % ip)
        else:
            msgs.append("%s python3.11 安装失败: %s" % (ip, (o or "")[-150:]))
            ok = False
    return (not any("失败" in m for m in msgs)), msgs


# ---------------- 基础依赖铺设：release 分发（引擎远端步骤依赖 RELEASE_DIR 在各节点存在） ----------------

DIST_BASE = ["code", "conf", "code_conf", "debs", "debs-python311", "sysconf", "reqs"]
# wheels 按角色分发不整发：沙箱节点 wheels/sandbox（桥 venv 离线装）；obs 节点 wheels/locust（Locust 压测服务，v3.4）
DIST_BY_ROLE = {"sandbox": ["wheels/sandbox"], "obs": ["wheels/locust"]}


def distribute_release(nodes):
    """把引擎远端步骤所需的 release 子集分发到远端节点（历史手工步骤固化）。"""
    msgs = []
    ok = True
    for n in nodes:
        if _is_local(n["ip"]):
            continue
        node_run(n["ip"], "mkdir -p /opt/agentstack/release", timeout=30)
        dirs = DIST_BASE + DIST_BY_ROLE.get(n.get("role"), [])
        for d in dirs:
            src = os.path.join(BASE, d)
            if not os.path.isdir(src):
                ok = False
                msgs.append("%s 缺 %s，部署载荷不完整" % (n["ip"], d))
                continue
            # 子目录（如 wheels/sandbox）：先建父目录再拷入，否则 scp 会平铺成 release/sandbox
            if "/" in d:
                parent = os.path.dirname(d)
                node_run(n["ip"], "mkdir -p /opt/agentstack/release/%s" % parent, timeout=30)
                dst = "root@%s:/opt/agentstack/release/%s/" % (n["ip"], parent)
            else:
                dst = "root@%s:/opt/agentstack/release/" % n["ip"]
            p = subprocess.run(["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-r", src, dst],
                               capture_output=True, text=True, timeout=1800)
            if p.returncode != 0:
                ok = False
                msgs.append("%s 分发 %s 失败: %s" % (n["ip"], d, (p.stderr or "")[:100]))
        if ok:
            msgs.append("%s release 子集已分发（%d 项）" % (n["ip"], len(dirs)))
    return ok, msgs


# ---------------- 生成：inventory yaml + agentstack.conf ----------------

def build_inventory_yaml(cluster, desc, nodes):
    """nodes: [{name,ip,role}]，按角色套餐展开 placements。返回 yaml 文本"""
    lines = ["apiVersion: inventory/v1",
             "name: %s" % cluster,
             "description: %s" % (desc or "deploy_tools 向导生成（%s）" % time.strftime("%Y-%m-%d %H:%M")),
             "nodes:"]
    for n in nodes:
        role = {"orch": "orchestrator", "data": "data", "sandbox": "worker", "obs": "worker"}.get(n["role"], "worker")
        lines.append("  - {name: %s, ip: %s, role: %s, labels: [cpu]}" % (n["name"], n["ip"], role))
    lines.append("placements:")
    # v3.55：角色词表统一（此前 inventory 里的 role 用 orchestrator，
    # 而 ROLE_COMPONENTS 的键是 orch，两套词表并存导致 orch 节点组件整组丢失）。
    # 这里做双向兼容归一：orchestrator/portal/master → orch。
    _ROLE_ALIAS = {"orchestrator": "orch", "portal": "orch", "master": "orch", "gateway": "orch"}
    _sbx_n = 0
    for n in nodes:
        _role_key = _ROLE_ALIAS.get(n["role"], n["role"])
        for comp, note in ROLE_COMPONENTS.get(_role_key, []):
            if comp == "sandbox":
                _sbx_n += 1  # v3.8：多沙箱节点 instance 递增
                lines.append("  - {component: sandbox, node: %s, instance: %d}" % (n["name"], _sbx_n))
            else:
                lines.append("  - {component: %s, node: %s%s}" % (
                    comp, n["name"], (", note: %s" % note) if note else ""))
    # v3.6：mock 是标准功能——单机/无 obs 节点形态合设到 orch 节点（观测角色=本机）
    if not any(n["role"] == "obs" for n in nodes):
        _orch = next((n for n in nodes if _ROLE_ALIAS.get(n["role"], n["role"]) == "orch"), None)
        if _orch:
            lines.append("  - {component: mock, node: %s, note: all-in-one 观测角色合设}" % _orch["name"])
    data_ip = next((n["ip"] for n in nodes if n["role"] == "data"), nodes[0]["ip"])
    orch_ip = next((n["ip"] for n in nodes if n["role"] == "orch"), nodes[0]["ip"])
    subnet = ".".join(orch_ip.split(".")[:3]) + ".0/24"
    p = st_params()
    lines += [
        "options:",
        "  sharedstore: {enabled: true, config: {EXPORT_PATH: /opt/agentstack/workspace, SUBNET: %s}}" % subnet,
        "  knowledge: {enabled: true}",
        "  inference:",
        "    mode: external_endpoint",
        "    endpoint: %s" % (p.get("llm_base") or "http://REPLACE-ME:8001"),
        "    model: %s" % (p.get("llm_model") or "REPLACE-ME"),
    ]
    return "\n".join(lines) + "\n"


def _resolve_lf_keys(user_pk, user_sk):
    """Langfuse key 单一真理源：secrets.json（向导生成）→ release/conf/langfuse.env。

    v4.35：此前默认直接取 conf 模板里的 INIT 预置 key，而模板是
    `pk-lf-change_me` / `sk-lf-change_me` 占位符 → 全新安装后编排器配置守卫
    判「占位符/已知弱口令」直接 exit 78（全新环境实测）。改为：
      用户手填 > secrets.json 已生成值 > 现场生成并落 secrets.json；
    三个来源最终都写回 langfuse.env，保证「Langfuse 首启建的 key = conf 里的 key」。
    """
    sec = load_secrets()
    pk = sk = ""
    try:
        for line in open(LANGFUSE_ENV_SRC, encoding="utf-8"):
            line = line.strip()
            if line.startswith("LANGFUSE_INIT_PROJECT_PUBLIC_KEY="):
                pk = line.split("=", 1)[1].strip()
            elif line.startswith("LANGFUSE_INIT_PROJECT_SECRET_KEY="):
                sk = line.split("=", 1)[1].strip()
    except OSError:
        pass
    _bad = ("", "pk-lf-change_me", "sk-lf-change_me", "pk-later", "sk-later")
    if user_pk:
        pk = user_pk
    elif sec.get("lf_pk"):
        pk = sec["lf_pk"]
    elif pk in _bad:
        pk = "pk-lf-" + _secrets.token_hex(16)
    if user_sk:
        sk = user_sk
    elif sec.get("lf_sk"):
        sk = sec["lf_sk"]
    elif sk in _bad:
        sk = "sk-lf-" + _secrets.token_hex(24)
    if sec.get("lf_pk") != pk or sec.get("lf_sk") != sk:
        sec["lf_pk"] = pk
        sec["lf_sk"] = sk
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            with open(SECRETS_FILE, "w", encoding="utf-8") as f:
                json.dump(sec, f, indent=1)
        except OSError:
            pass
    try:
        lines = open(LANGFUSE_ENV_SRC, encoding="utf-8").read().splitlines()
        out = []
        for ln in lines:
            if ln.startswith("LANGFUSE_INIT_PROJECT_PUBLIC_KEY="):
                ln = "LANGFUSE_INIT_PROJECT_PUBLIC_KEY=" + pk
            elif ln.startswith("LANGFUSE_INIT_PROJECT_SECRET_KEY="):
                ln = "LANGFUSE_INIT_PROJECT_SECRET_KEY=" + sk
            out.append(ln)
        with open(LANGFUSE_ENV_SRC, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
    except OSError:
        pass
    return pk, sk


def _sync_lf_user_pwd(pw):
    """把 langfuse.env 的 LANGFUSE_INIT_USER_PASSWORD 对齐到 conf 的 SSO 口令。

    Langfuse 的 INIT_* 仅在首次启动建库时生效；对已初始化的环境，本函数只让
    文件与 conf 保持一致，不改动既有用户口令（轮换需用 langfuse cli）。
    """
    try:
        lines = open(LANGFUSE_ENV_SRC, encoding="utf-8").read().splitlines()
    except OSError:
        return
    out = []
    changed = False
    for ln in lines:
        if ln.startswith("LANGFUSE_INIT_USER_PASSWORD="):
            new = "LANGFUSE_INIT_USER_PASSWORD=" + pw
            if new != ln:
                ln = new
                changed = True
        out.append(ln)
    if changed:
        try:
            with open(LANGFUSE_ENV_SRC, "w", encoding="utf-8") as f:
                f.write(os.linesep.join(out) + os.linesep)
        except OSError:
            pass


def build_conf(nodes):
    sec = load_secrets()
    data_ip = next((n["ip"] for n in nodes if n["role"] == "data"), nodes[0]["ip"])
    # v3.8：多沙箱节点——sandbox_url 逗号拼接全部沙箱节点（编排器轮询；单沙箱形态行为不变）
    _sbx_ips = [n["ip"] for n in nodes if n["role"] == "sandbox"] or [nodes[0]["ip"]]
    sandbox_ip = _sbx_ips[0]
    sandbox_urls = ",".join("http://%s:8100/run" % ip for ip in _sbx_ips)
    obs_ip = next((n["ip"] for n in nodes if n["role"] == "obs"), nodes[0]["ip"])
    orch_ip = next((n["ip"] for n in nodes if n["role"] == "orch"), nodes[0]["ip"])
    p = st_params()
    pk, sk = _resolve_lf_keys(p.get("lf_pk"), p.get("lf_sk"))
    # conf 的 sso_password 与 langfuse.env 的 INIT_USER_PASSWORD 同源
    sso_pw = sec.get("lf_sso_pwd") or gen_password(20)
    _sync_lf_user_pwd(sso_pw)
    # v3.8：internal_token + LLM 上游参数传导（litellm config 渲染 / orchestrator env 检查）
    tok = sec.get("internal_token") or gen_password(48)
    llm_base = (p.get("llm_base") or "http://192.0.2.201:8011").rstrip("/")
    llm_model = p.get("llm_model") or "your-model-name"
    llm_key = p.get("llm_key") or "sk-anything"
    # 镜像源 registry：默认本集群自身（orch 节点）；跨环境测试场景填目标环境 registry 地址与凭据
    src_host = p.get("reg_host") or (orch_ip + ":5000")
    src_user = p.get("reg_user") or "agentstack"
    src_pass = p.get("reg_password") or sec["registry_pwd"]
    return """[registry]
REGISTRY_USER = agentstack
REGISTRY_PASSWORD = {reg}

[tracing]
REGISTRY_HOST = {srchost}
REGISTRY_USER = {srcuser}
REGISTRY_PASSWORD = {srcpass}

[gateway]
PG_PASSWORD = {pg}
DATA_HOST = {data}
LITELLM_DB_HOST = {data}
LITELLM_MASTER_KEY = {mk}
LLM_UPSTREAM_BASE = {llmb}
LLM_UPSTREAM_MODEL = {llmm}
LLM_UPSTREAM_KEY = {llmk}

[sandbox]
REGISTRY_HOST = {srchost}
REGISTRY_USER = {srcuser}
REGISTRY_PASSWORD = {srcpass}

[observability]
REGISTRY_HOST = {srchost}
REGISTRY_USER = {srcuser}
REGISTRY_PASSWORD = {srcpass}

[datastore]
REGISTRY_HOST = {srchost}
REGISTRY_USER = {srcuser}
REGISTRY_PASSWORD = {srcpass}
PG_PASSWORD = {pg}
PG_RO_PASSWORD = {ropg}

# v4.35：mcp-fs 组件的 ctx.q 只读同名段（engine.runner: conf.get(组件名)），
# 只读口令放 [datastore] 它看不到 → 全新安装时 mcp-fs 的 pg-env 步骤报
# "未找到 agent_ro 口令"（全新环境实测）。此处按组件段再落一份，与 [datastore] 同值。
[mcp-fs]
PG_RO_USER = agent_ro
PG_RO_PASSWORD = {ropg}

[knowledge]
KB_PG_DSN = postgresql://agent:{pg}@{data}:5432/kbdb
KB_EMBED_URL = http://127.0.0.1:8081
doc_formats = md,txt,pdf,docx,pptx
chunk_size = 500
chunk_overlap = 64
topk = 5
min_score = 0.35

[orchestrator]
openai_api_base = http://localhost:4000/v1
openai_api_key = {mk}
model_name = agent-main
pg_dsn = postgresql://agent:{pg}@{data}:5432/agentdb_main
redis_url = redis://{data}:6379/0
sandbox_url = {sandbox_urls}
max_tool_rounds = 12   # v3.8: 工具执行最大轮次（系统配置页可改，重启编排器生效）
langfuse_public_key = {pk}
langfuse_secret_key = {sk}
langfuse_host = http://{obs}:13000
skill_pg_dsn = host={data} port=5432 dbname=agentdb user=agent password={pg}
internal_token = {tok}

[langfuse]
origin = http://{obs}:13000
sso_email = admin@agentstack.local
sso_password = {lfpw}
""".format(reg=sec["registry_pwd"], pg=sec["pg_pwd"], mk=sec["litellm_master_key"],
           data=data_ip, sbx=sandbox_ip, obs=obs_ip, orch=orch_ip, sandbox_urls=sandbox_urls,
           srchost=src_host, srcuser=src_user, srcpass=src_pass,
           pk=pk, sk=sk, tok=tok, llmb=llm_base, llmm=llm_model, llmk=llm_key,
           ropg=sec.get("pg_ro_pwd") or gen_password(20), lfpw=sso_pw)


_ST = {}


def st_params():
    return _ST.get("params") or load_state().get("params") or {}


# ---------------- 引擎执行 ----------------

def _engine_env():
    env = dict(os.environ)
    if os.path.isdir(VENDOR):
        env["PYTHONPATH"] = VENDOR + ":" + env.get("PYTHONPATH", "")
    return env


def run_engine(args, timeout=180):
    """同步跑 deployctl（plan 等）。返回 (rc, out)"""
    try:
        p = subprocess.run([PY, "-m", "engine.cli"] + args, cwd=AGENTSTACK,
                           capture_output=True, text=True, timeout=timeout, env=_engine_env())
        return p.returncode, (p.stdout or "") + (("\n[stderr] " + p.stderr) if (p.stderr or "").strip() else "")
    except subprocess.TimeoutExpired:
        return 124, "[timeout] deployctl 超时"
    except OSError as e:
        return -1, "[oserror] %s" % e


def place_engine():
    """从 release/code/engine.tar.gz 安置引擎到 /opt/agentstack（幂等覆盖）。返回 (ok, msg)"""
    if not os.path.exists(ENGINE_TAR):
        return False, "缺少 %s（部署载荷需含引擎包）" % ENGINE_TAR
    os.makedirs(AGENTSTACK, exist_ok=True)
    rc, out = node_run("127.0.0.1",
                       "tar xzf '%s' -C '%s' && ls %s/engine/cli.py %s/contracts >/dev/null && echo PLACED"
                       % (ENGINE_TAR, AGENTSTACK, AGENTSTACK, AGENTSTACK), timeout=120)
    return ("PLACED" in out), out[-300:]


def start_install(inv_path):
    """后台线程跑 deployctl install --yes（向导自身在独立 cgroup，无需二次分离）"""
    with _JOB_LOCK:
        if _JOB["status"] == "running":
            return None, "已有部署任务在运行"
        jid = time.strftime("wiz-%Y%m%d-%H%M%S")
        log_path = os.path.join(LOG_DIR, jid + ".log")
        _JOB.update(status="running", rc=None, started=time.time(), ended=0,
                    log=log_path, kind="install")
    os.makedirs(LOG_DIR, exist_ok=True)
    f = open(log_path, "ab")
    f.write(("==== %s deployctl install @ %s ====\n" % (time.strftime("%F %T"), inv_path)).encode())
    f.flush()

    def _run():
        # 流式：引擎输出实时写入日志文件（SSE 依赖该文件做增量推送）
        rc = -1
        try:
            p = subprocess.Popen([PY, "-u", "-m", "engine.cli", "--inventory", inv_path, "install", "--yes"],
                                 cwd=AGENTSTACK, stdout=f, stderr=subprocess.STDOUT, env=_engine_env())
            rc = p.wait()
        except OSError as e:
            f.write(("[oserror] %s\n" % e).encode())
        # v3.4 部署后自检（T1.3）：orchestrator key 试调 litellm /v1/models，
        # 401/失败=virtual key 未入库或迁移未执行，install 虽 rc=0 也要暴露
        sc = None
        if rc == 0:
            sc = _key_selfcheck()
            f.write(("\n==== key 自检: %s (%s) ====\n" % ("PASS" if sc["ok"] else "FAIL", sc["detail"])).encode())
        with _JOB_LOCK:
            _JOB.update(status="done" if rc == 0 else "failed", rc=rc, ended=time.time(),
                        selfcheck=sc)
        f.write(("\n==== install 结束 rc=%d ====\n" % rc).encode())
        f.flush()
        f.close()

    threading.Thread(target=_run, daemon=True).start()
    return {"log": log_path}, None


def _conf_langfuse_origin(default="http://127.0.0.1:13000"):
    """集中配置 [langfuse] origin 为 Langfuse 真理源（Portal 代理/SSO 同源）。

    端口自适应：新部署 13000（v3.5 起 langfuse-web 宿主端口登记），老集群仍为 3000。
    缺配置时回落到本机默认。
    """
    try:
        import configparser
        cp = configparser.ConfigParser()
        cp.read("/etc/agentstack/agentstack.conf", encoding="utf-8")
        v = (cp.get("langfuse", "origin", fallback="") or "").strip()
        return v.rstrip("/") if v else default
    except Exception:
        return default


def verify_services(nodes):
    """首装验收：探关键端口。返回 [{name, ok, detail}]"""
    # v3.5 兜底：state 无节点记录（长期运行的手工部署环境）时按本机探活，
    # 否则 nodes[0] 抛 IndexError → /api/verify 直接不可用
    if not nodes:
        nodes = [{"name": "self", "ip": "127.0.0.1", "role": "orch"},
                 {"name": "self", "ip": "127.0.0.1", "role": "obs"}]
    orch_ip = next((n["ip"] for n in nodes if n["role"] == "orch"), nodes[0]["ip"])
    obs_ip = next((n["ip"] for n in nodes if n["role"] == "obs"), orch_ip)
    lf_origin = _conf_langfuse_origin()
    checks = [("编排器 orchestrator", "http://%s:8000/docs" % orch_ip),
              ("门户 portal", "http://%s:8200/" % orch_ip),
              ("网关 LiteLLM", "http://%s:4000/health/liveliness" % orch_ip),
              ("观测 Langfuse", lf_origin + "/api/public/health")]
    out = []
    for name, url in checks:
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=6) as r:
                out.append({"name": name, "ok": r.status < 500, "detail": "HTTP %d" % r.status})
        except Exception as e:
            out.append({"name": name, "ok": False, "detail": str(e)[:80]})
    out.append(_verify_version_consistency(orch_ip))
    return out


def _verify_version_consistency(orch_ip):
    """版本一致性运维校验（v3.5，取代原 HV-TOOL-02 能力题）。

    这不是模型能力题，而是部署环境的运维自检：部署载荷版本串、Portal 接口对外版本、
    页面页脚展示版本三处必须一致 —— 任一处在发布后漏更新即为运维缺陷。
    """
    name = "版本一致性"
    ver_file = os.path.join(BASE, "VERSION")
    try:
        with open(ver_file, encoding="utf-8") as f:
            pkg_ver = f.read().strip()
    except Exception as e:
        return {"name": name, "ok": False, "detail": "读不到 release/VERSION: %s" % str(e)[:60]}
    api_ver = ""
    try:
        req = urllib.request.Request("http://%s:8200/api/version" % orch_ip, method="GET")
        with urllib.request.urlopen(req, timeout=6) as r:
            api_ver = (json.loads(r.read().decode("utf-8", "replace")).get("version") or "").strip()
    except Exception as e:
        return {"name": name, "ok": False, "detail": "Portal /api/version 不可达: %s" % str(e)[:60]}
    foot_ver = ""
    try:
        req = urllib.request.Request("http://%s:8200/" % orch_ip, method="GET")
        with urllib.request.urlopen(req, timeout=6) as r:
            html = r.read().decode("utf-8", "replace")
        # 取**最后一个**匹配：页脚在 </body> 前，而页面里可能存在历史版本号的
        # CSS/JS 注释（v3.55: 首版取第一个匹配被注释污染 → 误判不一致）。
        ms = re.findall(r"v\d+\.\d+-(?:D\d+)", html)
        foot_ver = ms[-1] if ms else ""
    except Exception:
        pass
    vers = {"部署载荷 VERSION": pkg_ver, "Portal /api/version": api_ver, "页脚展示": foot_ver or "(未解析)"}
    ok = bool(pkg_ver) and pkg_ver == api_ver and (not foot_ver or foot_ver == pkg_ver)
    return {"name": name, "ok": ok,
            "detail": ("一致 " + pkg_ver) if ok else ("不一致 " + json.dumps(vers, ensure_ascii=False))}


# ---------------- 环境判别（v3.4-T2） ----------------

def _newest_inventory():
    """最新生成的 inventory 路径（state 缺失时的兜底）"""
    inv_dir = os.path.join(AGENTSTACK, "inventory", "generated")
    try:
        cands = sorted([f for f in os.listdir(inv_dir) if f.endswith(".yaml")],
                       key=lambda f: -(os.path.getmtime(os.path.join(inv_dir, f))))
        return os.path.join(inv_dir, cands[0]) if cands else None
    except OSError:
        return None


def env_detect():
    """三信号（部署台账 / agentstack.conf / docker 容器）→ 三态：
    fresh=裸系统可全新部署；deployed=台账+配置齐备，开放两档重置；partial=残留态，只放行全量重置"""
    led_n = 0
    try:
        with open(LEDGER_PATH, encoding="utf-8") as f:
            led_n = len(json.load(f).get("components") or {})
    except Exception:
        pass
    has_conf = os.path.exists(CONF_PATH)
    rc, out = node_run("127.0.0.1", "docker ps -q 2>/dev/null | wc -l", timeout=20)
    try:
        containers = int((out or "0").strip().splitlines()[-1])
    except Exception:
        containers = 0
    if led_n == 0 and not has_conf and containers == 0:
        tier = "fresh"
    elif led_n > 0 and has_conf:
        tier = "deployed"
    else:
        tier = "partial"
    cj = {}
    try:
        with open(CLUSTER_JSON, encoding="utf-8") as f:
            cj = json.load(f)
    except Exception:
        pass
    st = load_state()
    cluster = (st.get("generated") or {}).get("cluster") or (_newest_inventory() and
             os.path.basename(_newest_inventory())[:-5]) or ""
    return {"tier": tier, "ledger_components": led_n, "has_conf": has_conf,
            "containers": containers, "cluster": cluster,
            "nodes": cj.get("nodes") or st.get("nodes") or [],
            "version": RELEASE_VERSION, "checked_at": time.strftime("%F %T")}


# ---------------- 两档重置（v3.4-T2） ----------------

_L2_CLEAN_TMPL = """set -u
docker rm -f $(docker ps -aq) >/dev/null 2>&1
docker system prune -af --volumes >/dev/null 2>&1
{root_clean}
rm -rf /etc/agentstack
for u in $(ls /etc/systemd/system 2>/dev/null | grep -E '^agent-.*\\.service$' | grep -v agent-bootstrap); do
  systemctl disable --now "$u" >/dev/null 2>&1; rm -f "/etc/systemd/system/$u"
done
systemctl daemon-reload >/dev/null 2>&1
sed -i '\\|/opt/agentstack|d' /etc/exports 2>/dev/null
exportfs -ra >/dev/null 2>&1
dpkg -l 2>/dev/null | awk '$2 ~ /^python3\\.11/ && $1 == "ii" {{print $2}}' | xargs -r apt-get remove -y >/dev/null 2>&1
echo CLEAN-DONE
"""


def _l2_node_script(local):
    """单节点 L2 物理清理：容器/镜像/卷全删 + /opt/agentstack（本机保留 release 向导自居）+ 配置/unit/exports/py311。
    保留：chrony 对时、SSH 互信、hosts（基础设施项，非部署产物）。"""
    root_clean = ("find /opt/agentstack -mindepth 1 -maxdepth 1 ! -name release -exec rm -rf {} + 2>/dev/null"
                  if local else "rm -rf /opt/agentstack")
    return _L2_CLEAN_TMPL.format(root_clean=root_clean)


def _l2_flow(f, st):
    """L2 全量重置主流程：备份 → deployctl destroy → 全节点物理清理 → 清向导状态。
    完成后 env_detect 自动回 fresh，向导可从头再部署。"""
    def w(s):
        f.write(s.encode()); f.flush()
    ts = time.strftime("%Y%m%d%H%M%S")
    bak = "/root/reset_backup_" + ts
    w("① 备份台账/配置/向导状态 → %s\n" % bak)
    rc, out = node_run("127.0.0.1",
                       "mkdir -p %s && cp -a %s %s/ 2>/dev/null; "
                       "cp -a /etc/agentstack %s/etc_agentstack 2>/dev/null; "
                       "cp -a %s %s/ 2>/dev/null; echo BAK-DONE"
                       % (bak, LEDGER_PATH, bak, bak, STATE_DIR, bak), timeout=60)
    if "BAK-DONE" not in out:
        w("[abort] 备份失败，终止 L2（不动现役环境）\n")
        return -1
    w("② deployctl destroy（组件逆序对称卸载）\n")
    inv = (st.get("generated") or {}).get("inventory") or _newest_inventory()
    if not inv:
        w("[warn] 无 inventory 可用，跳过引擎 destroy，直接物理清理\n")
        rc = 0
    else:
        p = subprocess.Popen([PY, "-u", "-m", "engine.cli", "--inventory", inv, "destroy", "--yes"],
                             cwd=AGENTSTACK, stdout=f, stderr=subprocess.STDOUT, env=_engine_env())
        rc = p.wait()
        if rc != 0:
            w("[warn] destroy rc=%d，继续物理清理\n" % rc)
    w("③ 全节点物理清理（容器/镜像/数据目录/unit/py311；保留 chrony·互信·hosts·release）\n")
    rc1, _o1 = node_run("127.0.0.1", _l2_node_script(local=True), timeout=1800)
    w("  本机: %s\n" % ("OK" if rc1 == 0 else "rc=%d" % rc1))
    bad = [] if rc1 == 0 else ["本机"]
    _l2_nodes = st.get("nodes") or (env_detect().get("nodes") or [])  # v3.8：state 丢失回退 cluster.json
    for n in _l2_nodes:
        if _is_local(n["ip"]):
            continue
        r2, _o2 = node_run(n["ip"], _l2_node_script(local=False), timeout=1800)
        w("  %s(%s): %s\n" % (n.get("name") or n["ip"], n["ip"], "OK" if r2 == 0 else "rc=%d" % r2))
        if r2 != 0:
            bad.append(n["ip"])
    w("④ 清空向导状态（wizard.json/secrets 已随备份归档）\n")
    try:
        for fn in os.listdir(STATE_DIR):
            os.remove(os.path.join(STATE_DIR, fn))
    except OSError:
        pass
    if bad:
        w("[fail] 以下节点清理失败: %s\n" % ", ".join(bad))
        return -1
    w("L2 完成：环境已回裸系统等价态（release 保留，刷新页面即见「新环境」）\n")
    return 0


def start_reset(tier, st):
    """两档重置后台任务（与 install 同机制：日志流式写文件，SSE 增量推送）"""
    with _JOB_LOCK:
        if _JOB["status"] == "running":
            return None, "已有任务在运行（部署与重置互斥）"
        jid = time.strftime("rst-%Y%m%d-%H%M%S")
        log_path = os.path.join(LOG_DIR, jid + ".log")
        _JOB.update(status="running", rc=None, started=time.time(), ended=0,
                    log=log_path, kind="reset-" + tier, selfcheck=None)
    os.makedirs(LOG_DIR, exist_ok=True)
    f = open(log_path, "ab")
    f.write(("==== %s 两档重置 %s ====\n" % (time.strftime("%F %T"),
                                             "L1 轻量（清业务数据保组件）" if tier == "l1" else "L2 全量（销毁回裸系统）")).encode())
    f.flush()

    def _run():
        rc = -1
        try:
            if tier == "l1":
                inv = (st.get("generated") or {}).get("inventory") or _newest_inventory()
                if not inv:
                    f.write("[abort] 找不到 inventory（状态缺失且无生成记录），无法执行 L1；可用 L2 全量重置\n".encode())
                else:
                    f.write(("inventory: %s\n" % inv).encode()); f.flush()
                    p = subprocess.Popen([PY, "-u", "-m", "engine.cli", "--inventory", inv,
                                          "reset", "--tier", "l1", "--yes"],
                                         cwd=AGENTSTACK, stdout=f, stderr=subprocess.STDOUT, env=_engine_env())
                    rc = p.wait()
            else:
                rc = _l2_flow(f, st)
        except Exception as e:
            f.write(("[exception] %r\n" % e).encode())
            rc = -1
        if rc == 0 and tier == "l1":
            nodes = st.get("nodes") or []
            if nodes:
                f.write("\n---- 重置后验收 ----\n".encode()); f.flush()
                for c in verify_services(nodes):
                    f.write(("%s %s (%s)\n" % ("PASS" if c["ok"] else "FAIL", c["name"], c["detail"])).encode())
                f.flush()
        with _JOB_LOCK:
            _JOB.update(status="done" if rc == 0 else "failed", rc=rc, ended=time.time())
        f.write(("\n==== 重置结束 rc=%d ====\n" % rc).encode()); f.flush(); f.close()

    threading.Thread(target=_run, daemon=True).start()
    return {"log": log_path}, None


# ---------------- 预检 ----------------

def preflight():
    items = []
    need = ["code/engine.tar.gz", "code/portal.tar.gz", "code/orchestrator-app.tar.gz",
            "code/knowledge.tar.gz", "code/sandbox.tar.gz", "code/tasks.tar.gz",
            "code/node20.tar.gz", "code/prom-compose.tar.gz", "code/chatui.tar.gz",
            "code/locust.tar.gz", "wheels/locust",
            "debs", "debs-python311", "wheels", "models-bge.tgz"]
    for rel in need:
        p = os.path.join(BASE, rel)
        ok = os.path.exists(p)
        items.append({"name": rel, "ok": ok, "detail": "在" if ok else "缺失"})
    try:
        import yaml  # noqa: F401
        items.append({"name": "python yaml 模块", "ok": True,
                      "detail": "系统自带（vendor 兜底 %s）" % ("在" if os.path.isdir(VENDOR) else "缺")})
    except ImportError:
        ok = os.path.isdir(VENDOR)
        items.append({"name": "python yaml 模块", "ok": ok,
                      "detail": "系统缺失，vendor 兜底" + ("在" if ok else "也缺失！")})
    items.append({"name": "本机 python", "ok": True,
                  "detail": "%s @ %s" % (os.path.basename(PY), socket.gethostname())})

    # ---- v3.4 防旧包：版本串 + 包内特征校验（block 项任一失败即阻断部署）----
    items.append({"name": "部署载荷版本 (VERSION)", "ok": bool(RELEASE_VERSION), "block": True,
                  "detail": RELEASE_VERSION or
                  "缺失：疑似旧版部署载荷，请重新解包完整源码与部署载荷后覆盖"})

    def _tar_has(rel, needle):
        p = os.path.join(BASE, rel)
        if not os.path.exists(p):
            return False
        try:
            r = subprocess.run(["tar", "xzOf", p], capture_output=True, timeout=300)
            return needle.encode() in r.stdout
        except Exception:
            return False

    eng_ok = _tar_has("code/engine.tar.gz", "def _pull_bash")
    items.append({"name": "特征: engine 镜像拉取模块 (pull)", "ok": eng_ok, "block": True,
                  "detail": "engine.tar.gz 抽查通过" if eng_ok else
                  "engine.tar.gz 为旧版（缺 pull 模块），禁止部署"})

    # v3.4：T2 重置能力特征（旧引擎无 reset，重置功能将静默失效）
    eng_rst = _tar_has("code/engine.tar.gz", "def reset_steps")
    items.append({"name": "特征: engine 两档重置 (reset)", "ok": eng_rst, "block": True,
                  "detail": "engine.tar.gz 抽查通过" if eng_rst else
                  "engine.tar.gz 为旧版（缺 reset 组件步），禁止部署"})

    po_ok = _tar_has("code/portal.tar.gz", "_load_topology")
    items.append({"name": "特征: portal 拓扑参数化", "ok": po_ok, "block": True,
                  "detail": "portal.tar.gz 抽查通过" if po_ok else
                  "portal.tar.gz 为旧版（硬编码拓扑），禁止部署"})
    return items


# ---------------- HTTP 服务 ----------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return {}

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE.replace("%BASE%", BASE)
                       .replace("__RELVER__", RELEASE_VERSION or "v3.4"), "text/html; charset=utf-8")
        elif self.path == "/favicon.ico":
            self._send(204, b"")
        elif self.path == "/api/state":
            st = load_state()
            with _JOB_LOCK:
                j = dict(_JOB)
            if j["status"] == "running":
                j["elapsed"] = int(time.time() - j["started"])
            self._json({"ok": True, "state": st, "job": j,
                        "secrets": load_secrets(), "preflight": preflight(),
                        "env": env_detect()})
        elif self.path == "/api/env":
            self._json({"ok": True, "env": env_detect()})
        elif self.path == "/api/scan":
            cands = []
            try:
                with open("/etc/hosts", encoding="utf-8") as f:
                    for line in f:
                        line = line.split("#", 1)[0].split()
                        if len(line) >= 2 and ":" not in line[0] and not line[0].startswith("127.") and \
                           line[1] not in ("localhost",) and not line[1].endswith(".local"):
                            cands.append({"ip": line[0], "name": line[1]})
            except OSError:
                pass
            seen, out = set(), []
            for c in cands:
                if c["ip"] not in seen:
                    seen.add(c["ip"])
                    out.append(c)
            self._json({"ok": True, "candidates": out})
        elif self.path.startswith("/api/logs/"):
            sid = self.path.rsplit("/", 1)[-1]
            self._send(200, "\n".join(log_tail(sid)), "text/plain; charset=utf-8")
        elif self.path == "/api/scale/log":
            with _JOB_LOCK:
                lp = _JOB.get("log")
            tail = ""
            if lp and os.path.exists(lp):
                try:
                    tail = subprocess.run(["tail", "-c", "6000", lp],
                                          capture_output=True, text=True).stdout
                except Exception as e:
                    tail = "log 读取失败: %s" % e
            self._json({"ok": True, "tail": tail})
        elif self.path == "/api/scale/state":
            try:
                self._json({"ok": True, **scale_state()})
            except Exception as e:
                self._json({"ok": False, "error": str(e)})
        elif self.path == "/api/stream":
            self._stream()
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        st = load_state()
        body = self._body()
        if self.path == "/api/scale/out":
            ip = (body.get("ip") or "").strip()
            name = (body.get("name") or ("agent-sbx" + ip.split(".")[-1] if ip else "")).strip()
            if not ip:
                self._json({"ok": False, "error": "缺少新节点 IP"}); return
            with _JOB_LOCK:
                busy = _JOB["status"] == "running"
            if busy:
                self._json({"ok": False, "error": "已有任务在运行"}); return
            nodes = scale_state()["nodes"]
            if any(n.get("ip") == ip for n in nodes):
                self._json({"ok": False, "error": "该 IP 已在集群中"}); return
            orch_ip = next((n["ip"] for n in nodes if n.get("role") == "orch"), None)
            obs_ip = next((n["ip"] for n in nodes if n.get("role") == "obs"), orch_ip)
            sec = load_secrets()
            rc, out = node_run(ip, "echo ok", timeout=15)
            if rc != 0:
                self._json({"ok": False, "error": "控制节点到 %s 不免密（BatchMode ssh 失败），请先建立互信" % ip}); return
            job, err = _start_scale_job("scale-out", build_scale_out_script(ip, name, orch_ip, obs_ip, sec["registry_pwd"]))
            self._json({"ok": not err, "job": job, "error": err}); return
        elif self.path == "/api/scale/in":
            ip = (body.get("ip") or "").strip()
            name = (body.get("name") or ("agent-sbx" + ip.split(".")[-1] if ip else "")).strip()
            confirm = (body.get("confirm") or "").strip()
            if not ip:
                self._json({"ok": False, "error": "缺少节点 IP"}); return
            if confirm != "yes":
                self._json({"ok": False, "error": "缩容须 confirm=yes 二次确认"}); return
            with _JOB_LOCK:
                busy = _JOB["status"] == "running"
            if busy:
                self._json({"ok": False, "error": "已有任务在运行"}); return
            st = scale_state()
            if st["endpoint_count"] <= 1:
                self._json({"ok": False, "error": "最后一个沙箱端点禁止缩容"}); return
            obs_ip = next((n["ip"] for n in st["nodes"] if n.get("role") == "obs"), None)
            job, err = _start_scale_job("scale-in", build_scale_in_script(ip, name, obs_ip))
            self._json({"ok": not err, "job": job, "error": err}); return
        elif self.path == "/api/probe":
            results = {}
            ths = []
            for n in body.get("nodes") or []:
                def _t(n=n):
                    results[n["ip"]] = probe_node(n["ip"])
                ths.append(threading.Thread(target=_t))
            [t.start() for t in ths]
            [t.join(40) for t in ths]
            st["probe"] = results
            save_state(st)
            self._json({"ok": True, "probe": results})
        elif self.path == "/api/nodes":
            st["nodes"] = body.get("nodes") or []
            save_state(st)
            self._json({"ok": True})
        elif self.path == "/api/params":
            st["params"] = {k: (body.get(k) or "").strip() for k in
                            ("cluster", "llm_base", "llm_model", "llm_key", "lf_pk", "lf_sk",
                             "reg_host", "reg_user", "reg_password")}
            save_state(st)
            self._json({"ok": True})
        elif self.path == "/api/generate":
            nodes = body.get("nodes") or []
            if not nodes:
                self._json({"ok": False, "error": "节点清单为空"}); return
            cluster = re.sub(r"[^a-zA-Z0-9_-]", "-", body.get("cluster") or "my-cluster")
            sec = load_secrets(regen=bool(body.get("regen_secrets")))
            py_ok, py_msgs = ensure_py311(nodes)
            if not py_ok:
                self._json({"ok": False, "error": "python3.11 铺设失败: " + " | ".join(py_msgs)}); return
            dist_ok, dist_msgs = distribute_release(nodes)
            if not dist_ok:
                self._json({"ok": False, "error": "release 分发失败: " + " | ".join(dist_msgs)}); return
            ok, msg = place_engine()
            if not ok:
                self._json({"ok": False, "error": "引擎安置失败: " + msg}); return
            inv_dir = os.path.join(AGENTSTACK, "inventory", "generated")
            os.makedirs(inv_dir, exist_ok=True)
            inv_path = os.path.join(inv_dir, cluster + ".yaml")
            yaml_text = build_inventory_yaml(cluster, body.get("desc"), nodes)
            with open(inv_path, "w", encoding="utf-8") as f:
                f.write(yaml_text)
            os.makedirs(os.path.dirname(CONF_PATH), exist_ok=True)
            if os.path.exists(CONF_PATH):
                import shutil
                bak = CONF_PATH + ".bak_wiz" + time.strftime("%Y%m%d%H%M%S")
                shutil.copy2(CONF_PATH, bak)
                note = "已有 conf 已备份为 " + bak
            else:
                note = "新建 conf"
            with open(CONF_PATH, "w", encoding="utf-8") as f:
                f.write(build_conf(nodes))
            # v3.3 拓扑参数化：生成 cluster.json 供 portal 等组件读取（单一真理源=inventory 装配结果）
            # v3.4 修复：orch_ip/data_ip/sandbox_ip 此前引用的是 build_* 函数局部变量，
            # 在本作用域未定义 → NameError（generate 在 conf 写完后崩溃、cluster.json/state 均不落地）
            data_ip = next((n["ip"] for n in nodes if n["role"] == "data"), nodes[0]["ip"])
            sandbox_ip = next((n["ip"] for n in nodes if n["role"] == "sandbox"), nodes[0]["ip"])
            orch_ip = next((n["ip"] for n in nodes if n["role"] == "orch"), nodes[0]["ip"])
            obs_ip_c = next((n["ip"] for n in nodes if n["role"] == "obs"), orch_ip)
            _prm = st.get("params", {})
            _llm_base = (_prm.get("llm_base") or "http://192.0.2.201:8011").rstrip("/")
            llm_host_c = _llm_base.split("//", 1)[-1]
            llm_name_c = _prm.get("llm_model") or "your-model-name"
            cluster_json = {
                "self_ip": orch_ip, "data_ip": data_ip, "sandbox_ip": sandbox_ip,
                "prom": "http://%s:9090" % obs_ip_c,
                "grafana_origin": "http://%s:3300" % obs_ip_c,
                "langfuse": "http://%s:13000" % obs_ip_c,
                "locust": "http://%s:8089" % obs_ip_c,
                "llm_name": llm_name_c, "llm_host": llm_host_c,
                "nodes": [{"name": n["name"], "ip": n["ip"], "role": n["role"]} for n in nodes]}
            with open("/etc/agentstack/cluster.json", "w", encoding="utf-8") as f:
                json.dump(cluster_json, f, ensure_ascii=False, indent=1)
            st["generated"] = {"inventory": inv_path, "cluster": cluster,
                               "yaml": yaml_text, "conf_note": note, "at": time.time()}
            st["nodes"] = nodes
            save_state(st)
            self._json({"ok": True, "inventory": inv_path, "yaml": yaml_text,
                        "conf_note": note, "secrets": sec, "py311": py_msgs, "dist": dist_msgs})
        elif self.path == "/api/plan":
            g = st.get("generated")
            if not g:
                self._json({"ok": False, "error": "请先生成配置"}); return
            rc, out = run_engine(["--inventory", g["inventory"], "plan"])
            self._json({"ok": rc == 0, "plan": out if rc == 0 else None,
                        "error": None if rc == 0 else out[-400:]})
        elif self.path == "/api/install":
            g = st.get("generated")
            if not g:
                self._json({"ok": False, "error": "请先生成配置"}); return
            res, err = start_install(g["inventory"])
            if err:
                self._json({"ok": False, "error": err}); return
            self._json({"ok": True, "log": os.path.basename(res["log"])[:-4]})
        elif self.path == "/api/verify":
            self._json({"ok": True, "checks": verify_services(st.get("nodes") or load_state()["nodes"])})
        elif self.path == "/api/reset":
            env = env_detect()
            tier = (body.get("tier") or "").lower()
            if tier not in ("l1", "l2"):
                self._json({"ok": False, "error": "tier 须为 l1 或 l2"}); return
            if env["tier"] == "fresh":
                self._json({"ok": False, "error": "当前是裸系统（fresh），无需重置"}); return
            if tier == "l1" and env["tier"] != "deployed":
                self._json({"ok": False, "error": "轻量重置仅对完整已部署环境开放；当前为残留态，请用全量重置"}); return
            if tier == "l2":
                cname = env.get("cluster") or ""
                if not cname:
                    self._json({"ok": False, "error": "无法确定集群名，无法二次确认"}); return
                if (body.get("confirm") or "").strip() != cname:
                    self._json({"ok": False, "error": "二次确认失败：请输入集群名「%s」" % cname}); return
            res, err = start_reset(tier, st)
            if err:
                self._json({"ok": False, "error": err}); return
            self._json({"ok": True, "tier": tier, "log": os.path.basename(res["log"])[:-4]})
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def _stream(self):
        """SSE：部署日志流（快照先行 + 增量 + 终态关闭）"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        pos = 0
        try:
            while True:
                with _JOB_LOCK:
                    j = dict(_JOB)
                log = j.get("log")
                if log and os.path.exists(log):
                    with open(log, "rb") as f:
                        f.seek(pos)
                        data = f.read()
                    pos += len(data)
                    if data:
                        lines = data.decode("utf-8", "replace").splitlines()
                        self.wfile.write(("data: %s\n\n" % json.dumps(
                            {"type": "log", "lines": lines}, ensure_ascii=False)).encode())
                if j["status"] != "running":
                    self.wfile.write(("data: %s\n\n" % json.dumps(
                        {"type": "end", "status": j["status"], "rc": j["rc"]}, ensure_ascii=False)).encode())
                    self.wfile.flush()
                    break
                self.wfile.flush()
                time.sleep(1)
        except (ConnectionAbortedError, BrokenPipeError, OSError):
            pass



# ---------------- v3.8：集群伸缩（scale-out / scale-in） ----------------

CJ_PATH = "/etc/agentstack/cluster.json"
CONF_PATH = "/etc/agentstack/agentstack.conf"
ENV_PATH = "/opt/agentstack/orchestrator/.env"


def scale_state():
    """集群伸缩状态：cluster.json 节点表 + conf 沙箱端点 + 各沙箱节点 bridge 健康"""
    import json as _json
    nodes = []
    try:
        nodes = _json.load(open(CJ_PATH)).get("nodes") or []
    except Exception:
        pass
    sbx_url = ""
    for ln in open(CONF_PATH, encoding="utf-8"):
        if ln.startswith("sandbox_url") and "=" in ln:
            sbx_url = ln.split("=", 1)[1].strip()
            break
    sandbox_nodes = [n for n in nodes if n.get("role") == "sandbox"]
    bridges = []
    for n in sandbox_nodes:
        ip = n.get("ip", "")
        rc, out = node_run(ip, "curl -s -o /dev/null -w '%{http_code}' --max-time 4 "
                           "-X POST http://127.0.0.1:8100/run "
                           "-H 'Content-Type: application/json' "
                           "-d '{\"code\":\"print(1)\",\"user_id\":\"scalecheck\"}'", timeout=12)
        bridges.append({"name": n.get("name"), "ip": ip, "ok": out.strip().endswith("200")})
    return {"nodes": nodes, "sandbox_url": sbx_url, "bridges": bridges,
            "endpoint_count": len([x for x in sbx_url.split(",") if x.strip()])}


def _cluster_add(name, ip, role):
    import json as _json
    d = _json.load(open(CJ_PATH))
    if not any(n.get("ip") == ip for n in d.get("nodes", [])):
        d.setdefault("nodes", []).append({"name": name, "ip": ip, "role": role})
        _json.dump(d, open(CJ_PATH, "w"), ensure_ascii=False, indent=2)


def _cluster_remove(ip):
    import json as _json
    d = _json.load(open(CJ_PATH))
    d["nodes"] = [n for n in d.get("nodes", []) if n.get("ip") != ip]
    _json.dump(d, open(CJ_PATH, "w"), ensure_ascii=False, indent=2)


def _conf_urls():
    for ln in open(CONF_PATH, encoding="utf-8"):
        if ln.startswith("sandbox_url") and "=" in ln:
            return [x.strip() for x in ln.split("=", 1)[1].split(",") if x.strip()]
    return []


def _conf_set_urls(urls):
    want = "sandbox_url = " + ",".join(urls)
    lines = open(CONF_PATH, encoding="utf-8").read().splitlines(keepends=True)
    out, done, in_orch = [], False, False
    for ln in lines:
        if ln.startswith("["):
            in_orch = (ln.strip() == "[orchestrator]")
        if in_orch and ln.strip().startswith("sandbox_url") and not done:
            out.append(want + "\n"); done = True
        else:
            out.append(ln)
    if not done:
        out.append(want + "\n")
    open(CONF_PATH, "w").writelines(out)


def _env_set_urls(urls):
    want = "SANDBOX_URL=" + ",".join(urls)
    try:
        lines = open(ENV_PATH, encoding="utf-8").read().splitlines(keepends=True)
    except OSError:
        return
    out, done = [], False
    for ln in lines:
        if ln.startswith("SANDBOX_URL=") and not done:
            out.append(want + "\n"); done = True
        else:
            out.append(ln)
    if not done:
        out.append(want + "\n")
    open(ENV_PATH, "w").writelines(out)


def _start_scale_job(kind, script):
    """伸缩任务：复用 _JOB（与部署互斥），Popen bash 执行复合脚本，日志文件供 SSE/轮询"""
    import subprocess as _sp
    with _JOB_LOCK:
        if _JOB["status"] == "running":
            return None, "已有任务在运行: %s" % _JOB.get("kind")
        jid = time.strftime("scale-%Y%m%d-%H%M%S") + "-" + kind
        log_path = os.path.join(LOG_DIR, jid + ".log")
        _JOB.update(status="running", rc=None, started=time.time(), ended=0,
                    log=log_path, kind=kind)
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(log_path, "ab") as f:
        f.write(("==== %s %s ====\n" % (time.strftime("%F %T"), kind)).encode())
    def _run():
        rc = -1
        try:
            p = _sp.Popen(["bash", "-c", script], stdout=open(log_path, "ab"),
                          stderr=_sp.STDOUT, start_new_session=True)
            rc = p.wait()
        except Exception as e:
            with open(log_path, "ab") as f:
                f.write(("!! 任务异常: %s\n" % e).encode())
        with _JOB_LOCK:
            _JOB.update(status="done" if rc == 0 else "failed", rc=rc, ended=time.time())
    threading.Thread(target=_run, daemon=True).start()
    return {"id": jid, "kind": kind}, None


def build_scale_out_script(ip, name, orch_ip, obs_ip, reg_pwd):
    """八步扩容流水线（幂等）：检查/物料/NFS/镜像/装组件/观测/注册/验收"""
    return r"""
set -e
S=@IP@; N=@NAME@; ORCH=@ORCH@; OBS=@OBS@
echo "---- [1/8] 前置检查 @IP@ ----"
ssh -o BatchMode=yes -o ConnectTimeout=8 root@$S "hostname; df -h / | tail -1; docker --version"
echo "---- [2/8] 物料分发（code/conf/wheels/debs + 引擎解包） ----"
rsync -a --delete -e "ssh -o StrictHostKeyChecking=no" /opt/agentstack/release/code/ root@$S:/opt/agentstack/release/code/
rsync -a -e "ssh -o StrictHostKeyChecking=no" /opt/agentstack/release/conf/ root@$S:/opt/agentstack/release/conf/
rsync -a -e "ssh -o StrictHostKeyChecking=no" /opt/agentstack/release/wheels/ root@$S:/opt/agentstack/release/wheels/
rsync -a -e "ssh -o StrictHostKeyChecking=no" /opt/agentstack/release/debs/ root@$S:/opt/agentstack/release/debs/
ssh root@$S "mkdir -p /opt/agentstack/inventory/generated /etc/agentstack && cd /opt/agentstack && tar xzf release/code/engine.tar.gz engine contracts && ls engine/cli.py >/dev/null"
echo "---- [3/8] NFS 数据面（挂载 @ORCH@ workspace） ----"
ssh root@$S "mkdir -p /opt/agentstack/workspace && (mountpoint -q /opt/agentstack/workspace || mount -t nfs4 -o hard,_netdev @ORCH@:/opt/agentstack/workspace /opt/agentstack/workspace) && (grep -q 'agentstack/workspace' /etc/fstab || echo '@ORCH@:/opt/agentstack/workspace /opt/agentstack/workspace nfs defaults,_netdev 0 0' >> /etc/fstab) && touch /opt/agentstack/workspace/.scale_probe && echo NFS-OK"
echo "---- [4/8] 镜像接入（insecure registry + 登录） ----"
ssh root@$S "python3 - <<'PYE'
import json, os
p='/etc/docker/daemon.json'
d=json.load(open(p)) if os.path.exists(p) else {}
ir=d.get('insecure-registries',[])
if '@ORCH@:5000' not in ir:
    ir.append('@ORCH@:5000'); d['insecure-registries']=ir
    json.dump(d, open(p,'w'), indent=1); print('daemon updated')
else:
    print('daemon ok')
PYE
(systemctl reload docker || systemctl restart docker); sleep 2"
ssh root@$S "docker login @ORCH@:5000 -u agentstack -p '@REG@' >/dev/null 2>&1 || true; docker pull @ORCH@:5000/node-exporter:v1.8.1 >/dev/null && echo PULL-OK"
echo "---- [4b/8] 沙箱镜像补种（orch registry 缺 agent-sandbox 时从 conf SANDBOX_IMAGE_SRC 拉源） ----"
STAG=$(grep -oE 'default: "agent-sandbox:[^"]+"' /opt/agentstack/contracts/sandbox.yaml 2>/dev/null | grep -oE 'py311-v[0-9]+' | head -1)
STAG=${STAG:-py311-v25}
if curl -s -u agentstack:@REG@ http://@ORCH@:5000/v2/agent-sandbox/tags/list | grep -q "\"$STAG\""; then
  echo "SANDBOX-IMG-OK $STAG"
else
  SRC=$(awk '/^\[sandbox\]/{f=1;next} /^\[/{f=0} f&&/^SANDBOX_IMAGE_SRC/{print $NF}' /etc/agentstack/agentstack.conf 2>/dev/null)
  if [ -n "$SRC" ] && [ "$SRC" != "@ORCH@:5000" ]; then
    echo "orch registry 缺 agent-sandbox:$STAG → 从 $SRC 补种"
    docker pull "$SRC/agent-sandbox:$STAG" >/dev/null 2>&1 \
      && docker tag "$SRC/agent-sandbox:$STAG" "@ORCH@:5000/agent-sandbox:$STAG" \
      && docker push "@ORCH@:5000/agent-sandbox:$STAG" >/dev/null 2>&1 \
      && echo "SANDBOX-IMG-SEEDED $STAG" \
      || echo "[warn] 沙箱镜像补种失败（[5/8] 引擎拉取会显式报错）"
  else
    echo "[warn] orch registry 缺 agent-sandbox:$STAG 且无可用 SANDBOX_IMAGE_SRC"
  fi
fi
echo "---- [5/8] 引擎安装 sandbox 组件 ----"
ssh root@$S "printf '[registry]\nREGISTRY_HOST = @ORCH@:5000\nREGISTRY_USER = agentstack\nREGISTRY_PASSWORD = @REG@\n\n[sandbox]\nREGISTRY_HOST = @ORCH@:5000\nREGISTRY_USER = agentstack\nREGISTRY_PASSWORD = @REG@\nSANDBOX_IMAGE_SRC = @ORCH@:5000\n' > /etc/agentstack/agentstack.conf && printf 'apiVersion: inventory/v1\nname: sbx-auto\nnodes:\n  - {name: @NAME@, ip: @IP@, role: worker, labels: [cpu]}\nplacements:\n  - {component: sandbox, node: @NAME@, instance: 1}\n' > /opt/agentstack/inventory/generated/sbx-@IP@.yaml && cd /opt/agentstack && python3 -m engine.cli --inventory inventory/generated/sbx-@IP@.yaml install --yes 2>&1 | tail -6"
echo "---- [6/8] 观测接入（node-exporter + cadvisor + prometheus target 热加载） ----"
ssh root@$S "docker ps --format '{{.Names}}' | grep -qx node-exporter || docker run -d --name node-exporter --restart unless-stopped --net host -v /:/host:ro,rslave @ORCH@:5000/node-exporter:v1.8.1 --path.procfs=/host/proc --path.sysfs=/host/sys"
docker save gcr.m.daocloud.io/cadvisor/cadvisor:v0.52.1 | gzip > /tmp/cadv.tar.gz && scp -o StrictHostKeyChecking=no -o BatchMode=yes /tmp/cadv.tar.gz root@$S:/tmp/cadv.tar.gz
ssh root@$S "gunzip -c /tmp/cadv.tar.gz | docker load >/dev/null 2>&1 || true; docker ps --format '{{.Names}}' | grep -qx cadvisor || docker run -d --name cadvisor --restart unless-stopped -p 8080:8080 -v /:/rootfs:ro -v /var/run:/var/run:ro -v /sys:/sys:ro -v /var/lib/docker/:/var/lib/docker:ro gcr.m.daocloud.io/cadvisor/cadvisor:v0.52.1"
ssh root@$OBS "grep -q '@IP@:9100' /opt/agentstack/prometheus/prometheus.yml || printf '  - job_name: node-@NAME@\n    static_configs: [{ targets: [\"@IP@:9100\"] }]\n' >> /opt/agentstack/prometheus/prometheus.yml; grep -q '@IP@:8080' /opt/agentstack/prometheus/prometheus.yml || printf '  - job_name: cadvisor-@NAME@\n    static_configs: [{ targets: [\"@IP@:8080\"] }]\n' >> /opt/agentstack/prometheus/prometheus.yml; docker kill -s HUP \$(docker ps -q --filter name=prometheus); echo TARGET-OK"
echo "---- [7/8] 集群注册（cluster.json + conf/.env 端点 + 编排器重启） ----"
python3 - <<'PYE'
import sys
sys.path.insert(0, "@WIZDIR@")
import wizard
wizard._cluster_add("@NAME@", "@IP@", "sandbox")
urls = wizard._conf_urls()
u = "http://@IP@:8100/run"
if u not in urls:
    urls.append(u)
wizard._conf_set_urls(urls)
wizard._env_set_urls(urls)
print("registered:", urls)
PYE
systemctl restart agent-orchestrator
systemctl restart agent-portal 2>/dev/null || true  # v3.8：Portal 节点/拓扑为启动时注入，扩缩容后必须重启
sleep 6
curl -s -o /dev/null -w 'orchestrator: %{http_code}\n' http://127.0.0.1:8000/docs
echo "---- [8/8] 验收回读 ----"
curl -s --max-time 10 -X POST http://@IP@:8100/run -H 'Content-Type: application/json' -d '{"code":"print(1)","user_id":"scalecheck"}' | grep -q 'true' && echo BRIDGE-OK
curl -s --get "http://@OBS@:9090/api/v1/query" --data-urlencode 'query=up{instance="@IP@:9100"}' | grep -q '"1"' && echo PROM-OK
echo "SCALE-OUT PASS"
""".replace("@IP@", ip).replace("@NAME@", name).replace("@ORCH@", orch_ip) \
      .replace("@OBS@", obs_ip).replace("@REG@", reg_pwd) \
      .replace("@WIZDIR@", os.path.dirname(os.path.abspath(__file__)))


def build_scale_in_script(ip, name, obs_ip):
    """缩容四护栏：端点数/池容器检查 → 卸组件 → 注册移除 → 观测与数据面清理"""
    return r"""
set -e
S=@IP@; N=@NAME@; OBS=@OBS@
echo "---- [1/4] 护栏检查 ----"
N=$(python3 -c "
import sys
sys.path.insert(0, '@WIZDIR@')
import wizard
print(len(wizard._conf_urls()))")
[ "$N" -gt 1 ] || { echo '!! 最后一个沙箱端点禁止缩容'; exit 3; }
echo "端点数 $N > 1 OK"
ssh -o BatchMode=yes root@$S "docker ps --format '{{.Names}}' | grep sandbox-u | head -5; echo pool-listed"
echo "---- [2/4] 卸载 sandbox 组件 ----"
ssh root@$S "cd /opt/agentstack && ls inventory/generated/sbx-@IP@.yaml >/dev/null 2>&1 && python3 -m engine.cli --inventory inventory/generated/sbx-@IP@.yaml destroy --yes 2>&1 | tail -4 || echo 'mini inventory 缺失，跳过引擎卸载（手工清理）'"
echo "---- [3/4] 注册移除（cluster.json + conf/.env + prometheus） ----"
python3 - <<'PYE'
import sys
sys.path.insert(0, "@WIZDIR@")
import wizard
wizard._cluster_remove("@IP@")
urls = [u for u in wizard._conf_urls() if "@IP@" not in u]
wizard._conf_set_urls(urls)
wizard._env_set_urls(urls)
print("remaining:", urls)
PYE
systemctl restart agent-orchestrator
systemctl restart agent-portal 2>/dev/null || true  # v3.8：Portal 节点/拓扑为启动时注入，扩缩容后必须重启
sleep 5
ssh root@$OBS "python3 - <<'PYE'
p = '/opt/agentstack/prometheus/prometheus.yml'
lines = open(p).read().splitlines()
out, pending = [], None
for ln in lines:
    if 'job_name' in ln:
        pending = ln; continue
    if '@IP@' in ln:
        pending = None; continue
    if pending is not None:
        out.append(pending); pending = None
    out.append(ln)
if pending is not None:
    out.append(pending)
open(p, 'w').write('\n'.join(out) + '\n')
print('target removed')
PYE
docker kill -s HUP \$(docker ps -q --filter name=prometheus)"
echo "---- [4/4] 数据面清理 ----"
ssh root@$S "(mountpoint -q /opt/agentstack/workspace && umount /opt/agentstack/workspace || true); sed -i '/agentstack\/workspace/d' /etc/fstab; echo CLEAN-OK"
echo "SCALE-IN PASS"
""".replace("@IP@", ip).replace("@NAME@", name).replace("@OBS@", obs_ip) \
      .replace("@WIZDIR@", os.path.dirname(os.path.abspath(__file__)))

# ---------------- 页面 ----------------

PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AgentStack 从 0 部署向导</title>
<style>
:root{--bg:#f5f7fa;--card:#fff;--line:#d9e2ec;--ink:#2d3748;--mut:#6b7280;--blue:#1e5aa8;--green:#2f855a;--red:#c53030;--yellow:#b7791f;--code:#f0f4f9}
*{margin:0;padding:0;box-sizing:border-box}
body{background:var(--bg);color:var(--ink);font-family:"Microsoft YaHei",system-ui,sans-serif;font-size:14px}
.topbar{display:flex;align-items:center;justify-content:space-between;padding:14px 28px;background:rgba(255,255,255,.95);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:9}
.logo{font-size:17px;font-weight:700;color:#16427d}.logo span{color:var(--mut);font-size:13px;font-weight:400;margin-left:8px}
.wrap{max-width:1060px;margin:0 auto;padding:22px 20px 30px}
.steps{display:flex;gap:8px;margin-bottom:16px;flex-wrap:wrap}
.stab{flex:1;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px;color:var(--mut);font-size:13px;display:flex;align-items:center;gap:8px;min-width:120px}
.stab .n{display:inline-block;width:22px;height:22px;border-radius:50%;border:1px solid var(--line);text-align:center;line-height:22px;font-size:12px}
.stab.on{border-color:var(--blue);color:var(--ink);background:rgba(30,90,168,.04)}
.stab.on .n{background:var(--blue);border-color:var(--blue);color:#fff}
.stab.done .n{background:var(--green);border-color:var(--green);color:#fff}
.panel{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
button{background:var(--blue);border:none;border-radius:8px;color:#fff;padding:9px 18px;font-size:14px;cursor:pointer}
button:hover{filter:brightness(1.12)}button:disabled{opacity:.45;cursor:not-allowed;filter:none}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--mut)}
button.danger{background:transparent;border:1px solid var(--red);color:var(--red)}
input,select{background:#fff;border:1px solid var(--line);border-radius:8px;color:var(--ink);padding:8px 10px;font-size:13.5px;outline:none}
input:focus,select:focus{border-color:var(--blue)}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:8px 8px;border-bottom:1px solid var(--line)}
th{color:var(--mut);font-weight:600;font-size:12px}
.badge{display:inline-block;padding:3px 12px;border-radius:14px;font-size:12.5px;border:1px solid var(--line);color:var(--mut)}
.badge.ok{color:var(--green);border-color:rgba(47,133,90,.45);background:rgba(47,133,90,.07)}
.badge.bad{color:var(--red);border-color:rgba(197,48,48,.4);background:rgba(197,48,48,.06)}
.badge.run{color:var(--blue);border-color:rgba(30,90,168,.45);background:rgba(30,90,168,.07)}
pre{background:var(--code);border:1px solid var(--line);border-radius:8px;padding:12px;font-family:Consolas,monospace;font-size:12.5px;line-height:1.6;white-space:pre-wrap;word-break:break-all;max-height:340px;overflow:auto}
.note{font-size:12.5px;color:var(--mut);margin-top:8px;line-height:1.7}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.mut{color:var(--mut)}
footer{color:var(--mut);font-size:12px;text-align:center;padding:26px 0 34px}
details{margin-top:10px}summary{cursor:pointer;font-size:13px;color:var(--mut)}
</style></head><body>
<div class="topbar"><div class="logo">AgentStack <span>从 0 部署向导 · deploy_tools（<span id="relver">__RELVER__</span>）</span></div>
<div class="row"><span id="jobbadge" class="badge">空闲</span></div></div>
<div class="wrap">
<div id="envbar"></div>
<div class="steps" id="steps"></div>
<div id="panels"></div>
</div>
<footer>AgentStackDyno __RELVER__ · 从 0 部署向导 Wizard v0.2 · 单一安装真理源：组件安装/重置全部走 deployctl 引擎</footer>
<script>
"use strict";
const BASE="%BASE%";
const $=id=>document.getElementById(id);
const esc=s=>(s||"").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
let S=null,STEP=1,ES=null,SHOW_WIZARD=false;
const STEPS=["环境预检","节点与角色","部署参数","生成配置","执行安装","验收交接"];
function drawSteps(){
  $("steps").innerHTML=STEPS.map((t,i)=>{
    const n=i+1;
    const cls="stab"+(n===STEP?" on":"")+(n<STEP?" done":"");
    return `<div class="${cls}" onclick="goto(${n})" style="cursor:pointer"><span class="n">${n<STEP?"✓":n}</span>${t}</div>`;
  }).join("");
}
function goto(n){STEP=n;drawSteps();render();}
async function api(p,body){
  const r=await fetch(p,body?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}:{});
  return r.json();
}
function render(){
  const P=$("panels");
  const env=S.env||{};
  drawEnv(env);
  if(env.tier&&env.tier!=="fresh"&&!SHOW_WIZARD){
    $("steps").style.display="none";
    P.innerHTML=pEnv(env);
    if(S.job&&S.job.status==="running"&&String(S.job.kind||"").startsWith("reset")&&!ES)startStream();
    return;
  }
  $("steps").style.display="";
  if(STEP===1)P.innerHTML=pPre();
  else if(STEP===2)P.innerHTML=pNodes();
  else if(STEP===3)P.innerHTML=pParams();
  else if(STEP===4)P.innerHTML=pGen();
  else if(STEP===5)P.innerHTML=pInstall();
  else P.innerHTML=pVerify();
  if(STEP===2)bindNodes();
  if(STEP===3)bindParams();
}
/* 环境判别横幅（v3.4-T2） */
function drawEnv(env){
  const bar=$("envbar");if(!bar)return;
  if(!env.tier){bar.innerHTML="";return;}
  if(env.tier==="fresh"){
    bar.innerHTML=`<div class="panel" style="margin-bottom:14px;border-color:rgba(47,133,90,.45);background:rgba(47,133,90,.05)">
    <span class="badge ok">新环境 · 未部署</span> <span class="mut">三信号（部署台账/配置/容器）均为空，可直接开始下方全新部署向导。</span></div>`;
  }else if(env.tier==="deployed"){
    bar.innerHTML=`<div class="panel" style="margin-bottom:14px;border-color:rgba(30,90,168,.45);background:rgba(30,90,168,.05)">
    <span class="badge run">已部署</span> <b>${esc(env.cluster||"—")}</b>
    <span class="mut">· ${esc(env.version||"")} · ${env.ledger_components||0} 组件 · ${env.containers||0} 容器（判别于 ${esc(env.checked_at||"")}）。
    部署向导已折叠，日常维护请在下方<b>环境管理</b>中执行两档重置；重复安装前必须先全量重置。</span></div>`;
  }else{
    bar.innerHTML=`<div class="panel" style="margin-bottom:14px;border-color:rgba(183,121,31,.5);background:rgba(183,121,31,.06)">
    <span class="badge bad">检测到部署残留</span> <span class="mut">台账/配置/容器信号不完整（${env.ledger_components||0} 组件 · ${env.containers||0} 容器）。
    半残环境禁止直接重装，请执行<b>全量重置</b>回裸系统后再部署。</span></div>`;
  }
}
/* 环境管理卡（v3.4-T2 两档重置） */
function pEnv(env){
  const j=S.job;const running=j.status==="running";
  const l1ok=env.tier==="deployed";
  return `<div class="panel"><b>环境管理</b> <span class="mut">集群 ${esc(env.cluster||"—")} · ${env.ledger_components||0} 组件 · ${env.containers||0} 容器</span>
  <table style="margin-top:10px"><tbody>
  <tr><td style="width:400px;padding-right:14px"><b>L1 轻量重置</b>（分钟级）
    <div class="note">清空全部业务数据：任务/对话/报告/知识库语料/Langfuse 观测数据/NFS 工作区，数据库空库重建。
    组件、镜像、配置、release 原样保留，重置后自动验收四端点。</div></td>
    <td>${l1ok?`<button onclick="doReset('l1')" ${running?"disabled":""}>执行轻量重置</button>`
      :`<span class="mut">仅完整已部署环境可用（当前为残留态）</span>`}</td></tr>
  <tr><td style="padding-right:14px"><b style="color:var(--red)">L2 全量重置</b>（销毁回裸系统）
    <div class="note">销毁全部组件并物理清理：容器/镜像/数据卷/配置/unit/python3.11 全删（保留 chrony 对时·SSH 互信·hosts 与本 release）。
    执行前自动备份台账与配置到 /root/reset_backup_&lt;时间戳&gt;/；完成后向导回到全新状态。</div></td>
    <td><div class="row"><input id="l2confirm" style="width:190px" placeholder="输入集群名 ${esc(env.cluster||"")}" ${running?"disabled":""}>
    <button class="danger" onclick="doReset('l2')" ${running?"disabled":""}>执行全量重置</button></div></td></tr>
  </tbody></table>
  <div class="row" style="margin-top:10px"><span id="rstbadge" class="badge ${running?"run":(j.status==="idle"?"":(j.rc===0?"ok":"bad"))}">${
    running?("执行中（"+(j.elapsed||0)+"s）"):j.status==="idle"?"未执行":(j.status+" rc="+j.rc)}</span>
  ${j.selfcheck?`<span class="badge ${j.selfcheck.ok?"ok":"bad"}">key 自检 ${j.selfcheck.ok?"PASS":"FAIL"}</span>`:""}</div>
  <pre id="log" style="margin-top:10px">（重置日志：执行后实时滚动）</pre>
  <div class="row" style="margin-top:10px;justify-content:space-between">
    <button class="ghost" onclick="SHOW_WIZARD=true;render()">展开部署向导（已部署环境重复安装前必须先重置）</button>
    <button class="ghost" onclick="refreshEnv()">刷新判别</button></div></div>`;
}
async function doReset(tier){
  const body={tier:tier};
  if(tier==="l2"){
    const v=($("l2confirm")||{}).value||"";
    if(!v.trim()){alert("请在输入框输入集群名以二次确认");return;}
    if(!confirm("L2 全量重置将销毁整个集群（容器/镜像/数据/配置全部删除），不可撤销。确定继续？"))return;
    body.confirm=v.trim();
  }else{
    if(!confirm("L1 轻量重置将清空全部业务数据（任务/对话/报告/语料/观测），组件保留。继续？"))return;
  }
  const r=await api("/api/reset",body);
  if(!r.ok){alert(r.error);return;}
  await refresh();render();startStream();
}
async function refreshEnv(){await refresh();render();}
/* 第1步 预检 */
function pPre(){
  const pf=S.preflight||[];
  const blocked=pf.some(i=>i.block&&!i.ok);
  return `<div class="panel"><b>部署载荷完整性（${BASE}）</b>
  <table style="margin-top:10px"><tbody>${pf.map(i=>
    `<tr><td style="width:320px">${esc(i.name)}</td><td><span class="badge ${i.ok?"ok":"bad"}">${i.ok?"就绪":"缺失"}</span></td><td class="mut">${esc(i.detail||"")}</td></tr>`).join("")}</tbody></table>
  ${blocked?`<div style="margin-top:12px;padding:12px 14px;border:1px solid #e2a1a1;background:#fdf1f1;border-radius:6px;color:#a32d2d"><b>版本校验未通过</b>：现场为旧版部署载荷，继续部署将出现总览/导航显示错误集群、组件功能缺失等问题。请重新解包 <b>完整部署载荷</b>，解包覆盖本 release 目录后重新运行 start.sh。</div>`:""}
  <div class="note">使用前提（由基础配置负责，本向导不代装）：① 各节点 /etc/hosts 互含 ② 节点1 可免密 ssh 全部节点 ③ 全部节点已装 Docker 与 python3.11（缺失将在下一步探活中标红）。<br>
  密码与密钥由向导自动生成并保存于 deploy_tools/wizard_state/secrets.json，生成配置后可查看。</div>
  <div class="row" style="margin-top:14px;justify-content:flex-end">${blocked
    ?`<button disabled style="opacity:.5;cursor:not-allowed">版本校验未通过，禁止继续</button>`
    :`<button onclick="goto(2)">下一步：节点与角色 →</button>`}</div></div>`;
}
/* 第2步 节点与角色 */
function pNodes(){
  const rows=(S.state.nodes||[]);
  return `<div class="panel">
  <div class="row"><button class="ghost" onclick="scanHosts()">从 /etc/hosts 导入候选</button>
  <button class="ghost" onclick="addRow()">添加节点</button>
  <button onclick="doProbe()">探活校验</button><span id="probest" class="mut"></span></div>
  <table style="margin-top:10px"><thead><tr><th>主机名</th><th>IP</th><th>角色</th><th>探活结果</th><th></th></tr></thead><tbody id="ntb"></tbody></table>
  <div class="note">角色套餐：${Object.entries({"orch":"编排面","data":"数据","sandbox":"沙箱","obs":"观测"}).map(([k,v])=>`<b>${v}</b>(${k})`).join(" · ")}。沙箱（sandbox）角色可分配给多个节点（水平扩展轴，编排器按请求轮询分发）；组件→节点映射由角色套餐自动展开（编排面节点承载 9 个组件）。</div>
  <div class="row" style="margin-top:14px;justify-content:space-between">
    <button class="ghost" onclick="goto(1)">← 上一步</button><button onclick="goto(3)">下一步：部署参数 →</button></div></div>`;
}
function nodeRows(){
  const tb=$("ntb");if(!tb)return;
  const rows=S.state.nodes||[];
  tb.innerHTML=rows.map((n,i)=>{
    const pr=(S.probe||{})[n.ip];
    const st=pr?(pr.ok?`<span class="badge ok">${esc(pr.hostname)} · py311 ${esc(pr.py311)} · docker ${esc(pr.docker)} · 磁盘 ${esc(pr.disk)}</span>`:`<span class="badge bad">${esc(pr.err||"失败")}</span>`):'<span class="mut">未探活</span>';
    return `<tr><td><input value="${esc(n.name)}" style="width:130px" onchange="S.state.nodes[${i}].name=this.value"></td>
    <td><input value="${esc(n.ip)}" style="width:140px" onchange="S.state.nodes[${i}].ip=this.value"></td>
    <td><select onchange="S.state.nodes[${i}].role=this.value">${Object.entries({"orch":"编排面 orch","data":"数据 data","sandbox":"沙箱 sandbox","obs":"观测 obs"}).map(([k,v])=>`<option value="${k}" ${n.role===k?"selected":""}>${v}</option>`).join("")}</select></td>
    <td>${st}</td>
    <td><button class="ghost" onclick="S.state.nodes.splice(${i},1);nodeRows()">移除</button></td></tr>`;
  }).join("")||'<tr><td colspan="5" class="mut" style="text-align:center;padding:14px">暂无节点：点"从 /etc/hosts 导入候选"或"添加节点"</td></tr>';
}
function bindNodes(){nodeRows();}
async function scanHosts(){
  const r=await api("/api/scan");
  const have=new Set((S.state.nodes||[]).map(n=>n.ip));
  (r.candidates||[]).forEach((c,i)=>{
    if(!have.has(c.ip))S.state.nodes.push({name:c.name,ip:c.ip,role:i===0?"orch":(i===1?"data":(i===2?"sandbox":"obs"))});
  });
  saveNodes();nodeRows();
}
function addRow(){S.state.nodes.push({name:"node"+(S.state.nodes.length+1),ip:"",role:"orch"});nodeRows();}
async function saveNodes(){await api("/api/nodes",{nodes:S.state.nodes});}
async function doProbe(){
  const nodes=(S.state.nodes||[]).filter(n=>n.ip&&n.name);
  if(!nodes.length){alert("请先填写节点");return;}
  $("probest").textContent="探活中…";
  const r=await api("/api/probe",{nodes:nodes});
  S.probe=r.probe;$("probest").textContent="完成";nodeRows();
}
/* 第3步 参数 */
function pParams(){
  const p=S.state.params||{},sec=S.secrets||{};
  return `<div class="panel"><b>部署参数</b>
  <table style="margin-top:10px"><tbody>
  <tr><td style="width:220px">集群名（yaml name 字段）</td><td><input id="cluster" value="${esc(p.cluster||"my-cluster")}" style="width:260px"></td></tr>
  <tr><td>推理端点 base_url</td><td><input id="llm_base" value="${esc(p.llm_base||"http://192.0.2.201:8011")}" style="width:420px"></td></tr>
  <tr><td>推理模型名</td><td><input id="llm_model" value="${esc(p.llm_model||"your-model-name")}" style="width:260px"></td></tr>
  <tr><td>推理 API Key（可空）</td><td><input id="llm_key" value="${esc(p.llm_key||"")}" style="width:420px" placeholder="本地 vLLM 一般不需要"></td></tr>
  <tr><td>Langfuse public/secret key</td><td><input id="lf_pk" value="${esc(p.lf_pk||"")}" style="width:200px" placeholder="pk-later"> <input id="lf_sk" value="${esc(p.lf_sk||"")}" style="width:200px" placeholder="sk-later"></td></tr>
  <tr><td>镜像源 registry（拉镜像用）</td><td><input id="reg_host" value="${esc(p.reg_host||"")}" style="width:220px" placeholder="默认本集群 orch 节点:5000"> <input id="reg_user" value="${esc(p.reg_user||"")}" style="width:110px" placeholder="agentstack"> <input id="reg_password" value="${esc(p.reg_password||"")}" style="width:150px" placeholder="默认自动生成"></td></tr>
  </tbody></table>
  <details><summary>自动生成的密钥（保存在 secrets.json，可查看）</summary>
    <div class="note">PG 密码：<code>${esc(sec.pg_pwd||"")}</code><br>仓库密码：<code>${esc(sec.registry_pwd||"")}</code><br>LiteLLM Master：<code>${esc(sec.litellm_master_key||"")}</code></div></details>
  <div class="row" style="margin-top:14px;justify-content:space-between">
    <button class="ghost" onclick="gatherParams();goto(2)">← 上一步</button>
    <button onclick="gatherParams();goto(4)">下一步：生成配置 →</button></div></div>`;
}
function bindParams(){}
function gatherParams(){
  const g=id=>{const e=$(id);return e?e.value:((S.state.params||{})[id]||"");};
  S.state.params={cluster:g("cluster"),llm_base:g("llm_base"),llm_model:g("llm_model"),
    llm_key:g("llm_key"),lf_pk:g("lf_pk"),lf_sk:g("lf_sk"),
    reg_host:g("reg_host"),reg_user:g("reg_user"),reg_password:g("reg_password")};
  api("/api/params",S.state.params);
}
/* 第4步 生成 */
function pGen(){
  const g=S.state.generated;
  return `<div class="panel"><div class="row"><b>生成 inventory yaml + agentstack.conf + 安置引擎</b>
  <button onclick="doGenerate()">生成（引擎与配置落位）</button><span id="genst" class="mut"></span></div>
  <div class="note">生成动作：① release/code/engine.tar.gz 解包安置到 /opt/agentstack ② inventory 写入 /opt/agentstack/inventory/generated/ ③ agentstack.conf 写入 /etc/agentstack/（已有则自动备份）。</div>
  ${g?`<div class="note">已生成：<b>${esc(g.inventory)}</b>（${esc(g.conf_note)}）</div><details open><summary>inventory 预览</summary><pre>${esc(g.yaml)}</pre></details>
  <div class="row" style="margin-top:10px"><button class="ghost" onclick="doPlan()">生成部署计划（plan 干跑）</button></div><pre id="plan" style="display:none"></pre>`:""}
  <div class="row" style="margin-top:14px;justify-content:space-between">
    <button class="ghost" onclick="goto(3)">← 上一步</button>
    <button onclick="goto(5)" ${g?"":"disabled"}>下一步：执行安装 →</button></div></div>`;
}
async function doGenerate(){
  gatherParams();
  $("genst").textContent="生成中…";
  const r=await api("/api/generate",{cluster:S.state.params.cluster,nodes:S.state.nodes,desc:""});
  if(!r.ok){alert("生成失败："+r.error);$("genst").textContent="失败";return;}
  $("genst").textContent="完成";await refresh();render();
}
async function doPlan(){
  const r=await api("/api/plan",{});
  const p=$("plan");p.style.display="block";
  p.textContent=r.ok?r.plan:"plan 失败：\n"+(r.error||"");
}
/* 第5步 安装 */
function pInstall(){
  const j=S.job;
  return `<div class="panel"><div class="row"><b>正式安装（deployctl install，13 组件按拓扑序）</b>
  <button onclick="doInstall()" ${j.status==="running"?"disabled":""}>开始安装</button>
  <span class="mut">预计 10~30 分钟（含 healthcheck 爬坡重试窗口）</span></div>
  <div class="row" style="margin-top:10px"><span id="installbadge" class="badge ${j.status==="running"?"run":(j.rc===0?"ok":"bad")}">${
    j.status==="running"?("执行中（"+(j.elapsed||0)+"s）"):j.status==="idle"?"未开始":(j.status+" rc="+j.rc)}</span>
  ${j.selfcheck?`<span class="badge ${j.selfcheck.ok?"ok":"bad"}" title="${esc(j.selfcheck.detail||"")}">key 自检 ${j.selfcheck.ok?"PASS":"FAIL"}</span>`:""}</div>
  <pre id="log" style="margin-top:10px">（安装日志：开始后实时滚动）</pre>
  <div class="row" style="margin-top:14px;justify-content:space-between">
    <button class="ghost" onclick="goto(4)">← 上一步</button>
    <button onclick="goto(6)" ${j.status==="done"&&j.rc===0?"":"disabled"}>下一步：验收交接 →</button></div></div>`;
}
async function doInstall(){
  const r=await api("/api/install",{});
  if(!r.ok){alert(r.error);return;}
  await refresh();render();startStream();
}
function startStream(){
  if(ES)ES.close();
  const log=$("log");if(log)log.textContent="";
  ES=new EventSource("/api/stream");
  ES.onmessage=ev=>{
    const m=JSON.parse(ev.data);
    if(m.type==="log"&&log)m.lines.forEach(l=>{log.textContent+=l+"\n";log.scrollTop=log.scrollHeight;});
    if(m.type==="end"){ES.close();ES=null;refresh().then(render);}
  };
}
/* 第6步 验收 */
function pVerify(){
  return `<div class="panel"><div class="row"><b>首装验收</b><button onclick="doVerify()">运行验收探测</button></div>
  <div id="vres" style="margin-top:10px"></div>
  <div class="note">全部就绪后：日常使用入口为 <b>http://节点1:8200</b>（门户：知识库/测试中心/监控/运维台）。<br>
  本向导保留在 release/deploy_tools/，可随时重启用于重建；日常卸载/重置请用门户的「部署向导」页（Day-2 运维台）。</div>
  <div class="row" style="margin-top:14px;justify-content:flex-end"><button class="ghost" onclick="goto(5)">← 上一步</button></div></div>`;
}
async function doVerify(){
  const r=await api("/api/verify",{});
  $("vres").innerHTML=(r.checks||[]).map(c=>`<div class="row" style="margin:4px 0"><span class="badge ${c.ok?"ok":"bad"}">${c.ok?"PASS":"FAIL"}</span><b style="width:200px">${esc(c.name)}</b><span class="mut">${esc(c.detail)}</span></div>`).join("");
}
/* 启动 */
async function refresh(){const r=await api("/api/state");S=r;
  const j=r.job,b=$("jobbadge");
  const k=String(j.kind||"install");const ktxt=k.startsWith("reset")?"重置中":"安装中";
  if(j.status==="running"){b.className="badge run";b.textContent=`${ktxt}（${j.elapsed||0}s）`;}
  else if(j.status==="done"&&j.rc===0){b.className="badge ok";b.textContent=k.startsWith("reset")?"重置完成":"安装完成";}
  else if(j.status==="failed"){b.className="badge bad";b.textContent=(k.startsWith("reset")?"重置失败":"安装失败")+" rc="+j.rc;}
  else{b.className="badge";b.textContent="空闲";}
  if(j.status==="running"&&(STEP===5||k.startsWith("reset"))&&!ES)startStream();
  return r;
}
(async function(){
  drawSteps();
  await refresh();
  if(!(S.state.nodes||[]).length){
    const hosts=(await api("/api/scan")).candidates||[];
    hosts.slice(0,4).forEach((c,i)=>S.state.nodes.push({name:c.name,ip:c.ip,role:["orch","data","sandbox","obs"][i]||"orch"}));
  }
  render();
})();
</script>

<details id="scalePanel" style="margin:14px 0;background:#fff;border:1px solid #d7e3f2;border-radius:8px;padding:12px 16px">
<summary style="cursor:pointer;font-weight:600;font-size:15px">集群伸缩（沙箱节点加入 / 移出）</summary>
<div id="scaleBody" style="margin-top:10px">
  <table style="width:100%;border-collapse:collapse;font-size:13px" id="scaleNodes">
    <thead><tr style="background:#f0f5fb"><th style="padding:6px;border:1px solid #e3ebf5">节点</th><th>IP</th><th>角色</th><th>bridge</th><th>操作</th></tr></thead>
    <tbody></tbody>
  </table>
  <div style="margin-top:10px;display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end">
    <label>新节点 IP <input id="soIp" size="14" placeholder="192.0.2.x"></label>
    <label>节点名 <input id="soName" size="14" placeholder="留空自动命名"></label>
    <button class="btn" onclick="scaleOut()">加入集群（八步流水线）</button>
  </div>
  <div style="margin-top:6px;color:#8a6d3b;font-size:12px">前置要求：控制节点到新节点已建立 SSH 互信（BatchMode 可达）；新节点同网段、Docker 在位。扩容完成后自动接入观测与编排器轮询。</div>
  <div style="margin-top:10px"><button class="btn" onclick="loadScale()">刷新状态</button>
  <span id="scaleJob" style="margin-left:10px;font-size:13px"></span></div>
  <pre id="scaleLog" style="background:#0f1c2e;color:#cfe3ff;padding:10px;max-height:260px;overflow:auto;font-size:12px;margin-top:8px">（任务日志）</pre>
</div>
</details>
<script>
let _scaleTimer = null;
async function loadScale(){
  try{
    const d = await (await fetch("/api/scale/state")).json();
    if(!d.ok) return;
    const tb = document.querySelector("#scaleNodes tbody");
    tb.innerHTML = "";
    const bmap = {}; (d.bridges||[]).forEach(b => bmap[b.ip] = b.ok);
    (d.nodes||[]).forEach(n => {
      const isSbx = n.role === "sandbox";
      const tr = document.createElement("tr");
      tr.innerHTML = `<td style="padding:5px;border:1px solid #e3ebf5">${n.name}</td><td style="border:1px solid #e3ebf5">${n.ip}</td>`+
        `<td style="border:1px solid #e3ebf5">${({orch:"编排",data:"数据",sandbox:"沙箱",obs:"观测"}[n.role])||n.role}</td>`+
        `<td style="border:1px solid #e3ebf5">${isSbx ? (bmap[n.ip] ? "✅ 健康" : "❌ 不通") : "—"}</td>`+
        `<td style="border:1px solid #e3ebf5">${isSbx ? `<button class="btn" onclick="scaleIn('${n.ip}','${n.name}')">移出集群</button>` : "—"}</td>`;
      tb.appendChild(tr);
    });
  }catch(e){ console.error(e); }
}
async function scaleOut(){
  const ip = document.getElementById("soIp").value.trim();
  if(!ip) return alert("填新节点 IP");
  if(!confirm("向集群加入沙箱节点 "+ip+"（八步流水线，约 3-6 分钟）？")) return;
  const r = await (await fetch("/api/scale/out", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({ip: ip, name: document.getElementById("soName").value.trim()})})).json();
  if(!r.ok) return alert("失败: "+(r.error||""));
  pollJob();
}
async function scaleIn(ip, name){
  if(!confirm("确认把 "+name+"（"+ip+"）移出集群？其池容器将销毁、任务不再分发到该节点。")) return;
  if(!confirm("再次确认：缩容不可自动撤销（可用「加入集群」重新加回）。继续？")) return;
  const r = await (await fetch("/api/scale/in", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({ip: ip, name: name, confirm: "yes"})})).json();
  if(!r.ok) return alert("失败: "+(r.error||""));
  pollJob();
}
async function pollJob(){
  if(_scaleTimer) clearInterval(_scaleTimer);
  _scaleTimer = setInterval(async () => {
    const d = await (await fetch("/api/state")).json();
    const j = d.job || {};
    document.getElementById("scaleJob").textContent =
      "任务: " + (j.kind||"-") + " · " + (j.status||"-") + (j.status==="running" ? (" · "+(j.elapsed||0)+"s") : (j.rc!==null&&j.rc!==undefined ? " · rc="+j.rc : ""));
    try{
      const lg = await (await fetch("/api/scale/log")).json();
      if(lg.ok) document.getElementById("scaleLog").textContent = lg.tail || "（空）";
    }catch(e){}
    if(j.status !== "running"){ clearInterval(_scaleTimer); _scaleTimer = null; loadScale(); }
  }, 2000);
}
loadScale();
</script>
</body></html>"""


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("从 0 部署向导: http://%s:8300/（release 根: %s）" % (socket.gethostname(), BASE))
    srv.serve_forever()


if __name__ == "__main__":
    main()
