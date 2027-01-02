"""Activity (execution trace) read/write operations."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

import asyncpg

from .connection import get_pool


# Written by Looper for the operator about containers it paused or stopped; no model-facing view includes them.
CONTAINERS_KIND = "containers"
# Written for the operator when a launch falls back to the built-in default or another profile (planner fallbacks,
# unreadable settings); same string as fallback_policy.EVENT_KIND (a test pins that). Not brief material.
PROFILE_FALLBACK_KIND = "profile_fallback"
# The kinds written for the operator only: no model-facing view (the task Manager's brief and ``task_status`` tool,
# the Planner's per-worker view) reads them. The dashboard and API list them.
OPERATOR_ONLY_KINDS = (CONTAINERS_KIND, PROFILE_FALLBACK_KIND)
# The kinds the task Manager's brief leaves out: the operator-only ones and the sandbox denials.
BRIEF_EXCLUDED_KINDS = ("sandbox_denial", *OPERATOR_ONLY_KINDS)


class ActivityCategory(StrEnum):
    """What an activity row means to the operator, set by the code that writes it, never read back from ``kind``.

    The work list marks a task unseen only for the first four. A row written before the column existed has no
    category (NULL) and counts as ``PROGRESS``.
    """

    MESSAGE = "message"  # a reply or text the operator may want to read
    GATE_OPENED = "gate_opened"  # a user gate opened: the task waits for the operator
    STEP_FINISHED = "step_finished"  # a step's decision accepted its result, or the task completed
    STEP_FAILED = "step_failed"  # a step's attempt or the task failed
    PROGRESS = "progress"  # everything else: status reports, notes, warnings, tool calls


# The categories that make a task unseen in the work list; ``PROGRESS`` and no category do not.
NOTIFYING_CATEGORIES = tuple(c.value for c in ActivityCategory if c is not ActivityCategory.PROGRESS)
# The same set as SQL text. The work list's unread probe and the partial index of migration 2260 use this exact
# predicate, which is what lets the planner use the index.
NOTIFYING_PREDICATE = "category IN (" + ", ".join(f"'{c}'" for c in NOTIFYING_CATEGORIES) + ")"


async def insert_activity(
    *,
    task_id: str,
    worker: str = "",
    kind: str,
    category: ActivityCategory,
    summary: str | None = None,
    detail: str | None = None,
    metadata: dict[str, Any] | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    pool: asyncpg.Pool | None = None,
) -> int:
    """Insert an activity row and return its seq (for SSE cursor)."""
    pool = pool or get_pool()
    import json
    meta_json = json.dumps(metadata) if metadata else None

    seq: int = await pool.fetchval(
        """
        INSERT INTO activity (task_id, worker, kind, summary, detail,
                              metadata, input_tokens, output_tokens, created_at, category)
        VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9, $10)
        RETURNING seq
        """,
        task_id, worker, kind, summary, detail,
        meta_json, input_tokens, output_tokens,
        datetime.now(timezone.utc), ActivityCategory(category).value,
    )
    return seq


async def list_activity(
    task_id: str,
    *,
    since_seq: int = 0,
    limit: int = 100,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """List activity rows after a cursor, summary only (no detail)."""
    pool = pool or get_pool()
    rows = await pool.fetch(
        """
        SELECT seq, task_id, worker, kind, summary, metadata,
               input_tokens, output_tokens, created_at
        FROM activity
        WHERE task_id = $1 AND seq > $2
        ORDER BY seq ASC
        LIMIT $3
        """,
        task_id, since_seq, limit,
    )
    return [dict(r) for r in rows]


async def list_worker_activity(
    task_id: str,
    worker: str,
    *,
    limit: int = 6,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """A worker's newest activity rows in a task, oldest first, summary only (no detail)."""
    pool = pool or get_pool()
    limit = max(1, min(limit, 50))
    rows = await pool.fetch(
        """
        SELECT seq, task_id, worker, kind, summary, metadata,
               input_tokens, output_tokens, created_at
        FROM activity
        WHERE task_id = $1 AND worker = $2 AND kind <> ALL($4::text[])
        ORDER BY seq DESC
        LIMIT $3
        """,
        task_id, worker, limit, list(OPERATOR_ONLY_KINDS),
    )
    return [dict(r) for r in reversed(rows)]


