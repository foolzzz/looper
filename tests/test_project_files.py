"""Tests for project-scope confined file tree, preview read, and optimistic-lock writes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, task_files
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import project_files as project_files_domain


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mock_project(monkeypatch: pytest.MonkeyPatch, project: dict | None) -> None:
    monkeypatch.setattr(project_files_domain.db_projects, "get_project", AsyncMock(return_value=project))


def test_project_files_operations_registered_operator_machine() -> None:
    for path, op_id, risk in (
        ("/api/v1/projects/files_list", "projects.files_list", "read"),
        ("/api/v1/projects/file_read", "projects.file_read", "read"),
        ("/api/v1/projects/file_write", "projects.file_write", "write"),
    ):
        op = api_v1.find("POST", path)
        assert op is not None
        assert op.operation_id == op_id
        assert op.risk == risk
        assert op.operator_only is True
        assert op.level is ActionLevel.MACHINE


def test_project_files_list_and_read_confinement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret", encoding="utf-8")

    ws = tmp_path / "project-ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "index.ts").write_text("export const ok = true;\n", encoding="utf-8")
    (ws / "README.md").write_text("# Project\n", encoding="utf-8")
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    (ws / "logo.png").write_bytes(png_bytes)
    (ws / "blob.bin").write_bytes(b"\x00\x01\x02\xff")
    for ignored in (".git", "node_modules", ".venv"):
        d = ws / ignored
        d.mkdir()
        (d / "skip.txt").write_text("skip", encoding="utf-8")
    (ws / "escape_file.txt").symlink_to(outside / "secret.txt")
    (ws / "escape_dir").symlink_to(outside)

    _mock_project(monkeypatch, {"id": "p-1", "name": "Demo", "work_dir": str(ws)})

    op_list = api_v1.find("POST", "/api/v1/projects/files_list")
    op_read = api_v1.find("POST", "/api/v1/projects/file_read")
    assert op_list and op_read
    domain = api_v1.domain_for(op_list)

    listed = asyncio.run(domain.run(SimpleNamespace(), op_list, {"project_id": "p-1"}, api_v1.OPERATOR, {}))
    api_v1.validate_arguments(op_list.result, listed)
    assert listed["project_id"] == "p-1"
    assert listed["kind"] == "ok"
    assert [e["path"] for e in listed["entries"]] == ["src", "src/index.ts", "blob.bin", "logo.png", "README.md"]

    text_file = asyncio.run(
        domain.run(SimpleNamespace(), op_read, {"project_id": "p-1", "path": "src/index.ts"}, api_v1.OPERATOR, {})
    )
    api_v1.validate_arguments(op_read.result, text_file)
    assert text_file["kind"] == "ok"
    assert text_file["encoding"] == "utf-8"
    assert text_file["content"] == "export const ok = true;\n"
    assert text_file["sha256"] == _sha256_bytes(b"export const ok = true;\n")

    img_file = asyncio.run(
        domain.run(SimpleNamespace(), op_read, {"project_id": "p-1", "path": "logo.png"}, api_v1.OPERATOR, {})
    )
    assert img_file["encoding"] == "base64"
    assert img_file["content"] == f"data:image/png;base64,{base64.b64encode(png_bytes).decode('ascii')}"

    bin_file = asyncio.run(
        domain.run(SimpleNamespace(), op_read, {"project_id": "p-1", "path": "blob.bin"}, api_v1.OPERATOR, {})
    )
    assert bin_file["binary"] is True

    # Traversal and symlink escapes are rejected.
    for bad in ("../outside/secret.txt", "/etc/passwd", "escape_file.txt", "escape_dir/secret.txt"):
        with pytest.raises(OpError) as exc_info:
            asyncio.run(domain.run(SimpleNamespace(), op_read, {"project_id": "p-1", "path": bad}, api_v1.OPERATOR, {}))
        assert exc_info.value.code is ErrorCode.INVALID_PATH

    # Missing work_dir returns kind=unavailable; missing project returns NOT_FOUND.
    _mock_project(monkeypatch, {"id": "p-empty", "name": "Empty", "work_dir": ""})
    unavailable = asyncio.run(domain.run(SimpleNamespace(), op_list, {"project_id": "p-empty"}, api_v1.OPERATOR, {}))
    assert unavailable["kind"] == "unavailable"
    assert unavailable["reason"] == "workspace_missing"

    _mock_project(monkeypatch, None)
    with pytest.raises(OpError) as exc_missing:
        asyncio.run(domain.run(SimpleNamespace(), op_list, {"project_id": "p-missing"}, api_v1.OPERATOR, {}))
    assert exc_missing.value.code is ErrorCode.NOT_FOUND


def test_project_file_write_optimistic_lock_and_confinement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("secret", encoding="utf-8")

    ws = tmp_path / "project-ws"
    (ws / ".git").mkdir(parents=True)
    (ws / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    target = ws / "notes.md"
    target.write_text("# v1\n", encoding="utf-8")
    os.chmod(target, 0o640)
    (ws / "link.txt").symlink_to(secret)

    _mock_project(monkeypatch, {"id": "p-1", "name": "Demo", "work_dir": str(ws)})
    op_read = api_v1.find("POST", "/api/v1/projects/file_read")
    op_write = api_v1.find("POST", "/api/v1/projects/file_write")
    assert op_read and op_write
    domain = api_v1.domain_for(op_write)

    loaded = asyncio.run(domain.run(SimpleNamespace(), op_read, {"project_id": "p-1", "path": "notes.md"}, api_v1.OPERATOR, {}))
    sha1 = loaded["sha256"]

    # Happy path write updates content and preserves mode.
    updated = "# v2\n"
    written = asyncio.run(
        domain.run(
            SimpleNamespace(),
            op_write,
            {"project_id": "p-1", "path": "notes.md", "content": updated, "expected_sha256": sha1},
            api_v1.OPERATOR,
            {},
        )
    )
    api_v1.validate_arguments(op_write.result, written)
    assert written["sha256"] == _sha256_bytes(updated.encode("utf-8"))
    assert target.read_text(encoding="utf-8") == updated
    assert stat.S_IMODE(target.stat().st_mode) == 0o640

    # Stale expected_sha256 returns 409 CONFLICT and preserves disk content.
    with pytest.raises(OpError) as exc_conflict:
        asyncio.run(
            domain.run(
                SimpleNamespace(),
                op_write,
                {"project_id": "p-1", "path": "notes.md", "content": "# stale\n", "expected_sha256": sha1},
                api_v1.OPERATOR,
                {},
            )
        )
    assert exc_conflict.value.code is ErrorCode.CONFLICT
    assert exc_conflict.value.details == {"reason": "sha256_mismatch", "state": written["sha256"]}
    assert target.read_text(encoding="utf-8") == updated

    # Symlink, traversal, and .git writes are rejected with INVALID_PATH.
    for bad in ("link.txt", "../outside/secret.txt", ".git/config"):
        with pytest.raises(OpError) as exc_bad:
            asyncio.run(
                domain.run(
                    SimpleNamespace(),
                    op_write,
                    {"project_id": "p-1", "path": bad, "content": "nope", "expected_sha256": _sha256_bytes(b"secret")},
                    api_v1.OPERATOR,
                    {},
                )
            )
        assert exc_bad.value.code is ErrorCode.INVALID_PATH

    # Oversized (> 1 MiB) payload is rejected with INVALID.
    with pytest.raises(OpError) as exc_big:
        asyncio.run(
            domain.run(
                SimpleNamespace(),
                op_write,
                {
                    "project_id": "p-1",
                    "path": "notes.md",
                    "content": "a" * (task_files.HARD_MAX_BYTES + 1),
                    "expected_sha256": written["sha256"],
                },
                api_v1.OPERATOR,
                {},
            )
        )
    assert exc_big.value.code is ErrorCode.INVALID
    assert secret.read_text(encoding="utf-8") == "secret"
