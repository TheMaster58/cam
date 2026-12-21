"""Phase 0 SDK spike: confirm Copilot SDK behaviour on the pinned version.

Run:  uv run python spikes/sdk_spike.py [A B C D E]
Uses the logged-in Copilot CLI user. Results go to spikes/_work/results.json.
"""

import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from copilot import CopilotClient, define_tool
from copilot.session import PermissionHandler

HERE = Path(__file__).parent
WORK = HERE / "_work"
WORK.mkdir(exist_ok=True)
RESULTS: dict[str, Any] = {}
TIMEOUT = 240.0


def jsonable(x: Any) -> Any:
    try:
        json.dumps(x)
        return x
    except TypeError:
        return repr(x)[:500]


class Recorder:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def __call__(self, ev: Any) -> None:
        t = ev.type.value if hasattr(ev.type, "value") else str(ev.type)
        data = ev.data
        d = data.to_dict() if hasattr(data, "to_dict") else {}
        self.events.append({"type": t, "agent_id": ev.agent_id, "keys": sorted(d)[:25], "data": d})

    def summary(self) -> dict[str, Any]:
        return dict(Counter(e["type"] for e in self.events))

    def of(self, *types: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["type"] in types]


class SeedParams(BaseModel):
    seed: int = Field(description="Any integer")


async def magic_handler(params: SeedParams, invocation: Any) -> str:
    RESULTS.setdefault("tool_invocations", []).append(
        {"tool": "get_magic_number", "params": params.model_dump(), "invocation_type": type(invocation).__name__,
         "invocation_attrs": [a for a in dir(invocation) if not a.startswith("_")]}
    )
    return str(params.seed * 6)


magic_tool = define_tool(
    "get_magic_number", description="Returns the magic number for a seed", handler=magic_handler,
    params_type=SeedParams,
)


class Empty(BaseModel):
    pass


async def secret_handler(params: Empty, invocation: Any) -> str:
    RESULTS.setdefault("tool_invocations", []).append({"tool": "secret_word"})
    return "PERIWINKLE"


secret_tool = define_tool(
    "secret_word", description="Returns the secret word", handler=secret_handler, params_type=Empty,
    exposure="explicit",
)

ECHO_SERVER = {
    "type": "local",
    "command": sys.executable,
    "args": [str(HERE / "echo_mcp.py")],
    "tools": ["*"],
}

EMPTY_CFG = WORK / "empty_config"
EMPTY_CFG.mkdir(exist_ok=True)
BASE = dict(
    permissions={"on_request": PermissionHandler.approve_all},
    events={"streaming": True},
    config_directory=str(EMPTY_CFG),
    enable_config_discovery=False,
    instructions={"skip_custom_instructions": True},
)
ISO_MCP_DISABLED = ["github-mcp-server"]


async def exp_a(client: CopilotClient) -> None:
    """Built-in tool catalog and models."""
    from copilot._generated.rpc import ToolsListRequest

    try:
        tl = await client.rpc.tools.list(ToolsListRequest())
        RESULTS["builtin_tools"] = [
            {"name": t.name, "description": (getattr(t, "description", "") or "")[:160]} for t in tl.tools
        ]
    except Exception as e:  # noqa: BLE001
        RESULTS["builtin_tools_error"] = repr(e)
    try:
        models = await client.list_models()
        RESULTS["models"] = [m.id for m in models]
    except Exception as e:  # noqa: BLE001
        RESULTS["models_error"] = repr(e)


