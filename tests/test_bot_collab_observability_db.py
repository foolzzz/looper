"""Unit and PostgreSQL integration tests for v2.19.0 Track D cross-Bot collaboration observability."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg
import pytest

from looper.agents import bot_collab_guards as guards
from looper.agents import bot_mail as bot_mail_service
from looper.agents import bot_rooms as bot_rooms_service
from looper.agents import intelligence_loop_metrics as il_metrics
from looper.agents.v1_domains import intelligence_loop as v1_il
from looper.db import collaboration_metrics as db_collab_metrics
from looper.db import managers as db_managers
from looper.db import work_items as db_work_items
from tests.db_support import DSN, run_db


class _FakeBus:
    def __init__(self, *, fail_times: int = 0) -> None:
        self.published: list[Any] = []
        self._fail_remaining = fail_times

    async def publish(self, envelope: Any) -> None:
        if self._fail_remaining > 0:
            self._fail_remaining -= 1
            raise RuntimeError("simulated bus outage")
        self.published.append(envelope)


def test_build_bot_collab_metrics_pure_and_empty_defaults() -> None:
    empty = db_collab_metrics.empty_bot_collab_metrics()
    assert empty["mail_sent_total"] == {"question": 0, "handoff": 0, "reply": 0, "total": 0}
    assert empty["mail_median_reply_latency_ms"] is None
    assert empty["handoff_completion_rate"] == {
        "accepted": 0,
        "total": 0,
        "rate": None,
        "sample_size": 0,
        "low_sample": True,
    }
    assert empty["anti_echo_suppressed_total"] == 0
    assert empty["circuit_broken_threads_total"] == 0
    assert empty["room_messages_total"] == 0
    assert empty["room_wakes_dispatched_total"] == 0
    assert empty["room_wakes_suppressed_total"]["total"] == 0
    assert empty["outbox_dead_letter_total"] == 0

    built = db_collab_metrics.build_bot_collab_metrics(
        mail_kind_counts={"question": 3, "handoff": 2, "reply": 4},
        reply_latencies_ms=[1200, 300, 600],
        handoff_accepted=1,
        handoff_total=2,
        mail_anti_echo_suppressed=2,
        circuit_broken_threads=1,
        room_messages_total=10,
        room_wakes_dispatched_total=7,
        room_suppressed_by_reason={
            "polite_ack_echo": 3,
            "fanout_capped": 2,
            "auto_round_limit": 1,
            "no_explicit_mention": 1,
        },
        outbox_dead_letter_total=1,
    )
    assert built["mail_sent_total"] == {"question": 3, "handoff": 2, "reply": 4, "total": 9}
    assert built["mail_median_reply_latency_ms"] == 600
    assert built["handoff_completion_rate"] == {
        "accepted": 1,
        "total": 2,
        "rate": 0.5,
        "sample_size": 2,
        "low_sample": True,
    }
    # anti_echo_suppressed_total combines mail polite_ack_echo (2) + room polite_ack_echo (3)
    assert built["anti_echo_suppressed_total"] == 5
    assert built["circuit_broken_threads_total"] == 1
    assert built["room_messages_total"] == 10
    assert built["room_wakes_dispatched_total"] == 7
    assert built["room_wakes_suppressed_total"] == {
        "polite_ack_echo": 3,
        "fanout_capped": 2,
        "auto_round_limit": 1,
        "no_explicit_mention": 1,
        "observer_or_muted": 0,
        "total": 7,
    }
    assert built["outbox_dead_letter_total"] == 1


def test_bot_collab_overview_gracefully_handles_missing_tables() -> None:
    class _MissingTableConn:
        async def fetch(self, *args: Any, **kwargs: Any) -> list[Any]:
            raise asyncpg.UndefinedTableError("relation does not exist")

        async def fetchrow(self, *args: Any, **kwargs: Any) -> Any:
            raise asyncpg.UndefinedTableError("relation does not exist")

    result = asyncio.run(db_collab_metrics.bot_collab_overview(days=7, pool=_MissingTableConn()))
    assert result == db_collab_metrics.empty_bot_collab_metrics()


def test_intelligence_loop_response_schema_allows_optional_bot_collab() -> None:
    schema = v1_il.INTELLIGENCE_LOOP_RES
    assert schema["additionalProperties"] is False
    assert "bot_collab" in schema["properties"]
    assert "bot_collab" not in schema["required"]


async def _seed_bots(pool: Any) -> None:
    async with pool.acquire() as conn:
        for bot_id, name in (
            ("manager-alpha", "Alpha Bot"),
            ("manager-beta", "Beta Bot"),
            ("manager-gamma", "Gamma Bot"),
            ("manager-delta", "Delta Bot"),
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
                    "enabled": True,
                    "idle_timeout_seconds": 0,
                    "scope_project_ids": [],
                    "routing_aliases": [bot_id],
                    "routing_hint": f"{name} routing",
                },
                conn=conn,
            )


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_bot_collab_observability_empty_and_disabled_pg(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check(pool: Any) -> None:
        # Both feature flags default to False and tables are empty -> clean zero-value metrics, no NULL->0 coercion.
        assert await bot_mail_service.enabled(pool=pool) is False
        assert await bot_rooms_service.enabled(pool=pool) is False

        bc = await db_collab_metrics.bot_collab_overview(days=7, pool=pool)
        assert bc == db_collab_metrics.empty_bot_collab_metrics()
        assert bc["mail_median_reply_latency_ms"] is None
        assert bc["handoff_completion_rate"]["rate"] is None

        ov = await db_collab_metrics.collaboration_overview(days=7, pool=pool)
        assert "bot_collab" in ov
        assert ov["bot_collab"] == db_collab_metrics.empty_bot_collab_metrics()

        il = await il_metrics.compute_intelligence_loop(days=7, pool=pool)
        assert "bot_collab" in il
        assert il["bot_collab"] == db_collab_metrics.empty_bot_collab_metrics()

    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_bot_collab_observability_end_to_end_pg(monkeypatch: pytest.MonkeyPatch) -> None:
    async def check(pool: Any) -> None:
        await _seed_bots(pool)
        await bot_mail_service.set_settings(enabled_value=True, max_hops=2, pool=pool)
        await bot_rooms_service.set_settings(
            enabled_value=True,
            default_max_wakes_per_message=2,
            default_max_auto_rounds=4,
            pool=pool,
        )

        bus = _FakeBus()
        limiter = guards.BotCollabRateLimiter()

        # 1. Question thread with substantive reply (known latency) + polite ack echo reply.
        q_res = await bot_mail_service.send_mail(
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            kind="question",
            subject="Verify migration order",
            body="Is migration 2950 strictly after 2940?",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        q_msg_id = q_res["message"]["message_id"]
        r_res = await bot_mail_service.reply_mail(
            message_id=q_msg_id,
            from_bot_id="manager-beta",
            body="Yes, 2950 runs right after 2940 and reuses work_item_links.",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        # Set deterministic 2500ms gap between question and first reply (keep first reply earliest).
        await pool.execute(
            """
            UPDATE bot_mail_messages
            SET created_at = (SELECT created_at FROM bot_mail_messages WHERE message_id = $2) - interval '2500 milliseconds'
            WHERE message_id = $1
            """,
            q_msg_id,
            r_res["message"]["message_id"],
        )

        # Polite ack reply (suppressed, does not increment hop).
        await bot_mail_service.reply_mail(
            message_id=r_res["message"]["message_id"],
            from_bot_id="manager-alpha",
            body="收到，谢谢",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )

        # Next substantive reply exceeds max_hops=2 -> trips circuit_broken.
        cb_res = await bot_mail_service.reply_mail(
            message_id=r_res["message"]["message_id"],
            from_bot_id="manager-alpha",
            body="Wait, could you also check the rollback DDL?",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        assert cb_res["thread"]["status"] == "circuit_broken"

        # 2. Two handoff threads: 1 accepted, 1 still open -> handoff_completion_rate == 0.5.
        wi, _ = await db_work_items.create_item(title="Rollout item", manager_id="manager-alpha", pool=pool)
        h1 = await bot_mail_service.send_mail(
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            kind="handoff",
            subject="Handoff rollout",
            body="Take over the staging rollout checklist.",
            work_item_id=wi["item_id"],
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        await bot_mail_service.reply_mail(
            message_id=h1["message"]["message_id"],
            from_bot_id="manager-beta",
            body="Ownership accepted and rollout queued.",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        await bot_mail_service.send_mail(
            from_bot_id="manager-alpha",
            to_bot_id="manager-gamma",
            kind="handoff",
            subject="Pending handoff",
            body="Please take over docs sync.",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )

        # Force 1 mail outbox row to dead_letter to verify dead_letter alerting metric.
        await pool.execute(
            """
            UPDATE bot_mail_wake_outbox
            SET status = 'dead_letter', attempts = 5, last_error = 'simulated dead letter'
            WHERE outbox_id = (SELECT min(outbox_id) FROM bot_mail_wake_outbox)
            """
        )

        # 3. Multi-Bot Group Room: bounded fanout (3 mentioned, max=2 -> 2 dispatched + fanout_capped),
        # polite ack suppression, and unmentioned bot post.
        room_res = await bot_rooms_service.create_room(
            name="Release War Room",
            member_bot_ids=["manager-alpha", "manager-beta", "manager-gamma", "manager-delta"],
            coordinator_bot_id="manager-alpha",
            max_wakes_per_message=2,
            max_auto_rounds=4,
            pool=pool,
        )
        room_id = room_res["room"]["room_id"]
        await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-alpha",
            body="@manager-beta @manager-gamma @manager-delta please review the final checklist.",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-beta",
            body="@manager-alpha ack, lgtm",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-gamma",
            body="Updated the notes with zero mentions.",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )

        now = datetime.now(timezone.utc) + timedelta(seconds=10)
        summary = await db_collab_metrics.bot_collab_overview(days=7, now=now, pool=pool)

        # Mail volume: 1 question + 2 handoff + 4 replies = 7 total.
        assert summary["mail_sent_total"] == {
            "question": 1,
            "handoff": 2,
            "reply": 4,
            "total": 7,
        }
        assert summary["mail_median_reply_latency_ms"] == 2500
        assert summary["handoff_completion_rate"] == {
            "accepted": 1,
            "total": 2,
            "rate": 0.5,
            "sample_size": 2,
            "low_sample": True,
        }
        # 1 mail polite_ack_echo + 1 room polite_ack_echo = 2
        assert summary["anti_echo_suppressed_total"] == 2
        assert summary["circuit_broken_threads_total"] == 1
        assert summary["room_messages_total"] == 3
        assert summary["room_wakes_dispatched_total"] == 2
        assert summary["room_wakes_suppressed_total"] == {
            "polite_ack_echo": 1,
            "fanout_capped": 1,
            "auto_round_limit": 0,
            "no_explicit_mention": 1,
            "observer_or_muted": 0,
            "total": 3,
        }
        assert summary["outbox_dead_letter_total"] == 1

        # Verify unified intelligence_loop exposes identical bot_collab block.
        il = await il_metrics.compute_intelligence_loop(days=7, now=now, pool=pool)
        assert il["bot_collab"] == summary

        # Verify bot_id filter isolates metrics to manager-gamma (1 handoff thread, 0 questions).
        gamma_bc = await db_collab_metrics.bot_collab_overview(days=7, bot_id="manager-gamma", now=now, pool=pool)
        assert gamma_bc["mail_sent_total"]["handoff"] == 1
        assert gamma_bc["mail_sent_total"]["question"] == 0
        assert gamma_bc["mail_median_reply_latency_ms"] is None

    run_db(check, monkeypatch)
