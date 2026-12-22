"""The demo pipeline that `cam seed example` creates."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cam import prompts
from cam.db.models import Agent, AgentSkill, AgentTool, Pipeline, PipelineStep, Skill

PIPELINE = "demo"


async def seed_example(session: AsyncSession) -> bool:
    """Create the "demo" pipeline. Returns False if it already exists."""
    if await session.scalar(select(Pipeline.id).where(Pipeline.name == PIPELINE)):
        return False
    planner_prompt = await prompts.create_prompt(
        session,
        "demo-planner",
        "You plan very short poems. Reply with at most three bullet points.",
    )
    writer_prompt = await prompts.create_prompt(
        session,
        "demo-writer",
        "You write the poem described by the plan to poem.md in the current directory, "
        "following your poem-style skill. Then reply with one sentence.",
    )
    planner = Agent(name="demo-planner", description="Plans a poem", prompt_id=planner_prompt.id)
    writer = Agent(name="demo-writer", description="Writes a poem", prompt_id=writer_prompt.id)
    skill = Skill(
        name="poem-style",
        description="House style for poems. Use it whenever you write a poem.",
        content="Poems have exactly four lines and start with a level-one Markdown heading.",
    )
    pipeline = Pipeline(name=PIPELINE, description="Plans a poem, waits for approval, then writes it")
    session.add_all([planner, writer, skill, pipeline])
    await session.flush()
    session.add_all(
        [
            AgentTool(agent_id=writer.id, kind="builtin", tool_name="files.read"),
            AgentTool(agent_id=writer.id, kind="builtin", tool_name="files.write"),
            AgentSkill(agent_id=writer.id, skill_id=skill.id),
            PipelineStep(
                pipeline_id=pipeline.id, position=1, name="plan", agent_id=planner.id, requires_approval=True
            ),
            PipelineStep(pipeline_id=pipeline.id, position=2, name="write", agent_id=writer.id),
        ]
    )
    await session.flush()
    return True
