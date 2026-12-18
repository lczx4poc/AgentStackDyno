"""sandbox-runner v2（v3.7）：per-user 容器池 + 加固基线 + 空闲回收

/run 请求带 user_id 时：分配/复用专属池容器 sandbox-u{user}，
容器内 /workspace 只 bind 宿主 workspace/u_{user} 子树（物理隔离），
CapDrop ALL + no-new-privileges + 2核/2G/256 进程配额。
user_id 为空时回落共享常驻容器 sandbox-1（旧语义兼容）。
"""
import docker, os, re, time, threading, subprocess
from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI(title="sandbox-runner")
dc = docker.from_env(timeout=45)  # v3.8: docker API 必须带超时，防单次调用挂死拖垮全池

DEFAULT_CONTAINER = "sandbox-1"
IMAGE = os.environ.get("SBX_IMAGE", "agent-sandbox:py311-v25")
WS_ROOT = os.environ.get("SBX_WS_ROOT", "/opt/agentstack/workspace")
MAX_CONTAINERS = int(os.environ.get("SBX_MAX", "8"))
IDLE_RECYCLE_SEC = int(os.environ.get("SBX_IDLE", "900"))  # 15min
_USER_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
# v4.1：出口代理注入。SBX_HTTP_PROXY 非空时（bridge 进程 env 由 sandbox 组件写入），
# 用户池容器继承 HTTP_PROXY/HTTPS_PROXY/NO_PROXY，出网经 agent-egress。
_SBX_HTTP_PROXY = (os.environ.get("SBX_HTTP_PROXY") or "").strip()
_CONTAINER_ENV = {}
if _SBX_HTTP_PROXY:
    _CONTAINER_ENV = {
        "HTTP_PROXY": _SBX_HTTP_PROXY,
        "HTTPS_PROXY": _SBX_HTTP_PROXY,
        "NO_PROXY": "localhost,127.0.0.1",
    }

_pool = {}  # user -> {"c": container, "last": ts}
_lock = threading.Lock()
_name_locks = {}          # v3.8: 容器名 -> threading.Lock（同名查/建串行化）
_name_locks_guard = threading.Lock()


def _nlock(name):
    """v3.8：按容器名取创建锁——同一用户容器的查/建全程串行，
    消除并发首建撞 409 后互拆容器的竞态（20261019 loopback 64×12 归因）。"""
    with _name_locks_guard:
        lk = _name_locks.get(name)
        if lk is None:
            lk = _name_locks[name] = threading.Lock()
        return lk


class RunIn(BaseModel):
    language: str = "python"
    code: str
    user_id: str = ""


def _recycle(user, entry):
    try:
        entry["c"].remove(force=True)
    except Exception:
        pass
    _pool.pop(user, None)


def _get_pool_container(user: str):
    """取/建用户专属容器；空闲超时或上限时回收腾位。
    v3.8 加固：
    1) docker 调用全部移出 _lock（原实现锁内做 containers.run，单次挂死即全池死锁）；
    2) 按名取回已存在容器（跨重启/多请求并发下幂等），不再依赖内存池唯一性。
    v3.8 并发安全重写（20261019 loopback 64×12 撞名归因）：
    3) 同名容器的查/建全程持有 _nlock(name)，锁内双检查——兄弟任务刚建好即直接复用；
    4) 409 Conflict 一律按名取回复用，仅当同名容器确非 running 才移除重建
       ——禁止并发下 force-remove 活容器（原自愈会拆掉兄弟任务正在用的容器）。"""
    name = "sandbox-u%s" % user
    # 快路径：容器已在且运行中（多数请求走这里，不加名字锁）
    try:
        cc = dc.containers.get(name)
        cc.reload()
        if cc.status == "running":
            with _lock:
                _pool[user] = {"c": cc, "last": time.time()}
            return cc
    except docker.errors.NotFound:
        pass
    except Exception:
        pass
    with _nlock(name):
        # 锁内双检查：并发场景下可能刚被同用户兄弟任务建好
        try:
            cc = dc.containers.get(name)
            cc.reload()
            if cc.status == "running":
                with _lock:
                    _pool[user] = {"c": cc, "last": time.time()}
                return cc
            try:
                cc.remove(force=True)   # 死容器：持名锁内清理重建（安全）
            except Exception:
                pass
        except docker.errors.NotFound:
            pass
        except Exception:
            pass
        with _lock:
            _pool.pop(user, None)
            # 上限控制：仅在锁内做记账判断，回收动作放锁外
            over = [u for u in _pool if u != user]
        if len(over) >= MAX_CONTAINERS:
            try:
                oldest = min(over, key=lambda u: _pool.get(u, {}).get("last", 0))
                with _lock:
                    ent = _pool.pop(oldest, None)
                if ent:
                    try:
                        ent["c"].remove(force=True)
                    except Exception:
                        pass
            except Exception:
                pass
        sub = os.path.join(WS_ROOT, "u_%s" % user)
        try:
            os.makedirs(sub, exist_ok=True)
            os.chown(sub, 1000, 1000)  # 沙箱 uid 契约（v3.55）
        except Exception:
            pass
        last_err = None
        for _attempt in (1, 2, 3):
            try:
                c = dc.containers.run(
                    IMAGE,
                    name=name,
                    detach=True,
                    command=["sleep", "infinity"],
                    working_dir="/workspace",
                    volumes={sub: {"bind": "/workspace", "mode": "rw"}},
                    user="sandbox",
                    cap_drop=["ALL"],
                    security_opt=["no-new-privileges:true"],
                    nano_cpus=int(2e9),          # 2 核
                    mem_limit="2g",
                    pids_limit=256,
                    restart_policy={"Name": "no"},
                    labels={"agentstack.role": "sandbox-pool", "agentstack.user": user},
                    environment=_CONTAINER_ENV or None,   # v4.1: egress proxy env
                )
                with _lock:
                    _pool[user] = {"c": c, "last": time.time()}
                return c
            except docker.errors.APIError as ex:
                last_err = ex
                msg = str(ex)
                if ("Conflict" in msg) or ("in use" in msg):
                    # 撞名 = 已存在：按名取回复用；仅确认非 running 才移除
                    try:
                        cc = dc.containers.get(name)
                        cc.reload()
                        if cc.status == "running":
                            with _lock:
                                _pool[user] = {"c": cc, "last": time.time()}
                            return cc
                        try:
                            cc.remove(force=True)
                        except Exception:
                            pass
                    except docker.errors.NotFound:
                        pass
                    except Exception:
                        pass
                    time.sleep(0.5)
                    continue
                raise
        raise last_err

