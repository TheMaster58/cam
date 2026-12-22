"""Checks for names and paths that come from the database and end up on disk."""

from __future__ import annotations

import re
from pathlib import PureWindowsPath

from cam.errors import ConfigError

_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9_-]([A-Za-z0-9 ._-]*[A-Za-z0-9_-])?")


def safe_name(name: str, what: str) -> str:
    if not _SAFE_NAME_RE.fullmatch(name):
        raise ConfigError(f"{what} name {name!r} cannot be used as a file name")
    return name


def is_safe_relative(path: str) -> bool:
    """True for a relative path that stays inside its folder, by both Windows and POSIX rules."""
    parsed = PureWindowsPath(path)  # treats both / and \ as separators
    return bool(parsed.parts) and not parsed.anchor and ".." not in parsed.parts and ":" not in path
