"""Zero-LLM-cost 4-dimension collaboration efficiency metrics queries over PostgreSQL."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from .connection import get_pool
from .llm_records import RUN_KIND

LOW_SAMPLE_THRESHOLD = 10


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _percentile(sorted_values: list[int], p: float) -> int | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    idx = (len(sorted_values) - 1) * p
    lo = int(idx)
    hi = min(len(sorted_values) - 1, lo + 1)
    frac = idx - lo
    return int(round(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac))


def _is_interactive_peer_thread(group: Sequence[Mapping[str, Any]]) -> bool:
    """Return True when a peer thread requires or involves interaction (question/escalation or >= 2 peers)."""
    if any(m.get("kind") in ("question", "escalation") for m in group):
        return True
    distinct_peers = {
        str(m["sender_seat"])
        for m in group
        if m.get("sender_kind") in ("work", "review") and m.get("sender_seat")
    }
    return len(distinct_peers) >= 2


def _thread_open_concern(group: Sequence[Mapping[str, Any]], answered_ids: set[int]) -> Mapping[str, Any] | None:
    """Return the latest unresolved peer concern in a room thread, even after earlier rounds were resolved."""
    unresolved = [m for m in group if m.get("resolved_by") is None]
    if not unresolved:
        return None
    latest_authority_id = max(
        (int(m["id"]) for m in group if m.get("resolved_by") in ("coordinator", "operator")),
        default=-1,
    )
    unresolved_questions = [
        m
        for m in unresolved
        if m.get("kind") == "question"
        and m.get("sender_kind") in ("work", "review")
        and int(m["id"]) > latest_authority_id
    ]
    unresolved_cb = [
        m
        for m in unresolved
        if (m.get("delivery_state") == "circuit_broken" or m.get("reason") == "ping_pong_circuit_break")
        and int(m["id"]) > latest_authority_id
    ]
    unanswered_q = [q for q in unresolved_questions if int(q["id"]) not in answered_ids]
    if unanswered_q:
        return unanswered_q[-1]
    if unresolved_cb:
        return unresolved_questions[-1] if unresolved_questions else unresolved_cb[-1]
    return None


def _thread_resolved_by_peer(group: Sequence[Mapping[str, Any]], answered_ids: set[int]) -> bool:
    """Return True when a peer thread has no open concern and its latest resolution was by a peer."""
    if _thread_open_concern(group, answered_ids) is not None:
        return False
    resolved_msgs = [m for m in group if m.get("resolved_by") is not None]
    if not resolved_msgs:
        return False
    latest = max(resolved_msgs, key=lambda m: int(m["id"]))
    return latest.get("resolved_by") == "peer"


def _count_thread_circuit_breaks(group: Sequence[Mapping[str, Any]]) -> int:
    """Count distinct circuit-break episodes per thread using state transitions across authority resets."""
    ordered = sorted(group, key=lambda m: int(m["id"]))
    episodes = 0
    in_break = False
    for row in ordered:
        if row.get("sender_kind") in ("planner", "operator"):
            in_break = False
            continue
        is_break_row = (
            row.get("reason") == "ping_pong_circuit_break"
            or row.get("delivery_state") == "circuit_broken"
        )
        if is_break_row:
            if not in_break:
                episodes += 1
                in_break = True
    return episodes


def _is_internal_room_notice(row: Mapping[str, Any]) -> bool:
    """Return True for Looper-generated system notices that must not dilute mention delivery denominators."""
    return (
        row.get("sender_kind") == "looper"
        or row.get("kind") == "notice"
        or row.get("reason") == "ping_pong_circuit_break"
    )


async def _active_wall_clock_ms_by_task(
    conn: asyncpg.Pool | asyncpg.Connection,
    task_ids: list[str],
) -> dict[str, int]:
    """Compute merged active-interval union wall clock (ms) per task from ``llm_records`` and fallback dispatches."""
    if not task_ids:
        return {}
    rows = await conn.fetch(
        """
        WITH raw_intervals AS (
            SELECT r.task_id,
                   r.created_at AS lo,
                   COALESCE(
                       r.finished_at,
                       CASE WHEN r.duration_ms IS NOT NULL AND r.duration_ms > 0
                            THEN r.created_at + (r.duration_ms || ' milliseconds')::interval
                            ELSE now() END
                   ) AS hi
            FROM llm_records r
            WHERE r.task_id = ANY($1::text[])
              AND r.created_at IS NOT NULL
        ),
        fallback_intervals AS (
            SELECT d.task_id,
                   d.created_at AS lo,
                   COALESCE(d.ended_at, d.updated_at, now()) AS hi
            FROM live_worker_dispatches d
            WHERE d.task_id = ANY($1::text[])
              AND NOT EXISTS (SELECT 1 FROM raw_intervals r WHERE r.task_id = d.task_id)
        ),
        all_intervals AS (
            SELECT task_id, lo, GREATEST(hi, lo) AS hi FROM raw_intervals
            UNION ALL
            SELECT task_id, lo, GREATEST(hi, lo) AS hi FROM fallback_intervals
        ),
        preceding AS (
            SELECT task_id, lo, hi,
                   max(hi) OVER (PARTITION BY task_id ORDER BY lo, hi
                                 ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prev_hi
            FROM all_intervals
            WHERE hi > lo
        ),
        grouped AS (
            SELECT task_id, lo, hi,
                   sum(CASE WHEN prev_hi IS NULL OR lo > prev_hi THEN 1 ELSE 0 END)
                       OVER (PARTITION BY task_id ORDER BY lo, hi) AS grp
            FROM preceding
        ),
        merged AS (
            SELECT task_id, grp, min(lo) AS lo, max(hi) AS hi
            FROM grouped
            GROUP BY task_id, grp
        )
        SELECT task_id, COALESCE((extract(epoch FROM sum(hi - lo)) * 1000)::bigint, 0) AS active_wall_ms
        FROM merged
        GROUP BY task_id
        """,
        task_ids,
    )
    return {str(r["task_id"]): max(0, int(r["active_wall_ms"] or 0)) for r in rows}


def _build_task_card(
    task: Mapping[str, Any],
    dispatches: Sequence[Mapping[str, Any]],
    llm_summary: Mapping[str, Any] | None,
    room_rows: Sequence[Mapping[str, Any]],
    active_wall_clock_ms: int,
    now: datetime,
) -> dict[str, Any]:
    created_at = task["created_at"]
    completed_at = task["completed_at"]
    end_ref = completed_at or now
    end_to_end_ms = max(0, int((end_ref - created_at).total_seconds() * 1000)) if created_at else 0

    # 1. Delivery Speed
    dispatch_active_ms = sum(max(0, int(d["active_ms"] or 0)) for d in dispatches)
    cold_start_ms = sum(max(0, int(d["cold_start_ms"] or 0)) for d in dispatches)
    wasted_active_ms = sum(max(0, int(d["wasted_active_ms"] or 0)) for d in dispatches)
    coordinator_active_ms = max(0, int((llm_summary["coordinator_active_ms"] if llm_summary else 0) or 0))
    llm_worker_active_ms = max(0, int((llm_summary["llm_worker_active_ms"] if llm_summary else 0) or 0))
    worker_active_ms = dispatch_active_ms if dispatch_active_ms > 0 else llm_worker_active_ms

    first_started = task["first_worker_started_at"]
    if first_started is None and dispatches:
        first_started = dispatches[0]["created_at"]
    first_worker_queue_ms = (
        max(0, int((first_started - created_at).total_seconds() * 1000))
        if (first_started is not None and created_at is not None)
        else None
    )

    eff_wall = active_wall_clock_ms if active_wall_clock_ms > 0 else max(worker_active_ms, coordinator_active_ms)
    ecr = round(worker_active_ms / max(1, eff_wall), 3) if eff_wall > 0 and worker_active_ms > 0 else 0.0

    # 2. Collaboration Autonomy
    room_message_count = len(room_rows)
    peer_msgs = [r for r in room_rows if r["sender_kind"] in ("work", "review")]
    peer_message_count = len(peer_msgs)
    by_thread: dict[int, list[Mapping[str, Any]]] = {}
    for r in room_rows:
        tid = int(r["thread_id"] or r["id"])
        by_thread.setdefault(tid, []).append(r)

    answered_ids = {
        int(qid)
        for r in room_rows
        if r["kind"] == "answer"
        for qid in (r["reply_to"], *(r["answers_ids"] or ()))
        if qid is not None
    }
    all_peer_threads = [
        (tid, grp)
        for tid, grp in by_thread.items()
        if any(m["sender_kind"] in ("work", "review") for m in grp)
    ]
    peer_threads = [(tid, grp) for tid, grp in all_peer_threads if _is_interactive_peer_thread(grp)]
    peer_broadcast_count = len(all_peer_threads) - len(peer_threads)
    peer_thread_count = len(peer_threads)
    peer_resolved_threads = sum(
        1
        for _, grp in peer_threads
        if _thread_resolved_by_peer(grp, answered_ids)
    )
    peer_resolution_rate = (
        round(peer_resolved_threads / peer_thread_count, 4) if peer_thread_count > 0 else None
    )

    mention_latencies_ms: list[int] = []
    for r in room_rows:
        if r["first_action_at"] is not None and r["created_at"] is not None:
            ms = max(0, int((r["first_action_at"] - r["created_at"]).total_seconds() * 1000))
            mention_latencies_ms.append(ms)
    mention_latencies_ms.sort()

    avg_thread_rounds = (
        round(sum(max(int(m["round_no"] or 1) for m in grp) for _, grp in peer_threads) / peer_thread_count, 2)
        if peer_thread_count > 0
        else 0.0
    )

    # Count distinct circuit-break transitions per thread (multiple blocked posts in one episode count once).
    circuit_break_count = sum(_count_thread_circuit_breaks(grp) for _, grp in by_thread.items())

    delivered_states = ("steered", "woken", "resumed", "queued", "circuit_broken", "ignored")
    attempted_mentions = [
        r
        for r in room_rows
        if r["delivery_state"] in delivered_states and not _is_internal_room_notice(r)
    ]
    attempted_mention_count = len(attempted_mentions)
    ignored_mention_count = sum(1 for r in attempted_mentions if r["delivery_state"] == "ignored")
    suppressed_mention_count = sum(1 for r in room_rows if r["delivery_state"] == "suppressed")
    ignored_mention_rate = (
        round(ignored_mention_count / attempted_mention_count, 4) if attempted_mention_count > 0 else 0.0
    )

    working_seats = [str(d["seat_key"]) for d in dispatches if d["state"] in ("starting", "working")]
    agreed_seats = [
        str(d["seat_key"])
        for d in dispatches
        if d["state"] in ("idle", "released") and d["last_outcome"] != "failed"
    ]
    open_concerns_count = sum(
        1 for _, grp in by_thread.items() if _thread_open_concern(grp, answered_ids) is not None
    )

    consensus_status = {
        "ready": len(working_seats) == 0 and open_concerns_count == 0,
        "agreed_seats": agreed_seats,
        "working_seats": working_seats,
        "open_concerns_count": open_concerns_count,
    }
    human_interventions = max(0, int(task["human_interventions"] or 0))

    # 3. Quality
    work_dispatches = [d for d in dispatches if d["role_kind"] == "work"]
    succeeded_seats = sum(1 for d in work_dispatches if d["last_outcome"] == "succeeded")
    failed_seats = sum(1 for d in work_dispatches if d["last_outcome"] == "failed" or d["state"] == "failed")
    total_fast_fix_rounds = sum(max(0, int(d["total_fast_fix_rounds"] or 0)) for d in dispatches)
    review_rejections = sum(max(0, int(d["review_rejections"] or 0)) for d in dispatches)
    first_pass_seats = sum(
        1
        for d in work_dispatches
        if (
            d["first_pass_approved"] is True
            or (
                d["first_pass_approved"] is None
                and d["last_outcome"] == "succeeded"
                and int(d["total_fast_fix_rounds"] or 0) == 0
                and int(d["review_rejections"] or 0) == 0
            )
        )
    )
    first_pass_rate = round(first_pass_seats / len(work_dispatches), 4) if work_dispatches else None
    has_alerts = bool(circuit_break_count > 0 or ignored_mention_rate > 0 or review_rejections > 0)

    # 4. Cost Efficiency (strictly bounded coordination_tax_pct in [0.0, 100.0], ratio in [0.0, 1.0])
    tax_num = coordinator_active_ms + cold_start_ms
    tax_den = coordinator_active_ms + worker_active_ms + cold_start_ms
    coordination_tax_ratio = (
        round(_clamp(tax_num / max(1, tax_den), 0.0, 1.0), 4)
        if tax_den > 0
        else 0.0
    )
    coordination_tax_pct = (
        round(_clamp(100.0 * tax_num / max(1, tax_den), 0.0, 100.0), 2)
        if tax_den > 0
        else 0.0
    )

    disp_cost = sum(float(d["cost_usd"] or 0.0) for d in dispatches)
    llm_cost = float((llm_summary["llm_total_cost_usd"] if llm_summary else 0.0) or 0.0)
    total_cost_usd = round(max(disp_cost, llm_cost), 6)
    wasted_cost_usd = round(sum(float(d["wasted_cost_usd"] or 0.0) for d in dispatches), 6)
    # worker_active_ms already includes wasted_active_ms, so divide directly by max(1, worker_active_ms).
    wasted_work_pct = (
        round(_clamp(100.0 * wasted_active_ms / max(1, worker_active_ms), 0.0, 100.0), 2)
        if wasted_active_ms > 0
        else 0.0
    )

    disp_cache_read = sum(max(0, int(d["cached_input_tokens"] or 0)) for d in dispatches)
    disp_total_in = sum(max(0, int(d["total_input_tokens"] or 0)) for d in dispatches)
    disp_out = sum(max(0, int(d["output_tokens"] or 0)) for d in dispatches)
    disp_cache_create = sum(max(0, int(d["cache_creation_tokens"] or 0)) for d in dispatches)

    llm_cache_read = max(0, int((llm_summary["llm_cache_read_tokens"] if llm_summary else 0) or 0))
    llm_cache_create = max(0, int((llm_summary["llm_cache_creation_tokens"] if llm_summary else 0) or 0))
    llm_in = max(0, int((llm_summary["llm_input_tokens"] if llm_summary else 0) or 0))
    llm_out = max(0, int((llm_summary["llm_output_tokens"] if llm_summary else 0) or 0))
    llm_total_in = llm_in + llm_cache_read + llm_cache_create

    cache_read_tokens = max(disp_cache_read, llm_cache_read)
    total_input_tokens = max(disp_total_in, llm_total_in)
    output_tokens = max(disp_out, llm_out)
    cache_creation_tokens = max(disp_cache_create, llm_cache_create)
    prompt_cache_hit_rate = (
        round(_clamp(cache_read_tokens / max(1, total_input_tokens), 0.0, 1.0), 4)
        if total_input_tokens > 0
        else 0.0
    )

    return {
        "task_id": str(task["id"]),
        "project_id": str(task["project_id"]) if task["project_id"] is not None else None,
        "coordinator_mode": str(task["coordinator_mode"] or "planner"),
        "status": str(task["status"]),
        "created_at": _stamp(created_at),
        "completed_at": _stamp(completed_at),
        "delivery_speed": {
            "end_to_end_wall_clock_ms": end_to_end_ms,
            "active_wall_clock_ms": active_wall_clock_ms,
            "first_worker_queue_ms": first_worker_queue_ms,
            "worker_active_ms": worker_active_ms,
            "coordinator_active_ms": coordinator_active_ms,
            "cold_start_ms": cold_start_ms,
            "effective_concurrency_ratio": ecr,
        },
        "collaboration_autonomy": {
            "room_message_count": room_message_count,
            "peer_message_count": peer_message_count,
            "peer_thread_count": peer_thread_count,
            "peer_broadcast_count": peer_broadcast_count,
            "peer_resolved_threads": peer_resolved_threads,
            "peer_resolution_rate": peer_resolution_rate,
            "mention_to_action_p50_ms": _percentile(mention_latencies_ms, 0.50),
            "mention_to_action_p95_ms": _percentile(mention_latencies_ms, 0.95),
            "avg_thread_rounds": avg_thread_rounds,
            "circuit_break_count": circuit_break_count,
            "attempted_mention_count": attempted_mention_count,
            "ignored_mention_count": ignored_mention_count,
            "ignored_mention_rate": ignored_mention_rate,
            "suppressed_mention_count": suppressed_mention_count,
            "consensus_status": consensus_status,
            "human_interventions": human_interventions,
        },
        "quality": {
            "total_seats": len(dispatches),
            "work_seats": len(work_dispatches),
            "succeeded_seats": succeeded_seats,
            "failed_seats": failed_seats,
            "first_pass_seats": first_pass_seats,
            "first_pass_rate": first_pass_rate,
            "total_fast_fix_rounds": total_fast_fix_rounds,
            "review_rejections": review_rejections,
            "has_alerts": has_alerts,
        },
        "cost_efficiency": {
            "coordination_tax_pct": coordination_tax_pct,
            "coordination_tax_ratio": coordination_tax_ratio,
            "total_cost_usd": total_cost_usd,
            "wasted_cost_usd": wasted_cost_usd,
            "wasted_active_ms": wasted_active_ms,
            "wasted_work_pct": wasted_work_pct,
            "total_input_tokens": total_input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read_tokens,
            "cache_creation_tokens": cache_creation_tokens,
            "prompt_cache_hit_rate": prompt_cache_hit_rate,
        },
    }


async def _load_task_cards(
    conn: asyncpg.Pool | asyncpg.Connection,
    task_rows: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
) -> list[dict[str, Any]]:
    """Load 4-dimension scorecards for ``task_rows`` in 4 constant batched SQL queries (zero N+1)."""
    task_ids = [str(r["id"]) for r in task_rows]
    if not task_ids:
        return []

    dispatch_rows = await conn.fetch(
        """
        SELECT id, task_id, seat_key, role_kind, state, last_outcome,
               active_ms, cold_start_ms, wasted_active_ms,
               cached_input_tokens, total_input_tokens, output_tokens, cache_creation_tokens,
               cost_usd, wasted_cost_usd, wasted_turns,
               total_fast_fix_rounds, review_rejections, first_pass_approved,
               created_at
        FROM live_worker_dispatches
        WHERE task_id = ANY($1::text[])
        ORDER BY task_id ASC, created_at ASC
        """,
        task_ids,
    )
    dispatches_by_task: dict[str, list[asyncpg.Record]] = {}
    for row in dispatch_rows:
        dispatches_by_task.setdefault(str(row["task_id"]), []).append(row)

    llm_rows = await conn.fetch(
        f"""
        SELECT task_id,
               COALESCE(sum(duration_ms) FILTER (WHERE {RUN_KIND} IN ('manager', 'planner')), 0)::bigint AS coordinator_active_ms,
               COALESCE(sum(duration_ms) FILTER (WHERE {RUN_KIND} IN ('worker', 'reviewer')), 0)::bigint AS llm_worker_active_ms,
               COALESCE(sum(cost_usd), 0)::double precision AS llm_total_cost_usd,
               COALESCE(sum(input_tokens), 0)::bigint AS llm_input_tokens,
               COALESCE(sum(output_tokens), 0)::bigint AS llm_output_tokens,
               COALESCE(sum(cache_read_tokens), 0)::bigint AS llm_cache_read_tokens,
               COALESCE(sum(cache_creation_tokens), 0)::bigint AS llm_cache_creation_tokens
        FROM llm_records
        WHERE task_id = ANY($1::text[])
        GROUP BY task_id
        """,
        task_ids,
    )
    llm_by_task: dict[str, asyncpg.Record] = {str(r["task_id"]): r for r in llm_rows}

    room_rows = await conn.fetch(
        """
        SELECT id, task_id, sender_seat, sender_kind, via, audience, audience_all, kind, reason,
               reply_to, answers_ids, thread_id, round_no, delivery_state,
               first_action_at, resolved_by, created_at
        FROM room_messages
        WHERE task_id = ANY($1::text[])
        ORDER BY task_id ASC, id ASC
        """,
        task_ids,
    )
    rooms_by_task: dict[str, list[asyncpg.Record]] = {}
    for row in room_rows:
        rooms_by_task.setdefault(str(row["task_id"]), []).append(row)

    wall_map = await _active_wall_clock_ms_by_task(conn, task_ids)

    return [
        _build_task_card(
            task=task_row,
            dispatches=dispatches_by_task.get(str(task_row["id"]), ()),
            llm_summary=llm_by_task.get(str(task_row["id"])),
            room_rows=rooms_by_task.get(str(task_row["id"]), ()),
            active_wall_clock_ms=wall_map.get(str(task_row["id"]), 0),
            now=now,
        )
        for task_row in task_rows
    ]


async def task_collaboration(
    task_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Compute the 4-dimension collaboration scorecard for one task (zero LLM calls)."""
    conn = pool or get_pool()
    task = await conn.fetchrow(
        """
        SELECT id, project_id, status, coordinator_mode, created_at, completed_at, updated_at,
               human_interventions, first_worker_started_at
        FROM tasks
        WHERE id = $1
        """,
        task_id,
    )
    if task is None:
        return None
    cards = await _load_task_cards(conn, [task], now=datetime.now(timezone.utc))
    return cards[0] if cards else None


def _aggregate_cards(cards: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(cards)
    room_messages = sum(c["collaboration_autonomy"]["room_message_count"] for c in cards)
    peer_messages = sum(c["collaboration_autonomy"]["peer_message_count"] for c in cards)
    peer_threads = sum(c["collaboration_autonomy"]["peer_thread_count"] for c in cards)
    peer_broadcasts = sum(c["collaboration_autonomy"].get("peer_broadcast_count", 0) for c in cards)
    peer_resolved = sum(c["collaboration_autonomy"]["peer_resolved_threads"] for c in cards)
    cb_count = sum(c["collaboration_autonomy"]["circuit_break_count"] for c in cards)
    attempted_mentions = sum(c["collaboration_autonomy"]["attempted_mention_count"] for c in cards)
    ignored_count = sum(c["collaboration_autonomy"]["ignored_mention_count"] for c in cards)
    suppressed_count = sum(c["collaboration_autonomy"].get("suppressed_mention_count", 0) for c in cards)
    human_sum = sum(c["collaboration_autonomy"]["human_interventions"] for c in cards)

    coord_ms = sum(c["delivery_speed"]["coordinator_active_ms"] for c in cards)
    worker_ms = sum(c["delivery_speed"]["worker_active_ms"] for c in cards)
    cold_ms = sum(c["delivery_speed"]["cold_start_ms"] for c in cards)
    active_wall_ms = sum(c["delivery_speed"]["active_wall_clock_ms"] for c in cards)

    tax_den = coord_ms + worker_ms + cold_ms
    coordination_tax_ratio = (
        round(_clamp((coord_ms + cold_ms) / max(1, tax_den), 0.0, 1.0), 4)
        if tax_den > 0
        else 0.0
    )
    coordination_tax_pct = (
        round(_clamp(100.0 * (coord_ms + cold_ms) / max(1, tax_den), 0.0, 100.0), 2)
        if tax_den > 0
        else 0.0
    )
    eff_wall = active_wall_ms if active_wall_ms > 0 else max(worker_ms, coord_ms)
    ecr = round(worker_ms / max(1, eff_wall), 3) if eff_wall > 0 and worker_ms > 0 else 0.0

    total_in = sum(c["cost_efficiency"]["total_input_tokens"] for c in cards)
    cache_read = sum(c["cost_efficiency"]["cache_read_tokens"] for c in cards)
    prompt_cache_hit_rate = round(_clamp(cache_read / max(1, total_in), 0.0, 1.0), 4) if total_in > 0 else 0.0
    total_cost_usd = round(sum(c["cost_efficiency"]["total_cost_usd"] for c in cards), 6)

    work_seats = sum(c["quality"]["work_seats"] for c in cards)
    first_pass_seats = sum(c["quality"]["first_pass_seats"] for c in cards)
    first_pass_rate = round(first_pass_seats / work_seats, 4) if work_seats > 0 else None
    total_fast_fix_rounds = sum(c["quality"]["total_fast_fix_rounds"] for c in cards)
    review_rejections = sum(c["quality"]["review_rejections"] for c in cards)

    peer_resolution_rate = round(peer_resolved / peer_threads, 4) if peer_threads > 0 else None
    ignored_mention_rate = (
        round(ignored_count / attempted_mentions, 4) if attempted_mentions > 0 else 0.0
    )

    return {
        "sample_size": n,
        "low_sample": n < LOW_SAMPLE_THRESHOLD,
        "room_message_count": room_messages,
        "peer_message_count": peer_messages,
        "peer_thread_count": peer_threads,
        "peer_broadcast_count": peer_broadcasts,
        "peer_resolution_rate": peer_resolution_rate,
        "coordination_tax_pct": coordination_tax_pct,
        "coordination_tax_ratio": coordination_tax_ratio,
        "effective_concurrency_ratio": ecr,
        "prompt_cache_hit_rate": prompt_cache_hit_rate,
        "first_pass_rate": first_pass_rate,
        "total_fast_fix_rounds": total_fast_fix_rounds,
        "review_rejections": review_rejections,
        "circuit_break_count": cb_count,
        "attempted_mention_count": attempted_mentions,
        "ignored_mention_count": ignored_count,
        "ignored_mention_rate": ignored_mention_rate,
        "suppressed_mention_count": suppressed_count,
        "human_interventions_total": human_sum,
        "human_interventions_avg": round(human_sum / n, 2) if n > 0 else 0.0,
        "total_cost_usd": total_cost_usd,
    }


_MAIL_KINDS: tuple[str, ...] = ("question", "handoff", "reply")
_ROOM_SUPPRESS_REASONS: tuple[str, ...] = (
    "polite_ack_echo",
    "fanout_capped",
    "auto_round_limit",
    "no_explicit_mention",
    "observer_or_muted",
)


def empty_bot_collab_metrics() -> dict[str, Any]:
    """Return backwards-compatible zero-value cross-Bot collaboration telemetry."""
    return {
        "mail_sent_total": {
            "question": 0,
            "handoff": 0,
            "reply": 0,
            "total": 0,
        },
        "mail_median_reply_latency_ms": None,
        "handoff_completion_rate": {
            "accepted": 0,
            "total": 0,
            "rate": None,
            "sample_size": 0,
            "low_sample": True,
        },
        "anti_echo_suppressed_total": 0,
        "circuit_broken_threads_total": 0,
        "room_messages_total": 0,
        "room_wakes_dispatched_total": 0,
        "room_wakes_suppressed_total": {
            "polite_ack_echo": 0,
            "fanout_capped": 0,
            "auto_round_limit": 0,
            "no_explicit_mention": 0,
            "observer_or_muted": 0,
            "total": 0,
        },
        "outbox_dead_letter_total": 0,
    }


def build_bot_collab_metrics(
    *,
    mail_kind_counts: Mapping[str, int] | None = None,
    reply_latencies_ms: Sequence[int] = (),
    handoff_accepted: int = 0,
    handoff_total: int = 0,
    mail_anti_echo_suppressed: int = 0,
    circuit_broken_threads: int = 0,
    room_messages_total: int = 0,
    room_wakes_dispatched_total: int = 0,
    room_suppressed_by_reason: Mapping[str, int] | None = None,
    outbox_dead_letter_total: int = 0,
) -> dict[str, Any]:
    """Pure aggregator for v2.19.0 cross-Bot collaboration telemetry (zero LLM calls)."""
    mail_counts = {k: max(0, int((mail_kind_counts or {}).get(k, 0) or 0)) for k in _MAIL_KINDS}
    mail_counts["total"] = sum(mail_counts[k] for k in _MAIL_KINDS)

    sorted_latencies = sorted(max(0, int(v)) for v in reply_latencies_ms if v is not None)
    median_reply_latency_ms = _percentile(sorted_latencies, 0.50)

    clean_handoff_total = max(0, int(handoff_total or 0))
    clean_handoff_accepted = max(0, min(clean_handoff_total, int(handoff_accepted or 0)))
    handoff_rate = round(clean_handoff_accepted / clean_handoff_total, 4) if clean_handoff_total > 0 else None

    room_suppressed = {
        r: max(0, int((room_suppressed_by_reason or {}).get(r, 0) or 0))
        for r in _ROOM_SUPPRESS_REASONS
    }
    room_suppressed["total"] = sum(room_suppressed[r] for r in _ROOM_SUPPRESS_REASONS)

    anti_echo_total = max(0, int(mail_anti_echo_suppressed or 0)) + room_suppressed["polite_ack_echo"]

    return {
        "mail_sent_total": mail_counts,
        "mail_median_reply_latency_ms": median_reply_latency_ms,
        "handoff_completion_rate": {
            "accepted": clean_handoff_accepted,
            "total": clean_handoff_total,
            "rate": handoff_rate,
            "sample_size": clean_handoff_total,
            "low_sample": clean_handoff_total < LOW_SAMPLE_THRESHOLD,
        },
        "anti_echo_suppressed_total": anti_echo_total,
        "circuit_broken_threads_total": max(0, int(circuit_broken_threads or 0)),
        "room_messages_total": max(0, int(room_messages_total or 0)),
        "room_wakes_dispatched_total": max(0, int(room_wakes_dispatched_total or 0)),
        "room_wakes_suppressed_total": room_suppressed,
        "outbox_dead_letter_total": max(0, int(outbox_dead_letter_total or 0)),
    }


async def bot_collab_overview(
    *,
    days: int = 7,
    bot_id: str | None = None,
    now: datetime | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Query cross-Bot Mail & Group Room telemetry in constant SQL queries (graceful when tables are absent)."""
    conn = pool or get_pool()
    window_days = max(1, min(int(days or 7), 90))
    end = now or datetime.now(timezone.utc)
    since = end - timedelta(days=window_days)
    clean_bot = str(bot_id).strip() if bot_id and str(bot_id).strip() else None

    mail_kind_counts: dict[str, int] = {}
    reply_latencies_ms: list[int] = []
    handoff_accepted = 0
    handoff_total = 0
    mail_anti_echo = 0
    circuit_broken = 0
    mail_dead_letters = 0

    try:
        mail_msg_rows = await conn.fetch(
            """
            SELECT message_kind,
                   count(*)::bigint AS cnt,
                   count(*) FILTER (WHERE wake_suppressed_reason = 'polite_ack_echo')::bigint AS echo_cnt
            FROM bot_mail_messages
            WHERE created_at >= $1 AND created_at <= $2
              AND ($3::text IS NULL OR from_bot_id = $3 OR to_bot_id = $3)
            GROUP BY message_kind
            """,
            since,
            end,
            clean_bot,
        )
        for row in mail_msg_rows:
            mail_kind_counts[str(row["message_kind"])] = int(row["cnt"] or 0)
            mail_anti_echo += int(row["echo_cnt"] or 0)

        latency_rows = await conn.fetch(
            """
            SELECT GREATEST(
                       0,
                       (extract(epoch FROM (first_reply.first_reply_at - q.created_at)) * 1000)::bigint
                   ) AS latency_ms
            FROM bot_mail_messages q
            JOIN LATERAL (
                SELECT min(r.created_at) AS first_reply_at
                FROM bot_mail_messages r
                WHERE r.thread_id = q.thread_id
                  AND r.message_kind = 'reply'
                  AND r.created_at >= q.created_at
            ) first_reply ON first_reply.first_reply_at IS NOT NULL
            WHERE q.message_kind = 'question'
              AND q.created_at >= $1 AND q.created_at <= $2
              AND ($3::text IS NULL OR q.from_bot_id = $3 OR q.to_bot_id = $3)
            """,
            since,
            end,
            clean_bot,
        )
        reply_latencies_ms = [int(r["latency_ms"]) for r in latency_rows if r["latency_ms"] is not None]

        thread_row = await conn.fetchrow(
            """
            SELECT count(*) FILTER (WHERE kind = 'handoff')::bigint AS handoff_total,
                   count(*) FILTER (WHERE kind = 'handoff' AND status = 'accepted')::bigint AS handoff_accepted,
                   count(*) FILTER (WHERE status = 'circuit_broken')::bigint AS circuit_broken
            FROM bot_mail_threads
            WHERE created_at >= $1 AND created_at <= $2
              AND ($3::text IS NULL OR initiator_bot_id = $3 OR current_owner_bot_id = $3)
            """,
            since,
            end,
            clean_bot,
        )
        if thread_row is not None:
            handoff_total = int(thread_row["handoff_total"] or 0)
            handoff_accepted = int(thread_row["handoff_accepted"] or 0)
            circuit_broken = int(thread_row["circuit_broken"] or 0)

        mail_outbox_row = await conn.fetchrow(
            """
            SELECT count(*) FILTER (WHERE status = 'dead_letter')::bigint AS dead_letters
            FROM bot_mail_wake_outbox
            WHERE created_at >= $1 AND created_at <= $2
              AND ($3::text IS NULL OR target_bot_id = $3)
            """,
            since,
            end,
            clean_bot,
        )
        if mail_outbox_row is not None:
            mail_dead_letters = int(mail_outbox_row["dead_letters"] or 0)
    except asyncpg.UndefinedTableError:
        pass

    room_messages_total = 0
    room_wakes_dispatched = 0
    room_suppressed: dict[str, int] = {}
    room_dead_letters = 0

    try:
        room_msg_rows = await conn.fetch(
            """
            SELECT m.wake_suppressed_reason,
                   count(*)::bigint AS cnt
            FROM bot_group_room_messages m
            WHERE m.created_at >= $1 AND m.created_at <= $2
              AND (
                  $3::text IS NULL
                  OR m.sender_id = $3
                  OR EXISTS (
                      SELECT 1
                      FROM bot_group_room_members mem
                      WHERE mem.room_id = m.room_id AND mem.bot_id = $3
                  )
              )
            GROUP BY m.wake_suppressed_reason
            """,
            since,
            end,
            clean_bot,
        )
        for row in room_msg_rows:
            cnt = int(row["cnt"] or 0)
            room_messages_total += cnt
            reason = row["wake_suppressed_reason"]
            if reason is not None:
                room_suppressed[str(reason)] = room_suppressed.get(str(reason), 0) + cnt

        room_outbox_row = await conn.fetchrow(
            """
            SELECT count(*) FILTER (WHERE status = 'dispatched')::bigint AS dispatched,
                   count(*) FILTER (WHERE status = 'dead_letter')::bigint AS dead_letters
            FROM bot_group_room_wake_outbox
            WHERE created_at >= $1 AND created_at <= $2
              AND ($3::text IS NULL OR target_bot_id = $3)
            """,
            since,
            end,
            clean_bot,
        )
        if room_outbox_row is not None:
            room_wakes_dispatched = int(room_outbox_row["dispatched"] or 0)
            room_dead_letters = int(room_outbox_row["dead_letters"] or 0)
    except asyncpg.UndefinedTableError:
        pass

    return build_bot_collab_metrics(
        mail_kind_counts=mail_kind_counts,
        reply_latencies_ms=reply_latencies_ms,
        handoff_accepted=handoff_accepted,
        handoff_total=handoff_total,
        mail_anti_echo_suppressed=mail_anti_echo,
        circuit_broken_threads=circuit_broken,
        room_messages_total=room_messages_total,
        room_wakes_dispatched_total=room_wakes_dispatched,
        room_suppressed_by_reason=room_suppressed,
        outbox_dead_letter_total=mail_dead_letters + room_dead_letters,
    )


async def collaboration_overview(
    *,
    days: int = 7,
    project_id: str | None = None,
    include_bot_collab: bool | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Aggregate 7d/30d collaboration efficiency metrics with ``employee`` vs ``planner`` breakdown (batched SQL)."""
    conn = pool or get_pool()
    window_days = max(1, min(int(days or 7), 90))
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=window_days)

    if project_id:
        task_rows = await conn.fetch(
            """
            SELECT id, project_id, status, coordinator_mode, created_at, completed_at, updated_at,
                   human_interventions, first_worker_started_at
            FROM tasks
            WHERE created_at >= $1 AND project_id = $2
            ORDER BY created_at DESC
            LIMIT 500
            """,
            since,
            project_id,
        )
    else:
        task_rows = await conn.fetch(
            """
            SELECT id, project_id, status, coordinator_mode, created_at, completed_at, updated_at,
                   human_interventions, first_worker_started_at
            FROM tasks
            WHERE created_at >= $1
            ORDER BY created_at DESC
            LIMIT 500
            """,
            since,
        )

    cards = await _load_task_cards(conn, task_rows, now=now)
    emp_cards = [c for c in cards if c["coordinator_mode"] == "employee"]
    plan_cards = [c for c in cards if c["coordinator_mode"] != "employee"]

    result: dict[str, Any] = {
        "days": window_days,
        "project_id": project_id,
        "window": {"from": since.isoformat(), "to": now.isoformat()},
        "sample_size": len(cards),
        "low_sample": len(cards) < LOW_SAMPLE_THRESHOLD,
        "overall": _aggregate_cards(cards),
        "by_mode": {
            "employee": _aggregate_cards(emp_cards),
            "planner": _aggregate_cards(plan_cards),
        },
    }
    if include_bot_collab is True or (include_bot_collab is None and project_id is None):
        result["bot_collab"] = await bot_collab_overview(days=window_days, now=now, pool=conn)
    return result