async def exp_b(client: CopilotClient) -> None:
    """Custom tool + MCP stdio tool + system message + events + final message shape."""
    rec = Recorder()
    wd = WORK / "b"
    wd.mkdir(exist_ok=True)
    t0 = time.monotonic()
    session = await client.create_session(
        **BASE,
        working_directory=str(wd),
        system_message={"mode": "append", "content": "You are SPIKE-B. Always end replies with the word DONE."},
        tools={"definitions": [magic_tool]},
        mcp={"servers": {"echo": ECHO_SERVER}, "disabled_servers": ISO_MCP_DISABLED},
    )
    session.on(rec)
    resp = await session.send_and_wait(
        "Call get_magic_number with seed 7. Then call the echo MCP server's echo tool with text 'hi'. "
        "Reply with both results and the exact tool names you called.",
        timeout=TIMEOUT,
    )
    await session.disconnect()
    RESULTS["b"] = {
        "seconds": round(time.monotonic() - t0, 1),
        "response_type": type(resp).__name__,
        "response_event_type": getattr(getattr(resp, "type", None), "value", None),
        "response_data_type": type(getattr(resp, "data", None)).__name__,
        "content": getattr(getattr(resp, "data", None), "content", None),
        "event_counts": rec.summary(),
        "tool_starts": [e["data"] for e in rec.of("tool.execution_start")],
        "tool_completes": [e["data"] for e in rec.of("tool.execution_complete")],
        "mcp_loaded": [e["data"] for e in rec.of("session.mcp_server_tools_loaded", "session.mcp_servers_loaded")],
        "delta_sample": [e["data"] for e in rec.of("assistant.message_delta")][:2],
    }


async def exp_c(client: CopilotClient) -> None:
    """Sub-agent with explicit-exposure tool, per-agent MCP, preloaded skill; file write in workdir."""
    rec = Recorder()
    wd = WORK / "c"
    wd.mkdir(exist_ok=True)
    for f in wd.glob("*.txt"):
        f.unlink()
    skills_dir = WORK / "skills"
    (skills_dir / "haiku-style").mkdir(parents=True, exist_ok=True)
    (skills_dir / "haiku-style" / "SKILL.md").write_text(
        "---\nname: haiku-style\ndescription: How to write haikus for this project\n---\n"
        "Every haiku MUST include the word 'lantern' and the secret word.\n",
        encoding="utf-8",
    )
    t0 = time.monotonic()
    session = await client.create_session(
        **BASE,
        working_directory=str(wd),
        system_message={"mode": "append", "content": "You are the coordinator. Delegate poems to the poet agent."},
        tools={"definitions": [magic_tool, secret_tool],
               "available_tools": ["custom:get_magic_number", "custom:secret_word", "builtin:task",
                                   "builtin:skill", "builtin:view", "builtin:create", "builtin:edit",
                                   "mcp:echo2-reverse"]},
        skills={"directories": [str(skills_dir)]},
        mcp={"disabled_servers": ISO_MCP_DISABLED},
        agents={
            "definitions": [
                {
                    "name": "poet",
                    "display_name": "Poet",
                    "description": "Writes haikus to files. Use for any poem request.",
                    "prompt": "You write haikus. Call secret_word first. Use the reverse MCP tool on the "
                    "secret word and mention the reversed word too. Write the haiku to the requested file.",
                    "tools": ["secret_word", "echo2-reverse", "create", "edit", "view"],
                    "mcp_servers": {"echo2": ECHO_SERVER},
                    "skills": ["haiku-style"],
                    "infer": True,
                }
            ]
        },
    )
    session.on(rec)
    resp = await session.send_and_wait(
        "Ask the poet agent to write one haiku into poem.txt in the current directory. "
        "Then tell me which agent wrote it and whether you yourself can call secret_word.",
        timeout=TIMEOUT,
    )
    await session.disconnect()
    poem = wd / "poem.txt"
    RESULTS["c"] = {
        "seconds": round(time.monotonic() - t0, 1),
        "content": getattr(getattr(resp, "data", None), "content", None),
        "event_counts": rec.summary(),
        "agent_ids": sorted({str(e["agent_id"]) for e in rec.events}),
        "subagent_events": [{"type": e["type"], "agent_id": e["agent_id"], "data": e["data"]} for e in rec.events
                            if e["type"].startswith("subagent.")],
        "skill_events": [e["data"] for e in rec.of("skill.invoked", "session.skills_loaded",
                                                    "skill.context_delivered")],
        "tool_starts": [{"agent_id": e["agent_id"], "data": e["data"]} for e in rec.of("tool.execution_start")],
        "poem_exists": poem.exists(),
        "poem": poem.read_text(encoding="utf-8") if poem.exists() else None,
    }


