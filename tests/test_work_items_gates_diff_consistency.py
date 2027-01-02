"""Regression tests for Work Items, User Gates, Dashboard pool reuse, and Worktree Diff delivery consistency."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper.agents import gate_courier, gate_service
from looper.agents import work_items as work_items_service
from looper.agents import worktree_diff as wt_diff
from looper.agents.broadcast import Broadcaster
from looper.agents.message import MessageType
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import dashboard
from looper.agents.v1_domains import worktree_diff as v1_worktree_diff
from looper.agents.work_items_sweeper import WorkItemWakeSweeper
from looper.db import user_gates as db_user_gates
from looper.db import work_items as db_work_items
from looper.db import worktree_diff_comments as db_comments
from tests.db_support import DSN, run_db


def _sample_asks(ask_id: str = "q1", question: str = "需要确认下一步操作，希望怎么处理？") -> list[dict[str, Any]]:
    return [
        {
            "id": ask_id,
            "question": question,
            "options": [
                {"key": "proceed", "label": "继续执行"},
                {"key": "pause", "label": "先暂停"},
            ],
            "recommended_index": 0,
            "multi_select": False,
            "allow_free_text": True,
        }
    ]


# ---------------------------------------------------------------------------
# 1. Dashboard single-connection pool (no nested acquire deadlock)
# ---------------------------------------------------------------------------


class _SingleSlotPool:
    """A strict capacity-1 pool that fails immediately on nested acquire."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self._in_use = False
        self.acquire_count = 0

    def acquire(self) -> Any:
        pool = self

        class _Ctx:
            async def __aenter__(self) -> Any:
                if pool._in_use:
                    raise RuntimeError("nested pool.acquire() detected on capacity-1 pool")
                pool._in_use = True
                pool.acquire_count += 1
                return pool._conn

            async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
                pool._in_use = False
                return False

        return _Ctx()

    async def fetch(self, *args: Any, **kwargs: Any) -> list[Any]:
        if self._in_use:
            raise RuntimeError("nested pool.fetch() detected while holding a connection")
        return await self._conn.fetch(*args, **kwargs)


class _MinimalDashboardConn:
    def __init__(self) -> None:
        now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
        self._now = now
        self.live_worker_queries = 0

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        norm = " ".join(sql.split()).lower()
        if "from live_worker_dispatches" in norm:
            self.live_worker_queries += 1
            return []
        if "from projects" in norm:
            return [{"id": "p1", "name": "Demo"}]
        if "from managers" in norm:
            return [{"id": "manager", "name": "Lead"}]
        if "from tasks" in norm:
            return [
                {
                    "id": "task-1",
                    "requirement": "Check board",
                    "status": "running",
                    "phase": "working",
                    "result_summary": "",
                    "error": None,
                    "created_at": self._now,
                    "updated_at": self._now,
                    "completed_at": None,
                    "work_dir": "/tmp/wt",
                    "workspace_dir": "/tmp/wt",
                    "workspace_base": "main",
                    "project_id": "p1",
                    "manager_id": "manager",
                    "config": {},
                }
            ]
        return []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        norm = " ".join(sql.split()).lower()
        if "from tasks" in norm:
            return {
                "id": "task-1",
                "requirement": "Check workspace",
                "status": "running",
                "phase": "working",
                "result_summary": "",
                "error": None,
                "created_at": self._now,
                "updated_at": self._now,
                "completed_at": None,
                "work_dir": "/tmp/wt",
                "workspace_dir": "/tmp/wt",
                "workspace_base": "main",
                "project_id": "p1",
                "manager_id": "manager",
                "config": {},
            }
        return None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        norm = " ".join(sql.split()).lower()
        if "from projects" in norm:
            return "Demo"
        if "from managers" in norm:
            return "Lead"
        if "from llm_records" in norm:
            return 0.0
        return None


