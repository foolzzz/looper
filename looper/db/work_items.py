"""PostgreSQL persistence for unified Work Items, events, and polymorphic links (Migration 2840)."""

from __future__ import annotations

import base64
import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from .connection import get_pool


@asynccontextmanager
async def _tx_conn(
    *,
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> AsyncIterator[asyncpg.Connection]:
    """Reuse a caller-managed transaction connection, or acquire a connection and transaction."""
    if conn is not None:
        yield conn
        return
    db = pool or get_pool()
    async with db.acquire() as acquired, acquired.transaction():
        yield acquired

VALID_STATUSES: frozenset[str] = frozenset({
    "planned",
    "in_progress",
    "waiting",
    "needs_you",
    "done",
    "cancelled",
})
TERMINAL_STATUSES: frozenset[str] = frozenset({"done", "cancelled"})
ALLOWED_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "planned": frozenset({"in_progress", "waiting", "needs_you", "done", "cancelled"}),
    "in_progress": frozenset({"waiting", "needs_you", "done", "cancelled", "planned"}),
    "waiting": frozenset({"in_progress", "needs_you", "done", "cancelled"}),
    "needs_you": frozenset({"in_progress", "waiting", "done", "cancelled"}),
    "done": frozenset({"in_progress"}),
    "cancelled": frozenset({"planned"}),
}
VALID_PRIORITIES: frozenset[str] = frozenset({"low", "normal", "high", "urgent"})
VALID_SOURCE_KINDS: frozenset[str] = frozenset({
    "user_gate",
    "ledger",
    "attention",
    "automation",
    "watch_pr",
    "contract_gate",
    "manual",
})
VALID_WAKE_SOURCE_KINDS: frozenset[str] = frozenset({"automation", "watch", "webhook", "timer"})
VALID_VIAS: frozenset[str] = frozenset({"dashboard", "lark", "telegram", "cli", "api", "desktop", "ios", "system"})
VALID_TARGET_KINDS: frozenset[str] = frozenset({
    "task",
    "session",
    "worker_dispatch",
    "user_gate",
    "ledger",
    "pr",
    "automation",
    "watch",
    "change_package",
    "url",
    "bot_mail_thread",
    "bot_group_room",
})
VALID_RELATIONS: frozenset[str] = frozenset({"owns", "blocks", "blocked_by", "woken_by", "produced", "related"})

DEFAULT_WAITING_WAKE_TTL = timedelta(hours=72)
_ACTIVE_WATCH_STATES = ("watching", "triaging", "waiting_gate", "acting")


class WorkItemNotFound(LookupError):
    """Raised when a Work Item does not exist."""


