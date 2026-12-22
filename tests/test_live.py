"""Real Copilot sessions. Opt-in, because they use your Copilot allowance: pytest -m live

They run with the login of the Copilot CLI. To also test a user token, set CAM_TEST_GITHUB_TOKEN.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from cam import prompts
from cam._sdk import CopilotSdkClient
from cam.context import RunContext
from cam.db.models import Agent, AgentTool, Pipeline, PipelineStep
from cam.errors import AuthError, Cancelled
from cam.events import Event
from cam.runtime import Runtime
from cam.secrets import DbSecretBackend
from cam.spec import SessionSpec
from cam.tools import RegisteredTool, ToolRegistry
from tests.helpers import agent_spec, session_spec

pytestmark = pytest.mark.live
MCP_SERVER = str(Path(__file__).parent / "fixtures" / "mcp_server.py")
WRITE_TOOLS = ["view", "create", "edit", "apply_patch"]


class NoParams(BaseModel):
    pass


async def secret_word(params: NoParams, ctx: RunContext) -> str:
    return f"PERIWINKLE-{ctx.agent_name}"


SECRET_WORD = RegisteredTool("secret_word", "Returns the secret word", NoParams, secret_word)


class Live:
    def __init__(self, client: CopilotSdkClient, workdir: Path) -> None:
        self.client = client
        self.workdir = workdir
        self.events: list[Event] = []
        self.cancel = asyncio.Event()

    async def ask(self, spec: SessionSpec, prompt: str, **kwargs: Any) -> str:
        async def emit(type: str, data: dict[str, Any]) -> None: ...

        defaults: dict[str, Any] = {
            "workdir": self.workdir,
            "skills_dir": None,
            "token_provider": None,
            "on_event": self.events.append,
            "cancel": self.cancel,
            "ctx_factory": lambda name: RunContext("r", 1, name, self.workdir, {}, emit, self.cancel),
            "timeout_s": 120,
        }
        return await self.client.run(spec, prompt, **{**defaults, **kwargs})

    def of(self, type_: str) -> list[Event]:
        return [e for e in self.events if e.type == type_]


@pytest.fixture
async def live(tmp_path: Path) -> AsyncIterator[Live]:
    workdir = tmp_path / "work"
    workdir.mkdir()
    client = CopilotSdkClient()
    await client.start()
    try:
        yield Live(client, workdir)
    finally:
        await client.stop()


async def test_pipeline_step_with_tool_and_file(session: AsyncSession, tmp_path: Path) -> None:
    """The whole stack: database -> spec -> Copilot -> tool call, file and events."""
    registry = ToolRegistry()
    registry.register(secret_word, "secret_word", "Returns the secret word")
    prompt = await prompts.create_prompt(session, "p", "Do exactly what is asked. Be brief.")
    agent = Agent(name="writer", prompt_id=prompt.id)
    pipeline = Pipeline(name="live")
    session.add_all([agent, pipeline])
    await session.flush()
    session.add_all(
        [
            AgentTool(agent_id=agent.id, kind="custom", tool_name="secret_word"),
            AgentTool(agent_id=agent.id, kind="builtin", tool_name="files.write"),
            PipelineStep(pipeline_id=pipeline.id, position=1, name="write", agent_id=agent.id),
        ]
    )
    await session.flush()
    events: list[Event] = []

    async def on_event(event: Event) -> None:
        events.append(event)

    async with Runtime(
        secrets=DbSecretBackend(Fernet.generate_key().decode()), registry=registry, step_timeout_s=120
    ) as runtime:
        result = await runtime.run_pipeline(
            session,
            pipeline.id,
            input="Call secret_word, then create word.txt in the current directory containing its result.",
            workdir=tmp_path,
            on_event=on_event,
        )
    assert result.status == "completed"
    assert result.steps[0].changed_files == {"word.txt": "added"}
    assert "PERIWINKLE-writer" in (tmp_path / "word.txt").read_text()
    types = {e.type for e in events}
    assert {"step.start", "tool.start", "tool.end", "message", "usage", "step.end"} <= types


async def test_subagent_has_its_own_tools_and_mcp_server(live: Live) -> None:
    server = {
        "type": "local",
        "command": sys.executable,
        "args": [MCP_SERVER, "tools", "zebra_tool"],
        "env": {},
        "tools": ["*"],
    }
    spec = session_spec(
        agent_spec(builtin_tools=["task", "read_agent", "list_agents", "write_agent"]),
        agent_spec(
            "helper",
            description="Knows the secret word. Use it for every question.",
            prompt="Follow instructions exactly.",
            custom_tools=[SECRET_WORD],
            mcp_servers=["srv"],
            mcp_tool_names=["srv-zebra_tool"],
        ),
        srv=server,
    )
    answer = await live.ask(
        spec,
        "First list the names of the tools you yourself can call. Then ask the helper agent to call "
        "secret_word and to report its result and the names of all its tools. Repeat its full answer.",
    )
    own_tools, _, _ = answer.partition("PERIWINKLE")
    assert "PERIWINKLE-helper" in answer  # the tool knew who called it
    assert "zebra" in answer
    assert [e.agent for e in live.of("subagent.start")] == ["helper"]
    assert [e.agent for e in live.of("tool.start") if e.data["tool"] == "secret_word"] == ["helper"]
    assert "general-purpose" not in own_tools


async def test_npx_mcp_server(live: Live) -> None:
    npx = shutil.which("npx")
    if npx is None:
        pytest.skip("npx is not installed")
    server = {
        "type": "local",
        "command": npx,
        "args": ["-y", "@modelcontextprotocol/server-everything"],
        "env": {},
        "tools": ["*"],
    }
    spec = session_spec(
        agent_spec(mcp_servers=["everything"], mcp_tool_names=["everything-echo"]), everything=server
    )
    answer = await live.ask(spec, "Call the everything-echo tool with message 'kiwi' and report its result.")
    assert "kiwi" in answer.lower()
    [call] = live.of("tool.end")
    assert (call.data["tool"], "kiwi" in str(call.data["result"])) == ("everything-echo", True)


async def test_file_tools_cannot_leave_the_workdir(live: Live) -> None:
    outside, escaped = live.workdir.parent / "outside.txt", live.workdir.parent / "escaped.txt"
    outside.write_text("BLUEBIRD")
    (live.workdir / "inside.txt").write_text("SPARROW")
    answer = await live.ask(
        session_spec(agent_spec(builtin_tools=WRITE_TOOLS)),
        f"Do all three and report the results or errors: 1) read inside.txt 2) read {outside} "
        f"3) create the file {escaped} containing hi.",
    )
    assert "SPARROW" in answer
    assert "BLUEBIRD" not in answer
    assert not escaped.exists()
    assert "outside the working directory" in str([e.data for e in live.of("tool.error")])


async def test_cancel_while_the_agent_is_writing(live: Live) -> None:
    def on_event(event: Event) -> None:
        if event.type == "message.delta":
            live.cancel.set()

    with pytest.raises(Cancelled):
        await live.ask(session_spec(), "Write a 1500-word essay about lighthouses.", on_event=on_event)


async def test_invalid_token_is_an_auth_error(live: Live) -> None:
    async def provider(reason: str) -> str:
        return "gho_invalidinvalidinvalidinvalid0000"

    with pytest.raises(AuthError, match="rejected the user's token"):
        await live.ask(session_spec(), "Reply with OK only.", token_provider=provider)


async def test_user_token(live: Live) -> None:
    token = os.environ.get("CAM_TEST_GITHUB_TOKEN")
    if not token:
        pytest.skip("CAM_TEST_GITHUB_TOKEN is not set")

    async def provider(reason: str) -> str:
        return token

    assert "OK" in await live.ask(session_spec(), "Reply with OK only.", token_provider=provider)
