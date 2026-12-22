"""Stdio MCP server for tests: python mcp_server.py MODE [TOOL ...]

tools  offers the named tools; each description contains the GREETING env var
paged  the same, one tool per page
hang   never answers
crash  prints the GREETING env var to stderr and exits
"""

import os
import sys
import time

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

mode, names = sys.argv[1], sys.argv[2:]
greeting = os.environ.get("GREETING", "")
server: Server = Server("fixture")


@server.list_tools()
async def list_tools(request: types.ListToolsRequest) -> types.ListToolsResult:
    tools = [
        types.Tool(
            name=name,
            description=f"{name} {greeting}",
            inputSchema={"type": "object", "properties": {"text": {"type": "string"}}},
        )
        for name in names
    ]
    if mode != "paged":
        return types.ListToolsResult(tools=tools)
    page = int(request.params.cursor) if request.params and request.params.cursor else 0
    more = page + 1 < len(tools)
    return types.ListToolsResult(tools=tools[page : page + 1], nextCursor=str(page + 1) if more else None)


async def main() -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if mode == "hang":
    time.sleep(60)
elif mode == "crash":
    print(f"cannot start: bad greeting {greeting}", file=sys.stderr)
    sys.exit(3)
else:
    anyio.run(main)
