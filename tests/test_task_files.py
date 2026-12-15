"""Tests for read-only task file tree, file content preview, and local port discovery."""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, task_files
from looper.agents.ops import ErrorCode, OpError
from looper.agents.projects import RequestError


def _mock_task(
    monkeypatch: pytest.MonkeyPatch,
    *,
    task: dict | None,
    worktree: dict | None = None,
) -> None:
    monkeypatch.setattr(task_files.tasks, "get_task", AsyncMock(return_value=task))
    monkeypatch.setattr(task_files.task_worktrees, "get", AsyncMock(return_value=worktree))


def test_read_file_tree_excludes_noise_dirs_and_symlinks_and_truncates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret", encoding="utf-8")

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "README.md").write_text("# Hello\n", encoding="utf-8")
    (ws / "src").mkdir()
    (ws / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    for ignored in (".git", "node_modules", ".venv", "__pycache__", "dist", "target"):
        d = ws / ignored
        d.mkdir()
        (d / "noise.txt").write_text("ignore me", encoding="utf-8")
    (ws / "escape_file.txt").symlink_to(outside / "secret.txt")
    (ws / "escape_dir").symlink_to(outside)

    _mock_task(monkeypatch, task={"id": "t1", "work_dir": str(ws), "workspace_mode": "in_place"})

    res = asyncio.run(task_files.read_file_tree("t1", max_entries=50))
    assert res["kind"] == "ok"
    assert res["truncated"] is False
    assert res["reason"] is None
    paths = [e["path"] for e in res["entries"]]
    assert paths == ["src", "src/main.py", "README.md"]
    assert res["entries"][0] == {"path": "src", "kind": "dir", "size": 0}
    assert res["entries"][1]["kind"] == "file" and res["entries"][1]["size"] > 0
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/files_list").result, res)

    capped = asyncio.run(task_files.read_file_tree("t1", max_entries=2))
    assert capped["kind"] == "ok"
    assert capped["truncated"] is True
    assert len(capped["entries"]) == 2


def test_read_file_tree_worktree_subdir_and_removed_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    (repo / "sub" / "inside.txt").write_text("ok", encoding="utf-8")
    (repo / "sibling.txt").write_text("do not leak", encoding="utf-8")

    _mock_task(
        monkeypatch,
        task={"id": "t1", "work_dir": str(repo / "sub"), "workspace_mode": "worktree"},
        worktree={"task_id": "t1", "path": str(repo), "subdir": "sub", "state": "active"},
    )
    res = asyncio.run(task_files.read_file_tree("t1"))
    assert res["kind"] == "ok"
    assert [e["path"] for e in res["entries"]] == ["inside.txt"]

    # Removed worktree must not fall back to the operator checkout.
    _mock_task(
        monkeypatch,
        task={"id": "t1", "work_dir": str(repo), "workspace_mode": "worktree"},
        worktree={"task_id": "t1", "path": str(repo), "subdir": "", "state": "removed"},
    )
    gone = asyncio.run(task_files.read_file_tree("t1"))
    assert gone["kind"] == "unavailable"
    assert gone["reason"] == "workspace_missing"
    assert gone["entries"] == []


def test_read_file_content_text_markdown_image_binary_and_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "doc.md").write_text("# 标题\n\n你好世界\n", encoding="utf-8")
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    (ws / "logo.png").write_bytes(png_bytes)
    (ws / "icon.svg").write_text("<svg><circle r='5'/></svg>", encoding="utf-8")
    (ws / "blob.bin").write_bytes(b"\x00\x01\x02\x03\xff\xfe")
    # Multibyte UTF-8 text to test safe boundary truncation.
    (ws / "utf8.txt").write_text("中文测试" * 20, encoding="utf-8")

    _mock_task(monkeypatch, task={"id": "t1", "work_dir": str(ws), "workspace_mode": "in_place"})
    schema = api_v1.find("POST", "/api/v1/tasks/file_read").result

    md = asyncio.run(task_files.read_file_content("t1", "doc.md"))
    assert md["kind"] == "ok"
    assert md["encoding"] == "utf-8"
    assert md["mime_type"] == "text/markdown"
    assert md["binary"] is False
    assert "# 标题" in md["content"]
    api_v1.validate_arguments(schema, md)

    img = asyncio.run(task_files.read_file_content("t1", "logo.png"))
    assert img["kind"] == "ok"
    assert img["encoding"] == "base64"
    assert img["mime_type"] == "image/png"
    assert img["binary"] is False
    assert img["content"] == f"data:image/png;base64,{base64.b64encode(png_bytes).decode('ascii')}"
    api_v1.validate_arguments(schema, img)

    svg = asyncio.run(task_files.read_file_content("t1", "icon.svg"))
    assert svg["kind"] == "ok"
    assert svg["encoding"] == "base64"
    assert svg["mime_type"] == "image/svg+xml"
    assert svg["content"].startswith("data:image/svg+xml;base64,")

    binary = asyncio.run(task_files.read_file_content("t1", "blob.bin"))
    assert binary["kind"] == "ok"
    assert binary["binary"] is True
    assert binary["encoding"] is None
    assert binary["content"] == ""
    api_v1.validate_arguments(schema, binary)

    # 10 bytes splits inside the 4th 3-byte Chinese character; decoder must still treat it as UTF-8.
    trunc = asyncio.run(task_files.read_file_content("t1", "utf8.txt", max_bytes=10))
    assert trunc["kind"] == "ok"
    assert trunc["truncated"] is True
    assert trunc["binary"] is False
    assert trunc["encoding"] == "utf-8"
    assert trunc["content"] == "中文测"


