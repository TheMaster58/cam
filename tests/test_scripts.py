"""Running database scripts: results, limits, isolation and killing the whole process tree."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from cam.context import RunContext
from cam.db.models import Script
from cam.errors import ConfigError, ScriptError
from cam.scripts import ScriptResult, make_run_script_tool, run_script

# Starts a child that appends to beat.txt forever, then waits. The file shows if the child survived.
SPAWN_CHILD = """
import subprocess, sys, time
child = "import time\\nwhile True:\\n open('beat.txt', 'a').write('x'); time.sleep(0.05)"
subprocess.Popen([sys.executable, "-c", child])
print("started", flush=True)
time.sleep(60)
"""


def script(content: str, interpreter: str = "python", timeout_s: int = 20, name: str = "s") -> Script:
    return Script(name=name, interpreter=interpreter, content=content, timeout_s=timeout_s)


async def run(s: Script, workdir: Path, *args: str, **kwargs: Any) -> ScriptResult:
    return await run_script(s, args, workdir, **{"env": {}, "cancel": asyncio.Event(), **kwargs})


async def assert_child_is_dead(workdir: Path) -> None:
    beat = workdir / "beat.txt"
    assert beat.exists(), "the child never started"
    size = beat.stat().st_size
    await asyncio.sleep(0.5)
    assert beat.stat().st_size == size, "the child process is still running"


async def wait_for_child(workdir: Path, task: asyncio.Task[ScriptResult]) -> None:
    async with asyncio.timeout(10):
        while not task.done() and not (workdir / "beat.txt").exists():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def test_success_with_args_and_workdir(tmp_path: Path) -> None:
    content = "import sys, pathlib; print(sys.argv[1:], 'é'); pathlib.Path('out.txt').write_text('hi')"
    result = await run(script(content), tmp_path, "a b", '"q"', "$HOME")
    assert result == ScriptResult(exit_code=0, stdout="['a b', '\"q\"', '$HOME'] é\n", stderr="")
    assert (tmp_path / "out.txt").read_text() == "hi"


async def test_non_zero_exit_and_stderr(tmp_path: Path) -> None:
    result = await run(script("import sys; print('bad', file=sys.stderr); sys.exit(3)"), tmp_path)
    assert (result.exit_code, result.stdout, result.stderr) == (3, "", "bad\n")


@pytest.mark.parametrize(
    ("interpreter", "content"), [("bash", 'echo "got $1"'), ("node", "console.log('got ' + process.argv[2])")]
)
async def test_other_interpreters(tmp_path: Path, interpreter: str, content: str) -> None:
    result = await run(script(content, interpreter), tmp_path, "x y")
    assert (result.exit_code, result.stdout, result.stderr) == (0, "got x y\n", "")


async def test_missing_interpreter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ScriptError, match="Script 's' needs 'node', which was not found"):
        await run(script("", "node"), tmp_path)


async def test_parent_environment_is_not_visible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAM_SECRET_KEY", "topsecret")
    content = "import os; print(os.environ.get('CAM_SECRET_KEY'), os.environ['GIVEN'], 'PATH' in os.environ)"
    assert (await run(script(content), tmp_path, env={"GIVEN": "yes"})).stdout == "None yes True\n"


async def test_long_output_is_cut_in_the_middle(tmp_path: Path) -> None:
    content = "print('START' + 'x' * 1_000_000 + 'END', end='')"
    result = await run(script(content), tmp_path, max_output=100)
    assert result.stdout.startswith("STARTxxx") and result.stdout.endswith("xxxEND")
    assert "[999908 bytes omitted]" in result.stdout
    assert len(result.stdout) < 150


async def test_reading_stdin_does_not_hang(tmp_path: Path) -> None:
    assert (await run(script("import sys; print(repr(sys.stdin.read()))"), tmp_path)).stdout == "''\n"


async def test_timeout_kills_the_process_tree_and_keeps_output(tmp_path: Path) -> None:
    start = time.monotonic()
    result = await run(script(SPAWN_CHILD, timeout_s=2), tmp_path)
    assert time.monotonic() - start < 5
    assert (result.timed_out, result.cancelled, result.stdout) == (True, False, "started\n")
    await assert_child_is_dead(tmp_path)


async def test_timeout_kills_a_bash_script_and_its_children(tmp_path: Path) -> None:
    content = "(while true; do echo x >> beat.txt; sleep 0.05; done) & echo hi; sleep 60; echo no"
    start = time.monotonic()
    result = await run(script(content, "bash", timeout_s=2), tmp_path)
    assert time.monotonic() - start < 3.5
    assert (result.timed_out, result.stdout) == (True, "hi\n")
    await assert_child_is_dead(tmp_path)


async def test_cancel_kills_the_process_tree(tmp_path: Path) -> None:
    cancel = asyncio.Event()
    task = asyncio.create_task(run(script(SPAWN_CHILD), tmp_path, cancel=cancel))
    await wait_for_child(tmp_path, task)
    cancel.set()
    result = await asyncio.wait_for(task, timeout=5)
    assert (result.cancelled, result.timed_out) == (True, False)
    await assert_child_is_dead(tmp_path)


async def test_cancelling_the_task_kills_the_process_tree(tmp_path: Path) -> None:
    task = asyncio.create_task(run(script(SPAWN_CHILD), tmp_path))
    await wait_for_child(tmp_path, task)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await assert_child_is_dead(tmp_path)


async def test_background_children_end_with_the_script(tmp_path: Path) -> None:
    """They also inherit stdout, so waiting for end-of-file would take as long as they run."""
    content = SPAWN_CHILD.replace("time.sleep(60)", "time.sleep(1)")
    start = time.monotonic()
    result = await run(script(content), tmp_path)
    assert time.monotonic() - start < 3
    assert (result.exit_code, result.stdout, result.timed_out) == (0, "started\n", False)
    await assert_child_is_dead(tmp_path)


async def test_unsafe_script_name_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot be used as a file name"):
        await run(script("", name="../x"), tmp_path)


# --------------------------------------------------------------------------- the agent's tool


@pytest.fixture
def ctx(tmp_path: Path) -> RunContext:
    async def emit(type: str, data: dict[str, Any]) -> None: ...

    return RunContext("r", 1, "a", tmp_path, {}, emit, asyncio.Event())


async def test_tool_runs_an_attached_script(ctx: RunContext) -> None:
    ok = script("import os, sys; print(sys.argv[1], os.environ['X']); sys.exit(2)", name="lint")
    ok.description = "Checks style"
    tool = make_run_script_tool([ok], {"X": "1"})
    assert tool.name == "run_script"
    assert "lint: Checks style" in tool.description
    text = await tool.bind(ctx)(tool.params_model(name="lint", args=["a"]))
    assert text == "exit code: 2\nstdout:\na 1\n"


async def test_tool_reports_a_timeout(ctx: RunContext) -> None:
    tool = make_run_script_tool([script("import time; time.sleep(60)", timeout_s=1, name="slow")], {})
    text = await tool.bind(ctx)(tool.params_model(name="slow"))
    assert text == "timed out after 1s and was stopped\n(no output)"


async def test_tool_rejects_scripts_that_are_not_attached(ctx: RunContext) -> None:
    tool = make_run_script_tool([script("", name="a"), script("", name="b")], {})
    text = await tool.bind(ctx)(tool.params_model(name="other"))
    assert text == "ToolError: No script named 'other'. Available: a, b"
