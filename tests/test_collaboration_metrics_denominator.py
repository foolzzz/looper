"""Unit tests for peer_resolution_rate denominator and peer_broadcast_count."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from looper.db.collaboration_metrics import _aggregate_cards, _build_task_card


def _task_row(task_id: str = "task-1") -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "id": task_id,
        "project_id": "proj-1",
        "coordinator_mode": "employee",
        "status": "completed",
        "created_at": now - timedelta(seconds=60),
        "completed_at": now,
        "updated_at": now,
        "human_interventions": 0,
        "first_worker_started_at": now - timedelta(seconds=55),
    }


def _msg(
    mid: int,
    *,
    sender_seat: str,
    sender_kind: str = "work",
    kind: str = "info",
    thread_id: int | None = None,
    reply_to: int | None = None,
    round_no: int = 1,
    resolved_by: str | None = None,
    delivery_state: str = "woken",
    reason: str | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {
        "id": mid,
        "task_id": "task-1",
        "sender_seat": sender_seat,
        "sender_kind": sender_kind,
        "kind": kind,
        "thread_id": thread_id or mid,
        "reply_to": reply_to,
        "answers_ids": None,
        "round_no": round_no,
        "delivery_state": delivery_state,
        "resolved_by": resolved_by,
        "reason": reason,
        "first_action_at": None,
        "created_at": now,
    }


def test_one_way_broadcasts_do_not_pollute_peer_resolution_rate() -> None:
    now = datetime.now(timezone.utc)
    room_rows = [
        # 5 one-way announce/info broadcasts (single peer, no question/escalation)
        _msg(1, sender_seat="lane_a", kind="announce"),
        _msg(2, sender_seat="lane_b", kind="announce"),
        _msg(3, sender_seat="lane_a", kind="info"),
        _msg(4, sender_seat="lane_b", kind="info"),
        _msg(5, sender_seat="lane_c", kind="announce"),
        # 1 interactive question/answer thread resolved by peer
        _msg(10, sender_seat="lane_a", kind="question", thread_id=10, round_no=1),
        _msg(11, sender_seat="lane_b", kind="answer", thread_id=10, reply_to=10, round_no=2, resolved_by="peer"),
    ]

    card = _build_task_card(_task_row(), [], None, room_rows, active_wall_clock_ms=1000, now=now)
    autonomy = card["collaboration_autonomy"]
    assert autonomy["peer_broadcast_count"] == 5
    assert autonomy["peer_thread_count"] == 1
    assert autonomy["peer_resolved_threads"] == 1
    assert autonomy["peer_resolution_rate"] == pytest.approx(1.0)

    agg = _aggregate_cards([card])
    assert agg["peer_broadcast_count"] == 5
    assert agg["peer_thread_count"] == 1
    assert agg["peer_resolution_rate"] == pytest.approx(1.0)


def test_unanswered_question_still_lowers_peer_resolution_rate() -> None:
    now = datetime.now(timezone.utc)
    room_rows = [
        # One-way broadcast (excluded from denominator)
        _msg(1, sender_seat="lane_a", kind="announce"),
        # Resolved interactive thread
        _msg(10, sender_seat="lane_a", kind="question", thread_id=10, round_no=1),
        _msg(11, sender_seat="lane_b", kind="answer", thread_id=10, reply_to=10, round_no=2, resolved_by="peer"),
        # Genuinely unanswered single-peer question (MUST remain in denominator)
        _msg(20, sender_seat="lane_a", kind="question", thread_id=20, round_no=1),
    ]

    card = _build_task_card(_task_row(), [], None, room_rows, active_wall_clock_ms=1000, now=now)
    autonomy = card["collaboration_autonomy"]
    assert autonomy["peer_broadcast_count"] == 1
    assert autonomy["peer_thread_count"] == 2
    assert autonomy["peer_resolved_threads"] == 1
    assert autonomy["peer_resolution_rate"] == pytest.approx(0.5)


def test_only_broadcasts_yields_none_resolution_rate_and_tracks_broadcast_count() -> None:
    now = datetime.now(timezone.utc)
    room_rows = [
        _msg(1, sender_seat="lane_a", kind="announce"),
        _msg(2, sender_seat="lane_b", kind="info"),
    ]

    card = _build_task_card(_task_row(), [], None, room_rows, active_wall_clock_ms=1000, now=now)
    autonomy = card["collaboration_autonomy"]
    assert autonomy["peer_broadcast_count"] == 2
    assert autonomy["peer_thread_count"] == 0
    assert autonomy["peer_resolution_rate"] is None

    agg = _aggregate_cards([card])
    assert agg["peer_broadcast_count"] == 2
    assert agg["peer_thread_count"] == 0
    assert agg["peer_resolution_rate"] is None


def test_suppressed_mentions_are_not_counted_as_ignored_or_alerts() -> None:
    now = datetime.now(timezone.utc)
    room_rows = [
        _msg(1, sender_seat="lane_a", kind="question", delivery_state="woken"),
        _msg(2, sender_seat="lane_b", kind="answer", thread_id=1, reply_to=1, round_no=2, delivery_state="steered", resolved_by="peer"),
        _msg(3, sender_seat="lane_a", kind="info", thread_id=1, reply_to=2, round_no=3, delivery_state="suppressed", resolved_by="peer"),
        _msg(4, sender_seat="lane_b", kind="announce", delivery_state="suppressed"),
    ]

    card = _build_task_card(_task_row(), [], None, room_rows, active_wall_clock_ms=1000, now=now)
    autonomy = card["collaboration_autonomy"]
    assert autonomy["attempted_mention_count"] == 2
    assert autonomy["ignored_mention_count"] == 0
    assert autonomy["ignored_mention_rate"] == pytest.approx(0.0)
    assert autonomy["suppressed_mention_count"] == 2
    assert card["quality"]["has_alerts"] is False

    agg = _aggregate_cards([card])
    assert agg["attempted_mention_count"] == 2
    assert agg["ignored_mention_count"] == 0
    assert agg["ignored_mention_rate"] == pytest.approx(0.0)
    assert agg["suppressed_mention_count"] == 2

    # Genuine delivery failure ("ignored") still triggers alert and counts in ignored_mention_rate.
    room_rows_with_failure = [*room_rows, _msg(5, sender_seat="lane_a", kind="question", delivery_state="ignored")]
    card_alert = _build_task_card(_task_row(), [], None, room_rows_with_failure, active_wall_clock_ms=1000, now=now)
    assert card_alert["collaboration_autonomy"]["attempted_mention_count"] == 3
    assert card_alert["collaboration_autonomy"]["ignored_mention_count"] == 1
    assert card_alert["collaboration_autonomy"]["suppressed_mention_count"] == 2
    assert card_alert["collaboration_autonomy"]["ignored_mention_rate"] == pytest.approx(round(1 / 3, 4))
    assert card_alert["quality"]["has_alerts"] is True

