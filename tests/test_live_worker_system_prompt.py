"""Tests for authentic startup system_prompt exposure in LiveWorkerPool.read_worker() and v1 API schema."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from looper.agents import api_v1, live_workers as lw_mod
from looper.agents.live_workers import (
    MAX_SYSTEM_PROMPT_READ_BYTES,
    LiveWorkerPool,
    _render_system_prompt,
    serialize_worker,
)


def _dispatch_row(
    *,
    dispatch_id: str = "lw-abc123",
    task_id: str | None = "task-1",
    seat_key: str = "backend@w1",
    role_kind: str = "work",
    role_key: str = "backend",
    dispatch_kind: str = "task",
) -> dict[str, Any]:
    return {
        "id": dispatch_id,
        "task_id": task_id,
        "manager_id": "manager",
        "seat_key": seat_key,
        "role_kind": role_kind,
        "role_key": role_key,
        "role_charter": "Own API endpoints.",
        "title": "API worker",
        "spec": "Implement endpoint",
        "state": "idle",
        "transport_mode": "duplex_chat",
        "worktree_mode": "shared",
        "work_dir": "/workspace/app",
        "owned_paths": ["looper/api/"],
        "turn_count": 1,
        "cached_input_tokens": 200,
        "total_input_tokens": 400,
        "review_mode": "async",
        "review_verdict": None,
        "last_reviewed_sha": None,
        "fast_fix_rounds": 0,
        "last_outcome": "succeeded",
        "last_summary": "Done",
        "files_modified": [],
        "keep_open": True,
        "idle_expires_at": None,
        "created_at": "2026-12-19T00:00:00Z",
        "updated_at": "2026-12-19T00:00:00Z",
        "ended_at": None,
        "dispatch_kind": dispatch_kind,
    }


def _patch_db(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> None:
    async def _get_dispatch(dispatch_id: str) -> dict[str, Any] | None:
        return row if dispatch_id == row["id"] else None

    async def _list_events(dispatch_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        del dispatch_id, limit
        return []

    async def _messages(task_id: str, *, limit: int = 50, newest_first: bool = True) -> list[dict[str, Any]]:
        del task_id, limit, newest_first
        return []

    monkeypatch.setattr(lw_mod.db_live_workers, "get_dispatch", _get_dispatch)
    monkeypatch.setattr(lw_mod.db_live_workers, "list_events", _list_events)
    monkeypatch.setattr(lw_mod.db_room, "messages", _messages)


def test_read_worker_returns_exact_task_worker_system_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = LiveWorkerPool(runtime_root=tmp_path)
    row = _dispatch_row(dispatch_id="lw-task1", task_id="task-42", seat_key="backend@w1")
    _patch_db(monkeypatch, row)

    prompt_path = pool._write_frozen_prompt(
        task_id="task-42",
        seat_key="backend@w1",
        role_kind="work",
        role_key="backend",
        role_charter="Own backend APIs.",
        owned_paths=["looper/agents/live_workers.py"],
        worktree_mode="worktree",
        dispatch_id="lw-task1",
        memory_markdown="## Module Memory\n- Keep handlers async.",
        knowledge_section="## Project Knowledge\n- Refer to docs/design.md",
    )
    expected = prompt_path.read_text(encoding="utf-8")
    assert expected == _render_system_prompt(
        seat_key="backend@w1",
        role_kind="work",
        role_key="backend",
        role_charter="Own backend APIs.",
        owned_paths=["looper/agents/live_workers.py"],
        worktree_mode="worktree",
        memory_markdown="## Module Memory\n- Keep handlers async.",
        knowledge_section="## Project Knowledge\n- Refer to docs/design.md",
    )

    # Lightweight serializer omits system_prompt so list/SSE payloads stay small.
    assert "system_prompt" not in serialize_worker(row)

    result = asyncio.run(pool.read_worker("lw-task1"))
    assert result["worker"]["dispatch_id"] == "lw-task1"
    assert result["worker"]["system_prompt"] == expected


def test_read_worker_returns_exact_direct_chat_system_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = LiveWorkerPool(runtime_root=tmp_path)
    row = _dispatch_row(
        dispatch_id="lw-direct99",
        task_id=None,
        seat_key="specialist@sec",
        dispatch_kind="direct_chat",
    )
    _patch_db(monkeypatch, row)

    prompt_path = pool._write_frozen_prompt(
        task_id=None,
        seat_key="specialist@sec",
        role_kind="work",
        role_key="security",
        role_charter="Audit auth flows.",
        owned_paths=["looper/auth/"],
        worktree_mode="shared",
        dispatch_id="lw-direct99",
        direct_chat=True,
    )
    expected = prompt_path.read_text(encoding="utf-8")
    assert "## Direct Workbench Session" in expected

    result = asyncio.run(pool.read_worker("lw-direct99"))
    assert result["worker"]["system_prompt"] == expected


def test_read_worker_returns_none_when_prompt_missing_or_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = LiveWorkerPool(runtime_root=tmp_path)
    row = _dispatch_row(dispatch_id="lw-missing", task_id="task-99", seat_key="worker@gone")
    _patch_db(monkeypatch, row)

    # Does not create .local/live-workers when absent and gracefully returns None.
    result = asyncio.run(pool.read_worker("lw-missing"))
    assert result["worker"]["system_prompt"] is None
    assert not (tmp_path / ".local" / "live-workers").exists()

    # Empty prompt.md also returns None.
    prompt_path = pool._safe_seat_path("task-99", "worker@gone", "prompt.md")
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text("", encoding="utf-8")
    result_empty = asyncio.run(pool.read_worker("lw-missing"))
    assert result_empty["worker"]["system_prompt"] is None


def test_read_worker_caps_runaway_prompt_file_at_256kb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = LiveWorkerPool(runtime_root=tmp_path)
    row = _dispatch_row(dispatch_id="lw-huge", task_id="task-big", seat_key="worker@big")
    _patch_db(monkeypatch, row)

    prompt_path = pool._safe_seat_path("task-big", "worker@big", "prompt.md")
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text("A" * (MAX_SYSTEM_PROMPT_READ_BYTES + 4096), encoding="utf-8")

    result = asyncio.run(pool.read_worker("lw-huge"))
    prompt_text = result["worker"]["system_prompt"]
    assert isinstance(prompt_text, str)
    assert prompt_text.startswith("A" * 1024)
    assert prompt_text.endswith("[... truncated at 256 KB ...]")
    assert len(prompt_text) == MAX_SYSTEM_PROMPT_READ_BYTES + len("\n\n[... truncated at 256 KB ...]")


def test_read_worker_confines_unsafe_row_identifiers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pool = LiveWorkerPool(runtime_root=tmp_path)
    (tmp_path / ".local" / "live-workers").mkdir(parents=True, exist_ok=True)
    secret = tmp_path / ".local" / "prompt.md"
    secret.write_text("DO_NOT_LEAK", encoding="utf-8")

    bad_task_row = _dispatch_row(dispatch_id="lw-bad1", task_id="../..", seat_key="worker@a")
    _patch_db(monkeypatch, bad_task_row)
    res1 = asyncio.run(pool.read_worker("lw-bad1"))
    assert res1["worker"]["system_prompt"] is None

    bad_seat_row = _dispatch_row(dispatch_id="lw-bad2", task_id="task-1", seat_key="../escape")
    _patch_db(monkeypatch, bad_seat_row)
    res2 = asyncio.run(pool.read_worker("lw-bad2"))
    assert res2["worker"]["system_prompt"] is None


def test_api_v1_live_workers_read_schema_exposes_nullable_system_prompt() -> None:
    read_op = api_v1.find("POST", "/api/v1/live_workers/read")
    list_op = api_v1.find("POST", "/api/v1/live_workers/list")
    assert read_op is not None and list_op is not None

    read_worker_props = read_op.result["properties"]["worker"]["properties"]
    assert read_worker_props["system_prompt"] == {"type": ["string", "null"]}

    list_worker_props = list_op.result["properties"]["worker"]["properties"] if "worker" in list_op.result["properties"] else list_op.result["properties"]["workers"]["items"]["properties"]
    assert "system_prompt" not in list_worker_props
