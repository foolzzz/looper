"""First-class Bot Session storage, mutable ``project_id`` binding, recursive Worker trees, and legacy Task backfill.

A Bot Session lives in ``manager_sessions`` keyed by ``(manager_id, session_key)`` with:
- direct nullable, mutable ``project_id`` (updated anytime via ``update_session``);
- ``lifecycle_state`` (``'active'`` | ``'archived'``), replacing terminal batch task states;
- optional ``legacy_task_id`` linking 1:1 to historical/facade ``tasks`` rows;
- recursive Bot-owned Worker Sessions in ``live_worker_dispatches`` (``parent_dispatch_id``, ``tree_depth`` 1..4).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from . import task_archive as db_task_archive
from .connection import _connection, get_pool

logger = logging.getLogger(__name__)

MAX_WORKER_TREE_DEPTH = 4
DEFAULT_AUTO_ARCHIVE_IDLE_SECONDS = 86_400
ACTIVE_WORKER_STATES = ("starting", "working", "idle", "stopping")
LIVE_TASK_STATUSES = (
    "pending", "assigned", "running", "executing", "planning", "verifying",
    "waiting_user", "awaiting_budget", "waiting", "init", "draft", "stopping",
)
_WORKSPACE_ID_RE = re.compile(r"^ws-[0-9a-f]{32}$")
_UNSET = object()


def new_workspace_session_id() -> str:
    """Server-generated id for a first-class workspace Bot Session (``ws-<32 hex>``)."""
    return "ws-" + uuid.uuid4().hex


def workspace_session_key(session_id: str) -> str:
    """Canonical ``manager_sessions.session_key`` for a workspace Bot Session."""
    return f"workspace:web:{session_id}"


def split_session_key(session_key: str) -> tuple[str, str, str]:
    """Split ``kind:channel_id:chat[~fingerprint]`` into ``(kind, channel_id, chat)``."""
    base = session_key.split("~", 1)[0]
    kind, sep1, rest = base.partition(":")
    channel_id, sep2, chat = rest.partition(":")
    if not sep1 or not sep2 or not kind or not channel_id or not chat:
        raise ValueError(f"invalid session_key: {session_key!r}")
    return kind, channel_id, chat


def chat_thread_id_for_session(kind: str, channel_id: str, chat: str, legacy_task_id: str | None) -> str:
    """Resolve the ``chat_messages.session_id`` thread identifier for a Bot Session."""
    if legacy_task_id:
        return f"task-chat:{legacy_task_id}"
    if kind in ("operator", "workspace"):
        return chat
    if kind == "task":
        return f"task-chat:{chat}"
    if kind == "main":
        return "main"
    return f"{channel_id}:{chat}"


def chat_thread_aliases_for_session(session_key: str, legacy_task_id: str | None = None) -> tuple[str, ...]:
    """All ``chat_messages.session_id`` aliases that may hold messages for ``session_key``.

    Covers both canonical chat thread ids (e.g. ``ws-<id>``, ``task-chat:<tid>``) and raw ``session_key``
    deliveries (e.g. ``workspace:web:ws-<id>``, ``task:web:<tid>``) without leaking across other sessions.
    """
    seen: list[str] = []

    def _add(val: str | None) -> None:
        cleaned = (val or "").strip()
        if cleaned and cleaned not in seen:
            seen.append(cleaned)

    if session_key == "main":
        _add("main")
        _add("default")
        return tuple(seen)
    try:
        kind, channel_id, chat = split_session_key(session_key)
    except ValueError:
        _add(session_key)
        if legacy_task_id:
            _add(f"task-chat:{legacy_task_id}")
        return tuple(seen)
    _add(chat_thread_id_for_session(kind, channel_id, chat, legacy_task_id))
    _add(session_key)
    if kind == "task":
        _add(f"task-chat:{chat}")
        _add(chat)
    elif legacy_task_id:
        _add(f"task-chat:{legacy_task_id}")
        _add(f"task:web:{legacy_task_id}")
    return tuple(seen)


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _normalize_realpath(path: str | None) -> str | None:
    raw = (path or "").strip()
    if not raw:
        return None
    try:
        expanded = os.path.expanduser(raw)
        return os.path.realpath(expanded)
    except OSError:
        return os.path.normpath(raw)


def match_project_id_in_rows(
    work_dir: str | None,
    project_rows: Sequence[Mapping[str, Any]],
) -> str | None:
    """Longest-prefix boundary match from ``work_dir`` against ``project_rows`` (pure helper)."""
    target = _normalize_realpath(work_dir)
    if not target:
        return None
    best_id: str | None = None
    best_len = -1
    for row in project_rows:
        pid = str(row.get("id") or "").strip()
        pdir = _normalize_realpath(row.get("work_dir"))
        if not pid or not pdir:
            continue
        if target == pdir or target.startswith(pdir.rstrip(os.sep) + os.sep):
            if len(pdir) > best_len:
                best_len = len(pdir)
                best_id = pid
    return best_id


async def match_project_for_work_dir(
    work_dir: str | None,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> str | None:
    """Resolve the most specific registered ``project_id`` whose ``work_dir`` contains ``work_dir``."""
    if not (work_dir or "").strip():
        return None
    conn = pool or get_pool()
    rows = await conn.fetch("SELECT id, work_dir FROM projects WHERE coalesce(btrim(work_dir), '') <> ''")
    return match_project_id_in_rows(work_dir, rows)


async def maybe_populate_session_project(
    manager_id: str,
    session_key: str,
    work_dir: str | None,
    *,
    project_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> str | None:
    """Set ``manager_sessions.project_id`` ONLY when it is currently NULL.

    Never overwrites an explicitly configured ``project_id``. Returns the matched ``project_id`` if written.
    """
    resolved = (project_id or "").strip() or await match_project_for_work_dir(work_dir, pool=pool)
    if not resolved:
        return None
    conn = pool or get_pool()
    updated = await conn.fetchval(
        """
        UPDATE manager_sessions
        SET project_id = $3
        WHERE manager_id = $1
          AND session_key = $2
          AND project_id IS NULL
        RETURNING project_id
        """,
        manager_id,
        session_key,
        resolved,
    )
    return str(updated) if updated else None


def _derive_task_lifecycle(
    task: Mapping[str, Any],
    archived_task_ids: set[str],
    now: datetime,
) -> tuple[str, datetime | None]:
    tid = str(task["id"])
    if tid in archived_task_ids:
        return "archived", task.get("completed_at") or task.get("updated_at") or now
    status = str(task.get("status") or "").lower()
    if status in LIVE_TASK_STATUSES:
        return "active", None
    updated_at = task.get("completed_at") or task.get("updated_at") or task.get("created_at") or now
    if isinstance(updated_at, str):
        try:
            updated_at = datetime.fromisoformat(updated_at)
        except ValueError:
            updated_at = now
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    if status in ("failed", "stopped", "error", "blocked", "stuck", "timed_out", "interrupted"):
        if updated_at >= now - timedelta(days=7):
            return "active", None
        return "archived", updated_at
    if updated_at >= now - timedelta(days=3):
        return "active", None
    return "archived", updated_at


async def sync_task_to_session(
    task: Mapping[str, Any],
    *,
    archived: bool | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Idempotently mirror a ``tasks`` row into its Bot's ``manager_sessions`` row."""
    conn = pool or get_pool()
    tid = str(task.get("id") or "").strip()
    if not tid:
        return None
    manager_id = str(task.get("manager_id") or "manager").strip() or "manager"
    raw_key = str(task.get("coordinator_session_key") or "").strip() or f"task:web:{tid}"
    try:
        kind, channel_id, chat = split_session_key(raw_key)
    except ValueError:
        kind, channel_id, chat = "task", "web", tid
        raw_key = f"task:web:{tid}"

    raw_title = str(task.get("title") or "").strip()
    req_head = re.sub(r"\s+", " ", str(task.get("requirement") or "").strip())[:80]
    title = (raw_title or req_head or tid)[:120]
    work_dir = str(task.get("workspace_dir") or task.get("work_dir") or "").strip() or None
    project_id = str(task.get("project_id") or "").strip() or None
    last_error = str(task.get("error") or "").strip() or None
    now = datetime.now(timezone.utc)

    if archived is True:
        lifecycle_state = "archived"
        archived_at: datetime | None = now
    elif archived is False:
        lifecycle_state = "active"
        archived_at = None
    else:
        archived_ids = await db_task_archive.archived_ids(pool=conn)
        lifecycle_state, archived_at = _derive_task_lifecycle(task, archived_ids, now)

    auto_archive = DEFAULT_AUTO_ARCHIVE_IDLE_SECONDS if task.get("schedule_id") else None
    last_active = task.get("updated_at") or task.get("created_at") or now

    record = await conn.fetchrow(
        """
        INSERT INTO manager_sessions (
            manager_id, session_key, kind, channel_id, chat,
            title, project_id, lifecycle_state, archived_at, auto_archive_idle_seconds,
            primary_work_dir, last_error, legacy_task_id, created_at, last_active_at
        )
        VALUES (
            $1, $2, $3, $4, $5,
            $6, $7, $8, $9, $10,
            $11, $12, $13, COALESCE($14, now()), COALESCE($15, now())
        )
        ON CONFLICT (manager_id, session_key) DO UPDATE SET
            title = COALESCE(NULLIF(btrim(manager_sessions.title), ''), EXCLUDED.title),
            project_id = COALESCE(manager_sessions.project_id, EXCLUDED.project_id),
            primary_work_dir = COALESCE(EXCLUDED.primary_work_dir, manager_sessions.primary_work_dir),
            last_error = EXCLUDED.last_error,
            legacy_task_id = COALESCE(manager_sessions.legacy_task_id, EXCLUDED.legacy_task_id),
            lifecycle_state = CASE
                WHEN $16::boolean IS TRUE THEN 'archived'
                WHEN $16::boolean IS FALSE THEN 'active'
                ELSE manager_sessions.lifecycle_state
            END,
            archived_at = CASE
                WHEN $16::boolean IS TRUE THEN COALESCE(manager_sessions.archived_at, now())
                WHEN $16::boolean IS FALSE THEN NULL
                ELSE manager_sessions.archived_at
            END,
            last_active_at = GREATEST(manager_sessions.last_active_at, EXCLUDED.last_active_at)
        RETURNING manager_id, session_key, kind, channel_id, chat, title, project_id,
                  lifecycle_state, archived_at, auto_archive_idle_seconds, primary_work_dir,
                  worktree_path, worktree_branch, last_error, legacy_task_id, created_at, last_active_at
        """,
        manager_id,
        raw_key,
        kind,
        channel_id,
        chat,
        title,
        project_id,
        lifecycle_state,
        archived_at,
        auto_archive,
        work_dir,
        last_error,
        tid,
        task.get("created_at"),
        last_active,
        archived,
    )
    return None if record is None else dict(record)


