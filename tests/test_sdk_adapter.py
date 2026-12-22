# ruff: noqa: ASYNC109  (the SDK has a `timeout` parameter)
"""The Copilot SDK adapter, without network: argument mapping, permissions, events and shutdown."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from copilot.session_events import PermissionRequestRead, PermissionRequestWrite
from copilot.tools import ToolInvocation
from pydantic import BaseModel

from cam._sdk import CopilotSdkClient, EventMapper, permission_handler, to_session_kwargs
from cam.context import RunContext
from cam.db.models import Skill
from cam.errors import AuthError, Cancelled, RunError
from cam.events import Event
from cam.spec import SessionSpec
from cam.tools import RegisteredTool
from tests.helpers import agent_spec, session_spec


class NoParams(BaseModel):
    pass


async def whoami(params: NoParams, ctx: RunContext) -> str:
    return ctx.agent_name


def registered(name: str) -> RegisteredTool:
    return RegisteredTool(name, f"{name} tool", NoParams, whoami)


# --------------------------------------------------------------------------- session arguments


def kwargs_for(spec: SessionSpec, skills_dir: Path | None = None) -> dict[str, Any]:
    result = to_session_kwargs(
        spec,
        workdir=Path("/w"),
        config_dir=Path("/c"),
        skills_dir=skills_dir,
        run_tool=lambda tool, params, agent_id: whoami(params, None),  # type: ignore[arg-type]
    )
    result.pop("permissions")
    return result


def test_minimal_agent_is_isolated_and_gets_no_tools() -> None:
    assert kwargs_for(session_spec()) == {
        "system_message": {"mode": "append", "content": "You are main."},
        "working_directory": str(Path("/w")),
        "config_directory": str(Path("/c")),
        "enable_config_discovery": False,
        "instructions": {"skip_custom_instructions": True},
        "events": {"streaming": True},
        "mcp": {"servers": {}, "disabled_servers": ["github-mcp-server"]},
        "tools": {"definitions": [], "available_tools": []},
        "agents": {"definitions": [], "included_builtin_agents": [], "default": {"excluded_tools": []}},
    }


def test_full_session() -> None:
    browser, jira = {"type": "local", "command": "b"}, {"type": "http", "url": "j"}
    spec = session_spec(
        agent_spec(
            model="big",
            reasoning_effort="high",
            custom_tools=[registered("call_api")],
            mcp_tool_names=["jira-get"],
            mcp_servers=["jira"],
            builtin_tools=["view", "task"],
        ),
        agent_spec(
            "explorer",
            display_name="Explorer",
            description="Explores",
            model="small",
            reasoning_effort="low",
            infer=False,
            custom_tools=[registered("call_api"), registered("run_script_1")],
            mcp_tool_names=["browser-open", "jira-create"],
            mcp_servers=["browser", "jira"],
            builtin_tools=["view", "create", "skill"],
            skills=[Skill(name="style")],
        ),
        agent_spec("bare"),
        browser=browser,
        jira=jira,
    )
    kwargs = kwargs_for(spec, Path("/s"))
    assert kwargs["model"] == "big"
    assert kwargs["inference"] == {"reasoning_effort": "high"}
    assert kwargs["skills"] == {"directories": [str(Path("/s"))]}
    assert kwargs["mcp"]["servers"] == {"jira": jira}  # only the main agent's own
    assert [(t.name, t.exposure) for t in kwargs["tools"]["definitions"]] == [
        ("call_api", "automatic"),
        ("run_script_1", "explicit"),  # the main agent must not see it
    ]
    # everything any agent may use ...
    assert kwargs["tools"]["available_tools"] == [
        *("custom:call_api", "custom:run_script_1"),
        *("mcp:jira-get", "mcp:browser-open", "mcp:jira-create"),
        *("builtin:view", "builtin:task", "builtin:create", "builtin:skill"),
    ]
    # ... minus, for the main agent, what only sub-agents may use
    assert kwargs["agents"]["default"] == {
        "excluded_tools": ["browser-open", "jira-create", "create", "skill"]
    }
    assert kwargs["agents"]["definitions"] == [
        {
            "name": "explorer",
            "display_name": "Explorer",
            "description": "Explores",
            "prompt": "You are explorer.",
            "tools": ["call_api", "run_script_1", "browser-open", "jira-create", "view", "create", "skill"],
            "mcp_servers": {"browser": browser, "jira": jira},
            "skills": ["style"],
            "infer": False,
            "model": "small",
            "reasoning_effort": "low",
        },
        # an empty list means no tools; leaving it out would mean all of them
        {
            "name": "bare",
            "prompt": "You are bare.",
            "tools": [],
            "mcp_servers": {},
            "skills": [],
            "infer": True,
        },
    ]


# --------------------------------------------------------------------------- permissions


def read(path: Path | str) -> PermissionRequestRead:
    return PermissionRequestRead(intention="", path=str(path))


def write(path: Path | str, *more: Path) -> PermissionRequestWrite:
    edits = [SimpleNamespace(before=None, after=SimpleNamespace(path=str(p))) for p in more]
    return PermissionRequestWrite(
        can_offer_session_approval=False,
        diff="",
        file_name=str(path),
        intention="",
        file_edits=edits or None,  # type: ignore[arg-type]
    )


def test_file_access_is_limited_to_the_workdir(tmp_path: Path) -> None:
    workdir, skills, outside = tmp_path / "w", tmp_path / "s", tmp_path / "o"
    decide = permission_handler(workdir, skills)

    def allowed(request: Any) -> bool:
        return type(decide(request, {"session_id": "s"})).__name__ == "PermissionDecisionApproveOnce"

    assert allowed(read(workdir / "a.txt")) and allowed(read("sub/a.txt")) and allowed(read(workdir))
    assert allowed(write(workdir / "a.txt")) and allowed(write("a.txt", workdir / "b.txt"))
    assert allowed(read(skills / "style" / "ref.md"))
    assert not allowed(write(skills / "style" / "ref.md"))
    assert not allowed(read(outside / "a.txt")) and not allowed(read("../o/a.txt"))
    assert not allowed(write(outside / "a.txt")) and not allowed(write("a.txt", outside / "b.txt"))
    assert not allowed(read(tmp_path / "w2" / "a.txt"))  # shares the prefix "w"


# --------------------------------------------------------------------------- events


def sdk_event(type_: str, agent_id: str | None = None, **data: Any) -> Any:
    return SimpleNamespace(
        type=SimpleNamespace(value=type_), agent_id=agent_id, data=SimpleNamespace(to_dict=lambda: data)
    )


def test_event_mapping() -> None:
    events: list[Event] = []
    mapper = EventMapper("main", events.append)
    for event in (
        sdk_event("assistant.message_delta", deltaContent="he", messageId="m"),
        sdk_event("assistant.message", content="hello"),
        sdk_event("assistant.reasoning_delta", deltaContent="hm"),
        sdk_event("subagent.started", "id1", agentName="explorer"),
        sdk_event("tool.execution_start", "id1", toolCallId="t1", toolName="echo-say", arguments={"a": 1}),
        sdk_event("tool.execution_complete", "id1", toolCallId="t1", success=True, result={"content": "ok"}),
        sdk_event("tool.execution_start", toolCallId="t2", toolName="view", arguments={}),
        sdk_event("tool.execution_complete", toolCallId="t2", success=False, error={"message": "denied"}),
        sdk_event("subagent.completed", "id1", agentName="explorer", durationMs=5),
        sdk_event("session.error", message="boom"),
        sdk_event("session.idle"),
        sdk_event("session.something_new", x=1),
    ):
        mapper(event)
    assert [(e.type, e.agent, e.data) for e in events] == [
        ("message.delta", "main", {"text": "he"}),
        ("message", "main", {"text": "hello"}),
        ("reasoning.delta", "main", {"text": "hm"}),
        ("subagent.start", "explorer", {}),
        ("tool.start", "explorer", {"id": "t1", "tool": "echo-say", "arguments": {"a": 1}}),
        ("tool.end", "explorer", {"id": "t1", "tool": "echo-say", "result": "ok"}),
        ("tool.start", "main", {"id": "t2", "tool": "view", "arguments": {}}),
        ("tool.error", "main", {"id": "t2", "tool": "view", "error": "denied"}),
        ("subagent.end", "explorer", {"success": True, "agentName": "explorer", "durationMs": 5}),
        ("error", "main", {"message": "boom"}),
        ("idle", "main", {}),
        ("sdk.session.something_new", "main", {"x": 1}),
    ]


# --------------------------------------------------------------------------- running


class StubSession:
    """Stands in for the SDK's session: `behave` plays the agent."""

    def __init__(self, behave: Any) -> None:
        self._behave = behave
        self.calls: list[str] = []
        self.aborted = asyncio.Event()

    def on(self, handler: Any) -> None:
        self.handler = handler

    async def send_and_wait(self, prompt: str, *, timeout: float) -> Any:
        return await self._behave(self, prompt, timeout)

    async def abort(self) -> None:
        self.calls.append("abort")
        self.aborted.set()

    async def disconnect(self) -> None:
        self.calls.append("disconnect")


