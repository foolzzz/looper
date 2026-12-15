"""Database storage helpers for Unified InboundEvent Bus & Self-Learning (migration 2720).

Pure DB layer (never imports ``looper.agents``). Persists deduplicated inbound
event audit entries and Diff-gated learning proposals, and supports atomic
playbook application on operator approval.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .connection import get_pool

VALID_SOURCE_KINDS = frozenset({
    "channel",
    "webhook",
    "github",
    "schedule",
    "message_stream",
})
VALID_EVENT_DECISIONS = frozenset({
    "dispatched",
    "deduped",
    "self_loop_ignored",
    "bot_filtered",
    "human_takeover_paused",
    "unmatched",
})
VALID_PROPOSAL_TARGET_KINDS = frozenset({
    "playbook",
    "knowledge_note",
    "routing_rule",
})
VALID_PROPOSAL_STATUSES = frozenset({
    "pending",
    "approved",
    "rejected",
    "applied",
})
VALID_STAKES_LEVELS = frozenset({"low", "medium", "high", "critical"})

_EVENT_COLUMNS = (
    "event_id, dedupe_key, source_kind, source_ref, subject_key, author_id, "
    "is_self_bot, routed_manager_id, watch_id, decision, payload_summary_json, created_at"
)
_PROPOSAL_COLUMNS = (
    "proposal_id, manager_id, target_kind, target_ref, title, rationale, "
    "base_sha256, proposed_diff, proposed_content, status, reviewer_note, "
    "created_at, updated_at"
)
_PLAYBOOK_COLUMNS = (
    "playbook_id, manager_id, slug, title, trigger_keywords_json, sop_markdown, "
    "required_tools_json, stakes_level, enabled, version, updated_at"
)


def _decode_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _event_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    summary = _decode_json(data.pop("payload_summary_json", None), {})
    data["payload_summary"] = summary if isinstance(summary, dict) else {}
    data["is_self_bot"] = bool(data.get("is_self_bot", False))
    data["created_at"] = _iso(data.get("created_at"))
    return data


def _proposal_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["created_at"] = _iso(data.get("created_at"))
    data["updated_at"] = _iso(data.get("updated_at"))
    return data


def _playbook_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    keywords = _decode_json(data.pop("trigger_keywords_json", None), [])
    tools = _decode_json(data.pop("required_tools_json", None), [])
    data["trigger_keywords"] = [str(item) for item in keywords] if isinstance(keywords, list) else []
    data["required_tools"] = [str(item) for item in tools] if isinstance(tools, list) else []
    data["enabled"] = bool(data.get("enabled", True))
    data["version"] = int(data.get("version", 1))
    data["updated_at"] = _iso(data.get("updated_at"))
    return data


# --- Inbound Event Log ---


async def get_inbound_event_by_dedupe_key(
    dedupe_key: str,
    *,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_EVENT_COLUMNS} FROM inbound_event_log WHERE dedupe_key = $1",
        dedupe_key,
    )
    return _event_dict(row) if row is not None else None


async def get_inbound_event(
    event_id: str,
    *,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_EVENT_COLUMNS} FROM inbound_event_log WHERE event_id = $1",
        event_id,
    )
    return _event_dict(row) if row is not None else None


async def record_inbound_event(
    *,
    dedupe_key: str,
    source_kind: str,
    source_ref: str = "",
    subject_key: str = "",
    author_id: str = "",
    is_self_bot: bool = False,
    routed_manager_id: str | None = None,
    watch_id: str | None = None,
    decision: str = "dispatched",
    payload_summary: Mapping[str, Any] | None = None,
    event_id: str | None = None,
    pool=None,
) -> tuple[dict[str, Any], bool]:
    """Insert an inbound event log row idempotently by ``dedupe_key``.

    Returns ``(row_dict, inserted)`` where ``inserted`` is ``False`` if an
    earlier event with the same ``dedupe_key`` already exists.
    """
    if source_kind not in VALID_SOURCE_KINDS:
        raise ValueError(f"unsupported source_kind: {source_kind!r}")
    if decision not in VALID_EVENT_DECISIONS:
        raise ValueError(f"unsupported decision: {decision!r}")
    cleaned_dedupe = (dedupe_key or "").strip()
    if not cleaned_dedupe:
        raise ValueError("dedupe_key must be non-empty")

    pool = pool or get_pool()
    eid = (event_id or "").strip() or f"iev-{uuid.uuid4().hex[:12]}"
    summary_json = json.dumps(dict(payload_summary or {}), ensure_ascii=False)
    row = await pool.fetchrow(
        f"""
        INSERT INTO inbound_event_log (
            event_id, dedupe_key, source_kind, source_ref, subject_key,
            author_id, is_self_bot, routed_manager_id, watch_id, decision,
            payload_summary_json
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb)
        ON CONFLICT (dedupe_key) DO NOTHING
        RETURNING {_EVENT_COLUMNS}
        """,
        eid,
        cleaned_dedupe,
        source_kind,
        source_ref,
        subject_key,
        author_id,
        bool(is_self_bot),
        routed_manager_id,
        watch_id,
        decision,
        summary_json,
    )
    if row is not None:
        return _event_dict(row), True
    existing = await get_inbound_event_by_dedupe_key(cleaned_dedupe, pool=pool)
    if existing is None:
        raise RuntimeError(f"inbound event dedupe conflict for {cleaned_dedupe!r} without stored row")
    return existing, False


async def list_inbound_events(
    manager_id: str | None = None,
    *,
    source_kind: str | None = None,
    decision: str | None = None,
    subject_key: str | None = None,
    limit: int = 50,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if manager_id is not None:
        params.append(manager_id)
        clauses.append(f"routed_manager_id = ${len(params)}")
    if source_kind is not None:
        if source_kind not in VALID_SOURCE_KINDS:
            raise ValueError(f"unsupported source_kind: {source_kind!r}")
        params.append(source_kind)
        clauses.append(f"source_kind = ${len(params)}")
    if decision is not None:
        if decision not in VALID_EVENT_DECISIONS:
            raise ValueError(f"unsupported decision: {decision!r}")
        params.append(decision)
        clauses.append(f"decision = ${len(params)}")
    if subject_key is not None:
        params.append(subject_key)
        clauses.append(f"subject_key = ${len(params)}")
    bounded_limit = max(1, min(int(limit), 200))
    params.append(bounded_limit)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"SELECT {_EVENT_COLUMNS} FROM inbound_event_log {where} "
        f"ORDER BY created_at DESC, event_id ASC LIMIT ${len(params)}",
        *params,
    )
    return [_event_dict(row) for row in rows]


# --- Learning Proposals ---


async def create_learning_proposal(
    *,
    manager_id: str,
    target_kind: str,
    target_ref: str,
    title: str,
    rationale: str = "",
    base_sha256: str = "",
    proposed_diff: str = "",
    proposed_content: str = "",
    status: str = "pending",
    reviewer_note: str = "",
    proposal_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    if target_kind not in VALID_PROPOSAL_TARGET_KINDS:
        raise ValueError(f"unsupported target_kind: {target_kind!r}")
    if status not in VALID_PROPOSAL_STATUSES:
        raise ValueError(f"unsupported status: {status!r}")
    pool = pool or get_pool()
    pid = (proposal_id or "").strip() or f"lp-{uuid.uuid4().hex[:12]}"
    row = await pool.fetchrow(
        f"""
        INSERT INTO learning_proposals (
            proposal_id, manager_id, target_kind, target_ref, title, rationale,
            base_sha256, proposed_diff, proposed_content, status, reviewer_note
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
        RETURNING {_PROPOSAL_COLUMNS}
        """,
        pid,
        manager_id,
        target_kind,
        target_ref,
        title,
        rationale,
        base_sha256,
        proposed_diff,
        proposed_content,
        status,
        reviewer_note,
    )
    return _proposal_dict(row)


async def get_learning_proposal(
    proposal_id: str,
    *,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_PROPOSAL_COLUMNS} FROM learning_proposals WHERE proposal_id = $1",
        proposal_id,
    )
    return _proposal_dict(row) if row is not None else None


async def list_learning_proposals(
    manager_id: str | None = None,
    *,
    target_kind: str | None = None,
    status: str | None = None,
    limit: int = 100,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if manager_id is not None:
        params.append(manager_id)
        clauses.append(f"manager_id = ${len(params)}")
    if target_kind is not None:
        if target_kind not in VALID_PROPOSAL_TARGET_KINDS:
            raise ValueError(f"unsupported target_kind: {target_kind!r}")
        params.append(target_kind)
        clauses.append(f"target_kind = ${len(params)}")
    if status is not None:
        if status not in VALID_PROPOSAL_STATUSES:
            raise ValueError(f"unsupported status: {status!r}")
        params.append(status)
        clauses.append(f"status = ${len(params)}")
    bounded_limit = max(1, min(int(limit), 200))
    params.append(bounded_limit)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"SELECT {_PROPOSAL_COLUMNS} FROM learning_proposals {where} "
        f"ORDER BY updated_at DESC, proposal_id ASC LIMIT ${len(params)}",
        *params,
    )
    return [_proposal_dict(row) for row in rows]


async def update_learning_proposal_status(
    proposal_id: str,
    *,
    status: str,
    reviewer_note: str | None = None,
    pool=None,
) -> dict[str, Any] | None:
    if status not in VALID_PROPOSAL_STATUSES:
        raise ValueError(f"unsupported status: {status!r}")
    pool = pool or get_pool()
    if reviewer_note is None:
        row = await pool.fetchrow(
            f"""
            UPDATE learning_proposals
            SET status = $2, updated_at = now()
            WHERE proposal_id = $1
            RETURNING {_PROPOSAL_COLUMNS}
            """,
            proposal_id,
            status,
        )
    else:
        row = await pool.fetchrow(
            f"""
            UPDATE learning_proposals
            SET status = $2, reviewer_note = $3, updated_at = now()
            WHERE proposal_id = $1
            RETURNING {_PROPOSAL_COLUMNS}
            """,
            proposal_id,
            status,
            reviewer_note,
        )
    return _proposal_dict(row) if row is not None else None


async def find_playbook_for_proposal(
    manager_id: str,
    target_ref: str,
    *,
    pool=None,
) -> dict[str, Any] | None:
    """Resolve a Playbook referenced by ``slug`` or ``playbook_id`` for ``manager_id``."""
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        SELECT {_PLAYBOOK_COLUMNS}
        FROM manager_playbooks
        WHERE manager_id = $1 AND (slug = $2 OR playbook_id = $2)
        LIMIT 1
        """,
        manager_id,
        target_ref,
    )
    return _playbook_dict(row) if row is not None else None


