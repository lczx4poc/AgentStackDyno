#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
deploy_api.py — AgentStackDyno v3.3 部署服务层（Portal ↔ deployctl 桥接）

职责：
- inventory 白名单解析（仅允许 /opt/agentstack/inventory 下的 .yaml）
- deployctl 子进程封装：plan（同步秒级）/ install·destroy（异步 job）
- job 生命周期：线程监控 + 日志文件（deploy_jobs/<id>.log）+ fcntl 互斥锁
- 台账（deploy_ledger.json）为安装状态唯一权威源；本模块不另建状态
- 状态持久化 state.json：Portal 重启后 running 任务标记 interrupted（引擎幂等可重跑）

约定（v3.3 规划定夺项）：
- Q6：--yes CLI 参数 + DEPLOY_YES=1 双保险（引擎 v3.3 小改）
- 危险操作分级确认在 /api/deploy/reset 落地；本模块 run 仍要求 confirm=yes
"""

import fcntl
import json
import os
import socket
import subprocess
import sys
import threading
import time

AGENTSTACK = "/opt/agentstack"
ENGINE_DIR = os.path.join(AGENTSTACK, "engine")       # engine 包所在（cwd 取其父目录运行 -m engine.cli）
INV_ROOT = os.path.join(AGENTSTACK, "inventory")      # inventory 白名单根目录
LEDGER = os.path.join(AGENTSTACK, "deploy_ledger.json")
JOB_DIR = os.path.join(AGENTSTACK, "portal", "deploy_jobs")
STATE_FILE = os.path.join(JOB_DIR, "state.json")
LOCK_PATH = "/tmp/agentstack-deploy.lock"
PY = sys.executable

ALLOWED_KINDS = ("install", "destroy")
RESET_LEVELS = ("L1", "L2", "L3")
RESET_KINDS = ("reset-l1", "reset-l2", "reset-l3")

# L1 容器重启白名单模式（cadvisor/node-exporter 等基础设施监控代理不重启）
L1_CONTAINER_RE = r"^(agent-|sandbox|langfuse|grafana|prometheus)"

# 全局 job 状态（内存 + state.json 持久化）
_DJ = {"id": None, "kind": None, "inventory": None, "status": "idle",
       "rc": None, "started": 0, "ended": 0, "log": None}
_DJ_LOCK = threading.Lock()


def _save_state():
    try:
        os.makedirs(JOB_DIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(_DJ, f, ensure_ascii=False)
    except OSError:
        pass


def _load_state():
    """模块加载时恢复：running 状态交由 _finalize_from_result 判定（result 在=收尾；
    runner 存活=继续 running；runner 死=interrupted）"""
    global _DJ
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        _DJ.update(st)
        if _DJ.get("status") == "running":
            _finalize_from_result()
    except (OSError, ValueError):
        pass


# ---------------- inventory 白名单 ----------------

def resolve_inventory(name):
    """仅允许 INV_ROOT 下、后缀 .yaml 的既有文件；拒绝任何路径穿越"""
    if not name or not name.endswith(".yaml"):
        return None
    rel = name.lstrip("/")
    cand = os.path.realpath(os.path.join(INV_ROOT, rel))
    root = os.path.realpath(INV_ROOT)
    if not cand.startswith(root + os.sep):
        return None
    if not os.path.isfile(cand):
        return None
    return cand


def _local_ids():
    """门户本机标识集合：主机名（长短）+ 本机所有 IP + 回环。用于判定 inventory 是否含本机。"""
    ids = set()
    try:
        hn = socket.gethostname()
        ids.add(hn)
        ids.add(hn.split(".")[0])
        for ip in socket.gethostbyname_ex(hn)[2]:
            ids.add(ip)
    except OSError:
        pass
    ids.add("127.0.0.1")
    return ids


def list_inventories():
    """扫描 inventory 白名单根目录。标签全部数据驱动：
    集群名 = yaml 顶层 name 字段（真实部署方自行命名）；
    含本机 = 节点清单（name/ip）命中门户本机主机名或 IP。"""
    try:
        import yaml as _yaml
    except ImportError:
        _yaml = None
    local = _local_ids()
    out = []
    for dirpath, _dirs, files in os.walk(INV_ROOT):
        for fn in sorted(files):
            if not fn.endswith(".yaml"):
                continue
            fp = os.path.join(dirpath, fn)
            rel = os.path.relpath(fp, INV_ROOT)
            meta = {"name": "", "description": "", "nodes": []}
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = _yaml.safe_load(f) if _yaml else None
                if isinstance(data, dict):
                    meta["name"] = str(data.get("name") or "")
                    meta["description"] = str(data.get("description") or "")
                    for n in data.get("nodes") or []:
                        if isinstance(n, dict) and n.get("name"):
                            meta["nodes"].append(
                                {"name": str(n["name"]), "ip": str(n.get("ip") or "")})
            except Exception:
                pass  # 解析失败按无元数据处理，仍列出（部署引擎会给出权威报错）
            is_local = any(n["name"] in local or (n["ip"] and n["ip"] in local)
                           for n in meta["nodes"])
            out.append({"file": rel,
                        "name": meta["name"] or os.path.splitext(fn)[0],
                        "cluster": meta["name"] or os.path.splitext(fn)[0],
                        "desc": meta["description"],
                        "nodes": [n["name"] for n in meta["nodes"]],
                        "local": is_local,
                        "mtime": int(os.path.getmtime(fp))})
    return sorted(out, key=lambda x: (0 if x["local"] else 1, x["file"]))


# ---------------- deployctl 封装 ----------------

def _deployctl(args, timeout=120):
    """同步调用 deployctl（plan/status 等秒级命令）。返回 (rc, output)"""
    try:
        p = subprocess.run([PY, "-m", "engine.cli"] + args, cwd=AGENTSTACK,
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (("\n[stderr] " + p.stderr) if p.stderr.strip() else "")
    except subprocess.TimeoutExpired:
        return -1, "[timeout] deployctl 执行超时（%ds）" % timeout
    except OSError as e:
        return -1, "[oserror] %s" % e


def get_plan(inv_file):
    """plan 干跑：纯步骤预览（非状态校验，页面必须明示）"""
    inv = resolve_inventory(inv_file)
    if not inv:
        return None, "inventory 不在白名单内或不存在: %s" % inv_file
    rc, out = _deployctl(["--inventory", inv, "plan"])
    if rc != 0:
        return None, out[-500:]
    return out, None


def get_status():
    """台账状态 + 当前 job 状态。台账为安装状态唯一权威源"""
    comps = []
    try:
        with open(LEDGER, "r", encoding="utf-8") as f:
            data = json.load(f)
        for name, info in (data.get("components") or {}).items():
            comps.append({"name": name, "node": info.get("node", "?"),
                          "version": info.get("contract_version", "?"),
                          "installed_at": info.get("installed_at", "?"),
                          "steps": ",".join(info.get("steps_done") or [])})
        comps.sort(key=lambda c: c["installed_at"])
    except (OSError, ValueError) as e:
        return {"error": "台账读取失败: %s" % e, "components": [], "job": pub_job()}
    return {"components": comps, "job": pub_job(), "ledger": LEDGER}


# ---------------- 三档重置（v3.3） ----------------

def _b64sh(ip, script):
    """远端脚本 base64 封装（避开 ssh 引号嵌套），返回 ssh argv"""
    b64 = script.encode("utf-8").hex()  # 占位，实际用 base64
    import base64
    b64 = base64.b64encode(script.encode("utf-8")).decode()
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ip,
            "echo %s | base64 -d | bash" % b64]


def _parse_inv(inv_abs):
    """解析 inventory：返回 (name, nodes[(name,ip)], placements{comp:node})"""
    import yaml
    with open(inv_abs, "r", encoding="utf-8") as f:
        inv = yaml.safe_load(f)
    nodes = [(n["name"], n["ip"]) for n in (inv.get("nodes") or [])]
    placements = {p["component"]: p["node"] for p in (inv.get("placements") or [])}
    name = inv.get("name") or os.path.basename(inv_abs)[:-5]
    return name, nodes, placements


def _node_ip(nodes, node_name):
    for n, ip in nodes:
        if n == node_name:
            return ip
    return None


def _l1_script():
    """L1 单节点脚本：重启 agent-* systemd 单元（排除 agent-portal 自身）+ 白名单容器"""
    return (
        "units=$(systemctl list-units --type=service --state=running --no-legend --no-pager "
        "| awk '{print $1}' | grep -E '^agent-' | grep -v '^agent-portal.service$' || true)\n"
        "if [ -n \"$units\" ]; then systemctl restart $units && echo \"units restarted: $units\"; "
        "else echo 'no agent-* units on this node'; fi\n"
        "cons=$(docker ps --format '{{.Names}}' 2>/dev/null | grep -E '%s' || true)\n"
        "if [ -n \"$cons\" ]; then docker restart $cons && echo \"containers restarted: $(echo $cons | tr '\\n' ' ')\"; "
        "else echo 'no matching containers on this node'; fi\n" % L1_CONTAINER_RE
    )


def _l3_wipe_checkpoint_script():
    return (
        "echo '== 清空 agentdb_main 业务表（checkpoint；当前无表则为 no-op） =='\n"
        "docker exec agent-pg psql -U agent -d agentdb_main -c \"DO \\$\\$ DECLARE r RECORD; BEGIN "
        "FOR r IN SELECT tablename FROM pg_tables WHERE schemaname='public' LOOP EXECUTE "
        "'TRUNCATE public.' || quote_ident(r.tablename) || ' CASCADE'; END LOOP; END \\$\\$;\" "
        "&& echo 'agentdb_main cleared'\n"
    )


def _l3_wipe_langfuse_script():
    return (
        "echo '== 清空 Langfuse 观测数据（观测节点 langfuse-postgres-1） =='\n"
        "docker exec langfuse-postgres-1 psql -U postgres -d postgres "
        "-c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public;' "
        "&& docker restart langfuse-langfuse-web-1 langfuse-langfuse-worker-1 "
        "&& echo 'langfuse schema dropped, web/worker restarted (自动迁移重建表)'\n"
    )


def build_reset_cmds(level, inv_abs, options=None):
    """构建三档重置的命令序列。返回 (cmds, descs, err)；cmds 元素为 (argv, cwd_or_None)"""
    options = options or {}
    name, nodes, placements = _parse_inv(inv_abs)

    def engine_cmd(op):
        return ([PY, "-m", "engine.cli", "--inventory", inv_abs, op, "--yes"], AGENTSTACK)

    if level == "L1":
        cmds, descs = [], []
        for nname, ip in nodes:
            cmds.append((_b64sh(ip, _l1_script()), None))
            descs.append("L1: %s(%s) 重启 agent-* 单元与数据/观测容器" % (nname, ip))
        return cmds, descs, None

    if level == "L2":
        # include_portal=False（默认勾选"保留门户在线"）：destroy/install 均跳过 portal 组件，
        # 门户进程全程在线，SSE 不中断；语义为验证其余组件的卸装重建（门户本身不动）。
        # include_portal=True：全量 destroy→install，门户会下线数分钟（runner 分离存活，前端自愈轮询恢复）。
        keep = not options.get("include_portal", True)
        d_argv = [PY, "-m", "engine.cli", "--inventory", inv_abs, "destroy", "--yes"]
        i_argv = [PY, "-m", "engine.cli", "--inventory", inv_abs, "install", "--yes"]
        if keep:
            d_argv += ["--exclude", "portal"]
            i_argv += ["--exclude", "portal"]
        return [(d_argv, AGENTSTACK), (i_argv, AGENTSTACK)], \
               ["L2-1: destroy（幂等卸载，数据保留%s）" % ("；跳过 portal，门户保持在线" if keep else "；含 portal，门户短暂下线"),
                "L2-2: install（幂等重建%s）" % ("；跳过 portal" if keep else "")], None

    if level == "L3":
        ds_ip = _node_ip(nodes, placements.get("datastore"))
        if not ds_ip:
            return None, None, "inventory 未放置 datastore 组件，无法定位 kbdb 所在节点"
        cmds, descs = [], []
        # 阶段一：依赖容器存活的数据清除（必须先于 destroy —— destroy 会拆掉 agent-pg/langfuse 容器）
        cmds.append((_b64sh(ds_ip,
            "if docker ps --format '{{.Names}}' | grep -qx 'agent-pg'; then "
            "docker exec agent-pg psql -U agent -d postgres "
            "-c \"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='kbdb' AND pid <> pg_backend_pid()\" "
            "-c 'DROP DATABASE IF EXISTS kbdb' && echo 'kbdb dropped'; "
            "else echo 'agent-pg container absent — skip drop (install 将重建)'; fi"), None))
        descs.append("L3-1: %s DROP DATABASE kbdb（知识库数据，先于 destroy）" % ds_ip)
        if options.get("checkpoint"):
            cmds.append((_b64sh(ds_ip, _l3_wipe_checkpoint_script()), None))
            descs.append("L3-2(勾选): 清空 agentdb_main 会话 checkpoint")
        if options.get("langfuse"):
            lf_ip = _node_ip(nodes, placements.get("tracing") or placements.get("observability"))
            if not lf_ip:
                return None, None, "inventory 未放置 tracing/observability，无法定位 Langfuse 数据库"
            cmds.append((_b64sh(lf_ip,
                "if docker ps --format '{{.Names}}' | grep -qx 'langfuse-postgres-1'; then "
                + _l3_wipe_langfuse_script() +
                "else echo 'langfuse containers absent — skip wipe (install 将重建)'; fi"), None))
            descs.append("L3-3(勾选): 清空 Langfuse 观测数据并重启 web/worker")
        # 阶段二：destroy
        cmds.append(engine_cmd("destroy"))
        descs.append("L3-4: destroy（卸载全组件，数据卷保留）")
        # 阶段三：本机清除（无容器依赖）
        cmds.append((["bash", "-c",
                      "rm -rf /opt/agentstack/knowledge/corpus/* 2>/dev/null; "
                      "echo 'corpus cleared: '$(ls /opt/agentstack/knowledge/corpus 2>/dev/null | wc -l)' files left'"], None))
        descs.append("L3-5: 清空本机 corpus 语料目录")
        cmds.append((["bash", "-c",
                      "printf '{\"components\": {}}\\n' > /opt/agentstack/deploy_ledger.json "
                      "&& echo 'ledger reset'"], None))
        descs.append("L3-6: 清空部署台账")
        # 阶段四：重建
        cmds.append(engine_cmd("install"))
        descs.append("L3-7: install（接近出厂重建）")
        return cmds, descs, None
    return None, None, "未知重置档位: %s" % level


# ---------------- 异步 job ----------------

def _result_path(jid):
    return os.path.join(JOB_DIR, jid + ".result.json")


def _finalize_from_result():
    """job 结果由分离式 runner 写入 result.json：
    - result 存在且内存仍 running → 以结果收尾（Portal 可能经历重启）
    - result 不存在但 runner 进程已死（pid 探测失败）→ interrupted
    """
    with _DJ_LOCK:
        if _DJ.get("status") != "running" or not _DJ.get("id"):
            return
        rp = _result_path(_DJ["id"])
        if os.path.exists(rp):
            try:
                with open(rp, "r", encoding="utf-8") as f:
                    res = json.load(f)
            except (OSError, ValueError):
                res = {"rc": -1}
            _DJ["rc"] = res.get("rc")
            _DJ["ended"] = res.get("ended") or time.time()
            _DJ["status"] = "done" if res.get("rc") == 0 else "failed"
            _save_state()
            return
        # runner 进程存活探测
        pidf = os.path.join(JOB_DIR, _DJ["id"] + ".pid")
        try:
            with open(pidf, "r", encoding="utf-8") as f:
                pid = int(f.read().strip())
            os.kill(pid, 0)  # 存活：不动作
        except (OSError, ValueError):
            _DJ["status"] = "interrupted"
            _DJ["ended"] = time.time()
            _save_state()


_load_state()


def pub_job():
    _finalize_from_result()
    with _DJ_LOCK:
        j = dict(_DJ)
    if j.get("started"):
        j["elapsed"] = int((j.get("ended") or time.time()) - j["started"])
    return j


def read_log_from(pos):
    """从字节偏移 pos 读日志增量。返回 (new_pos, lines)"""
    log = pub_job().get("log")
    if not log:
        return pos, []
    try:
        with open(log, "rb") as f:
            f.seek(pos)
            data = f.read()
    except OSError:
        return pos, []
    return pos + len(data), data.decode("utf-8", "replace").splitlines()


def read_log_tail(n=80):
    """全量尾部（快照用）"""
    log = pub_job().get("log")
    if not log:
        return []
    try:
        with open(log, "rb") as f:
            data = f.read()
    except OSError:
        return []
    return data.decode("utf-8", "replace").splitlines()[-n:]


def start_job(kind, inv_file, confirm="", env_name="", options=None):
    """启动部署/重置异步任务（命令序列顺序执行，任一步失败即终止）。
    返回 (job_dict, err)"""
    _finalize_from_result()  # 先对账 result 文件，避免 runner 已完成而内存仍 running 误拒新任务
    if confirm != "yes":
        return None, "缺少确认令牌（confirm 必须为 \"yes\"）"
    if kind not in ALLOWED_KINDS and kind not in RESET_KINDS:
        return None, "不支持的操作类型: %s" % kind
    inv = resolve_inventory(inv_file)
    if not inv:
        return None, "inventory 不在白名单内或不存在: %s" % inv_file
    # L3 强确认：输入的目标环境名必须与 inventory 文件名（不含扩展名）完全一致
    if kind == "reset-l3":
        expected = os.path.splitext(os.path.basename(inv))[0]
        if env_name != expected:
            return None, "L3 彻底重置须输入目标环境名确认：期望 \"%s\"，收到 \"%s\"" % (expected, env_name)
    if kind in RESET_KINDS:
        level = kind.split("-", 1)[1].upper()
        cmds, descs, err = build_reset_cmds(level, inv, options)
        if err:
            return None, err
    else:
        cmds = [([PY, "-m", "engine.cli", "--inventory", inv, kind, "--yes"], AGENTSTACK)]
        descs = ["%s @ %s" % (kind, os.path.basename(inv))]
    with _DJ_LOCK:
        if _DJ.get("status") == "running":
            return None, "已有部署任务在运行: %s（%s）" % (_DJ.get("id"), _DJ.get("kind"))
        # flock 二次保险：兜住绕过本进程的 deployctl（命令行专家通道）
        try:
            lf = open(LOCK_PATH, "w")
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return None, "互斥锁被占用：疑似另有 deployctl 正在执行（命令行通道），拒绝并发"
        os.makedirs(JOB_DIR, exist_ok=True)
        jid = time.strftime("job-%Y%m%d-%H%M%S") + "-" + kind
        log_path = os.path.join(JOB_DIR, jid + ".log")
        _DJ.update(id=jid, kind=kind, inventory=inv, status="running",
                   rc=None, started=time.time(), ended=0, log=log_path)
        _save_state()
        env = dict(os.environ, DEPLOY_YES="1", PYTHONUNBUFFERED="1")
        logf = open(log_path, "ab")
        logf.write(("==== %s %s @ %s（Web 发起，共 %d 步，分离式 runner）====\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), kind, inv, len(cmds))).encode())
        logf.flush()
        logf.close()
        try:
            # 生成分离式 runner：与门户进程解耦（L2/L3 会重启门户自身，
            # runner 以 start_new_session 存活并写 result.json，门户恢复后续读状态）
            result_path = _result_path(jid)
            pid_path = os.path.join(JOB_DIR, jid + ".pid")
            runner_path = os.path.join(JOB_DIR, jid + ".runner.py")
            with open(runner_path, "w", encoding="utf-8") as f:
                f.write("#!/usr/bin/env python3\n")
                f.write("import json, subprocess, time\n")
                f.write("LOG = %r\nRESULT = %r\nPIDF = %r\n" % (log_path, result_path, pid_path))
                f.write("open(PIDF, 'w').write(str(__import__('os').getpid()))\n")
                f.write("CMDS = %r\nDESCS = %r\n" % (cmds, descs))
                f.write("rc = 0\nlog = open(LOG, 'ab')\n")
                f.write("for i, (argv, cwd) in enumerate(CMDS, 1):\n")
                f.write("    log.write(('\\n---- [%d/%d] %s\\n' % (i, len(CMDS), DESCS[i - 1])).encode())\n")
                f.write("    log.flush()\n")
                f.write("    try:\n")
                f.write("        p = subprocess.run(argv, cwd=cwd, stdout=log, stderr=subprocess.STDOUT)\n")
                f.write("        rc_s = p.returncode\n")
                f.write("    except OSError as e:\n")
                f.write("        log.write(('!! 启动失败: %s\\n' % e).encode())\n")
                f.write("        rc_s = -1\n")
                f.write("    if rc_s != 0:\n")
                f.write("        log.write(('!! 步骤 %d 失败（rc=%d），任务终止\\n' % (i, rc_s)).encode())\n")
                f.write("        log.flush()\n")
                f.write("        rc = rc_s\n")
                f.write("        break\n")
                f.write("log.write(('\\n==== runner done rc=%d ====\\n' % rc).encode())\n")
                f.write("log.close()\n")
                f.write("json.dump({'rc': rc, 'ended': time.time()}, open(RESULT, 'w'))\n")
            # 经 systemd-run 瞬态单元启动：runner 落在独立 cgroup，
            # L2/L3 销毁门户组件时自身不被 systemd 连带击杀（setsid 逃不出 cgroup，实锤教训）
            unit = "agent-deploy-" + jid
            spawned = subprocess.run(
                ["systemd-run", "--collect", "--unit=" + unit,
                 "--setenv=DEPLOY_YES=1", "--setenv=PYTHONUNBUFFERED=1",
                 PY, runner_path],
                capture_output=True, text=True, timeout=30)
            if spawned.returncode != 0:
                raise OSError("systemd-run 失败: %s" % (spawned.stderr or spawned.stdout)[-200:])
            return {"id": jid, "kind": kind, "inventory": inv, "log": log_path,
                    "steps": descs}, None
        except OSError as e:
            fcntl.flock(lf, fcntl.LOCK_UN)
            lf.close()
            _DJ.update(status="failed", rc=-1, ended=time.time())
            _save_state()
            return None, "任务启动失败: %s" % e