async def backfill_legacy_tasks(
    *,
    batch_size: int = 500,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, int]:
    """Primary-key paginated, idempotent backfill of legacy ``tasks`` and ``operator_sessions`` into ``manager_sessions``."""
    conn = pool or get_pool()
    safe_batch = max(1, min(int(batch_size), 500))
    archived_ids = await db_task_archive.archived_ids(pool=conn)
    now = datetime.now(timezone.utc)
    backfilled_tasks = 0
    synced_operator = 0

    last_id = ""
    while True:
        rows = await conn.fetch(
            """
            SELECT t.id, t.manager_id, t.coordinator_session_key, t.title, t.requirement,
                   t.project_id, t.work_dir, t.workspace_dir, t.status, t.error,
                   t.schedule_id, t.created_at, t.updated_at, t.completed_at
            FROM tasks t
            WHERE t.id > $1
              AND NOT EXISTS (
                  SELECT 1 FROM manager_sessions ms WHERE ms.legacy_task_id = t.id
              )
            ORDER BY t.id ASC
            LIMIT $2
            """,
            last_id,
            safe_batch,
        )
        if not rows:
            break
        for row in rows:
            last_id = str(row["id"])
            lifecycle_state, archived_at = _derive_task_lifecycle(row, archived_ids, now)
            tid = str(row["id"])
            manager_id = str(row["manager_id"] or "manager").strip() or "manager"
            raw_key = str(row["coordinator_session_key"] or "").strip() or f"task:web:{tid}"
            try:
                kind, channel_id, chat = split_session_key(raw_key)
            except ValueError:
                kind, channel_id, chat = "task", "web", tid
                raw_key = f"task:web:{tid}"
            title = (
                str(row["title"] or "").strip()
                or re.sub(r"\s+", " ", str(row["requirement"] or "").strip())[:80]
                or tid
            )[:120]
            work_dir = str(row["workspace_dir"] or row["work_dir"] or "").strip() or None
            auto_archive = DEFAULT_AUTO_ARCHIVE_IDLE_SECONDS if row["schedule_id"] else None
            await conn.execute(
                """
                INSERT INTO manager_sessions (
                    manager_id, session_key, kind, channel_id, chat,
                    title, project_id, lifecycle_state, archived_at, auto_archive_idle_seconds,
                    primary_work_dir, last_error, legacy_task_id, created_at, last_active_at
                )
                VALUES (
                    $1, $2, $3, $4, $5,
                    $6, $7, $8, $9, $10,
                    $11, $12, $13, COALESCE($14, now()), COALESCE($15, now())
                )
                ON CONFLICT (manager_id, session_key) DO UPDATE SET
                    title = COALESCE(NULLIF(btrim(manager_sessions.title), ''), EXCLUDED.title),
                    project_id = COALESCE(manager_sessions.project_id, EXCLUDED.project_id),
                    primary_work_dir = COALESCE(manager_sessions.primary_work_dir, EXCLUDED.primary_work_dir),
                    last_error = COALESCE(manager_sessions.last_error, EXCLUDED.last_error),
                    legacy_task_id = COALESCE(manager_sessions.legacy_task_id, EXCLUDED.legacy_task_id)
                """,
                manager_id,
                raw_key,
                kind,
                channel_id,
                chat,
                title,
                row["project_id"],
                lifecycle_state,
                archived_at,
                auto_archive,
                work_dir,
                row["error"],
                tid,
                row["created_at"],
                row["updated_at"] or row["created_at"],
            )
            backfilled_tasks += 1
        if len(rows) < safe_batch:
            break

    # Mirror operator_sessions metadata onto manager_sessions rows.
    op_rows = await conn.fetch(
        """
        SELECT manager_id, thread_id, name, state, selected_profile_id, created_at, archived_at
        FROM operator_sessions
        ORDER BY created_at ASC
        LIMIT 4000
        """
    )
    for op in op_rows:
        skey = f"operator:web:{op['thread_id']}"
        await conn.execute(
            """
            INSERT INTO manager_sessions (
                manager_id, session_key, kind, channel_id, chat,
                profile_id, title, lifecycle_state, archived_at, created_at, last_active_at
            )
            VALUES ($1, $2, 'operator', 'web', $3, $4, $5, $6, $7, COALESCE($8, now()), COALESCE($8, now()))
            ON CONFLICT (manager_id, session_key) DO UPDATE SET
                title = COALESCE(NULLIF(btrim(manager_sessions.title), ''), EXCLUDED.title),
                lifecycle_state = EXCLUDED.lifecycle_state,
                archived_at = EXCLUDED.archived_at
            """,
            op["manager_id"],
            skey,
            op["thread_id"],
            op["selected_profile_id"],
            op["name"],
            "archived" if op["state"] == "archived" else "active",
            op["archived_at"],
            op["created_at"],
        )
        synced_operator += 1

    return {"backfilled_tasks": backfilled_tasks, "synced_operator_sessions": synced_operator}


