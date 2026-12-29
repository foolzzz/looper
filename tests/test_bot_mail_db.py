"""PostgreSQL integration tests for Track A: Async Bot Mail, Peer Directory & Work Items linkage."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest

from looper.agents import bot_collab_guards as guards
from looper.agents import bot_mail as bot_mail_service
from looper.agents import work_items as work_items_service
from looper.agents.broadcast import Broadcaster
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import bot_mail as v1_bot_mail
from looper.db import bot_mail as db_bot_mail
from looper.db import managers as db_managers
from looper.db import system_settings as db_settings
from looper.db import work_items as db_work_items
from looper.db.migrations import bot_mail_and_directory as mig_2940
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


class _FakeBus:
    def __init__(self, *, fail_times: int = 0) -> None:
        self.published: list[Any] = []
        self._fail_remaining = fail_times

    async def publish(self, envelope: Any) -> None:
        if self._fail_remaining > 0:
            self._fail_remaining -= 1
            raise RuntimeError("simulated bus outage")
        self.published.append(envelope)


def _op(op_id: str):
    return next(op for op in v1_bot_mail.OPERATIONS if op.operation_id == op_id)


async def _seed_bots(pool: Any) -> None:
    async with pool.acquire() as conn:
        for bot_id, name, enabled, hint in (
            ("manager-architect", "Architect Bot", True, "System design and schemas"),
            ("manager-reviewer", "Reviewer Bot", True, "Security and protocol review"),
            ("manager-disabled", "Disabled Bot", False, "Turned off"),
            ("manager-archived", "Archived Bot", True, "Archived employee"),
        ):
            await db_managers.insert_manager(
                {
                    "id": bot_id,
                    "name": name,
                    "description": f"{name} description",
                    "system_prompt": f"You are {name}.",
                    "profile_id": None,
                    "tools": "all",
                    "task_scope": "all",
                    "task_policy": "free",
                    "enabled": enabled,
                    "idle_timeout_seconds": 0,
                    "scope_project_ids": [],
                    "routing_aliases": [bot_id.replace("manager-", "")],
                    "routing_hint": hint,
                },
                conn=conn,
            )
    await db_settings.put_settings({"managers.archived_ids": '["manager-archived"]'}, pool=pool)
    await bot_mail_service.set_settings(enabled_value=True, max_hops=3, pool=pool)


def test_migration_2940_rollback_and_reapply(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        async with pool.acquire() as conn:
            assert await mig_2940.pending(conn) is False
            await conn.execute(mig_2940.rollback_ddl)
            assert await mig_2940.pending(conn) is True
            assert await mig_2940.apply(conn, sql="", state="clean") is True
            assert await mig_2940.pending(conn) is False
            # Idempotent second apply
            assert await mig_2940.apply(conn, sql="", state="clean") is False

    run_db(test, monkeypatch)


def test_peer_directory_excludes_disabled_archived_and_self(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        bots = await bot_mail_service.list_peer_bot_directory(exclude_bot_id="manager-architect", pool=pool)
        ids = {b["id"] for b in bots}
        assert "manager-reviewer" in ids
        assert "manager-architect" not in ids
        assert "manager-disabled" not in ids
        assert "manager-archived" not in ids

        filtered = await bot_mail_service.list_peer_bot_directory(query="security", pool=pool)
        assert [b["id"] for b in filtered] == ["manager-reviewer"]

    run_db(test, monkeypatch)


def test_question_async_wake_reply_and_idempotency(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        bus = _FakeBus()
        broadcaster = Broadcaster()
        q = broadcaster.subscribe_events("*")
        limiter = guards.BotCollabRateLimiter()

        # 1. Send question -> wakes recipient, keeps sender ownership
        res = await bot_mail_service.send_mail(
            from_bot_id="manager-architect",
            to_bot_id="manager-reviewer",
            kind="question",
            subject="Check migration 2940 indexes",
            body="Do we need a partial index on work_item_id?",
            idempotency_key="idem-q-1",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert res["deduplicated"] is False
        thread = res["thread"]
        msg = res["message"]
        assert thread["thread_id"].startswith("bmt_")
        assert msg["message_id"].startswith("bmm_")
        assert thread["current_owner_bot_id"] == "manager-architect"
        assert thread["status"] == "open"
        assert msg["wakes_target"] is True
        assert len(bus.published) == 1
        assert bus.published[0].target.agent_id == "manager-reviewer"
        assert bus.published[0].metadata["bot_mail_wake"]["thread_id"] == thread["thread_id"]

        # SSE emitted
        _event_id, _task_scope, event = q.get_nowait()
        assert event["type"] == "bot_mail.updated"
        assert event["thread_id"] == thread["thread_id"]

        # 2. Idempotent retry -> deduplicated, zero extra wakes
        dup = await bot_mail_service.send_mail(
            from_bot_id="manager-architect",
            to_bot_id="manager-reviewer",
            kind="question",
            subject="Check migration 2940 indexes",
            body="Do we need a partial index on work_item_id?",
            idempotency_key="idem-q-1",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert dup["deduplicated"] is True
        assert dup["message"]["message_id"] == msg["message_id"]
        assert len(bus.published) == 1

        # 3. Substantive reply -> auto-wakes sender, thread becomes answered
        rep = await bot_mail_service.reply_mail(
            message_id=msg["message_id"],
            from_bot_id="manager-reviewer",
            body="Yes, add a partial index WHERE work_item_id IS NOT NULL to keep index size small.",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert rep["deduplicated"] is False
        assert rep["thread"]["status"] == "answered"
        assert rep["thread"]["hop_count"] == 2
        assert rep["message"]["wakes_target"] is True
        assert len(bus.published) == 2
        assert bus.published[1].target.agent_id == "manager-architect"

        # 4. Polite ack reply -> persisted, wakes_target=False, zero new bus wakeups
        ack = await bot_mail_service.reply_mail(
            message_id=rep["message"]["message_id"],
            from_bot_id="manager-architect",
            body="收到，谢谢！",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert ack["message"]["wakes_target"] is False
        assert ack["message"]["wake_suppressed_reason"] == "polite_ack_echo"
        assert len(bus.published) == 2

    run_db(test, monkeypatch)


def test_handoff_transfers_work_item_owner_and_forbids_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        bus = _FakeBus()
        limiter = guards.BotCollabRateLimiter()

        # Worker tier handoff rejected with 403
        with pytest.raises(PublicOpError) as exc_info:
            await bot_mail_service.send_mail(
                from_bot_id="manager-architect",
                to_bot_id="manager-reviewer",
                kind="handoff",
                subject="Unauthorized handoff",
                body="Please take over",
                caller_tier="worker",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            )
        assert exc_info.value.code is ErrorCode.FORBIDDEN

        # Create a Work Item owned by manager-architect
        wi, _ = await work_items_service.create_work_item(
            title="Review Track A protocol",
            summary="Initial owner is architect",
            status="in_progress",
            manager_id="manager-architect",
            pool=pool,
        )
        res = await bot_mail_service.send_mail(
            from_bot_id="manager-architect",
            to_bot_id="manager-reviewer",
            kind="handoff",
            subject="Take over protocol review",
            body="Handing off final security review to you.",
            work_item_id=wi["item_id"],
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        assert res["thread"]["current_owner_bot_id"] == "manager-reviewer"
        assert res["thread"]["work_item_id"] == wi["item_id"]

        # Verify Work Item ownership transferred and link recorded
        readback = await bot_mail_service.read_work_item_for_bot(wi["item_id"], pool=pool)
        assert readback["item"]["manager_id"] == "manager-reviewer"
        assert any(
            lk["target_kind"] == "bot_mail_thread"
            and lk["target_ref"] == res["thread"]["thread_id"]
            and lk["relation"] == "owns"
            for lk in readback["links"]
        )

        # Handoff confirmation reply without substantive question sets accepted & does not bounce-wake
        rep = await bot_mail_service.reply_mail(
            message_id=res["message"]["message_id"],
            from_bot_id="manager-reviewer",
            body="Accepted ownership. Starting the full security checklist now.",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        assert rep["thread"]["status"] == "accepted"
        assert rep["message"]["wakes_target"] is False
        assert rep["message"]["wake_suppressed_reason"] == "handoff_terminal"
        assert len(bus.published) == 1

    run_db(test, monkeypatch)


def test_hop_limit_circuit_breaker_and_status_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        await bot_mail_service.set_settings(enabled_value=True, max_hops=2, pool=pool)
        bus = _FakeBus()
        limiter = guards.BotCollabRateLimiter()

        # status is strictly rejected with 400 and writes zero outbox rows
        with pytest.raises(PublicOpError) as exc_info:
            await bot_mail_service.send_mail(
                from_bot_id="manager-architect",
                to_bot_id="manager-reviewer",
                kind="status",
                subject="Progress 50%",
                body="Halfway done",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            )
        assert exc_info.value.code is ErrorCode.INVALID
        assert (exc_info.value.details or {}).get("reason") == "status_never_mailed_use_work_item"
        assert await db_bot_mail.list_pending_outbox(pool=pool) == []

        # Create a Work Item and question thread with max_hops=2
        wi, _ = await work_items_service.create_work_item(
            title="Circuit breaker test item",
            status="in_progress",
            manager_id="manager-architect",
            pool=pool,
        )
        m1 = await bot_mail_service.send_mail(
            from_bot_id="manager-architect",
            to_bot_id="manager-reviewer",
            kind="question",
            subject="Ping pong guard",
            body="Question hop 1?",
            work_item_id=wi["item_id"],
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        m2 = await bot_mail_service.reply_mail(
            message_id=m1["message"]["message_id"],
            from_bot_id="manager-reviewer",
            body="Answer hop 2 with follow-up question?",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        assert m2["thread"]["hop_count"] == 2 and m2["message"]["wakes_target"] is True

        # Hop 3 exceeds max_hops=2 -> circuit_broken, wakes_target=False, comment on Work Item
        m3 = await bot_mail_service.reply_mail(
            message_id=m2["message"]["message_id"],
            from_bot_id="manager-architect",
            body="Another follow-up question hop 3?",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        assert m3["thread"]["status"] == "circuit_broken"
        assert m3["message"]["wakes_target"] is False
        assert m3["message"]["wake_suppressed_reason"] == "hop_limit_reached"

        wi_bundle = await bot_mail_service.read_work_item_for_bot(wi["item_id"], pool=pool)
        assert any("Circuit Broken" in str(ev.get("payload", {}).get("text", "")) for ev in wi_bundle["events"])

        # Further replies on a circuit_broken thread fail with 409 CONFLICT
        with pytest.raises(PublicOpError) as conflict_exc:
            await bot_mail_service.reply_mail(
                message_id=m3["message"]["message_id"],
                from_bot_id="manager-reviewer",
                body="Trying to reply after circuit break",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            )
        assert conflict_exc.value.code is ErrorCode.CONFLICT
        assert (conflict_exc.value.details or {}).get("reason") == "thread_circuit_broken"

    run_db(test, monkeypatch)


def test_outbox_crash_recovery_and_dead_letter(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        limiter = guards.BotCollabRateLimiter()

        # Send with bus=None so outbox stays pending (simulates crash before dispatch)
        res = await bot_mail_service.send_mail(
            from_bot_id="manager-architect",
            to_bot_id="manager-reviewer",
            kind="question",
            subject="Survives restart",
            body="Pending wakeup must survive restart",
            bus=None,
            rate_limiter=limiter,
            pool=pool,
        )
        pending = await db_bot_mail.list_pending_outbox(pool=pool)
        assert len(pending) == 1 and pending[0]["message_id"] == res["message"]["message_id"]

        # Simulate hot restart recovery
        bus = _FakeBus()
        stats = await bot_mail_service.reconcile_pending_wakes(bus=bus, pool=pool)
        assert stats == {"dispatched": 1, "failed": 0, "dead_letter": 0}
        assert len(bus.published) == 1
        assert await db_bot_mail.list_pending_outbox(pool=pool) == []

        # Test dead_letter after max_attempts
        await bot_mail_service.send_mail(
            from_bot_id="manager-architect",
            to_bot_id="manager-reviewer",
            kind="question",
            subject="Dead letter check",
            body="Will fail dispatch",
            bus=None,
            rate_limiter=limiter,
            pool=pool,
        )
        failing_bus = _FakeBus(fail_times=10)
        dispatcher = bot_mail_service.BotMailWakeDispatcher(bus=failing_bus, max_attempts=2)
        s1 = await dispatcher.dispatch_pending(pool=pool)
        assert s1 == {"dispatched": 0, "failed": 1, "dead_letter": 0}
        s2 = await dispatcher.dispatch_pending(pool=pool)
        assert s2 == {"dispatched": 0, "failed": 1, "dead_letter": 1}
        assert await db_bot_mail.list_pending_outbox(max_attempts=2, pool=pool) == []

    run_db(test, monkeypatch)


def test_archived_disabled_bot_rejected_and_v1_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        bus = _FakeBus()
        server = SimpleNamespace(_bus=bus, _broadcaster=Broadcaster())

        for bad_target in ("manager-disabled", "manager-archived", "manager-missing"):
            with pytest.raises(PublicOpError) as exc_info:
                await v1_bot_mail.run(
                    server,
                    _op("bot_mail.send"),
                    {
                        "from_bot_id": "manager-architect",
                        "to_bot_id": bad_target,
                        "kind": "question",
                        "subject": "Hi",
                        "body": "Are you there?",
                    },
                    None,
                    {},
                )
            assert exc_info.value.code is ErrorCode.NOT_FOUND

        sent = await v1_bot_mail.run(
            server,
            _op("bot_mail.send"),
            {
                "from_bot_id": "manager-architect",
                "to_bot_id": "manager-reviewer",
                "kind": "question",
                "subject": "HTTP v1 check",
                "body": "Can you verify this?",
            },
            None,
            {},
        )
        tid = sent["thread"]["thread_id"]
        listed = await v1_bot_mail.run(server, _op("bot_mail.threads_list"), {"bot_id": "manager-reviewer"}, None, {})
        assert any(t["thread_id"] == tid for t in listed["threads"])

        fetched = await v1_bot_mail.run(server, _op("bot_mail.thread_get"), {"thread_id": tid}, None, {})
        assert fetched["thread"]["thread_id"] == tid and len(fetched["messages"]) == 1

        closed = await v1_bot_mail.run(
            server,
            _op("bot_mail.thread_close"),
            {"thread_id": tid, "reason": "resolved"},
            None,
            {},
        )
        assert closed["thread"]["status"] == "closed"

        # DB CHECK constraint blocks self-send even if bypassed directly
        async with pool.acquire() as conn:
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    """
                    INSERT INTO bot_mail_messages
                        (message_id, thread_id, from_bot_id, to_bot_id, message_kind, body)
                    VALUES ('bmm_self00000001', $1, 'manager-architect', 'manager-architect', 'question', 'self')
                    """,
                    tid,
                )

    run_db(test, monkeypatch)
