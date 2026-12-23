"""Tests for multi-agent collaboration fixes, reviewer wake, consensus accuracy,
concurrent turn-binding isolation, and employee-mode task restart/lifecycle handling."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import live_workers as live_workers_mod
from looper.agents import room as room_mod
from looper.agents import serve as serve_mod
from looper.agents.live_workers import LiveWorkerPool
from looper.agents.ops import service as ops_service
from looper.agents.ops import Turn, TurnState
from looper.agents.room import Member, MemberKind, Presence, RoomService, Seat


def _dispatch_row(**overrides: Any) -> dict[str, Any]:
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    base: dict[str, Any] = {
        "id": "lw-1",
        "task_id": "task-1",
        "manager_id": "manager",
        "coordinator_session_key": "task:web:task-1",
        "seat_key": "worker-1",
        "role_kind": "work",
        "role_key": "worker",
        "role_charter": "",
        "title": "Work 1",
        "spec": "Implement feature",
        "profile_id": None,
        "worktree_mode": "shared",
        "work_dir": "/tmp",
        "workspace_id": None,
        "owned_paths": [],
        "state": "idle",
        "keep_open": False,
        "transport_mode": "acp_resident",
        "prompt_signature": "sig",
        "provider_session_id": "sid",
        "runtime_type": "agy",
        "turn_count": 1,
        "cached_input_tokens": 0,
        "total_input_tokens": 0,
        "last_outcome": "succeeded",
        "last_summary": "Done",
        "files_modified": [],
        "review_mode": "async",
        "review_verdict": None,
        "last_reviewed_sha": None,
        "fast_fix_rounds": 0,
        "total_fast_fix_rounds": 0,
        "review_rejections": 0,
        "first_pass_approved": None,
        "idle_expires_at": None,
        "created_at": now,
        "updated_at": now,
        "ended_at": None,
        "specialist_id": None,
        "project_id": "proj-1",
        "dispatch_kind": "task",
        "chat_session_id": None,
        "memory_version_used": None,
        "knowledge_sha256": None,
        "lease_owner": None,
    }
    base.update(overrides)
    return base


def test_consensus_status_blocks_unapproved_and_standby_reviewers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pool = LiveWorkerPool(runtime_root=tmp_path)

    rows_state: list[dict[str, Any]] = [
        _dispatch_row(id="lw-w1", seat_key="lane_a", role_kind="work", state="idle", turn_count=1, last_outcome="succeeded"),
        _dispatch_row(
            id="lw-r1",
            seat_key="reviewer@review",
            role_kind="review",
            role_key="reviewer",
            state="idle",
            turn_count=0,
            last_outcome=None,
            review_verdict="pending",
        ),
    ]

    monkeypatch.setattr(live_workers_mod.db_live_workers, "list_dispatches", AsyncMock(side_effect=lambda **kw: list(rows_state)))
    monkeypatch.setattr(live_workers_mod.db_room, "messages", AsyncMock(return_value=[]))

    # 0-turn standby reviewer with pending verdict must NOT count as agreed or ready after work completed.
    c1 = asyncio.run(pool.consensus_status("task-1"))
    assert c1["ready"] is False
    assert "reviewer@review" not in c1["agreed_seats"]
    assert "lane_a" in c1["agreed_seats"]

    # Idle reviewer with changes_requested also keeps consensus unready.
    rows_state[1] = _dispatch_row(
        id="lw-r1",
        seat_key="reviewer@review",
        role_kind="review",
        role_key="reviewer",
        state="idle",
        turn_count=1,
        review_verdict="changes_requested",
    )
    c2 = asyncio.run(pool.consensus_status("task-1"))
    assert c2["ready"] is False
    assert "reviewer@review" not in c2["agreed_seats"]

    # Approved reviewer joins agreed_seats and unlocks ready=True.
    rows_state[1] = _dispatch_row(
        id="lw-r1",
        seat_key="reviewer@review",
        role_kind="review",
        role_key="reviewer",
        state="idle",
        turn_count=1,
        review_verdict="approved",
    )
    c3 = asyncio.run(pool.consensus_status("task-1"))
    assert c3["ready"] is True
    assert set(c3["agreed_seats"]) == {"lane_a", "reviewer@review"}


def test_reviewer_approval_wakes_coordinator_and_mirrors_to_room(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pool = LiveWorkerPool(runtime_root=tmp_path)
    published_room: list[dict[str, Any]] = []
    wakes: list[tuple[str, str, bool, str]] = []

    class _FakeRoom:
        async def enabled(self, task_id: str) -> bool:
            return True

        def _publish_room_message(self, task_id: str, stored: dict[str, Any]) -> None:
            published_room.append(dict(stored))

        def _wake_inboxes(self, task_id: str) -> None:
            return None

    pool.room = _FakeRoom()

    work_row = _dispatch_row(id="lw-w1", seat_key="lane_a", role_kind="work", state="idle", turn_count=1)
    rev_row = _dispatch_row(
        id="lw-r1",
        seat_key="reviewer@review",
        role_kind="review",
        role_key="reviewer",
        state="working",
        turn_count=1,
        review_verdict="pending",
    )
    dispatches = {"lw-w1": dict(work_row), "lw-r1": dict(rev_row)}

    async def _get_by_seat(task_id: str, seat_key: str) -> dict[str, Any] | None:
        for r in dispatches.values():
            if r["seat_key"] == seat_key:
                return dict(r)
        return None

    async def _update_dispatch(did: str, updates: dict[str, Any]) -> dict[str, Any]:
        dispatches[did].update(updates)
        return dict(dispatches[did])

    async def _list_dispatches(**kw: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in dispatches.values()]

    async def _room_add(task_id: str, **kw: Any) -> dict[str, Any]:
        return {"id": 99, "task_id": task_id, **kw}

    monkeypatch.setattr(live_workers_mod.db_live_workers, "get_dispatch_by_seat", _get_by_seat)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "update_dispatch", _update_dispatch)
    monkeypatch.setattr(live_workers_mod.db_live_workers, "list_dispatches", _list_dispatches)
    monkeypatch.setattr(live_workers_mod.db_room, "add", _room_add)
    monkeypatch.setattr(live_workers_mod, "_git_head_sha", lambda _wd: "abcdef123456")
    monkeypatch.setattr(pool, "_record_task_activity", AsyncMock())
    monkeypatch.setattr(pool, "_append_task_progress", AsyncMock())
    monkeypatch.setattr(
        pool,
        "_schedule_operator_lead_wake",
        lambda tid, note, *, immediate=False, reason="worker_completed", delay_seconds=2.0: wakes.append(
            (tid, note, immediate, reason)
        ),
    )

    res = asyncio.run(
        pool.record_worker_done(
            task_id="task-1",
            seat_key="reviewer@review",
            outcome="succeeded",
            summary="All checks look solid.",
            verdict="approved",
        )
    )
    assert res["review_verdict"] == "approved"
    assert len(wakes) == 1
    assert wakes[0][0] == "task-1"
    assert wakes[0][2] is True
    assert wakes[0][3] == "review_approved"
    assert len(published_room) == 1
    assert "[REVIEW APPROVED]" in published_room[0]["body"]


def test_send_to_worker_room_kind_posts_as_lead_and_list_includes_recent_room(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pool = LiveWorkerPool(runtime_root=tmp_path)
    room_posts: list[dict[str, Any]] = []

    class _FakeRoom:
        async def enabled(self, task_id: str) -> bool:
            return True

        async def post(
            self,
            task_id: str,
            sender: Seat,
            *,
            kind: str,
            body: str,
            to: Any,
            reply_to: int | None = None,
            resolved: bool = False,
        ) -> dict[str, Any]:
            rec = {
                "id": 101,
                "task_id": task_id,
                "sender_seat": sender.key,
                "sender_kind": sender.kind.value,
                "kind": kind,
                "body": body,
                "to": list(to),
                "reply_to": reply_to,
                "resolved": resolved,
            }
            room_posts.append(rec)
            return rec

    pool.room = _FakeRoom()
    worker = _dispatch_row(id="lw-w1", seat_key="lane_a", state="idle")
    monkeypatch.setattr(live_workers_mod.db_live_workers, "list_dispatches", AsyncMock(return_value=[worker]))
    monkeypatch.setattr(
        live_workers_mod.db_live_workers,
        "get_task_coordinator",
        AsyncMock(return_value={"id": "task-1", "coordinator_mode": "employee", "coordinator_session_key": "task:web:task-1", "review_enabled": None}),
    )
    monkeypatch.setattr(live_workers_mod, "global_review_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(
        live_workers_mod.db_room,
        "messages",
        AsyncMock(
            return_value=[
                {
                    "id": 12,
                    "thread_id": 12,
                    "sender_seat": "lane_a",
                    "sender_kind": "work",
                    "kind": "question",
                    "audience": ["planner"],
                    "audience_all": False,
                    "reply_to": None,
                    "delivery_state": "pending",
                    "resolved_by": None,
                    "body": "Need API decision",
                    "created_at": datetime(2026, 12, 18, 12, 1, 0, tzinfo=timezone.utc),
                }
            ]
        ),
    )

    listed = asyncio.run(pool.list_workers("task-1"))
    assert len(listed["recent_room_messages"]) == 1
    assert listed["recent_room_messages"][0]["id"] == 12
    assert listed["recent_room_messages"][0]["sender_seat"] == "lane_a"

    sent = asyncio.run(
        pool.send_to_worker(
            task_id="task-1",
            to="@all",
            body="Use option B and resolve thread.",
            kind="room",
            reply_to=12,
            resolved=True,
        )
    )
    assert sent["delivery_mode"] == "room_posted"
    assert len(room_posts) == 1
    assert room_posts[0]["sender_seat"] == "planner"
    assert room_posts[0]["sender_kind"] == "planner"
    assert room_posts[0]["kind"] == "answer"
    assert room_posts[0]["reply_to"] == 12
    assert room_posts[0]["resolved"] is True
    assert room_posts[0]["to"] == ["all"]


def test_manager_ops_observe_turn_is_session_scoped_and_register_keeps_answering(monkeypatch: pytest.MonkeyPatch) -> None:
    ops = ops_service.ManagerOps(platform=SimpleNamespace(), url="http://127.0.0.1:8767")
    main_turn = Turn(channel="web", chat="main", message_id="m-main", runtime="agy")
    task_turn = Turn(channel="web", chat="task:web:t1", message_id="m-task", runtime="agy")

    ops._turn = main_turn
    ops._session_turns[ops_service.MAIN_SESSION] = main_turn
    ops._session_turns["task:web:t1"] = task_turn
    ops.register(main_turn, "bind-main", session_key=ops_service.MAIN_SESSION)
    ops.register(task_turn, "bind-task", session_key="task:web:t1")

    # Calling from task session must compare against _session_turns["task:web:t1"], NOT self._turn (main_turn).
    ops._observe_turn("looper_worker_start", "bind-task", task_turn, enforced=True, session_key="task:web:t1")
    assert ops._mismatches == {}

    # Registering > BINDINGS_KEPT ended turns must NOT evict an active TurnState.ANSWERING binding.
    monkeypatch.setattr(ops_service, "BINDINGS_KEPT", 4)
    active = Turn(channel="web", chat="task:web:long", message_id="m-active", runtime="agy", state=TurnState.ANSWERING)
    ops.register(active, "bind-active", session_key="task:web:long")
    for idx in range(6):
        done_turn = Turn(channel="web", chat=f"c-{idx}", message_id=f"m-{idx}", runtime="agy", state=TurnState.ENDED)
        ops.register(done_turn, f"bind-done-{idx}", session_key=f"s-{idx}")
    assert "bind-active" in ops._bindings


def test_tasks_left_running_preserves_employee_tasks_and_wakes_them(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.db import live_workers as db_lw, plans as db_plans, tasks as db_tasks

    kept_arg: list[str] = []

    monkeypatch.setattr(db_tasks, "repair_restarted_active_tasks", AsyncMock(return_value=0))
    monkeypatch.setattr(db_plans, "resumable_task_ids", AsyncMock(return_value=["t-plan"]))
    monkeypatch.setattr(db_tasks, "started_task_ids", AsyncMock(return_value=["t-pend"]))
    monkeypatch.setattr(db_lw, "active_employee_task_ids", AsyncMock(return_value=["t-emp-1", "t-emp-2"]))

    async def _fake_mark_stopped(*, keep: list[str] | None = None, pool: Any = None) -> int:
        kept_arg.extend(keep or [])
        return 0

    monkeypatch.setattr(db_tasks, "mark_orphaned_tasks_stopped", _fake_mark_stopped)

    left = asyncio.run(serve_mod.tasks_left_running(pool=object()))
    assert left.resumable == ["t-plan"]
    assert left.starting == ["t-pend"]
    assert left.employee == ["t-emp-1", "t-emp-2"]
    assert kept_arg == ["t-plan", "t-pend", "t-emp-1", "t-emp-2"]

    woken: list[tuple[str, str]] = []

    class _FakeLW:
        async def wake_coordinator(self, tid: str, *, reason: str = "room", summary: str = "") -> bool:
            woken.append((tid, reason))
            return True

    asyncio.run(serve_mod.wake_left_running_employee_tasks(_FakeLW(), left.employee))
    assert woken == [("t-emp-1", "server_restart"), ("t-emp-2", "server_restart")]


def test_stop_coordinator_session_normalizes_schedule_key() -> None:
    from looper.agents.tiers.manager import ManagerAgent

    stopped_procs: list[bool] = []

    class _FakeClaude:
        started = True

        async def stop(self, *, kill: bool = False) -> None:
            stopped_procs.append(kill)

    fake_self = SimpleNamespace(
        _turns=SimpleNamespace(live=lambda: []),
        _sessions={"task:web:schedule-s1": SimpleNamespace(claude=_FakeClaude(), process=object())},
        _log="manager",
        ops=None,
    )
    res = asyncio.run(ManagerAgent.stop_coordinator_session(fake_self, "schedule:s1", via="task_stop"))
    assert res is True
    assert stopped_procs == [True]


def test_wake_coordinator_skips_ended_tasks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bus = SimpleNamespace(publish=AsyncMock())
    pool = LiveWorkerPool(runtime_root=tmp_path, bus=bus)
    monkeypatch.setattr(
        live_workers_mod.db_live_workers,
        "get_task_coordinator",
        AsyncMock(return_value={"id": "task-1", "status": "stopped", "coordinator_mode": "employee", "manager_id": "manager"}),
    )
    assert asyncio.run(pool.wake_coordinator("task-1", reason="room", summary="late timer")) is False
    assert bus.publish.await_count == 0
