"""The Copilot SDK's built-in tools, as capability groups.

The real tool names depend on the model and the OS (docs/sdk-notes.md §6), so agents store a group
and each group expands to every name that may stand for it. The SDK ignores names that do not exist.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from cam.errors import ConfigError


@dataclass(frozen=True)
class BuiltinGroup:
    group: str
    description: str
    expands_to: tuple[str, ...]
    risky: bool = False  # a UI should warn before enabling it
    automatic: bool = False  # added by CAM when needed, not something to pick


_CATALOG = (
    BuiltinGroup("files.read", "Read and search files", ("view", "glob", "grep", "rg")),
    BuiltinGroup("files.write", "Create and edit files", ("create", "edit", "apply_patch")),
    BuiltinGroup(
        "shell",
        "Run any shell command on the host",
        (
            "powershell",
            "read_powershell",
            "stop_powershell",
            "list_powershell",
            "bash",
            "read_bash",
            "write_bash",
            "stop_bash",
            "list_bash",
        ),
        risky=True,
    ),
    BuiltinGroup("web.fetch", "Fetch pages from the web", ("web_fetch",), risky=True),
    BuiltinGroup("skills", "Use the agent's skills", ("skill",), automatic=True),
    BuiltinGroup(
        "delegate",
        "Hand work to the agent's sub-agents",
        ("task", "read_agent", "list_agents", "write_agent"),
        automatic=True,
    ),
)
_BY_NAME = {g.group: g for g in _CATALOG}


def catalog() -> list[BuiltinGroup]:
    return list(_CATALOG)


def expand(groups: Iterable[str]) -> list[str]:
    """Unqualified tool names for the given groups, without duplicates."""
    names: dict[str, None] = {}
    for group in groups:
        if group not in _BY_NAME:
            raise ConfigError(f"Unknown built-in tool group '{group}'")
        names.update(dict.fromkeys(_BY_NAME[group].expands_to))
    return list(names)