class WorkItemConflict(RuntimeError):
    """Raised on optimistic-lock version mismatch or disallowed state transition."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "conflict",
        current_version: int | None = None,
        current_status: str | None = None,
        current_asks: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.current_version = current_version
        self.current_status = current_status
        self.current_asks = current_asks


class WorkItemValidationError(ValueError):
    """Raised on invalid input or missing wake source."""

    def __init__(self, message: str, *, reason: str = "invalid") -> None:
        super().__init__(message)
        self.reason = reason


def new_item_id() -> str:
    return f"wi_{secrets.token_hex(6)}"


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return default
    return value


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if value is not None else None


def _item_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "item_id": str(row["item_id"]),
        "title": str(row["title"]),
        "summary": str(row["summary"] or ""),
        "status": str(row["status"]),
        "priority": str(row["priority"]),
        "manager_id": str(row["manager_id"]),
        "project_id": row["project_id"],
        "session_key": row["session_key"],
        "worker_dispatch_id": row["worker_dispatch_id"],
        "source_kind": row["source_kind"],
        "source_ref": row["source_ref"],
        "asks": list(_json_loads(row["asks_json"], [])),
        "answers": list(_json_loads(row["answers_json"], [])),
        "needs_you_since": _iso(row["needs_you_since"]),
        "wake_source_kind": row["wake_source_kind"],
        "wake_source_id": row["wake_source_id"],
        "wake_at": _iso(row["wake_at"]),
        "wake_reason": str(row["wake_reason"] or ""),
        "wake_fired_at": _iso(row["wake_fired_at"]),
        "version": int(row["version"]),
        "created_by": str(row["created_by"] or "system"),
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "closed_at": _iso(row["closed_at"]),
    }


def _event_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "event_id": int(row["event_id"]),
        "item_id": str(row["item_id"]),
        "event_type": str(row["event_type"]),
        "actor_kind": str(row["actor_kind"]),
        "actor_id": str(row["actor_id"] or ""),
        "via": str(row["via"] or "api"),
        "from_status": row["from_status"],
        "to_status": row["to_status"],
        "payload": dict(_json_loads(row["payload_json"], {})),
        "created_at": _iso(row["created_at"]),
    }


def _link_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "link_id": int(row["link_id"]),
        "item_id": str(row["item_id"]),
        "target_kind": str(row["target_kind"]),
        "target_ref": str(row["target_ref"]),
        "relation": str(row["relation"]),
        "metadata": dict(_json_loads(row["metadata_json"], {})),
        "created_at": _iso(row["created_at"]),
    }


def _encode_cursor(updated_at: datetime, item_id: str) -> str:
    raw = json.dumps({"u": updated_at.isoformat(), "i": item_id}).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
        updated_at = datetime.fromisoformat(str(data["u"]))
        item_id = str(data["i"])
        if not item_id:
            raise ValueError("empty item_id")
        return updated_at, item_id
    except Exception as exc:
        raise WorkItemValidationError(f"invalid cursor: {exc}", reason="invalid_cursor") from None


async def _insert_event(
    conn: asyncpg.Connection,
    *,
    item_id: str,
    event_type: str,
    actor_kind: str = "system",
    actor_id: str = "",
    via: str = "api",
    from_status: str | None = None,
    to_status: str | None = None,
    payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    via_val = via if via in VALID_VIAS else "api"
    row = await conn.fetchrow(
        """
        INSERT INTO work_item_events
            (item_id, event_type, actor_kind, actor_id, via, from_status, to_status, payload_json)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
        RETURNING *
        """,
        item_id,
        event_type,
        actor_kind,
        actor_id,
        via_val,
        from_status,
        to_status,
        _json_dumps(dict(payload or {})),
    )
    return _event_row(row)


async def check_wake_source_active(
    wake_source_kind: str,
    wake_source_id: str | None,
    *,
    pool: asyncpg.Pool | None = None,
) -> bool:
    """Verify that an external wake source exists and is currently active/enabled."""
    if wake_source_kind == "timer":
        return True
    if not wake_source_id or not str(wake_source_id).strip():
        return False
    ref = str(wake_source_id).strip()
    db = pool or get_pool()
    if wake_source_kind == "watch":
        exists = await db.fetchval(
            "SELECT EXISTS (SELECT 1 FROM entity_watches WHERE watch_id = $1 AND state = ANY($2::text[]))",
            ref,
            list(_ACTIVE_WATCH_STATES),
        )
        return bool(exists)
    if wake_source_kind == "webhook":
        exists = await db.fetchval(
            "SELECT EXISTS (SELECT 1 FROM webhooks WHERE webhook_id = $1 AND enabled = true)",
            ref,
        )
        return bool(exists)
    if wake_source_kind == "automation":
        table_exists = await db.fetchval("SELECT to_regclass('automations') IS NOT NULL")
        if not table_exists:
            return False
        exists = await db.fetchval(
            "SELECT EXISTS (SELECT 1 FROM automations WHERE automation_id = $1 AND enabled = true)",
            ref,
        )
        return bool(exists)
    return False


async def find_active_by_source(
    source_kind: str,
    source_ref: str,
    *,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        """
        SELECT * FROM work_items
        WHERE source_kind = $1 AND source_ref = $2
          AND status NOT IN ('done', 'cancelled')
        LIMIT 1
        """,
        source_kind,
        source_ref,
    )
    return _item_row(row) if row is not None else None


async def create_item(
    *,
    title: str,
    summary: str = "",
    status: str = "planned",
    priority: str = "normal",
    manager_id: str = "manager",
    project_id: str | None = None,
    session_key: str | None = None,
    worker_dispatch_id: str | None = None,
    source_kind: str | None = None,
    source_ref: str | None = None,
    asks: Sequence[Mapping[str, Any]] = (),
    wake_source_kind: str | None = None,
    wake_source_id: str | None = None,
    wake_at: datetime | None = None,
    wake_reason: str = "",
    links: Sequence[Mapping[str, Any]] = (),
    created_by: str = "system",
    actor_kind: str = "system",
    actor_id: str = "",
    via: str = "api",
    idempotent_source: bool = False,
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create a Work Item (and optional initial links + created event).

    When ``idempotent_source=True`` and ``(source_kind, source_ref)`` already has an
    active (non-terminal) Work Item, updates or returns that existing item with
    ``created=False``.
    """
    now = datetime.now(timezone.utc)
    needs_you_since = now if status == "needs_you" else None
    closed_at = now if status in TERMINAL_STATUSES else None

    async with _tx_conn(conn=conn, pool=pool) as active_conn:
        if source_kind is not None and source_ref is not None:
            existing = await active_conn.fetchrow(
                """
                SELECT * FROM work_items
                WHERE source_kind = $1 AND source_ref = $2
                  AND status NOT IN ('done', 'cancelled')
                FOR UPDATE
                """,
                source_kind,
                source_ref,
            )
            if existing is not None:
                if not idempotent_source:
                    raise WorkItemConflict(
                        f"an active work item already exists for {source_kind}:{source_ref}",
                        reason="duplicate_active_source",
                        current_version=int(existing["version"]),
                        current_status=str(existing["status"]),
                    )
                updated = await active_conn.fetchrow(
                    """
                    UPDATE work_items
                    SET title = $2,
                        summary = $3,
                        status = $4,
                        priority = $5,
                        asks_json = CASE WHEN $6::jsonb <> '[]'::jsonb THEN $6::jsonb ELSE asks_json END,
                        needs_you_since = CASE WHEN $4 = 'needs_you' THEN COALESCE(needs_you_since, $7) ELSE needs_you_since END,
                        wake_source_kind = COALESCE($8, wake_source_kind),
                        wake_source_id = COALESCE($9, wake_source_id),
                        wake_at = COALESCE($10, wake_at),
                        wake_reason = CASE WHEN $11 <> '' THEN $11 ELSE wake_reason END,
                        version = version + 1,
                        updated_at = now()
                    WHERE item_id = $1
                    RETURNING *
                    """,
                    existing["item_id"],
                    title,
                    summary,
                    status,
                    priority,
                    _json_dumps(list(asks)),
                    needs_you_since,
                    wake_source_kind,
                    wake_source_id,
                    wake_at,
                    wake_reason,
                )
                await _insert_event(
                    active_conn,
                    item_id=str(existing["item_id"]),
                    event_type="synced_from_source",
                    actor_kind=actor_kind,
                    actor_id=actor_id,
                    via=via,
                    from_status=str(existing["status"]),
                    to_status=status,
                    payload={"source_kind": source_kind, "source_ref": source_ref},
                )
                return _item_row(updated), False

        item_id = new_item_id()
        try:
            async with active_conn.transaction():
                row = await active_conn.fetchrow(
                    """
                    INSERT INTO work_items (
                        item_id, title, summary, status, priority,
                        manager_id, project_id, session_key, worker_dispatch_id,
                        source_kind, source_ref,
                        asks_json, answers_json, needs_you_since,
                        wake_source_kind, wake_source_id, wake_at, wake_reason,
                        created_by, closed_at
                    )
                    VALUES (
                        $1, $2, $3, $4, $5,
                        $6, $7, $8, $9,
                        $10, $11,
                        $12::jsonb, '[]'::jsonb, $13,
                        $14, $15, $16, $17,
                        $18, $19
                    )
                    RETURNING *
                    """,
                    item_id,
                    title,
                    summary,
                    status,
                    priority,
                    manager_id,
                    project_id,
                    session_key,
                    worker_dispatch_id,
                    source_kind,
                    source_ref,
                    _json_dumps(list(asks)),
                    needs_you_since,
                    wake_source_kind,
                    wake_source_id,
                    wake_at,
                    wake_reason,
                    created_by,
                    closed_at,
                )
        except asyncpg.UniqueViolationError:
            existing = None
            if source_kind and source_ref:
                existing = await active_conn.fetchrow(
                    """
                    SELECT * FROM work_items
                    WHERE source_kind = $1 AND source_ref = $2
                      AND status NOT IN ('done', 'cancelled')
                    LIMIT 1
                    """,
                    source_kind,
                    source_ref,
                )
            if idempotent_source and existing is not None:
                return _item_row(existing), False
            raise WorkItemConflict(
                f"active work item conflict for {source_kind}:{source_ref}",
                reason="duplicate_active_source",
                current_version=int(existing["version"]) if existing is not None else None,
                current_status=str(existing["status"]) if existing is not None else None,
            ) from None

        await _insert_event(
            active_conn,
            item_id=item_id,
            event_type="created",
            actor_kind=actor_kind,
            actor_id=actor_id,
            via=via,
            from_status=None,
            to_status=status,
            payload={"priority": priority, "source_kind": source_kind, "source_ref": source_ref},
        )
        if status == "needs_you":
            await _insert_event(
                active_conn,
                item_id=item_id,
                event_type="asked",
                actor_kind=actor_kind,
                actor_id=actor_id,
                via=via,
                from_status=None,
                to_status="needs_you",
                payload={"asks_count": len(asks)},
            )
        elif status == "waiting":
            await _insert_event(
                active_conn,
                item_id=item_id,
                event_type="wake_scheduled",
                actor_kind=actor_kind,
                actor_id=actor_id,
                via=via,
                from_status=None,
                to_status="waiting",
                payload={
                    "wake_source_kind": wake_source_kind,
                    "wake_source_id": wake_source_id,
                    "wake_at": _iso(wake_at),
                    "wake_reason": wake_reason,
                },
            )

        for link in links:
            await active_conn.execute(
                """
                INSERT INTO work_item_links (item_id, target_kind, target_ref, relation, metadata_json)
                VALUES ($1, $2, $3, $4, $5::jsonb)
                ON CONFLICT (item_id, target_kind, target_ref, relation) DO NOTHING
                """,
                item_id,
                str(link["target_kind"]),
                str(link["target_ref"]).strip(),
                str(link.get("relation") or "related"),
                _json_dumps(dict(link.get("metadata") or {})),
            )

        return _item_row(row), True


