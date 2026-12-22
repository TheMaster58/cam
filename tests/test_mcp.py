"""MCP server configuration and tool discovery, against real local servers."""

from __future__ import annotations

import asyncio
import socket
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from cryptography.fernet import Fernet
from mcp.server.fastmcp import FastMCP
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cam.db.models import Agent, AgentTool, McpServer, McpTool
from cam.errors import McpError, NotFound, SecretError
from cam.mcp import discover_tools, resolved_server_config
from cam.secrets import DbSecretBackend

SERVER = str(Path(__file__).parent / "fixtures" / "mcp_server.py")


@pytest.fixture
async def secrets(session: AsyncSession) -> DbSecretBackend:
    backend = DbSecretBackend(Fernet.generate_key().decode())
    await backend.set(session, "TOKEN", "s3cret-token")
    return backend


async def add_server(session: AsyncSession, **kwargs: Any) -> McpServer:
    server = McpServer(**{"name": "srv", "type": "local", **kwargs})
    session.add(server)
    await session.flush()
    return server


async def stdio_server(session: AsyncSession, *args: str, **kwargs: Any) -> McpServer:
    return await add_server(session, command=sys.executable, args=[SERVER, *args], **kwargs)


async def cached_names(session: AsyncSession, server: McpServer) -> list[str]:
    rows = await session.scalars(
        select(McpTool.name).where(McpTool.server_id == server.id).order_by(McpTool.name)
    )
    return list(rows)


# --------------------------------------------------------------------------- config


async def test_local_config_has_the_sdk_shape(session: AsyncSession, secrets: DbSecretBackend) -> None:
    server = await add_server(
        session,
        command=sys.executable,
        args=["x.py", "--key=${secret:TOKEN}"],
        env={"T": "${secret:TOKEN}"},
        timeout_ms=5000,
    )
    assert await resolved_server_config(session, secrets, server) == {
        "type": "local",
        "command": sys.executable,
        "args": ["x.py", "--key=s3cret-token"],
        "env": {"T": "s3cret-token"},
        "tools": ["*"],
        "timeout": 5000,
    }


@pytest.mark.parametrize("type_", ["http", "sse"])
async def test_remote_config_has_the_sdk_shape(
    session: AsyncSession, secrets: DbSecretBackend, type_: str
) -> None:
    server = await add_server(
        session, type=type_, url="https://x/mcp", headers={"Authorization": "Bearer ${secret:TOKEN}"}
    )
    assert await resolved_server_config(session, secrets, server) == {
        "type": type_,
        "url": "https://x/mcp",
        "headers": {"Authorization": "Bearer s3cret-token"},
        "tools": ["*"],
    }


