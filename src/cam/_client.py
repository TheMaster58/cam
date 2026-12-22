"""The seam between CAM's runtime and the Copilot SDK. cam.testing has a fake implementation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from cam.context import RunContext
from cam.events import Event
from cam.spec import SessionSpec

TokenProvider = Callable[[str], Awaitable[str]]
"""Called with the reason ("initial", "refresh", ...); returns the user's GitHub token."""


class SdkClient(Protocol):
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
        """Run one session and return the agent's final message. Raises Cancelled or RunError."""
        ...
