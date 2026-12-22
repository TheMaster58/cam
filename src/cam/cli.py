"""The `cam` command. Reads CAM_DATABASE_URL and CAM_SECRET_KEY from the environment or .env."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import io
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import find_dotenv, load_dotenv
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

import cam
from cam._client import SdkClient
from cam._seed import seed_example
from cam.runtime import StepResult
from cam.spec import validate_agent

Command = Callable[[argparse.Namespace], Awaitable[int]]


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")  # agents like emoji; Windows consoles may not
    try:
        return asyncio.run(run_async(argv))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


async def run_async(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    load_dotenv(find_dotenv(usecwd=True))
    command: Command = args.command
    try:
        return await command(args)
    except (cam.CamError, SQLAlchemyError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cam", description="Copilot Agent Manager")
    parser.add_argument("--version", action="version", version=f"cam {cam.__version__}")
    areas = parser.add_subparsers(required=True, metavar="COMMAND")

    def area(name: str, help: str) -> Any:
        return areas.add_parser(name, help=help).add_subparsers(required=True, metavar="ACTION")

    def action(area: Any, name: str, command: Command, help: str) -> argparse.ArgumentParser:
        sub: argparse.ArgumentParser = area.add_parser(name, help=help)
        sub.set_defaults(command=command)
        return sub

    db = area("db", "create or change CAM's tables")
    action(db, "upgrade", _db_upgrade, "migrate to the newest version").add_argument(
        "--revision", default="head"
    )
    action(db, "downgrade", _db_downgrade, "go back to a revision ('base' drops all tables)").add_argument(
        "revision"
    )
    action(db, "current", _db_current, "show the database's revision")

    secrets = area("secrets", "manage encrypted secrets")
    sub = action(secrets, "set", _secrets_set, "create or overwrite a secret; asks for the value")
    sub.add_argument("name")
    sub.add_argument("--description")
    sub.add_argument("--from-stdin", action="store_true", help="read the value from standard input")
    action(secrets, "list", _secrets_list, "list names, never values")
    action(secrets, "delete", _secrets_delete, "delete a secret").add_argument("name")
    action(secrets, "rotate", _secrets_rotate, "re-encrypt everything with the first key in CAM_SECRET_KEY")

    mcp = area("mcp", "MCP servers")
    action(mcp, "discover", _mcp_discover, "ask a server for its tools and store them").add_argument("server")

    validate = area("validate", "check configuration")
    action(validate, "agent", _validate_agent, "list everything wrong with an agent").add_argument("name")

    run = area("run", "run on Copilot, with the Copilot login of this machine")
    sub = action(run, "agent", _run_agent, "run one agent")
    sub.add_argument("name")
    sub.add_argument("--prompt", required=True)
    sub.add_argument("--workdir", type=Path, default=Path())
    sub = action(run, "pipeline", _run_pipeline, "run steps until one needs approval")
    sub.add_argument("name")
    sub.add_argument("--input", required=True)
    sub.add_argument("--start-at", type=int, default=1, metavar="N", help="resume at step N")
    sub.add_argument("--previous", metavar="TEXT", help="output of the step before N")
    sub.add_argument("--workdir", type=Path, default=Path())

    seed = area("seed", "insert example data")
    action(seed, "example", _seed_example, "create the 'demo' pipeline")
    return parser


# --------------------------------------------------------------------------- environment


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise cam.ConfigError(f"{name} is not set (in the environment or .env)")
    return value


def _backend() -> cam.DbSecretBackend:
    return cam.DbSecretBackend(_env("CAM_SECRET_KEY"))


def _sdk_client() -> SdkClient | None:
    return None  # the real one; replaced in tests


@asynccontextmanager
async def _session() -> AsyncIterator[AsyncSession]:
    """A session that commits at the end."""
    engine = cam.create_engine(_env("CAM_DATABASE_URL"))
    try:
        async with cam.sessionmaker(engine).begin() as session:
            yield session
    finally:
        await engine.dispose()


async def _find(session: AsyncSession, model: Any, what: str, name: str) -> Any:
    row = await session.scalar(select(model).where(model.name == name))
    if row is None:
        raise cam.NotFound(f"{what} '{name}' not found")
    return row


# --------------------------------------------------------------------------- commands


async def _db_upgrade(args: argparse.Namespace) -> int:
    url = _env("CAM_DATABASE_URL")
    await cam.migrate.upgrade_async(url, args.revision)
    print(f"Database is at revision {await cam.migrate.current(url)}")
    return 0


async def _db_downgrade(args: argparse.Namespace) -> int:
    url = _env("CAM_DATABASE_URL")
    await cam.migrate.downgrade_async(url, args.revision)
    print(f"Database is at revision {await cam.migrate.current(url)}")
    return 0


async def _db_current(args: argparse.Namespace) -> int:
    current, head = await cam.migrate.current(_env("CAM_DATABASE_URL")), cam.migrate.head()
    state = "up to date" if current == head else f"newest is {head}: run `cam db upgrade`"
    print(f"{current or 'not created'} ({state})")
    return 0


async def _secrets_set(args: argparse.Namespace) -> int:
    if args.from_stdin:
        value = sys.stdin.read().rstrip("\r\n")
    else:
        value = await asyncio.to_thread(getpass.getpass, f"Value of {args.name}: ")
    async with _session() as session:
        await _backend().set(session, args.name, value, args.description)
    print(f"Saved {args.name}")
    return 0


async def _secrets_list(args: argparse.Namespace) -> int:
    async with _session() as session:
        for info in await _backend().list_names(session):
            print(f"{info.name}  {info.updated_at:%Y-%m-%d %H:%M}  {info.description or ''}".rstrip())
    return 0


async def _secrets_delete(args: argparse.Namespace) -> int:
    async with _session() as session:
        await _backend().delete(session, args.name)
    print(f"Deleted {args.name}")
    return 0


async def _secrets_rotate(args: argparse.Namespace) -> int:
    async with _session() as session:
        count = await cam.secrets.rotate(session, _backend())
    print(f"Re-encrypted {count} secret{'' if count == 1 else 's'} with the newest key")
    return 0


async def _mcp_discover(args: argparse.Namespace) -> int:
    async with _session() as session:
        server = await _find(session, cam.models.McpServer, "MCP server", args.server)
        result = await cam.mcp.discover_tools(session, _backend(), server.id)
    for tool in result.tools:
        summary = (tool.description or "").strip().partition("\n")[0]
        print(f"{tool.name}  {summary}".rstrip())
    for missing in result.missing_referenced:
        print(f"warning: agent '{missing.agent}' uses '{missing.tool}', which no longer exists")
    return 0


async def _validate_agent(args: argparse.Namespace) -> int:
    async with _session() as session:
        agent = await _find(session, cam.models.Agent, "Agent", args.name)
        issues = await validate_agent(session, _backend(), cam.registry, agent.id)
    for issue in issues:
        print(f"{issue.severity}: {issue.message}")
    if not issues:
        print(f"{args.name}: no problems found")
    return 1 if any(i.severity == "error" for i in issues) else 0


async def _run_agent(args: argparse.Namespace) -> int:
    async with _session() as session, cam.Runtime(secrets=_backend(), sdk=_sdk_client()) as runtime:
        agent = await _find(session, cam.models.Agent, "Agent", args.name)
        result = await runtime.run_agent(
            session, agent.id, prompt=args.prompt, workdir=args.workdir, on_event=_print_event
        )
    _print_step(result)
    return 0


async def _run_pipeline(args: argparse.Namespace) -> int:
    async with _session() as session, cam.Runtime(secrets=_backend(), sdk=_sdk_client()) as runtime:
        pipeline = await _find(session, cam.models.Pipeline, "Pipeline", args.name)
        result = await runtime.run_pipeline(
            session,
            pipeline.id,
            input=args.input,
            start_at=args.start_at,
            previous_output=args.previous,
            workdir=args.workdir,
            on_event=_print_event,
        )
    for step in result.steps:
        _print_step(step)
    print(f"\n{result.status}")
    if result.status == "paused" and result.next_position is not None:
        print(
            f"To approve and go on, repeat the command with --start-at {result.next_position} "
            "--previous <the output above, edited if you like>"
        )
    return 0


async def _seed_example(args: argparse.Namespace) -> int:
    async with _session() as session:
        created = await seed_example(session)
    if created:
        print("Created pipeline 'demo'. Try: cam run pipeline demo --input \"A poem about the sea\"")
    else:
        print("Pipeline 'demo' already exists")
    return 0


async def _print_event(event: cam.Event) -> None:
    match event.type:
        case "step.start":
            print(f"\n== {event.data.get('step') or event.agent}")
            for warning in event.data["warnings"]:
                print(f"warning: {warning}")
        case "tool.start":
            print(f"  [{event.agent}] {event.data['tool']}")
        case "tool.error":
            print(f"  [{event.agent}] {event.data['tool']} failed: {event.data['error']}")


def _print_step(step: StepResult) -> None:
    print(f"\n-- {step.agent} ({step.duration_ms / 1000:.1f}s)\n{step.output}")
    for path, change in step.changed_files.items():
        print(f"{change}: {path}")
