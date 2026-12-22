"""Writing skills from the database to SKILL.md folders."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from cam.db.models import Skill
from cam.errors import ConfigError
from cam.skills import materialize


def skill(**kwargs: object) -> Skill:
    return Skill(**{"name": "style", "description": "d", "content": "Body", "files": {}, **kwargs})


def test_writes_skill_md_with_frontmatter_and_extra_files(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    result = materialize(
        [
            skill(description='Tricky: "quotes" # é', files={"ref/a.md": "one\ntwo\n"}),
            skill(name="other", content="Other"),
        ],
        root,
    )
    assert result == root
    _, header, body = (root / "style" / "SKILL.md").read_text(encoding="utf-8").split("---\n", 2)
    assert yaml.safe_load(header) == {"name": "style", "description": 'Tricky: "quotes" # é'}
    assert body.strip() == "Body"
    assert (root / "style" / "ref" / "a.md").read_bytes() == b"one\ntwo\n"  # no newline translation
    assert (root / "other" / "SKILL.md").exists()


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_content_with_its_own_frontmatter_is_used_as_is(tmp_path: Path, newline: str) -> None:
    content = newline.join(["---", "name: style", "---", "Body"])
    materialize([skill(content=content)], tmp_path)
    assert (tmp_path / "style" / "SKILL.md").read_bytes() == content.encode()


def test_content_starting_with_a_horizontal_rule_still_gets_frontmatter(tmp_path: Path) -> None:
    materialize([skill(content="----\nBody")], tmp_path)
    assert (tmp_path / "style" / "SKILL.md").read_text().startswith("---\nname: style\n")


@pytest.mark.parametrize(
    "path",
    [
        "../x",
        "a/../../x",
        "/etc/x",
        "C:/x",
        "C:x",
        "..\\x",
        "\\x",
        "a:stream",
        "",
        ".",
        "SKILL.md",
        "skill.MD",
    ],
)
def test_unsafe_file_paths_are_rejected(tmp_path: Path, path: str) -> None:
    with pytest.raises(ConfigError, match="Skill 'style': invalid file path"):
        materialize([skill(files={path: "x"})], tmp_path / "skills")
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize("name", ["..", ".", "a/b", "a\\b", "c:", "", "trailing."])
def test_names_that_are_not_safe_folder_names_are_rejected(tmp_path: Path, name: str) -> None:
    with pytest.raises(ConfigError, match="cannot be used as a file name"):
        materialize([skill(name=name)], tmp_path)
