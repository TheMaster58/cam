"""Every error CAM raises on purpose derives from CamError."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal


class CamError(Exception):
    """Base class for all CAM errors."""


class NotFound(CamError):
    """A requested object does not exist."""


class SecretError(CamError):
    """A secret is missing, unreadable or misconfigured. Messages never contain secret values."""


class SecretNotFound(SecretError, NotFound):
    """No secret with that name is stored."""


@dataclass(frozen=True)
class Issue:
    """One problem in an agent's configuration."""

    severity: Literal["error", "warning"]  # an error stops the agent from running
    agent: str
    message: str


class ConfigError(CamError):
    """The stored configuration (agents, prompts, ...) cannot be used as it is."""

    def __init__(self, message: str, issues: Sequence[Issue] = ()) -> None:
        super().__init__(message)
        self.issues = list(issues)


class ToolError(CamError):
    """A custom tool is declared or registered incorrectly."""


class McpError(CamError):
    """An MCP server could not be reached or did not answer properly."""


class ScriptError(CamError):
    """A script cannot be started."""