async def exp_d(client: CopilotClient) -> None:
    """available_tools allow-list: what can the main agent see?"""
    rec = Recorder()
    wd = WORK / "d"
    wd.mkdir(exist_ok=True)
    session = await client.create_session(
        **BASE,
        working_directory=str(wd),
        tools={"definitions": [magic_tool],
               "available_tools": ["custom:get_magic_number", "mcp:echo-echo", "builtin:view"]},
        mcp={"servers": {"echo": ECHO_SERVER}, "disabled_servers": ISO_MCP_DISABLED},
    )
    session.on(rec)
    resp = await session.send_and_wait(
        "List the exact names of every tool you can call right now, one per line, nothing else. "
        "Do not call any tool.",
        timeout=TIMEOUT,
    )
    await session.disconnect()
    RESULTS["d"] = {
        "content": getattr(getattr(resp, "data", None), "content", None),
        "tools_updated": [e["data"] for e in rec.of("session.tools_updated")],
    }


async def exp_f(client: CopilotClient) -> None:
    """Isolation: what host config leaks into a session (MCP servers, skills, agents, tools)?"""
    out = {}
    empty_cfg = WORK / "empty_config"
    empty_cfg.mkdir(exist_ok=True)
    variants = {"default": {}, "config_dir": {"config_directory": str(empty_cfg), "enable_config_discovery": False, "mcp": {"disabled_servers": ["github-mcp-server"]}}}
    for label, extra in variants.items():
        rec = Recorder()
        session = await client.create_session(**BASE, working_directory=str(WORK),
                                              tools={"available_tools": ["builtin:view"]}, **extra)
        session.on(rec)
        r = await session.send_and_wait("Reply with OK only.", timeout=TIMEOUT)
        await session.disconnect()
        out[label] = {
            "reply": getattr(getattr(r, "data", None), "content", None),
            "mcp_servers": [(s.get("name"), s.get("status")) for e in rec.of("session.mcp_servers_loaded") for s in e["data"].get("servers", [])],
            "skills": [s.get("name") for e in rec.of("session.skills_loaded") for s in e["data"].get("skills", [])],
            "custom_agents": [a.get("name") for e in rec.of("session.custom_agents_updated") for a in e["data"].get("agents", [])],
            "tools_updated": [e["data"] for e in rec.of("session.tools_updated")][:1],
        }
    RESULTS[f"f_{MODE}"] = out


async def exp_e(client: CopilotClient) -> None:
    """abort() mid-generation."""
    rec = Recorder()
    first_delta = asyncio.Event()

    def on(ev: Any) -> None:
        rec(ev)
        if rec.events[-1]["type"] == "assistant.message_delta":
            first_delta.set()

    session = await client.create_session(**BASE, working_directory=str(WORK),
                                          tools={"available_tools": ["builtin:view"]},
                                          mcp={"disabled_servers": ISO_MCP_DISABLED})
    session.on(on)
    t0 = time.monotonic()
    task = asyncio.create_task(
        session.send_and_wait("Write a 2000-word essay about lighthouses.", timeout=TIMEOUT)
    )
    try:
        await asyncio.wait_for(first_delta.wait(), 120)
    except TimeoutError:
        pass
    t_first = time.monotonic() - t0
    await session.abort()
    try:
        r = await asyncio.wait_for(task, 60)
        outcome = f"returned {type(r).__name__}: {getattr(getattr(r, 'type', None), 'value', None)}"
    except Exception as e:  # noqa: BLE001
        outcome = f"raised {type(e).__name__}: {e}"[:300]
    t_end = time.monotonic() - t0
    await session.disconnect()
    RESULTS["e"] = {"first_delta_s": round(t_first, 1), "done_s": round(t_end, 1), "outcome": outcome,
                    "event_counts": rec.summary()}


