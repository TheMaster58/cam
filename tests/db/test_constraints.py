"""Database rules: uniqueness, checks, RESTRICT/CASCADE deletes and relationship loading."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from cam.db.models import (
    DEFAULT_INPUT_TEMPLATE,
    Agent,
    AgentSkill,
    AgentSubagent,
    AgentTool,
    McpServer,
    McpTool,
    Pipeline,
    PipelineStep,
    Prompt,
    PromptVersion,
    Script,
    Secret,
    Skill,
)


async def expect_integrity_error(session: AsyncSession, *objs: Any, match: str | None = None) -> None:
    with pytest.raises(IntegrityError, match=match):
        async with session.begin_nested():
            session.add_all(objs)
            await session.flush()


async def make_prompt(session: AsyncSession, name: str = "p") -> tuple[Prompt, PromptVersion]:
    prompt = Prompt(name=name)
    session.add(prompt)
    await session.flush()
    version = PromptVersion(prompt_id=prompt.id, version=1, content="You are helpful.")
    session.add(version)
    await session.flush()
    prompt.active_version_id = version.id
    await session.flush()
    return prompt, version


async def make_agent(session: AsyncSession, name: str, prompt: Prompt | None = None) -> Agent:
    agent = Agent(name=name, prompt_id=prompt.id if prompt else None)
    session.add(agent)
    await session.flush()
    return agent


async def make_server(session: AsyncSession, name: str = "echo") -> McpServer:
    server = McpServer(name=name, type="local", command="python", args=["echo.py"])
    session.add(server)
    await session.flush()
    return server


# --------------------------------------------------------------------------- defaults & uniqueness


async def test_server_defaults(session: AsyncSession) -> None:
    server = await make_server(session)
    agent = await make_agent(session, "a")
    await session.refresh(server)
    await session.refresh(agent)
    assert server.id is not None and server.enabled is True and server.env == {} and server.headers == {}
    assert server.created_at is not None and server.updated_at is not None
    assert agent.infer is True and agent.enabled is True


@pytest.mark.parametrize(
    "factory",
    [
        lambda: Secret(name="dup", ciphertext="x"),
        lambda: Skill(name="dup", description="d", content="c"),
        lambda: Script(name="dup", interpreter="python", content="print(1)"),
        lambda: Agent(name="dup"),
        lambda: Pipeline(name="dup"),
        lambda: Prompt(name="dup"),
        lambda: McpServer(name="dup", type="http", url="http://x"),
    ],
)
async def test_names_are_unique(session: AsyncSession, factory: Any) -> None:
    session.add(factory())
    await session.flush()
    await expect_integrity_error(session, factory(), match="uq_")


async def test_prompt_version_numbers_unique_per_prompt(session: AsyncSession) -> None:
    prompt, _ = await make_prompt(session)
    await expect_integrity_error(session, PromptVersion(prompt_id=prompt.id, version=1, content="again"))
    other, _ = await make_prompt(session, "other")  # version 1 of another prompt is fine
    assert other.active_version_id is not None


# --------------------------------------------------------------------------- check constraints


async def test_mcp_server_checks(session: AsyncSession) -> None:
    await expect_integrity_error(
        session, McpServer(name="a", type="ftp", url="x"), match="ck_cam_mcp_servers_type"
    )
    await expect_integrity_error(session, McpServer(name="b", type="local"), match="target")
    await expect_integrity_error(session, McpServer(name="c", type="http"), match="target")
    await expect_integrity_error(
        session, McpServer(name="d", type="http", url="http://x", timeout_ms=0), match="timeout"
    )


async def test_script_checks(session: AsyncSession) -> None:
    await expect_integrity_error(
        session, Script(name="s", interpreter="ruby", content=""), match="interpreter"
    )
    await expect_integrity_error(
        session, Script(name="t", interpreter="python", content="", timeout_s=0), match="timeout"
    )


async def test_agent_tool_rules(session: AsyncSession) -> None:
    agent = await make_agent(session, "a")
    server = await make_server(session)
    session.add_all(
        [
            AgentTool(agent_id=agent.id, kind="custom", tool_name="call_api"),
            AgentTool(agent_id=agent.id, kind="builtin", tool_name="files.write"),
            AgentTool(agent_id=agent.id, kind="mcp", mcp_server_id=server.id, tool_name="*"),
        ]
    )
    await session.flush()
    # mcp kind needs a server; other kinds must not have one
    await expect_integrity_error(
        session, AgentTool(agent_id=agent.id, kind="mcp", tool_name="x"), match="iff"
    )
    await expect_integrity_error(
        session,
        AgentTool(agent_id=agent.id, kind="custom", mcp_server_id=server.id, tool_name="y"),
        match="iff",
    )
    await expect_integrity_error(
        session, AgentTool(agent_id=agent.id, kind="weird", tool_name="z"), match="kind"
    )
    # duplicates are rejected even when mcp_server_id is NULL (NULLS NOT DISTINCT)
    await expect_integrity_error(
        session, AgentTool(agent_id=agent.id, kind="custom", tool_name="call_api"), match="uq_"
    )
    await expect_integrity_error(
        session, AgentTool(agent_id=agent.id, kind="mcp", mcp_server_id=server.id, tool_name="*"), match="uq_"
    )


async def test_agent_cannot_be_its_own_subagent(session: AsyncSession) -> None:
    agent = await make_agent(session, "a")
    await expect_integrity_error(
        session, AgentSubagent(parent_agent_id=agent.id, child_agent_id=agent.id), match="not_self"
    )


async def test_pipeline_step_positions(session: AsyncSession) -> None:
    agent = await make_agent(session, "a")
    pipeline = Pipeline(name="pl")
    session.add(pipeline)
    await session.flush()
    session.add(PipelineStep(pipeline_id=pipeline.id, position=1, name="one", agent_id=agent.id))
    await session.flush()
    await expect_integrity_error(
        session, PipelineStep(pipeline_id=pipeline.id, position=1, name="dup", agent_id=agent.id), match="uq_"
    )
    await expect_integrity_error(
        session,
        PipelineStep(pipeline_id=pipeline.id, position=0, name="zero", agent_id=agent.id),
        match="ck_",
    )


# --------------------------------------------------------------------------- delete rules


async def test_in_use_things_cannot_be_deleted(session: AsyncSession) -> None:
    prompt, _ = await make_prompt(session)
    agent = await make_agent(session, "parent", prompt)
    child = await make_agent(session, "child")
    server = await make_server(session)
    skill = Skill(name="sk", description="d", content="c")
    script = Script(name="sc", interpreter="python", content="print(1)")
    pipeline = Pipeline(name="pl")
    session.add_all([skill, script, pipeline])
    await session.flush()
    session.add_all(
        [
            AgentTool(agent_id=agent.id, kind="mcp", mcp_server_id=server.id, tool_name="*"),
            AgentSkill(agent_id=agent.id, skill_id=skill.id),
            AgentSubagent(parent_agent_id=agent.id, child_agent_id=child.id),
            PipelineStep(pipeline_id=pipeline.id, position=1, name="s", agent_id=agent.id),
        ]
    )
    await session.flush()

    for model, obj_id in [
        (Prompt, prompt.id),
        (McpServer, server.id),
        (Skill, skill.id),
        (Agent, child.id),  # used as a sub-agent
        (Agent, agent.id),  # used by a pipeline step
    ]:
        with pytest.raises(IntegrityError, match="foreign key constraint"):
            async with session.begin_nested():
                await session.execute(delete(model).where(model.id == obj_id))


async def test_deleting_an_agent_removes_its_links(session: AsyncSession) -> None:
    prompt, _ = await make_prompt(session)
    agent = await make_agent(session, "a", prompt)
    child = await make_agent(session, "child")
    server = await make_server(session)
    skill = Skill(name="sk", description="d", content="c")
    session.add(skill)
    await session.flush()
    session.add_all(
        [
            AgentTool(agent_id=agent.id, kind="mcp", mcp_server_id=server.id, tool_name="*"),
            AgentSkill(agent_id=agent.id, skill_id=skill.id),
            AgentSubagent(parent_agent_id=agent.id, child_agent_id=child.id),
        ]
    )
    await session.flush()

    await session.execute(delete(Agent).where(Agent.id == agent.id))
    for model in (AgentTool, AgentSkill, AgentSubagent):
        assert await session.scalar(select(func.count()).select_from(model)) == 0
    # the things it pointed to still exist and can now be deleted
    for model in (Skill, Agent, McpServer, Prompt):
        assert await session.scalar(select(func.count()).select_from(model)) >= 1
    await session.execute(delete(Skill))
    await session.execute(delete(McpServer))


async def test_cascades_for_versions_steps_and_tool_cache(session: AsyncSession) -> None:
    prompt, version = await make_prompt(session)
    agent = await make_agent(session, "a")
    agent.pinned_prompt_version_id = version.id
    server = await make_server(session)
    session.add(McpTool(server_id=server.id, name="echo", input_schema={"type": "object"}))
    pipeline = Pipeline(name="pl")
    session.add(pipeline)
    await session.flush()
    session.add(PipelineStep(pipeline_id=pipeline.id, position=1, name="s", agent_id=agent.id))
    await session.flush()

    await session.execute(delete(Prompt).where(Prompt.id == prompt.id))
    assert await session.scalar(select(func.count()).select_from(PromptVersion)) == 0
    await session.refresh(agent)
    assert agent.pinned_prompt_version_id is None  # SET NULL

    await session.execute(delete(McpServer).where(McpServer.id == server.id))
    assert await session.scalar(select(func.count()).select_from(McpTool)) == 0

    await session.execute(delete(Pipeline).where(Pipeline.id == pipeline.id))
    assert await session.scalar(select(func.count()).select_from(PipelineStep)) == 0


# --------------------------------------------------------------------------- relationships


async def test_full_agent_graph_loads_with_selectinload(session: AsyncSession) -> None:
    prompt, _ = await make_prompt(session)
    main = await make_agent(session, "main", prompt)
    sub_b = await make_agent(session, "sub_b")
    sub_a = await make_agent(session, "sub_a")
    server = await make_server(session)
    skill = Skill(name="sk", description="d", content="c")
    script = Script(name="sc", interpreter="python", content="print(1)")
    session.add_all([skill, script])
    await session.flush()
    session.add_all(
        [
            AgentTool(agent_id=main.id, kind="mcp", mcp_server_id=server.id, tool_name="echo"),
            AgentTool(agent_id=main.id, kind="custom", tool_name="call_api"),
            AgentSkill(agent_id=main.id, skill_id=skill.id),
            AgentSubagent(parent_agent_id=main.id, child_agent_id=sub_b.id, position=2),
            AgentSubagent(parent_agent_id=main.id, child_agent_id=sub_a.id, position=1),
        ]
    )
    await session.flush()
    session.expunge_all()

    loaded = await session.scalar(
        select(Agent)
        .where(Agent.name == "main")
        .options(
            selectinload(Agent.prompt).selectinload(Prompt.active_version),
            selectinload(Agent.tools).selectinload(AgentTool.mcp_server),
            selectinload(Agent.skills),
            selectinload(Agent.scripts),
            selectinload(Agent.subagent_links).selectinload(AgentSubagent.child),
        )
    )
    assert loaded is not None
    assert loaded.prompt is not None and loaded.prompt.active_version is not None
    assert loaded.prompt.active_version.content == "You are helpful."
    assert sorted(t.tool_name for t in loaded.tools) == ["call_api", "echo"]
    assert [t.mcp_server.name for t in loaded.tools if t.mcp_server] == ["echo"]
    assert [s.name for s in loaded.skills] == ["sk"]
    assert loaded.scripts == []
    assert [link.child.name for link in loaded.subagent_links] == ["sub_a", "sub_b"]  # ordered by position


async def test_unloaded_relationship_raises(session: AsyncSession) -> None:
    await make_agent(session, "a")
    session.expunge_all()
    agent = await session.scalar(select(Agent).where(Agent.name == "a"))
    assert agent is not None
    with pytest.raises(Exception, match=r"lazy='raise'"):
        _ = agent.tools


async def test_pipeline_defaults_and_ordering(session: AsyncSession) -> None:
    agent = await make_agent(session, "a")
    pipeline = Pipeline(
        name="pl",
        steps=[
            PipelineStep(position=2, name="second", agent_id=agent.id, requires_approval=True),
            PipelineStep(position=1, name="first", agent_id=agent.id),
        ],
    )
    session.add(pipeline)
    await session.flush()
    session.expunge_all()
    loaded = await session.scalar(select(Pipeline).options(selectinload(Pipeline.steps)))
    assert loaded is not None
    assert [s.name for s in loaded.steps] == ["first", "second"]
    assert loaded.steps[0].input_template == DEFAULT_INPUT_TEMPLATE
    assert [s.requires_approval for s in loaded.steps] == [False, True]
