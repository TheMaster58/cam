"""Custom tools: Python functions an app registers by name, for agents to call.

    @cam.tool(description="Call an API of a target system")
    async def call_api(params: CallApiParams, ctx: RunContext) -> str: ...

The database only records which agent may use which tool name.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar, get_type_hints

from pydantic import BaseModel

from cam.context import RunContext
from cam.errors import NotFound, ToolError

DEFAULT_MAX_OUTPUT_BYTES = 50_000

ToolFunction = Callable[[Any, RunContext], Awaitable[str | dict[str, Any]]]
F = TypeVar("F", bound=ToolFunction)

_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_RESERVED_RE = re.compile(r"run_script(_\d+)?")


@dataclass(frozen=True)
class ToolInfo:
    """Describes a tool, e.g. for a UI picker."""

    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class RegisteredTool:
    name: str
    description: str
    params_model: type[BaseModel]
    fn: ToolFunction

    def json_schema(self) -> dict[str, Any]:
        return self.params_model.model_json_schema()

    def bind(self, ctx: RunContext, *, max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES) -> BoundTool:
        return BoundTool(self, ctx, max_output_bytes)


@dataclass(frozen=True)
class BoundTool:
    """A tool tied to one run. Calling it always returns text for the agent."""

    tool: RegisteredTool
    ctx: RunContext
    max_output_bytes: int

    @property
    def name(self) -> str:
        return self.tool.name

    @property
    def description(self) -> str:
        return self.tool.description

    @property
    def params_model(self) -> type[BaseModel]:
        return self.tool.params_model

    async def __call__(self, params: BaseModel) -> str:
        """Run the tool. An exception is reported to the agent as text, so it does not end the run."""
        try:
            result = await self.tool.fn(params, self.ctx)
            output = (
                result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
            )
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            await self.ctx.emit(
                "tool.error", {"tool": self.name, "error": message, "exception": type(exc).__name__}
            )
            output = f"ToolError: {message}"
        return _truncate(output, self.max_output_bytes)


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def tool(self, name: str | None = None, *, description: str) -> Callable[[F], F]:
        """Decorator that registers a function, by default under its own name."""

        def decorate(fn: F) -> F:
            self.register(fn, name if name is not None else getattr(fn, "__name__", ""), description)
            return fn

        return decorate

    def register(self, fn: ToolFunction, name: str, description: str) -> RegisteredTool:
        if not _NAME_RE.fullmatch(name):
            raise ToolError(
                f"Invalid tool name {name!r}: use lowercase letters, digits and '_' (max 64, letter first)"
            )
        if _RESERVED_RE.fullmatch(name):
            raise ToolError(f"Tool name '{name}' is reserved for the scripts attached to an agent")
        if name in self._tools:
            raise ToolError(f"Tool '{name}' is already registered")
        registered = RegisteredTool(name, description, _params_model(fn, name), fn)
        self._tools[name] = registered
        return registered

    def get(self, name: str) -> RegisteredTool:
        try:
            return self._tools[name]
        except KeyError:
            raise NotFound(f"Tool '{name}' is not registered") from None

    def list(self) -> Sequence[ToolInfo]:
        """All tools, sorted by name."""
        return [
            ToolInfo(t.name, t.description, t.json_schema())
            for t in sorted(self._tools.values(), key=lambda t: t.name)
        ]


registry = ToolRegistry()
"""The default registry. Apps can also create their own."""

tool = registry.tool


def _params_model(fn: ToolFunction, name: str) -> type[BaseModel]:
    try:
        hints = get_type_hints(fn)
    except NameError as exc:
        raise ToolError(f"Tool '{name}': cannot resolve its type annotations ({exc})") from exc
    parameters = list(inspect.signature(fn).parameters)
    model = hints.get(parameters[0]) if len(parameters) == 2 else None
    if not (inspect.iscoroutinefunction(fn) and isinstance(model, type) and issubclass(model, BaseModel)):
        raise ToolError(f"Tool '{name}' must be `async def f(params: SomePydanticModel, ctx: RunContext)`")
    return model


def _truncate(output: str, limit: int) -> str:
    data = output.encode("utf-8", errors="replace")
    if len(data) <= limit:
        return output
    kept = data[:limit].decode("utf-8", errors="ignore")  # drops a character cut in half
    return f"{kept}\n[output truncated: {len(data)} bytes, limit {limit}]"
