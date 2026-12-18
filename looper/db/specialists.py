"""Database CRUD helpers for Global & Project Resident Specialists and their bounded module memory."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

import asyncpg

from .connection import get_pool

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

_SPECIALIST_COLUMNS = (
    "id, scope, project_id, parent_specialist_id, slug, display_name, role_kind, role_key, "
    "charter, owned_paths, profile_id, worktree_mode, max_concurrency, direct_chat_enabled, "
    "memory_distill_mode, promoted_from_dispatch_id, archived_at, created_at, updated_at"
)

_MEMORY_COLUMNS = (
    "specialist_id, version, sections, rendered_markdown, content_sha256, "
    "last_distilled_dispatch_id, last_distilled_at, updated_by, updated_at"
)

_REVISION_COLUMNS = (
    "id, specialist_id, version, base_version, state, source_dispatch_id, source_task_id, "
    "sections, diff_summary, record_id, created_at"
)


class SpecialistConflictError(RuntimeError):
    """Raised when a specialist slug collides within its active scope."""


def _parse_json(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return default
    return raw


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _specialist_row(record: asyncpg.Record) -> dict[str, Any]:
    row = dict(record)
    paths = _parse_json(row.get("owned_paths"), [])
    row["owned_paths"] = [str(p) for p in paths if p is not None] if isinstance(paths, list) else []
    row["max_concurrency"] = int(row.get("max_concurrency") or 2)
    row["direct_chat_enabled"] = bool(row.get("direct_chat_enabled", True))
    row["archived_at"] = _stamp(row.get("archived_at"))
    row["created_at"] = _stamp(row.get("created_at"))
    row["updated_at"] = _stamp(row.get("updated_at"))
    return row


def _memory_row(record: asyncpg.Record) -> dict[str, Any]:
    row = dict(record)
    sections = _parse_json(row.get("sections"), {})
    row["sections"] = dict(sections) if isinstance(sections, dict) else {}
    row["version"] = int(row.get("version") or 1)
    row["last_distilled_at"] = _stamp(row.get("last_distilled_at"))
    row["updated_at"] = _stamp(row.get("updated_at"))
    return row


def _revision_row(record: asyncpg.Record) -> dict[str, Any]:
    row = dict(record)
    sections = _parse_json(row.get("sections"), {})
    row["sections"] = dict(sections) if isinstance(sections, dict) else {}
    row["id"] = int(row["id"])
    row["version"] = int(row["version"])
    row["base_version"] = int(row.get("base_version") or 0)
    row["record_id"] = int(row["record_id"]) if row.get("record_id") is not None else None
    row["created_at"] = _stamp(row.get("created_at"))
    return row


def derive_slug(raw: str, *, fallback: str = "specialist") -> str:
    """Derive a valid lowercase specialist slug from arbitrary display text or seat_key."""
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", (raw or "").strip().lower())
    cleaned = cleaned.strip("._-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"{fallback}-{uuid.uuid4().hex[:6]}"
    return cleaned[:64]


async def create_specialist(
    *,
    scope: str,
    slug: str,
    display_name: str,
    project_id: str | None = None,
    parent_specialist_id: str | None = None,
    role_kind: str = "work",
    role_key: str = "worker",
    charter: str = "",
    owned_paths: Sequence[str] = (),
    profile_id: str | None = None,
    worktree_mode: str = "worktree",
    max_concurrency: int = 2,
    direct_chat_enabled: bool = True,
    memory_distill_mode: str = "auto",
    promoted_from_dispatch_id: str | None = None,
    specialist_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    conn = pool or get_pool()
    sid = specialist_id or f"spec-{uuid.uuid4().hex[:12]}"
    try:
        record = await conn.fetchrow(
            f"""
            INSERT INTO worker_specialists (
                id, scope, project_id, parent_specialist_id, slug, display_name,
                role_kind, role_key, charter, owned_paths, profile_id, worktree_mode,
                max_concurrency, direct_chat_enabled, memory_distill_mode, promoted_from_dispatch_id
            )
            VALUES (
                $1, $2, $3, $4, $5, $6,
                $7, $8, $9, $10::jsonb, $11, $12,
                $13, $14, $15, $16
            )
            RETURNING {_SPECIALIST_COLUMNS}
            """,
            sid,
            scope,
            project_id,
            parent_specialist_id,
            slug,
            display_name,
            role_kind,
            role_key,
            charter,
            json.dumps(list(owned_paths or ()), ensure_ascii=False),
            profile_id,
            worktree_mode,
            int(max_concurrency),
            bool(direct_chat_enabled),
            memory_distill_mode,
            promoted_from_dispatch_id,
        )
    except asyncpg.UniqueViolationError as exc:
        raise SpecialistConflictError(f"specialist slug {slug!r} already exists in scope {scope!r}") from exc
    assert record is not None
    return _specialist_row(record)


async def get_specialist(
    specialist_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"SELECT {_SPECIALIST_COLUMNS} FROM worker_specialists WHERE id = $1",
        specialist_id,
    )
    return None if record is None else _specialist_row(record)


async def list_specialists(
    *,
    scope: str | None = None,
    project_id: str | None = None,
    status: str = "active",
    role_kind: str | None = None,
    allowed_project_ids: Sequence[str] | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """List specialists with optional scope, project, archive status, and manager project-scope filtering."""
    conn = pool or get_pool()
    clauses: list[str] = []
    args: list[Any] = []
    if scope in ("global", "project"):
        args.append(scope)
        clauses.append(f"ws.scope = ${len(args)}")
    if project_id is not None:
        args.append(project_id)
        if scope == "project":
            clauses.append(f"ws.project_id = ${len(args)}")
        else:
            clauses.append(f"(ws.scope = 'global' OR ws.project_id = ${len(args)})")
    if status == "active":
        clauses.append("ws.archived_at IS NULL")
    elif status == "archived":
        clauses.append("ws.archived_at IS NOT NULL")
    if role_kind in ("work", "review"):
        args.append(role_kind)
        clauses.append(f"ws.role_kind = ${len(args)}")
    if allowed_project_ids is not None:
        args.append(list(allowed_project_ids))
        clauses.append(f"(ws.scope = 'global' OR ws.project_id = ANY(${len(args)}::text[]))")

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await conn.fetch(
        f"""
        SELECT ws.id, ws.scope, ws.project_id, ws.parent_specialist_id, ws.slug, ws.display_name,
               ws.role_kind, ws.role_key, ws.charter, ws.owned_paths, ws.profile_id,
               ws.worktree_mode, ws.max_concurrency, ws.direct_chat_enabled,
               ws.memory_distill_mode, ws.promoted_from_dispatch_id, ws.archived_at,
               ws.created_at, ws.updated_at,
               sm.version AS memory_version,
               sm.updated_at AS memory_updated_at,
               EXISTS (
                   SELECT 1 FROM specialist_memory_revisions smr
                   WHERE smr.specialist_id = ws.id AND smr.state = 'draft'
               ) AS has_pending_draft,
               (
                   SELECT count(*)::int FROM live_worker_dispatches d
                   WHERE d.specialist_id = ws.id AND d.state IN ('starting', 'working', 'idle', 'stopping')
               ) AS active_dispatch_count,
               (
                   SELECT d.id FROM live_worker_dispatches d
                   WHERE d.specialist_id = ws.id
                     AND d.dispatch_kind = 'direct_chat'
                     AND d.state IN ('starting', 'working', 'idle')
                   ORDER BY d.updated_at DESC
                   LIMIT 1
               ) AS active_direct_chat_dispatch_id
        FROM worker_specialists ws
        LEFT JOIN specialist_memories sm ON sm.specialist_id = ws.id
        {where}
        ORDER BY ws.scope ASC, ws.display_name ASC, ws.id ASC
        """,
        *args,
    )
    out: list[dict[str, Any]] = []
    for rec in rows:
        item = _specialist_row(rec)
        item["memory_version"] = int(rec["memory_version"]) if rec["memory_version"] is not None else None
        item["memory_updated_at"] = _stamp(rec["memory_updated_at"])
        item["has_pending_draft"] = bool(rec["has_pending_draft"])
        item["active_dispatch_count"] = int(rec["active_dispatch_count"] or 0)
        dc_id = rec["active_direct_chat_dispatch_id"]
        item["active_direct_chat_dispatch_id"] = str(dc_id) if dc_id else None
        item["active_direct_chat_session_id"] = f"worker-chat:{dc_id}" if dc_id else None
        out.append(item)
    return out


_UPDATABLE_FIELDS = frozenset({
    "display_name",
    "slug",
    "role_kind",
    "role_key",
    "charter",
    "owned_paths",
    "profile_id",
    "worktree_mode",
    "max_concurrency",
    "direct_chat_enabled",
    "memory_distill_mode",
    "parent_specialist_id",
})


async def update_specialist(
    specialist_id: str,
    fields: Mapping[str, Any],
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    if not fields:
        return await get_specialist(specialist_id, pool=pool)
    unknown = set(fields) - _UPDATABLE_FIELDS
    if unknown:
        raise ValueError(f"unsupported worker_specialists fields: {sorted(unknown)}")
    conn = pool or get_pool()
    assignments: list[str] = []
    args: list[Any] = [specialist_id]
    for key, value in fields.items():
        if key == "owned_paths":
            args.append(json.dumps(list(value or ()), ensure_ascii=False))
            assignments.append(f"owned_paths = ${len(args)}::jsonb")
        else:
            args.append(value)
            assignments.append(f"{key} = ${len(args)}")
    assignments.append("updated_at = now()")
    try:
        record = await conn.fetchrow(
            f"UPDATE worker_specialists SET {', '.join(assignments)} WHERE id = $1 RETURNING {_SPECIALIST_COLUMNS}",
            *args,
        )
    except asyncpg.UniqueViolationError as exc:
        raise SpecialistConflictError("specialist slug collides with an existing active specialist") from exc
    return None if record is None else _specialist_row(record)


async def archive_specialist(
    specialist_id: str,
    *,
    restore: bool = False,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    conn = pool or get_pool()
    try:
        record = await conn.fetchrow(
            f"""
            UPDATE worker_specialists
            SET archived_at = CASE WHEN $2 THEN NULL ELSE COALESCE(archived_at, now()) END,
                updated_at = now()
            WHERE id = $1
            RETURNING {_SPECIALIST_COLUMNS}
            """,
            specialist_id,
            bool(restore),
        )
    except asyncpg.UniqueViolationError as exc:
        raise SpecialistConflictError("cannot restore specialist: another active specialist uses the same slug") from exc
    return None if record is None else _specialist_row(record)


async def get_memory(
    specialist_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"SELECT {_MEMORY_COLUMNS} FROM specialist_memories WHERE specialist_id = $1",
        specialist_id,
    )
    return None if record is None else _memory_row(record)


async def get_memory_revision(
    specialist_id: str,
    version: int,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"SELECT {_REVISION_COLUMNS} FROM specialist_memory_revisions WHERE specialist_id = $1 AND version = $2",
        specialist_id,
        int(version),
    )
    return None if record is None else _revision_row(record)


async def list_memory_revisions(
    specialist_id: str,
    *,
    limit: int = 20,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    conn = pool or get_pool()
    capped = max(1, min(int(limit or 20), 100))
    records = await conn.fetch(
        f"""
        SELECT {_REVISION_COLUMNS}
        FROM specialist_memory_revisions
        WHERE specialist_id = $1
        ORDER BY version DESC
        LIMIT $2
        """,
        specialist_id,
        capped,
    )
    return [_revision_row(rec) for rec in records]


async def count_active_dispatches(
    specialist_id: str,
    *,
    exclude_dispatch_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    conn = pool or get_pool()
    val = await conn.fetchval(
        """
        SELECT count(*)::int
        FROM live_worker_dispatches
        WHERE specialist_id = $1
          AND state IN ('starting', 'working', 'idle', 'stopping')
          AND ($2::text IS NULL OR id <> $2)
        """,
        specialist_id,
        exclude_dispatch_id,
    )
    return int(val or 0)


async def get_active_direct_chat_dispatch(
    specialist_id: str,
    project_id: str | None = None,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    from . import live_workers as db_live_workers

    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"""
        SELECT {db_live_workers._COLUMNS}
        FROM live_worker_dispatches
        WHERE specialist_id = $1
          AND dispatch_kind = 'direct_chat'
          AND COALESCE(project_id, '') = COALESCE($2, '')
          AND state IN ('starting', 'working', 'idle')
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        specialist_id,
        project_id,
    )
    return None if record is None else db_live_workers._row(record)


async def get_latest_direct_chat_dispatch(
    specialist_id: str,
    project_id: str | None = None,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    from . import live_workers as db_live_workers

    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"""
        SELECT {db_live_workers._COLUMNS}
        FROM live_worker_dispatches
        WHERE specialist_id = $1
          AND dispatch_kind = 'direct_chat'
          AND COALESCE(project_id, '') = COALESCE($2, '')
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        specialist_id,
        project_id,
    )
    return None if record is None else db_live_workers._row(record)
