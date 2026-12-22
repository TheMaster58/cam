"""Turns an agent's configuration in the database into plain data for one Copilot session.

Nothing here knows the SDK: cam._sdk translates a SessionSpec into SDK arguments.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.interfaces import ORMOption

from cam import builtins, prompts
from cam.db.models import Agent, AgentSubagent, AgentTool, McpServer, Skill
from cam.errors import ConfigError, Issue, NotFound, SecretError
from cam.mcp import resolved_server_config
from cam.scripts import make_run_script_tool
from cam.secrets import SecretBackend
from cam.tools import RegisteredTool, ToolRegistry


@dataclass(frozen=True)
class AgentSpec:
    """One agent or sub-agent. Tool lists are sorted and hold names as the SDK knows them."""

    name: str
    display_name: str | None
    description: str | None
    prompt: str
    prompt_version_id: uuid.UUID
    model: str | None
    reasoning_effort: str | None
    infer: bool
    custom_tools: list[RegisteredTool]
    mcp_tool_names: list[str]  # "<server>-<tool>"
    builtin_tools: list[str]
    mcp_servers: list[str]  # names of the servers this agent uses
    skills: list[Skill]


@dataclass(frozen=True)
class SessionSpec:
    main: AgentSpec
    subagents: list[AgentSpec]
    mcp_servers: dict[str, dict[str, Any]] = field(repr=False)  # of all agents; contains secrets
    prompt_version_ids: dict[str, str]  # agent name -> version id, for the app's run records
    warnings: list[Issue]


async def build_session_spec(
    session: AsyncSession,
    secrets: SecretBackend,
    registry: ToolRegistry,
    agent_id: uuid.UUID,
    *,
    script_env: Mapping[str, str] | None = None,
) -> SessionSpec:
    """Load the agent with its sub-agents. Raises one ConfigError that lists every problem found."""
    agent = await _load_agent(session, agent_id)
    builder = _Builder(session, secrets, registry, script_env or {})
    main, subagents = await builder.build(agent)
    errors = [i for i in builder.issues if i.severity == "error"]
    if errors or main is None:
        lines = "".join(f"\n- {i.message}" for i in errors)
        raise ConfigError(f"Agent '{agent.name}' cannot run:{lines}", builder.issues)
    return SessionSpec(
        main=main,
        subagents=subagents,
        mcp_servers=builder.server_configs,
        prompt_version_ids={a.name: str(a.prompt_version_id) for a in (main, *subagents)},
        warnings=builder.issues,
    )


async def validate_agent(
    session: AsyncSession, secrets: SecretBackend, registry: ToolRegistry, agent_id: uuid.UUID
) -> list[Issue]:
    """Everything build_session_spec would complain about, plus warnings. Empty means all good."""
    builder = _Builder(session, secrets, registry, {})
    await builder.build(await _load_agent(session, agent_id))
    return builder.issues


async def _load_agent(session: AsyncSession, agent_id: uuid.UUID) -> Agent:
    """Load the agent, its sub-agents and all they use with a fixed number of queries."""

    def parts(load: Any) -> list[ORMOption]:
        return [
            load(Agent.tools).selectinload(AgentTool.mcp_server).selectinload(McpServer.tools),
            load(Agent.skills),
            load(Agent.scripts),
        ]

    child = selectinload(Agent.subagent_links).selectinload(AgentSubagent.child)
    agent = await session.scalar(
        select(Agent)
        .where(Agent.id == agent_id)
        .options(*parts(selectinload), *parts(child.selectinload), child.selectinload(Agent.subagent_links))
        # The session may hold these objects from before their last change.
        .execution_options(populate_existing=True)
    )
    if agent is None:
        raise NotFound(f"Agent {agent_id} not found")
    return agent


class _Builder:
    """Builds the specs and collects problems on the way, instead of stopping at the first one."""

    def __init__(
        self,
        session: AsyncSession,
        secrets: SecretBackend,
        registry: ToolRegistry,
        script_env: Mapping[str, str],
    ) -> None:
        self._session = session
        self._secrets = secrets
        self._registry = registry
        self._script_env = script_env
        self._failed_servers: set[str] = set()
        self.issues: list[Issue] = []
        self.server_configs: dict[str, dict[str, Any]] = {}

    async def build(self, agent: Agent) -> tuple[AgentSpec | None, list[AgentSpec]]:
        main = await self._agent(agent, "run_script", delegates=bool(agent.subagent_links))
        subagents = []
        for number, link in enumerate(agent.subagent_links, start=1):
            if link.child.subagent_links:
                self._error(
                    link.child,
                    f"Sub-agent '{link.child.name}' has sub-agents of its own; only one level is supported",
                )
            # Tools are defined per session, so each agent's script tool needs its own name.
            if spec := await self._agent(link.child, f"run_script_{number}"):
                subagents.append(spec)
        return main, subagents

    async def _agent(self, agent: Agent, script_tool: str, *, delegates: bool = False) -> AgentSpec | None:
        """None if the agent has no usable prompt; that is also recorded as an error."""
        if not agent.enabled:
            self._error(agent, f"Agent '{agent.name}' is disabled")

        custom = self._custom_tools(agent)
        if agent.scripts:
            custom.append(make_run_script_tool(agent.scripts, self._script_env, name=script_tool))
        servers, mcp_tools = await self._mcp_tools(agent)
        builtin_tools = self._builtin_tools(agent, delegates)

        try:
            version = await prompts.resolve_for_agent(self._session, agent)
        except ConfigError as exc:
            self._error(agent, str(exc))
            return None
        return AgentSpec(
            name=agent.name,
            display_name=agent.display_name,
            description=agent.description,
            prompt=version.content,
            prompt_version_id=version.id,
            model=agent.model,
            reasoning_effort=agent.reasoning_effort,
            infer=agent.infer,
            custom_tools=custom,
            mcp_tool_names=mcp_tools,
            builtin_tools=builtin_tools,
            mcp_servers=servers,
            skills=list(agent.skills),
        )

    def _custom_tools(self, agent: Agent) -> list[RegisteredTool]:
        tools = []
        for name in _tool_names(agent, "custom"):
            try:
                tools.append(self._registry.get(name))
            except NotFound as exc:
                self._error(agent, f"Agent '{agent.name}': {exc}")
        return tools

    def _builtin_tools(self, agent: Agent, delegates: bool) -> list[str]:
        groups = _tool_names(agent, "builtin")
        if agent.skills:
            groups.append("skills")
        if delegates:
            groups.append("delegate")
        known = []
        for group in groups:
            try:
                builtins.expand([group])
                known.append(group)
            except ConfigError as exc:
                self._error(agent, f"Agent '{agent.name}': {exc}")
        return builtins.expand(known)

    async def _mcp_tools(self, agent: Agent) -> tuple[list[str], list[str]]:
        """Names of the servers the agent uses, and of the tools it may call."""
        selected: dict[str, tuple[McpServer, set[str]]] = {}
        for link in agent.tools:
            if link.mcp_server is not None:
                selected.setdefault(link.mcp_server.name, (link.mcp_server, set()))[1].add(link.tool_name)

        names: list[str] = []
        for server_name, (server, tools) in sorted(selected.items()):
            if not server.enabled:
                self._error(agent, f"Agent '{agent.name}' uses MCP server '{server_name}', which is disabled")
                continue
            await self._resolve_server(agent, server)
            discovered = {t.name for t in server.tools}
            if "*" in tools:
                tools = (tools - {"*"}) | discovered
                if not discovered:
                    self._warn(
                        agent,
                        f"Agent '{agent.name}' uses all tools of MCP server '{server_name}', "
                        "but none have been discovered yet",
                    )
            for tool in sorted(tools - discovered):
                self._warn(
                    agent,
                    f"Agent '{agent.name}' uses tool '{tool}', which MCP server '{server_name}' "
                    "did not have at its last discovery",
                )
            names += [f"{server_name}-{tool}" for tool in sorted(tools)]
        return sorted(selected), names

    async def _resolve_server(self, agent: Agent, server: McpServer) -> None:
        if server.name in self.server_configs or server.name in self._failed_servers:
            return
        try:
            self.server_configs[server.name] = await resolved_server_config(
                self._session, self._secrets, server
            )
        except SecretError as exc:
            self._failed_servers.add(server.name)
            self._error(agent, str(exc))

    def _error(self, agent: Agent, message: str) -> None:
        self.issues.append(Issue("error", agent.name, message))

    def _warn(self, agent: Agent, message: str) -> None:
        self.issues.append(Issue("warning", agent.name, message))


def _tool_names(agent: Agent, kind: str) -> list[str]:
    return sorted(t.tool_name for t in agent.tools if t.kind == kind)
