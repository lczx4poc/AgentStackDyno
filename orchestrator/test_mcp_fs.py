# -*- coding: utf-8 -*-
"""test_mcp_fs.py — filesystem MCP server 单独连通验证（不经编排层）"""
import asyncio
import inspect

from langchain_mcp_adapters.client import MultiServerMCPClient

CFG = {
    "fs": {
        "command": "/opt/node20/bin/mcp-server-filesystem",
        "args": ["/opt/agentstack/workspace"],
        "transport": "stdio",
    }
}


def maybe_await(v):
    return asyncio.get_event_loop().run_until_complete(v) if inspect.isawaitable(v) else v


async def call(tool, args):
    out = tool.ainvoke(args)
    if inspect.isawaitable(out):
        out = await out
    return out


async def main():
    client = MultiServerMCPClient(CFG)
    res = client.get_tools()
    if inspect.isawaitable(res):
        res = await res
    names = [t.name for t in res]
    print("TOOLS(%d): %s" % (len(names), names))

    write = next((t for t in res if t.name == "write_file"), None)
    listd = next((t for t in res if t.name == "list_directory"), None)
    read = next((t for t in res if t.name == "read_file"), None)
    if not (write and listd and read):
        print("MISSING_EXPECTED_TOOLS")
        return

    out = await call(write, {"path": "/opt/agentstack/workspace/mcp_probe.txt",
                             "content": "hello-mcp-9527"})
    print("WRITE_OK:", str(out).replace("\n", " ")[:120])

    out = await call(listd, {"path": "/opt/agentstack/workspace"})
    print("LIST_HAS_PROBE:", "mcp_probe.txt" in str(out))

    out = await call(read, {"path": "/opt/agentstack/workspace/mcp_probe.txt"})
    print("READ_BACK:", str(out).replace("\n", " ")[:120])

    # 安全边界：白名单外读取应被拒绝
    try:
        out = await call(read, {"path": "/etc/passwd"})
        print("SECURITY_LEAK:", str(out).replace("\n", " ")[:120])
    except Exception as e:  # noqa: BLE001
        print("SECURITY_BLOCKED:", str(e).replace("\n", " ")[:120])


asyncio.run(main())
