"""Custom tool registration, context injection and result handling."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, Field

from cam import tools
from cam.context import RunContext
from cam.errors import NotFound, ToolError
from cam.tools import ToolRegistry


class AddParams(BaseModel):
    a: int = Field(description="First number")
    b: int = 1


async def add(params: AddParams, ctx: RunContext) -> str:
    return str(params.a + params.b)


@pytest.fixture
def registry() -> ToolRegistry:
    return ToolRegistry()


@pytest.fixture
def events() -> list[tuple[str, dict[str, Any]]]:
    return []


@pytest.fixture
def ctx(events: list[tuple[str, dict[str, Any]]], tmp_path: Path) -> RunContext:
    async def emit(type: str, data: dict[str, Any]) -> None:
        events.append((type, data))

    return RunContext(
        run_id="r1",
        step_position=1,
        agent_name="writer",
        workdir=tmp_path,
        extras={"offset": 100},
        _emit=emit,
        _cancel=asyncio.Event(),
    )


# --------------------------------------------------------------------------- registration


def test_decorator_registers_under_the_function_name_and_returns_the_function(registry: ToolRegistry) -> None:
    decorated = registry.tool(description="Add numbers")(add)
    assert decorated is add
    registered = registry.get("add")
    assert (registered.name, registered.description) == ("add", "Add numbers")
    assert registered.params_model is AddParams


def test_decorator_accepts_an_explicit_name(registry: ToolRegistry) -> None:
    registry.tool("sum_up", description="Add numbers")(add)
    assert registry.get("sum_up").name == "sum_up"


def test_module_level_decorator_uses_the_default_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools.registry, "_tools", {})
    tools.tool(description="Add numbers")(add)
    assert tools.registry.get("add").fn is add


def test_list_is_sorted_and_describes_parameters_for_pickers(registry: ToolRegistry) -> None:
    registry.register(add, "zeta", "Z")
    registry.register(add, "alpha", "A")
    infos = registry.list()
    assert [(i.name, i.description) for i in infos] == [("alpha", "A"), ("zeta", "Z")]
    schema = infos[0].input_schema
    assert schema["properties"]["a"]["description"] == "First number"
    assert schema["required"] == ["a"]


def test_duplicate_name_is_rejected_and_keeps_the_first(registry: ToolRegistry) -> None:
    registry.register(add, "add", "first")
    with pytest.raises(ToolError, match="Tool 'add' is already registered"):
        registry.register(add, "add", "second")
    assert registry.get("add").description == "first"


@pytest.mark.parametrize("name", ["", "Add", "1add", "add-numbers", "a" * 65, "add\n"])
def test_invalid_names_are_rejected(registry: ToolRegistry, name: str) -> None:
    with pytest.raises(ToolError, match="Invalid tool name"):
        registry.register(add, name, "x")


def test_unknown_tool_is_not_found(registry: ToolRegistry) -> None:
    with pytest.raises(NotFound, match="Tool 'nope' is not registered"):
        registry.get("nope")


def test_functions_with_the_wrong_shape_are_rejected(registry: ToolRegistry) -> None:
    def not_async(params: AddParams, ctx: RunContext) -> str:
        return ""

    async def no_ctx(params: AddParams) -> str:
        return ""

    async def not_a_model(params: dict[str, Any], ctx: RunContext) -> str:
        return ""

    async def unannotated(params, ctx):  # type: ignore[no-untyped-def]
        return ""

    for fn in (not_async, no_ctx, not_a_model, unannotated):
        with pytest.raises(
            ToolError, match=r"must be `async def f\(params: SomePydanticModel, ctx: RunContext\)`"
        ):
            registry.register(fn, "bad", "x")


# --------------------------------------------------------------------------- calling


async def test_bound_tool_gets_params_and_context(registry: ToolRegistry, ctx: RunContext) -> None:
    async def offset(params: AddParams, ctx: RunContext) -> str:
        await ctx.emit("progress", {"agent": ctx.agent_name})
        return str(params.a + ctx.extras["offset"])

    bound = registry.register(offset, "offset", "x").bind(ctx)
    assert (bound.name, bound.description, bound.params_model) == ("offset", "x", AddParams)
    assert await bound(AddParams(a=5)) == "105"


async def test_emit_and_cancelled_reach_the_app(
    ctx: RunContext, events: list[tuple[str, dict[str, Any]]]
) -> None:
    await ctx.emit("progress", {"done": 1})
    assert events == [("progress", {"done": 1})]
    assert ctx.cancelled is False
    ctx._cancel.set()
    assert ctx.cancelled is True


async def test_dict_results_become_json(registry: ToolRegistry, ctx: RunContext) -> None:
    async def info(params: AddParams, ctx: RunContext) -> dict[str, Any]:
        return {"name": "Zoë", "path": Path("x")}

    assert (
        await registry.register(info, "info", "x").bind(ctx)(AddParams(a=1)) == '{"name": "Zoë", "path": "x"}'
    )


async def test_exceptions_become_text_for_the_agent_and_an_event(
    registry: ToolRegistry, ctx: RunContext, events: list[tuple[str, dict[str, Any]]]
) -> None:
    async def boom(params: AddParams, ctx: RunContext) -> str:
        raise ValueError("no such order")

    assert await registry.register(boom, "boom", "x").bind(ctx)(AddParams(a=1)) == "ToolError: no such order"
    assert events == [("tool.error", {"tool": "boom", "error": "no such order", "exception": "ValueError"})]


async def test_exception_without_message_shows_its_type(registry: ToolRegistry, ctx: RunContext) -> None:
    async def slow(params: AddParams, ctx: RunContext) -> str:
        raise TimeoutError

    assert await registry.register(slow, "slow", "x").bind(ctx)(AddParams(a=1)) == "ToolError: TimeoutError"


async def test_task_cancellation_is_not_swallowed(registry: ToolRegistry, ctx: RunContext) -> None:
    async def cancelled(params: AddParams, ctx: RunContext) -> str:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await registry.register(cancelled, "c", "x").bind(ctx)(AddParams(a=1))


async def test_long_output_is_truncated_with_a_marker(registry: ToolRegistry, ctx: RunContext) -> None:
    async def long(params: AddParams, ctx: RunContext) -> str:
        return "é" * params.a  # 2 bytes each

    registered = registry.register(long, "long", "x")
    result = await registered.bind(ctx, max_output_bytes=5)(AddParams(a=10))
    assert result == "éé\n[output truncated: 20 bytes, limit 5]"
    assert await registered.bind(ctx, max_output_bytes=20)(AddParams(a=10)) == "é" * 10
    assert len(await registered.bind(ctx)(AddParams(a=100_000))) < 51_000
