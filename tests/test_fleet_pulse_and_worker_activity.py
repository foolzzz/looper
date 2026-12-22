"""Unit tests for live worker micro-activity tracking and `POST /api/v1/fleet/pulse`."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import api_v1
from looper.agents.live_workers import (
    LiveWorkerPool,
    MAX_CURRENT_ACTIVITY_CHARS,
    _LiveHandle,
    serialize_worker,
)
from looper.agents.v1_domains import fleet_pulse


class _DummySession:
    async def run_turn(self, *args: Any, **kwargs: Any) -> Any:
        return None


def _make_handle(dispatch_id: str = "lw-1", seat_key: str = "backend") -> _LiveHandle:
    return _LiveHandle(
        dispatch_id=dispatch_id,
        task_id="task-1",
        manager_id="manager",
        seat_key=seat_key,
        role_kind="work",
        role_key="worker",
        session=_DummySession(),  # type: ignore[arg-type]
        prompt_signature="sig",
        run_id="run-1",
        work_dir="/tmp/repo",
        state="working",
    )


def _base_worker_row(dispatch_id: str = "lw-1", state: str = "working") -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "id": dispatch_id,
        "task_id": "task-1",
        "manager_id": "manager",
        "coordinator_session_key": "task:web:task-1",
        "seat_key": "backend",
        "role_kind": "work",
        "role_key": "worker",
        "role_charter": "Implement backend",
        "title": "Backend seat",
        "spec": "Run tests",
        "state": state,
        "transport_mode": "duplex_chat",
        "worktree_mode": "worktree",
        "work_dir": "/tmp/repo-wt",
        "owned_paths": ["looper/"],
        "turn_count": 2,
        "cached_input_tokens": 100,
        "total_input_tokens": 200,
        "review_mode": "async",
        "review_verdict": None,
        "last_reviewed_sha": None,
        "fast_fix_rounds": 0,
        "last_outcome": None,
        "last_summary": None,
        "files_modified": [],
        "keep_open": False,
        "idle_expires_at": None,
        "created_at": now,
        "updated_at": now,
        "ended_at": None,
        "dispatch_kind": "task",
        "specialist_id": None,
        "project_id": "proj-1",
        "parent_dispatch_id": None,
        "tree_depth": 1,
        "chat_session_id": None,
        "memory_version_used": None,
        "active_ms": 1200,
        "cold_start_ms": 300,
        "output_tokens": 50,
        "cache_creation_tokens": 0,
        "cost_usd": 0.01,
        "total_fast_fix_rounds": 0,
        "review_rejections": 0,
        "first_pass_approved": None,
    }


def test_live_handle_micro_activity_lifecycle_and_truncation():
    handle = _make_handle()
    assert handle.current_activity is None
    assert handle.current_activity_kind is None
    assert handle.current_activity_started_at is None

    long_cmd = "pytest " + ("tests/very_long_module_name_segment_" * 5)
    handle.append_event("tool", long_cmd, {"raw_type": "tool_call_start"})
    assert handle.current_activity_kind == "tool"
    assert handle.current_activity is not None
    assert len(handle.current_activity) <= MAX_CURRENT_ACTIVITY_CHARS
    assert handle.current_activity.endswith("…")
    started_tool = handle.current_activity_started_at
    assert started_tool is not None

    # Room event updates activity kind & text
    handle.append_event("room", "@reviewer check schema", {"message_id": 12})
    assert handle.current_activity_kind == "room"
    assert handle.current_activity == "@reviewer check schema"
    assert handle.current_activity_started_at is not None

    # Thinking updates kind
    handle.record_activity("thinking", "Analyzing edge cases\nsecond line")
    assert handle.current_activity_kind == "thinking"
    assert handle.current_activity == "Analyzing edge cases"

    # Assistant updates kind
    handle.record_activity("assistant", "Patched fleet_pulse endpoint")
    assert handle.current_activity_kind == "assistant"
    assert handle.current_activity == "Patched fleet_pulse endpoint"

    # Done/error/idle resets activity to idle
    handle.append_event("done", "Finished turn")
    assert handle.current_activity is None
    assert handle.current_activity_kind == "idle"
    assert handle.current_activity_started_at is None

    handle.record_activity("tool", "edit api.py")
    assert handle.current_activity == "edit api.py"
    handle.append_event("error", "boom")
    assert handle.current_activity is None
    assert handle.current_activity_kind == "idle"
    assert handle.current_activity_started_at is None


def test_serialize_worker_overlays_live_handle_and_clears_terminal():
    handle = _make_handle()
    handle.record_activity("tool", "pytest tests/test_fleet.py")
    row = _base_worker_row(state="working")

    wire = serialize_worker(row, live_handle=handle)
    assert wire["current_activity"] == "pytest tests/test_fleet.py"
    assert wire["current_activity_kind"] == "tool"
    assert isinstance(wire["current_activity_started_at"], str)

    # Without live handle, defaults to None
    cold = serialize_worker(row)
    assert cold["current_activity"] is None
    assert cold["current_activity_kind"] is None
    assert cold["current_activity_started_at"] is None

    # Released/failed workers never leak stale live activity
    released = serialize_worker(_base_worker_row(state="released"), live_handle=handle)
    assert released["current_activity"] is None
    assert released["current_activity_kind"] is None
    assert released["current_activity_started_at"] is None


def test_publish_delta_updates_handle_micro_activity(tmp_path):
    pool = LiveWorkerPool(runtime_root=tmp_path)
    handle = _make_handle(dispatch_id="lw-delta", seat_key="ui")
    pool._handles[handle.dispatch_id] = handle

    pool._publish_delta(
        task_id="task-1",
        dispatch_id="lw-delta",
        seat_key="ui",
        kind="tool_start",
        text="npm run build",
        meta={"name": "Bash", "label": "npm run build"},
    )
    assert handle.current_activity == "npm run build"
    assert handle.current_activity_kind == "tool"
    assert handle.current_activity_started_at is not None

    pool._publish_delta(
        task_id="task-1",
        dispatch_id="lw-delta",
        seat_key="ui",
        kind="done",
        text="",
    )
    assert handle.current_activity is None
    assert handle.current_activity_kind == "idle"
    assert handle.current_activity_started_at is None


def test_fleet_pulse_operation_registered_and_merges_live_handles(monkeypatch, tmp_path):
    op = api_v1.find("POST", "/api/v1/fleet/pulse")
    assert op.operation_id == "fleet.pulse"
    assert op.operator_only is True
    assert op.description.startswith(op.summary)

    pool = LiveWorkerPool(runtime_root=tmp_path)
    handle = _make_handle(dispatch_id="lw-1", seat_key="backend")
    handle.record_activity("tool", "pytest tests/test_api.py")
    pool._handles["lw-1"] = handle

    async def fake_list_sessions(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["limit"] <= 50
        return {
            "items": [
                {
                    "bot_id": "manager",
                    "bot_name": "Secretary",
                    "session_key": "task:web:task-1",
                    "chat_session_id": "task-chat:task-1",
                    "kind": "task",
                    "title": "Ship Wave E",
                    "project_id": "proj-1",
                    "project_name": "Looper",
                    "runtime_state": "working",
                    "status": "working",
                    "legacy_task_id": "task-1",
                    "task_status": "running",
                    "primary_work_dir": "/tmp/repo",
                    "worktree_path": "/tmp/repo-wt",
                    "waiting_gates": 1,
                    "active_worker_count": 1,
                    "total_worker_count": 1,
                    "last_active_at": "2026-12-22T00:00:00+00:00",
                },
                {
                    "bot_id": "bot-qa",
                    "bot_name": "QA Bot",
                    "session_key": "workspace:web:ws-abc",
                    "chat_session_id": "ws-abc",
                    "kind": "workspace",
                    "title": "Review PR",
                    "project_id": None,
                    "project_name": None,
                    "runtime_state": "needs_you",
                    "status": "needs_you",
                    "legacy_task_id": None,
                    "task_status": None,
                    "primary_work_dir": None,
                    "worktree_path": None,
                    "waiting_gates": 0,
                    "active_worker_count": 0,
                    "total_worker_count": 0,
                    "last_active_at": "2026-12-22T00:01:00+00:00",
                },
            ],
            "next_cursor": None,
        }

    async def fake_list_dispatches(**kwargs: Any) -> list[dict[str, Any]]:
        return [_base_worker_row(dispatch_id="lw-1", state="working")]

    async def fake_manager_names() -> dict[str, str]:
        return {"manager": "Secretary", "bot-qa": "QA Bot"}

    async def fake_count_gates() -> int:
        return 2

    monkeypatch.setattr(fleet_pulse.db_bot_sessions, "list_sessions", fake_list_sessions)
    monkeypatch.setattr(fleet_pulse.db_live_workers, "list_dispatches", fake_list_dispatches)
    monkeypatch.setattr(fleet_pulse, "_manager_name_map", fake_manager_names)
    monkeypatch.setattr(fleet_pulse, "_count_waiting_gates", fake_count_gates)

    fake_server = SimpleNamespace(_live_workers=pool)
    res = asyncio.run(fleet_pulse.run(fake_server, op, {"limit": 25}, api_v1.OPERATOR, {}))

    assert res["server_time"]
    assert res["summary"] == {
        "working_sessions": 1,
        "active_workers": 1,
        "needs_you_sessions": 1,
        "waiting_gates": 2,
    }
    assert len(res["active_sessions"]) == 2
    assert len(res["active_workers"]) == 1
    worker = res["active_workers"][0]
    assert worker["dispatch_id"] == "lw-1"
    assert worker["bot_name"] == "Secretary"
    assert worker["current_activity"] == "pytest tests/test_api.py"
    assert worker["current_activity_kind"] == "tool"
    assert worker["current_activity_started_at"] is not None
