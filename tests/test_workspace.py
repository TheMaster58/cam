"""Detecting which files a step created, changed or deleted."""

from __future__ import annotations

from pathlib import Path

import pytest

from cam.workspace import diff, load_ignore, snapshot


def write(root: Path, rel: str, text: str = "x") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def files(root: Path) -> set[str]:
    return set(snapshot(root, load_ignore(root)))


def test_added_modified_and_deleted(tmp_path: Path) -> None:
    for name in ("same.txt", "dir/bigger.txt", "same_size.txt", "gone.txt"):
        write(tmp_path, name, "abc")
    ignore = load_ignore(tmp_path)
    before = snapshot(tmp_path, ignore)
    write(tmp_path, "same.txt", "abc")  # rewritten with the same content: not a change
    write(tmp_path, "dir/bigger.txt", "abcdef")
    write(tmp_path, "same_size.txt", "xyz")
    (tmp_path / "gone.txt").unlink()
    write(tmp_path, "dir/new/a.txt")
    assert diff(before, snapshot(tmp_path, ignore)) == {
        "dir/bigger.txt": "modified",
        "dir/new/a.txt": "added",
        "gone.txt": "deleted",
        "same_size.txt": "modified",
    }


def test_default_ignores_apply_at_any_depth(tmp_path: Path) -> None:
    ignored = ["node_modules", ".cam", "__pycache__", "playwright-report", "test-results", ".git"]
    for name in ignored:
        write(tmp_path, f"{name}/a.txt")
        write(tmp_path, f"sub/{name}/a.txt")
    write(tmp_path, "sub/kept.txt")
    assert files(tmp_path) == {"sub/kept.txt"}


def test_git_file_of_a_worktree_is_ignored(tmp_path: Path) -> None:
    write(tmp_path, ".git", "gitdir: /somewhere")
    assert files(tmp_path) == set()


def test_cam_ignore_adds_patterns(tmp_path: Path) -> None:
    write(tmp_path, ".cam-ignore", "# comment\n*.log\n/build/\n!keep.log\n")
    for name in ("a.log", "keep.log", "build/x", "sub/build/x", "node_modules/x"):
        write(tmp_path, name)
    assert files(tmp_path) == {".cam-ignore", "keep.log", "sub/build/x"}


def test_symlinks_are_not_followed(tmp_path: Path) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    write(outside, "secret.txt")
    root.mkdir()
    try:
        (root / "dir").symlink_to(outside, target_is_directory=True)
        (root / "broken").symlink_to(root / "nowhere")
    except OSError:
        pytest.skip("creating symlinks is not permitted here")
    assert files(root) == {"dir", "broken"}