async def _apply_playbook_in_conn(
    conn,
    *,
    proposal_id: str,
    manager_id: str,
    slug: str,
    title: str,
    sop_markdown: str,
    trigger_keywords: Sequence[str],
    required_tools: Sequence[str],
    stakes_level: str,
    enabled: bool,
    reviewer_note: str,
    playbook_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    pid = (playbook_id or "").strip() or f"pb-{uuid.uuid4().hex[:12]}"
    kw_json = json.dumps([str(k).strip() for k in trigger_keywords if str(k).strip()], ensure_ascii=False)
    tools_json = json.dumps([str(t).strip() for t in required_tools if str(t).strip()], ensure_ascii=False)
    pb_row = await conn.fetchrow(
        f"""
        INSERT INTO manager_playbooks (
            playbook_id, manager_id, slug, title, trigger_keywords_json,
            sop_markdown, required_tools_json, stakes_level, enabled, version
        )
        VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7::jsonb, $8, $9, 1)
        ON CONFLICT (manager_id, slug) DO UPDATE SET
            title = EXCLUDED.title,
            sop_markdown = EXCLUDED.sop_markdown,
            trigger_keywords_json = EXCLUDED.trigger_keywords_json,
            required_tools_json = EXCLUDED.required_tools_json,
            stakes_level = EXCLUDED.stakes_level,
            enabled = EXCLUDED.enabled,
            version = manager_playbooks.version + 1,
            updated_at = now()
        RETURNING {_PLAYBOOK_COLUMNS}
        """,
        pid,
        manager_id,
        slug,
        title,
        kw_json,
        sop_markdown,
        tools_json,
        stakes_level,
        bool(enabled),
    )
    prop_row = await conn.fetchrow(
        f"""
        UPDATE learning_proposals
        SET status = 'applied', reviewer_note = $2, updated_at = now()
        WHERE proposal_id = $1
        RETURNING {_PROPOSAL_COLUMNS}
        """,
        proposal_id,
        reviewer_note,
    )
    if prop_row is None:
        raise LookupError(f"learning proposal {proposal_id!r} not found")
    return _proposal_dict(prop_row), _playbook_dict(pb_row)


async def apply_playbook_proposal_atomically(
    proposal_id: str,
    *,
    manager_id: str,
    slug: str,
    title: str,
    sop_markdown: str,
    trigger_keywords: Sequence[str] = (),
    required_tools: Sequence[str] = (),
    stakes_level: str = "medium",
    enabled: bool = True,
    reviewer_note: str = "",
    playbook_id: str | None = None,
    pool=None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Atomically upsert ``manager_playbooks`` (with version bump) and mark proposal ``applied``."""
    if stakes_level not in VALID_STAKES_LEVELS:
        raise ValueError(f"unsupported stakes_level: {stakes_level!r}")
    pool = pool or get_pool()
    kwargs = dict(
        proposal_id=proposal_id,
        manager_id=manager_id,
        slug=slug,
        title=title,
        sop_markdown=sop_markdown,
        trigger_keywords=trigger_keywords,
        required_tools=required_tools,
        stakes_level=stakes_level,
        enabled=enabled,
        reviewer_note=reviewer_note,
        playbook_id=playbook_id,
    )
    if hasattr(pool, "acquire"):
        async with pool.acquire() as conn:
            async with conn.transaction():
                return await _apply_playbook_in_conn(conn, **kwargs)
    return await _apply_playbook_in_conn(pool, **kwargs)