def test_dashboard_board_and_workspace_reuse_single_connection_without_nested_borrow() -> None:
    async def _run() -> None:
        conn = _MinimalDashboardConn()
        pool = _SingleSlotPool(conn)

        board = await dashboard.build_task_board(pool=pool)
        assert len(board["items"]) == 1
        assert pool.acquire_count == 1
        assert conn.live_worker_queries == 1

        ws = await dashboard.build_task_workspace(task_id="task-1", pool=pool)
        assert ws["task_id"] == "task-1"
        assert pool.acquire_count == 2
        assert conn.live_worker_queries == 2

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Work Items omitted expected_version: stale status reopen & stale asks
# ---------------------------------------------------------------------------


def test_set_status_without_expected_version_rejects_concurrent_terminal_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        # First read sees planned v1; inside DB lock it is already done v2.
        async def _fake_get_item(item_id: str, *, pool=None):
            return {"item": {"item_id": item_id, "status": "planned", "version": 1, "asks": []}}

        captured: dict[str, Any] = {}

        async def _fake_db_set_status(item_id: str, status: str, **kwargs: Any):
            captured.update(kwargs)
            assert kwargs["expected_version"] == 1
            assert kwargs["reopen"] is False
            raise db_work_items.WorkItemConflict(
                "version mismatch: expected 1, current 2",
                reason="version_mismatch",
                current_version=2,
                current_status="done",
            )

        monkeypatch.setattr(db_work_items, "get_item", _fake_get_item)
        monkeypatch.setattr(db_work_items, "set_status", _fake_db_set_status)

        with pytest.raises(db_work_items.WorkItemConflict) as exc_info:
            await work_items_service.set_work_item_status("wi_race", "in_progress")
        assert exc_info.value.reason == "version_mismatch"
        assert exc_info.value.current_version == 2
        assert exc_info.value.current_status == "done"
        assert captured["expected_version"] == 1

    asyncio.run(_run())


def test_answer_without_expected_version_pins_read_version_and_revalidates_locked_asks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        asks_a = _sample_asks("q_a", "请选择方案 A 还是 B？")
        asks_b = _sample_asks("q_b", "新的问题：请确认部署区域？")

        async def _fake_get_item(item_id: str, *, pool=None):
            return {
                "item": {
                    "item_id": item_id,
                    "status": "needs_you",
                    "version": 1,
                    "asks": asks_a,
                    "source_kind": None,
                    "source_ref": None,
                }
            }

        async def _fake_db_answer_item(item_id: str, answers: Any, **kwargs: Any):
            assert kwargs["expected_version"] == 1
            # Even if a caller bypassed version check, locked asks validator rejects stale answers.
            kwargs["validate_answers"](asks_b)
            raise AssertionError("validate_answers should have rejected stale ask_id")

        monkeypatch.setattr(db_work_items, "get_item", _fake_get_item)
        monkeypatch.setattr(db_work_items, "answer_item", _fake_db_answer_item)

        with pytest.raises(db_work_items.WorkItemConflict) as exc_info:
            await work_items_service.answer_work_item(
                "wi_asks_race",
                [{"ask_id": "q_a", "selected": ["proceed"]}],
            )
        assert exc_info.value.reason == "asks_changed"
        assert exc_info.value.current_asks == asks_b

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. Worktree Diff delivery receipt, no-target rollback, cancellation, session history vs queue
# ---------------------------------------------------------------------------


