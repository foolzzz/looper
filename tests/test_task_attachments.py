"""Tests for confined task workspace multimodal attachments (``.looper-attachments/``)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, mobile_auth, task_attachments, task_files
from looper.agents.ops import ErrorCode, OpError


def _mock_task(
    monkeypatch: pytest.MonkeyPatch,
    *,
    task: dict[str, Any] | None,
    worktree: dict[str, Any] | None = None,
) -> None:
    monkeypatch.setattr(task_files.tasks, "get_task", AsyncMock(return_value=task))
    monkeypatch.setattr(task_files.task_worktrees, "get", AsyncMock(return_value=worktree))


def test_upload_list_delete_happy_path_and_readonly_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    _mock_task(monkeypatch, task={"id": "t-att", "work_dir": str(ws), "workspace_mode": "in_place"})

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake-png-payload"
    pdf_bytes = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
    log_bytes = b"2026-12-15T06:00:00Z ERROR boom stacktrace\n"

    # Initial list on empty workspace succeeds with empty list and does not create folder.
    initial = asyncio.run(task_attachments.list_attachments("t-att"))
    assert initial == {
        "task_id": "t-att",
        "kind": "ok",
        "directory": ".looper-attachments",
        "attachments": [],
        "reason": None,
    }
    assert not (ws / ".looper-attachments").exists()
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/attachments_list").result, initial)

    # Upload PNG, PDF (with data URI prefix), and log bundle.
    up_png = asyncio.run(
        task_attachments.upload_attachment(
            "t-att",
            filename="screen shot (1).png",
            content_base64=base64.b64encode(png_bytes).decode("ascii"),
        )
    )
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/attachment_upload").result, up_png)
    att_png = up_png["attachment"]
    assert att_png["filename"] == "screen_shot_1_.png"
    assert att_png["mime_type"] == "image/png"
    assert att_png["size_bytes"] == len(png_bytes)
    assert att_png["sha256"] == hashlib.sha256(png_bytes).hexdigest()
    assert att_png["relative_path"] == f".looper-attachments/{att_png['stored_name']}"

    materialized = ws / att_png["relative_path"]
    assert materialized.is_file()
    assert materialized.read_bytes() == png_bytes
    assert stat.S_IMODE(materialized.stat().st_mode) == 0o444

    up_pdf = asyncio.run(
        task_attachments.upload_attachment(
            "t-att",
            filename="spec.pdf",
            content_base64=f"data:application/pdf;base64,{base64.b64encode(pdf_bytes).decode('ascii')}",
        )
    )
    assert up_pdf["attachment"]["mime_type"] == "application/pdf"
    assert up_pdf["attachment"]["sha256"] == hashlib.sha256(pdf_bytes).hexdigest()

    up_log = asyncio.run(
        task_attachments.upload_attachment(
            "t-att",
            filename="crash.log",
            content_base64=base64.b64encode(log_bytes).decode("ascii"),
            mime_type="text/plain",
        )
    )
    assert up_log["attachment"]["mime_type"] == "text/plain"

    # Metadata JSON index exists and matches.
    index_data = json.loads((ws / ".looper-attachments" / "index.json").read_text(encoding="utf-8"))
    assert index_data["version"] == 1
    assert len(index_data["attachments"]) == 3

    listed = asyncio.run(task_attachments.list_attachments("t-att"))
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/attachments_list").result, listed)
    assert [item["attachment_id"] for item in listed["attachments"]] == [
        att_png["attachment_id"],
        up_pdf["attachment"]["attachment_id"],
        up_log["attachment"]["attachment_id"],
    ]

    # Delete the PNG attachment and verify file removal + index update.
    deleted = asyncio.run(
        task_attachments.delete_attachment("t-att", attachment_id=att_png["attachment_id"])
    )
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/attachment_delete").result, deleted)
    assert deleted == {
        "task_id": "t-att",
        "attachment_id": att_png["attachment_id"],
        "deleted": True,
    }
    assert not materialized.exists()

    after = asyncio.run(task_attachments.list_attachments("t-att"))
    assert len(after["attachments"]) == 2
    assert all(item["attachment_id"] != att_png["attachment_id"] for item in after["attachments"])

    # Deleting again raises NOT_FOUND.
    with pytest.raises(OpError) as exc_info:
        asyncio.run(task_attachments.delete_attachment("t-att", attachment_id=att_png["attachment_id"]))
    assert exc_info.value.code is ErrorCode.NOT_FOUND


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        ".",
        "..",
        "../secret.png",
        "..\\secret.png",
        "dir/file.png",
        "dir\\file.png",
        "foo..bar.txt",
        "bad\x00name.log",
        "index.json",
        "INDEX.JSON",
    ],
)
def test_upload_refuses_traversal_and_reserved_filenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_name: str,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _mock_task(monkeypatch, task={"id": "t-bad", "work_dir": str(ws), "workspace_mode": "in_place"})

    payload = base64.b64encode(b"hello").decode("ascii")
    with pytest.raises(OpError) as exc_info:
        asyncio.run(task_attachments.upload_attachment("t-bad", filename=bad_name, content_base64=payload))
    assert exc_info.value.code is ErrorCode.INVALID
    assert not (ws / ".looper-attachments").exists()


def test_refuses_symlink_attachments_dir_and_symlink_index_and_symlink_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("do not touch", encoding="utf-8")

    ws = tmp_path / "ws"
    ws.mkdir()
    _mock_task(monkeypatch, task={"id": "t-sym", "work_dir": str(ws), "workspace_mode": "in_place"})

    # Case 1: .looper-attachments itself is a symlink to outside directory.
    (ws / ".looper-attachments").symlink_to(outside)
    payload = base64.b64encode(b"data").decode("ascii")
    with pytest.raises(OpError) as exc_info:
        asyncio.run(task_attachments.upload_attachment("t-sym", filename="a.log", content_base64=payload))
    assert exc_info.value.code is ErrorCode.INVALID
    with pytest.raises(OpError) as list_exc:
        asyncio.run(task_attachments.list_attachments("t-sym"))
    assert list_exc.value.code is ErrorCode.INVALID
    assert list(outside.iterdir()) == [secret]

    # Case 2: real .looper-attachments dir, but index.json is a symlink.
    (ws / ".looper-attachments").unlink()
    att_dir = ws / ".looper-attachments"
    att_dir.mkdir()
    (att_dir / "index.json").symlink_to(secret)
    with pytest.raises(OpError) as idx_exc:
        asyncio.run(task_attachments.upload_attachment("t-sym", filename="a.log", content_base64=payload))
    assert idx_exc.value.code is ErrorCode.INVALID
    assert secret.read_text(encoding="utf-8") == "do not touch"

    # Case 3: a stored attachment replaced by a symlink is omitted on list and refused on delete.
    (att_dir / "index.json").unlink()
    up = asyncio.run(task_attachments.upload_attachment("t-sym", filename="ok.log", content_base64=payload))
    att = up["attachment"]
    target_path = att_dir / att["stored_name"]
    os.unlink(target_path)
    target_path.symlink_to(secret)

    listed = asyncio.run(task_attachments.list_attachments("t-sym"))
    assert listed["attachments"] == []

    with pytest.raises(OpError) as del_exc:
        asyncio.run(task_attachments.delete_attachment("t-sym", attachment_id=att["attachment_id"]))
    assert del_exc.value.code is ErrorCode.INVALID
    assert secret.exists()


def test_upload_refuses_oversize_over_10_mib_and_invalid_base64(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _mock_task(monkeypatch, task={"id": "t-cap", "work_dir": str(ws), "workspace_mode": "in_place"})

    # 10 MiB + 1 byte decoded must be rejected.
    oversize = base64.b64encode(b"x" * (task_attachments.MAX_ATTACHMENT_BYTES + 1)).decode("ascii")
    with pytest.raises(OpError) as cap_exc:
        asyncio.run(task_attachments.upload_attachment("t-cap", filename="big.log", content_base64=oversize))
    assert cap_exc.value.code is ErrorCode.INVALID
    assert "10 MiB" in str(cap_exc.value)

    # Invalid base64 payloads must be rejected.
    for bad_b64 in ("", "not!valid@base64", "abc", "   ", "data:image/png;base64,!!!"):
        with pytest.raises(OpError) as b64_exc:
            asyncio.run(task_attachments.upload_attachment("t-cap", filename="bad.png", content_base64=bad_b64))
        assert b64_exc.value.code is ErrorCode.INVALID

    # Invalid attachment_id on delete must be rejected.
    for bad_id in ("../etc", "att/123", "att..1", ""):
        with pytest.raises(OpError) as id_exc:
            asyncio.run(task_attachments.delete_attachment("t-cap", attachment_id=bad_id))
        assert id_exc.value.code is ErrorCode.INVALID


def test_v1_domain_dispatch_and_mobile_read_only_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _mock_task(monkeypatch, task={"id": "t-v1", "work_dir": str(ws), "workspace_mode": "in_place"})

    list_op = api_v1.find("POST", "/api/v1/tasks/attachments_list")
    upload_op = api_v1.find("POST", "/api/v1/tasks/attachment_upload")
    delete_op = api_v1.find("POST", "/api/v1/tasks/attachment_delete")
    assert list_op is not None and upload_op is not None and delete_op is not None

    assert list_op.operator_only and list_op.risk == "read"
    assert upload_op.operator_only and upload_op.risk == "write"
    assert delete_op.operator_only and delete_op.risk == "write"

    # Read-only mobile device may list attachments, but is denied upload and delete.
    assert mobile_auth.is_read_only_allowed(list_op) is True
    assert mobile_auth.is_read_only_allowed(upload_op) is False
    assert mobile_auth.is_read_only_allowed(delete_op) is False

    domain = api_v1.domain_for(upload_op)
    uploaded = asyncio.run(
        domain.run(
            None,
            upload_op,
            {
                "task_id": "t-v1",
                "filename": "trace.txt",
                "content_base64": base64.b64encode(b"stack trace line 1").decode("ascii"),
            },
            api_v1.OPERATOR,
            {},
        )
    )
    att_id = uploaded["attachment"]["attachment_id"]
    listed = asyncio.run(domain.run(None, list_op, {"task_id": "t-v1"}, api_v1.OPERATOR, {}))
    assert len(listed["attachments"]) == 1 and listed["attachments"][0]["attachment_id"] == att_id
    deleted = asyncio.run(
        domain.run(None, delete_op, {"task_id": "t-v1", "attachment_id": att_id}, api_v1.OPERATOR, {})
    )
    assert deleted["deleted"] is True


def test_missing_workspace_returns_unavailable_on_list_and_conflict_on_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_task(
        monkeypatch,
        task={"id": "t-gone", "work_dir": "/nonexistent/looper-test-ws", "workspace_mode": "worktree"},
        worktree={"task_id": "t-gone", "path": "/nonexistent/looper-test-ws", "subdir": "", "state": "removed"},
    )
    listed = asyncio.run(task_attachments.list_attachments("t-gone"))
    assert listed["kind"] == "unavailable"
    assert listed["reason"] == "workspace_missing"
    assert listed["attachments"] == []

    with pytest.raises(OpError) as exc_info:
        asyncio.run(
            task_attachments.upload_attachment(
                "t-gone",
                filename="a.log",
                content_base64=base64.b64encode(b"hi").decode("ascii"),
            )
        )
    assert exc_info.value.code is ErrorCode.CONFLICT
