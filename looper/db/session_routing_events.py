"""Database layer for Session-Level Routing events, Active Session Directory, and Bot Ownership Transfer.

Pure DB layer (never imports ``looper.agents``). Operates on ``session_route_events``,
``manager_sessions``, ``chat_threads``, ``chat_messages``, ``tasks``, ``live_worker_dispatches``,
and best-effort ``learning_proposals``.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import asyncpg

from . import bot_sessions as db_bot_sessions
from . import inbound_bus_and_learning as db_inbound
from .connection import _connection, get_pool

logger = logging.getLogger(__name__)

VALID_TARGET_MODES = frozenset({"existing_session", "new_session"})
VALID_ROUTE_KINDS = frozenset({
    "auto_route",
    "transfer",
    "consult",
    "manual_reroute",
    "reassigned",
    "recalled",
})
VALID_STATES = frozenset({"proposed", "routed", "rerouted", "recalled", "needs_you"})

MAX_DIRECTORY_TOTAL_LIMIT = 24
MAX_HANDOFF_EXCERPT_MESSAGES = 12
MAX_HANDOFF_MESSAGE_CHARS = 320
MAX_HANDOFF_BRIEF_CHARS = 3600

_EVENT_COLUMNS = (
    "id, source_bot_id, source_session_key, source_message_id, "
    "from_bot_id, to_bot_id, target_session_key, target_mode, "
    "route_kind, confidence, hop_depth, visited_sessions, "
    "project_id, subject, brief, handoff_summary, candidates, "
    "state, rerouted_to_event_id, correlation_id, created_at, updated_at"
)


class _NullAsyncCtx:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_args: object) -> None:
        return None


def new_route_event_id() -> str:
    """Generate a stable ``sre-<16hex>`` identifier for a routing event."""
    return f"sre-{uuid.uuid4().hex[:16]}"


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _decode_json_list(raw: Any) -> list[Any]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return list(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return list(parsed) if isinstance(parsed, list) else []
        except ValueError:
            return []
    return []


def _serialize_event(record: asyncpg.Record | Mapping[str, Any]) -> dict[str, Any]:
    row = dict(record)
    return {
        "id": str(row["id"]),
        "source_bot_id": str(row["source_bot_id"]),
        "source_session_key": str(row["source_session_key"]),
        "source_message_id": str(row["source_message_id"]) if row.get("source_message_id") else None,
        "from_bot_id": str(row["from_bot_id"]),
        "to_bot_id": str(row["to_bot_id"]),
        "target_session_key": str(row["target_session_key"]),
        "target_mode": str(row["target_mode"]),
        "route_kind": str(row["route_kind"]),
        "confidence": float(row["confidence"]) if row.get("confidence") is not None else None,
        "hop_depth": int(row["hop_depth"]),
        "visited_sessions": _decode_json_list(row.get("visited_sessions")),
        "project_id": str(row["project_id"]) if row.get("project_id") else None,
        "subject": str(row.get("subject") or ""),
        "brief": str(row.get("brief") or ""),
        "handoff_summary": str(row["handoff_summary"]) if row.get("handoff_summary") is not None else None,
        "candidates": _decode_json_list(row.get("candidates")),
        "state": str(row["state"]),
        "rerouted_to_event_id": str(row["rerouted_to_event_id"]) if row.get("rerouted_to_event_id") else None,
        "correlation_id": str(row["correlation_id"]) if row.get("correlation_id") else None,
        "created_at": _stamp(row.get("created_at")),
        "updated_at": _stamp(row.get("updated_at")),
    }


async def create_route_event(
    *,
    source_bot_id: str,
    source_session_key: str,
    from_bot_id: str,
    to_bot_id: str,
    target_session_key: str,
    target_mode: str = "new_session",
    route_kind: str = "auto_route",
    confidence: float | None = None,
    hop_depth: int = 1,
    visited_sessions: Sequence[str] = (),
    project_id: str | None = None,
    subject: str = "",
    brief: str = "",
    handoff_summary: str | None = None,
    candidates: Sequence[Mapping[str, Any]] = (),
    state: str = "routed",
    source_message_id: str | None = None,
    rerouted_to_event_id: str | None = None,
    correlation_id: str | None = None,
    event_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Insert a typed ``session_route_events`` row and return its serialized view."""
    if target_mode not in VALID_TARGET_MODES:
        raise ValueError(f"invalid target_mode: {target_mode!r}")
    if route_kind not in VALID_ROUTE_KINDS:
        raise ValueError(f"invalid route_kind: {route_kind!r}")
    if state not in VALID_STATES:
        raise ValueError(f"invalid state: {state!r}")
    if type(hop_depth) is not int or not (0 <= hop_depth <= 3):
        raise ValueError(f"hop_depth must be an integer in 0..3, got {hop_depth!r}")

    eid = (event_id or "").strip() or new_route_event_id()
    conn = pool or get_pool()
    rec = await conn.fetchrow(
        f"""
        INSERT INTO session_route_events (
            id, source_bot_id, source_session_key, source_message_id,
            from_bot_id, to_bot_id, target_session_key, target_mode,
            route_kind, confidence, hop_depth, visited_sessions,
            project_id, subject, brief, handoff_summary, candidates,
            state, rerouted_to_event_id, correlation_id
        )
        VALUES (
            $1, $2, $3, $4,
            $5, $6, $7, $8,
            $9, $10, $11, $12::jsonb,
            $13, $14, $15, $16, $17::jsonb,
            $18, $19, $20
        )
        RETURNING {_EVENT_COLUMNS}
        """,
        eid,
        source_bot_id.strip(),
        source_session_key.strip(),
        source_message_id,
        from_bot_id.strip(),
        to_bot_id.strip(),
        target_session_key.strip(),
        target_mode,
        route_kind,
        float(confidence) if confidence is not None else None,
        hop_depth,
        json.dumps([str(item) for item in visited_sessions]),
        (project_id or "").strip() or None,
        (subject or "")[:240],
        (brief or "")[:8000],
        handoff_summary,
        json.dumps([dict(c) for c in candidates]),
        state,
        rerouted_to_event_id,
        correlation_id,
    )
    assert rec is not None
    return _serialize_event(rec)