def test_worktree_diff_no_target_rolls_back_and_suppresses_sse(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        reopened: list[tuple[list[str], str | None]] = []

        async def _fake_claim(**kwargs: Any):
            return "wdr_notarget", [
                {
                    "comment_id": "wdc_1",
                    "worktree_key": "wt_1",
                    "file_path": "a.py",
                    "line_start": 1,
                    "line_end": 1,
                    "side": "new",
                    "body": "Fix bug",
                    "code_excerpt": "",
                    "session_key": None,
                }
            ]

        async def _fake_reopen(ids: Any, *, injected_run_id: str | None = None, pool: Any = None) -> int:
            reopened.append((list(ids), injected_run_id))
            return len(ids)

        async def _fake_find_target(**kwargs: Any):
            return None

        monkeypatch.setattr(wt_diff, "is_worktree_diff_enabled", AsyncMock(return_value=True))
        monkeypatch.setattr(db_comments, "claim_open_comments", _fake_claim)
        monkeypatch.setattr(db_comments, "reopen_comments", _fake_reopen)
        monkeypatch.setattr(wt_diff, "_find_target_worker", _fake_find_target)

        broadcaster = Broadcaster()
        q = broadcaster.subscribe_events("*")
        server = SimpleNamespace(_broadcaster=broadcaster, _live_workers=None, _bus=None)
        op = next(o for o in v1_worktree_diff.OPERATIONS if o.operation_id == "worktree_diff.comments_inject")

        with pytest.raises(OpError) as exc_info:
            await v1_worktree_diff.run(
                server,
                op,
                {"worktree_key": "wt_1", "delivery": "steer"},
                None,
                {},
            )
        assert exc_info.value.code is ErrorCode.CONFLICT
        assert exc_info.value.details.get("reason") == "no_delivery_target"
        assert reopened == [(["wdc_1"], "wdr_notarget")]
        assert q.empty()

    asyncio.run(_run())


def test_worktree_diff_cancel_before_delivery_compensates_comments(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        reopened: list[tuple[list[str], str | None]] = []
        lookup_started = asyncio.Event()

        async def _fake_claim(**kwargs: Any):
            return "wdr_cancel", [
                {
                    "comment_id": "wdc_cancel",
                    "worktree_key": "wt_cancel",
                    "file_path": "b.py",
                    "line_start": 2,
                    "line_end": 2,
                    "side": "new",
                    "body": "Review this",
                    "code_excerpt": "",
                    "session_key": "sess_cancel",
                }
            ]

        async def _fake_reopen(ids: Any, *, injected_run_id: str | None = None, pool: Any = None) -> int:
            reopened.append((list(ids), injected_run_id))
            return len(ids)

        async def _slow_find_target(**kwargs: Any):
            lookup_started.set()
            await asyncio.sleep(10)
            return None

        monkeypatch.setattr(db_comments, "claim_open_comments", _fake_claim)
        monkeypatch.setattr(db_comments, "reopen_comments", _fake_reopen)
        monkeypatch.setattr(wt_diff, "_find_target_worker", _slow_find_target)

        task = asyncio.create_task(
            wt_diff.inject_comments(worktree_key="wt_cancel", session_key="sess_cancel", delivery="steer")
        )
        await lookup_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert reopened == [(["wdc_cancel"], "wdr_cancel")]

    asyncio.run(_run())


def test_worktree_diff_session_fallback_distinguishes_history_only_and_real_bus_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        saved_messages: list[dict[str, Any]] = []
        published_envelopes: list[Any] = []

        async def _fake_claim(**kwargs: Any):
            return "wdr_sess", [
                {
                    "comment_id": "wdc_s1",
                    "worktree_key": "wt_s",
                    "file_path": "c.py",
                    "line_start": 3,
                    "line_end": 3,
                    "side": "new",
                    "body": "Check error branch",
                    "code_excerpt": "",
                    "session_key": "op-sess-1",
                }
            ]

        async def _fake_find_target(**kwargs: Any):
            return None

        async def _fake_save_message(**kwargs: Any):
            saved_messages.append(dict(kwargs))

        class _FakeBus:
            async def publish(self, envelope: Any) -> None:
                published_envelopes.append(envelope)

        monkeypatch.setattr(db_comments, "claim_open_comments", _fake_claim)
        monkeypatch.setattr(wt_diff, "_find_target_worker", _fake_find_target)
        monkeypatch.setattr(wt_diff.db_chat, "save_message", _fake_save_message)

        # Without bus: persisted to chat history only, must NOT claim session_queue/queued.
        res_history = await wt_diff.inject_comments(
            worktree_key="wt_s",
            session_key="op-sess-1",
            delivery="steer",
            bus=None,
        )
        assert res_history["delivery_channel"] == "session_history"
        assert res_history["delivery_mode"] == "saved"
        assert saved_messages[-1]["message_id"] == "wdc_wdr_sess"
        assert len(published_envelopes) == 0

        # With bus: persisted AND published USER_MESSAGE to enqueue a turn.
        res_queued = await wt_diff.inject_comments(
            worktree_key="wt_s",
            session_key="op-sess-1",
            delivery="steer",
            bus=_FakeBus(),
        )
        assert res_queued["delivery_channel"] == "session_queue"
        assert res_queued["delivery_mode"] == "queued"
        assert len(published_envelopes) == 1
        assert published_envelopes[0].message_type is MessageType.USER_MESSAGE
        assert published_envelopes[0].metadata["worktree_diff_run_id"] == "wdr_sess"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Gate courier suppresses stale reminders once user replied (waiting_for_planner)
# ---------------------------------------------------------------------------


def test_gate_courier_skips_reminder_when_waiting_for_planner(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        recorded_posts: list[tuple[Any, ...]] = []
        posted: list[Any] = []

        async def _fake_poster(*args: Any, **kwargs: Any):
            posted.append((args, kwargs))
            raise AssertionError("stale reminder must not be posted")

        async def _fake_record_post(*args: Any, **kwargs: Any):
            recorded_posts.append(args)

        monkeypatch.setattr(gate_courier.db_user_gates, "gate_state", AsyncMock(return_value="discussing"))
        monkeypatch.setattr(gate_courier.db_user_gates, "is_waiting_for_planner", AsyncMock(return_value=True))
        monkeypatch.setattr(gate_courier.db_user_gates, "record_post", _fake_record_post)
        monkeypatch.setattr(gate_courier, "task_dashboard_chat", AsyncMock(return_value=None))

        courier = gate_courier.GateCourier(_fake_poster)
        row = {
            "id": 99,
            "step_id": "step-g1",
            "task_id": "task-g1",
            "step_key": "g1",
            "kind": "reminder",
            "state": "discussing",
            "topic": "Pick storage",
            "text": "Still waiting for you (24 h): Pick storage",
            "agenda": [],
            "findings": "",
            "gate_id": 7,
            "reminder_ordinal": 1,
            "origin_channel_id": "channel-lark",
            "chat_id": "chat-1",
            "chat_kind": "p2p",
            "chat_mention": None,
            "chat_group": False,
        }
        handled = await courier._handle(row, None)
        assert handled is True
        assert posted == []
        assert recorded_posts == [(99, "task-g1", "none")]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. PostgreSQL integration tests (concurrent idempotency, wake retry, gate sync, reminder lock)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_work_items_concurrent_idempotent_create_uses_savepoint(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario(pool: Any) -> None:
        # Simulate two concurrent inserts racing on the unique partial index uq_work_items_active_source.
        results = await asyncio.gather(
            *(
                db_work_items.create_item(
                    title="并发幂等事项",
                    source_kind="manual",
                    source_ref="idem-race-1",
                    idempotent_source=True,
                    pool=pool,
                )
                for _ in range(6)
            )
        )
        item_ids = {item["item_id"] for item, _ in results}
        assert len(item_ids) == 1
        assert sum(1 for _, created in results if created) == 1

        # Also directly exercise the UniqueViolationError catch path inside an active transaction.
        orig_fetchrow = asyncpg.Connection.fetchrow
        first_select_suppressed = {"done": False}

        async def _racing_fetchrow(self: Any, query: str, *args: Any, **kwargs: Any):
            if (
                not first_select_suppressed["done"]
                and "FROM work_items" in query
                and "FOR UPDATE" in query
            ):
                first_select_suppressed["done"] = True
                return None
            return await orig_fetchrow(self, query, *args, **kwargs)

        monkeypatch.setattr(asyncpg.Connection, "fetchrow", _racing_fetchrow)
        winner, created = await db_work_items.create_item(
            title="并发幂等事项-强制冲突",
            source_kind="manual",
            source_ref="idem-race-1",
            idempotent_source=True,
            pool=pool,
        )
        assert created is False
        assert winner["item_id"] in item_ids

    run_db(scenario, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_waiting_wake_persists_pending_delivery_and_retries_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario(pool: Any) -> None:
        await work_items_service.set_enabled(True, pool=pool)
        due_time = datetime.now(timezone.utc) - timedelta(minutes=5)
        item, _ = await work_items_service.create_work_item(
            title="定时唤醒重试验证",
            status="waiting",
            session_key="op-retry-1",
            wake_source_kind="timer",
            wake_at=due_time,
            wake_reason="定时复查",
            pool=pool,
        )

        # First sweep fails delivery -> wake_fired_at stays NULL so next sweep can reclaim it.
        class _FailingBus:
            async def publish(self, envelope: Any) -> None:
                raise RuntimeError("bus temporarily unavailable")

        sweeper_fail = WorkItemWakeSweeper(bus=_FailingBus())
        settled_fail = await sweeper_fail.sweep_once(now=datetime.now(timezone.utc), pool=pool)
        assert settled_fail == []

        mid = (await db_work_items.get_item(item["item_id"], pool=pool))["item"]
        assert mid["status"] == "in_progress"
        assert mid["wake_fired_at"] is None

        # Second sweep succeeds -> reclaims pending wake delivery and stamps wake_fired_at.
        delivered: list[Any] = []

        class _OkBus:
            async def publish(self, envelope: Any) -> None:
                delivered.append(envelope)

        sweeper_ok = WorkItemWakeSweeper(bus=_OkBus())
        settled_ok = await sweeper_ok.sweep_once(now=datetime.now(timezone.utc), pool=pool)
        assert len(settled_ok) == 1
        assert settled_ok[0]["item_id"] == item["item_id"]
        assert settled_ok[0]["wake_fired_at"] is not None
        assert len(delivered) == 1

        # Third sweep is a no-op since wake_fired_at is now stamped.
        assert await sweeper_ok.sweep_once(now=datetime.now(timezone.utc), pool=pool) == []

    run_db(scenario, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_gate_answer_conflict_atomic_rollback_and_direct_gate_close_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario(pool: Any) -> None:
        await pool.execute("INSERT INTO projects (id, name, work_dir) VALUES ('proj-g', 'Proj G', '/tmp/proj-g')")
        await pool.execute(
            "INSERT INTO tasks (id, project_id, requirement, status, title) "
            "VALUES ('task-g', 'proj-g', 'gate sync test', 'waiting_user', 'Gate Sync')"
        )
        await pool.execute(
            "INSERT INTO task_steps (id, task_id, step_index, step_key, instruction, kind) "
            "VALUES ('step-g-closed', 'task-g', 1, 'g1', 'Closed Gate', 'gate'), "
            "       ('step-g-direct', 'task-g', 2, 'g2', 'Direct Close Gate', 'gate')"
        )
        await pool.execute(
            "INSERT INTO task_user_gates (step_id, task_id, topic, state, summary, opened_at) "
            "VALUES ('step-g-closed', 'task-g', '已关闭关卡', 'passed', '{\"decision\": \"approved\"}'::jsonb, now()), "
            "       ('step-g-direct', 'task-g', '直接关闭关卡', 'open', NULL, now())"
        )

        # 1. Create a needs_you Work Item linked to an already-closed gate.
        wi_closed, _ = await work_items_service.create_work_item(
            title="已关闭关卡的镜像事项",
            status="needs_you",
            source_kind="user_gate",
            source_ref="step-g-closed",
            asks=_sample_asks(),
            pool=pool,
        )
        # Answering it must fail with source_gate_closed and roll back Work Item status.
        with pytest.raises(db_work_items.WorkItemConflict) as exc_info:
            await work_items_service.answer_work_item(
                wi_closed["item_id"],
                [{"ask_id": "q1", "selected": ["proceed"]}],
                via="dashboard",
                pool=pool,
            )
        assert exc_info.value.reason == "source_gate_closed"
        reloaded = (await db_work_items.get_item(wi_closed["item_id"], pool=pool))["item"]
        assert reloaded["status"] == "needs_you"
        assert reloaded["version"] == wi_closed["version"]

        # 2. Create a Work Item linked to an open gate, then close the gate directly via db_user_gates.write.
        wi_direct, _ = await work_items_service.create_work_item(
            title="直接关闭关卡的镜像事项",
            status="needs_you",
            source_kind="user_gate",
            source_ref="step-g-direct",
            asks=_sample_asks(),
            pool=pool,
        )
        async with pool.acquire() as conn, conn.transaction():
            await db_user_gates.write(
                conn,
                "task-g",
                [
                    {
                        "step_id": "step-g-direct",
                        "topic": "直接关闭关卡",
                        "agenda": [],
                        "findings": "",
                        "state": "passed",
                        "summary": {"decision": "approved"},
                        "resolution": "approved",
                        "ended_by_user": False,
                        "plan_change": None,
                        "delivered_through": 0,
                        "turns": 1,
                        "opened_at": datetime.now(timezone.utc),
                        "closed_at": datetime.now(timezone.utc),
                        "failures": 0,
                        "failed_through": 0,
                        "failed_at": None,
                        "purpose": "discussion",
                    }
                ],
            )
        synced = (await db_work_items.get_item(wi_direct["item_id"], pool=pool))["item"]
        assert synced["status"] == "done"
        assert synced["closed_at"] is not None

    run_db(scenario, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_gate_reminder_skips_when_user_replied_between_scan_and_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario(pool: Any) -> None:
        await pool.execute(
            "INSERT INTO projects (id, name, work_dir, gate_reminder_hours) "
            "VALUES ('proj-rem', 'Proj Rem', '/tmp/proj-rem', 24)"
        )
        await pool.execute(
            "INSERT INTO tasks (id, project_id, requirement, status, title) "
            "VALUES ('task-rem', 'proj-rem', 'reminder race', 'waiting_user', 'Reminder Race')"
        )
        await pool.execute(
            "INSERT INTO task_steps (id, task_id, step_index, step_key, instruction, kind) "
            "VALUES ('step-rem', 'task-rem', 1, 'g1', 'Reminder Gate', 'gate')"
        )
        opened_at = datetime.now(timezone.utc) - timedelta(hours=30)
        await pool.execute(
            "INSERT INTO task_user_gates (step_id, task_id, topic, state, opened_at, reminders) "
            "VALUES ('step-rem', 'task-rem', '需要确认', 'open', $1, 0)",
            opened_at,
        )

        # Scan finds the gate due for reminder.
        due = await db_user_gates.due_reminders(pool=pool)
        assert [g["step_id"] for g in due] == ["step-rem"]

        # Before record_reminder runs, the user replies.
        gate, added = await db_user_gates.add_user_message(
            "task-rem",
            "g1",
            {"text": "同意方案 A", "kind": "message", "via": "dashboard", "from_operator": True},
            pool=pool,
        )
        assert gate is not None and added is not None

        # Conditional record_reminder must refuse and not bump reminders or insert a reminder message.
        recorded = await db_user_gates.record_reminder(
            "step-rem",
            "task-rem",
            "Still waiting for you (30 h): 需要确认",
            expected_reminders=0,
            pool=pool,
        )
        assert recorded is False

        reminders_count = await pool.fetchval(
            "SELECT reminders FROM task_user_gates WHERE step_id = 'step-rem'"
        )
        reminder_msgs = await pool.fetchval(
            "SELECT count(*) FROM task_user_gate_messages WHERE step_id = 'step-rem' AND kind = 'reminder'"
        )
        assert reminders_count == 0
        assert reminder_msgs == 0

    run_db(scenario, monkeypatch)