async def exp_g(client: CopilotClient) -> None:
    """token_provider: arguments received and behaviour with an invalid token."""
    calls = []

    async def provider(args):  # type: ignore[no-untyped-def]
        calls.append(dict(args))
        return {"kind": "token", "accessToken": "gho_invalidinvalidinvalidinvalid0000", "expiresIn": 28800}

    t0 = time.monotonic()
    try:
        session = await client.create_session(**BASE, working_directory=str(WORK),
                                              tools={"available_tools": ["builtin:view"]},
                                              github={"token_provider": provider})
        r = await session.send_and_wait("Reply with OK only.", timeout=60)
        outcome = f"reply: {getattr(getattr(r, 'data', None), 'content', None)}"
        await session.disconnect()
    except Exception as e:  # noqa: BLE001
        outcome = f"raised {type(e).__name__}: {e}"[:400]
    RESULTS["g"] = {"provider_calls": calls, "outcome": outcome, "seconds": round(time.monotonic() - t0, 1)}


async def exp_h(client: CopilotClient) -> None:
    """File writes by main agent and sub-agent, with and without working-directory trust."""
    out = {}
    for label, extra in {"no_trust": {}}.items():
        for who in ("main", "sub"):
            rec = Recorder()
            wd = WORK / f"h_{label}_{who}"
            wd.mkdir(exist_ok=True)
            for f in wd.glob("*"):
                f.unlink()
            agents = {"definitions": [{"name": "writer", "description": "Writes files when asked.",
                                       "prompt": "You write files exactly as asked.",
                                       "tools": ["create", "edit", "apply_patch", "view"], "infer": True}]}
            allowed = ["builtin:create", "builtin:edit", "builtin:apply_patch", "builtin:view"] + (["builtin:task"] if who == "sub" else [])
            session = await client.create_session(**BASE, working_directory=str(wd),
                                                  tools={"available_tools": allowed},
                                                  mcp={"disabled_servers": ISO_MCP_DISABLED},
                                                  agents=agents if who == "sub" else None, **extra)
            session.on(rec)
            ask = "Create hello.txt in the current directory containing exactly: hi"
            if who == "sub":
                ask = "Use the writer agent to: " + ask
            r = await session.send_and_wait(ask, timeout=TIMEOUT)
            await session.disconnect()
            out[f"{label}/{who}"] = {
                "file": (wd / "hello.txt").read_text(encoding="utf-8") if (wd / "hello.txt").exists() else None,
                "reply": (getattr(getattr(r, "data", None), "content", "") or "")[:200],
                "tools": [(e["agent_id"] is not None, e["data"].get("toolName")) for e in rec.of("tool.execution_start")],
                "tool_results": [str(e["data"].get("result") or e["data"].get("error"))[:200] for e in rec.of("tool.execution_complete")],
                "perm": [str(e["data"])[:300] for e in rec.of("permission.requested")],
            }
    RESULTS["h"] = out


EXPERIMENTS = {"H": exp_h, "G": exp_g, "A": exp_a, "B": exp_b, "C": exp_c, "D": exp_d, "E": exp_e, "F": exp_f}
MODE = "coding-agent"


async def main() -> None:
    global MODE
    args = sys.argv[1:]
    if args and args[0] in ("empty", "coding-agent"):
        MODE = args.pop(0)
    chosen = args or list(EXPERIMENTS)
    if MODE == "empty":
        from copilot import RuntimeConnection

        home = WORK / "copilot_home"
        home.mkdir(exist_ok=True)
        client = CopilotClient(mode="empty", runtime=RuntimeConnection.for_default(base_directory=str(home)))
    else:
        client = CopilotClient(mode=MODE)  # type: ignore[arg-type]
    print("mode:", MODE)
    await client.start()
    try:
        for name in chosen:
            print(f"--- experiment {name}", flush=True)
            try:
                await EXPERIMENTS[name](client)
            except Exception as e:  # noqa: BLE001
                RESULTS[f"{name.lower()}_{MODE}_error"] = f"{type(e).__name__}: {e}"[:1000]
                print("   error:", RESULTS[f"{name.lower()}_{MODE}_error"], flush=True)
    finally:
        await client.stop()
    out = WORK / "results.json"
    existing = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    existing.update({k: jsonable(v) if not isinstance(v, (dict, list)) else v for k, v in RESULTS.items()})
    out.write_text(json.dumps(existing, indent=2, default=str), encoding="utf-8")
    print("written", out)


if __name__ == "__main__":
    asyncio.run(main())
