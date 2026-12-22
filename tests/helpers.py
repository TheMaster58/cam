"""Shared builders for tests that do not need a database."""

from __future__ import annotations

import uuid
from typing import Any

from cam.spec import AgentSpec, SessionSpec


def agent_spec(name: str = "main", **kwargs: Any) -> AgentSpec:
    defaults: dict[str, Any] = {
        "display_name": None,
        "description": None,
        "prompt": f"You are {name}.",
        "prompt_version_id": uuid.uuid4(),
        "model": None,
        "reasoning_effort": None,
        "infer": True,
        "custom_tools": [],
        "mcp_tool_names": [],
        "builtin_tools": [],
        "mcp_servers": [],
        "skills": [],
    }
    return AgentSpec(name=name, **{**defaults, **kwargs})


def session_spec(main: AgentSpec | None = None, *subagents: AgentSpec, **servers: Any) -> SessionSpec:
    return SessionSpec(main or agent_spec(), list(subagents), servers, {}, [])
