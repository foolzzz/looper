"""CRUD helpers for ``live_worker_dispatches`` and Digital Employee coordinator columns on ``tasks``."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

import asyncpg

from .connection import get_pool

_COLUMNS = (
    "id, task_id, manager_id, coordinator_session_key, seat_key, role_kind, role_key, "
    "role_charter, title, spec, profile_id, worktree_mode, work_dir, workspace_id, "
    "owned_paths, state, keep_open, transport_mode, prompt_signature, provider_session_id, "
    "runtime_type, turn_count, cached_input_tokens, total_input_tokens, last_outcome, "
    "last_summary, files_modified, review_mode, review_verdict, last_reviewed_sha, "
    "fast_fix_rounds, idle_expires_at, created_at, updated_at, ended_at, "
    "specialist_id, project_id, dispatch_kind, chat_session_id, memory_version_used, "
    "knowledge_sha256, lease_owner, active_ms, cold_start_ms, wasted_active_ms, "
    "output_tokens, cache_creation_tokens, cost_usd, wasted_turns, wasted_cost_usd, "
    "total_fast_fix_rounds, review_rejections, first_pass_approved, "
    "parent_dispatch_id, tree_depth, "
    "provider_handle_chain, context_boundary_seq, context_receipts, compaction_gen"
)

_ACTIVE_STATES = ("starting", "working", "idle", "stopping")
_MAX_HANDLE_CHAIN_LINKS = 32


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _parse_json_dict_list(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
    elif isinstance(raw, (list, tuple)):
        parsed = list(raw)
    else:
        return []
    if not isinstance(parsed, list):
        return []
    return [dict(item) for item in parsed if isinstance(item, Mapping)]


def _parse_json_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
    elif isinstance(raw, (list, tuple)):
        parsed = list(raw)
    else:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if item is not None]


def _row(record: asyncpg.Record) -> dict[str, Any]:
    row = dict(record)
    row["owned_paths"] = _parse_json_list(row.get("owned_paths"))
    row["files_modified"] = _parse_json_list(row.get("files_modified"))
    row["provider_handle_chain"] = _parse_json_dict_list(row.get("provider_handle_chain"))
    row["context_boundary_seq"] = int(row.get("context_boundary_seq") or 0)
    row["context_receipts"] = _parse_json_obj(row.get("context_receipts"))
    row["compaction_gen"] = int(row.get("compaction_gen") or 0)
    return row


async def upsert_dispatch(
    row: Mapping[str, Any],
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Insert or update a live worker dispatch keyed by ``(task_id, seat_key)``."""
    conn = pool or get_pool()
    owned_paths = json.dumps(list(row.get("owned_paths") or ()))
    files_modified = json.dumps(list(row.get("files_modified") or ()))
    record = await conn.fetchrow(
        f"""
        INSERT INTO live_worker_dispatches (
            id, task_id, manager_id, coordinator_session_key, seat_key, role_kind, role_key,
            role_charter, title, spec, profile_id, worktree_mode, work_dir, workspace_id,
            owned_paths, state, keep_open, transport_mode, prompt_signature, provider_session_id,
            runtime_type, turn_count, cached_input_tokens, total_input_tokens, last_outcome,
            last_summary, files_modified, review_mode, review_verdict, last_reviewed_sha,
            fast_fix_rounds, idle_expires_at, ended_at,
            specialist_id, project_id, chat_session_id, memory_version_used, knowledge_sha256, lease_owner
        )
        VALUES (
            $1, $2, $3, $4, $5, $6, $7,
            $8, $9, $10, $11, $12, $13, $14,
            $15::jsonb, $16, $17, $18, $19, $20,
            $21, $22, $23, $24, $25,
            $26, $27::jsonb, $28, $29, $30,
            $31, $32, $33,
            $34, $35, $36, $37, $38, $39
        )
        ON CONFLICT (task_id, seat_key) DO UPDATE SET
            manager_id = EXCLUDED.manager_id,
            coordinator_session_key = EXCLUDED.coordinator_session_key,
            role_kind = EXCLUDED.role_kind,
            role_key = EXCLUDED.role_key,
            role_charter = EXCLUDED.role_charter,
            title = EXCLUDED.title,
            spec = EXCLUDED.spec,
            profile_id = COALESCE(EXCLUDED.profile_id, live_worker_dispatches.profile_id),
            worktree_mode = EXCLUDED.worktree_mode,
            work_dir = EXCLUDED.work_dir,
            workspace_id = COALESCE(EXCLUDED.workspace_id, live_worker_dispatches.workspace_id),
            owned_paths = EXCLUDED.owned_paths,
            state = EXCLUDED.state,
            keep_open = EXCLUDED.keep_open,
            transport_mode = EXCLUDED.transport_mode,
            prompt_signature = COALESCE(EXCLUDED.prompt_signature, live_worker_dispatches.prompt_signature),
            provider_session_id = COALESCE(EXCLUDED.provider_session_id, live_worker_dispatches.provider_session_id),
            runtime_type = COALESCE(EXCLUDED.runtime_type, live_worker_dispatches.runtime_type),
            turn_count = EXCLUDED.turn_count,
            cached_input_tokens = EXCLUDED.cached_input_tokens,
            total_input_tokens = EXCLUDED.total_input_tokens,
            last_outcome = EXCLUDED.last_outcome,
            last_summary = EXCLUDED.last_summary,
            files_modified = EXCLUDED.files_modified,
            review_mode = EXCLUDED.review_mode,
            review_verdict = EXCLUDED.review_verdict,
            last_reviewed_sha = COALESCE(EXCLUDED.last_reviewed_sha, live_worker_dispatches.last_reviewed_sha),
            fast_fix_rounds = EXCLUDED.fast_fix_rounds,
            idle_expires_at = EXCLUDED.idle_expires_at,
            ended_at = EXCLUDED.ended_at,
            specialist_id = COALESCE(EXCLUDED.specialist_id, live_worker_dispatches.specialist_id),
            project_id = COALESCE(EXCLUDED.project_id, live_worker_dispatches.project_id),
            chat_session_id = COALESCE(EXCLUDED.chat_session_id, live_worker_dispatches.chat_session_id),
            memory_version_used = COALESCE(EXCLUDED.memory_version_used, live_worker_dispatches.memory_version_used),
            knowledge_sha256 = COALESCE(EXCLUDED.knowledge_sha256, live_worker_dispatches.knowledge_sha256),
            lease_owner = COALESCE(EXCLUDED.lease_owner, live_worker_dispatches.lease_owner),
            updated_at = now()
        RETURNING {_COLUMNS}
        """,
        row["id"],
        row["task_id"],
        row["manager_id"],
        row["coordinator_session_key"],
        row["seat_key"],
        row["role_kind"],
        row.get("role_key") or "worker",
        row.get("role_charter") or "",
        row.get("title") or "",
        row["spec"],
        row.get("profile_id"),
        row.get("worktree_mode") or "shared",
        row["work_dir"],
        row.get("workspace_id"),
        owned_paths,
        row.get("state") or "starting",
        bool(row.get("keep_open", False)),
        row.get("transport_mode") or "duplex_chat",
        row.get("prompt_signature"),
        row.get("provider_session_id"),
        row.get("runtime_type"),
        int(row.get("turn_count") or 0),
        int(row.get("cached_input_tokens") or 0),
        int(row.get("total_input_tokens") or 0),
        row.get("last_outcome"),
        row.get("last_summary"),
        files_modified,
        row.get("review_mode") or "async",
        row.get("review_verdict"),
        row.get("last_reviewed_sha"),
        int(row.get("fast_fix_rounds") or 0),
        row.get("idle_expires_at"),
        row.get("ended_at"),
        row.get("specialist_id"),
        row.get("project_id"),
        row.get("chat_session_id"),
        row.get("memory_version_used"),
        row.get("knowledge_sha256"),
        row.get("lease_owner"),
    )
    assert record is not None
    return _row(record)


