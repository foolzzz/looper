"""Tests for bounded unified diff reading (`looper.agents.task_changes.read_diff` and `tasks.diff`)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, task_changes


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    return repo


def test_read_diff_working_tree_modified_untracked_and_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    (repo / "app.py").write_text("line1\nchanged\nline3\nadded\n", encoding="utf-8")
    (repo / "notes.txt").write_text("hello\nworld\n", encoding="utf-8")
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02\x03")

    monkeypatch.setattr(task_changes.tasks, "get_task", AsyncMock(return_value={
        "id": "t1", "work_dir": str(repo), "workspace_mode": "in_place",
    }))
    monkeypatch.setattr(task_changes.task_worktrees, "get", AsyncMock(return_value=None))

    result = asyncio.run(task_changes.read_diff("t1"))
    assert result["kind"] == "ok"
    assert result["scope"] == "working_tree"
    by_path = {f["path"]: f for f in result["files"]}
    assert set(by_path) == {"app.py", "notes.txt", "blob.bin"}

    assert by_path["app.py"]["status"] == "modified"
    assert by_path["app.py"]["additions"] == 2
    assert by_path["app.py"]["deletions"] == 1
    assert "+changed" in by_path["app.py"]["patch"]

    assert by_path["notes.txt"]["status"] == "untracked"
    assert by_path["notes.txt"]["additions"] == 2
    assert "+hello" in by_path["notes.txt"]["patch"]

    assert by_path["blob.bin"]["binary"] is True
    assert by_path["blob.bin"]["patch"] == ""

    # Single path filter returns only that file and conforms to the v1 response schema.
    filtered = asyncio.run(task_changes.read_diff("t1", path="app.py", context_lines=1))
    assert [f["path"] for f in filtered["files"]] == ["app.py"]
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/diff").result, filtered)


def test_read_diff_rejects_traversal_and_bad_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_changes.tasks, "get_task", AsyncMock(return_value={
        "id": "t1", "work_dir": str(tmp_path), "workspace_mode": "in_place",
    }))
    monkeypatch.setattr(task_changes.task_worktrees, "get", AsyncMock(return_value=None))

    with pytest.raises(ValueError, match="relative path"):
        asyncio.run(task_changes.read_diff("t1", path="../secret.txt"))
    with pytest.raises(ValueError, match="relative path"):
        asyncio.run(task_changes.read_diff("t1", path="/etc/passwd"))
    with pytest.raises(ValueError, match="context_lines"):
        asyncio.run(task_changes.read_diff("t1", context_lines=99))


def test_read_diff_bounds_large_patch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    (repo / "big.txt").write_text("x" * (task_changes.MAX_FILE_PATCH_BYTES + 4096) + "\n", encoding="utf-8")

    monkeypatch.setattr(task_changes.tasks, "get_task", AsyncMock(return_value={
        "id": "t1", "work_dir": str(repo), "workspace_mode": "in_place",
    }))
    monkeypatch.setattr(task_changes.task_worktrees, "get", AsyncMock(return_value=None))

    result = asyncio.run(task_changes.read_diff("t1", path="big.txt"))
    assert result["kind"] == "ok"
    assert result["truncated"] is True
    assert result["files"][0]["truncated"] is True