class StubCopilot:
    def __init__(self, behave: Any, create: Any = None) -> None:
        self.session = StubSession(behave)
        self._create = create

    async def create_session(self, **kwargs: Any) -> StubSession:
        self.kwargs = kwargs
        if self._create:
            await self._create(kwargs)
        return self.session


async def run(copilot: StubCopilot, spec: SessionSpec | None = None, **kwargs: Any) -> str:
    async def emit(type: str, data: dict[str, Any]) -> None: ...

    cancel = kwargs.setdefault("cancel", asyncio.Event())
    defaults: dict[str, Any] = {
        "workdir": Path("/w"),
        "skills_dir": None,
        "token_provider": None,
        "on_event": lambda e: None,
        "ctx_factory": lambda name: RunContext("r", 1, name, Path("/w"), {}, emit, cancel),
        "timeout_s": 5,
    }
    client = CopilotSdkClient(copilot)  # type: ignore[arg-type]
    return await client.run(spec or session_spec(), "hello", **{**defaults, **kwargs})


async def reply(session: StubSession, prompt: str, timeout: float) -> Any:
    return SimpleNamespace(data=SimpleNamespace(content=f"re: {prompt}"))


async def until_aborted(session: StubSession, prompt: str, timeout: float) -> Any:
    await session.aborted.wait()
    raise RuntimeError("Session aborted before response completed")