def _recycler():
    while True:
        time.sleep(60)
        now = time.time()
        with _lock:
            for u, e in list(_pool.items()):
                if now - e["last"] > IDLE_RECYCLE_SEC:
                    _recycle(u, e)


threading.Thread(target=_recycler, daemon=True).start()


# ================= v4.1：健康端点（/health/live · /health/ready · /health） =================
def _ch(name, ok, detail, kind="required", latency_ms=0):
    return {"name": name, "kind": kind, "ok": bool(ok),
            "latency_ms": int(latency_ms), "detail": detail}


def _health_checks():
    out = []
    # docker
    t0 = time.time()
    try:
        ok = bool(dc.ping())
        out.append(_ch("docker", ok, "PONG" if ok else "ping 失败",
                       latency_ms=int((time.time() - t0) * 1000)))
    except Exception as e:
        out.append(_ch("docker", False, "docker 不可达: %s" % str(e)[:120]))
    # 池容器数 ≤ 上限
    t0 = time.time()
    try:
        n = len(_pool)
        out.append(_ch("pool", n <= MAX_CONTAINERS, "池容器 %d/%d" % (n, MAX_CONTAINERS)))
    except Exception as e:
        out.append(_ch("pool", False, "池检查异常: %s" % str(e)[:120]))
    # workspace 挂载点存在
    t0 = time.time()
    try:
        ok = os.path.isdir(WS_ROOT)
        out.append(_ch("workspace", ok, "%s %s" % (WS_ROOT, "存在" if ok else "不存在"),
                       latency_ms=int((time.time() - t0) * 1000)))
    except Exception as e:
        out.append(_ch("workspace", False, "workspace 检查异常: %s" % str(e)[:120]))
    # optional：镜像存在性
    t0 = time.time()
    try:
        dc.images.get(IMAGE)
        out.append(_ch("image", True, IMAGE, kind="optional"))
    except Exception:
        out.append(_ch("image", False, "镜像 %s 缺失" % IMAGE, kind="optional"))
    return out


@app.get("/health/live")
def health_live():
    return {"status": "ok", "component": "sandbox", "version": "v2",
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


@app.get("/health/ready")
def health_ready():
    checks = _health_checks()
    failed = [c for c in checks if c["kind"] == "required" and not c["ok"]]
    body = {"status": "fail" if failed else "ok", "component": "sandbox", "version": "v2",
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "checks": checks}
    if failed:
        from fastapi.responses import JSONResponse
        return JSONResponse(body, status_code=503)
    return body


@app.get("/health")
def health():
    checks = _health_checks()
    failed = [c for c in checks if c["kind"] == "required" and not c["ok"]]
    status = "fail" if failed else (
        "degraded" if any(c["kind"] == "optional" and not c["ok"] for c in checks) else "ok")
    return {"status": status, "component": "sandbox", "version": "v2",
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "checks": checks}


@app.post("/run")
def run(r: RunIn):
    if r.language != "python":
        return {"ok": False, "output": "only python supported"}
    user = (r.user_id or "").strip()
    if user and _USER_RE.match(user):
        c = _get_pool_container(user)
    else:
        c = dc.containers.get(DEFAULT_CONTAINER)
    # Docker 29 read-only 模式封禁归档写入 API，改为 stdin/argv 直传代码
    # OCI 瞬态失败重试：容器初生窗口 / NFS 重建目录后 bind 句柄短暂不稳会报
    # "OCI runtime exec failed: ... chdir to cwd"——退避重试即可恢复
    exec_r = None
    for _attempt in range(3):
        try:
            exec_r = c.exec_run(
                ["python3", "-c", r.code], workdir="/workspace",
                demux=True, user="sandbox")
            break
        except docker.errors.NotFound:
            # v3.8：容器在取用与执行之间被回收/移除（极端时序）——
            # 按名重新取回再试（不得超过重试上限）
            if _attempt < 2:
                try:
                    if user and _USER_RE.match(user):
                        c = _get_pool_container(user)
                    else:
                        c = dc.containers.get(DEFAULT_CONTAINER)
                    time.sleep(0.5)
                    continue
                except Exception:
                    raise
            raise
        except docker.errors.APIError as ex:
            msg = str(ex)
            if ("OCI runtime exec failed" in msg or "chdir" in msg) and _attempt < 2:
                time.sleep(1.5 + _attempt)
                continue
            raise
    out, err = exec_r.output
    return {"ok": exec_r.exit_code == 0,
            "output": (out or b"").decode(errors="replace")[:8000],
            "error": (err or b"").decode(errors="replace")[:2000]}


def _tar_bytes(host_path, name):
    import tarfile, io
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        tf.add(host_path, arcname=name)
    return buf.getvalue()