async def test_command_is_resolved_on_path(
    session: AsyncSession, secrets: DbSecretBackend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows `npx` is really `npx.cmd`, which cannot be spawned by its short name."""
    exe = tmp_path / ("mytool.cmd" if sys.platform == "win32" else "mytool")
    exe.write_text("")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    server = await add_server(session, command="mytool")
    config = await resolved_server_config(session, secrets, server)
    assert config["command"].lower() == str(exe).lower()


async def test_missing_secret_names_the_server(session: AsyncSession, secrets: DbSecretBackend) -> None:
    server = await add_server(session, command="x", env={"T": "${secret:NOPE}"})
    with pytest.raises(SecretError, match=r"'NOPE' not found \(referenced in mcp server 'srv'\)"):
        await resolved_server_config(session, secrets, server)


# --------------------------------------------------------------------------- stdio discovery


@pytest.mark.mcp
async def test_discovery_stores_tools(session: AsyncSession, secrets: DbSecretBackend) -> None:
    server = await stdio_server(session, "tools", "echo", "add", env={"GREETING": "${secret:TOKEN}"})
    result = await discover_tools(session, secrets, server.id)
    assert [t.name for t in result.tools] == ["add", "echo"]
    assert result.tools[1].description == "echo s3cret-token"  # the env secret reached the server
    assert result.tools[1].input_schema["properties"] == {"text": {"type": "string"}}
    assert result.missing_referenced == []
    assert await cached_names(session, server) == ["add", "echo"]


@pytest.mark.mcp
async def test_discovery_reads_every_page(session: AsyncSession, secrets: DbSecretBackend) -> None:
    server = await stdio_server(session, "paged", "a", "b", "c")
    assert [t.name for t in (await discover_tools(session, secrets, server.id)).tools] == ["a", "b", "c"]


@pytest.mark.mcp
async def test_rediscovery_updates_removes_and_reports_missing(
    session: AsyncSession, secrets: DbSecretBackend
) -> None:
    server = await stdio_server(session, "tools", "echo", "gone", env={"GREETING": "v1"})
    before = {t.name: t.id for t in (await discover_tools(session, secrets, server.id)).tools}
    agent = Agent(name="writer")
    session.add(agent)
    await session.flush()
    session.add_all(
        AgentTool(agent_id=agent.id, kind="mcp", mcp_server_id=server.id, tool_name=name)
        for name in ("echo", "gone", "*")
    )
    server.args = [SERVER, "tools", "echo", "new"]
    server.env = {"GREETING": "v2"}
    await session.flush()

    result = await discover_tools(session, secrets, server.id)

    assert [(t.name, t.description) for t in result.tools] == [("echo", "echo v2"), ("new", "new v2")]
    assert result.tools[0].id == before["echo"]
    assert await cached_names(session, server) == ["echo", "new"]
    assert result.missing_referenced == [("writer", "gone")]
    links = await session.scalars(select(AgentTool.tool_name).where(AgentTool.agent_id == agent.id))
    assert set(links) == {"echo", "gone", "*"}  # links are kept


# --------------------------------------------------------------------------- failures


async def test_unknown_server_is_not_found(session: AsyncSession, secrets: DbSecretBackend) -> None:
    server = await add_server(session, command="x")
    await session.delete(server)
    await session.flush()
    with pytest.raises(NotFound, match=r"MCP server .* not found"):
        await discover_tools(session, secrets, server.id)


async def test_missing_command_is_an_mcp_error(session: AsyncSession, secrets: DbSecretBackend) -> None:
    server = await add_server(session, command="no-such-command-xyz")
    with pytest.raises(McpError, match="MCP server 'srv'"):
        await discover_tools(session, secrets, server.id)


@pytest.mark.mcp
async def test_crash_reports_stderr_without_secrets_and_keeps_the_cache(
    session: AsyncSession, secrets: DbSecretBackend
) -> None:
    server = await stdio_server(session, "tools", "echo")
    await discover_tools(session, secrets, server.id)
    server.args = [SERVER, "crash"]
    server.env = {"GREETING": "${secret:TOKEN}"}
    await session.flush()
    with pytest.raises(McpError, match="MCP server 'srv'") as exc:
        await discover_tools(session, secrets, server.id)
    assert "cannot start: bad greeting ***" in str(exc.value)
    assert "s3cret-token" not in str(exc.value)
    assert await cached_names(session, server) == ["echo"]


@pytest.mark.mcp
async def test_hanging_server_times_out(session: AsyncSession, secrets: DbSecretBackend) -> None:
    server = await stdio_server(session, "hang")
    start = time.monotonic()
    with pytest.raises(McpError, match="MCP server 'srv' did not answer within 1s"):
        await discover_tools(session, secrets, server.id, timeout_s=1)
    assert time.monotonic() - start < 10


# --------------------------------------------------------------------------- http & sse


@asynccontextmanager
async def remote_server(transport: str) -> AsyncIterator[str]:
    """A FastMCP server that requires the secret as a bearer token. Yields its URL."""
    mcp = FastMCP("remote")

    @mcp.tool()
    def ping() -> str:
        """Ping."""
        return "pong"

    inner = mcp.streamable_http_app() if transport == "http" else mcp.sse_app()

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and dict(scope["headers"]).get(b"authorization") != b"Bearer s3cret-token":
            await send({"type": "http.response.start", "status": 401, "headers": []})
            await send({"type": "http.response.body", "body": b"denied"})
            return
        await inner(scope, receive, send)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    while not server.started:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}/{'mcp' if transport == 'http' else 'sse'}"
    finally:
        server.should_exit = True
        await task


@pytest.mark.mcp
@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_remote_discovery_sends_resolved_headers(
    session: AsyncSession, secrets: DbSecretBackend, transport: str
) -> None:
    async with remote_server(transport) as url:
        server = await add_server(
            session, type=transport, url=url, headers={"Authorization": "Bearer ${secret:TOKEN}"}
        )
        result = await discover_tools(session, secrets, server.id, timeout_s=10)
    assert [(t.name, t.description) for t in result.tools] == [("ping", "Ping.")]


@pytest.mark.mcp
@pytest.mark.parametrize("transport", ["http", "sse"])
async def test_remote_auth_failure_is_reported_quickly(
    session: AsyncSession, secrets: DbSecretBackend, transport: str
) -> None:
    async with remote_server(transport) as url:
        server = await add_server(session, type=transport, url=url, headers={"Authorization": "wrong"})
        with pytest.raises(McpError, match=r"MCP server 'srv'.*401"):
            await discover_tools(session, secrets, server.id, timeout_s=5)
