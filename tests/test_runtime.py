"""Running steps and pipelines against a scripted fake of Copilot."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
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
    AgentTool,
    Pipeline,
    PipelineStep,
    Script,
    Skill,
)
from cam.errors import Cancelled, ConfigError, NotFound, RunError
from cam.events import Event
from cam.runtime import Runtime
from cam.secrets import DbSecretBackend
from cam.testing import FakeRun, FakeSdkClient
from cam.tools import ToolRegistry


class Params(BaseModel):
    n: int


class Env:
    def __init__(self, session: AsyncSession, workdir: Path) -> None:
        self.session = session
        self.workdir = workdir
        self.registry = ToolRegistry()
        self.sdk = FakeSdkClient()
        self.events: list[Event] = []
        self.runtime = Runtime(
            secrets=DbSecretBackend(Fernet.generate_key().decode()), registry=self.registry, sdk=self.sdk
        )

    async def on_event(self, event: Event) -> None:
        self.events.append(event)

    async def agent(self, name: str) -> Agent:
        prompt = await prompts.create_prompt(self.session, name, f"You are {name}.")
        agent = Agent(name=name, prompt_id=prompt.id)
        self.session.add(agent)
        await self.session.flush()
        return agent

    async def pipeline(self, *steps: Agent, gates: tuple[int, ...] = (), **kwargs: Any) -> uuid.UUID:
        pipeline = Pipeline(name=f"p{uuid.uuid4()}")
        self.session.add(pipeline)
        await self.session.flush()
        for position, agent in enumerate(steps, start=1):
            self.session.add(
                PipelineStep(
                    pipeline_id=pipeline.id,
                    position=position,
                    name=f"step-{agent.name}",
                    agent_id=agent.id,
                    requires_approval=position in gates,
                    **kwargs,
                )
            )
        await self.session.flush()
        return pipeline.id

    def args(self, **kwargs: Any) -> dict[str, Any]:
        return {"input": "Do it", "workdir": self.workdir, "on_event": self.on_event, **kwargs}

    def types(self) -> list[str]:
        return [e.type for e in self.events]


@pytest.fixture
async def env(session: AsyncSession, tmp_path: Path) -> AsyncIterator[Env]:
    env = Env(session, tmp_path)
    async with env.runtime:
        yield env


# --------------------------------------------------------------------------- one step


async def test_step_result_and_events(env: Env) -> None:
    writer = await env.agent("writer")
    pipeline = await env.pipeline(writer, await env.agent("reviewer"), gates=(1,))

    async def script(run: FakeRun) -> str:
        run.emit("message.delta", {"text": "ok"})
        run.write_file("sub/new.txt", "x")
        return "done"

    env.sdk.script(script)
    result = await env.runtime.run_step(env.session, pipeline, 1, **env.args())
    assert (result.position, result.step_name, result.agent) == (1, "step-writer", "writer")
    assert (result.output, result.requires_approval, result.next_position) == ("done", True, 2)
    assert result.changed_files == {"sub/new.txt": "added"}
    version = await prompts.resolve_for_agent(env.session, writer)
    assert result.prompt_version_ids == {"writer": str(version.id)}
    assert result.duration_ms >= 0
    assert env.types() == ["step.start", "message.delta", "step.end"]
    assert {e.agent for e in env.events} == {"writer"}
    assert env.events[0].data["position"] == 1


async def test_prompt_from_template_previous_output_and_feedback(env: Env) -> None:
    template = 'Task: {input}\nBefore: {previous}\nKeep {this} and {"json": {}}'
    pipeline = await env.pipeline(await env.agent("a"), input_template=template)
    env.sdk.script("one", "two")
    await env.runtime.run_step(env.session, pipeline, 1, **env.args(input="use {previous}"))
    assert env.sdk.runs[0].prompt == (
        'Task: use {previous}\nBefore: \nKeep {this} and {"json": {}}'  # input is not expanded again
    )
    await env.runtime.run_step(
        env.session, pipeline, 1, **env.args(previous_output="plan", feedback="Shorter please")
    )
    assert env.sdk.runs[1].prompt == (
        'Task: Do it\nBefore: plan\nKeep {this} and {"json": {}}\n\n'
        "Reviewer feedback on your previous attempt (address all of it):\nShorter please"
    )


async def test_tools_get_the_run_context(env: Env) -> None:
    seen: list[RunContext] = []

    @env.registry.tool(description="x")
    async def call_api(params: Params, ctx: RunContext) -> str:
        seen.append(ctx)
        await ctx.emit("progress", {"n": params.n})
        return "result"

    agent = await env.agent("a")
    env.session.add(AgentTool(agent_id=agent.id, kind="custom", tool_name="call_api"))
    pipeline = await env.pipeline(agent)

    async def script(run: FakeRun) -> str:
        return await run.call_tool("call_api", {"n": 3})

    env.sdk.script(script)
    args = env.args(extras={"redis": "R"}, run_id="r7")
    assert (await env.runtime.run_step(env.session, pipeline, 1, **args)).output == "result"
    [ctx] = seen
    assert (ctx.run_id, ctx.step_position, ctx.agent_name) == ("r7", 1, "a")
    assert (ctx.workdir, ctx.extras["redis"]) == (env.workdir.resolve(), "R")
    assert env.types() == ["step.start", "progress", "step.end"]


async def test_skills_are_on_disk_only_during_the_step(env: Env) -> None:
    agent = await env.agent("a")
    skill = Skill(name="style", description="d", content="c")
    env.session.add(skill)
    await env.session.flush()
    env.session.add(AgentSkill(agent_id=agent.id, skill_id=skill.id))
    pipeline = await env.pipeline(agent)
    seen: list[Path] = []

    async def script(run: FakeRun) -> str:
        assert run.skills_dir is not None and (run.skills_dir / "style" / "SKILL.md").exists()
        seen.append(run.skills_dir)
        return ""

    env.sdk.script(script)
    result = await env.runtime.run_step(env.session, pipeline, 1, **env.args())
    assert not seen[0].exists()
    assert result.changed_files == {}


async def test_failing_event_callback_does_not_stop_the_run(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(event: Event) -> None:
        raise ValueError("redis is down")

    pipeline = await env.pipeline(await env.agent("a"))
    env.sdk.script("done")
    result = await env.runtime.run_step(env.session, pipeline, 1, **env.args(on_event=broken))
    assert result.output == "done"
    assert "on_event failed" in caplog.text


async def test_unknown_step_and_missing_workdir(env: Env) -> None:
    pipeline = await env.pipeline(await env.agent("a"))
    with pytest.raises(NotFound, match="has no step 9"):
        await env.runtime.run_step(env.session, pipeline, 9, **env.args())
    with pytest.raises(ConfigError, match="is not a directory"):
        await env.runtime.run_step(env.session, pipeline, 1, **env.args(workdir=env.workdir / "nope"))


async def test_run_agent_without_a_pipeline(env: Env) -> None:
    agent = await env.agent("solo")
    env.sdk.script("hi")
    result = await env.runtime.run_agent(
        env.session, agent.id, prompt="Say hi", workdir=env.workdir, on_event=env.on_event
    )
    assert (result.position, result.agent, result.output) == (None, "solo", "hi")
    assert env.sdk.runs[0].prompt == "Say hi"


# --------------------------------------------------------------------------- cancel & errors


async def test_cancel_stops_the_step_and_its_script(env: Env) -> None:
    agent = await env.agent("a")
    script_row = Script(
        name="slow",
        interpreter="python",
        content="import time\nwhile True:\n open('beat', 'a').write('x'); time.sleep(0.05)",
        timeout_s=60,
    )
    env.session.add(script_row)
    await env.session.flush()
    env.session.add(AgentScript(agent_id=agent.id, script_id=script_row.id))
    pipeline = await env.pipeline(agent)
    cancel = asyncio.Event()

    async def script(run: FakeRun) -> str:
        return await run.call_tool("run_script", {"name": "slow"})

    env.sdk.script(script)
    task = asyncio.create_task(
        env.runtime.run_step(env.session, pipeline, 1, **env.args(cancel_event=cancel))
    )
    async with asyncio.timeout(10):
        while not (env.workdir / "beat").exists():  # noqa: ASYNC110
            await asyncio.sleep(0.02)
    cancel.set()
    with pytest.raises(Cancelled):
        await asyncio.wait_for(task, 5)
    assert env.types() == ["step.start", "step.cancelled"]
    await asyncio.sleep(0.3)
    size = (env.workdir / "beat").stat().st_size
    await asyncio.sleep(0.3)
    assert (env.workdir / "beat").stat().st_size == size


async def test_failure_is_reported_as_an_event_and_raised(env: Env) -> None:
    async def script(run: FakeRun) -> str:
        raise RunError("model exploded")

    pipeline = await env.pipeline(await env.agent("a"))
    env.sdk.script(script)
    with pytest.raises(RunError, match="model exploded"):
        await env.runtime.run_step(env.session, pipeline, 1, **env.args())
    assert env.types() == ["step.start", "step.error"]
    assert env.events[-1].data["error"] == "model exploded"


# --------------------------------------------------------------------------- pipelines


async def test_pipeline_passes_output_on_and_completes(env: Env) -> None:
    pipeline = await env.pipeline(await env.agent("a"), await env.agent("b"))
    env.sdk.script("from a", "from b")
    result = await env.runtime.run_pipeline(env.session, pipeline, **env.args())
    assert (result.status, result.next_position) == ("completed", None)
    assert [s.output for s in result.steps] == ["from a", "from b"]
    assert env.sdk.runs[1].prompt == "Do it\n\nfrom a"


async def test_pipeline_pauses_at_a_gate_and_resumes(env: Env) -> None:
    pipeline = await env.pipeline(await env.agent("a"), await env.agent("b"), gates=(1, 2))
    env.sdk.script("from a", "from b")
    first = await env.runtime.run_pipeline(env.session, pipeline, **env.args())
    assert (first.status, first.next_position, len(first.steps)) == ("paused", 2, 1)
    second = await env.runtime.run_pipeline(
        env.session, pipeline, **env.args(start_at=2, previous_output=first.steps[0].output)
    )
    assert env.sdk.runs[1].prompt == "Do it\n\nfrom a"
    # the last step also waits for approval, but nothing comes after it
    assert (second.status, second.next_position) == ("paused", None)


async def test_cancelled_pipeline_returns_the_finished_steps(env: Env) -> None:
    cancel = asyncio.Event()

    async def cancel_then_hang(run: FakeRun) -> str:
        cancel.set()
        await asyncio.sleep(30)
        return ""

    pipeline = await env.pipeline(await env.agent("a"), await env.agent("b"))
    env.sdk.script("from a", cancel_then_hang)
    result = await env.runtime.run_pipeline(env.session, pipeline, **env.args(cancel_event=cancel))
    assert (result.status, result.next_position) == ("cancelled", 2)
    assert [s.output for s in result.steps] == ["from a"]


async def test_failed_pipeline_error_carries_the_finished_steps(env: Env) -> None:
    broken = await env.agent("b")
    broken.enabled = False
    pipeline = await env.pipeline(await env.agent("a"), broken)
    env.sdk.script("from a")
    with pytest.raises(RunError, match=r"(?s)Step 2 failed: .*Agent 'b' is disabled") as exc:
        await env.runtime.run_pipeline(env.session, pipeline, **env.args())
    assert [s.output for s in exc.value.steps] == ["from a"]
    assert isinstance(exc.value.__cause__, ConfigError)


async def test_pipeline_without_steps_is_not_found(env: Env) -> None:
    with pytest.raises(NotFound, match="has no step"):
        await env.runtime.run_pipeline(env.session, await env.pipeline(), **env.args())
