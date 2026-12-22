"""Every error CAM raises on purpose derives from CamError."""

from __future__ import annotations


class CamError(Exception):
    """Base class for all CAM errors."""


class NotFound(CamError):
    """A requested object does not exist."""


class SecretError(CamError):
    """A secret is missing, unreadable or misconfigured. Messages never contain secret values."""


class SecretNotFound(SecretError, NotFound):
    """No secret with that name is stored."""


class ConfigError(CamError):
    """The stored configuration (agents, prompts, ...) cannot be used as it is."""


class ToolError(CamError):
    """A custom tool is declared or registered incorrectly."""


class McpError(CamError):
    """An MCP server could not be reached or did not answer properly."""


class ScriptError(CamError):
    """A script cannot be started."""
