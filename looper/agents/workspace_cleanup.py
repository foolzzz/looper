"""Operator-only workspace and stale-task cleanup (`workspaces.cleanup_preview` / `workspaces.cleanup_run`)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..db import managers as db_managers
from ..db import task_archive as db_task_archive
from ..db import task_worktrees as db_task_worktrees
from ..db.connection import get_pool
from . import managers_api, step_workspaces as ws, task_workspaces
from .ops import ErrorCode, OpError

logger = logging.getLogger(__name__)

ALLOWED_CLEANUP_STATUSES = ("completed", "cancelled", "failed", "stopped")
DEFAULT_CLEANUP_STATUSES = ALLOWED_CLEANUP_STATUSES
DEFAULT_OLDER_THAN_DAYS = 7
MAX_OLDER_THAN_DAYS = 3650
MAX_PREVIEW_ITEMS = 200


def _normalize_statuses(raw: Sequence[str] | None) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_CLEANUP_STATUSES
    cleaned: list[str] = []
    for item in raw:
        val = str(item).strip().lower()
        if val not in ALLOWED_CLEANUP_STATUSES:
            raise OpError(
                ErrorCode.INVALID,
                f"invalid cleanup status {item!r}: must be one of {', '.join(ALLOWED_CLEANUP_STATUSES)}",
                field="statuses",
            )
        if val not in cleaned:
            cleaned.append(val)
    if not cleaned:
        raise OpError(ErrorCode.INVALID, "statuses must contain at least one status", field="statuses")
    return tuple(cleaned)


async def _find_orphaned_manager_tasks(pool: Any) -> list[dict[str, Any]]:
    """Non-default manager_id tasks whose manager row is missing, disabled, soft-deleted, or archived."""
    archived_mgrs = await managers_api.list_archived_manager_ids(pool=pool)
    existing_rows = await pool.fetch("SELECT id FROM managers WHERE enabled = TRUE AND deleted_at IS NULL")
    active_mgrs = {str(r["id"]) for r in existing_rows} - set(archived_mgrs)
    active_mgrs.add(managers_api.DEFAULT_MANAGER_ID)
    rows = await pool.fetch(
        "SELECT id, title, status, manager_id, updated_at, created_at FROM tasks "
        "WHERE manager_id <> $1 ORDER BY updated_at DESC NULLS LAST, created_at DESC",
        managers_api.DEFAULT_MANAGER_ID,
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        mid = str(row["manager_id"] or "")
        if mid and mid not in active_mgrs:
            out.append(dict(row))
    return out


async def cleanup_workspaces(
    *,
    runtime_root: Path,
    older_than_days: int = DEFAULT_OLDER_THAN_DAYS,
    statuses: Sequence[str] | None = None,
    archive_stale_tasks: bool = True,
    reattribute_orphaned_managers: bool = True,
    dry_run: bool = True,
    task_router: Any = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Preview or execute safe cleanup of stale task worktrees, orphan checkouts, stale attention tasks, and orphaned managers."""
    if not isinstance(older_than_days, int) or isinstance(older_than_days, bool) or not (0 <= older_than_days <= MAX_OLDER_THAN_DAYS):
        raise OpError(
            ErrorCode.INVALID,
            f"older_than_days must be an integer between 0 and {MAX_OLDER_THAN_DAYS}",
            field="older_than_days",
        )
    allowed_statuses = _normalize_statuses(statuses)
    db = pool or get_pool()
    cutoff = datetime.now(timezone.utc) - timedelta(days=older_than_days)

    active_rows = await db.fetch(
        """
        SELECT w.task_id, w.repo_dir, w.path, w.branch, w.state,
               t.status AS task_status, t.title AS task_title,
               COALESCE(t.completed_at, t.updated_at, t.created_at) AS settled_at
        FROM task_worktrees w
        JOIN tasks t ON t.id = w.task_id
        WHERE w.state = 'active'
        ORDER BY w.created_at ASC
        """
    )
    known = await asyncio.to_thread(task_workspaces._resolve_paths, [str(r["path"]) for r in active_rows])
    matched_worktrees = [
        dict(r)
        for r in active_rows
        if str(r["task_status"]) in allowed_statuses and r["settled_at"] is not None and r["settled_at"] <= cutoff
    ]

    worktrees_root = runtime_root / task_workspaces.TASK_WORKTREES_DIR
    orphan_paths = await asyncio.to_thread(task_workspaces._find_orphan_task_worktrees, worktrees_root, known)

    archived_set = await db_task_archive.archived_ids(pool=db)
    stale_tasks: list[dict[str, Any]] = []
    if archive_stale_tasks:
        cand_rows = await db.fetch(
            """
            SELECT id, title, status, COALESCE(updated_at, created_at) AS settled_at
            FROM tasks
            WHERE status IN ('failed', 'stopped')
              AND COALESCE(updated_at, created_at) <= $1
            ORDER BY COALESCE(updated_at, created_at) ASC
            """,
            cutoff,
        )
        stale_tasks = [dict(r) for r in cand_rows if str(r["id"]) not in archived_set]

    orphaned_mgr_tasks = await _find_orphaned_manager_tasks(db) if reattribute_orphaned_managers else []

    items: list[dict[str, Any]] = []
    for wt in matched_worktrees:
        if len(items) < MAX_PREVIEW_ITEMS:
            items.append({
                "kind": "worktree",
                "task_id": str(wt["task_id"]),
                "status": str(wt["task_status"]),
                "branch": str(wt["branch"]),
                "path": str(wt["path"]),
                "detail": str(wt.get("task_title") or ""),
            })
    for path in orphan_paths:
        if len(items) < MAX_PREVIEW_ITEMS:
            items.append({
                "kind": "orphan_dir",
                "task_id": None,
                "status": None,
                "branch": None,
                "path": str(path),
                "detail": "untracked directory under task-worktrees",
            })
    for row in stale_tasks:
        if len(items) < MAX_PREVIEW_ITEMS:
            items.append({
                "kind": "stale_task",
                "task_id": str(row["id"]),
                "status": str(row["status"]),
                "branch": None,
                "path": None,
                "detail": str(row.get("title") or ""),
            })
    for row in orphaned_mgr_tasks:
        if len(items) < MAX_PREVIEW_ITEMS:
            items.append({
                "kind": "orphaned_manager_task",
                "task_id": str(row["id"]),
                "status": str(row["status"]),
                "branch": None,
                "path": None,
                "detail": f"manager_id={row['manager_id']} -> {managers_api.DEFAULT_MANAGER_ID}",
            })

    worktrees_cleaned = 0
    orphan_dirs_cleaned = 0
    tasks_archived = 0
    tasks_reattributed = 0
    skipped: list[dict[str, Any]] = []

    if not dry_run:
        for wt in matched_worktrees:
            tid = str(wt["task_id"])
            try:
                await task_workspaces.finish(tid, completed=True, pool=db)
                worktrees_cleaned += 1
            except (task_workspaces.TaskWorkspaceError, ws.GitError, OSError, asyncio.TimeoutError) as exc:
                skipped.append({
                    "kind": "worktree",
                    "task_id": tid,
                    "path": str(wt["path"]),
                    "reason": str(exc)[:300],
                })

        for path in orphan_paths:
            try:
                if not await asyncio.to_thread((path / ".git").is_file):
                    raise ws.GitError("not a verifiable git worktree")
                branch = await ws._git(path, "symbolic-ref", "-q", "HEAD")
                if branch.text != f"refs/heads/{task_workspaces.task_branch(path.name)}":
                    raise ws.GitError("the orphan is no longer on its task branch")
                common = await ws._git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
                checkouts = await ws._git(path, "worktree", "list", "--porcelain", "-z")
                sources = [
                    Path(field.removeprefix("worktree "))
                    for field in checkouts.fields
                    if field.startswith("worktree ") and field != f"worktree {path}"
                ]
                candidates = await ws._git(path, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
                repo = Path(common.text).parent
                links = await asyncio.to_thread(task_workspaces._recover_orphan_links, path, candidates.fields, sources)
                await ws.commit_pending(
                    path,
                    links,
                    f"looper: commit what task {path.name} left uncommitted\n\nLooper-Task: {path.name}",
                )
                await ws.forget_worktree(str(repo), path)
                await asyncio.to_thread(task_workspaces._remove_worktree_dir, path, ignore_errors=False)
                orphan_dirs_cleaned += 1
            except (ws.GitError, OSError, asyncio.TimeoutError) as exc:
                skipped.append({
                    "kind": "orphan_dir",
                    "task_id": None,
                    "path": str(path),
                    "reason": str(exc)[:300],
                })

        if stale_tasks:
            tasks_archived = await db_task_archive.archive_tasks(
                [(str(row["id"]), str(row["status"])) for row in stale_tasks],
                pool=db,
            )

        if orphaned_mgr_tasks:
            re_ids = [str(r["id"]) for r in orphaned_mgr_tasks]
            await db.execute(
                "UPDATE tasks SET manager_id = $1 WHERE id = ANY($2::text[])",
                managers_api.DEFAULT_MANAGER_ID,
                re_ids,
            )
            # Re-home non-colliding Bot Sessions linked to these tasks and clear stale provider runtime state.
            await db.execute(
                """
                UPDATE manager_sessions ms
                SET manager_id = $1,
                    session_id = NULL,
                    runtime_type = NULL,
                    profile_id = NULL,
                    provider_id = NULL
                WHERE ms.legacy_task_id = ANY($2::text[])
                  AND ms.manager_id <> $1
                  AND NOT EXISTS (
                      SELECT 1
                      FROM manager_sessions existing
                      WHERE existing.manager_id = $1
                        AND existing.session_key = ms.session_key
                  )
                """,
                managers_api.DEFAULT_MANAGER_ID,
                re_ids,
            )
            await db.execute(
                """
                UPDATE live_worker_dispatches
                SET manager_id = $1, updated_at = now()
                WHERE task_id = ANY($2::text[])
                  AND manager_id <> $1
                """,
                managers_api.DEFAULT_MANAGER_ID,
                re_ids,
            )
            tasks_reattributed = len(re_ids)
            router_tasks = getattr(task_router, "_tasks", None)
            if isinstance(router_tasks, dict):
                for tid in re_ids:
                    mem_task = router_tasks.get(tid)
                    if mem_task is not None:
                        mem_task.manager_id = managers_api.DEFAULT_MANAGER_ID

    return {
        "dry_run": bool(dry_run),
        "older_than_days": older_than_days,
        "worktrees_matched": len(matched_worktrees),
        "orphan_dirs_matched": len(orphan_paths),
        "stale_tasks_matched": len(stale_tasks),
        "orphaned_manager_tasks_matched": len(orphaned_mgr_tasks),
        "worktrees_cleaned": worktrees_cleaned,
        "orphan_dirs_cleaned": orphan_dirs_cleaned,
        "tasks_archived": tasks_archived,
        "tasks_reattributed": tasks_reattributed,
        "skipped": skipped,
        "items": items,
    }
