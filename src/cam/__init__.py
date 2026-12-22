"""CAM: Copilot Agent Manager.

Everything listed in __all__ is the public API. Other modules may change without notice.
"""

__version__ = "0.1.0"

from cam import builtins, mcp, prompts, secrets, workspace
from cam.config import (
    configure,
    run_agent,
    run_pipeline,
    run_step,
    secret_backend,
    shutdown,
    validate_agent,
)
from cam.context import RunContext
from cam.db import Base, create_engine, migrate, models, sessionmaker
from cam.errors import (
    AuthError,
    CamError,
    Cancelled,
    ConfigError,
    Issue,
    McpError,
    NotFound,
    RunError,
    ScriptError,
    SecretError,
    SecretNotFound,
    ToolError,
)
from cam.events import Event
from cam.runtime import PipelineResult, Runtime, StepResult
from cam.secrets import DbSecretBackend, SecretBackend
from cam.tools import ToolRegistry, registry, tool

__all__ = [
    "AuthError",
    "Base",
    "CamError",
    "Cancelled",
    "ConfigError",
    "DbSecretBackend",
    "Event",
    "Issue",
    "McpError",
    "NotFound",
    "PipelineResult",
    "RunContext",
    "RunError",
    "Runtime",
    "ScriptError",
    "SecretBackend",
    "SecretError",
    "SecretNotFound",
    "StepResult",
    "ToolError",
    "ToolRegistry",
    "builtins",
    "configure",
    "create_engine",
    "mcp",
    "migrate",
    "models",
    "prompts",
    "registry",
    "run_agent",
    "run_pipeline",
    "run_step",
    "secret_backend",
    "secrets",
    "sessionmaker",
    "shutdown",
    "tool",
    "validate_agent",
    "workspace",
]