def test_read_file_content_refuses_traversal_and_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope", encoding="utf-8")

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "dir").mkdir()
    (ws / "link.txt").symlink_to(outside / "secret.txt")
    (ws / "dir_link").symlink_to(outside)

    _mock_task(monkeypatch, task={"id": "t1", "work_dir": str(ws), "workspace_mode": "in_place"})

    for bad in ("../outside/secret.txt", "/etc/passwd", "a\\b", "", "."):
        with pytest.raises(ValueError, match="relative path"):
            asyncio.run(task_files.read_file_content("t1", bad))

    with pytest.raises(ValueError, match="symlink"):
        asyncio.run(task_files.read_file_content("t1", "link.txt"))

    with pytest.raises(ValueError, match="symlink"):
        asyncio.run(task_files.read_file_content("t1", "dir_link/secret.txt"))

    missing = asyncio.run(task_files.read_file_content("t1", "does_not_exist.txt"))
    assert missing["kind"] == "unavailable" and missing["reason"] == "not_found"

    not_file = asyncio.run(task_files.read_file_content("t1", "dir"))
    assert not_file["kind"] == "unavailable" and not_file["reason"] == "not_a_file"


def test_list_local_ports_parses_filters_and_handles_missing_lsof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_task(monkeypatch, task={"id": "t1", "work_dir": "/tmp", "workspace_mode": "in_place"})

    own_pid = os.getpid()
    sample_lsof = "\n".join([
        "COMMAND   PID USER   FD   TYPE DEVICE SIZE/OFF NODE NAME",
        f"python3  {own_pid} alice  10u  IPv4 0x1 0t0 TCP 127.0.0.1:8767 (LISTEN)",
        "postgres 1001 alice  11u  IPv4 0x2 0t0 TCP 127.0.0.1:5432 (LISTEN)",
        "postgres 1002 alice  12u  IPv4 0x3 0t0 TCP 127.0.0.1:54329 (LISTEN)",
        "looper   1003 alice  13u  IPv4 0x4 0t0 TCP 127.0.0.1:9999 (LISTEN)",
        "vite     2001 alice  14u  IPv6 0x5 0t0 TCP [::1]:5173 (LISTEN)",
        "vite     2001 alice  15u  IPv4 0x6 0t0 TCP 127.0.0.1:5173 (LISTEN)",
        "next     2002 alice  16u  IPv6 0x7 0t0 TCP [::1]:3000 (LISTEN)",
        "python3  2003 alice  17u  IPv4 0x8 0t0 TCP localhost:8080 (LISTEN)",
        "ControlC 2004 alice  18u  IPv4 0x9 0t0 TCP *:7000 (LISTEN)",
        "lanapp   2005 alice  19u  IPv4 0xa 0t0 TCP 192.168.1.10:4000 (LISTEN)",
    ])

    def fake_run(argv, **kwargs):
        assert argv[0] == "lsof"
        assert "-nP" in argv and "-iTCP" in argv and "-sTCP:LISTEN" in argv
        assert kwargs.get("timeout") == task_files.PORT_DISCOVERY_TIMEOUT_SECONDS
        return subprocess.CompletedProcess(argv, 0, stdout=sample_lsof, stderr="")

    monkeypatch.setattr(task_files.subprocess, "run", fake_run)
    res = asyncio.run(task_files.list_local_ports("t1", exclude_ports=(9999,)))
    assert res["task_id"] == "t1"
    assert res["ports"] == [
        {"port": 3000, "host": "[::1]", "process": "next", "pid": 2002, "url": "http://localhost:3000"},
        {"port": 5173, "host": "127.0.0.1", "process": "vite", "pid": 2001, "url": "http://127.0.0.1:5173"},
        {"port": 8080, "host": "localhost", "process": "python3", "pid": 2003, "url": "http://localhost:8080"},
    ]
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/tasks/ports_list").result, res)

    # Graceful empty fallback when lsof is unavailable or times out.
    def missing_lsof(*args, **kwargs):
        raise FileNotFoundError("lsof")

    monkeypatch.setattr(task_files.subprocess, "run", missing_lsof)
    assert asyncio.run(task_files.list_local_ports("t1")) == {"task_id": "t1", "ports": []}

    def slow_lsof(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 2.0)

    monkeypatch.setattr(task_files.subprocess, "run", slow_lsof)
    assert asyncio.run(task_files.list_local_ports("t1")) == {"task_id": "t1", "ports": []}


