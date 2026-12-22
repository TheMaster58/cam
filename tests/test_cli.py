"""The `cam` command, against the test database and a fake Copilot."""

from __future__ import annotations

import asyncio
import io
import os
import sys
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

import cam
from cam import cli
from cam.testing import FakeRun, FakeSdkClient

Output = pytest.CaptureFixture[str]


@pytest.fixture(autouse=True)
async def database(
    engine: AsyncEngine, db_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[None]:
    """The CLI commits, so these tests clean up by emptying the tables."""
    monkeypatch.chdir(tmp_path)  # away from the developer's .env
    monkeypatch.setenv("CAM_DATABASE_URL", db_url)
    monkeypatch.setenv("CAM_SECRET_KEY", Fernet.generate_key().decode())
    yield
    async with engine.begin() as conn:
        tables = ", ".join(t for t in cam.Base.metadata.tables)
        await conn.execute(text(f"TRUNCATE {tables} CASCADE"))


@pytest.fixture
def sdk(monkeypatch: pytest.MonkeyPatch) -> FakeSdkClient:
    fake = FakeSdkClient()
    monkeypatch.setattr(cli, "_sdk_client", lambda: fake)
    return fake


def run(args: list[str]) -> int:
    """In a thread, because asyncio.run() would close the event loop that the other tests share."""
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(cli.main, args).result()


def stdin(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(value))


def test_version(capsys: Output) -> None:
    with pytest.raises(SystemExit) as exc:
        run(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == f"cam {cam.__version__}\n"


def test_no_command_shows_help(capsys: Output) -> None:
    with pytest.raises(SystemExit) as exc:
        run([])
    assert exc.value.code == 2
    assert "usage: cam" in capsys.readouterr().err


def test_db_commands(capsys: Output) -> None:
    assert run(["db", "upgrade"]) == 0
    assert run(["db", "current"]) == 0
    assert f"{cam.migrate.head()} (up to date)" in capsys.readouterr().out


def test_database_url_is_required(capsys: Output, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CAM_DATABASE_URL")
    assert run(["db", "current"]) == 1
    assert "error: CAM_DATABASE_URL is not set" in capsys.readouterr().err


def test_unreachable_database_is_a_short_error(capsys: Output, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAM_DATABASE_URL", "postgresql+asyncpg://u:pw@127.0.0.1:1/x")
    assert run(["secrets", "list"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: ") and "Traceback" not in err


def test_secrets_never_show_values(capsys: Output, monkeypatch: pytest.MonkeyPatch) -> None:
    stdin(monkeypatch, "s3cret\n")
    assert run(["secrets", "set", "TOKEN", "--from-stdin", "--description", "Jira"]) == 0
    assert run(["secrets", "list"]) == 0
    old = os.environ["CAM_SECRET_KEY"]
    monkeypatch.setenv("CAM_SECRET_KEY", f"{Fernet.generate_key().decode()},{old}")
    assert run(["secrets", "rotate"]) == 0
    out = capsys.readouterr().out
    assert "TOKEN" in out and "Jira" in out and "s3cret" not in out
    assert "Re-encrypted 1 secret" in out
    assert run(["secrets", "delete", "TOKEN"]) == 0
    assert run(["secrets", "delete", "TOKEN"]) == 1
    assert "error: Secret 'TOKEN' not found" in capsys.readouterr().err


def test_seed_validate_and_run_the_demo(capsys: Output, sdk: FakeSdkClient, tmp_path: Path) -> None:
    assert run(["seed", "example"]) == 0
    assert run(["seed", "example"]) == 0  # running it again changes nothing
    assert "already exists" in capsys.readouterr().out
    for agent in ("demo-planner", "demo-writer"):
        assert run(["validate", "agent", agent]) == 0
    assert capsys.readouterr().out.count("no problems found") == 2

    async def write(run: FakeRun) -> str:
        run.emit("tool.start", {"id": "1", "tool": "create", "arguments": {}})
        run.write_file("poem.md", "x")
        return "wrote it \N{PARTY POPPER}"

    sdk.script("the plan", write)
    args = ["run", "pipeline", "demo", "--input", "Sea", "--workdir", str(tmp_path)]
    assert run(args) == 0
    out = capsys.readouterr().out
    assert "the plan" in out and "--start-at 2" in out
    assert run([*args, "--start-at", "2", "--previous", "the plan"]) == 0
    out = capsys.readouterr().out
    assert "the plan" in sdk.runs[1].prompt
    assert "create" in out and "added" in out and "poem.md" in out and "completed" in out


def test_run_agent(capsys: Output, sdk: FakeSdkClient) -> None:
    run(["seed", "example"])
    sdk.script("hi there")
    assert run(["run", "agent", "demo-planner", "--prompt", "Say hi"]) == 0
    assert "hi there" in capsys.readouterr().out
    assert sdk.runs[0].prompt == "Say hi"


@pytest.mark.parametrize(
    "args",
    [
        ["validate", "agent", "nope"],
        ["mcp", "discover", "nope"],
        ["run", "agent", "nope", "--prompt", "x"],
        ["run", "pipeline", "nope", "--input", "x"],
    ],
)
def test_unknown_names(capsys: Output, sdk: FakeSdkClient, args: list[str]) -> None:
    assert run(args) == 1
    assert "'nope' not found" in capsys.readouterr().err


@pytest.mark.mcp
async def test_mcp_discover(capsys: Output, engine: AsyncEngine) -> None:
    fixture = str(Path(__file__).parent / "fixtures" / "mcp_server.py")
    async with cam.sessionmaker(engine).begin() as session:
        session.add(
            cam.models.McpServer(
                name="srv", type="local", command=sys.executable, args=[fixture, "tools", "echo"]
            )
        )
    assert await asyncio.to_thread(cli.main, ["mcp", "discover", "srv"]) == 0
    assert "echo" in capsys.readouterr().out
