"""Mapping agents from the database to a session spec, and reporting everything that is wrong."""

from __future__ import annotations

import sys
import uuid
from typing import Any

import pytest
from cryptography.fernet import Fernet
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from cam import prompts
from cam.context import RunContext
from cam.db.models import (
    Agent,
    AgentScript,
    AgentSkill,
    AgentSubagent,
    AgentTool,
    McpServer,
    McpTool,
    Script,
    Skill,
)
from cam.errors import ConfigError, Issue, NotFound, ToolError
from cam.secrets import DbSecretBackend
from cam.spec import SessionSpec, build_session_spec, validate_agent
from cam.tools import ToolRegistry


class NoParams(BaseModel):
    pass


async def noop(params: NoParams, ctx: RunContext) -> str:
    return ""


class World:
    """Builds configuration in the test database."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.secrets = DbSecretBackend(Fernet.generate_key().decode())
        self.registry = ToolRegistry()

    async def add(self, *rows: Any) -> Any:
        self.session.add_all(rows)
        await self.session.flush()
        return rows[0]

    async def agent(self, name: str, *, subagents: tuple[Agent, ...] = (), **kwargs: Any) -> Agent:
        if "prompt_id" not in kwargs:
            prompt = await prompts.create_prompt(self.session, f"{name}-prompt", f"You are {name}.")
            kwargs["prompt_id"] = prompt.id
        agent: Agent = await self.add(Agent(name=name, **kwargs))
        for position, child in enumerate(subagents, start=1):
            await self.add(
                AgentSubagent(parent_agent_id=agent.id, child_agent_id=child.id, position=position)
            )
        return agent

    async def server(self, name: str, *tools: str, **kwargs: Any) -> McpServer:
        server: McpServer = await self.add(
            McpServer(name=name, **{"type": "local", "command": sys.executable, **kwargs})
        )
        self.session.add_all(McpTool(server_id=server.id, name=t) for t in tools)
        await self.session.flush()
        return server

    async def allow(self, agent: Agent, kind: str, *names: str, server: McpServer | None = None) -> None:
        server_id = server.id if server else None
        self.session.add_all(
            AgentTool(agent_id=agent.id, kind=kind, tool_name=n, mcp_server_id=server_id) for n in names
        )
        await self.session.flush()

    async def script(self, agent: Agent, name: str) -> None:
        script = await self.add(Script(name=name, interpreter="python", content=""))
        await self.add(AgentScript(agent_id=agent.id, script_id=script.id))

    async def skill(self, agent: Agent, name: str) -> None:
        skill = await self.add(Skill(name=name, description="d", content="c"))
        await self.add(AgentSkill(agent_id=agent.id, skill_id=skill.id))

    async def build(self, agent: Agent, **kwargs: Any) -> SessionSpec:
        return await build_session_spec(self.session, self.secrets, self.registry, agent.id, **kwargs)

    async def issues(self, agent: Agent) -> list[Issue]:
        return await validate_agent(self.session, self.secrets, self.registry, agent.id)

    async def errors(self, agent: Agent) -> list[str]:
        """Messages of the errors, which must be the same for validating and for building."""
        found = [i for i in await self.issues(agent) if i.severity == "error"]
        with pytest.raises(ConfigError) as exc:
            await self.build(agent)
        assert [i for i in exc.value.issues if i.severity == "error"] == found
        assert all(i.message in str(exc.value) for i in found)
        return [i.message for i in found]


@pytest.fixture
def world(session: AsyncSession) -> World:
    return World(session)


# --------------------------------------------------------------------------- mapping


async def test_full_graph(world: World) -> None:
    for name in ("call_api", "run_tests"):
        world.registry.register(noop, name, "x")
    await world.secrets.set(world.session, "KEY", "s3cret")
    browser = await world.server("browser", "click", "open", env={"K": "${secret:KEY}"})
    jira = await world.server("jira", "get", "create", type="http", command=None, url="https://jira")

    explorer = await world.agent("explorer", description="Explores", model="small", infer=False)
    await world.allow(explorer, "mcp", "*", server=browser)
    await world.allow(explorer, "custom", "run_tests")
    checker = await world.agent("checker")
    await world.allow(checker, "builtin", "files.read")
    await world.skill(checker, "checklist")

    main = await world.agent(
        "writer", display_name="Writer", model="big", reasoning_effort="high", subagents=(explorer, checker)
    )
    await world.allow(main, "custom", "run_tests", "call_api")
    await world.allow(main, "mcp", "get", server=jira)
    await world.allow(main, "builtin", "files.write")
    await world.skill(main, "style")

    spec = await world.build(main)

    m = spec.main
    assert (m.name, m.display_name, m.model, m.reasoning_effort) == ("writer", "Writer", "big", "high")
    assert m.prompt == "You are writer."
    assert [t.name for t in m.custom_tools] == ["call_api", "run_tests"]
    assert m.mcp_tool_names == ["jira-get"]
    assert m.mcp_servers == ["jira"]
    assert m.builtin_tools == [
        *("create", "edit", "apply_patch"),
        "skill",  # it has a skill
        *("task", "read_agent", "list_agents", "write_agent"),  # it has sub-agents
    ]
    assert [s.name for s in m.skills] == ["style"]

    e, c = spec.subagents
    assert (e.name, e.description, e.model, e.infer) == ("explorer", "Explores", "small", False)
    assert e.mcp_tool_names == ["browser-click", "browser-open"]
    assert [t.name for t in e.custom_tools] == ["run_tests"]
    assert e.builtin_tools == []
    assert c.builtin_tools == ["view", "glob", "grep", "rg", "skill"]

    assert set(spec.mcp_servers) == {"browser", "jira"}
    assert spec.mcp_servers["browser"]["env"] == {"K": "s3cret"}
    assert spec.mcp_servers["jira"]["url"] == "https://jira"
    assert "s3cret" not in repr(spec)
    assert spec.prompt_version_ids == {a.name: str(a.prompt_version_id) for a in (m, e, c)}
    assert spec.warnings == []


async def test_pinned_prompt_version_is_used(world: World) -> None:
    prompt = await prompts.create_prompt(world.session, "p", "one")
    pinned = prompt.active_version_id
    await prompts.create_version(world.session, prompt.id, "two")
    agent = await world.agent("a", prompt_id=prompt.id, pinned_prompt_version_id=pinned)
    spec = await world.build(agent)
    assert spec.main.prompt == "one"
    assert spec.prompt_version_ids == {"a": str(pinned)}


async def test_changes_made_after_loading_are_seen(world: World) -> None:
    world.registry.register(noop, "call_api", "x")
    agent = await world.agent("a")
    assert (await world.build(agent)).main.custom_tools == []
    await world.allow(agent, "custom", "call_api")
    assert [t.name for t in (await world.build(agent)).main.custom_tools] == ["call_api"]


async def test_each_agent_gets_its_own_script_tool(world: World) -> None:
    """Tools are defined per session, so agents with different scripts need different tool names."""
    child = await world.agent("child")
    await world.script(child, "child-script")
    main = await world.agent("main", subagents=(child,))
    await world.script(main, "main-script")
    spec = await world.build(main, script_env={"X": "1"})
    [main_tool], [child_tool] = spec.main.custom_tools, spec.subagents[0].custom_tools
    assert (main_tool.name, child_tool.name) == ("run_script", "run_script_1")
    assert "main-script" in main_tool.description and "child-script" not in main_tool.description
    assert "child-script" in child_tool.description and "main-script" not in child_tool.description


@pytest.mark.parametrize("name", ["run_script", "run_script_1"])
def test_apps_cannot_register_the_script_tool_names(name: str) -> None:
    with pytest.raises(ToolError, match=f"Tool name '{name}' is reserved"):
        ToolRegistry().register(noop, name, "x")


async def test_unknown_agent_is_not_found(world: World) -> None:
    for call in (build_session_spec, validate_agent):
        with pytest.raises(NotFound, match=r"Agent .* not found"):
            await call(world.session, world.secrets, world.registry, uuid.uuid4())


# --------------------------------------------------------------------------- problems


async def test_valid_agent_has_no_issues(world: World) -> None:
    assert await world.issues(await world.agent("a")) == []


async def test_disabled_agents(world: World) -> None:
    child = await world.agent("child", enabled=False)
    main = await world.agent("main", enabled=False, subagents=(child,))
    assert await world.errors(main) == ["Agent 'main' is disabled", "Agent 'child' is disabled"]


async def test_missing_prompt(world: World) -> None:
    assert await world.errors(await world.agent("a", prompt_id=None)) == ["Agent 'a' has no prompt"]


async def test_unregistered_tool_and_unknown_group(world: World) -> None:
    agent = await world.agent("a")
    await world.allow(agent, "custom", "gone")
    await world.allow(agent, "builtin", "files.delete")
    assert sorted(await world.errors(agent)) == [
        "Agent 'a': Tool 'gone' is not registered",
        "Agent 'a': Unknown built-in tool group 'files.delete'",
    ]


async def test_disabled_server(world: World) -> None:
    agent = await world.agent("a")
    await world.allow(agent, "mcp", "x", server=await world.server("srv", "x", enabled=False))
    assert await world.errors(agent) == ["Agent 'a' uses MCP server 'srv', which is disabled"]


async def test_missing_secret_is_reported_once_per_server(world: World) -> None:
    server = await world.server("srv", "x", env={"K": "${secret:NOPE}"})
    child = await world.agent("child")
    main = await world.agent("main", subagents=(child,))
    for agent in (main, child):
        await world.allow(agent, "mcp", "x", server=server)
    assert await world.errors(main) == ["Secret 'NOPE' not found (referenced in mcp server 'srv')"]


async def test_nested_subagents(world: World) -> None:
    middle = await world.agent("middle", subagents=(await world.agent("leaf"),))
    main = await world.agent("main", subagents=(middle,))
    assert await world.errors(main) == [
        "Sub-agent 'middle' has sub-agents of its own; only one level is supported"
    ]


async def test_stale_mcp_tools_are_only_warnings(world: World) -> None:
    agent = await world.agent("a")
    await world.allow(agent, "mcp", "old", "x", server=await world.server("srv", "x"))
    await world.allow(agent, "mcp", "*", server=await world.server("new"))
    issues = await world.issues(agent)
    assert {(i.severity, i.agent, i.message) for i in issues} == {
        (
            "warning",
            "a",
            "Agent 'a' uses tool 'old', which MCP server 'srv' did not have at its last discovery",
        ),
        ("warning", "a", "Agent 'a' uses all tools of MCP server 'new', but none have been discovered yet"),
    }
    spec = await world.build(agent)
    assert spec.warnings == issues
    assert spec.main.mcp_tool_names == ["srv-old", "srv-x"]  # the cache may be stale, so keep it


async def test_all_problems_are_reported_together(world: World) -> None:
    child = await world.agent("child", enabled=False)
    await world.allow(child, "custom", "gone")
    main = await world.agent("main", prompt_id=None, subagents=(child,))
    await world.allow(main, "mcp", "x", server=await world.server("srv", "x", enabled=False))
    assert len(await world.errors(main)) == 4