def test_v1_domain_dispatch_and_missing_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.txt").write_text("world", encoding="utf-8")
    _mock_task(monkeypatch, task={"id": "t1", "work_dir": str(ws), "workspace_mode": "in_place"})

    op_list = api_v1.find("POST", "/api/v1/tasks/files_list")
    op_read = api_v1.find("POST", "/api/v1/tasks/file_read")
    op_ports = api_v1.find("POST", "/api/v1/tasks/ports_list")
    assert op_list and op_read and op_ports

    domain = api_v1.domain_for(op_list)
    listed = asyncio.run(domain.run(SimpleNamespace(_port=8767), op_list, {"task_id": "t1"}, api_v1.OPERATOR, {}))
    assert listed["entries"] == [{"path": "hello.txt", "kind": "file", "size": 5}]

    loaded = asyncio.run(domain.run(SimpleNamespace(_port=8767), op_read, {"task_id": "t1", "path": "hello.txt"}, api_v1.OPERATOR, {}))
    assert loaded["content"] == "world"

    monkeypatch.setattr(task_files.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "", ""))
    ports = asyncio.run(domain.run(SimpleNamespace(_port=8767), op_ports, {"task_id": "t1"}, api_v1.OPERATOR, {}))
    assert ports == {"task_id": "t1", "ports": []}

    _mock_task(monkeypatch, task=None)
    with pytest.raises(RequestError):
        asyncio.run(task_files.read_file_tree("missing"))
    with pytest.raises(OpError) as exc:
        asyncio.run(domain.run(SimpleNamespace(_port=8767), op_list, {"task_id": "missing"}, api_v1.OPERATOR, {}))
    assert exc.value.code is ErrorCode.NOT_FOUND