async def upsert_direct_chat_dispatch(
    row: Mapping[str, Any],
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Insert or update a direct-chat live worker dispatch (``task_id IS NULL``) keyed by ``id``."""
    conn = pool or get_pool()
    owned_paths = json.dumps(list(row.get("owned_paths") or ()))
    files_modified = json.dumps(list(row.get("files_modified") or ()))
    record = await conn.fetchrow(
        f"""
        INSERT INTO live_worker_dispatches (
            id, task_id, manager_id, coordinator_session_key, seat_key, role_kind, role_key,
            role_charter, title, spec, profile_id, worktree_mode, work_dir, workspace_id,
            owned_paths, state, keep_open, transport_mode, prompt_signature, provider_session_id,
            runtime_type, turn_count, cached_input_tokens, total_input_tokens, last_outcome,
            last_summary, files_modified, review_mode, review_verdict, last_reviewed_sha,
            fast_fix_rounds, idle_expires_at, ended_at,
            specialist_id, project_id, dispatch_kind, chat_session_id, memory_version_used,
            knowledge_sha256, lease_owner
        )
        VALUES (
            $1, NULL, $2, $3, $4, $5, $6,
            $7, $8, $9, $10, $11, $12, $13,
            $14::jsonb, $15, $16, $17, $18, $19,
            $20, $21, $22, $23, $24,
            $25, $26::jsonb, $27, $28, $29,
            $30, $31, $32,
            $33, $34, 'direct_chat', $35, $36,
            $37, $38
        )
        ON CONFLICT (id) DO UPDATE SET
            manager_id = EXCLUDED.manager_id,
            coordinator_session_key = EXCLUDED.coordinator_session_key,
            role_kind = EXCLUDED.role_kind,
            role_key = EXCLUDED.role_key,
            role_charter = EXCLUDED.role_charter,
            title = EXCLUDED.title,
            spec = EXCLUDED.spec,
            profile_id = COALESCE(EXCLUDED.profile_id, live_worker_dispatches.profile_id),
            worktree_mode = EXCLUDED.worktree_mode,
            work_dir = EXCLUDED.work_dir,
            workspace_id = COALESCE(EXCLUDED.workspace_id, live_worker_dispatches.workspace_id),
            owned_paths = EXCLUDED.owned_paths,
            state = EXCLUDED.state,
            keep_open = EXCLUDED.keep_open,
            transport_mode = EXCLUDED.transport_mode,
            prompt_signature = COALESCE(EXCLUDED.prompt_signature, live_worker_dispatches.prompt_signature),
            provider_session_id = COALESCE(EXCLUDED.provider_session_id, live_worker_dispatches.provider_session_id),
            runtime_type = COALESCE(EXCLUDED.runtime_type, live_worker_dispatches.runtime_type),
            turn_count = EXCLUDED.turn_count,
            cached_input_tokens = EXCLUDED.cached_input_tokens,
            total_input_tokens = EXCLUDED.total_input_tokens,
            last_outcome = EXCLUDED.last_outcome,
            last_summary = EXCLUDED.last_summary,
            files_modified = EXCLUDED.files_modified,
            idle_expires_at = EXCLUDED.idle_expires_at,
            ended_at = EXCLUDED.ended_at,
            specialist_id = COALESCE(EXCLUDED.specialist_id, live_worker_dispatches.specialist_id),
            project_id = COALESCE(EXCLUDED.project_id, live_worker_dispatches.project_id),
            chat_session_id = COALESCE(EXCLUDED.chat_session_id, live_worker_dispatches.chat_session_id),
            memory_version_used = COALESCE(EXCLUDED.memory_version_used, live_worker_dispatches.memory_version_used),
            knowledge_sha256 = COALESCE(EXCLUDED.knowledge_sha256, live_worker_dispatches.knowledge_sha256),
            lease_owner = COALESCE(EXCLUDED.lease_owner, live_worker_dispatches.lease_owner),
            updated_at = now()
        RETURNING {_COLUMNS}
        """,
        row["id"],
        row["manager_id"],
        row.get("coordinator_session_key"),
        row["seat_key"],
        row["role_kind"],
        row.get("role_key") or "worker",
        row.get("role_charter") or "",
        row.get("title") or "",
        row.get("spec") or "",
        row.get("profile_id"),
        row.get("worktree_mode") or "worktree",
        row["work_dir"],
        row.get("workspace_id"),
        owned_paths,
        row.get("state") or "starting",
        bool(row.get("keep_open", False)),
        row.get("transport_mode") or "duplex_chat",
        row.get("prompt_signature"),
        row.get("provider_session_id"),
        row.get("runtime_type"),
        int(row.get("turn_count") or 0),
        int(row.get("cached_input_tokens") or 0),
        int(row.get("total_input_tokens") or 0),
        row.get("last_outcome"),
        row.get("last_summary"),
        files_modified,
        row.get("review_mode") or "on_demand",
        row.get("review_verdict"),
        row.get("last_reviewed_sha"),
        int(row.get("fast_fix_rounds") or 0),
        row.get("idle_expires_at"),
        row.get("ended_at"),
        row.get("specialist_id"),
        row.get("project_id"),
        row.get("chat_session_id"),
        row.get("memory_version_used"),
        row.get("knowledge_sha256"),
        row.get("lease_owner"),
    )
    assert record is not None
    return _row(record)


async def upsert_session_dispatch(
    row: Mapping[str, Any],
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Insert or update a Bot-session-owned live worker dispatch (``dispatch_kind = 'session'``)."""
    conn = pool or get_pool()
    owned_paths = json.dumps(list(row.get("owned_paths") or ()))
    files_modified = json.dumps(list(row.get("files_modified") or ()))
    record = await conn.fetchrow(
        f"""
        INSERT INTO live_worker_dispatches (
            id, task_id, manager_id, coordinator_session_key, seat_key, role_kind, role_key,
            role_charter, title, spec, profile_id, worktree_mode, work_dir, workspace_id,
            owned_paths, state, keep_open, transport_mode, prompt_signature, provider_session_id,
            runtime_type, turn_count, cached_input_tokens, total_input_tokens, last_outcome,
            last_summary, files_modified, review_mode, review_verdict, last_reviewed_sha,
            fast_fix_rounds, idle_expires_at, ended_at,
            specialist_id, project_id, dispatch_kind, chat_session_id, memory_version_used,
            knowledge_sha256, lease_owner, parent_dispatch_id, tree_depth
        )
        VALUES (
            $1, $2, $3, $4, $5, $6, $7,
            $8, $9, $10, $11, $12, $13, $14,
            $15::jsonb, $16, $17, $18, $19, $20,
            $21, $22, $23, $24, $25,
            $26, $27::jsonb, $28, $29, $30,
            $31, $32, $33,
            $34, $35, 'session', $36, $37,
            $38, $39, $40, $41
        )
        ON CONFLICT (id) DO UPDATE SET
            task_id = COALESCE(EXCLUDED.task_id, live_worker_dispatches.task_id),
            manager_id = EXCLUDED.manager_id,
            coordinator_session_key = EXCLUDED.coordinator_session_key,
            role_kind = EXCLUDED.role_kind,
            role_key = EXCLUDED.role_key,
            role_charter = EXCLUDED.role_charter,
            title = EXCLUDED.title,
            spec = EXCLUDED.spec,
            profile_id = COALESCE(EXCLUDED.profile_id, live_worker_dispatches.profile_id),
            worktree_mode = EXCLUDED.worktree_mode,
            work_dir = EXCLUDED.work_dir,
            workspace_id = COALESCE(EXCLUDED.workspace_id, live_worker_dispatches.workspace_id),
            owned_paths = EXCLUDED.owned_paths,
            state = EXCLUDED.state,
            keep_open = EXCLUDED.keep_open,
            transport_mode = EXCLUDED.transport_mode,
            prompt_signature = COALESCE(EXCLUDED.prompt_signature, live_worker_dispatches.prompt_signature),
            provider_session_id = COALESCE(EXCLUDED.provider_session_id, live_worker_dispatches.provider_session_id),
            runtime_type = COALESCE(EXCLUDED.runtime_type, live_worker_dispatches.runtime_type),
            turn_count = EXCLUDED.turn_count,
            cached_input_tokens = EXCLUDED.cached_input_tokens,
            total_input_tokens = EXCLUDED.total_input_tokens,
            last_outcome = EXCLUDED.last_outcome,
            last_summary = EXCLUDED.last_summary,
            files_modified = EXCLUDED.files_modified,
            idle_expires_at = EXCLUDED.idle_expires_at,
            ended_at = EXCLUDED.ended_at,
            specialist_id = COALESCE(EXCLUDED.specialist_id, live_worker_dispatches.specialist_id),
            project_id = COALESCE(EXCLUDED.project_id, live_worker_dispatches.project_id),
            chat_session_id = COALESCE(EXCLUDED.chat_session_id, live_worker_dispatches.chat_session_id),
            memory_version_used = COALESCE(EXCLUDED.memory_version_used, live_worker_dispatches.memory_version_used),
            knowledge_sha256 = COALESCE(EXCLUDED.knowledge_sha256, live_worker_dispatches.knowledge_sha256),
            lease_owner = COALESCE(EXCLUDED.lease_owner, live_worker_dispatches.lease_owner),
            parent_dispatch_id = COALESCE(EXCLUDED.parent_dispatch_id, live_worker_dispatches.parent_dispatch_id),
            tree_depth = EXCLUDED.tree_depth,
            updated_at = now()
        RETURNING {_COLUMNS}
        """,
        row["id"],
        row.get("task_id"),
        row["manager_id"],
        row["coordinator_session_key"],
        row["seat_key"],
        row["role_kind"],
        row.get("role_key") or "worker",
        row.get("role_charter") or "",
        row.get("title") or "",
        row.get("spec") or "",
        row.get("profile_id"),
        row.get("worktree_mode") or "shared",
        row["work_dir"],
        row.get("workspace_id"),
        owned_paths,
        row.get("state") or "starting",
        bool(row.get("keep_open", False)),
        row.get("transport_mode") or "duplex_chat",
        row.get("prompt_signature"),
        row.get("provider_session_id"),
        row.get("runtime_type"),
        int(row.get("turn_count") or 0),
        int(row.get("cached_input_tokens") or 0),
        int(row.get("total_input_tokens") or 0),
        row.get("last_outcome"),
        row.get("last_summary"),
        files_modified,
        row.get("review_mode") or "on_demand",
        row.get("review_verdict"),
        row.get("last_reviewed_sha"),
        int(row.get("fast_fix_rounds") or 0),
        row.get("idle_expires_at"),
        row.get("ended_at"),
        row.get("specialist_id"),
        row.get("project_id"),
        row.get("chat_session_id"),
        row.get("memory_version_used"),
        row.get("knowledge_sha256"),
        row.get("lease_owner"),
        row.get("parent_dispatch_id"),
        int(row.get("tree_depth") or 1),
    )
    assert record is not None
    return _row(record)


async def get_dispatch(
    dispatch_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"SELECT {_COLUMNS} FROM live_worker_dispatches WHERE id = $1",
        dispatch_id,
    )
    return None if record is None else _row(record)


async def get_dispatch_by_seat(
    task_id: str,
    seat_key: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"SELECT {_COLUMNS} FROM live_worker_dispatches WHERE task_id = $1 AND seat_key = $2",
        task_id,
        seat_key,
    )
    return None if record is None else _row(record)


async def list_dispatches(
    task_id: str | None = None,
    *,
    manager_id: str | None = None,
    coordinator_session_key: str | None = None,
    states: Sequence[str] | None = None,
    role_kind: str | None = None,
    dispatch_kind: str | None = None,
    specialist_id: str | None = None,
    project_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    conn = pool or get_pool()
    clauses: list[str] = []
    args: list[Any] = []
    if task_id is not None:
        args.append(task_id)
        clauses.append(f"task_id = ${len(args)}")
    if manager_id is not None:
        args.append(manager_id)
        clauses.append(f"manager_id = ${len(args)}")
    if coordinator_session_key is not None:
        args.append(coordinator_session_key)
        clauses.append(f"coordinator_session_key = ${len(args)}")
    if states:
        args.append(list(states))
        clauses.append(f"state = ANY(${len(args)}::text[])")
    if role_kind is not None:
        args.append(role_kind)
        clauses.append(f"role_kind = ${len(args)}")
    if dispatch_kind is not None:
        args.append(dispatch_kind)
        clauses.append(f"dispatch_kind = ${len(args)}")
    if specialist_id is not None:
        args.append(specialist_id)
        clauses.append(f"specialist_id = ${len(args)}")
    if project_id is not None:
        args.append(project_id)
        clauses.append(f"project_id = ${len(args)}")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    records = await conn.fetch(
        f"SELECT {_COLUMNS} FROM live_worker_dispatches {where} ORDER BY created_at ASC, id ASC",
        *args,
    )
    return [_row(record) for record in records]


async def list_active_shared_work_dispatches(
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """Return all active writable dispatches in ``shared`` mode across all tasks and direct chats."""
    conn = pool or get_pool()
    records = await conn.fetch(
        f"""
        SELECT {_COLUMNS} FROM live_worker_dispatches
        WHERE role_kind = 'work'
          AND worktree_mode = 'shared'
          AND state IN ('starting', 'working', 'idle')
        ORDER BY created_at ASC, id ASC
        """
    )
    return [_row(record) for record in records]


async def max_event_seq(
    dispatch_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Return the highest persisted coarse event sequence for ``dispatch_id`` (0 when none)."""
    conn = pool or get_pool()
    val = await conn.fetchval(
        "SELECT COALESCE(MAX(seq), 0) FROM live_worker_events WHERE dispatch_id = $1",
        dispatch_id,
    )
    return int(val or 0)


async def append_event(
    dispatch_id: str,
    seq: int,
    kind: str,
    text: str,
    *,
    actor: str = "worker",
    metadata: Mapping[str, Any] | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> None:
    """Persist one coarse live worker event (idempotent on ``(dispatch_id, seq)``)."""
    conn = pool or get_pool()
    eff_actor = actor if actor in ("operator", "coordinator", "worker", "room", "system") else "worker"
    await conn.execute(
        """
        INSERT INTO live_worker_events (dispatch_id, seq, kind, actor, text, metadata)
        VALUES ($1, $2, $3, $4, $5, $6::jsonb)
        ON CONFLICT (dispatch_id, seq) DO NOTHING
        """,
        dispatch_id,
        int(seq),
        str(kind),
        eff_actor,
        str(text or ""),
        json.dumps(dict(metadata or {}), ensure_ascii=False),
    )


async def list_events(
    dispatch_id: str,
    *,
    limit: int = 200,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """Return the latest ``limit`` persisted coarse events for ``dispatch_id``, oldest first."""
    conn = pool or get_pool()
    capped = max(1, min(int(limit or 50), 500))
    rows = await conn.fetch(
        """
        SELECT seq, kind, actor, text, metadata, created_at
        FROM (
            SELECT seq, kind, actor, text, metadata, created_at
            FROM live_worker_events
            WHERE dispatch_id = $1
            ORDER BY seq DESC
            LIMIT $2
        ) sub
        ORDER BY seq ASC
        """,
        dispatch_id,
        capped,
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        meta = r["metadata"]
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = {}
        elif not isinstance(meta, dict):
            meta = {}
        out.append({
            "seq": int(r["seq"]),
            "kind": str(r["kind"]),
            "actor": str(r["actor"]),
            "text": str(r["text"] or ""),
            "metadata": meta,
            "created_at": r["created_at"].isoformat() if isinstance(r["created_at"], datetime) else str(r["created_at"] or ""),
        })
    return out


async def count_by_tasks(
    task_ids: Collection[str],
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, tuple[int, int]]:
    """Return ``{task_id: (active_worker_count, total_worker_count)}``."""
    ids = [tid for tid in task_ids if tid]
    if not ids:
        return {}
    conn = pool or get_pool()
    rows = await conn.fetch(
        """
        SELECT task_id,
               count(*) FILTER (WHERE state IN ('starting', 'working', 'idle'))::int AS active_count,
               count(*)::int AS total_count
        FROM live_worker_dispatches
        WHERE task_id = ANY($1::text[])
        GROUP BY task_id
        """,
        ids,
    )
    return {str(r["task_id"]): (int(r["active_count"]), int(r["total_count"])) for r in rows}


_UPDATABLE_FIELDS = frozenset({
    "title",
    "spec",
    "profile_id",
    "worktree_mode",
    "work_dir",
    "workspace_id",
    "owned_paths",
    "state",
    "keep_open",
    "transport_mode",
    "prompt_signature",
    "provider_session_id",
    "runtime_type",
    "turn_count",
    "cached_input_tokens",
    "total_input_tokens",
    "last_outcome",
    "last_summary",
    "files_modified",
    "review_mode",
    "review_verdict",
    "last_reviewed_sha",
    "fast_fix_rounds",
    "idle_expires_at",
    "ended_at",
    "role_charter",
    "role_key",
    "specialist_id",
    "project_id",
    "dispatch_kind",
    "chat_session_id",
    "memory_version_used",
    "knowledge_sha256",
    "lease_owner",
    "active_ms",
    "cold_start_ms",
    "wasted_active_ms",
    "output_tokens",
    "cache_creation_tokens",
    "cost_usd",
    "wasted_turns",
    "wasted_cost_usd",
    "total_fast_fix_rounds",
    "review_rejections",
    "first_pass_approved",
    "parent_dispatch_id",
    "tree_depth",
    "provider_handle_chain",
    "context_boundary_seq",
    "context_receipts",
    "compaction_gen",
})
_JSON_LIST_FIELDS = frozenset({"owned_paths", "files_modified"})
_JSONB_RAW_FIELDS = frozenset({"provider_handle_chain", "context_receipts"})


async def update_dispatch(
    dispatch_id: str,
    fields: Mapping[str, Any],
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    if not fields:
        return await get_dispatch(dispatch_id, pool=pool)
    unknown = set(fields) - _UPDATABLE_FIELDS
    if unknown:
        raise ValueError(f"unsupported live_worker_dispatches fields: {sorted(unknown)}")
    conn = pool or get_pool()
    assignments: list[str] = []
    args: list[Any] = [dispatch_id]
    for key, value in fields.items():
        if key in _JSON_LIST_FIELDS:
            args.append(json.dumps(list(value or ())))
            assignments.append(f"{key} = ${len(args)}::jsonb")
        elif key in _JSONB_RAW_FIELDS:
            args.append(json.dumps(value if value is not None else ({} if key == "context_receipts" else []), ensure_ascii=False))
            assignments.append(f"{key} = ${len(args)}::jsonb")
        else:
            args.append(value)
            assignments.append(f"{key} = ${len(args)}")
    assignments.append("updated_at = now()")
    record = await conn.fetchrow(
        f"UPDATE live_worker_dispatches SET {', '.join(assignments)} WHERE id = $1 RETURNING {_COLUMNS}",
        *args,
    )
    return None if record is None else _row(record)


async def update_context_receipts(
    dispatch_id: str,
    receipts: Mapping[str, Any],
    *,
    expected_compaction_gen: int | None = None,
    replace: bool = False,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> bool:
    """Persist compact ``context_receipts`` on a dispatch with optional ``compaction_gen`` CAS guard."""
    conn = pool or get_pool()
    payload = json.dumps(dict(receipts), ensure_ascii=False)
    expr = "$2::jsonb" if replace else "COALESCE(context_receipts, '{}'::jsonb) || $2::jsonb"
    if expected_compaction_gen is not None:
        status = await conn.execute(
            f"UPDATE live_worker_dispatches SET context_receipts = {expr}, updated_at = now() "
            "WHERE id = $1 AND compaction_gen = $3",
            dispatch_id, payload, int(expected_compaction_gen),
        )
    else:
        status = await conn.execute(
            f"UPDATE live_worker_dispatches SET context_receipts = {expr}, updated_at = now() "
            "WHERE id = $1",
            dispatch_id, payload,
        )
    return not status.endswith(" 0")


async def append_provider_handle_link(
    dispatch_id: str,
    link: Mapping[str, Any],
    *,
    max_links: int = _MAX_HANDLE_CHAIN_LINKS,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """Append one provider handle lineage entry on a live worker dispatch."""
    conn = pool or get_pool()
    existing = await conn.fetchval(
        "SELECT provider_handle_chain FROM live_worker_dispatches WHERE id = $1",
        dispatch_id,
    )
    chain = _parse_json_dict_list(existing)
    chain.append(dict(link))
    if len(chain) > max_links:
        chain = chain[-max_links:]
    await conn.execute(
        "UPDATE live_worker_dispatches SET provider_handle_chain = $2::jsonb, updated_at = now() "
        "WHERE id = $1",
        dispatch_id, json.dumps(chain, ensure_ascii=False),
    )
    return chain


async def bump_compaction_gen(
    dispatch_id: str,
    *,
    clear_receipts: bool = True,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Increment ``compaction_gen`` on a live worker dispatch and optionally clear ``context_receipts``."""
    conn = pool or get_pool()
    if clear_receipts:
        val = await conn.fetchval(
            "UPDATE live_worker_dispatches SET compaction_gen = compaction_gen + 1, "
            "context_receipts = '{}'::jsonb, updated_at = now() "
            "WHERE id = $1 RETURNING compaction_gen",
            dispatch_id,
        )
    else:
        val = await conn.fetchval(
            "UPDATE live_worker_dispatches SET compaction_gen = compaction_gen + 1, updated_at = now() "
            "WHERE id = $1 RETURNING compaction_gen",
            dispatch_id,
        )
    return int(val or 0)


async def list_expired_idle(
    *,
    now: datetime | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    conn = pool or get_pool()
    cutoff = now or datetime.now(timezone.utc)
    records = await conn.fetch(
        f"""
        SELECT {_COLUMNS} FROM live_worker_dispatches
        WHERE state = 'idle'
          AND NOT keep_open
          AND idle_expires_at IS NOT NULL
          AND idle_expires_at <= $1
        ORDER BY idle_expires_at ASC
        """,
        cutoff,
    )
    return [_row(record) for record in records]


async def release_idle_dispatch_if_still_idle(
    dispatch_id: str,
    *,
    require_expired_before: datetime | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Conditionally release a dispatch only if it is still idle and not ``keep_open``.

    When ``require_expired_before`` is provided, also requires ``idle_expires_at <= require_expired_before``.
    Returns the updated row when released, or ``None`` if the dispatch was concurrently woken or released.
    """
    conn = pool or get_pool()
    if require_expired_before is not None:
        record = await conn.fetchrow(
            f"""
            UPDATE live_worker_dispatches
            SET state = 'released',
                idle_expires_at = NULL,
                ended_at = now(),
                updated_at = now()
            WHERE id = $1
              AND state = 'idle'
              AND NOT keep_open
              AND idle_expires_at IS NOT NULL
              AND idle_expires_at <= $2
            RETURNING {_COLUMNS}
            """,
            dispatch_id,
            require_expired_before,
        )
    else:
        record = await conn.fetchrow(
            f"""
            UPDATE live_worker_dispatches
            SET state = 'released',
                idle_expires_at = NULL,
                ended_at = now(),
                updated_at = now()
            WHERE id = $1
              AND state = 'idle'
              AND NOT keep_open
            RETURNING {_COLUMNS}
            """,
            dispatch_id,
        )
    return None if record is None else _row(record)


async def recover_orphaned_on_startup(
    *,
    exclude_lease_owner: str | None = None,
    task_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> int:
    """Release any live worker rows left in active in-memory states across a server restart.

    Preserves ``provider_session_id`` and ``prompt_signature`` so subsequent dispatches can
    resume the provider session seamlessly. When ``exclude_lease_owner`` is provided, rows owned
    by the current server instance are preserved so reconciliation can safely retry after new
    dispatches have started.
    """
    conn = pool or get_pool()
    clauses = ["state = ANY($1::text[])"]
    args: list[Any] = [list(_ACTIVE_STATES)]
    if exclude_lease_owner is not None:
        args.append(exclude_lease_owner)
        clauses.append(f"(lease_owner IS NULL OR lease_owner <> ${len(args)})")
    if task_id is not None:
        args.append(task_id)
        clauses.append(f"task_id = ${len(args)}")
    where = " AND ".join(clauses)
    rows = await conn.fetch(
        f"""
        UPDATE live_worker_dispatches
        SET state = 'released',
            idle_expires_at = NULL,
            ended_at = COALESCE(ended_at, now()),
            updated_at = now()
        WHERE {where}
        RETURNING id
        """,
        *args,
    )
    return len(rows)


async def set_task_coordinator(
    task_id: str,
    *,
    coordinator_mode: str,
    coordinator_session_key: str | None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> None:
    conn = pool or get_pool()
    await conn.execute(
        """
        UPDATE tasks
        SET coordinator_mode = $2,
            coordinator_session_key = $3,
            updated_at = now()
        WHERE id = $1
        """,
        task_id,
        coordinator_mode,
        coordinator_session_key,
    )


async def set_task_review_enabled(
    task_id: str,
    review_enabled: bool | None,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> None:
    conn = pool or get_pool()
    await conn.execute(
        "UPDATE tasks SET review_enabled = $2, updated_at = now() WHERE id = $1",
        task_id,
        review_enabled,
    )


async def mark_first_worker_started(
    task_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> None:
    conn = pool or get_pool()
    await conn.execute(
        "UPDATE tasks SET first_worker_started_at = COALESCE(first_worker_started_at, now()) WHERE id = $1",
        task_id,
    )


async def increment_human_interventions(
    task_id: str,
    delta: int = 1,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> None:
    if delta <= 0:
        return
    conn = pool or get_pool()
    await conn.execute(
        "UPDATE tasks SET human_interventions = human_interventions + $2 WHERE id = $1",
        task_id,
        int(delta),
    )


_TASK_COORDINATOR_COLUMNS = (
    "id, manager_id, status, title, requirement, project_id, work_dir, "
    "coordinator_mode, coordinator_session_key, review_enabled, created_at, updated_at"
)


async def get_task_coordinator(
    task_id: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"SELECT {_TASK_COORDINATOR_COLUMNS} FROM tasks WHERE id = $1",
        task_id,
    )
    return None if record is None else dict(record)


async def get_task_coordinators(
    task_ids: Collection[str],
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, dict[str, Any]]:
    """Batch-load task coordinator metadata keyed by ``task_id``.

    Returns ``{}`` with zero DB queries when ``task_ids`` contains no non-empty IDs.
    """
    ids = list(dict.fromkeys(str(tid) for tid in task_ids if tid))
    if not ids:
        return {}
    conn = pool or get_pool()
    records = await conn.fetch(
        f"SELECT {_TASK_COORDINATOR_COLUMNS} FROM tasks WHERE id = ANY($1::text[])",
        ids,
    )
    return {str(record["id"]): dict(record) for record in records}


async def list_employee_tasks_for_manager(
    manager_id: str,
    *,
    limit: int = 50,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    from . import task_archive

    conn = pool or get_pool()
    records = await conn.fetch(
        """
        SELECT id, manager_id, status, title, requirement, project_id, work_dir,
               coordinator_mode, coordinator_session_key, review_enabled, created_at, updated_at
        FROM tasks
        WHERE manager_id = $1
          AND (coordinator_mode = 'employee' OR coordinator_session_key IS NOT NULL)
        ORDER BY updated_at DESC, created_at DESC
        LIMIT $2
        """,
        manager_id,
        limit,
    )
    archived = await task_archive.archived_ids(pool=pool)
    return [dict(record) for record in records if str(record["id"]) not in archived]


async def list_active_employee_tasks(
    *,
    manager_id: str | None = None,
    project_ids: Sequence[str] | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """Active (executing/waiting/planning/etc.) employee-mode tasks for overview projections."""
    from . import tasks as db_tasks

    conn = pool or get_pool()
    clauses = ["coordinator_mode = 'employee'", "status = ANY($1::text[])"]
    args: list[Any] = [list(db_tasks.ACTIVE_STATUSES)]
    if project_ids is not None:
        args.append(list(project_ids))
        clauses.append(f"project_id = ANY(${len(args)}::text[])")
    elif manager_id is not None:
        args.append(manager_id)
        clauses.append(f"manager_id = ${len(args)}")
    where = " AND ".join(clauses)
    records = await conn.fetch(
        f"""
        SELECT id, manager_id, status, title, goal_id, requirement, project_id, coordinator_session_key
        FROM tasks
        WHERE {where}
        ORDER BY updated_at DESC, created_at DESC
        """,
        *args,
    )
    return [dict(record) for record in records]


async def active_employee_task_ids(
    statuses: Sequence[str],
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[str]:
    """Return active ``employee``-mode task IDs to preserve and wake across server restarts."""
    conn = pool or get_pool()
    records = await conn.fetch(
        """
        SELECT id
        FROM tasks
        WHERE status = ANY($1::text[])
          AND completed_at IS NULL
          AND coordinator_mode = 'employee'
        ORDER BY created_at, id
        """,
        list(statuses),
    )
    return [str(record["id"]) for record in records]
