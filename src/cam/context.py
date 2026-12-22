"""What a custom tool gets to know about the run it is called from."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class RunContext:
    run_id: str | None
    step_position: int | None  # None when an agent runs outside a pipeline
    agent_name: str
    workdir: Path
    extras: Mapping[str, Any]  # supplied by the app: clients, ids, ...
    _emit: Callable[[str, dict[str, Any]], Awaitable[None]]
    _cancel: asyncio.Event

    async def emit(self, type: str, data: dict[str, Any]) -> None:
        """Send a progress event to the app's on_event callback."""
        await self._emit(type, data)

    @property
    def cancelled(self) -> bool:
        """True once the app cancelled the run. Long-running tools should check this and stop."""
        return self._cancel.is_set()
