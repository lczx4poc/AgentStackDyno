#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mcp_http_bridge.py — stdio MCP server 的 streamable-http 化桥接（v4.3 服务契约范式）

为什么要有它
------------
fs / pg / fetch / ssh 四件 MCP 都是 stdio server：官方 node 包（filesystem、postgres）、
mcp-server-fetch、以及自研 mcp-ssh 都只实现 stdio 传输。要让它们脱离编排器进程树，
有两条路——改各 server 源码，或者在其前面加一层薄代理。前者要动四个上游实现
（两个还不是我们的代码），后者只写一次。

于是本文件把「启动命令 + 参数」包成一个独立 HTTP 服务：

    浏览器/编排器 ──streamable_http──> 桥接进程 ──stdio──> 原 MCP server

对编排器而言，工具名、入参 schema、返回内容与直连 stdio 完全一致（list_tools /
call_tool 原样转发），所以迁移的验收判据是「工具清单逐字对比不变」。

职责边界
--------
* 只做传输转换 + 服务化所需的三件事：/health、注册中心自注册与心跳、上游断连重连。
* 不解析、不改写工具语义；不做鉴权（4.3 明确不做服务网格 / mTLS）。
* 上游掉线时本进程不退：/health 报 503，call_tool 返回可读错误文本，systemd 继续拉活。

用法::

    python3 mcp_http_bridge.py --name fs --port 9304 --node agent-01 \
        -- /opt/node20/bin/mcp-server-filesystem /opt/agentstack/workspace

    python3 mcp_http_bridge.py --name pg --port 9305 --node agent-01 \
        -- /opt/node20/bin/mcp-server-postgres '${PG_MCP_DSN}'

参数里的 ${VAR} 按本进程环境展开（凭据走 EnvironmentFile，不落 unit 文件）。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import socket
import sys
import threading
from contextlib import asynccontextmanager

LOG_PREFIX = "[mcp-bridge]"


def log(msg):
    print("%s %s" % (LOG_PREFIX, msg), file=sys.stderr, flush=True)


# ---------------- 上游 stdio 连接：常驻会话 + 断线重连 ----------------
class Upstream:
    """维持一条常驻 stdio 会话（ssh 这类有会话状态的 server 必须如此）。

    掉线重连用指数退避（2s→30s 封顶）。重连期间会话为 None：
    list_tools 直接报错，call_tool 返回可读错误——不让调用方看到挂起。
    """

    def __init__(self, name, params, ping_sec=15.0):
        self.name = name
        self.params = params
        self.ping_sec = ping_sec
        self.session = None
        self.tool_objects = []
        self.tools = []
        self.state = "starting"          # starting | up | down
        self.last_error = ""
        self._stop = asyncio.Event()

    async def supervisor(self):
        backoff = 2.0
        while not self._stop.is_set():
            try:
                from mcp import ClientSession
                from mcp.client.stdio import stdio_client

                async with stdio_client(self.params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        listed = await session.list_tools()
                        self.tool_objects = list(listed.tools)
                        self.tools = [t.name for t in self.tool_objects]
                        self.session = session
                        self.state = "up"
                        self.last_error = ""
                        backoff = 2.0
                        log("%s 上游就绪：%d 个工具 %s"
                            % (self.name, len(self.tools), self.tools))
                        while not self._stop.is_set():
                            try:
                                await asyncio.wait_for(self._stop.wait(), timeout=self.ping_sec)
                                break
                            except asyncio.TimeoutError:
                                await session.send_ping()
            except Exception as e:  # 上游崩/命令不存在/协议错，都走同一退避
                self.session = None
                self.tool_objects = []
                self.tools = []
                self.state = "down"
                self.last_error = "%s: %s" % (type(e).__name__, str(e)[:300])
                log("%s 上游不可用（%.0fs 后重试）：%s" % (self.name, backoff, self.last_error))
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 30.0)
            finally:
                self.session = None
                if self.state == "up":
                    self.state = "down"

    def stop(self):
        self._stop.set()

    @property
    def ready(self):
        return self.state == "up" and self.session is not None


# ---------------- 注册中心：自注册 + 心跳（DB 故障只告警，不拦服务） ----------------
def _node_of(explicit=""):
    return explicit or os.environ.get("ASD_NODE") or socket.gethostname()


