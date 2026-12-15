"""Tests for reliable bounded outbound alert retry queue (migration 2700, CRUD, backoff, recovery)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper.agents.channels import reliable_alerts
from looper.agents.channels.base import DeliveryReceipt
from looper.agents.channels.down_alerts import Monitor
from looper.agents.channels.registry import ChannelRegistry
from looper.agents.scheduler import Scheduler
from looper.db import alert_retries, channel_configs, connection
from looper.db.migrations import reliable_alert_queue as migration_2700
from tests.db_support import DSN, fresh_connection, run_db, run_with_channel_configs


# --- Unit tests (no database required) ---


def test_backoff_schedule_constants() -> None:
    assert reliable_alerts.BACKOFF_SECONDS == (15, 60, 240, 600, 1800)
    assert [reliable_alerts.next_backoff_seconds(i) for i in range(6)] == [15, 60, 240, 600, 1800, 1800]
    assert alert_retries.MAX_ACTIVE_PENDING_ROWS == 500


def test_graceful_degradation_when_db_pool_is_uninitialized(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection, "_pool", None)

    async def scenario() -> None:
        sent_ok = AsyncMock(return_value=(True, None))
        outcome_ok = await reliable_alerts.deliver_with_retry_queue(
            sent_ok,
            source_kind="channel_down",
            source_id="channel-lark",
            alert_kind="recovery",
            dedupe_key="uninit-ok",
            channel_id="channel-telegram",
            chat_id="1000001",
            message_text="恢复：渠道已恢复",
        )
        assert outcome_ok.delivered is True
        assert outcome_ok.queued is False
        sent_ok.assert_awaited_once()

        sent_fail = AsyncMock(side_effect=RuntimeError("transport down"))
        outcome_fail = await reliable_alerts.deliver_with_retry_queue(
            sent_fail,
            source_kind="channel_down",
            source_id="channel-lark",
            alert_kind="alert",
            dedupe_key="uninit-fail",
            channel_id="channel-telegram",
            chat_id="1000001",
            message_text="告警：渠道不可用",
        )
        assert outcome_fail.delivered is False
        assert outcome_fail.queued is False
        assert "transport down" in outcome_fail.error

        summary = await reliable_alerts.drain_due_retries(sent_ok)
        assert summary == reliable_alerts.DrainSummary()

        # Scheduler integration also stays safe when DB pool is uninitialized.
        scheduler = Scheduler(bus=SimpleNamespace(publish=AsyncMock()), sender=sent_fail)
        sched_outcome = await scheduler.deliver_alert(
            source_id="sched-1",
            alert_kind="alert",
            dedupe_key="sched-uninit",
            channel_id="channel-telegram",
            chat_id="1000001",
            message_text="告警：任务连续失败",
        )
        assert sched_outcome.delivered is False
        assert sched_outcome.queued is False
        await scheduler._retry_notices()

    asyncio.run(scenario())


# --- PostgreSQL migration 2700 & CRUD/queue integration tests ---


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_migration_2700_apply_constraints_and_rollback_round_trip() -> None:
    async def scenario() -> None:
        async with fresh_connection() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now())"
            )
            assert migration_2700.name == "reliable_alert_queue"
            assert (migration_2700.order, migration_2700.pending_order) == (2700, 2700)
            assert await migration_2700.pending(conn) is True

            applied = await migration_2700.apply(conn, sql="", state="")
            assert applied is True
            assert await migration_2700.pending(conn) is False
            # Second apply is an idempotent no-op.
            assert await migration_2700.apply(conn, sql="", state="") is False

            # Indexes exist.
            indexes = {
                row["indexname"]
                for row in await conn.fetch(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
                    "AND tablename = 'outbound_alert_retries'"
                )
            }
            assert "idx_outbound_alert_retries_due" in indexes
            assert "idx_outbound_alert_retries_source" in indexes

            now = datetime.now(timezone.utc)
            # CHECK constraint rejects invalid alert_kind.
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "INSERT INTO outbound_alert_retries "
                    "(retry_id, source_kind, source_id, alert_kind, dedupe_key, channel_id, chat_id, message_text, next_retry_at) "
                    "VALUES ('r1', 's', 'id1', 'invalid_kind', 'dk1', 'c1', 'u1', 'msg', $1)",
                    now,
                )

            # CHECK constraint rejects invalid state.
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "INSERT INTO outbound_alert_retries "
                    "(retry_id, source_kind, source_id, alert_kind, dedupe_key, channel_id, chat_id, message_text, next_retry_at, state) "
                    "VALUES ('r2', 's', 'id1', 'alert', 'dk2', 'c1', 'u1', 'msg', $1, 'bad_state')",
                    now,
                )

            # Rollback drops the table cleanly; removing migration marker lets apply() recreate it.
            await conn.execute(migration_2700.rollback_ddl)
            assert await conn.fetchval("SELECT to_regclass('outbound_alert_retries')") is None
            await conn.execute("DELETE FROM schema_migrations WHERE name = $1", migration_2700.name)
            assert await migration_2700.pending(conn) is True
            assert await migration_2700.apply(conn, sql="", state="") is True
            assert await conn.fetchval("SELECT to_regclass('outbound_alert_retries')") is not None

    asyncio.run(scenario())


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_dedupe_and_pending_cap_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        base = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)

        first = await alert_retries.enqueue_or_dedupe(
            source_kind="channel_down",
            source_id="channel-lark",
            alert_kind="alert",
            dedupe_key="same-key",
            channel_id="channel-telegram",
            chat_id="1000001",
            message_text="v1",
            next_retry_at=base + timedelta(seconds=60),
            last_error="err-1",
            now=base,
            pool=pool,
        )
        second = await alert_retries.enqueue_or_dedupe(
            source_kind="channel_down",
            source_id="channel-lark",
            alert_kind="alert",
            dedupe_key="same-key",
            channel_id="channel-telegram",
            chat_id="1000001",
            message_text="v2",
            next_retry_at=base + timedelta(seconds=15),
            last_error="err-2",
            now=base + timedelta(seconds=5),
            pool=pool,
        )
        assert second["retry_id"] == first["retry_id"]
        assert second["message_text"] == "v2"
        assert second["last_error"] == "err-2"
        assert second["next_retry_at"] == base + timedelta(seconds=15)
        assert await alert_retries.count_pending(pool=pool) == 1

        # Clean out the single row and test bounded active pending eviction (max_pending=5).
        await alert_retries.mark_delivered(first["retry_id"], now=base + timedelta(seconds=10), pool=pool)
        assert await alert_retries.count_pending(pool=pool) == 0

        created_ids: list[str] = []
        for idx in range(8):
            row = await alert_retries.enqueue_or_dedupe(
                source_kind="schedule",
                source_id=f"sched-{idx}",
                alert_kind="alert",
                dedupe_key=f"cap-{idx}",
                channel_id="channel-telegram",
                chat_id="1000001",
                message_text=f"alert #{idx}",
                next_retry_at=base + timedelta(seconds=15 + idx),
                now=base + timedelta(seconds=idx),
                max_pending=5,
                pool=pool,
            )
            created_ids.append(row["retry_id"])

        assert await alert_retries.count_pending(pool=pool) == 5
        states = [
            (await alert_retries.get_by_id(rid, pool=pool))["state"]  # type: ignore[index]
            for rid in created_ids
        ]
        assert states == ["expired", "expired", "expired", "pending", "pending", "pending", "pending", "pending"]

        # Prune removes terminal rows older than cutoff while keeping pending rows intact.
        pruned = await alert_retries.prune_old(older_than=base + timedelta(seconds=100), pool=pool)
        assert pruned == 4  # 1 delivered + 3 expired
        assert await alert_retries.count_pending(pool=pool) == 5

    run_db(test, monkeypatch, migrate=True)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_exponential_backoff_and_expiration(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
        fail_send = AsyncMock(return_value=(False, "gateway 503"))

        outcome = await reliable_alerts.deliver_with_retry_queue(
            fail_send,
            source_kind="channel_down",
            source_id="channel-lark",
            alert_kind="alert",
            dedupe_key="backoff-test",
            channel_id="channel-telegram",
            chat_id="1000001",
            message_text="告警：渠道不可用",
            now=now,
            pool=pool,
        )
        assert outcome.delivered is False
        assert outcome.queued is True
        assert outcome.retry_id is not None

        row = await alert_retries.get_by_id(outcome.retry_id, pool=pool)
        assert row is not None
        assert row["state"] == "pending"
        assert row["attempt_count"] == 0
        assert row["next_retry_at"] == now + timedelta(seconds=15)

        # Not due before 15s.
        early = await reliable_alerts.drain_due_retries(fail_send, now=now + timedelta(seconds=14), pool=pool)
        assert early == reliable_alerts.DrainSummary()

        # Walk through all 5 exponential backoff attempts: 15, 60, 240, 600, 1800 -> expired on 5th retry failure.
        expected_next_delays = (60, 240, 600, 1800)
        cursor = now + timedelta(seconds=15)
        for attempt_idx, expected_delay in enumerate(expected_next_delays, start=1):
            summary = await reliable_alerts.drain_due_retries(fail_send, now=cursor, pool=pool)
            assert summary == reliable_alerts.DrainSummary(processed=1, rescheduled=1)
            row = await alert_retries.get_by_id(outcome.retry_id, pool=pool)
            assert row is not None
            assert row["state"] == "pending"
            assert row["attempt_count"] == attempt_idx
            assert row["next_retry_at"] == cursor + timedelta(seconds=expected_delay)
            cursor = cursor + timedelta(seconds=expected_delay)

        # 5th retry fails -> attempt_count reaches max_attempts (5) -> expired!
        final_summary = await reliable_alerts.drain_due_retries(fail_send, now=cursor, pool=pool)
        assert final_summary == reliable_alerts.DrainSummary(processed=1, expired=1)
        row = await alert_retries.get_by_id(outcome.retry_id, pool=pool)
        assert row is not None
        assert row["state"] == "expired"
        assert row["attempt_count"] == 5

        # No further retries happen once expired.
        after = await reliable_alerts.drain_due_retries(fail_send, now=cursor + timedelta(hours=2), pool=pool)
        assert after == reliable_alerts.DrainSummary()

    run_db(test, monkeypatch)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_recovery_prepends_undelivered_alert_summary_and_supersedes_pending_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def test(pool: Any) -> None:
        t0 = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc)
        fail_send = AsyncMock(side_effect=RuntimeError("network timeout"))
        delivered_messages: list[tuple[str, str, str]] = []

        async def ok_send(channel_id: str, chat_id: str, text: str) -> tuple[bool, str | None]:
            delivered_messages.append((channel_id, chat_id, text))
            return True, None

        alert_outcome = await reliable_alerts.deliver_with_retry_queue(
            fail_send,
            source_kind="channel_down",
            source_id="channel-lark",
            alert_kind="alert",
            dedupe_key="outage-alert-1",
            channel_id="channel-telegram",
            chat_id="1000001",
            message_text="告警：渠道 channel-lark 已持续不可用超过 10 分钟。",
            now=t0,
            pool=pool,
        )
        assert alert_outcome.queued is True
        assert alert_outcome.retry_id is not None

        # Recovery arrives while the prior alert is still pending.
        rec_outcome = await reliable_alerts.deliver_with_retry_queue(
            ok_send,
            source_kind="channel_down",
            source_id="channel-lark",
            alert_kind="recovery",
            dedupe_key="outage-recovery-1",
            channel_id="channel-telegram",
            chat_id="1000001",
            message_text="恢复：渠道 channel-lark 已恢复运行和投递。",
            now=t0 + timedelta(seconds=5),
            pool=pool,
        )
        assert rec_outcome.delivered is True
        assert rec_outcome.superseded_count == 1
        assert len(delivered_messages) == 1
        sent_text = delivered_messages[0][2]
        assert sent_text.startswith("[补发此前未送达告警摘要] 告警：渠道 channel-lark 已持续不可用超过 10 分钟。\n\n")
        assert sent_text.endswith("恢复：渠道 channel-lark 已恢复运行和投递。")

        # Prior alert row is now superseded and must NOT be resent when its backoff elapses.
        prior = await alert_retries.get_by_id(alert_outcome.retry_id, pool=pool)
        assert prior is not None
        assert prior["state"] == "superseded"
        drain_after = await reliable_alerts.drain_due_retries(ok_send, now=t0 + timedelta(minutes=5), pool=pool)
        assert drain_after == reliable_alerts.DrainSummary()
        assert len(delivered_messages) == 1

    run_db(test, monkeypatch)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_down_alerts_monitor_retries_failed_alert_and_attaches_summary_on_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def test(pool: Any) -> None:
        clock = [datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc)]
        await channel_configs.set_config(
            "channel-lark",
            {"enabled": True, "config": {"allowed_open_ids": ["ou_1"], "operator_sender_id": "ou_1"}},
            pool=pool,
        )
        await channel_configs.set_config(
            "channel-telegram",
            {"enabled": True, "config": {"allowed_user_ids": ["1000001"], "operator_sender_id": "1000001"}},
            pool=pool,
        )
        registry = ChannelRegistry(SimpleNamespace())
        monkeypatch.setattr(registry, "_delivery_clock", lambda: clock[0])
        telegram = SimpleNamespace(
            channel_id="channel-telegram",
            channel_type="telegram",
            healthcheck=lambda: {"channel": "telegram", "healthy": True},
            notify=AsyncMock(return_value=DeliveryReceipt("telegram", False, error="transient 502")),
        )
        registry._channels["channel-telegram"] = telegram
        # channel-lark is missing -> down.
        monitor = Monitor(registry, clock=lambda: clock[0])
        await monitor.tick()
        clock[0] += timedelta(minutes=11)
        await monitor.tick()

        # First alert attempt to telegram failed and was queued (not silently dropped).
        assert telegram.notify.await_count == 1
        assert await alert_retries.count_pending(source_kind="channel_down", pool=pool) == 1

        # Telegram recovers 20s later -> next tick drains and delivers the queued alert!
        telegram.notify.return_value = DeliveryReceipt("telegram", True)
        clock[0] += timedelta(seconds=20)
        await monitor.tick()
        assert telegram.notify.await_count == 2
        assert await alert_retries.count_pending(source_kind="channel_down", pool=pool) == 0

        # Now test recovery attaching summary when alert is still pending:
        # First let lark recover, then start a second outage where telegram fails until lark recovers.
        registry._channels["channel-lark"] = SimpleNamespace(
            channel_id="channel-lark",
            channel_type="lark",
            healthcheck=lambda: {"channel": "lark", "healthy": True},
            notify=AsyncMock(return_value=DeliveryReceipt("lark", True)),
        )
        clock[0] += timedelta(seconds=10)
        await monitor.tick()
        assert telegram.notify.await_count == 3  # plain recovery

        # Second outage: telegram fails on the alert, then lark recovers before retry backoff elapses.
        registry._channels.pop("channel-lark")
        telegram.notify.return_value = DeliveryReceipt("telegram", False, error="transient 503")
        clock[0] += timedelta(minutes=1)
        await monitor.tick()
        clock[0] += timedelta(minutes=11)
        await monitor.tick()
        assert await alert_retries.count_pending(source_kind="channel_down", pool=pool) == 1

        # Lark comes back 5s later (before the 15s alert retry), and telegram is healthy again.
        registry._channels["channel-lark"] = SimpleNamespace(
            channel_id="channel-lark",
            channel_type="lark",
            healthcheck=lambda: {"channel": "lark", "healthy": True},
            notify=AsyncMock(return_value=DeliveryReceipt("lark", True)),
        )
        telegram.notify.return_value = DeliveryReceipt("telegram", True)
        clock[0] += timedelta(seconds=3)
        registry.record_delivery("channel-telegram", True)
        clock[0] += timedelta(seconds=2)
        await monitor.tick()

        last_sent = telegram.notify.call_args.args[1]
        assert last_sent.startswith("[补发此前未送达告警摘要]")
        assert "恢复：渠道 channel-lark" in last_sent
        assert await alert_retries.count_pending(source_kind="channel_down", pool=pool) == 0

    run_with_channel_configs(test, monkeypatch)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_scheduler_alert_queue_drains_due_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        clock = [datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)]
        calls: list[tuple[str, str, str]] = []
        should_succeed = [False]

        async def sender(channel_id: str, chat_id: str, text: str) -> tuple[bool, str | None]:
            calls.append((channel_id, chat_id, text))
            if should_succeed[0]:
                return True, None
            return False, "rate limited"

        scheduler = Scheduler(bus=SimpleNamespace(publish=AsyncMock()), clock=lambda: clock[0], sender=sender)
        outcome = await scheduler.deliver_alert(
            source_id="sched-42",
            alert_kind="alert",
            dedupe_key="sched-42-alert-1",
            channel_id="channel-telegram",
            chat_id="1000001",
            message_text="告警：定时任务连续失败 3 次",
        )
        assert outcome.delivered is False
        assert outcome.queued is True
        assert len(calls) == 1

        # Retry at t+15s succeeds via Scheduler._retry_notices().
        should_succeed[0] = True
        clock[0] += timedelta(seconds=15)
        await scheduler._retry_notices()
        assert len(calls) == 2
        assert await alert_retries.count_pending(source_kind="schedule", pool=pool) == 0

    run_db(test, monkeypatch)
