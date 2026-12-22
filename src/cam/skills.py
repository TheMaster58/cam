"""Skills live in the database; the SDK loads them from SKILL.md folders, so CAM writes them to disk."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path, PureWindowsPath

import yaml

from cam._paths import is_safe_relative, safe_name
from cam.db.models import Skill
from cam.errors import ConfigError


def materialize(skills: Iterable[Skill], root: Path) -> Path:
    """Write each skill to root/<name>/SKILL.md, with its extra files next to it. Returns `root`."""
    for skill in skills:
        folder = root / safe_name(skill.name, "Skill")
        for relpath in skill.files:
            if not is_safe_relative(relpath) or relpath.lower() == "skill.md":
                raise ConfigError(f"Skill '{skill.name}': invalid file path {relpath!r}")
        _write(folder / "SKILL.md", _skill_md(skill))
        for relpath, text in skill.files.items():
            _write(folder.joinpath(*PureWindowsPath(relpath).parts), text)
    return root


def _skill_md(skill: Skill) -> str:
    if skill.content.startswith(("---\n", "---\r\n")):
        return skill.content
    header = yaml.safe_dump(
        {"name": skill.name, "description": skill.description}, sort_keys=False, allow_unicode=True
    )
    return f"---\n{header}---\n\n{skill.content}"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
