"""Built-in tool capability groups."""

from __future__ import annotations

import pytest

from cam import builtins
from cam.errors import ConfigError


def test_catalog_groups() -> None:
    groups = {g.group: g for g in builtins.catalog()}
    assert set(groups) == {"files.read", "files.write", "shell", "web.fetch", "skills", "delegate"}
    assert {name for name, g in groups.items() if g.risky} == {"shell", "web.fetch"}
    # CAM adds these itself, so a picker should not offer them
    assert {name for name, g in groups.items() if g.automatic} == {"skills", "delegate"}
    assert all(g.description for g in groups.values())


def test_no_tool_is_in_two_groups() -> None:
    names = [tool for g in builtins.catalog() for tool in g.expands_to]
    assert len(names) == len(set(names))


def test_expand_covers_model_and_os_specific_names() -> None:
    assert builtins.expand(["files.write"]) == ["create", "edit", "apply_patch"]
    assert {"powershell", "bash"} <= set(builtins.expand(["shell"]))


def test_expand_combines_groups_without_duplicates() -> None:
    assert builtins.expand(["web.fetch", "skills", "web.fetch"]) == ["web_fetch", "skill"]
    assert builtins.expand([]) == []


def test_expand_rejects_unknown_groups() -> None:
    with pytest.raises(ConfigError, match=r"Unknown built-in tool group 'files\.delete'"):
        builtins.expand(["files.read", "files.delete"])
