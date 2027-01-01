"""Unit tests for SSE Last-Event-ID replay, TTL expiration, epoch mismatch, and chat reply resume."""

from __future__ import annotations

import asyncio

from looper.agents import worktree_diff as wt_diff
from looper.agents.broadcast import Broadcaster
from looper.agents.v1_domains.operator_chat_streams import ReplyEventReplayStore


def test_broadcaster_replay_hit_eviction_epoch_and_ttl() -> None:
    now = [1000.0]
    b = Broadcaster(ring_size=3, ttl_seconds=300.0, epoch="ep1", clock=lambda: now[0])

    id1 = b.publish_topic("worktree_diff.updated", {"seq_n": 1})
    now[0] += 10.0
    id2 = b.publish_topic("worktree_diff.updated", {"seq_n": 2})
    now[0] += 10.0
    id3 = b.publish_topic("worktree_diff.updated", {"seq_n": 3})

    # Normal replay hit: strictly after id1 returns id2 and id3 in order.
    missed, needs_resync, reason = b.replay_since_with_reason(id1)
    assert needs_resync is False
    assert reason is None
    assert [eid for eid, _, _ in missed] == [id2, id3]

    # Epoch mismatch (server restart) triggers resync_required.
    missed, needs_resync, reason = b.replay_since_with_reason("other_epoch:1")
    assert needs_resync is True
    assert reason == "epoch_mismatch"
    assert missed == []

    # Push 2 more events to evict id1 and id2 from ring_size=3.
    now[0] += 5.0
    b.publish_topic("worktree_diff.updated", {"seq_n": 4})
    b.publish_topic("worktree_diff.updated", {"seq_n": 5})
    missed, needs_resync, reason = b.replay_since_with_reason(id1)
    assert needs_resync is True
    assert reason == "stale_cursor"

    # Advance clock past 300s TTL -> triggers ttl_expired.
    now[0] += 305.0
    missed, needs_resync, reason = b.replay_since_with_reason(id3)
    assert needs_resync is True
    assert reason == "ttl_expired"


def test_broadcaster_announce_draining() -> None:
    b = Broadcaster(epoch="ep_drain")
    q = b.subscribe_events("*")
    eid = b.announce_draining(reason="restart", retry_ms=1500)
    assert eid == "ep_drain:1"
    got_eid, got_tid, got_ev = q.get_nowait()
    assert got_eid == eid
    assert got_tid == "*"
    assert got_ev["type"] == "server_draining"
    assert got_ev["reason"] == "restart"
    assert got_ev["retry_ms"] == 1500


def test_operator_chat_reply_replay_store() -> None:
    now = [500.0]
    store = ReplyEventReplayStore(ring_size=3, ttl_seconds=180.0, clock=lambda: now[0])

    c1 = store.record("corr-1", "answer.delta", {"text": "hello "})
    now[0] += 5.0
    c2 = store.record("corr-1", "answer.delta", {"text": "world"})
    now[0] += 5.0
    c3 = store.record("corr-1", "answer.final", {"text": "hello world", "outcome": "answered"})

    assert c1 == "corr-1:1"
    assert c3 == "corr-1:3"

    missed, resync, reason = store.replay_since("corr-1", c1)
    assert resync is False
    assert reason is None
    assert [eid for eid, _, _ in missed] == [c2, c3]

    # Wrong correlation prefix -> stale_cursor
    _, resync, reason = store.replay_since("corr-1", "corr-2:1")
    assert resync is True
    assert reason == "stale_cursor"

    # Past 180s TTL -> ttl_expired
    now[0] += 185.0
    _, resync, reason = store.replay_since("corr-1", c1)
    assert resync is True
    assert reason == "ttl_expired"


def test_sse_resume_switch_default_on_and_toggleable() -> None:
    assert wt_diff.sse_resume_enabled_sync() is True
    wt_diff.set_sse_resume_enabled(False)
    try:
        assert asyncio.run(wt_diff.is_sse_resume_enabled()) is False
    finally:
        wt_diff.set_sse_resume_enabled(True)
    assert asyncio.run(wt_diff.is_sse_resume_enabled()) is True
