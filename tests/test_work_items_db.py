"""PostgreSQL integration tests for Track A: Work Items, Needs You, Waiting wakeup, and Attention bridge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import attention, work_items as work_items_service
from looper.agents.broadcast import Broadcaster
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import work_items as v1_work_items
from looper.agents.work_items_sweeper import WorkItemWakeSweeper
from looper.agents.work_items_validator import NeedsYouValidationError
from looper.db import ledger as db_ledger
from looper.db import work_items as db_work_items
from looper.db.migrations import work_items_and_needs_you as mig_2840
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def _sample_asks(question: str = "发布前检查发现一处变更，希望怎么处理？") -> list[dict[str, Any]]:
    return [
        {
            "id": "q1",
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


def _op(op_id: str):
    return next(op for op in v1_work_items.OPERATIONS if op.operation_id == op_id)


def test_migration_2840_rollback_and_reapply(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.db.migrations import bot_group_rooms as mig_2950
    from looper.db.migrations import bot_mail_and_directory as mig_2940

    async def test(pool: Any) -> None:
        async with pool.acquire() as conn:
            assert await mig_2840.pending(conn) is False
            await conn.execute(mig_2950.rollback_ddl)
            await conn.execute(mig_2940.rollback_ddl)
            await conn.execute(mig_2840.rollback_ddl)
            assert await mig_2840.pending(conn) is True
            assert await mig_2840.apply(conn, sql="", state="clean") is True
            assert await mig_2840.pending(conn) is False
            # Second apply is idempotent no-op.
            assert await mig_2840.apply(conn, sql="", state="clean") is False
            await mig_2940.apply(conn, sql="", state="clean")
            await mig_2950.apply(conn, sql="", state="clean")

    run_db(test, monkeypatch)


def test_work_items_crud_optimistic_lock_and_state_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        broadcaster = Broadcaster()
        q = broadcaster.subscribe_events("*")
        server = SimpleNamespace(_broadcaster=broadcaster, _live_workers=None, _bus=None)

        # Create via v1 domain
        created_res = await v1_work_items.run(
            server,
            _op("work_items.create"),
            {
                "title": "验证统一工作项账本",
                "summary": "端到端验证 CRUD 与乐观锁",
                "priority": "high",
                "links": [{"target_kind": "url", "target_ref": "https://example.com/pr/1", "relation": "related"}],
            },
            None,
            {},
        )
        assert created_res["created"] is True
        item = created_res["item"]
        assert item["item_id"].startswith("wi_")
        assert item["status"] == "planned"
        assert item["version"] == 1

        # Get with events and links
        fetched = await v1_work_items.run(
            server,
            _op("work_items.get"),
            {"item_id": item["item_id"], "include_events": True, "include_links": True},
            None,
            {},
        )
        assert fetched["item"]["item_id"] == item["item_id"]
        assert len(fetched["events"]) == 1 and fetched["events"][0]["event_type"] == "created"
        assert len(fetched["links"]) == 1 and fetched["links"][0]["target_ref"] == "https://example.com/pr/1"

        # Update with matching version succeeds and bumps version to 2
        updated = await v1_work_items.run(
            server,
            _op("work_items.update"),
            {"item_id": item["item_id"], "expected_version": 1, "title": "统一工作项账本 v2"},
            None,
            {},
        )
        assert updated["item"]["version"] == 2
        assert updated["item"]["title"] == "统一工作项账本 v2"

        # Optimistic lock conflict returns structured 409 CONFLICT with current_version
        with pytest.raises(PublicOpError) as exc_info:
            await v1_work_items.run(
                server,
                _op("work_items.update"),
                {"item_id": item["item_id"], "expected_version": 1, "title": "stale write"},
                None,
                {},
            )
        assert exc_info.value.code is ErrorCode.CONFLICT
        assert exc_info.value.details["reason"] == "version_mismatch"
        assert exc_info.value.details["current_version"] == 2

        # Comment and link
        comment_res = await v1_work_items.run(
            server,
            _op("work_items.comment"),
            {"item_id": item["item_id"], "text": "补充一条进展说明", "via": "dashboard"},
            None,
            {},
        )
        assert comment_res["event"]["event_type"] == "commented"

        link_res = await v1_work_items.run(
            server,
            _op("work_items.link"),
            {"item_id": item["item_id"], "target_kind": "pr", "target_ref": "foolzzz/looper#101", "relation": "produced"},
            None,
            {},
        )
        assert link_res["link"]["target_kind"] == "pr"

        # Done -> terminal state rejects transition without reopen=true
        done_res = await v1_work_items.run(
            server,
            _op("work_items.done"),
            {"item_id": item["item_id"], "expected_version": 2, "resolution": "已完成"},
            None,
            {},
        )
        assert done_res["item"]["status"] == "done"
        assert done_res["item"]["closed_at"] is not None

        with pytest.raises(PublicOpError) as exc_info:
            await v1_work_items.run(
                server,
                _op("work_items.set_status"),
                {"item_id": item["item_id"], "status": "in_progress"},
                None,
                {},
            )
        assert exc_info.value.code is ErrorCode.CONFLICT

        # Explicit reopen=true succeeds
        reopened = await v1_work_items.run(
            server,
            _op("work_items.set_status"),
            {"item_id": item["item_id"], "status": "in_progress", "reopen": True},
            None,
            {},
        )
        assert reopened["item"]["status"] == "in_progress"
        assert reopened["item"]["closed_at"] is None

        # List & pagination
        listed = await v1_work_items.run(
            server,
            _op("work_items.list"),
            {"status": ["in_progress"], "limit": 10},
            None,
            {},
        )
        assert listed["total"] == 1 and listed["items"][0]["item_id"] == item["item_id"]

        # Verify SSE events were published
        events = []
        while not q.empty():
            _, _, ev = q.get_nowait()
            events.append(ev)
        assert any(ev.get("type") == "work_item.updated" and ev.get("item_id") == item["item_id"] for ev in events)

    run_db(test, monkeypatch)


def test_needs_you_validation_and_answer_wakeup(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        woken_calls: list[dict[str, Any]] = []

        class _FakeLiveWorkers:
            async def send_to_worker(
                self,
                *,
                task_id: str,
                to: str,
                body: str,
                kind: str = "instruct",
                delivery: str = "steer",
            ) -> dict[str, Any]:
                woken_calls.append({"task_id": task_id, "to": to, "body": body, "kind": kind, "delivery": delivery})
                return {"delivered": True}

        from looper.db import live_workers as db_live_workers

        async def _fake_get_dispatch(dispatch_id: str, *, pool=None):
            if dispatch_id == "disp_live_001":
                return {"id": "disp_live_001", "task_id": "task_live_001", "state": "idle"}
            return None

        monkeypatch.setattr(db_live_workers, "get_dispatch", _fake_get_dispatch)

        broadcaster = Broadcaster()
        q = broadcaster.subscribe_events("*")
        server = SimpleNamespace(_broadcaster=broadcaster, _live_workers=_FakeLiveWorkers(), _bus=None)

        # Machine-leaking ask is rejected by deterministic validator
        with pytest.raises(PublicOpError) as exc_info:
            await v1_work_items.run(
                server,
                _op("work_items.create"),
                {
                    "title": "决策卡测试",
                    "status": "needs_you",
                    "asks": _sample_asks("请处理 task_62b25a117631 的提交 fdcb08436"),
                },
                None,
                {},
            )
        assert exc_info.value.code is ErrorCode.INVALID
        assert exc_info.value.details["reason"] == "needs_you_validation_failed"

        # Clean human ask succeeds and emits work_item.needs_you SSE
        res = await v1_work_items.run(
            server,
            _op("work_items.create"),
            {
                "title": "是否允许继续修复",
                "status": "needs_you",
                "worker_dispatch_id": "disp_live_001",
                "asks": _sample_asks(),
            },
            None,
            {},
        )
        item = res["item"]
        assert item["status"] == "needs_you"
        assert item["needs_you_since"] is not None

        sse_types = []
        while not q.empty():
            _, _, ev = q.get_nowait()
            sse_types.append(ev.get("type"))
        assert "work_item.needs_you" in sse_types

        # Submit answer -> transitions to in_progress and wakes Live Worker
        ans_res = await v1_work_items.run(
            server,
            _op("work_items.answer"),
            {
                "item_id": item["item_id"],
                "expected_version": item["version"],
                "answers": [{"ask_id": "q1", "selected": ["proceed"]}],
                "via": "dashboard",
            },
            None,
            {},
        )
        assert ans_res["item"]["status"] == "in_progress"
        assert ans_res["event"]["event_type"] == "answered"
        assert ans_res["woke"] is True
        assert len(woken_calls) == 1
        assert woken_calls[0]["task_id"] == "task_live_001"
        assert woken_calls[0]["to"] == "disp_live_001"
        assert "proceed" in woken_calls[0]["body"]

    run_db(test, monkeypatch)


def test_waiting_wake_source_enforcement_and_72h_sweeper(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        # Insert an active entity_watch for wake source validation
        await pool.execute(
            """
            INSERT INTO entity_watches (watch_id, manager_id, entity_kind, entity_ref, state)
            VALUES ('ew_active_1', 'manager', 'github_pr', 'foolzzz/looper#42', 'watching'),
                   ('ew_resolved_1', 'manager', 'github_pr', 'foolzzz/looper#43', 'resolved')
            """
        )

        # Waiting without wake_source_kind fails
        with pytest.raises(db_work_items.WorkItemValidationError) as exc_info:
            await work_items_service.create_work_item(
                title="等待外部检查",
                status="waiting",
            )
        assert exc_info.value.reason == "wake_source_required"

        # Waiting bound to resolved (inactive) watch fails
        with pytest.raises(db_work_items.WorkItemValidationError) as exc_info:
            await work_items_service.create_work_item(
                title="等待已结束监听",
                status="waiting",
                wake_source_kind="watch",
                wake_source_id="ew_resolved_1",
            )
        assert exc_info.value.reason == "wake_source_not_active"

        # Waiting bound to active watch succeeds and defaults wake_at to ~72h
        before = datetime.now(timezone.utc)
        item, _ = await work_items_service.create_work_item(
            title="等待 PR CI 完成",
            status="waiting",
            session_key="workspace:main",
            wake_source_kind="watch",
            wake_source_id="ew_active_1",
            wake_reason="等待 CI 运行结束",
        )
        wake_at = datetime.fromisoformat(item["wake_at"])
        delta_hours = (wake_at - before).total_seconds() / 3600.0
        assert 71.9 <= delta_hours <= 72.1

        # Sweeper is idle no-op when work_items.enabled is false (default)
        broadcaster = Broadcaster()
        q = broadcaster.subscribe_events("*")
        bus_msgs: list[Any] = []

        class _FakeBus:
            async def publish(self, envelope: Any) -> None:
                bus_msgs.append(envelope)

        sweeper = WorkItemWakeSweeper(broadcaster=broadcaster, bus=_FakeBus())
        future = before + timedelta(hours=73)
        assert await work_items_service.enabled() is False
        assert await sweeper.sweep_once(now=future) == []

        # Enable work_items -> sweeper wakes due waiting item, emits SSE, and notifies bus
        await work_items_service.set_enabled(True)
        woken = await sweeper.sweep_once(now=future)
        assert len(woken) == 1
        assert woken[0]["item_id"] == item["item_id"]
        assert woken[0]["status"] == "in_progress"
        assert woken[0]["wake_fired_at"] is not None
        assert len(bus_msgs) == 1

        events = []
        while not q.empty():
            _, _, ev = q.get_nowait()
            events.append(ev)
        assert any(ev.get("type") == "work_item.updated" and ev.get("status") == "in_progress" for ev in events)

    run_db(test, monkeypatch)


def test_attention_dedup_user_gate_ledger_bridge_and_stopped_task_gate_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def test(pool: Any) -> None:
        await pool.execute("INSERT INTO projects (id, name, work_dir) VALUES ('proj-a', 'Proj A', '/tmp/proj-a')")
        await pool.execute(
            """
            INSERT INTO tasks (id, project_id, requirement, status, title)
            VALUES ('task-active', 'proj-a', 'active req', 'waiting_user', 'Active Task'),
                   ('task-stopped', 'proj-a', 'stopped req', 'stopped', 'Stopped Task')
            """
        )
        await pool.execute(
            """
            INSERT INTO task_steps (id, task_id, step_index, step_key, instruction, kind)
            VALUES ('step-active-g1', 'task-active', 1, 'g1', 'Active Gate', 'gate'),
                   ('step-stopped-g1', 'task-stopped', 1, 'g1', 'Stopped Gate', 'gate')
            """
        )
        await pool.execute(
            """
            INSERT INTO task_user_gates (step_id, task_id, topic, state, opened_at)
            VALUES ('step-active-g1', 'task-active', '选择数据库方案', 'open', now()),
                   ('step-stopped-g1', 'task-stopped', '已停止任务的悬空关卡', 'open', now())
            """
        )

        # Ensure ledger is enabled so we can verify attention ledger deduplication.
        await pool.execute(
            "INSERT INTO system_settings (key, value) VALUES ('ledger.enabled', 'true') "
            "ON CONFLICT (key) DO UPDATE SET value = 'true'"
        )
        # Create an own open ledger item
        actor = db_ledger.Actor(kind="user", via="api", actor_id="operator")
        led_item = await db_ledger.apply(
            "add",
            actor,
            new=db_ledger.NewItem(kind="pending", title="确认发布窗口"),
            db=pool,
        )
        led_ref = str(led_item["id"])
        led_pk = db_ledger.parse_id(led_ref)

        # 1. Default-off (work_items.enabled = false):
        #    - No 'work_items' section in attention.collect()
        #    - Stopped task's dangling gate is excluded from 'gates' section (only active gate counted!)
        summary_off = await attention.collect()
        kinds_off = [s["kind"] for s in summary_off["sections"]]
        assert "work_items" not in kinds_off
        gates_off = next(s for s in summary_off["sections"] if s["kind"] == "gates")
        assert gates_off["count"] == 1
        assert [i["key"] for i in gates_off["items"]] == ["gate:step-active-g1"]

        # 2. Enable work_items and bridge both the active UserGate and Ledger item
        await work_items_service.set_enabled(True)
        wi_gate, created1 = await work_items_service.upsert_from_user_gate(
            step_id="step-active-g1",
            task_id="task-active",
            topic="选择数据库方案",
            project_id="proj-a",
        )
        assert created1 is True
        # Idempotent upsert returns created=False and same item_id
        wi_gate2, created2 = await work_items_service.upsert_from_user_gate(
            step_id="step-active-g1",
            task_id="task-active",
            topic="选择数据库方案",
            project_id="proj-a",
        )
        assert created2 is False
        assert wi_gate2["item_id"] == wi_gate["item_id"]

        wi_led, created_led = await work_items_service.upsert_from_ledger(
            ledger_ref=led_ref,
            title="确认发布窗口",
            project_id="proj-a",
        )
        assert created_led is True

        # 3. Attention deduplicates covered gate & ledger items into single 'work_items' section
        summary_on = await attention.collect()
        gates_on = next(s for s in summary_on["sections"] if s["kind"] == "gates")
        ledger_on = next(s for s in summary_on["sections"] if s["kind"] == "ledger")
        wi_sec = next(s for s in summary_on["sections"] if s["kind"] == "work_items")
        assert gates_on["count"] == 0
        assert ledger_on["count"] == 0
        assert wi_sec["count"] == 2

        # 4. Answering the gate WorkItem forwards reply to task_user_gate_messages
        await work_items_service.answer_work_item(
            wi_gate["item_id"],
            [{"ask_id": "q1", "free_text": "使用 PostgreSQL"}],
            via="dashboard",
        )
        gate_msgs = await pool.fetch(
            "SELECT * FROM task_user_gate_messages WHERE step_id = 'step-active-g1' AND role = 'user'"
        )
        assert len(gate_msgs) == 1
        assert "PostgreSQL" in gate_msgs[0]["text"]

        # 5. Marking the ledger WorkItem done closes the underlying ledger item
        await work_items_service.done_work_item(wi_led["item_id"], resolution="已确认")
        led_status = await pool.fetchval("SELECT status FROM ledger_items WHERE id = $1", led_pk)
        assert led_status == "done"

    run_db(test, monkeypatch)
