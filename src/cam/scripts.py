"""Runs scripts stored in the database, and offers them to an agent as the `run_script` tool.

This limits time, output and environment. It is not a sandbox: a script can do whatever the user
running CAM can do. Stronger isolation (e.g. a container) is up to the app's deployment.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from cam._paths import safe_name
from cam.context import RunContext
from cam.db.models import Script
from cam.errors import ScriptError
from cam.tools import RegisteredTool

_EXTENSIONS = {"python": "py", "bash": "sh", "node": "js"}
_INHERITED_ENV = (
    "PATH",
    "HOME",
    "LANG",
    "TMPDIR",
    # Windows
    "PATHEXT",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "COMSPEC",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
)
_DRAIN_S = 2.0


@dataclass(frozen=True)
class ScriptResult:
    exit_code: int | None  # None if the script was stopped
    stdout: str
    stderr: str
    timed_out: bool = False
    cancelled: bool = False


async def run_script(
    script: Script,
    args: Sequence[str],
    workdir: Path,
    *,
    env: Mapping[str, str],
    cancel: asyncio.Event,
    max_output: int = 20_000,
) -> ScriptResult:
    """Run a script in `workdir` and wait for it.

    The script sees only a few basic variables of this process (PATH, HOME, ...) plus `env`. On
    timeout or cancel it is killed. Processes it started never outlive it, however it ends.
    `max_output` limits stdout and stderr, each, in bytes.
    """
    interpreter = _find_interpreter(script)
    path = (
        workdir / ".cam" / "scripts" / f"{safe_name(script.name, 'Script')}.{_EXTENSIONS[script.interpreter]}"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script.content, encoding="utf-8", newline="")

    proc = await asyncio.create_subprocess_exec(
        interpreter,
        path.resolve().as_posix(),
        *args,
        cwd=workdir,
        env=_environment(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_NEW_GROUP,
    )
    assert proc.stdout and proc.stderr
    tree = _ProcessTree(proc.pid)
    out, err = _Output(max_output), _Output(max_output)
    readers = [asyncio.create_task(out.read(proc.stdout)), asyncio.create_task(err.read(proc.stderr))]
    exited = asyncio.create_task(_exited(proc))
    cancelled = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait({exited, cancelled}, timeout=script.timeout_s, return_when=asyncio.FIRST_COMPLETED)
        finished, was_cancelled = exited.done(), cancelled.done()
        tree.kill()
        await exited
        # Everything is dead, so the pipes end at once. The limit is only a safety net.
        await asyncio.wait(readers, timeout=_DRAIN_S)
    finally:
        tree.kill()
        tree.close()
        for task in (*readers, exited, cancelled):
            task.cancel()
        await asyncio.gather(*readers, exited, cancelled, return_exceptions=True)
    return ScriptResult(
        exit_code=proc.returncode if finished else None,
        stdout=out.text(),
        stderr=err.text(),
        timed_out=not finished and not was_cancelled,
        cancelled=not finished and was_cancelled,
    )


class RunScriptParams(BaseModel):
    name: str = Field(description="Name of the script to run")
    args: list[str] = Field(default_factory=list, description="Command-line arguments")


def make_run_script_tool(
    scripts: Sequence[Script], base_env: Mapping[str, str], *, name: str = "run_script"
) -> RegisteredTool:
    """The `run_script` tool for an agent that has these scripts attached. It can run no others."""
    by_name = {s.name: s for s in scripts}

    async def run(params: RunScriptParams, ctx: RunContext) -> str:
        script = by_name.get(params.name)
        if script is None:
            raise ScriptError(f"No script named '{params.name}'. Available: {', '.join(by_name)}")
        result = await run_script(script, params.args, ctx.workdir, env=base_env, cancel=ctx._cancel)
        return _format(result, script.timeout_s)

    listing = "\n".join(f"- {s.name}: {s.description or s.interpreter + ' script'}" for s in scripts)
    description = f"Run one of these scripts in the working directory:\n{listing}"
    return RegisteredTool(name, description, RunScriptParams, run)


def _format(result: ScriptResult, timeout_s: int) -> str:
    if result.cancelled:
        text = "cancelled\n"
    elif result.timed_out:
        text = f"timed out after {timeout_s}s and was stopped\n"
    else:
        text = f"exit code: {result.exit_code}\n"
    if result.stdout:
        text += f"stdout:\n{result.stdout}"
    if result.stderr:
        text += f"{'' if text.endswith(chr(10)) else chr(10)}stderr:\n{result.stderr}"
    return text if result.stdout or result.stderr else f"{text}(no output)"


class _Output:
    """Keeps the start and the end of a stream, so endless output does not fill the memory."""

    def __init__(self, limit: int) -> None:
        self._head_size = limit // 2
        self._tail_size = limit - self._head_size
        self._head = b""
        self._tail = b""
        self._omitted = 0

    async def read(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(65536):
            room = self._head_size - len(self._head)
            self._head += chunk[:room]
            tail = self._tail + chunk[room:]
            self._tail = tail[-self._tail_size :]
            self._omitted += len(tail) - len(self._tail)

    def text(self) -> str:
        if self._omitted:
            text = f"{_decode(self._head)}\n[{self._omitted} bytes omitted]\n{_decode(self._tail)}"
        else:
            text = _decode(self._head + self._tail)
        return text.replace("\r\n", "\n")


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _environment(extra: Mapping[str, str]) -> dict[str, str]:
    env = {name: os.environ[name] for name in _INHERITED_ENV if name in os.environ}
    env["PYTHONUTF8"] = "1"  # otherwise Python on Windows writes the system code page
    return {**env, **extra}


def _find_interpreter(script: Script) -> str:
    if script.interpreter == "python":
        return sys.executable
    found = (_git_bash() if script.interpreter == "bash" else None) or shutil.which(script.interpreter)
    if found is None:
        raise ScriptError(f"Script '{script.name}' needs '{script.interpreter}', which was not found")
    return found


def _git_bash() -> str | None:
    """On Windows, `bash` on PATH may be the WSL launcher, which cannot use Windows paths."""
    git = shutil.which("git") if sys.platform == "win32" else None
    if git:
        for parent in Path(git).parents:
            if (bash := parent / "bin" / "bash.exe").is_file():
                return str(bash)
    return None


async def _exited(proc: asyncio.subprocess.Process) -> None:
    """Like proc.wait(), which however also waits until every background child closed the pipes."""
    while proc.returncode is None:  # noqa: ASYNC110
        await asyncio.sleep(0.02)


if sys.platform == "win32":
    import pywintypes
    import win32api
    import win32con
    import win32job

    _NEW_GROUP: dict[str, Any] = {"creationflags": subprocess.CREATE_NO_WINDOW}

    class _ProcessTree:
        """A job object. `taskkill /T` is not enough: it loses children whose parent has exited."""

        def __init__(self, pid: int) -> None:
            self._job = win32job.CreateJobObject(None, "")  # type: ignore[func-returns-value]
            info = win32job.QueryInformationJobObject(self._job, win32job.JobObjectExtendedLimitInformation)
            # If this process dies, its scripts die too.
            info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self._job, win32job.JobObjectExtendedLimitInformation, info)
            access = win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE
            try:
                process = win32api.OpenProcess(access, False, pid)
                win32job.AssignProcessToJobObject(self._job, process)
            except pywintypes.error:
                pass  # it has already exited

        def kill(self) -> None:
            win32job.TerminateJobObject(self._job, 1)

        def close(self) -> None:
            self._job.Close()

else:
    _NEW_GROUP: dict[str, Any] = {"start_new_session": True}

    class _ProcessTree:
        """The process group that start_new_session created."""

        def __init__(self, pid: int) -> None:
            self._pgid = pid

        def kill(self) -> None:
            try:
                os.killpg(self._pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        def close(self) -> None:
            pass