async def get_item(
    item_id: str,
    *,
    include_events: bool = False,
    include_links: bool = False,
    events_limit: int = 100,
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    db = conn or pool or get_pool()
    row = await db.fetchrow("SELECT * FROM work_items WHERE item_id = $1", item_id)
    if row is None:
        raise WorkItemNotFound(f"work item not found: {item_id}")
    result: dict[str, Any] = {"item": _item_row(row)}
    if include_events:
        ev_rows = await db.fetch(
            "SELECT * FROM work_item_events WHERE item_id = $1 ORDER BY event_id DESC LIMIT $2",
            item_id,
            max(1, min(int(events_limit), 500)),
        )
        result["events"] = [_event_row(r) for r in ev_rows]
    if include_links:
        link_rows = await db.fetch(
            "SELECT * FROM work_item_links WHERE item_id = $1 ORDER BY link_id ASC",
            item_id,
        )
        result["links"] = [_link_row(r) for r in link_rows]
    return result


async def list_items(
    *,
    statuses: Sequence[str] | None = None,
    manager_id: str | None = None,
    project_id: str | None = None,
    needs_you_only: bool = False,
    limit: int = 50,
    cursor: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    db = pool or get_pool()
    clamped_limit = max(1, min(int(limit), 100))
    clauses = ["TRUE"]
    args: list[Any] = []

    if needs_you_only:
        clauses.append("status = 'needs_you'")
    elif statuses:
        args.append(list(statuses))
        clauses.append(f"status = ANY(${len(args)}::text[])")

    if manager_id:
        args.append(manager_id)
        clauses.append(f"manager_id = ${len(args)}")
    if project_id:
        args.append(project_id)
        clauses.append(f"project_id = ${len(args)}")

    base_where = " AND ".join(clauses)
    total = int(await db.fetchval(f"SELECT count(*) FROM work_items WHERE {base_where}", *args))

    page_clauses = list(clauses)
    page_args = list(args)
    if cursor:
        c_updated_at, c_item_id = _decode_cursor(cursor)
        page_args.extend([c_updated_at, c_item_id])
        page_clauses.append(f"(updated_at, item_id) < (${len(page_args) - 1}, ${len(page_args)})")

    page_args.append(clamped_limit + 1)
    page_where = " AND ".join(page_clauses)
    rows = await db.fetch(
        f"SELECT * FROM work_items WHERE {page_where} ORDER BY updated_at DESC, item_id DESC LIMIT ${len(page_args)}",
        *page_args,
    )
    has_more = len(rows) > clamped_limit
    page_rows = rows[:clamped_limit]
    next_cursor = (
        _encode_cursor(page_rows[-1]["updated_at"], str(page_rows[-1]["item_id"]))
        if has_more and page_rows
        else None
    )
    return {
        "items": [_item_row(r) for r in page_rows],
        "total": total,
        "next_cursor": next_cursor,
    }


async def update_item(
    item_id: str,
    *,
    expected_version: int | None = None,
    title: str | None = None,
    summary: str | None = None,
    priority: str | None = None,
    asks: Sequence[Mapping[str, Any]] | None = None,
    wake_at: datetime | None = None,
    actor_kind: str = "user",
    actor_id: str = "operator",
    via: str = "api",
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    db = pool or get_pool()
    async with db.acquire() as conn, conn.transaction():
        current = await conn.fetchrow("SELECT * FROM work_items WHERE item_id = $1 FOR UPDATE", item_id)
        if current is None:
            raise WorkItemNotFound(f"work item not found: {item_id}")
        cur_version = int(current["version"])
        if expected_version is not None and cur_version != expected_version:
            raise WorkItemConflict(
                f"version mismatch: expected {expected_version}, current {cur_version}",
                reason="version_mismatch",
                current_version=cur_version,
                current_status=str(current["status"]),
            )

        sets = ["version = version + 1", "updated_at = now()"]
        args: list[Any] = [item_id]
        changed: dict[str, Any] = {}

        if title is not None:
            args.append(title)
            sets.append(f"title = ${len(args)}")
            changed["title"] = title
        if summary is not None:
            args.append(summary)
            sets.append(f"summary = ${len(args)}")
            changed["summary"] = True
        if priority is not None:
            args.append(priority)
            sets.append(f"priority = ${len(args)}")
            changed["priority"] = priority
        if asks is not None:
            args.append(_json_dumps(list(asks)))
            sets.append(f"asks_json = ${len(args)}::jsonb")
            changed["asks_count"] = len(asks)
        if wake_at is not None:
            args.append(wake_at)
            sets.append(f"wake_at = ${len(args)}")
            changed["wake_at"] = _iso(wake_at)

        row = await conn.fetchrow(
            f"UPDATE work_items SET {', '.join(sets)} WHERE item_id = $1 RETURNING *",
            *args,
        )
        await _insert_event(
            conn,
            item_id=item_id,
            event_type="updated",
            actor_kind=actor_kind,
            actor_id=actor_id,
            via=via,
            from_status=str(current["status"]),
            to_status=str(row["status"]),
            payload=changed,
        )
        return _item_row(row)


async def set_status(
    item_id: str,
    status: str,
    *,
    expected_version: int | None = None,
    asks: Sequence[Mapping[str, Any]] | None = None,
    wake_source_kind: str | None = None,
    wake_source_id: str | None = None,
    wake_at: datetime | None = None,
    wake_reason: str | None = None,
    note: str = "",
    reopen: bool = False,
    allowed_transitions: Mapping[str, frozenset[str]] | None = None,
    mark_wake_fired: bool = False,
    actor_kind: str = "system",
    actor_id: str = "",
    via: str = "api",
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    db = pool or get_pool()
    now = datetime.now(timezone.utc)
    transitions = ALLOWED_TRANSITIONS if allowed_transitions is None else allowed_transitions
    async with db.acquire() as conn, conn.transaction():
        current = await conn.fetchrow("SELECT * FROM work_items WHERE item_id = $1 FOR UPDATE", item_id)
        if current is None:
            raise WorkItemNotFound(f"work item not found: {item_id}")
        cur_version = int(current["version"])
        cur_status = str(current["status"])
        if expected_version is not None and cur_version != expected_version:
            raise WorkItemConflict(
                f"version mismatch: expected {expected_version}, current {cur_version}",
                reason="version_mismatch",
                current_version=cur_version,
                current_status=cur_status,
            )
        if cur_status != status:
            allowed = transitions.get(cur_status, frozenset())
            if status not in allowed:
                raise WorkItemConflict(
                    f"transition from {cur_status!r} to {status!r} is not allowed",
                    reason="invalid_transition",
                    current_version=cur_version,
                    current_status=cur_status,
                )
            if cur_status in TERMINAL_STATUSES and not reopen:
                raise WorkItemConflict(
                    f"work item in terminal status {cur_status!r} requires explicit reopen=true to transition to {status!r}",
                    reason="terminal_requires_reopen",
                    current_version=cur_version,
                    current_status=cur_status,
                )

        sets = ["status = $2", "version = version + 1", "updated_at = now()"]
        args: list[Any] = [item_id, status]

        if asks is not None:
            args.append(_json_dumps(list(asks)))
            sets.append(f"asks_json = ${len(args)}::jsonb")
        if status == "needs_you":
            args.append(now)
            sets.append(f"needs_you_since = COALESCE(needs_you_since, ${len(args)})")
        if status == "waiting":
            args.extend([wake_source_kind, wake_source_id, wake_at, wake_reason or ""])
            sets.append(f"wake_source_kind = ${len(args) - 3}")
            sets.append(f"wake_source_id = ${len(args) - 2}")
            sets.append(f"wake_at = ${len(args) - 1}")
            sets.append(f"wake_reason = ${len(args)}")
            sets.append("wake_fired_at = NULL")
        elif cur_status == "waiting" and mark_wake_fired:
            args.append(now)
            sets.append(f"wake_fired_at = ${len(args)}")
        elif cur_status == "waiting":
            sets.append("wake_at = NULL")
            sets.append("wake_fired_at = NULL")

        if status in TERMINAL_STATUSES:
            args.append(now)
            sets.append(f"closed_at = COALESCE(closed_at, ${len(args)})")
        elif cur_status in TERMINAL_STATUSES:
            sets.append("closed_at = NULL")

        row = await conn.fetchrow(
            f"UPDATE work_items SET {', '.join(sets)} WHERE item_id = $1 RETURNING *",
            *args,
        )

        event_type = "status_changed"
        if status == "needs_you":
            event_type = "asked"
        elif status == "waiting":
            event_type = "wake_scheduled"
        elif mark_wake_fired:
            event_type = "wake_fired"

        payload: dict[str, Any] = {}
        if note:
            payload["note"] = note
        if status == "waiting":
            payload["wake_source_kind"] = wake_source_kind
            payload["wake_source_id"] = wake_source_id
            payload["wake_at"] = _iso(wake_at)
            if wake_reason:
                payload["wake_reason"] = wake_reason
        if status == "needs_you":
            payload["asks_count"] = len(asks) if asks is not None else len(_json_loads(row["asks_json"], []))

        event = await _insert_event(
            conn,
            item_id=item_id,
            event_type=event_type,
            actor_kind=actor_kind,
            actor_id=actor_id,
            via=via,
            from_status=cur_status,
            to_status=status,
            payload=payload,
        )
        return _item_row(row), event


async def answer_item(
    item_id: str,
    answers: Sequence[Mapping[str, Any]],
    *,
    expected_version: int | None = None,
    validate_answers: Callable[[list[dict[str, Any]]], Sequence[Mapping[str, Any]]] | None = None,
    on_locked_conn: Callable[[asyncpg.Connection, dict[str, Any], list[dict[str, Any]]], Awaitable[None]] | None = None,
    next_status: str = "in_progress",
    actor_kind: str = "user",
    actor_id: str = "operator",
    via: str = "api",
    pool: asyncpg.Pool | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    db = pool or get_pool()
    now = datetime.now(timezone.utc)
    async with db.acquire() as conn, conn.transaction():
        current = await conn.fetchrow("SELECT * FROM work_items WHERE item_id = $1 FOR UPDATE", item_id)
        if current is None:
            raise WorkItemNotFound(f"work item not found: {item_id}")
        cur_version = int(current["version"])
        cur_status = str(current["status"])
        cur_asks = list(_json_loads(current["asks_json"], []))
        if expected_version is not None and cur_version != expected_version:
            raise WorkItemConflict(
                f"version mismatch: expected {expected_version}, current {cur_version}",
                reason="version_mismatch",
                current_version=cur_version,
                current_status=cur_status,
                current_asks=cur_asks,
            )
        if cur_status != "needs_you":
            raise WorkItemConflict(
                f"work item {item_id} is in status {cur_status!r}, expected 'needs_you'",
                reason="not_needs_you",
                current_version=cur_version,
                current_status=cur_status,
                current_asks=cur_asks,
            )

        resolved_answers = list(validate_answers(cur_asks)) if validate_answers is not None else list(answers)
        if on_locked_conn is not None:
            await on_locked_conn(conn, _item_row(current), [dict(a) for a in resolved_answers])

        closed_at = now if next_status in TERMINAL_STATUSES else None
        row = await conn.fetchrow(
            """
            UPDATE work_items
            SET status = $2,
                answers_json = $3::jsonb,
                closed_at = COALESCE($4, closed_at),
                version = version + 1,
                updated_at = now()
            WHERE item_id = $1
            RETURNING *
            """,
            item_id,
            next_status,
            _json_dumps(resolved_answers),
            closed_at,
        )
        event = await _insert_event(
            conn,
            item_id=item_id,
            event_type="answered",
            actor_kind=actor_kind,
            actor_id=actor_id,
            via=via,
            from_status="needs_you",
            to_status=next_status,
            payload={"answers": resolved_answers},
        )
        return _item_row(row), event


async def add_comment(
    item_id: str,
    text: str,
    *,
    via: str = "api",
    actor_kind: str = "user",
    actor_id: str = "operator",
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    db = pool or get_pool()
    async with db.acquire() as conn, conn.transaction():
        exists = await conn.fetchval("SELECT 1 FROM work_items WHERE item_id = $1", item_id)
        if not exists:
            raise WorkItemNotFound(f"work item not found: {item_id}")
        await conn.execute("UPDATE work_items SET updated_at = now() WHERE item_id = $1", item_id)
        return await _insert_event(
            conn,
            item_id=item_id,
            event_type="commented",
            actor_kind=actor_kind,
            actor_id=actor_id,
            via=via,
            payload={"text": text},
        )


async def has_link(
    item_id: str,
    *,
    target_kind: str,
    target_ref: str,
    relation: str = "related",
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> bool:
    db = conn or pool or get_pool()
    return bool(
        await db.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM work_item_links
                WHERE item_id = $1
                  AND target_kind = $2
                  AND target_ref = $3
                  AND relation = $4
            )
            """,
            item_id,
            target_kind,
            target_ref,
            relation,
        )
    )


async def add_link(
    item_id: str,
    *,
    target_kind: str,
    target_ref: str,
    relation: str = "related",
    metadata: Mapping[str, Any] | None = None,
    actor_kind: str = "user",
    actor_id: str = "operator",
    via: str = "api",
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    async with _tx_conn(conn=conn, pool=pool) as active_conn:
        exists = await active_conn.fetchval("SELECT 1 FROM work_items WHERE item_id = $1", item_id)
        if not exists:
            raise WorkItemNotFound(f"work item not found: {item_id}")
        row = await active_conn.fetchrow(
            """
            INSERT INTO work_item_links (item_id, target_kind, target_ref, relation, metadata_json)
            VALUES ($1, $2, $3, $4, $5::jsonb)
            ON CONFLICT (item_id, target_kind, target_ref, relation)
            DO UPDATE SET metadata_json = EXCLUDED.metadata_json
            RETURNING *
            """,
            item_id,
            target_kind,
            target_ref,
            relation,
            _json_dumps(dict(metadata or {})),
        )
        await _insert_event(
            active_conn,
            item_id=item_id,
            event_type="linked",
            actor_kind=actor_kind,
            actor_id=actor_id,
            via=via,
            payload={"target_kind": target_kind, "target_ref": target_ref, "relation": relation},
        )
        return _link_row(row)


async def transfer_owner(
    item_id: str,
    *,
    new_manager_id: str,
    handoff_from: str,
    thread_id: str,
    via: str = "api",
    conn: asyncpg.Connection | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Transfer a Work Item's ``manager_id`` during a Bot Mail ``handoff`` and record an audit event."""
    async with _tx_conn(conn=conn, pool=pool) as active_conn:
        row = await active_conn.fetchrow(
            """
            UPDATE work_items
            SET manager_id = $2,
                version = version + 1,
                updated_at = now()
            WHERE item_id = $1
            RETURNING *
            """,
            item_id,
            new_manager_id,
        )
        if row is None:
            raise WorkItemNotFound(f"work item not found: {item_id}")
        await _insert_event(
            active_conn,
            item_id=item_id,
            event_type="updated",
            actor_kind="agent",
            actor_id=handoff_from,
            via=via,
            payload={
                "handoff_from": handoff_from,
                "handoff_to": new_manager_id,
                "thread_id": thread_id,
            },
        )
        return _item_row(row)


async def active_needs_you_sources(*, pool: asyncpg.Pool | None = None) -> set[tuple[str, str]]:
    """Return ``{(source_kind, source_ref)}`` for all active ``needs_you`` Work Items."""
    db = pool or get_pool()
    rows = await db.fetch(
        """
        SELECT source_kind, source_ref
        FROM work_items
        WHERE status = 'needs_you'
          AND source_kind IS NOT NULL
          AND source_ref IS NOT NULL
        """
    )
    return {(str(r["source_kind"]), str(r["source_ref"])) for r in rows}


async def count_needs_you(
    *,
    manager_id: str | None = None,
    pool: asyncpg.Pool | None = None,
) -> int:
    db = pool or get_pool()
    if manager_id:
        val = await db.fetchval(
            "SELECT count(*) FROM work_items WHERE status = 'needs_you' AND manager_id = $1",
            manager_id,
        )
    else:
        val = await db.fetchval("SELECT count(*) FROM work_items WHERE status = 'needs_you'")
    return int(val or 0)


async def claim_due_waiting_items(
    *,
    limit: int = 50,
    now: datetime | None = None,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Atomically claim due ``waiting`` Work Items using ``FOR UPDATE SKIP LOCKED``.

    Transitions each due item to ``in_progress`` (or ``needs_you`` if ``wake_reason``
    explicitly requests human confirmation and valid ``asks_json`` is already present),
    increments ``version``, and appends a ``wake_fired`` event marked ``pending_delivery``
    while keeping ``wake_fired_at`` NULL until wake delivery is acknowledged.
    """
    db = pool or get_pool()
    ts = now or datetime.now(timezone.utc)
    clamped = max(1, min(int(limit), 200))
    woken: list[dict[str, Any]] = []

    async with db.acquire() as conn, conn.transaction():
        rows = await conn.fetch(
            """
            SELECT * FROM work_items
            WHERE status = 'waiting'
              AND wake_at IS NOT NULL
              AND wake_at <= $1
            ORDER BY wake_at ASC
            LIMIT $2
            FOR UPDATE SKIP LOCKED
            """,
            ts,
            clamped,
        )
        for row in rows:
            item_id = str(row["item_id"])
            asks = list(_json_loads(row["asks_json"], []))
            reason_lower = str(row["wake_reason"] or "").lower()
            wants_human = bool(
                asks and any(tok in reason_lower for tok in ("needs_you", "human", "confirm", "人工", "确认"))
            )
            next_status = "needs_you" if wants_human else "in_progress"
            updated = await conn.fetchrow(
                """
                UPDATE work_items
                SET status = $2,
                    wake_fired_at = NULL,
                    needs_you_since = CASE WHEN $2 = 'needs_you' THEN COALESCE(needs_you_since, $3) ELSE needs_you_since END,
                    version = version + 1,
                    updated_at = now()
                WHERE item_id = $1
                RETURNING *
                """,
                item_id,
                next_status,
                ts,
            )
            await _insert_event(
                conn,
                item_id=item_id,
                event_type="wake_fired",
                actor_kind="system",
                actor_id="work_items_sweeper",
                via="system",
                from_status="waiting",
                to_status=next_status,
                payload={
                    "wake_state": "pending_delivery",
                    "wake_version": int(updated["version"]),
                    "wake_claimed_at": _iso(ts),
                    "wake_source_kind": row["wake_source_kind"],
                    "wake_source_id": row["wake_source_id"],
                    "wake_at": _iso(row["wake_at"]),
                    "wake_reason": str(row["wake_reason"] or ""),
                },
            )
            woken.append(_item_row(updated))
    return woken


async def list_pending_wake_deliveries(
    *,
    limit: int = 50,
    now: datetime | None = None,
    exclude_item_ids: Sequence[str] = (),
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Return claimed wake Work Items whose owner delivery has not been acknowledged yet."""
    db = pool or get_pool()
    ts = now or datetime.now(timezone.utc)
    clamped = max(1, min(int(limit), 200))
    excluded = [str(item_id) for item_id in exclude_item_ids if item_id]
    async with db.acquire() as conn, conn.transaction():
        if excluded:
            rows = await conn.fetch(
                """
                SELECT w.* FROM work_items w
                WHERE w.status IN ('in_progress', 'needs_you')
                  AND w.wake_at IS NOT NULL
                  AND w.wake_at <= $1
                  AND w.wake_fired_at IS NULL
                  AND NOT (w.item_id = ANY($3::text[]))
                  AND EXISTS (
                      SELECT 1 FROM work_item_events e
                      WHERE e.item_id = w.item_id
                        AND e.event_type = 'wake_fired'
                  )
                ORDER BY w.wake_at ASC
                LIMIT $2
                FOR UPDATE OF w SKIP LOCKED
                """,
                ts,
                clamped,
                excluded,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT w.* FROM work_items w
                WHERE w.status IN ('in_progress', 'needs_you')
                  AND w.wake_at IS NOT NULL
                  AND w.wake_at <= $1
                  AND w.wake_fired_at IS NULL
                  AND EXISTS (
                      SELECT 1 FROM work_item_events e
                      WHERE e.item_id = w.item_id
                        AND e.event_type = 'wake_fired'
                  )
                ORDER BY w.wake_at ASC
                LIMIT $2
                FOR UPDATE OF w SKIP LOCKED
                """,
                ts,
                clamped,
            )
        return [_item_row(row) for row in rows]


async def acknowledge_wake_delivery(
    item_id: str,
    *,
    fired_at: datetime | None = None,
    delivery_status: str = "delivered",
    detail: str = "",
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Stamp ``wake_fired_at`` once a claimed wake has been delivered or confirmed unbound."""
    db = pool or get_pool()
    ts = fired_at or datetime.now(timezone.utc)
    async with db.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            """
            UPDATE work_items
            SET wake_fired_at = COALESCE(wake_fired_at, $2),
                updated_at = now()
            WHERE item_id = $1
              AND wake_fired_at IS NULL
            RETURNING *
            """,
            item_id,
            ts,
        )
        if row is None:
            return None
        payload: dict[str, Any] = {
            "wake_delivery_status": delivery_status,
            "wake_acknowledged_at": _iso(ts),
        }
        if detail:
            payload["detail"] = detail
        await _insert_event(
            conn,
            item_id=item_id,
            event_type="updated",
            actor_kind="system",
            actor_id="work_items_sweeper",
            via="system",
            from_status=str(row["status"]),
            to_status=str(row["status"]),
            payload=payload,
        )
        return _item_row(row)


async def record_wake_delivery_failure(
    item_id: str,
    *,
    error: str = "",
    pool: asyncpg.Pool | None = None,
) -> None:
    """Record a wake delivery failure while leaving ``wake_fired_at`` NULL for retry."""
    db = pool or get_pool()
    async with db.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT status FROM work_items WHERE item_id = $1", item_id)
        if row is None:
            return
        await _insert_event(
            conn,
            item_id=item_id,
            event_type="updated",
            actor_kind="system",
            actor_id="work_items_sweeper",
            via="system",
            from_status=str(row["status"]),
            to_status=str(row["status"]),
            payload={
                "wake_delivery_status": "failed",
                "error": error[:500] if error else "delivery_failed",
            },
        )


async def sync_source_closed_in_conn(
    conn: asyncpg.Connection,
    *,
    source_kind: str,
    source_ref: str,
    target_status: str,
    note: str = "",
    actor_id: str = "user_gate_bridge",
) -> dict[str, Any] | None:
    """Advance an active mirrored Work Item to a terminal status within an existing transaction."""
    if target_status not in TERMINAL_STATUSES:
        raise ValueError(f"target_status must be terminal, got {target_status!r}")
    table_exists = await conn.fetchval("SELECT to_regclass('work_items') IS NOT NULL")
    if not table_exists:
        return None
    existing = await conn.fetchrow(
        """
        SELECT * FROM work_items
        WHERE source_kind = $1 AND source_ref = $2
          AND status NOT IN ('done', 'cancelled')
        FOR UPDATE
        """,
        source_kind,
        source_ref,
    )
    if existing is None:
        return None
    now = datetime.now(timezone.utc)
    updated = await conn.fetchrow(
        """
        UPDATE work_items
        SET status = $2,
            closed_at = COALESCE(closed_at, $3),
            version = version + 1,
            updated_at = now()
        WHERE item_id = $1
        RETURNING *
        """,
        existing["item_id"],
        target_status,
        now,
    )
    payload: dict[str, Any] = {"source_kind": source_kind, "source_ref": source_ref}
    if note:
        payload["note"] = note
    await _insert_event(
        conn,
        item_id=str(existing["item_id"]),
        event_type="synced_from_source",
        actor_kind="system",
        actor_id=actor_id,
        via="system",
        from_status=str(existing["status"]),
        to_status=target_status,
        payload=payload,
    )
    return _item_row(updated)


async def list_active_items_with_closed_user_gates(
    *,
    limit: int = 100,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    """Find active user_gate Work Items whose underlying UserGate is already closed."""
    db = pool or get_pool()
    clamped = max(1, min(int(limit), 500))
    rows = await db.fetch(
        """
        SELECT w.item_id, w.source_ref AS step_id, g.state AS gate_state
        FROM work_items w
        JOIN task_user_gates g ON g.step_id = w.source_ref
        WHERE w.source_kind = 'user_gate'
          AND w.status NOT IN ('done', 'cancelled')
          AND g.state IN ('passed', 'cancelled', 'skipped')
        ORDER BY w.updated_at ASC
        LIMIT $1
        """,
        clamped,
    )
    return [dict(r) for r in rows]
