"""A fake Copilot, so apps can test their agents' tools and orchestration without network or cost.

sdk = FakeSdkClient()
runtime = Runtime(secrets=..., sdk=sdk)

async def writer(run: FakeRun) -> str:
    await run.call_tool("call_api", {"path": "/orders"})
    run.write_file("orders.feature", "...")
    return "Wrote one feature"

sdk.script(writer, "Looks good")  # first run, second run
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cam._client import TokenProvider
from cam.context import RunContext
from cam.errors import Cancelled
from cam.events import Event
from cam.spec import SessionSpec


@dataclass
class FakeRun:
    """One session: what CAM passed in, and what the scripted agent can do."""

    spec: SessionSpec
    prompt: str
    workdir: Path
    skills_dir: Path | None
    token_provider: TokenProvider | None
    _on_event: Callable[[Event], None] = field(repr=False)
    _ctx_factory: Callable[[str], RunContext] = field(repr=False)

    def emit(self, type: str, data: dict[str, Any] | None = None, *, agent: str | None = None) -> None:
        self._on_event(Event(type, agent or self.spec.main.name, data or {}))

    def write_file(self, path: str, content: str) -> None:
        file = self.workdir / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")

    async def call_tool(self, name: str, params: dict[str, Any], *, agent: str | None = None) -> str:
        """Call a custom tool as the main agent, or as the sub-agent named `agent`."""
        agent = agent or self.spec.main.name
        spec = next((a for a in (self.spec.main, *self.spec.subagents) if a.name == agent), None)
        if spec is None:
            raise AssertionError(f"There is no agent '{agent}' in this session")
        tool = next((t for t in spec.custom_tools if t.name == name), None)
        if tool is None:
            raise AssertionError(f"Agent '{agent}' has no custom tool '{name}'")
        return await tool.bind(self._ctx_factory(agent))(tool.params_model.model_validate(params))


Script = str | Callable[[FakeRun], Awaitable[str]]


class FakeSdkClient:
    """Plays one script per run. A script is the final message, or a function that returns it."""

    def __init__(self) -> None:
        self.runs: list[FakeRun] = []
        self._scripts: list[Script] = []

    def script(self, *scripts: Script) -> None:
        self._scripts += scripts

    async def start(self) -> None: ...
    async def stop(self) -> None: ...

    async def run(
        self,
        spec: SessionSpec,
        prompt: str,
        *,
        workdir: Path,
        skills_dir: Path | None,
        token_provider: TokenProvider | None,
        on_event: Callable[[Event], None],
        cancel: asyncio.Event,
        ctx_factory: Callable[[str], RunContext],
        timeout_s: float,
    ) -> str:
        run = FakeRun(spec, prompt, workdir, skills_dir, token_provider, on_event, ctx_factory)
        self.runs.append(run)
        if not self._scripts:
            raise AssertionError("FakeSdkClient has no script left for this run")
        script = self._scripts.pop(0)
        if isinstance(script, str):
            return script

        async def play() -> str:
            return await script(run)

        playing = asyncio.create_task(play())
        cancelled = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait({playing, cancelled}, return_when=asyncio.FIRST_COMPLETED)
            if cancelled.done():
                raise Cancelled("The run was cancelled")
            return await playing
        finally:
            for task in (playing, cancelled):
                task.cancel()
            await asyncio.gather(playing, cancelled, return_exceptions=True)
