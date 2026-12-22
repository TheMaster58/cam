"""MCP servers: configuration for the Copilot SDK, and discovery of the tools a server offers.

Discovered tools are cached in cam_mcp_tools, so a UI can show them without contacting the server.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import IO, Any, NamedTuple

import anyio
import mcp.types as types
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db.models import Agent, AgentTool, McpServer, McpTool
from cam.errors import McpError, NotFound
from cam.secrets import SecretBackend, find_placeholders, redact, resolve_placeholders

_STDERR_LINES = 10
_CLEANUP_GRACE_S = 5


class MissingTool(NamedTuple):
    agent: str
    tool: str


@dataclass(frozen=True)
class DiscoveryResult:
    tools: list[McpTool]  # sorted by name
    missing_referenced: list[MissingTool]  # agents allowed a tool the server no longer has


async def resolved_server_config(
    session: AsyncSession, secrets: SecretBackend, server: McpServer
) -> dict[str, Any]:
    """The server's config in the shape the Copilot SDK expects, with secrets filled in."""
    config = await resolve_placeholders(
        session, secrets, _raw_config(server), where=f"mcp server '{server.name}'"
    )
    if server.type == "local":
        # Windows cannot spawn e.g. "npx" by its short name: it is really npx.cmd.
        config["command"] = shutil.which(config["command"]) or config["command"]
    config["tools"] = ["*"]
    if server.timeout_ms is not None:
        config["timeout"] = server.timeout_ms
    return dict(config)


async def discover_tools(
    session: AsyncSession, secrets: SecretBackend, server_id: uuid.UUID, timeout_s: float = 30
) -> DiscoveryResult:
    """Ask the server for its tools and replace its rows in cam_mcp_tools.

    On failure raises McpError and leaves the cached tools as they were. Works for disabled servers
    too, so a server can be tried out before it is enabled.
    """
    server = await session.get(McpServer, server_id)
    if server is None:
        raise NotFound(f"MCP server {server_id} not found")
    config = await resolved_server_config(session, secrets, server)
    secret_values = [await secrets.get(session, n) for n in find_placeholders(_raw_config(server))]

    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as stderr:
        try:
            found = await _list_tools(config, timeout_s, stderr)
        except Exception as exc:
            cause = _root_cause(exc)
            if isinstance(cause, TimeoutError):
                message = f"MCP server '{server.name}' did not answer within {timeout_s:g}s"
            else:
                message = f"MCP server '{server.name}' failed: {str(cause) or type(cause).__name__}"
            if tail := _tail(stderr):
                message += f"\nLast stderr output:\n{tail}"
            # "from None": the original error may contain secrets, e.g. in a URL.
            raise McpError(redact(message, secret_values)) from None

    tools = await _store(session, server_id, found)
    return DiscoveryResult(tools, await _missing_referenced(session, server_id, {t.name for t in tools}))


def _raw_config(server: McpServer) -> dict[str, Any]:
    if server.type == "local":
        return {"type": "local", "command": server.command, "args": server.args, "env": server.env}
    return {"type": server.type, "url": server.url, "headers": server.headers}


# --------------------------------------------------------------------------- talking to the server


async def _list_tools(config: dict[str, Any], timeout_s: float, stderr: IO[str]) -> list[types.Tool]:
    tools: list[types.Tool] = []
    # The inner limit lets the transport shut down properly; the outer one covers connecting.
    with anyio.fail_after(timeout_s + _CLEANUP_GRACE_S):
        async with _connect(config, stderr) as (read, write), ClientSession(read, write) as client:
            with anyio.fail_after(timeout_s):
                await client.initialize()
                cursor: str | None = None
                while True:
                    page = await client.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
                    tools += page.tools
                    cursor = page.nextCursor
                    if not cursor:
                        return tools


@asynccontextmanager
async def _connect(config: dict[str, Any], stderr: IO[str]) -> AsyncIterator[tuple[Any, Any]]:
    if config["type"] == "local":
        params = StdioServerParameters(command=config["command"], args=config["args"], env=config["env"])
        async with stdio_client(params, errlog=stderr) as (read, write):  # type: ignore[arg-type]
            yield read, write
    elif config["type"] == "http":
        async with (
            create_mcp_http_client(headers=config["headers"]) as http,
            streamable_http_client(config["url"], http_client=http) as (read, write, _),
        ):
            yield read, write
    else:
        async with sse_client(config["url"], headers=config["headers"]) as (read, write):
            yield read, write


def _root_cause(exc: BaseException) -> BaseException:
    """The first real error inside the exception groups that the transports raise."""
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


def _tail(stderr: IO[str]) -> str:
    stderr.seek(0)
    return "\n".join(stderr.read().strip().splitlines()[-_STDERR_LINES:])


# --------------------------------------------------------------------------- the cache


async def _store(session: AsyncSession, server_id: uuid.UUID, found: Sequence[types.Tool]) -> list[McpTool]:
    # Lock the server row, so two discoveries at once do not insert the same tool twice.
    await session.execute(select(McpServer.id).where(McpServer.id == server_id).with_for_update())
    existing = {
        t.name: t for t in await session.scalars(select(McpTool).where(McpTool.server_id == server_id))
    }
    now = datetime.now(UTC)
    stored: dict[str, McpTool] = {}
    for tool in found:
        row = existing.get(tool.name) or stored.get(tool.name)
        if row is None:
            row = McpTool(server_id=server_id, name=tool.name)
            session.add(row)
        row.description = tool.description
        row.input_schema = tool.inputSchema
        row.discovered_at = now
        stored[tool.name] = row
    for name, row in existing.items():
        if name not in stored:
            await session.delete(row)
    await session.flush()
    return [stored[name] for name in sorted(stored)]


async def _missing_referenced(
    session: AsyncSession, server_id: uuid.UUID, available: set[str]
) -> list[MissingTool]:
    rows = await session.execute(
        select(Agent.name, AgentTool.tool_name)
        .join(AgentTool, AgentTool.agent_id == Agent.id)
        .where(AgentTool.mcp_server_id == server_id, AgentTool.tool_name != "*")
        .order_by(Agent.name, AgentTool.tool_name)
    )
    return [MissingTool(agent, tool) for agent, tool in rows if tool not in available]
