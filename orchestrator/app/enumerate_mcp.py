# -*- coding: utf-8 -*-
"""枚举 mcp_config.json 中全部 MCP server 的工具清单（与编排加载逻辑同构）"""
import asyncio, json, os, sys

CFG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_config.json")

async def main():
    from langchain_mcp_adapters.client import MultiServerMCPClient
    cfg = json.load(open(CFG, encoding="utf-8"))
    # v4.1：配置值支持 ${VAR} 环境变量展开（凭据一律运行期注入，不落盘明文）
    cfg = {k: {kk: (os.path.expandvars(vv) if isinstance(vv, str)
               else ([os.path.expandvars(x) if isinstance(x, str) else x for x in vv]
                     if isinstance(vv, list) else vv))
               for kk, vv in dict(v).items()} for k, v in cfg.items()}
    total = 0
    for srv, conn in cfg.items():
        conn = dict(conn)
        conn.pop("allow", None)
        tools = await MultiServerMCPClient({srv: conn}).get_tools()
        print("server [%s]：%d 个工具" % (srv, len(tools)))
        for t in tools:
            print("   mcp_%s_%s — %s" % (srv, t.name, (t.description or "").strip().split("\n")[0][:60]))
        total += len(tools)
    print("TOTAL:", total)

asyncio.run(main())
