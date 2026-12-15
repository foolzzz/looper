"""Tests for optimistic-lock task workspace file writes (tasks.file_write)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, mobile_auth, task_files
from looper.agents.ops import ErrorCode, OpError


def _mock_task(
    monkeypatch: pytest.MonkeyPatch,
    *,
    task: dict | None,
    worktree: dict | None = None,
) -> None:
    monkeypatch.setattr(task_files.tasks, "get_task", AsyncMock(return_value=task))
    monkeypatch.setattr(task_files.task_worktrees, "get", AsyncMock(return_value=worktree))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_file_write_happy_path_and_preserves_mode_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "workspace"
    (ws / "src").mkdir(parents=True)
    target = ws / "src" / "app.py"
    initial = "print('hello')\n"
    target.write_text(initial, encoding="utf-8")
    os.chmod(target, 0o640)

    _mock_task(monkeypatch, task={"id": "t-1", "work_dir": str(ws), "workspace_mode": "in_place"})

    loaded = asyncio.run(task_files.read_file_content("t-1", "src/app.py"))
    assert loaded["kind"] == "ok"
    assert loaded["sha256"] == _sha256_bytes(initial.encode("utf-8"))

    op_write = api_v1.find("POST", "/api/v1/tasks/file_write")
    assert op_write is not None
    domain = api_v1.domain_for(op_write)

    updated = "print('hello world 🌍')\n"
    result = asyncio.run(
        domain.run(
            SimpleNamespace(_port=8767),
            op_write,
            {
                "task_id": "t-1",
                "path": "src/app.py",
                "content": updated,
                "expected_sha256": loaded["sha256"],
            },
            api_v1.OPERATOR,
            {},
        )
    )
    api_v1.validate_arguments(op_write.result, result)

    expected_bytes = updated.encode("utf-8")
    assert result == {
        "path": "src/app.py",
        "sha256": _sha256_bytes(expected_bytes),
        "bytes_written": len(expected_bytes),
    }
    assert target.read_text(encoding="utf-8") == updated
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    # Ensure atomic temp file was cleaned up / replaced.
    assert [p.name for p in (ws / "src").iterdir()] == ["app.py"]


def test_file_write_conflict_returns_409_with_current_sha256_and_preserves_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    target = ws / "notes.md"
    original = "# v1\n"
    target.write_text(original, encoding="utf-8")

    _mock_task(monkeypatch, task={"id": "t-1", "work_dir": str(ws), "workspace_mode": "in_place"})

    loaded = asyncio.run(task_files.read_file_content("t-1", "notes.md"))
    stale_sha = loaded["sha256"]

    # Simulate an agent modifying the file concurrently before the user saves.
    agent_edit = "# v2 by agent\n"
    target.write_text(agent_edit, encoding="utf-8")
    current_sha = _sha256_bytes(agent_edit.encode("utf-8"))

    with pytest.raises(OpError) as exc_info:
        asyncio.run(task_files.write_file_content("t-1", "notes.md", "# stale user edit\n", stale_sha))

    err = exc_info.value
    assert err.code is ErrorCode.CONFLICT
    assert err.details == {"reason": "sha256_mismatch", "state": current_sha}
    status, payload = api_v1.error(err.code, str(err), details=err.details)
    assert status == "409 Conflict"
    assert payload["error"]["code"] == "conflict"
    assert payload["error"]["details"]["state"] == current_sha
    # Agent's edit MUST remain untouched on disk.
    assert target.read_text(encoding="utf-8") == agent_edit


def test_file_write_rejects_symlink_escapes_with_400_invalid_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("original secret", encoding="utf-8")
    secret_sha = _sha256_bytes(b"original secret")

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "link_file.txt").symlink_to(secret)
    (ws / "link_dir").symlink_to(outside)

    _mock_task(monkeypatch, task={"id": "t-1", "work_dir": str(ws), "workspace_mode": "in_place"})

    for symlink_path in ("link_file.txt", "link_dir/secret.txt"):
        with pytest.raises(OpError) as exc_info:
            asyncio.run(task_files.write_file_content("t-1", symlink_path, "pwned", secret_sha))
        assert exc_info.value.code is ErrorCode.INVALID_PATH
        status, payload = api_v1.error(exc_info.value.code, str(exc_info.value))
        assert status == "400 Bad Request"
        assert payload["error"]["code"] == "invalid_path"

    assert secret.read_text(encoding="utf-8") == "original secret"


def test_file_write_rejects_path_traversal_and_git_paths_with_400_invalid_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")

    ws = tmp_path / "workspace"
    (ws / ".git").mkdir(parents=True)
    (ws / ".git" / "config").write_text("[core]\n", encoding="utf-8")

    _mock_task(monkeypatch, task={"id": "t-1", "work_dir": str(ws), "workspace_mode": "in_place"})

    dummy_sha = "0" * 64
    for bad_path in (
        "../outside.txt",
        "sub/../../outside.txt",
        "/etc/passwd",
        "a\\b.txt",
        ".",
        "",
        ".git/config",
    ):
        with pytest.raises(OpError) as exc_info:
            asyncio.run(task_files.write_file_content("t-1", bad_path, "nope", dummy_sha))
        assert exc_info.value.code is ErrorCode.INVALID_PATH
        status, payload = api_v1.error(exc_info.value.code, str(exc_info.value))
        assert status == "400 Bad Request"
        assert payload["error"]["code"] == "invalid_path"

    assert outside.read_text(encoding="utf-8") == "outside"


def test_file_write_rejects_oversized_payload_and_binary_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    text_file = ws / "big.txt"
    text_file.write_text("small", encoding="utf-8")
    text_sha = _sha256_bytes(b"small")

    bin_file = ws / "blob.bin"
    bin_bytes = b"\x00\x01\x02\x03\xff\xfe"
    bin_file.write_bytes(bin_bytes)
    bin_sha = _sha256_bytes(bin_bytes)

    img_file = ws / "logo.png"
    img_bytes = b"\x89PNG\r\n\x1a\n"
    img_file.write_bytes(img_bytes)
    img_sha = _sha256_bytes(img_bytes)

    _mock_task(monkeypatch, task={"id": "t-1", "work_dir": str(ws), "workspace_mode": "in_place"})

    # > 1 MiB UTF-8 payload is rejected.
    oversized = "a" * (task_files.HARD_MAX_BYTES + 1)
    with pytest.raises(OpError) as exc_info:
        asyncio.run(task_files.write_file_content("t-1", "big.txt", oversized, text_sha))
    assert exc_info.value.code is ErrorCode.INVALID
    assert text_file.read_text(encoding="utf-8") == "small"

    # Multibyte UTF-8 exceeding 1 MiB in bytes (even with < 1_048_576 chars) is rejected.
    multibyte_oversized = "中" * (task_files.HARD_MAX_BYTES // 3 + 2)
    with pytest.raises(OpError) as exc_info:
        asyncio.run(task_files.write_file_content("t-1", "big.txt", multibyte_oversized, text_sha))
    assert exc_info.value.code is ErrorCode.INVALID

    # NUL byte in content is rejected.
    with pytest.raises(OpError) as exc_info:
        asyncio.run(task_files.write_file_content("t-1", "big.txt", "hello\x00world", text_sha))
    assert exc_info.value.code is ErrorCode.INVALID

    # Binary and image targets are rejected.
    with pytest.raises(OpError) as exc_info:
        asyncio.run(task_files.write_file_content("t-1", "blob.bin", "text", bin_sha))
    assert exc_info.value.code is ErrorCode.INVALID
    assert bin_file.read_bytes() == bin_bytes

    with pytest.raises(OpError) as exc_info:
        asyncio.run(task_files.write_file_content("t-1", "logo.png", "text", img_sha))
    assert exc_info.value.code is ErrorCode.INVALID
    assert img_file.read_bytes() == img_bytes


def test_file_write_denied_for_read_only_mobile_tokens_and_registered_as_operator_write() -> None:
    op = api_v1.find("POST", "/api/v1/tasks/file_write")
    assert op is not None
    assert op.operation_id == "tasks.file_write"
    assert op.risk == "write"
    assert op.operator_only is True
    assert "tasks.file_write" in mobile_auth._READ_ONLY_DENIED_OPS
    assert mobile_auth.is_read_only_allowed(op) is False
