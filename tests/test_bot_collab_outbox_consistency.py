"""Unit and PostgreSQL concurrency tests for Bot Mail/Room outbox, guards, locking, and metrics."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from looper.agents import bot_collab_guards as guards
from looper.agents import bot_mail as bot_mail_service
from looper.agents import bot_rooms as bot_rooms_service
from looper.agents import room as task_room
from looper.agents import serve as serve_mod
from looper.agents.ops import ErrorCode, PublicOpError
from looper.db import bot_mail as db_bot_mail
from looper.db import bot_rooms as db_bot_rooms
from looper.db import managers as db_managers
from looper.db import system_settings as db_settings
from looper.db.collaboration_metrics import _aggregate_cards, _build_task_card
from tests.db_support import DSN, run_db


# ---------------------------------------------------------------------------
# Zero-DB unit tests: guards, mentions, rate limiter, collaboration metrics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "收到，测试失败",
        "@bob 谢谢，别合并",
        "OK, FAILED",
        "感谢，仍有分歧",
        "收到，先别发",
        "thanks, stop",
        "ack, NO",
    ],
)
def test_polite_ack_does_not_suppress_short_failures_or_stop_directives(body: str) -> None:
    assert guards.is_polite_ack_echo(body) is False


@pytest.mark.parametrize(
    "body",
    [
        "收到",
        "收到，谢谢！",
        "@小林 收到，谢谢！",
        "@bob 谢谢",
        "OK, thanks!",
        "ack, lgtm",
    ],
)
def test_polite_ack_still_detects_pure_acknowledgements(body: str) -> None:
    assert guards.is_polite_ack_echo(body) is True


def test_cjk_member_mentions_match_without_silent_coordinator_fallback() -> None:
    members = [
        {
            "bot_id": "lead",
            "name": "协调者",
            "role": "coordinator",
            "muted": False,
            "enabled": True,
            "_aliases": ["coord"],
        },
        {
            "bot_id": "lin",
            "name": "小林",
            "role": "member",
            "muted": False,
            "enabled": True,
            "_aliases": ["xiao-lin"],
        },
        {
            "bot_id": "lin-helper",
            "name": "小林助手",
            "role": "member",
            "muted": False,
            "enabled": True,
            "_aliases": [],
        },
    ]

    op_plan = bot_rooms_service.compute_room_wake_plan(
        body="@小林 请检查这个边界条件",
        sender_kind="operator",
        sender_id="operator",
        members=members,
    )
    assert op_plan.mentions == ["lin"]
    assert op_plan.woken_bots == ["lin"]

    bot_plan = bot_rooms_service.compute_room_wake_plan(
        body="@小林请检查一下",
        sender_kind="bot",
        sender_id="lead",
        members=members,
    )
    assert bot_plan.mentions == ["lin"]
    assert bot_plan.woken_bots == ["lin"]

    # Longest match picks "小林助手" instead of prefix "小林".
    longest_plan = bot_rooms_service.compute_room_wake_plan(
        body="@小林助手 请核对日志",
        sender_kind="operator",
        sender_id="operator",
        members=members,
    )
    assert longest_plan.mentions == ["lin-helper"]
    assert longest_plan.woken_bots == ["lin-helper"]

    # Unknown @mention from operator must NOT silently reroute to coordinator.
    unknown_plan = bot_rooms_service.compute_room_wake_plan(
        body="@不存在成员 请检查",
        sender_kind="operator",
        sender_id="operator",
        members=members,
    )
    assert unknown_plan.mentions == []
    assert unknown_plan.woken_bots == []
    assert unknown_plan.wake_suppressed_reason == bot_rooms_service.WAKE_SUPPRESSED_NO_MENTION

    # Ambiguous display name shared by two bots must NOT silently pick one or reroute to coordinator.
    ambiguous_members = [
        *members,
        {
            "bot_id": "dup-a",
            "name": "同名成员",
            "role": "member",
            "muted": False,
            "enabled": True,
            "_aliases": [],
        },
        {
            "bot_id": "dup-b",
            "name": "同名成员",
            "role": "member",
            "muted": False,
            "enabled": True,
            "_aliases": [],
        },
    ]
    amb_plan = bot_rooms_service.compute_room_wake_plan(
        body="@同名成员 请确认",
        sender_kind="operator",
        sender_id="operator",
        members=ambiguous_members,
    )
    assert amb_plan.mentions == []
    assert amb_plan.woken_bots == []


def test_unclosed_fenced_code_blocks_do_not_extract_mentions() -> None:
    unclosed_backticks = "Example snippet:\n```markdown\n@alpha please check\n@beta too"
    assert guards.extract_mentions(unclosed_backticks) == []
    assert task_room.extract_mentions(unclosed_backticks) == []

    unclosed_tildes = "Before @alpha\n~~~\n@beta inside unclosed tilde fence"
    assert guards.extract_mentions(unclosed_tildes) == ["alpha"]
    assert task_room.extract_mentions(unclosed_tildes) == ["alpha"]

    closed_with_after = "```python\n@beta\n```\nNow wake @alpha and ignore user@gamma.dev and `@delta`"
    assert guards.extract_mentions(closed_with_after) == ["alpha"]
    assert task_room.extract_mentions(closed_with_after) == ["alpha"]

    members = [
        {"bot_id": "alpha", "name": "Alpha", "role": "member", "muted": False, "enabled": True},
        {"bot_id": "beta", "name": "Beta", "role": "member", "muted": False, "enabled": True},
    ]
    plan = bot_rooms_service.compute_room_wake_plan(
        body=unclosed_backticks,
        sender_kind="bot",
        sender_id="beta",
        members=members,
    )
    assert plan.woken_bots == []


def test_rate_limiter_capacity_saturation_preserves_active_buckets() -> None:
    now = [100.0]
    limiter = guards.BotCollabRateLimiter(
        max_per_window=1,
        window_seconds=60.0,
        max_keys=16,
        clock=lambda: now[0],
    )
    assert limiter.check_and_record("k0") == (True, 0)
    assert limiter.check_and_record("k0") == (False, 60)

    # Fill remaining capacity and push beyond max_keys without advancing clock.
    for i in range(1, 30):
        limiter.check_and_record(f"k{i}")

    # Original active key must still be rate-limited (never evicted).
    allowed, retry_after = limiter.check_and_record("k0")
    assert allowed is False
    assert retry_after == 60
    assert limiter.overflow_events > 0

    # Overflow bucket itself enforces the rate limit while saturated.
    overflow_allowed, overflow_retry = limiter.check_and_record("brand-new-overflow-key")
    assert overflow_allowed is False
    assert overflow_retry == 60

    # Once the window expires, stale buckets are reclaimed and keys succeed again.
    now[0] += 60.0
    assert limiter.check_and_record("k0") == (True, 0)
    assert limiter.check_and_record("brand-new-after-expiry") == (True, 0)


def _sample_task_row() -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "id": "task-metrics-1",
        "project_id": "proj-1",
        "coordinator_mode": "employee",
        "status": "completed",
        "created_at": now - timedelta(seconds=60),
        "completed_at": now,
        "updated_at": now,
        "human_interventions": 0,
        "first_worker_started_at": now - timedelta(seconds=55),
    }


def _room_row(
    mid: int,
    *,
    sender_seat: str,
    sender_kind: str = "work",
    kind: str = "question",
    thread_id: int = 1,
    reply_to: int | None = None,
    round_no: int = 1,
    resolved_by: str | None = None,
    delivery_state: str = "woken",
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "id": mid,
        "task_id": "task-metrics-1",
        "sender_seat": sender_seat,
        "sender_kind": sender_kind,
        "kind": kind,
        "thread_id": thread_id,
        "reply_to": reply_to,
        "answers_ids": None,
        "round_no": round_no,
        "delivery_state": delivery_state,
        "resolved_by": resolved_by,
        "reason": reason,
        "first_action_at": None,
        "created_at": datetime.now(timezone.utc),
    }


def test_collaboration_metrics_circuit_break_episodes_and_notice_exclusion() -> None:
    now = datetime.now(timezone.utc)
    rows = [
        # Triggering peer post (circuit_broken)
        _room_row(1, sender_seat="lane_a", kind="question", thread_id=1, delivery_state="circuit_broken"),
        # Single Looper circuit-break system notice (must NOT be counted as a second break or dilute ignored rate)
        _room_row(
            2,
            sender_seat="looper",
            sender_kind="looper",
            kind="notice",
            thread_id=1,
            reply_to=1,
            delivery_state="circuit_broken",
            reason="ping_pong_circuit_break",
        ),
        # Continued blocked peer reply in the same episode
        _room_row(3, sender_seat="lane_b", kind="info", thread_id=1, reply_to=1, delivery_state="circuit_broken"),
        # One ignored mention on a separate thread
        _room_row(4, sender_seat="lane_a", kind="question", thread_id=4, delivery_state="ignored"),
    ]
    card = _build_task_card(_sample_task_row(), [], None, rows, active_wall_clock_ms=1000, now=now)
    autonomy = card["collaboration_autonomy"]
    assert autonomy["circuit_break_count"] == 1
    assert autonomy["attempted_mention_count"] == 3
    assert autonomy["ignored_mention_count"] == 1
    assert autonomy["ignored_mention_rate"] == pytest.approx(round(1 / 3, 4))

    # After a planner reset, a second break episode in the same thread increments to 2.
    rows_second_episode = [
        *rows,
        _room_row(5, sender_seat="planner", sender_kind="planner", kind="answer", thread_id=1, reply_to=1, delivery_state="steered", resolved_by="coordinator"),
        _room_row(6, sender_seat="lane_a", kind="question", thread_id=1, reply_to=5, delivery_state="circuit_broken"),
    ]
    card2 = _build_task_card(_sample_task_row(), [], None, rows_second_episode, active_wall_clock_ms=1000, now=now)
    assert card2["collaboration_autonomy"]["circuit_break_count"] == 2


def test_collaboration_metrics_reopened_thread_uses_latest_resolution_authority() -> None:
    now = datetime.now(timezone.utc)
    # Round 1 resolved by peer, reopened in round 2 and resolved by coordinator -> NOT peer-resolved.
    escalated_rows = [
        _room_row(1, sender_seat="lane_a", kind="question", thread_id=1, round_no=1, resolved_by="peer"),
        _room_row(2, sender_seat="lane_b", kind="answer", thread_id=1, reply_to=1, round_no=2, resolved_by="peer"),
        _room_row(3, sender_seat="lane_a", kind="question", thread_id=1, reply_to=2, round_no=3, resolved_by="coordinator"),
        _room_row(4, sender_seat="planner", sender_kind="planner", kind="answer", thread_id=1, reply_to=3, round_no=3, resolved_by="coordinator"),
    ]
    card_escalated = _build_task_card(_sample_task_row(), [], None, escalated_rows, active_wall_clock_ms=1000, now=now)
    assert card_escalated["collaboration_autonomy"]["peer_thread_count"] == 1
    assert card_escalated["collaboration_autonomy"]["peer_resolved_threads"] == 0
    assert card_escalated["collaboration_autonomy"]["peer_resolution_rate"] == pytest.approx(0.0)

    # Reverse order: Round 1 resolved by coordinator, reopened in round 2 and settled by peer -> peer-resolved.
    reverse_rows = [
        _room_row(10, sender_seat="lane_a", kind="question", thread_id=10, round_no=1, resolved_by="coordinator"),
        _room_row(11, sender_seat="planner", sender_kind="planner", kind="answer", thread_id=10, reply_to=10, round_no=1, resolved_by="coordinator"),
        _room_row(12, sender_seat="lane_a", kind="question", thread_id=10, reply_to=11, round_no=2, resolved_by="peer"),
        _room_row(13, sender_seat="lane_b", kind="answer", thread_id=10, reply_to=12, round_no=3, resolved_by="peer"),
    ]
    card_reverse = _build_task_card(_sample_task_row(), [], None, reverse_rows, active_wall_clock_ms=1000, now=now)
    assert card_reverse["collaboration_autonomy"]["peer_thread_count"] == 1
    assert card_reverse["collaboration_autonomy"]["peer_resolved_threads"] == 1
    assert card_reverse["collaboration_autonomy"]["peer_resolution_rate"] == pytest.approx(1.0)
    agg = _aggregate_cards([card_escalated, card_reverse])
    assert agg["peer_resolution_rate"] == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# PostgreSQL concurrency & outbox integration tests
# ---------------------------------------------------------------------------


class _YieldingBus:
    """Fake bus that yields control during publish to expose concurrent outbox races."""

    def __init__(self, *, fail_times: int = 0) -> None:
        self.published: list[Any] = []
        self._fail_remaining = fail_times

    async def publish(self, envelope: Any) -> None:
        await asyncio.sleep(0.03)
        if self._fail_remaining > 0:
            self._fail_remaining -= 1
            raise RuntimeError("transient bus failure")
        self.published.append(envelope)


async def _seed_collab_bots(pool: Any) -> None:
    async with pool.acquire() as conn:
        for bot_id, name, alias in (
            ("manager-coord", "协调者", "coord"),
            ("manager-alpha", "小林", "alpha"),
            ("manager-beta", "小李", "beta"),
            ("manager-gamma", "小王", "gamma"),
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
                    "routing_aliases": [alias],
                    "routing_hint": f"Handles {alias}",
                },
                conn=conn,
            )
    await db_settings.put_settings({"managers.archived_ids": "[]"}, pool=pool)
    await bot_mail_service.set_settings(enabled_value=True, max_hops=3, pool=pool)
    await bot_rooms_service.set_settings(
        enabled_value=True,
        default_max_wakes_per_message=2,
        default_max_auto_rounds=2,
        pool=pool,
    )


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_concurrent_outbox_dispatch_and_late_failure_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_collab_bots(pool)
        limiter = guards.BotCollabRateLimiter(max_per_window=200)

        # Enqueue one mail wake and one room wake without dispatching yet.
        mail_res = await bot_mail_service.send_mail(
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            kind="question",
            subject="Concurrent outbox check",
            body="Need your review",
            bus=None,
            rate_limiter=limiter,
            pool=pool,
        )
        room_created = await bot_rooms_service.create_room(
            name="Concurrent Outbox Room",
            member_bot_ids=["manager-coord", "manager-alpha", "manager-beta"],
            coordinator_bot_id="manager-coord",
            pool=pool,
        )
        room_res = await bot_rooms_service.post_message(
            room_id=room_created["room"]["room_id"],
            sender_kind="bot",
            sender_id="manager-alpha",
            body="@beta please verify",
            bus=None,
            rate_limiter=limiter,
            pool=pool,
        )

        # Run two concurrent dispatchers for each outbox; each row must publish exactly once.
        mail_bus = _YieldingBus()
        d1 = bot_mail_service.BotMailWakeDispatcher(bus=mail_bus)
        d2 = bot_mail_service.BotMailWakeDispatcher(bus=mail_bus)
        r_m1, r_m2 = await asyncio.gather(d1.dispatch_pending(pool=pool), d2.dispatch_pending(pool=pool))
        assert r_m1["dispatched"] + r_m2["dispatched"] == 1
        assert len(mail_bus.published) == 1
        assert mail_bus.published[0].message_id == f"botmail-wake-{mail_res['message']['message_id']}"

        room_bus = _YieldingBus()
        rd1 = bot_rooms_service.BotRoomWakeDispatcher(bus=room_bus)
        rd2 = bot_rooms_service.BotRoomWakeDispatcher(bus=room_bus)
        r_r1, r_r2 = await asyncio.gather(rd1.dispatch_pending(pool=pool), rd2.dispatch_pending(pool=pool))
        assert r_r1["dispatched"] + r_r2["dispatched"] == 1
        assert len(room_bus.published) == 1
        assert (
            room_bus.published[0].message_id
            == f"botroom-wake-{room_res['message']['message_id']}-manager-beta"
        )

        # A late failure call against an already-dispatched row must NOT revert it to pending or dead_letter.
        async with pool.acquire() as conn:
            mail_outbox_id = await conn.fetchval(
                "SELECT outbox_id FROM bot_mail_wake_outbox WHERE message_id = $1",
                mail_res["message"]["message_id"],
            )
            room_outbox_id = await conn.fetchval(
                "SELECT outbox_id FROM bot_group_room_wake_outbox WHERE message_id = $1",
                room_res["message"]["message_id"],
            )
        assert await db_bot_mail.record_outbox_failure(mail_outbox_id, "late error", max_attempts=1, pool=pool) == "dispatched"
        assert await db_bot_rooms.record_outbox_failure(room_outbox_id, "late error", max_attempts=1, pool=pool) == "dispatched"

    run_db(test, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_startup_reconciler_drains_over_100_pending_outbox_rows_without_new_traffic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def test(pool: Any) -> None:
        await _seed_collab_bots(pool)
        limiter = guards.BotCollabRateLimiter(max_per_window=500)
        created = await bot_rooms_service.create_room(
            name="Backlog Room",
            member_bot_ids=["manager-coord", "manager-alpha", "manager-beta"],
            coordinator_bot_id="manager-coord",
            max_auto_rounds=20,
            pool=pool,
        )
        room_id = created["room"]["room_id"]

        # Seed 105 mail outbox rows and 105 room outbox rows without live bus dispatch.
        for i in range(105):
            await bot_mail_service.send_mail(
                from_bot_id="manager-alpha",
                to_bot_id="manager-beta",
                kind="question",
                subject=f"Backlog mail {i}",
                body=f"Pending item {i}",
                bus=None,
                rate_limiter=limiter,
                pool=pool,
            )
            await bot_rooms_service.post_message(
                room_id=room_id,
                sender_kind="operator",
                sender_id="operator",
                body=f"@alpha backlog room message {i}",
                bus=None,
                rate_limiter=limiter,
                pool=pool,
            )

        bus = _YieldingBus()
        reconciler = serve_mod._BotCollabOutboxReconciler(bus=bus, interval_seconds=60.0, retry_backoff_seconds=0.0)
        summary = await reconciler.reconcile_once(pool=pool)
        assert summary["mail"] == {"dispatched": 105, "failed": 0, "dead_letter": 0}
        assert summary["rooms"] == {"dispatched": 105, "failed": 0, "dead_letter": 0}
        assert len(bus.published) == 210
        assert await db_bot_mail.list_pending_outbox(pool=pool) == []
        assert await db_bot_rooms.list_pending_outbox(pool=pool) == []

    run_db(test, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_concurrent_idempotency_collision_returns_winner_without_aborted_tx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def test(pool: Any) -> None:
        await _seed_collab_bots(pool)
        created = await bot_rooms_service.create_room(
            name="Idem Room",
            member_bot_ids=["manager-alpha", "manager-beta"],
            pool=pool,
        )
        room_id = created["room"]["room_id"]

        # Concurrent first writes with the same idempotency_key on Bot Mail.
        mail_results = await asyncio.gather(
            *[
                db_bot_mail.create_thread_with_message(
                    subject="Idem subject",
                    kind="question",
                    from_bot_id="manager-alpha",
                    to_bot_id="manager-beta",
                    current_owner_bot_id="manager-alpha",
                    body="Same payload",
                    idempotency_key="concurrent-mail-idem-1",
                    pool=pool,
                )
                for _ in range(6)
            ]
        )
        thread_ids = {r[0]["thread_id"] for r in mail_results}
        msg_ids = {r[1]["message_id"] for r in mail_results}
        dedup_flags = [r[3] for r in mail_results]
        assert len(thread_ids) == 1
        assert len(msg_ids) == 1
        assert dedup_flags.count(False) == 1
        assert dedup_flags.count(True) == 5

        # Ensure no orphaned empty threads were committed on unique conflict.
        async with pool.acquire() as conn:
            total_threads = await conn.fetchval("SELECT count(*) FROM bot_mail_threads")
        assert total_threads == 1

        # Concurrent first writes with the same idempotency_key on Bot Rooms.
        room_results = await asyncio.gather(
            *[
                db_bot_rooms.append_message_with_wakes(
                    room_id=room_id,
                    sender_kind="bot",
                    sender_id="manager-alpha",
                    body="@beta same message",
                    mentions=["manager-beta"],
                    woken_bots=["manager-beta"],
                    suppressed_bots=[],
                    wake_suppressed_reason=None,
                    idempotency_key="concurrent-room-idem-1",
                    round_no=1,
                    new_auto_round_count=1,
                    pool=pool,
                )
                for _ in range(6)
            ]
        )
        room_msg_ids = {r[1]["message_id"] for r in room_results}
        room_dedups = [r[4] for r in room_results]
        assert len(room_msg_ids) == 1
        assert room_dedups.count(False) == 1
        assert room_dedups.count(True) == 5

    run_db(test, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_mail_concurrent_last_hop_and_close_race(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_collab_bots(pool)
        await bot_mail_service.set_settings(enabled_value=True, max_hops=3, pool=pool)
        bus = _YieldingBus()
        limiter = guards.BotCollabRateLimiter(max_per_window=100)

        sent = await bot_mail_service.send_mail(
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            kind="question",
            subject="Hop race",
            body="Hop 1 question?",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        # Advance to hop 2 (one hop remaining before max_hops=3).
        hop2 = await bot_mail_service.reply_mail(
            message_id=sent["message"]["message_id"],
            from_bot_id="manager-beta",
            body="Hop 2 answer?",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        assert hop2["thread"]["hop_count"] == 2

        # Fire two concurrent replies with distinct idempotency keys on the final allowed hop.
        res_a, res_b = await asyncio.gather(
            bot_mail_service.reply_mail(
                message_id=hop2["message"]["message_id"],
                from_bot_id="manager-alpha",
                body="Concurrent hop 3 reply A?",
                idempotency_key="race-hop3-a",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            ),
            bot_mail_service.reply_mail(
                message_id=hop2["message"]["message_id"],
                from_bot_id="manager-alpha",
                body="Concurrent hop 3 reply B?",
                idempotency_key="race-hop3-b",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            ),
        )
        woken = [r for r in (res_a, res_b) if r["message"]["wakes_target"]]
        broken = [r for r in (res_a, res_b) if r["thread"]["status"] == "circuit_broken"]
        assert len(woken) == 1
        assert len(broken) == 1
        assert broken[0]["message"]["wake_suppressed_reason"] == guards.WAKE_SUPPRESSED_HOP_LIMIT

        # Concurrent close vs reply must never overwrite 'closed' back to 'answered'.
        sent2 = await bot_mail_service.send_mail(
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            kind="question",
            subject="Close race",
            body="Open thread",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        await bot_mail_service.close_thread(sent2["thread"]["thread_id"], reason="done", pool=pool)
        with pytest.raises(PublicOpError) as exc_closed:
            await bot_mail_service.reply_mail(
                message_id=sent2["message"]["message_id"],
                from_bot_id="manager-beta",
                body="Late reply after close",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            )
        assert exc_closed.value.code is ErrorCode.CONFLICT
        assert (exc_closed.value.details or {}).get("reason") == "thread_closed"
        bundle = await db_bot_mail.get_thread(sent2["thread"]["thread_id"], include_messages=False, pool=pool)
        assert bundle["thread"]["status"] == "closed"

    run_db(test, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_room_concurrent_auto_round_limit_operator_reset_member_lock_order_and_cursor_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def test(pool: Any) -> None:
        await _seed_collab_bots(pool)
        bus = _YieldingBus()
        limiter = guards.BotCollabRateLimiter(max_per_window=200)

        created = await bot_rooms_service.create_room(
            name="Concurrency Room",
            member_bot_ids=["manager-coord", "manager-alpha", "manager-beta", "manager-gamma"],
            coordinator_bot_id="manager-coord",
            max_auto_rounds=2,
            pool=pool,
        )
        room_id = created["room"]["room_id"]

        # Advance to auto_round_count=1 (one automatic round remaining before limit=2).
        r1 = await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-alpha",
            body="@beta round 1?",
            bus=bus,
            rate_limiter=limiter,
            pool=pool,
        )
        assert r1["room"]["auto_round_count"] == 1

        # Two concurrent bot posts compete for the final automatic round.
        c1, c2 = await asyncio.gather(
            bot_rooms_service.post_message(
                room_id=room_id,
                sender_kind="bot",
                sender_id="manager-beta",
                body="@alpha final round attempt 1?",
                idempotency_key="room-race-1",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            ),
            bot_rooms_service.post_message(
                room_id=room_id,
                sender_kind="bot",
                sender_id="manager-gamma",
                body="@alpha final round attempt 2?",
                idempotency_key="room-race-2",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            ),
        )
        woken_results = [r for r in (c1, c2) if r["woken_bots"]]
        blocked_results = [r for r in (c1, c2) if r["message"]["wake_suppressed_reason"] == "auto_round_limit"]
        assert len(woken_results) == 1
        assert len(blocked_results) == 1
        blocked = blocked_results[0]
        assert blocked["system_message"] is not None

        # Verify cursor & chronological order: the system convergence message MUST sort strictly after its trigger message.
        history = await db_bot_rooms.get_room(room_id, include_members=False, include_messages=True, limit=50, pool=pool)
        ids = [m["message_id"] for m in history["messages"]]
        trigger_idx = ids.index(blocked["message"]["message_id"])
        sys_idx = ids.index(blocked["system_message"]["message_id"])
        assert sys_idx > trigger_idx

        # Incremental cursor after trigger message returns the system message.
        inc = await db_bot_rooms.get_room(
            room_id,
            include_members=False,
            include_messages=True,
            after_message_id=blocked["message"]["message_id"],
            limit=50,
            pool=pool,
        )
        assert blocked["system_message"]["message_id"] in [m["message_id"] for m in inc["messages"]]

        # Interleave operator reset with bot post: final auto_round_count must reflect actual commit order (0 or 1, never stale 2).
        await asyncio.gather(
            bot_rooms_service.post_message(
                room_id=room_id,
                sender_kind="operator",
                sender_id="operator",
                body="Operator reset counter",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            ),
            bot_rooms_service.post_message(
                room_id=room_id,
                sender_kind="bot",
                sender_id="manager-alpha",
                body="@beta follow-up after reset?",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            ),
        )
        room_after = await db_bot_rooms.get_room(room_id, include_members=False, include_messages=False, pool=pool)
        assert room_after["room"]["auto_round_count"] in (0, 1)

        # Concurrent member updates in opposite input orders must not deadlock.
        await asyncio.gather(
            bot_rooms_service.update_room_members(
                room_id=room_id,
                muted={"manager-alpha": True, "manager-beta": False},
                pool=pool,
            ),
            bot_rooms_service.update_room_members(
                room_id=room_id,
                muted={"manager-beta": True, "manager-alpha": False},
                pool=pool,
            ),
        )

        # Archiving concurrently with posting/member updates must uphold the archived invariant.
        await bot_rooms_service.archive_room(room_id, pool=pool)
        with pytest.raises(PublicOpError) as exc_post:
            await bot_rooms_service.post_message(
                room_id=room_id,
                sender_kind="operator",
                sender_id="operator",
                body="Should fail after archive",
                bus=bus,
                rate_limiter=limiter,
                pool=pool,
            )
        assert exc_post.value.code is ErrorCode.CONFLICT
        assert (exc_post.value.details or {}).get("reason") == "room_archived"

    run_db(test, monkeypatch)
