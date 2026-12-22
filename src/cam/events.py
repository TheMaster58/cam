"""What an app's on_event callback receives while an agent runs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True)
class Event:
    """Types and their data:

    step.start, step.end, step.error, step.cancelled   {"position", "step", ...}
    message.delta, message, reasoning.delta            {"text"}
    tool.start   {"id", "tool", "arguments"}
    tool.end     {"id", "tool", "result"}
    tool.error   {"tool", "error", ...}
    subagent.start, subagent.end                       {"success", ...} at the end
    skill.invoked {"name"}, usage {...}, error {"message"}, idle {}

    plus whatever custom tools send with ctx.emit(), and other Copilot events as "sdk.<type>".
    """

    type: str
    agent: str  # name of the agent or sub-agent it is about
    data: dict[str, Any] = field(default_factory=dict)
    ts: datetime = field(default_factory=lambda: datetime.now(UTC))