async def get_activity_detail(seq: int, *, pool: asyncpg.Pool | None = None) -> dict[str, Any] | None:
    """Get a single activity row including the detail field."""
    pool = pool or get_pool()
    # Named columns: the category is for the work list, not part of an activity's public shape.
    row = await pool.fetchrow(
        "SELECT seq, task_id, worker, kind, summary, detail, metadata, input_tokens, output_tokens, created_at "
        "FROM activity WHERE seq = $1", seq)
    if row is None:
        return None
    return dict(row)


WINDOW_LIMIT = 1000
CONVERSATION_KINDS = ("text", "phase", "error", "user_message")


def _window_limit(limit: int) -> int:
    return max(1, min(limit, WINDOW_LIMIT))


async def activity_window(
    task_id: str,
    *,
    before: int | None = None,
    limit: int = WINDOW_LIMIT,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """The latest ``limit`` activity rows of a task (the ones just before seq ``before`` when given), oldest first,
    summary only; ``has_more``: older rows exist; ``oldest_seq``: the window's first seq; ``latest_seq``: the task's
    newest seq (None for a task without activity)."""
    pool = pool or get_pool()
    limit = _window_limit(limit)
    rows = await pool.fetch(
        """
        SELECT seq, task_id, worker, kind, summary, metadata, input_tokens, output_tokens, created_at
        FROM activity
        WHERE task_id = $1 AND ($2::bigint IS NULL OR seq < $2)
        ORDER BY seq DESC
        LIMIT $3
        """,
        task_id, before, limit + 1,
    )
    latest = await pool.fetchval("SELECT max(seq) FROM activity WHERE task_id = $1", task_id)
    return _window(rows, limit, latest)


def _window(rows: list[Any], limit: int, latest: int | None) -> dict[str, Any]:
    has_more = len(rows) > limit
    items = [dict(r) for r in reversed(rows[:limit])]
    return {"rows": items, "has_more": has_more, "oldest_seq": items[0]["seq"] if items else None,
            "latest_seq": latest}


async def conversation_window(
    task_id: str,
    *,
    before: int | None = None,
    after: int | None = None,
    limit: int = WINDOW_LIMIT,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """``activity_window`` of the conversation rows (text, phase, error, user message).

    When ``after`` is given, reads forward strictly after ``after`` in ascending ``seq`` order;
    otherwise reads the latest ``limit`` rows (or those strictly before ``before``), oldest first.
    """
    pool = pool or get_pool()
    limit = _window_limit(limit)
    latest = await pool.fetchval(
        "SELECT max(seq) FROM activity WHERE task_id = $1 AND kind = ANY($2::text[])",
        task_id, list(CONVERSATION_KINDS))
    if after is not None:
        rows = await pool.fetch(
            """
            SELECT seq, worker, kind, summary, created_at
            FROM activity
            WHERE task_id = $1 AND kind = ANY($4::text[]) AND seq > $2
            ORDER BY seq ASC
            LIMIT $3
            """,
            task_id, after, limit + 1, list(CONVERSATION_KINDS),
        )
        has_more = len(rows) > limit
        items = [dict(r) for r in rows[:limit]]
        return {
            "rows": items,
            "has_more": has_more,
            "oldest_seq": items[0]["seq"] if items else None,
            "latest_seq": latest,
        }
    rows = await pool.fetch(
        """
        SELECT seq, worker, kind, summary, created_at
        FROM activity
        WHERE task_id = $1 AND kind = ANY($4::text[]) AND ($2::bigint IS NULL OR seq < $2)
        ORDER BY seq DESC
        LIMIT $3
        """,
        task_id, before, limit + 1, list(CONVERSATION_KINDS),
    )
    return _window(rows, limit, latest)
