"""A default runtime, so that an app can configure CAM once and then call `cam.run_step(...)`.

Apps that prefer explicit objects can use Runtime and DbSecretBackend directly instead.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from cam import spec, tools
from cam._client import SdkClient
from cam.errors import ConfigError, Issue
from cam.runtime import PipelineResult, Runtime, StepResult
from cam.secrets import DbSecretBackend
from cam.tools import ToolRegistry


@dataclass
class _Default:
    secrets: DbSecretBackend
    registry: ToolRegistry
    options: dict[str, Any]
    runtime: Runtime | None = None  # started on first use
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_default: _Default | None = None


def configure(
    *,
    secret_keys: str | list[str],
    registry: ToolRegistry | None = None,
    sdk: SdkClient | None = None,
    script_env: Mapping[str, str] | None = None,
    step_timeout_s: float = 3600,
) -> None:
    """Set up the default runtime. Copilot is started when the first agent runs.

    `secret_keys` are Fernet keys, newest first (a list, or comma-separated). `registry` defaults to
    the tools registered with @cam.tool. See Runtime for the other options.
    """
    global _default
    if _default is not None and _default.runtime is not None:
        raise ConfigError("CAM is already running: call cam.shutdown() first")
    _default = _Default(
        secrets=DbSecretBackend(secret_keys),
        registry=registry if registry is not None else tools.registry,
        options={"sdk": sdk, "script_env": script_env, "step_timeout_s": step_timeout_s},
    )


async def shutdown() -> None:
    """Stop Copilot and forget the configuration. Call it when the app stops."""
    global _default
    default, _default = _default, None
    if default is not None and default.runtime is not None:
        await default.runtime.__aexit__(None, None, None)


def secret_backend() -> DbSecretBackend:
    """The configured secrets backend, e.g. for cam.mcp.discover_tools()."""
    return _configured().secrets


async def validate_agent(session: AsyncSession, agent_id: uuid.UUID) -> list[Issue]:
    """Everything that is wrong with an agent's configuration. Empty means it can run."""
    default = _configured()
    return await spec.validate_agent(session, default.secrets, default.registry, agent_id)


async def run_step(session: AsyncSession, pipeline_id: uuid.UUID, position: int, **kwargs: Any) -> StepResult:
    """See Runtime.run_step."""
    return await (await _runtime()).run_step(session, pipeline_id, position, **kwargs)


async def run_pipeline(session: AsyncSession, pipeline_id: uuid.UUID, **kwargs: Any) -> PipelineResult:
    """See Runtime.run_pipeline."""
    return await (await _runtime()).run_pipeline(session, pipeline_id, **kwargs)


async def run_agent(session: AsyncSession, agent_id: uuid.UUID, **kwargs: Any) -> StepResult:
    """See Runtime.run_agent."""
    return await (await _runtime()).run_agent(session, agent_id, **kwargs)


def _configured() -> _Default:
    if _default is None:
        raise ConfigError("CAM is not configured: call cam.configure() first")
    return _default


async def _runtime() -> Runtime:
    default = _configured()
    async with default.lock:
        if default.runtime is None:
            runtime = Runtime(secrets=default.secrets, registry=default.registry, **default.options)
            await runtime.__aenter__()
            default.runtime = runtime
        return default.runtime
