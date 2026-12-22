"""Runs agents, pipeline steps and pipelines.

CAM keeps no state between calls: the app stores results and decides when to go on, so a pipeline
that waits for approval can be resumed days later by another process.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Self

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cam import tools
from cam._client import SdkClient, TokenProvider
from cam.context import RunContext
from cam.db.models import PipelineStep
from cam.errors import CamError, Cancelled, ConfigError, NotFound, RunError
from cam.events import Event
from cam.secrets import SecretBackend
from cam.skills import materialize
from cam.spec import SessionSpec, build_session_spec
from cam.tools import ToolRegistry
from cam.workspace import Change, diff, load_ignore, snapshot

logger = logging.getLogger(__name__)

OnEvent = Callable[[Event], Awaitable[None]]

_FEEDBACK = "\n\nReviewer feedback on your previous attempt (address all of it):\n"


@dataclass(frozen=True)
class StepResult:
    position: int | None  # None when the agent ran without a pipeline
    step_name: str | None
    agent: str
    output: str  # the agent's final message
    prompt_version_ids: dict[str, str]  # agent name -> prompt version used
    changed_files: dict[str, Change]
    requires_approval: bool
    next_position: int | None  # None after the last step
    duration_ms: int


@dataclass(frozen=True)
class PipelineResult:
    status: Literal["completed", "paused", "cancelled"]
    steps: list[StepResult]
    next_position: int | None  # where to resume; None if no step is left


class Runtime:
    """Use one per process, as an async context manager. It can run many steps at the same time.

    `script_env` is what scripts attached to agents see in their environment, besides basics like
    PATH. `step_timeout_s` limits each step.

    The database session passed to a run is only read at its start, but its transaction stays open
    until the caller ends it. Pass one that is not shared with other work.
    """

    def __init__(
        self,
        *,
        secrets: SecretBackend,
        registry: ToolRegistry | None = None,
        sdk: SdkClient | None = None,
        script_env: Mapping[str, str] | None = None,
        step_timeout_s: float = 3600,
    ) -> None:
        if sdk is None:
            from cam._sdk import CopilotSdkClient  # imported only when needed: it is slow to load

            sdk = CopilotSdkClient()
        self._sdk = sdk
        self._secrets = secrets
        self._registry = registry if registry is not None else tools.registry
        self._script_env = script_env or {}
        self._timeout_s = step_timeout_s

    async def __aenter__(self) -> Self:
        await self._sdk.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._sdk.stop()

    async def run_step(
        self,
        session: AsyncSession,
        pipeline_id: uuid.UUID,
        position: int,
        *,
        input: str,
        workdir: Path,
        previous_output: str | None = None,
        feedback: str | None = None,
        token_provider: TokenProvider | None = None,
        on_event: OnEvent | None = None,
        extras: Mapping[str, Any] | None = None,
        cancel_event: asyncio.Event | None = None,
        run_id: str | None = None,
    ) -> StepResult:
        """Run one step. `feedback` is for running it again after a review.

        Without a `token_provider`, Copilot uses the login of the user running this process.
        Raises Cancelled, ConfigError, or RunError.
        """
        steps = await _load_steps(session, pipeline_id)
        step = next((s for s in steps if s.position == position), None)
        if step is None:
            raise NotFound(f"Pipeline {pipeline_id} has no step {position}")
        prompt = _fill_template(step.input_template, input=input, previous=previous_output or "")
        if feedback:
            prompt += _FEEDBACK + feedback
        return await self._run(
            session,
            step.agent_id,
            prompt,
            step=step,
            next_position=next((s.position for s in steps if s.position > position), None),
            workdir=workdir,
            token_provider=token_provider,
            on_event=on_event,
            extras=extras,
            cancel_event=cancel_event,
            run_id=run_id,
        )

    async def run_agent(
        self,
        session: AsyncSession,
        agent_id: uuid.UUID,
        *,
        prompt: str,
        workdir: Path,
        token_provider: TokenProvider | None = None,
        on_event: OnEvent | None = None,
        extras: Mapping[str, Any] | None = None,
        cancel_event: asyncio.Event | None = None,
        run_id: str | None = None,
    ) -> StepResult:
        """Run an agent on its own, without a pipeline."""
        return await self._run(
            session,
            agent_id,
            prompt,
            step=None,
            next_position=None,
            workdir=workdir,
            token_provider=token_provider,
            on_event=on_event,
            extras=extras,
            cancel_event=cancel_event,
            run_id=run_id,
        )

    async def run_pipeline(
        self,
        session: AsyncSession,
        pipeline_id: uuid.UUID,
        *,
        input: str,
        workdir: Path,
        start_at: int = 1,
        previous_output: str | None = None,
        token_provider: TokenProvider | None = None,
        on_event: OnEvent | None = None,
        extras: Mapping[str, Any] | None = None,
        cancel_event: asyncio.Event | None = None,
        run_id: str | None = None,
    ) -> PipelineResult:
        """Run steps until one requires approval ("paused") or none is left.

        To resume, call it again with start_at=next_position and the last output as previous_output.
        If a step fails, the RunError has the results of the steps before it.
        """
        positions = [s.position for s in await _load_steps(session, pipeline_id)]
        position = next((p for p in positions if p >= start_at), None)
        if position is None:
            raise NotFound(f"Pipeline {pipeline_id} has no step {start_at}")
        results: list[StepResult] = []
        while position is not None:
            try:
                result = await self.run_step(
                    session,
                    pipeline_id,
                    position,
                    input=input,
                    workdir=workdir,
                    previous_output=previous_output,
                    token_provider=token_provider,
                    on_event=on_event,
                    extras=extras,
                    cancel_event=cancel_event,
                    run_id=run_id,
                )
            except Cancelled:
                return PipelineResult("cancelled", results, position)
            except CamError as exc:
                raise RunError(f"Step {position} failed: {exc}", results) from exc
            results.append(result)
            if result.requires_approval:
                return PipelineResult("paused", results, result.next_position)
            position, previous_output = result.next_position, result.output
        return PipelineResult("completed", results, None)

    async def _run(
        self,
        session: AsyncSession,
        agent_id: uuid.UUID,
        prompt: str,
        *,
        step: PipelineStep | None,
        next_position: int | None,
        workdir: Path,
        token_provider: TokenProvider | None,
        on_event: OnEvent | None,
        extras: Mapping[str, Any] | None,
        cancel_event: asyncio.Event | None,
        run_id: str | None,
    ) -> StepResult:
        started = time.monotonic()
        workdir = _existing_dir(workdir)
        spec = await build_session_spec(
            session, self._secrets, self._registry, agent_id, script_env=self._script_env
        )
        position, name = (step.position, step.name) if step else (None, None)
        about = {"position": position, "step": name}

        async with _event_stream(on_event) as send, _stop_signal(cancel_event) as stop:

            def emit(type: str, data: dict[str, Any], agent: str = spec.main.name) -> None:
                send(Event(type, agent, data))

            def context(agent: str) -> RunContext:
                async def emit_for_tool(type: str, data: dict[str, Any]) -> None:
                    emit(type, data, agent)

                return RunContext(run_id, position, agent, workdir, extras or {}, emit_for_tool, stop)

            emit("step.start", {**about, "warnings": [w.message for w in spec.warnings]})
            try:
                ignore = await asyncio.to_thread(load_ignore, workdir)
                before = await asyncio.to_thread(snapshot, workdir, ignore)
                with _skills_on_disk(spec) as skills_dir:
                    output = await self._sdk.run(
                        spec,
                        prompt,
                        workdir=workdir,
                        skills_dir=skills_dir,
                        token_provider=token_provider,
                        on_event=send,
                        cancel=stop,
                        ctx_factory=context,
                        timeout_s=self._timeout_s,
                    )
                changed = diff(before, await asyncio.to_thread(snapshot, workdir, ignore))
            except (Cancelled, asyncio.CancelledError):
                emit("step.cancelled", about)
                raise
            except Exception as exc:
                emit("step.error", {**about, "error": str(exc)})
                raise
            result = StepResult(
                position=position,
                step_name=name,
                agent=spec.main.name,
                output=output,
                prompt_version_ids=spec.prompt_version_ids,
                changed_files=changed,
                requires_approval=step.requires_approval if step else False,
                next_position=next_position,
                duration_ms=round((time.monotonic() - started) * 1000),
            )
            emit("step.end", {**about, "changed_files": changed, "duration_ms": result.duration_ms})
            return result


async def _load_steps(session: AsyncSession, pipeline_id: uuid.UUID) -> list[PipelineStep]:
    result = await session.scalars(
        select(PipelineStep)
        .where(PipelineStep.pipeline_id == pipeline_id)
        .order_by(PipelineStep.position)
        .execution_options(populate_existing=True)
    )
    return list(result)


def _existing_dir(path: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_dir():
        raise ConfigError(f"Working directory {resolved} is not a directory")
    return resolved


def _fill_template(template: str, **values: str) -> str:
    """Not str.format: templates may contain other braces, e.g. JSON."""
    return re.sub(r"\{(input|previous)\}", lambda m: values[m[1]], template)


@contextlib.contextmanager
def _skills_on_disk(spec: SessionSpec) -> Iterator[Path | None]:
    skills = {s.name: s for agent in (spec.main, *spec.subagents) for s in agent.skills}
    if not skills:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="cam-skills-", ignore_cleanup_errors=True) as root:
        yield materialize(skills.values(), Path(root).resolve())


@contextlib.asynccontextmanager
async def _event_stream(on_event: OnEvent | None) -> AsyncIterator[Callable[[Event], None]]:
    """Delivers events in order, one at a time, without making the agent wait for the app.

    All events have been delivered when the context ends.
    """
    queue: asyncio.Queue[Event | None] = asyncio.Queue()

    async def deliver() -> None:
        while (event := await queue.get()) is not None:
            if on_event is not None:
                try:
                    await on_event(event)
                except Exception:
                    logger.exception("on_event failed for %s; the run goes on", event.type)

    task = asyncio.create_task(deliver())
    try:
        yield queue.put_nowait
    finally:
        queue.put_nowait(None)
        await task


@contextlib.asynccontextmanager
async def _stop_signal(cancel_event: asyncio.Event | None) -> AsyncIterator[asyncio.Event]:
    """Set when the app cancels, and also when the step ends for any other reason.

    So a tool or script that is still running then, e.g. after a timeout, stops as well.
    """
    stop = asyncio.Event()

    async def forward(event: asyncio.Event) -> None:
        await event.wait()
        stop.set()

    task = asyncio.create_task(forward(cancel_event)) if cancel_event is not None else None
    try:
        yield stop
    finally:
        stop.set()
        if task is not None:
            task.cancel()