async def create_session(
    *,
    bot_id: str = "manager",
    title: str | None = None,
    project_id: str | None = None,
    work_dir: str | None = None,
    profile_id: str | None = None,
    auto_archive_idle_seconds: int | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Create a new first-class Bot Session (``workspace:web:ws-<hex>``) with optional mutable ``project_id``."""
    conn = pool or get_pool()
    sid = new_workspace_session_id()
    skey = workspace_session_key(sid)
    clean_title = (title or "").strip()[:120] or None
    clean_project = (project_id or "").strip() or None
    clean_dir = (work_dir or "").strip() or None

    if clean_project is None and clean_dir:
        clean_project = await match_project_for_work_dir(clean_dir, pool=conn)

    if clean_project is not None and clean_dir is None:
        proj_dir = await conn.fetchval("SELECT work_dir FROM projects WHERE id = $1", clean_project)
        if proj_dir and str(proj_dir).strip():
            clean_dir = str(proj_dir).strip()

    async with _connection(conn) as db_conn:
        own = not db_conn.is_in_transaction()
        async with db_conn.transaction() if own else _null_ctx():
            await db_conn.execute(
                """
                INSERT INTO manager_sessions (
                    manager_id, session_key, kind, channel_id, chat,
                    profile_id, title, project_id, lifecycle_state,
                    auto_archive_idle_seconds, primary_work_dir,
                    created_at, last_active_at
                )
                VALUES ($1, $2, 'workspace', 'web', $3, $4, $5, $6, 'active', $7, $8, now(), now())
                """,
                bot_id,
                skey,
                sid,
                profile_id,
                clean_title,
                clean_project,
                auto_archive_idle_seconds,
                clean_dir,
            )
            await db_conn.execute(
                "INSERT INTO chat_threads (session_id, manager_id, client_id) VALUES ($1, $2, NULL) "
                "ON CONFLICT (session_id) DO NOTHING",
                sid,
                bot_id,
            )
    row = await get_session(bot_id=bot_id, session_key=skey, pool=conn)
    assert row is not None
    return row


class _null_ctx:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_args: object) -> None:
        return None


def _derive_runtime_state(
    *,
    waiting_gates: int,
    active_worker_count: int,
    task_status: str | None,
) -> str:
    if waiting_gates > 0 or task_status in ("waiting_user", "awaiting_budget"):
        return "needs_you"
    if active_worker_count > 0 or task_status in ("running", "executing", "planning", "verifying", "assigned", "pending"):
        return "working"
    return "idle"


def _serialize_session_row(row: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(row["kind"])
    channel_id = str(row["channel_id"])
    chat = str(row["chat"])
    legacy_task_id = str(row["legacy_task_id"]) if row.get("legacy_task_id") else None
    waiting_gates = int(row.get("waiting_gates") or 0)
    active_workers = int(row.get("active_worker_count") or 0)
    total_workers = int(row.get("total_worker_count") or 0)
    task_status = str(row["task_status"]) if row.get("task_status") else None
    runtime_state = _derive_runtime_state(
        waiting_gates=waiting_gates,
        active_worker_count=active_workers,
        task_status=task_status,
    )
    title = (
        str(row.get("title") or "").strip()
        or str(row.get("task_title") or "").strip()
        or (legacy_task_id or chat)
    )
    worker_pids_raw = row.get("worker_project_ids") or []
    worker_pids = [str(p) for p in worker_pids_raw if p]
    lifecycle_state = str(row.get("lifecycle_state") or "active")
    return {
        "bot_id": str(row["manager_id"]),
        "bot_name": str(row.get("bot_name") or row["manager_id"]),
        "session_key": str(row["session_key"]),
        "chat_session_id": chat_thread_id_for_session(kind, channel_id, chat, legacy_task_id),
        "kind": kind,
        "channel": channel_id,
        "title": title,
        "project_id": str(row["project_id"]) if row.get("project_id") else None,
        "project_name": str(row["project_name"]) if row.get("project_name") else None,
        "worker_project_ids": worker_pids,
        "lifecycle_state": lifecycle_state,
        "runtime_state": runtime_state,
        "status": "archived" if lifecycle_state == "archived" else runtime_state,
        "match_kind": str(row.get("match_kind") or "primary"),
        "last_error": str(row["last_error"]) if row.get("last_error") else None,
        "primary_work_dir": str(row["primary_work_dir"]) if row.get("primary_work_dir") else None,
        "worktree_path": str(row["worktree_path"]) if row.get("worktree_path") else None,
        "worktree_branch": str(row["worktree_branch"]) if row.get("worktree_branch") else None,
        "auto_archive_idle_seconds": (
            int(row["auto_archive_idle_seconds"]) if row.get("auto_archive_idle_seconds") is not None else None
        ),
        "legacy_task_id": legacy_task_id,
        "task_status": task_status,
        "coordinator_mode": str(row["coordinator_mode"]) if row.get("coordinator_mode") else None,
        "waiting_gates": waiting_gates,
        "active_worker_count": active_workers,
        "total_worker_count": total_workers,
        "created_at": _stamp(row.get("created_at")),
        "last_active_at": _stamp(row.get("last_active_at")),
        "archived_at": _stamp(row.get("archived_at")),
    }


_SESSION_SELECT_SQL = """
    SELECT
        ms.manager_id,
        COALESCE(m.name, ms.manager_id) AS bot_name,
        ms.session_key,
        ms.kind,
        ms.channel_id,
        ms.chat,
        ms.title,
        ms.project_id,
        p.name AS project_name,
        ms.lifecycle_state,
        ms.archived_at,
        ms.auto_archive_idle_seconds,
        ms.primary_work_dir,
        ms.worktree_path,
        ms.worktree_branch,
        ms.last_error,
        ms.legacy_task_id,
        ms.created_at,
        ms.last_active_at,
        t.status AS task_status,
        t.title AS task_title,
        t.coordinator_mode AS coordinator_mode,
        COALESCE(g.waiting_gates, 0) AS waiting_gates,
        COALESCE(w.active_worker_count, 0) AS active_worker_count,
        COALESCE(w.total_worker_count, 0) AS total_worker_count,
        COALESCE(w.worker_project_ids, ARRAY[]::text[]) AS worker_project_ids
    FROM manager_sessions ms
    LEFT JOIN managers m ON m.id = ms.manager_id
    LEFT JOIN projects p ON p.id = ms.project_id
    LEFT JOIN tasks t ON t.id = ms.legacy_task_id
    LEFT JOIN LATERAL (
        SELECT count(*)::int AS waiting_gates
        FROM task_user_gates ug
        WHERE ms.legacy_task_id IS NOT NULL
          AND ug.task_id = ms.legacy_task_id
          AND ug.state IN ('open', 'discussing')
    ) g ON true
    LEFT JOIN LATERAL (
        SELECT
            count(*) FILTER (WHERE d.state IN ('starting', 'working', 'idle', 'stopping'))::int AS active_worker_count,
            count(*)::int AS total_worker_count,
            COALESCE(array_agg(DISTINCT d.project_id) FILTER (WHERE d.project_id IS NOT NULL), ARRAY[]::text[]) AS worker_project_ids
        FROM live_worker_dispatches d
        WHERE (d.manager_id = ms.manager_id AND d.coordinator_session_key = ms.session_key)
           OR (ms.legacy_task_id IS NOT NULL AND d.task_id = ms.legacy_task_id)
    ) w ON true
"""


async def get_session(
    *,
    bot_id: str | None = None,
    session_key: str | None = None,
    legacy_task_id: str | None = None,
    chat_session_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Resolve one Bot Session by ``(bot_id, session_key)``, ``legacy_task_id``, or ``chat_session_id``."""
    conn = pool or get_pool()
    if bot_id and session_key:
        rec = await conn.fetchrow(
            f"{_SESSION_SELECT_SQL} WHERE ms.manager_id = $1 AND ms.session_key = $2",
            bot_id,
            session_key,
        )
        return None if rec is None else _serialize_session_row(rec)
    if legacy_task_id:
        rec = await conn.fetchrow(
            f"{_SESSION_SELECT_SQL} WHERE ms.legacy_task_id = $1",
            legacy_task_id,
        )
        if rec is None:
            task = await conn.fetchrow("SELECT * FROM tasks WHERE id = $1", legacy_task_id)
            if task is not None:
                await sync_task_to_session(task, pool=conn)
                rec = await conn.fetchrow(
                    f"{_SESSION_SELECT_SQL} WHERE ms.legacy_task_id = $1",
                    legacy_task_id,
                )
        return None if rec is None else _serialize_session_row(rec)
    if chat_session_id:
        if chat_session_id.startswith("task-chat:"):
            return await get_session(legacy_task_id=chat_session_id.removeprefix("task-chat:"), pool=conn)
        where = "ms.chat = $1"
        args: list[Any] = [chat_session_id]
        if bot_id:
            where += " AND ms.manager_id = $2"
            args.append(bot_id)
        rec = await conn.fetchrow(
            f"{_SESSION_SELECT_SQL} WHERE {where} ORDER BY ms.last_active_at DESC LIMIT 1",
            *args,
        )
        return None if rec is None else _serialize_session_row(rec)
    return None


def _encode_cursor(last_active_at: datetime, manager_id: str, session_key: str) -> str:
    ts = last_active_at if last_active_at.tzinfo is not None else last_active_at.replace(tzinfo=timezone.utc)
    raw = json.dumps([ts.isoformat(), manager_id, session_key], separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[datetime, str, str]:
    try:
        parsed = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        if not isinstance(parsed, list) or len(parsed) != 3:
            raise ValueError
        ts = datetime.fromisoformat(str(parsed[0]))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts, str(parsed[1]), str(parsed[2])
    except Exception as exc:
        raise ValueError("invalid sessions cursor") from exc


async def list_sessions(
    *,
    bot_id: str | None = None,
    project_id: str | None = None,
    include_worker_projects: bool = True,
    lifecycle_state: str = "active",
    runtime_state: str | None = None,
    query: str | None = None,
    cursor: str | None = None,
    limit: int = 50,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """List Bot Sessions with optional Bot, Project (primary + child worker), lifecycle, runtime, and search filters."""
    conn = pool or get_pool()
    safe_limit = max(1, min(int(limit), 100))
    clauses = ["ms.kind <> 'client'"]
    args: list[Any] = []

    if bot_id:
        args.append(bot_id)
        clauses.append(f"ms.manager_id = ${len(args)}")
    if lifecycle_state in ("active", "archived"):
        args.append(lifecycle_state)
        clauses.append(f"ms.lifecycle_state = ${len(args)}")
    if project_id:
        args.append(project_id)
        p_idx = len(args)
        if include_worker_projects:
            clauses.append(
                f"(ms.project_id = ${p_idx} OR EXISTS ("
                f"SELECT 1 FROM live_worker_dispatches wd "
                f"WHERE ((wd.manager_id = ms.manager_id AND wd.coordinator_session_key = ms.session_key) "
                f"OR (ms.legacy_task_id IS NOT NULL AND wd.task_id = ms.legacy_task_id)) "
                f"AND wd.project_id = ${p_idx}))"
            )
        else:
            clauses.append(f"ms.project_id = ${p_idx}")
    if query and query.strip():
        args.append(f"%{query.strip()}%")
        q_idx = len(args)
        clauses.append(
            f"(coalesce(ms.title, '') ILIKE ${q_idx} OR coalesce(t.title, '') ILIKE ${q_idx} "
            f"OR ms.session_key ILIKE ${q_idx} OR coalesce(ms.legacy_task_id, '') ILIKE ${q_idx})"
        )
    if cursor:
        cur_ts, cur_mgr, cur_key = _decode_cursor(cursor)
        args.extend([cur_ts, cur_mgr, cur_key])
        c_ts, c_mgr, c_key = len(args) - 2, len(args) - 1, len(args)
        clauses.append(f"(ms.last_active_at, ms.manager_id, ms.session_key) < (${c_ts}, ${c_mgr}, ${c_key})")

    fetch_limit = safe_limit + 1 if not runtime_state else min(400, (safe_limit + 1) * 4)
    args.append(fetch_limit)
    sql = (
        f"{_SESSION_SELECT_SQL} "
        f"WHERE {' AND '.join(clauses)} "
        f"ORDER BY ms.last_active_at DESC, ms.manager_id DESC, ms.session_key DESC "
        f"LIMIT ${len(args)}"
    )
    records = await conn.fetch(sql, *args)
    items: list[dict[str, Any]] = []
    next_cursor: str | None = None
    matched_records: list[asyncpg.Record] = []
    for rec in records:
        item = _serialize_session_row(rec)
        if project_id:
            item["match_kind"] = "primary" if item["project_id"] == project_id else "worker"
        if runtime_state and item["runtime_state"] != runtime_state:
            continue
        if len(items) == safe_limit:
            last_rec = matched_records[-1]
            next_cursor = _encode_cursor(
                last_rec["last_active_at"], str(last_rec["manager_id"]), str(last_rec["session_key"])
            )
            break
        items.append(item)
        matched_records.append(rec)
    return {"items": items, "next_cursor": next_cursor}


async def update_session(
    bot_id: str,
    session_key: str,
    *,
    title: Any = _UNSET,
    project_id: Any = _UNSET,
    primary_work_dir: Any = _UNSET,
    auto_archive_idle_seconds: Any = _UNSET,
    last_error: Any = _UNSET,
    worktree_path: Any = _UNSET,
    worktree_branch: Any = _UNSET,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Update mutable attributes (including setting, rebinding, or clearing ``project_id``) on a Bot Session."""
    conn = pool or get_pool()
    sets: list[str] = []
    args: list[Any] = [bot_id, session_key]

    def _add(col: str, val: Any) -> None:
        args.append(val)
        sets.append(f"{col} = ${len(args)}")

    if title is not _UNSET:
        _add("title", (str(title).strip()[:120] or None) if title is not None else None)
    if project_id is not _UNSET:
        _add("project_id", (str(project_id).strip() or None) if project_id is not None else None)
    if primary_work_dir is not _UNSET:
        _add("primary_work_dir", (str(primary_work_dir).strip() or None) if primary_work_dir is not None else None)
    if auto_archive_idle_seconds is not _UNSET:
        _add("auto_archive_idle_seconds", auto_archive_idle_seconds)
    if last_error is not _UNSET:
        _add("last_error", last_error)
    if worktree_path is not _UNSET:
        _add("worktree_path", worktree_path)
    if worktree_branch is not _UNSET:
        _add("worktree_branch", worktree_branch)

    if not sets:
        return await get_session(bot_id=bot_id, session_key=session_key, pool=conn)

    async with _connection(conn) as db_conn:
        own = not db_conn.is_in_transaction()
        async with db_conn.transaction() if own else _null_ctx():
            updated = await db_conn.fetchrow(
                f"UPDATE manager_sessions SET {', '.join(sets)} "
                f"WHERE manager_id = $1 AND session_key = $2 "
                f"RETURNING legacy_task_id, project_id, title",
                *args,
            )
            if updated is None:
                return None
            # Keep mirrored legacy task project_id/title aligned when non-null.
            legacy_tid = updated["legacy_task_id"]
            if legacy_tid:
                if project_id is not _UNSET and updated["project_id"] is not None:
                    await db_conn.execute(
                        "UPDATE tasks SET project_id = $2, updated_at = now() WHERE id = $1",
                        legacy_tid,
                        updated["project_id"],
                    )
                if title is not _UNSET and updated["title"]:
                    await db_conn.execute(
                        "UPDATE tasks SET title = $2, updated_at = now() WHERE id = $1",
                        legacy_tid,
                        updated["title"],
                    )
            # Keep operator_sessions title aligned when renaming an operator session.
            if title is not _UNSET and session_key.startswith("operator:web:") and updated["title"]:
                thread_id = session_key.removeprefix("operator:web:")
                await db_conn.execute(
                    "UPDATE operator_sessions SET name = $3, name_key = lower($3), name_updated_at = now() "
                    "WHERE manager_id = $1 AND thread_id = $2",
                    bot_id,
                    thread_id,
                    updated["title"][:40],
                )
    return await get_session(bot_id=bot_id, session_key=session_key, pool=conn)


async def set_lifecycle_state(
    bot_id: str,
    session_key: str,
    *,
    state: str,
    clear_auto_archive: bool = False,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Transition ``lifecycle_state`` between ``'active'`` and ``'archived'`` and sync legacy mirrors."""
    conn = pool or get_pool()
    archived = state == "archived"
    extra = ", auto_archive_idle_seconds = NULL" if clear_auto_archive else ""
    async with _connection(conn) as db_conn:
        own = not db_conn.is_in_transaction()
        async with db_conn.transaction() if own else _null_ctx():
            row = await db_conn.fetchrow(
                f"""
                UPDATE manager_sessions
                SET lifecycle_state = $3,
                    archived_at = CASE WHEN $3 = 'archived' THEN COALESCE(archived_at, now()) ELSE NULL END
                    {extra}
                WHERE manager_id = $1 AND session_key = $2
                RETURNING legacy_task_id
                """,
                bot_id,
                session_key,
                state,
            )
            if row is None:
                return None
            if session_key.startswith("operator:web:"):
                thread_id = session_key.removeprefix("operator:web:")
                await db_conn.execute(
                    "UPDATE operator_sessions SET state = $3, archived_at = CASE WHEN $3 = 'archived' THEN now() ELSE NULL END "
                    "WHERE manager_id = $1 AND thread_id = $2",
                    bot_id,
                    thread_id,
                    state,
                )
            legacy_tid = row["legacy_task_id"]
            if legacy_tid:
                if archived:
                    tstatus = await db_conn.fetchval("SELECT status FROM tasks WHERE id = $1", legacy_tid)
                    await db_task_archive.archive_task(legacy_tid, status=str(tstatus or "stopped"), pool=db_conn)
                else:
                    await db_task_archive.unarchive_task(legacy_tid, pool=db_conn)
    return await get_session(bot_id=bot_id, session_key=session_key, pool=conn)


async def reap_auto_archive_sessions(
    *,
    now: datetime | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[tuple[str, str]]:
    """Archive idle background sessions whose ``auto_archive_idle_seconds`` elapsed with no active workers or open gates."""
    conn = pool or get_pool()
    cutoff_now = now or datetime.now(timezone.utc)
    rows = await conn.fetch(
        """
        SELECT ms.manager_id, ms.session_key
        FROM manager_sessions ms
        LEFT JOIN tasks t ON t.id = ms.legacy_task_id
        WHERE ms.lifecycle_state = 'active'
          AND ms.auto_archive_idle_seconds IS NOT NULL
          AND ms.last_active_at + make_interval(secs => ms.auto_archive_idle_seconds) <= $1
          AND (t.status IS NULL OR t.status NOT IN ('pending', 'assigned', 'running', 'executing', 'planning', 'verifying', 'waiting_user', 'awaiting_budget'))
          AND NOT EXISTS (
              SELECT 1 FROM live_worker_dispatches d
              WHERE ((d.manager_id = ms.manager_id AND d.coordinator_session_key = ms.session_key)
                     OR (ms.legacy_task_id IS NOT NULL AND d.task_id = ms.legacy_task_id))
                AND d.state IN ('starting', 'working', 'idle', 'stopping')
          )
          AND NOT EXISTS (
              SELECT 1 FROM task_user_gates ug
              WHERE ms.legacy_task_id IS NOT NULL
                AND ug.task_id = ms.legacy_task_id
                AND ug.state IN ('open', 'discussing')
          )
        LIMIT 200
        """,
        cutoff_now,
    )
    archived_pairs: list[tuple[str, str]] = []
    for rec in rows:
        bid = str(rec["manager_id"])
        skey = str(rec["session_key"])
        await set_lifecycle_state(bid, skey, state="archived", pool=conn)
        archived_pairs.append((bid, skey))
    return archived_pairs


def build_recursive_worker_tree(
    rows: Sequence[Mapping[str, Any]],
    *,
    max_depth: int = MAX_WORKER_TREE_DEPTH,
) -> tuple[list[dict[str, Any]], int]:
    """Assemble flat dispatch rows into a cycle-safe recursive tree up to ``max_depth``."""
    by_id: dict[str, dict[str, Any]] = {}
    children_map: dict[str | None, list[str]] = {}
    for row in rows:
        did = str(row["id"])
        parent_id = str(row["parent_dispatch_id"]) if row.get("parent_dispatch_id") else None
        node = {
            "node_kind": "worker_session",
            "dispatch_id": did,
            "parent_dispatch_id": parent_id,
            "seat_key": str(row.get("seat_key") or did),
            "role_kind": str(row.get("role_kind") or "work"),
            "role_key": str(row.get("role_key") or "worker"),
            "title": str(row.get("title") or row.get("seat_key") or did),
            "state": str(row.get("state") or "idle"),
            "work_dir": str(row.get("work_dir") or ""),
            "worktree_mode": str(row.get("worktree_mode") or "shared"),
            "project_id": str(row["project_id"]) if row.get("project_id") else None,
            "project_name": str(row["project_name"]) if row.get("project_name") else None,
            "tree_depth": int(row.get("tree_depth") or 1),
            "turn_count": int(row.get("turn_count") or 0),
            "cost_usd": float(row.get("cost_usd") or 0.0),
            "last_outcome": str(row["last_outcome"]) if row.get("last_outcome") else None,
            "last_summary": str(row["last_summary"]) if row.get("last_summary") else None,
            "updated_at": _stamp(row.get("updated_at")),
            "children": [],
        }
        by_id[did] = node
        children_map.setdefault(parent_id, []).append(did)

    # Promote orphan rows (whose parent_dispatch_id is missing from the result set) to root children.
    root_ids: list[str] = []
    for did, node in by_id.items():
        pid = node["parent_dispatch_id"]
        if pid is None or pid not in by_id or pid == did:
            root_ids.append(did)

    max_reached = 0

    def _attach(did: str, depth: int, ancestors: frozenset[str]) -> dict[str, Any]:
        nonlocal max_reached
        max_reached = max(max_reached, depth)
        node = dict(by_id[did])
        node["tree_depth"] = depth
        if depth >= max_depth:
            node["children"] = []
            return node
        next_anc = ancestors | {did}
        kids: list[dict[str, Any]] = []
        for child_id in children_map.get(did, ()):
            if child_id in next_anc:
                continue
            kids.append(_attach(child_id, depth + 1, next_anc))
        node["children"] = kids
        return node

    roots = [_attach(rid, 1, frozenset()) for rid in root_ids]
    return roots, max_reached


async def list_descendant_dispatches(
    *,
    bot_id: str | None = None,
    session_key: str | None = None,
    legacy_task_id: str | None = None,
    parent_dispatch_id: str | None = None,
    active_only: bool = True,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> list[dict[str, Any]]:
    """Return recursive descendant worker dispatches ordered bottom-up (``tree_depth DESC``) for safe stopping."""
    conn = pool or get_pool()
    state_clause = "AND d.state IN ('starting', 'working', 'idle', 'stopping')" if active_only else ""
    if parent_dispatch_id:
        rows = await conn.fetch(
            f"""
            WITH RECURSIVE tree AS (
                SELECT d.*, ARRAY[d.id] AS path
                FROM live_worker_dispatches d
                WHERE d.parent_dispatch_id = $1 {state_clause}
                UNION ALL
                SELECT c.*, t.path || c.id
                FROM live_worker_dispatches c
                JOIN tree t ON c.parent_dispatch_id = t.id
                WHERE NOT (c.id = ANY(t.path))
                  AND array_length(t.path, 1) < {MAX_WORKER_TREE_DEPTH}
                  {state_clause.replace('d.', 'c.')}
            )
            SELECT * FROM tree ORDER BY tree_depth DESC, created_at DESC
            """,
            parent_dispatch_id,
        )
        return [dict(r) for r in rows]

    rows = await conn.fetch(
        f"""
        SELECT d.* FROM live_worker_dispatches d
        WHERE ((d.manager_id = $1 AND d.coordinator_session_key = $2)
               OR ($3::text IS NOT NULL AND d.task_id = $3))
          {state_clause}
        ORDER BY d.tree_depth DESC, d.created_at DESC
        """,
        bot_id or "",
        session_key or "",
        legacy_task_id,
    )
    return [dict(r) for r in rows]


async def get_session_tree(
    bot_id: str,
    session_key: str,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Return the root Bot Session and its recursive depth-bounded ``Worker Session`` tree."""
    conn = pool or get_pool()
    session = await get_session(bot_id=bot_id, session_key=session_key, pool=conn)
    if session is None:
        return None
    legacy_tid = session["legacy_task_id"]
    rows = await conn.fetch(
        """
        SELECT
            d.id, d.parent_dispatch_id, d.manager_id, d.coordinator_session_key,
            d.seat_key, d.role_kind, d.role_key, d.title, d.state,
            d.work_dir, d.worktree_mode, d.project_id, p.name AS project_name,
            d.tree_depth, d.turn_count, d.cost_usd, d.last_outcome, d.last_summary,
            d.created_at, d.updated_at
        FROM live_worker_dispatches d
        LEFT JOIN projects p ON p.id = d.project_id
        WHERE (d.manager_id = $1 AND d.coordinator_session_key = $2)
           OR ($3::text IS NOT NULL AND d.task_id = $3)
        ORDER BY d.tree_depth ASC, d.created_at ASC
        """,
        bot_id,
        session_key,
        legacy_tid,
    )
    children, max_depth = build_recursive_worker_tree(rows)
    active_workers = sum(1 for r in rows if str(r["state"]) in ACTIVE_WORKER_STATES)
    root = {
        "node_kind": "bot_session",
        "bot_id": session["bot_id"],
        "bot_name": session["bot_name"],
        "session_key": session["session_key"],
        "chat_session_id": session["chat_session_id"],
        "title": session["title"],
        "project_id": session["project_id"],
        "project_name": session["project_name"],
        "lifecycle_state": session["lifecycle_state"],
        "runtime_state": session["runtime_state"],
        "legacy_task_id": legacy_tid,
        "tree_depth": 0,
        "children": children,
    }
    return {
        "root": root,
        "total_workers": len(rows),
        "active_workers": active_workers,
        "max_depth_reached": max_depth,
    }


async def get_project_work_summary(
    project_id: str,
    *,
    limit: int = 50,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Aggregate cross-Bot Sessions, Bot participation breakdown, and active worktrees for one Project."""
    conn = pool or get_pool()
    proj = await conn.fetchrow("SELECT id, name, description, work_dir FROM projects WHERE id = $1", project_id)
    if proj is None:
        return None
    active_page = await list_sessions(
        project_id=project_id,
        include_worker_projects=True,
        lifecycle_state="active",
        limit=limit,
        pool=conn,
    )
    archived_page = await list_sessions(
        project_id=project_id,
        include_worker_projects=True,
        lifecycle_state="archived",
        limit=min(20, limit),
        pool=conn,
    )
    all_active = active_page["items"]
    counts = {
        "needs_you": sum(1 for s in all_active if s["runtime_state"] == "needs_you"),
        "working": sum(1 for s in all_active if s["runtime_state"] == "working"),
        "idle": sum(1 for s in all_active if s["runtime_state"] == "idle"),
        "active": len(all_active),
        "archived": int(await conn.fetchval(
            "SELECT count(*) FROM manager_sessions WHERE project_id = $1 AND lifecycle_state = 'archived'",
            project_id,
        ) or 0),
    }

    bot_rows = await conn.fetch(
        """
        SELECT
            ms.manager_id AS bot_id,
            COALESCE(m.name, ms.manager_id) AS bot_name,
            count(*) FILTER (WHERE ms.lifecycle_state = 'active')::int AS active_sessions,
            count(*) FILTER (WHERE ms.lifecycle_state = 'archived')::int AS archived_sessions
        FROM manager_sessions ms
        LEFT JOIN managers m ON m.id = ms.manager_id
        WHERE ms.project_id = $1
        GROUP BY ms.manager_id, COALESCE(m.name, ms.manager_id)
        ORDER BY active_sessions DESC, archived_sessions DESC, ms.manager_id ASC
        """,
        project_id,
    )
    worker_stats_rows = await conn.fetch(
        """
        SELECT
            d.manager_id AS bot_id,
            count(*) FILTER (WHERE d.state IN ('starting', 'working', 'idle', 'stopping'))::int AS active_workers,
            COALESCE(sum(d.cost_usd), 0)::double precision AS worker_cost_usd
        FROM live_worker_dispatches d
        WHERE d.project_id = $1
        GROUP BY d.manager_id
        """,
        project_id,
    )
    wstats = {str(r["bot_id"]): r for r in worker_stats_rows}
    bots_by_id: dict[str, dict[str, Any]] = {}
    for br in bot_rows:
        bid = str(br["bot_id"])
        ws = wstats.get(bid)
        bots_by_id[bid] = {
            "bot_id": bid,
            "bot_name": str(br["bot_name"]),
            "active_sessions": int(br["active_sessions"] or 0),
            "archived_sessions": int(br["archived_sessions"] or 0),
            "active_workers": int(ws["active_workers"] or 0) if ws else 0,
            "cost_usd": round(float(ws["worker_cost_usd"] or 0.0), 6) if ws else 0.0,
        }
    for bid, ws in wstats.items():
        if bid not in bots_by_id:
            bname = await conn.fetchval("SELECT name FROM managers WHERE id = $1", bid) or bid
            bots_by_id[bid] = {
                "bot_id": bid,
                "bot_name": str(bname),
                "active_sessions": 0,
                "archived_sessions": 0,
                "active_workers": int(ws["active_workers"] or 0),
                "cost_usd": round(float(ws["worker_cost_usd"] or 0.0), 6),
            }

    wt_rows = await conn.fetch(
        """
        SELECT d.id AS dispatch_id, d.manager_id AS bot_id, d.coordinator_session_key AS session_key,
               d.seat_key, d.state, d.work_dir, d.worktree_mode, d.updated_at
        FROM live_worker_dispatches d
        WHERE d.project_id = $1
          AND d.worktree_mode = 'worktree'
          AND d.state IN ('starting', 'working', 'idle', 'stopping')
        ORDER BY d.updated_at DESC
        LIMIT 50
        """,
        project_id,
    )
    active_worktrees = [
        {
            "dispatch_id": str(r["dispatch_id"]),
            "bot_id": str(r["bot_id"]),
            "session_key": str(r["session_key"] or ""),
            "seat_key": str(r["seat_key"]),
            "state": str(r["state"]),
            "work_dir": str(r["work_dir"]),
            "updated_at": _stamp(r["updated_at"]),
        }
        for r in wt_rows
    ]

    return {
        "project": {
            "project_id": str(proj["id"]),
            "name": str(proj["name"]),
            "description": str(proj["description"] or ""),
            "work_dir": str(proj["work_dir"] or ""),
        },
        "counts": counts,
        "bots_breakdown": list(bots_by_id.values()),
        "active_worktrees": active_worktrees,
        "sessions": all_active,
        "archived_sessions": archived_page["items"],
    }
