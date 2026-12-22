"""Finds out which files changed in a step's working directory."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Literal

from pathspec import GitIgnoreSpec, PathSpec

Change = Literal["added", "modified", "deleted"]
Snapshot = dict[str, tuple[int, str]]  # path -> (size, sha256); paths use "/" on every OS

IGNORE_FILE = ".cam-ignore"
DEFAULT_IGNORES = (
    ".git",  # no trailing slash: in a git worktree it is a file
    ".cam/",
    "node_modules/",
    "__pycache__/",
    "playwright-report/",
    "test-results/",
)


def load_ignore(root: Path) -> PathSpec:
    """The default ignores plus root/.cam-ignore, which uses .gitignore syntax."""
    lines = list(DEFAULT_IGNORES)
    file = root / IGNORE_FILE
    if file.is_file():
        lines += file.read_text(encoding="utf-8").splitlines()
    return GitIgnoreSpec.from_lines(lines)


def snapshot(root: Path, ignore: PathSpec) -> Snapshot:
    """Size and hash of every file under `root`. Symlinks are recorded but not followed."""
    result: Snapshot = {}
    for folder, dirs, files in os.walk(root):
        base = Path(folder)
        links = [d for d in dirs if (base / d).is_symlink()]
        dirs[:] = [
            d for d in dirs if d not in links and not ignore.match_file(f"{_relative(base / d, root)}/")
        ]
        for name in files + links:
            path = base / name
            relpath = _relative(path, root)
            if not ignore.match_file(relpath):
                result[relpath] = _fingerprint(path)
    return result


def diff(before: Snapshot, after: Snapshot) -> dict[str, Change]:
    """What changed between two snapshots, sorted by path."""
    changes: dict[str, Change] = {}
    for path in sorted(before.keys() | after.keys()):
        if path not in before:
            changes[path] = "added"
        elif path not in after:
            changes[path] = "deleted"
        elif before[path] != after[path]:
            changes[path] = "modified"
    return changes


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _fingerprint(path: Path) -> tuple[int, str]:
    if path.is_symlink():
        target = os.fsencode(os.readlink(path))
        return len(target), hashlib.sha256(target).hexdigest()
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
        return file.tell(), digest