def start_registry_reporter(up, service, node, endpoint, ttl=45, interval=None, enabled=True):
    if not enabled:
        return
    interval = interval or max(5, int(ttl / 3))
    sys.path.insert(0, os.environ.get("ASD_ROOT", "/opt/agentstack"))

    def _loop():
        try:
            from engine import registry as reg
        except Exception as e:
            log("注册中心模块不可用，跳过注册：%s" % e)
            return
        try:
            reg.ensure_schema()
        except Exception as e:  # 建表失败通常是 DB 未就绪；每轮注册会再试
            log("registry.ensure_schema 失败（继续尝试注册）：%s" % str(e)[:200])
        last_state = None
        while True:
            try:
                if up.ready:
                    reg.register(service, node, endpoint, "streamable_http",
                                 list(up.tools), version=os.environ.get("ASD_VERSION", ""),
                                 ttl_sec=ttl)
                    if last_state != "up":
                        log("已注册 %s@%s → %s（%d 工具）" % (service, node, endpoint, len(up.tools)))
                        last_state = "up"
                elif last_state is not None:
                    # 上游掉线时停止心跳：让 ttl 自然过期，注册中心不再把人指过来
                    log("%s 上游不健康，暂停心跳（等待 ttl 过期）" % service)
                    last_state = "down"
            except Exception as e:
                log("注册/心跳失败（不阻断服务）：%s" % str(e)[:200])
            threading.Event().wait(interval)

    threading.Thread(target=_loop, daemon=True, name="registry-reporter").start()


# ---------------- 代理服务 ----------------
def build_app(up, service, path):
    from mcp.server.lowlevel import Server
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    import mcp.types as types

    server = Server(service)

    @server.list_tools()
    async def _list_tools():
        if not up.ready:
            raise RuntimeError("%s MCP 上游未就绪：%s" % (service, up.last_error or up.state))
        return up.tool_objects

    @server.call_tool()
    async def _call_tool(tool_name, arguments):
        if not up.ready:
            # 返回 CallToolResult 而不是抛异常：模型/用户能看到可读原因，会话不崩
            return types.CallToolResult(
                isError=True,
                content=[types.TextContent(
                    type="text",
                    text="%s MCP 服务暂不可用（上游 %s）：%s"
                         % (service, up.state, up.last_error or "未就绪"))])
        return await up.session.call_tool(tool_name, arguments)

    manager = StreamableHTTPSessionManager(app=server, json_response=False)

    class _ASGI:
        async def __call__(self, scope, receive, send):
            await manager.handle_request(scope, receive, send)

    async def _health(_request):
        ok = up.ready
        body = {"ok": ok, "service": service, "upstream": up.state,
                "tools": up.tools, "error": up.last_error}
        return JSONResponse(body, status_code=200 if ok else 503)

    @asynccontextmanager
    async def lifespan(_app):
        task = asyncio.create_task(up.supervisor())
        async with manager.run():
            try:
                yield
            finally:
                up.stop()
                try:
                    await asyncio.wait_for(task, timeout=10)
                except Exception:
                    task.cancel()

    return Starlette(routes=[Route(path, endpoint=_ASGI()), Route("/health", endpoint=_health)],
                     lifespan=lifespan)


def main(argv=None):
    ap = argparse.ArgumentParser(description="stdio MCP → streamable-http 桥接（v4.3）")
    ap.add_argument("--name", required=True, help="服务名（与契约/注册中心一致，如 fs）")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--path", default="/mcp")
    ap.add_argument("--node", default="", help="注册中心节点名，缺省 ASD_NODE/hostname")
    ap.add_argument("--advertise", default="", help="对外登记地址的主机部分，缺省 127.0.0.1")
    ap.add_argument("--ttl", type=int, default=45)
    ap.add_argument("--interval", type=int, default=0, help="心跳间隔秒，缺省 ttl/3")
    ap.add_argument("--no-register", action="store_true")
    ap.add_argument("--ping-sec", type=float, default=15.0)
    ap.add_argument("--log-level", default=os.environ.get("MCP_BRIDGE_LOG", "warning"))
    ap.add_argument("command", nargs="+", help="原 stdio server 启动命令（-- 之后的全部参数）")
    a = ap.parse_args(argv)

    args = [os.path.expandvars(x) for x in a.command]
    cmd, cmd_args = args[0], args[1:]
    env = dict(os.environ)
    env.setdefault("PYTHONUNBUFFERED", "1")

    from mcp import StdioServerParameters

    params = StdioServerParameters(command=cmd, args=cmd_args, env=env)
    up = Upstream(a.name, params, ping_sec=a.ping_sec)

    host = a.advertise or "127.0.0.1"
    endpoint = "http://%s:%d%s" % (host, a.port, a.path)
    node = _node_of(a.node)
    start_registry_reporter(up, a.name, node, endpoint, ttl=a.ttl,
                            interval=a.interval or None, enabled=not a.no_register)

    app = build_app(up, a.name, a.path)
    log("启动 %s：%s:%d%s ← %s" % (a.name, a.host, a.port, a.path, " ".join(args)))

    import uvicorn
    uvicorn.run(app, host=a.host, port=a.port, log_level=a.log_level)


if __name__ == "__main__":
    main()