async def get_route_event(
    event_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Fetch a single ``session_route_events`` row by id."""
    conn = pool or get_pool()
    rec = await conn.fetchrow(
        f"SELECT {_EVENT_COLUMNS} FROM session_route_events WHERE id = $1",
        event_id.strip(),
    )
    return None if rec is None else _serialize_event(rec)


async def list_route_events_for_session(
    *,
    bot_id: str | None = None,
    session_key: str | None = None,
    state: str | None = None,
    limit: int = 50,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """List routing events touching a Bot/Session (either as source or target), newest first."""
    if state is not None and state not in VALID_STATES:
        raise ValueError(f"invalid state filter: {state!r}")
    safe_limit = max(1, min(int(limit), 200))
    conn = pool or get_pool()
    clauses: list[str] = []
    args: list[Any] = []

    if bot_id and session_key:
        args.extend([bot_id.strip(), session_key.strip()])
        b_idx, s_idx = len(args) - 1, len(args)
        clauses.append(
            f"((source_bot_id = ${b_idx} AND source_session_key = ${s_idx}) "
            f"OR (to_bot_id = ${b_idx} AND target_session_key = ${s_idx}))"
        )
    elif bot_id:
        args.append(bot_id.strip())
        b_idx = len(args)
        clauses.append(f"(source_bot_id = ${b_idx} OR from_bot_id = ${b_idx} OR to_bot_id = ${b_idx})")
    elif session_key:
        args.append(session_key.strip())
        s_idx = len(args)
        clauses.append(f"(source_session_key = ${s_idx} OR target_session_key = ${s_idx})")

    if state is not None:
        args.append(state)
        clauses.append(f"state = ${len(args)}")

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    args.append(safe_limit)
    rows = await conn.fetch(
        f"SELECT {_EVENT_COLUMNS} FROM session_route_events {where} "
        f"ORDER BY created_at DESC, id DESC LIMIT ${len(args)}",
        *args,
    )
    return [_serialize_event(r) for r in rows]


async def mark_route_event_state(
    event_id: str,
    *,
    state: str,
    rerouted_to_event_id: str | None = None,
    handoff_summary: str | None = None,
    to_bot_id: str | None = None,
    target_session_key: str | None = None,
    target_mode: str | None = None,
    correlation_id: str | None = None,
    visited_sessions: Sequence[str] | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Transition the state and optional target metadata of an existing ``session_route_events`` row."""
    if state not in VALID_STATES:
        raise ValueError(f"invalid state: {state!r}")
    if target_mode is not None and target_mode not in VALID_TARGET_MODES:
        raise ValueError(f"invalid target_mode: {target_mode!r}")

    sets = ["state = $2", "updated_at = now()"]
    args: list[Any] = [event_id.strip(), state]

    def _add(col: str, val: Any, cast: str = "") -> None:
        args.append(val)
        sets.append(f"{col} = ${len(args)}{cast}")

    if rerouted_to_event_id is not None:
        _add("rerouted_to_event_id", rerouted_to_event_id)
    if handoff_summary is not None:
        _add("handoff_summary", handoff_summary)
    if to_bot_id is not None:
        _add("to_bot_id", to_bot_id.strip())
    if target_session_key is not None:
        _add("target_session_key", target_session_key.strip())
    if target_mode is not None:
        _add("target_mode", target_mode)
    if correlation_id is not None:
        _add("correlation_id", correlation_id)
    if visited_sessions is not None:
        _add("visited_sessions", json.dumps([str(item) for item in visited_sessions]), "::jsonb")

    conn = pool or get_pool()
    rec = await conn.fetchrow(
        f"UPDATE session_route_events SET {', '.join(sets)} WHERE id = $1 RETURNING {_EVENT_COLUMNS}",
        *args,
    )
    return None if rec is None else _serialize_event(rec)


async def claim_route_event_for_confirm(
    event_id: str,
    *,
    to_bot_id: str,
    target_session_key: str,
    target_mode: str,
    correlation_id: str,
    visited_sessions: Sequence[str] | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Atomically claim a pending ``proposed`` or ``needs_you`` route event for delivery.

    Uses ``correlation_id IS NULL`` as the in-flight claim guard so concurrent confirmations
    on the same event cannot both proceed to create sessions or publish duplicate messages.
    Returns the claimed row if this caller won, or ``None`` if already claimed or settled.
    """
    if target_mode not in VALID_TARGET_MODES:
        raise ValueError(f"invalid target_mode: {target_mode!r}")
    corr = correlation_id.strip()
    if not corr:
        raise ValueError("correlation_id must be non-empty")

    sets = [
        "to_bot_id = $2",
        "target_session_key = $3",
        "target_mode = $4",
        "correlation_id = $5",
        "updated_at = now()",
    ]
    args: list[Any] = [
        event_id.strip(),
        to_bot_id.strip(),
        target_session_key.strip(),
        target_mode,
        corr,
    ]
    if visited_sessions is not None:
        args.append(json.dumps([str(item) for item in visited_sessions]))
        sets.append(f"visited_sessions = ${len(args)}::jsonb")

    conn = pool or get_pool()
    rec = await conn.fetchrow(
        f"""
        UPDATE session_route_events
        SET {', '.join(sets)}
        WHERE id = $1
          AND state IN ('proposed', 'needs_you')
          AND correlation_id IS NULL
        RETURNING {_EVENT_COLUMNS}
        """,
        *args,
    )
    return None if rec is None else _serialize_event(rec)


async def finalize_route_event_delivery(
    event_id: str,
    *,
    correlation_id: str,
    to_bot_id: str | None = None,
    target_session_key: str | None = None,
    target_mode: str | None = None,
    visited_sessions: Sequence[str] | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Transition a claimed pending route event to ``routed`` after delivery succeeds."""
    if target_mode is not None and target_mode not in VALID_TARGET_MODES:
        raise ValueError(f"invalid target_mode: {target_mode!r}")
    sets = ["state = 'routed'", "updated_at = now()"]
    args: list[Any] = [event_id.strip(), correlation_id.strip()]

    def _add(col: str, val: Any, cast: str = "") -> None:
        args.append(val)
        sets.append(f"{col} = ${len(args)}{cast}")

    if to_bot_id is not None:
        _add("to_bot_id", to_bot_id.strip())
    if target_session_key is not None:
        _add("target_session_key", target_session_key.strip())
    if target_mode is not None:
        _add("target_mode", target_mode)
    if visited_sessions is not None:
        _add("visited_sessions", json.dumps([str(item) for item in visited_sessions]), "::jsonb")

    conn = pool or get_pool()
    rec = await conn.fetchrow(
        f"""
        UPDATE session_route_events
        SET {', '.join(sets)}
        WHERE id = $1
          AND state IN ('proposed', 'needs_you')
          AND correlation_id = $2
        RETURNING {_EVENT_COLUMNS}
        """,
        *args,
    )
    return None if rec is None else _serialize_event(rec)


async def release_route_event_claim(
    event_id: str,
    *,
    correlation_id: str,
    state: str | None = None,
    target_session_key: str | None = None,
    target_mode: str | None = None,
    handoff_summary: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Release an in-flight claim after delivery fails so a retry can resume safely."""
    if state is not None and state not in ("proposed", "needs_you"):
        raise ValueError(f"release state must be 'proposed' or 'needs_you', got {state!r}")
    if target_mode is not None and target_mode not in VALID_TARGET_MODES:
        raise ValueError(f"invalid target_mode: {target_mode!r}")

    sets = ["correlation_id = NULL", "updated_at = now()"]
    args: list[Any] = [event_id.strip(), correlation_id.strip()]

    def _add(col: str, val: Any) -> None:
        args.append(val)
        sets.append(f"{col} = ${len(args)}")

    if state is not None:
        _add("state", state)
    if target_session_key is not None:
        _add("target_session_key", target_session_key.strip())
    if target_mode is not None:
        _add("target_mode", target_mode)
    if handoff_summary is not None:
        _add("handoff_summary", handoff_summary)

    conn = pool or get_pool()
    rec = await conn.fetchrow(
        f"""
        UPDATE session_route_events
        SET {', '.join(sets)}
        WHERE id = $1
          AND state IN ('proposed', 'needs_you')
          AND correlation_id = $2
        RETURNING {_EVENT_COLUMNS}
        """,
        *args,
    )
    return None if rec is None else _serialize_event(rec)


async def find_route_event_by_source_message(
    *,
    source_bot_id: str,
    source_session_key: str,
    source_message_id: str,
    to_bot_id: str,
    subject: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Find the most recent route event created for the same source turn message and target bot."""
    msg_id = (source_message_id or "").strip()
    if not msg_id:
        return None
    conn = pool or get_pool()
    args: list[Any] = [
        source_bot_id.strip(),
        source_session_key.strip(),
        msg_id,
        to_bot_id.strip(),
    ]
    subject_clause = ""
    if subject is not None:
        args.append(subject[:240])
        subject_clause = f"AND subject = ${len(args)}"
    rec = await conn.fetchrow(
        f"""
        SELECT {_EVENT_COLUMNS}
        FROM session_route_events
        WHERE source_bot_id = $1
          AND source_session_key = $2
          AND source_message_id = $3
          AND to_bot_id = $4
          {subject_clause}
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        *args,
    )
    return None if rec is None else _serialize_event(rec)


async def list_active_session_directory(
    *,
    exclude_bot_id: str | None = None,
    limit_per_bot: int = 4,
    total_limit: int = MAX_DIRECTORY_TOTAL_LIMIT,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """Bounded cross-Bot directory of active sessions (max ``<= 24`` total) for LLM routing injection."""
    safe_per_bot = max(1, min(int(limit_per_bot), 10))
    safe_total = max(1, min(int(total_limit), MAX_DIRECTORY_TOTAL_LIMIT))
    conn = pool or get_pool()

    exclude_clean = (exclude_bot_id or "").strip() or None
    rows = await conn.fetch(
        """
        WITH ranked AS (
            SELECT
                ms.manager_id,
                COALESCE(m.name, ms.manager_id) AS bot_name,
                ms.session_key,
                ms.kind,
                ms.channel_id,
                ms.chat,
                COALESCE(NULLIF(btrim(ms.title), ''), NULLIF(btrim(t.title), ''), ms.legacy_task_id, ms.chat) AS title,
                ms.project_id,
                p.name AS project_name,
                ms.legacy_task_id,
                ms.last_active_at,
                ROW_NUMBER() OVER (
                    PARTITION BY ms.manager_id
                    ORDER BY ms.last_active_at DESC, ms.session_key DESC
                ) AS rn
            FROM manager_sessions ms
            LEFT JOIN managers m ON m.id = ms.manager_id
            LEFT JOIN projects p ON p.id = ms.project_id
            LEFT JOIN tasks t ON t.id = ms.legacy_task_id
            WHERE ms.lifecycle_state = 'active'
              AND ms.retired_at IS NULL
              AND ms.kind IN ('workspace', 'task', 'operator')
              AND (m.id IS NULL OR m.enabled IS TRUE)
              AND ($1::text IS NULL OR ms.manager_id <> $1)
        )
        SELECT
            manager_id, bot_name, session_key, kind, channel_id, chat,
            title, project_id, project_name, legacy_task_id, last_active_at
        FROM ranked
        WHERE rn <= $2
        ORDER BY last_active_at DESC, manager_id ASC, session_key ASC
        LIMIT $3
        """,
        exclude_clean,
        safe_per_bot,
        safe_total,
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        legacy_tid = str(row["legacy_task_id"]) if row.get("legacy_task_id") else None
        chat_sid = db_bot_sessions.chat_thread_id_for_session(
            str(row["kind"]),
            str(row["channel_id"]),
            str(row["chat"]),
            legacy_tid,
        )
        items.append({
            "bot_id": str(row["manager_id"]),
            "bot_name": str(row["bot_name"]),
            "session_key": str(row["session_key"]),
            "chat_session_id": chat_sid,
            "kind": str(row["kind"]),
            "title": str(row["title"] or row["session_key"])[:120],
            "project_id": str(row["project_id"]) if row.get("project_id") else None,
            "project_name": str(row["project_name"]) if row.get("project_name") else None,
            "legacy_task_id": legacy_tid,
            "last_active_at": _stamp(row.get("last_active_at")),
        })
    return items


def _build_reassign_handoff_brief(
    *,
    from_bot_id: str,
    to_bot_id: str,
    session_key: str,
    chat_session_id: str,
    title: str,
    handoff_summary: str | None,
    recent_messages: Sequence[Mapping[str, Any]],
) -> str:
    """Build a structured cross-runtime handoff brief preserving context without leaking provider session IDs."""
    lines = [
        "[SESSION OWNERSHIP TRANSFER HANDOFF]",
        f"Session `{session_key}` (title: {title or session_key}) was transferred from Bot `{from_bot_id}` to `{to_bot_id}`.",
        f"Full visible chat history remains preserved in thread `{chat_session_id}`.",
    ]
    cleaned_summary = (handoff_summary or "").strip()
    if cleaned_summary:
        lines.extend(["", "Operator Handoff Summary:", cleaned_summary[:1200]])
    if recent_messages:
        lines.extend(["", "Recent Conversation Excerpt:"])
        for msg in recent_messages:
            role = str(msg.get("role") or "user")
            content = " ".join(str(msg.get("content") or "").split())
            if not content:
                continue
            if len(content) > MAX_HANDOFF_MESSAGE_CHARS:
                content = content[: MAX_HANDOFF_MESSAGE_CHARS - 1] + "…"
            lines.append(f"- [{role}]: {content}")
    brief = "\n".join(lines)
    if len(brief) > MAX_HANDOFF_BRIEF_CHARS:
        brief = brief[: MAX_HANDOFF_BRIEF_CHARS - 1] + "…"
    return brief


def routing_correction_tag(from_bot_id: str, to_bot_id: str, project_id: str | None = None) -> str:
    """Build a stable pattern tag for routing correction deduplication and Rule-of-Three synthesis."""
    base = f"routing_correction:{from_bot_id.strip()}->{to_bot_id.strip()}"
    clean_project = (project_id or "").strip()
    return f"{base}:project:{clean_project}" if clean_project else base


def _dedupe_recent_texts(values: Sequence[Any], *, limit: int = 5, max_chars: int = 120) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in values:
        text = " ".join(str(raw or "").split()).strip()
        if not text:
            continue
        clipped = text[:max_chars]
        key = clipped.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(clipped)
        if len(result) >= limit:
            break
    return result


def _build_suggested_routing_hint(
    *,
    from_bot_id: str,
    to_bot_id: str,
    project_id: str | None,
    sample_subjects: Sequence[str],
) -> str:
    scope = f"project {project_id} " if project_id else ""
    if sample_subjects:
        topics = ", ".join(sample_subjects[:3])
        return (
            f"Prefer routing {scope}requests matching topics like [{topics}] directly to "
            f"{to_bot_id} instead of {from_bot_id}."
        )
    return f"Prefer routing this {scope}request pattern directly to {to_bot_id} instead of {from_bot_id}."


async def record_routing_correction_learning(
    *,
    from_bot_id: str,
    to_bot_id: str,
    subject: str = "",
    reason: str = "",
    session_key: str = "",
    project_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Best-effort upsert of a deduplicated routing correction proposal with Rule-of-Three synthesis."""
    src = (from_bot_id or "").strip()
    dst = (to_bot_id or "").strip()
    clean_project_id = (project_id or "").strip() or None
    pattern_tag = routing_correction_tag(src, dst, clean_project_id)
    cleaned_subject = " ".join((subject or "").split()).strip()
    cleaned_reason = (reason or "Operator corrected Bot assignment").strip()

    try:
        conn = pool or get_pool()
        history_rows = await conn.fetch(
            """
            SELECT subject, brief, handoff_summary
            FROM session_route_events
            WHERE from_bot_id = $1
              AND to_bot_id = $2
              AND (route_kind IN ('reassigned', 'manual_reroute') OR state = 'rerouted')
              AND ($3::text IS NULL OR project_id = $3)
            ORDER BY created_at DESC, id DESC
            LIMIT 50
            """,
            src,
            dst,
            clean_project_id,
        )

        existing = await conn.fetchrow(
            """
            SELECT proposal_id, proposed_content
            FROM learning_proposals
            WHERE manager_id = 'manager'
              AND target_kind = 'routing_rule'
              AND target_ref = $1
              AND status = 'pending'
            ORDER BY updated_at DESC, proposal_id ASC
            LIMIT 1
            """,
            pattern_tag,
        )

        prev_count = 0
        prev_subjects: list[str] = []
        prev_reasons: list[str] = []
        if existing is not None:
            try:
                prev_payload = json.loads(str(existing["proposed_content"] or "{}"))
            except ValueError:
                prev_payload = {}
            if isinstance(prev_payload, dict):
                raw_count = prev_payload.get("occurrence_count")
                if isinstance(raw_count, int) and raw_count > 0:
                    prev_count = raw_count
                if isinstance(prev_payload.get("sample_subjects"), list):
                    prev_subjects = [str(item) for item in prev_payload["sample_subjects"]]
                if isinstance(prev_payload.get("sample_reasons"), list):
                    prev_reasons = [str(item) for item in prev_payload["sample_reasons"]]

        occurrence_count = max(len(history_rows), prev_count + 1, 1)
        rule_of_three_ready = occurrence_count >= 3

        sample_subjects = _dedupe_recent_texts(
            [cleaned_subject, *[row["subject"] for row in history_rows], *prev_subjects],
            limit=5,
            max_chars=120,
        )
        sample_reasons = _dedupe_recent_texts(
            [
                cleaned_reason,
                *[row["handoff_summary"] or row["brief"] for row in history_rows],
                *prev_reasons,
            ],
            limit=5,
            max_chars=200,
        )
        suggested_routing_hint = _build_suggested_routing_hint(
            from_bot_id=src,
            to_bot_id=dst,
            project_id=clean_project_id,
            sample_subjects=sample_subjects,
        )

        base_title = f"Routing correction: {src} -> {dst}"
        if cleaned_subject:
            base_title = f"{base_title} ({cleaned_subject[:60]})"
        title = f"[Rule of 3 · {occurrence_count}x] {base_title}" if rule_of_three_ready else base_title
        title = title[:180]

        rationale_parts = [cleaned_reason]
        if occurrence_count > 1:
            rationale_parts.append(f"Observed {occurrence_count} routing corrections for {pattern_tag}.")
        if sample_subjects:
            rationale_parts.append(f"Recent subjects: {'; '.join(sample_subjects[:5])}.")
        rationale = " ".join(rationale_parts)[:1000]

        proposed_content = json.dumps(
            {
                "tag": pattern_tag,
                "from_bot_id": src,
                "to_bot_id": dst,
                "project_id": clean_project_id,
                "session_key": session_key,
                "subject": cleaned_subject[:200],
                "occurrence_count": occurrence_count,
                "rule_of_three_ready": rule_of_three_ready,
                "sample_subjects": sample_subjects,
                "sample_reasons": sample_reasons,
                "reason": cleaned_reason[:500],
                "suggested_routing_hint": suggested_routing_hint,
            },
            ensure_ascii=False,
        )

        if existing is not None:
            updated = await conn.fetchrow(
                f"""
                UPDATE learning_proposals
                SET title = $2,
                    rationale = $3,
                    proposed_content = $4,
                    updated_at = now()
                WHERE proposal_id = $1
                RETURNING {db_inbound._PROPOSAL_COLUMNS}
                """,
                existing["proposal_id"],
                title,
                rationale,
                proposed_content,
            )
            if updated is not None:
                return db_inbound._proposal_dict(updated)

        return await db_inbound.create_learning_proposal(
            manager_id="manager",
            target_kind="routing_rule",
            target_ref=pattern_tag,
            title=title,
            rationale=rationale,
            proposed_content=proposed_content,
            status="pending",
            pool=conn,
        )
    except Exception:
        logger.debug("best-effort routing correction learning proposal skipped", exc_info=True)
        return None


async def reassign_session_owner(
    *,
    from_bot_id: str,
    session_key: str,
    to_bot_id: str,
    handoff_summary: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Transfer a live Bot Session from ``from_bot_id`` to ``to_bot_id``.

    - Preserves 100% of visible ``chat_messages`` by updating ``chat_threads.manager_id = to_bot_id``.
    - Moves the ``manager_sessions`` row to ``(to_bot_id, session_key)``, clearing provider
      ``session_id``/``runtime_type``/``profile_id``/``provider_id`` and writing a structured
      ``pending_handoff`` brief so ``to_bot_id`` starts cleanly on its own Runtime/Model Profile.
    - Updates ``tasks.manager_id`` (if ``legacy_task_id`` is set) and ``live_worker_dispatches.manager_id``.
    - Records a ``reassigned`` ``session_route_events`` row and a best-effort learning proposal.
    """
    src = (from_bot_id or "").strip()
    dst = (to_bot_id or "").strip()
    skey = (session_key or "").strip()
    if not src or not dst or not skey:
        raise ValueError("from_bot_id, session_key, and to_bot_id are required")
    if src == dst:
        raise ValueError("to_bot_id must differ from from_bot_id")

    conn = pool or get_pool()
    async with _connection(conn) as db_conn:
        own = not db_conn.is_in_transaction()
        async with db_conn.transaction() if own else _NullAsyncCtx():
            existing = await db_conn.fetchrow(
                """
                SELECT manager_id, session_key, kind, channel_id, chat, title,
                       project_id, legacy_task_id
                FROM manager_sessions
                WHERE manager_id = $1 AND session_key = $2
                FOR UPDATE
                """,
                src,
                skey,
            )
            if existing is None:
                raise LookupError(f"bot session ({src!r}, {skey!r}) not found")

            collision = await db_conn.fetchval(
                "SELECT 1 FROM manager_sessions WHERE manager_id = $1 AND session_key = $2",
                dst,
                skey,
            )
            if collision is not None:
                raise ValueError(f"target bot {dst!r} already owns session {skey!r}")

            kind = str(existing["kind"])
            channel_id = str(existing["channel_id"])
            chat = str(existing["chat"])
            legacy_tid = str(existing["legacy_task_id"]) if existing.get("legacy_task_id") else None
            title = str(existing.get("title") or legacy_tid or chat)
            project_id = str(existing["project_id"]) if existing.get("project_id") else None
            chat_session_id = db_bot_sessions.chat_thread_id_for_session(kind, channel_id, chat, legacy_tid)

            msg_rows = await db_conn.fetch(
                """
                SELECT role, content, created_at FROM (
                    SELECT id, role, content, created_at
                    FROM chat_messages
                    WHERE session_id = $1
                    ORDER BY id DESC
                    LIMIT $2
                ) sub
                ORDER BY id ASC
                """,
                chat_session_id,
                MAX_HANDOFF_EXCERPT_MESSAGES,
            )
            handoff_brief = _build_reassign_handoff_brief(
                from_bot_id=src,
                to_bot_id=dst,
                session_key=skey,
                chat_session_id=chat_session_id,
                title=title,
                handoff_summary=handoff_summary,
                recent_messages=[dict(r) for r in msg_rows],
            )

            await db_conn.execute(
                """
                UPDATE manager_sessions
                SET manager_id = $3,
                    session_id = NULL,
                    runtime_type = NULL,
                    profile_id = NULL,
                    provider_id = NULL,
                    clean_start = false,
                    pending_handoff = $4,
                    last_active_at = now()
                WHERE manager_id = $1 AND session_key = $2
                """,
                src,
                skey,
                dst,
                handoff_brief,
            )

            await db_conn.execute(
                """
                INSERT INTO chat_threads (session_id, manager_id, client_id)
                VALUES ($1, $2, NULL)
                ON CONFLICT (session_id) DO UPDATE SET manager_id = EXCLUDED.manager_id
                """,
                chat_session_id,
                dst,
            )

            if kind == "operator":
                await db_conn.execute(
                    """
                    UPDATE operator_sessions
                    SET manager_id = $3
                    WHERE manager_id = $1 AND thread_id = $2
                      AND NOT EXISTS (
                          SELECT 1 FROM operator_sessions
                          WHERE manager_id = $3 AND thread_id = $2
                      )
                    """,
                    src,
                    chat,
                    dst,
                )

            if legacy_tid:
                await db_conn.execute(
                    "UPDATE tasks SET manager_id = $2, updated_at = now() WHERE id = $1",
                    legacy_tid,
                    dst,
                )

            await db_conn.execute(
                """
                UPDATE live_worker_dispatches
                SET manager_id = $3, updated_at = now()
                WHERE (manager_id = $1 AND coordinator_session_key = $2)
                   OR ($4::text IS NOT NULL AND task_id = $4)
                """,
                src,
                skey,
                dst,
                legacy_tid,
            )

            route_event = await create_route_event(
                source_bot_id=src,
                source_session_key=skey,
                from_bot_id=src,
                to_bot_id=dst,
                target_session_key=skey,
                target_mode="existing_session",
                route_kind="reassigned",
                confidence=1.0,
                hop_depth=0,
                visited_sessions=[f"{src}:{skey}", f"{dst}:{skey}"],
                project_id=project_id,
                subject=title,
                brief=handoff_summary or f"Transferred session {skey} from {src} to {dst}",
                handoff_summary=handoff_brief,
                state="routed",
                pool=db_conn,
            )

    updated_session = await db_bot_sessions.get_session(bot_id=dst, session_key=skey, pool=conn)
    learning_tag = f"routing_correction:{src}->{dst}"
    proposal = await record_routing_correction_learning(
        from_bot_id=src,
        to_bot_id=dst,
        subject=title,
        reason=handoff_summary or f"Transferred session {skey} from {src} to {dst}",
        session_key=skey,
        project_id=project_id,
        pool=conn,
    )
    return {
        "session": updated_session,
        "route_event": route_event,
        "chat_session_id": chat_session_id,
        "handoff_brief": handoff_brief,
        "learning_tag": learning_tag,
        "learning_proposal_id": proposal["proposal_id"] if proposal else None,
    }