async def test_returns_the_final_message_and_disconnects() -> None:
    copilot = StubCopilot(reply)
    assert await run(copilot) == "re: hello"
    assert copilot.session.calls == ["disconnect"]
    assert not Path(copilot.kwargs["config_directory"]).exists()  # noqa: ASYNC240


async def test_tool_context_names_the_calling_agent() -> None:
    spec = session_spec(agent_spec(custom_tools=[registered("whoami")]), agent_spec("explorer"))
    seen = []

    async def behave(session: StubSession, prompt: str, timeout: float) -> Any:
        session.handler(sdk_event("subagent.started", "id1", agentName="explorer"))
        [tool] = copilot.kwargs["tools"]["definitions"]
        for agent_id in (None, "id1"):
            result = await tool.handler(ToolInvocation(tool_name="whoami", arguments={}, agent_id=agent_id))
            seen.append(result.text_result_for_llm)
        return await reply(session, prompt, timeout)

    copilot = StubCopilot(behave)
    await run(copilot, spec)
    assert seen == ["main", "explorer"]


async def test_cancel_aborts_the_session() -> None:
    copilot, cancel = StubCopilot(until_aborted), asyncio.Event()
    asyncio.get_running_loop().call_later(0.05, cancel.set)
    with pytest.raises(Cancelled):
        await run(copilot, cancel=cancel)
    assert copilot.session.calls == ["abort", "disconnect"]


async def test_timeout_aborts_the_session() -> None:
    async def behave(session: StubSession, prompt: str, timeout: float) -> Any:
        raise TimeoutError("Timeout after 5s waiting for session.idle")

    copilot = StubCopilot(behave)
    with pytest.raises(RunError, match="did not finish within 5s"):
        await run(copilot)
    assert copilot.session.calls == ["abort", "disconnect"]


async def test_task_cancellation_aborts_the_session() -> None:
    copilot = StubCopilot(until_aborted)
    task = asyncio.create_task(run(copilot))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert copilot.session.calls == ["abort", "disconnect"]


async def test_sdk_failure_becomes_a_run_error() -> None:
    async def behave(session: StubSession, prompt: str, timeout: float) -> Any:
        raise RuntimeError("model exploded")

    copilot = StubCopilot(behave)
    with pytest.raises(RunError, match="Copilot session failed: model exploded"):
        await run(copilot)
    assert copilot.session.calls == ["disconnect"]


async def test_token_provider_is_adapted_to_the_sdk() -> None:
    reasons, tokens = [], []

    async def provider(reason: str) -> str:
        reasons.append(reason)
        return "gho_x"

    async def create(kwargs: dict[str, Any]) -> None:
        tokens.append(await kwargs["github"]["token_provider"]({"reason": SimpleNamespace(value="initial")}))

    await run(StubCopilot(reply, create), token_provider=provider)
    assert reasons == ["initial"]
    assert tokens == [{"kind": "token", "accessToken": "gho_x", "expiresIn": 28800}]


async def test_rejected_or_missing_token_is_an_auth_error() -> None:
    async def rejected(kwargs: dict[str, Any]) -> None:
        raise RuntimeError("JSON-RPC Error: GitHub token validation failed: 401 Unauthorized")

    async def provider(reason: str) -> str:
        raise LookupError("user is not logged in")

    async def ask(kwargs: dict[str, Any]) -> None:
        answer = await kwargs["github"]["token_provider"]({"reason": "initial"})
        assert answer == {"kind": "cancelled"}
        raise RuntimeError("no token")

    with pytest.raises(AuthError, match="token validation failed"):
        await run(StubCopilot(reply, rejected))
    with pytest.raises(AuthError, match="user is not logged in"):
        await run(StubCopilot(reply, ask), token_provider=provider)
