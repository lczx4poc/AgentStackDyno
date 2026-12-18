"""健康探活原语（v4.1）。

被各组件 healthcheck 复用（orchestrator / sandbox / portal / gateway），避免每套组件
各写一份 curl 逻辑。设计目标见 4.1-design 文档 9.4：

* http_probe  —— 对 127.0.0.1:<port>/<path> 发一次 curl，返回 (ok, http_code)。
* tcp_probe   —— 对 host:port 做一次 TCP 连接，返回 (ok, detail)。
* 探针本身必须很快：单次网络检查自带 -m 超时，调用方再叠加整体 deadline。

约定：
* 探针不抛异常——网络不可达、超时、解析失败统一折叠成 (False, 原因)。
* 仅做「存活性」判定；组件是否「就绪」由各组件 healthcheck 按契约聚合。
* 组件侧探活是旁路能力，任何异常都不能让健康检查本身崩溃。
"""
import socket
import subprocess

# 探针单次网络超时（秒）；健康检查整体 deadline 由调用方用 time.time()+N 控制。
DEFAULT_TIMEOUT = 3


def http_probe(path, host="127.0.0.1", port=None, expect=200,
               timeout=DEFAULT_TIMEOUT):
    """对 http://{host}:{port}{path} 发 curl，返回 (ok, http_code)。

    port 为 None 时只访问 http://{host}{path}（用于 abs URL 场景，目前统一传端口）。
    返回值第二元素是 HTTP 状态码字符串（失败时为 '', 或错误摘要）。
    """
    base = f"http://{host}:{port}{path}" if port is not None else f"http://{host}{path}"
    cmd = (
        f"curl -s -m {int(timeout)} -o /dev/null -w '%{{http_code}}' {base}"
    )
    try:
        rc, out, _ = run_shell(cmd)
    except Exception as e:  # 探针自身崩溃不能拖垮健康检查
        return False, f"probe-error: {e}"
    code = (out or "").strip()[-3:]
    if code.isdigit() and int(code) == expect:
        return True, code
    return False, code or f"rc={rc}"


def tcp_probe(host, port, timeout=DEFAULT_TIMEOUT):
    """尝试建立一次 TCP 连接；成功则立刻关闭。返回 (ok, detail)。"""
    try:
        s = socket.create_connection((host, int(port)), timeout=timeout)
        s.close()
        return True, f"{host}:{port} open"
    except OSError as e:
        return False, f"{host}:{port} closed ({e})"


def run_shell(cmd, timeout=DEFAULT_TIMEOUT + 2):
    """跑一条 shell 命令，不抛异常，返回 (rc, stdout, stderr)。"""
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except Exception as e:  # noqa: BLE001
        return -1, "", str(e)


class Result:
    """一次健康检查的聚合结果，兼容各组件现有 (bool, detail) 返回风格。"""

    def __init__(self, name, kind="required"):
        self.name = name
        self.kind = kind            # required | optional
        self.ok = False
        self.latency_ms = 0
        self.detail = ""

    def set(self, ok, detail, latency_ms=0):
        self.ok = bool(ok)
        self.detail = detail
        self.latency_ms = int(latency_ms)
        return self

    def as_dict(self):
        return {
            "name": self.name,
            "kind": self.kind,
            "ok": self.ok,
            "latency_ms": self.latency_ms,
            "detail": self.detail,
        }


def aggregate(results, component="engine", version=""):
    """按 9.1 聚合规则汇总：required 失败 → fail/503；仅 optional 失败 → degraded/200。"""
    required_fail = [r for r in results if r.kind == "required" and not r.ok]
    optional_fail = [r for r in results if r.kind == "optional" and not r.ok]
    if required_fail:
        status = "fail"
    elif optional_fail:
        status = "degraded"
    else:
        status = "ok"
    return {
        "status": status,
        "component": component,
        "version": version,
        "checks": [r.as_dict() for r in results],
        "required_fail": len(required_fail),
        "optional_fail": len(optional_fail),
    }
