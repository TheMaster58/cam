"""Adapter to the Copilot SDK. This is the only module that imports `copilot`.

The behaviour it relies on is recorded in docs/sdk-notes.md.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any

from copilot import CopilotClient, define_tool
from copilot.rpc import PermissionDecisionReject
from copilot.session import PermissionHandler
from copilot.tools import Tool, ToolInvocation
from pydantic import BaseModel

from cam._client import TokenProvider
from cam.context import RunContext
from cam.errors import AuthError, Cancelled, RunError
from cam.events import Event
from cam.spec import AgentSpec, SessionSpec
from cam.tools import RegisteredTool

logger = logging.getLogger(__name__)

RunTool = Callable[[RegisteredTool, BaseModel, str | None], Awaitable[str]]

_TOKEN_LIFETIME_S = 28_800  # the SDK wants more than an hour; it asks again when it needs a new one
_SHUTDOWN_S = 10


class CopilotSdkClient:
    """Runs sessions on one Copilot runtime process, which can serve many of them at once."""

    def __init__(self, client: CopilotClient | None = None) -> None:
        self._client = client or CopilotClient(mode="coding-agent")

    async def start(self) -> None:
        await self._client.start()

    async def stop(self) -> None:
        await self._client.stop()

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
        events = EventMapper(spec.main.name, on_event)

        async def run_tool(tool: RegisteredTool, params: BaseModel, agent_id: str | None) -> str:
            return await tool.bind(ctx_factory(events.agent_name(agent_id)))(params)

        # The SDK writes session state here, and may still hold a file open when we are done.
        with tempfile.TemporaryDirectory(prefix="cam-copilot-", ignore_cleanup_errors=True) as config_dir:
            kwargs = to_session_kwargs(
                spec, workdir=workdir, config_dir=Path(config_dir), skills_dir=skills_dir, run_tool=run_tool
            )
            session = await self._create_session(kwargs, token_provider)
            try:
                session.on(events)
                return await _send(session, prompt, cancel, timeout_s)
            finally:
                await _quietly(session.disconnect(), "disconnect")

    async def _create_session(self, kwargs: dict[str, Any], token_provider: TokenProvider | None) -> Any:
        provider_errors: list[Exception] = []
        if token_provider is not None:
            kwargs["github"] = {"token_provider": _sdk_token_provider(token_provider, provider_errors)}
        try:
            return await self._client.create_session(**kwargs)
        except Exception as exc:
            if provider_errors:
                raise AuthError(f"Could not get a GitHub token: {provider_errors[0]}") from provider_errors[0]
            if "token validation failed" in str(exc) or "not signed in" in str(exc):
                raise AuthError(f"GitHub Copilot rejected the user's token: {exc}") from exc
            raise RunError(f"Copilot session could not be created: {exc}") from exc


async def _send(session: Any, prompt: str, cancel: asyncio.Event, timeout_s: float) -> str:
    sending = asyncio.create_task(session.send_and_wait(prompt, timeout=timeout_s))
    cancelled = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait({sending, cancelled}, return_when=asyncio.FIRST_COMPLETED)
        if not sending.done():
            raise Cancelled("The run was cancelled")
        response = sending.result()
        return (response.data.content or "") if response is not None else ""
    except TimeoutError:
        # The SDK only stops waiting; the agent would keep working.
        await _quietly(session.abort(), "abort")
        raise RunError(f"The agent did not finish within {timeout_s:g}s") from None
    except (Cancelled, asyncio.CancelledError):
        await _quietly(session.abort(), "abort")
        raise
    except Exception as exc:
        raise RunError(f"Copilot session failed: {exc}") from exc
    finally:
        for task in (sending, cancelled):
            task.cancel()
        await asyncio.gather(sending, cancelled, return_exceptions=True)


async def _quietly(action: Awaitable[Any], what: str) -> None:
    """Clean-up that must neither hang nor hide the real result."""
    try:
        async with asyncio.timeout(_SHUTDOWN_S):
            await action
    except Exception:
        logger.warning("Copilot session: %s failed", what, exc_info=True)


def _sdk_token_provider(provider: TokenProvider, errors: list[Exception]) -> Callable[[Any], Awaitable[Any]]:
    async def provide(request: Any) -> dict[str, Any]:
        reason = request["reason"]
        try:
            token = await provider(str(getattr(reason, "value", reason)))
        except Exception as exc:
            logger.warning("token_provider failed", exc_info=True)
            errors.append(exc)
            return {"kind": "cancelled"}
        return {"kind": "token", "accessToken": token, "expiresIn": _TOKEN_LIFETIME_S}

    return provide


# --------------------------------------------------------------------------- session arguments


def to_session_kwargs(
    spec: SessionSpec, *, workdir: Path, config_dir: Path, skills_dir: Path | None, run_tool: RunTool
) -> dict[str, Any]:
    """Arguments for create_session.

    The allow-list holds what any of the agents may use. What only sub-agents may use is then hidden
    from the main agent: custom tools by explicit exposure, the others by `excluded_tools`.
    """
    main, agents = spec.main, [spec.main, *spec.subagents]
    custom = {t.name: t for a in agents for t in a.custom_tools}
    main_custom = {t.name for t in main.custom_tools}
    mcp = _unique(name for a in agents for name in a.mcp_tool_names)
    builtin = _unique(name for a in agents for name in a.builtin_tools)
    for_main = {*main.mcp_tool_names, *main.builtin_tools}

    kwargs: dict[str, Any] = {
        "system_message": {"mode": "append", "content": main.prompt},  # keeps the SDK's own guardrails
        "working_directory": str(workdir),
        # Isolation: nothing from the host user's own Copilot setup may reach the session.
        "config_directory": str(config_dir),
        "enable_config_discovery": False,
        "instructions": {"skip_custom_instructions": True},
        "events": {"streaming": True},
        "permissions": {"on_request": permission_handler(workdir, skills_dir)},
        "mcp": {
            "servers": {name: spec.mcp_servers[name] for name in main.mcp_servers},
            "disabled_servers": ["github-mcp-server"],
        },
        "tools": {
            "definitions": [_sdk_tool(t, name in main_custom, run_tool) for name, t in custom.items()],
            "available_tools": [
                *(f"custom:{name}" for name in custom),
                *(f"mcp:{name}" for name in mcp),
                *(f"builtin:{name}" for name in builtin),
            ],
        },
        "agents": {
            "definitions": [_subagent(a, spec.mcp_servers) for a in spec.subagents],
            "included_builtin_agents": [],  # e.g. "general-purpose", which nobody configured
            "default": {"excluded_tools": [name for name in (*mcp, *builtin) if name not in for_main]},
        },
    }
    if main.model:
        kwargs["model"] = main.model
    if main.reasoning_effort:
        kwargs["inference"] = {"reasoning_effort": main.reasoning_effort}
    if skills_dir is not None:
        kwargs["skills"] = {"directories": [str(skills_dir)]}
    return kwargs


def _subagent(agent: AgentSpec, servers: dict[str, dict[str, Any]]) -> dict[str, Any]:
    config: dict[str, Any] = {
        "name": agent.name,
        "prompt": agent.prompt,
        # Always a list: leaving `tools` out would give the sub-agent every tool.
        "tools": [*(t.name for t in agent.custom_tools), *agent.mcp_tool_names, *agent.builtin_tools],
        "mcp_servers": {name: servers[name] for name in agent.mcp_servers},
        "skills": [s.name for s in agent.skills],
        "infer": agent.infer,
    }
    for key in ("display_name", "description", "model", "reasoning_effort"):
        if value := getattr(agent, key):
            config[key] = value
    return config


def _sdk_tool(tool: RegisteredTool, for_main: bool, run_tool: RunTool) -> Tool:
    async def handler(params: Any, invocation: ToolInvocation) -> str:
        return await run_tool(tool, params, invocation.agent_id)

    return define_tool(
        tool.name,
        description=tool.description,
        handler=handler,
        params_type=tool.params_model,
        exposure="automatic" if for_main else "explicit",
    )


def _unique(names: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(names))


# --------------------------------------------------------------------------- permissions


def permission_handler(workdir: Path, skills_dir: Path | None) -> Callable[[Any, Any], Any]:
    """Keeps the file tools inside `workdir`; without this they can reach the whole disk.

    Everything else is approved, because the allow-lists already decide which tools exist. Note that
    an agent with the `shell` group, a script or a custom tool is not confined by this.
    """
    writable = [workdir.resolve()]
    readable = [*writable, *([skills_dir.resolve()] if skills_dir else [])]

    def decide(request: Any, invocation: Any) -> Any:
        if request.kind in ("read", "write"):
            roots = readable if request.kind == "read" else writable
            for path in _requested_paths(request):
                resolved = (workdir / path).resolve()  # an absolute path replaces workdir
                if not any(resolved.is_relative_to(root) for root in roots):
                    return PermissionDecisionReject(feedback=f"{path} is outside the working directory")
        return PermissionHandler.approve_all(request, invocation)

    return decide


def _requested_paths(request: Any) -> list[str]:
    if request.kind == "read":
        paths = [request.path, request.resolved_path]
    else:
        paths = [request.file_name, request.resolved_path]
        for edit in request.file_edits or []:
            paths += [side.path for side in (edit.before, edit.after) if side is not None]
    return [p for p in paths if p]


# --------------------------------------------------------------------------- events


class EventMapper:
    """Translates SDK events to cam.Event, and knows which agent each one belongs to."""

    def __init__(self, main_agent: str, emit: Callable[[Event], None]) -> None:
        self._main = main_agent
        self._emit = emit
        self._agents: dict[str, str] = {}  # sub-agent instance id -> name
        self._tools: dict[str, str] = {}  # tool call id -> tool name

    def agent_name(self, agent_id: str | None) -> str:
        return self._agents.get(agent_id, agent_id) if agent_id else self._main

    def __call__(self, event: Any) -> None:
        type_ = str(getattr(event.type, "value", event.type))
        data: dict[str, Any] = event.data.to_dict() if hasattr(event.data, "to_dict") else {}
        if type_ == "subagent.started" and event.agent_id:
            self._agents[event.agent_id] = data["agentName"]
        cam_type, cam_data = self._translate(type_, data)
        self._emit(Event(cam_type, self.agent_name(event.agent_id), cam_data))

    def _translate(self, type_: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        match type_:
            case "assistant.message_delta":
                return "message.delta", {"text": data.get("deltaContent", "")}
            case "assistant.message":
                return "message", {"text": data.get("content", "")}
            case "assistant.reasoning_delta":
                return "reasoning.delta", {"text": data.get("deltaContent", "")}
            case "tool.execution_start":
                call_id, tool = data["toolCallId"], data["toolName"]
                self._tools[call_id] = tool
                return "tool.start", {"id": call_id, "tool": tool, "arguments": data.get("arguments")}
            case "tool.execution_complete":
                call_id = data["toolCallId"]
                call = {"id": call_id, "tool": self._tools.pop(call_id, None)}
                if data.get("success"):
                    return "tool.end", {**call, "result": (data.get("result") or {}).get("content")}
                return "tool.error", {**call, "error": (data.get("error") or {}).get("message")}
            case "subagent.started":
                return "subagent.start", {}
            case "subagent.completed" | "subagent.failed":
                return "subagent.end", {"success": type_ == "subagent.completed", **data}
            case "skill.invoked":
                return "skill.invoked", {"name": data.get("name")}
            case "assistant.usage":
                return "usage", data
            case "session.error":
                return "error", {"message": data.get("message")}
            case "session.idle":
                return "idle", {}
        return f"sdk.{type_}", data
