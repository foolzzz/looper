"""Unified cross-task, Task Room, Live Worker, and PR/branch reference search (`tasks.search`)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from ..db import task_archive as db_task_archive
from ..db.connection import get_pool
from .ops import ErrorCode, OpError

MAX_LIMIT = 50
DEFAULT_LIMIT = 20
SNIPPET_MAX_CHARS = 240
_GITHUB_PR_URL_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)(?:[/?#].*)?$",
    re.IGNORECASE,
)


def escape_ilike(text: str) -> str:
    """Escape SQL ``ILIKE`` wildcard characters using backslash as the escape character."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_reference_query(query: str) -> str | None:
    """Normalize a GitHub PR URL to ``owner/repo#number`` so watch lookup matches directly."""
    match = _GITHUB_PR_URL_RE.match(query.strip())
    if match is None:
        return None
    return f"{match.group(1)}/{match.group(2)}#{match.group(3)}"


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _snippet(text: str | None, needle: str) -> str:
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    if len(raw) <= SNIPPET_MAX_CHARS:
        return raw
    idx = raw.lower().find(needle.lower())
    if idx < 0:
        return raw[: SNIPPET_MAX_CHARS - 1] + "…"
    half = max(40, (SNIPPET_MAX_CHARS - len(needle)) // 2)
    start = max(0, idx - half)
    end = min(len(raw), start + SNIPPET_MAX_CHARS)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(raw) else ""
    body = raw[start:end]
    return f"{prefix}{body}{suffix}"[:SNIPPET_MAX_CHARS]


async def search_tasks_and_references(
    *,
    query: str,
    project_id: str | None = None,
    include_archived: bool = True,
    limit: int = DEFAULT_LIMIT,
    pool: Any = None,
) -> dict[str, Any]:
    """Search across PR/watch/branch references, tasks, live worker dispatches, and task room messages."""
    clean_q = str(query or "").strip()
    if not clean_q:
        raise OpError(ErrorCode.INVALID, "query must be a non-empty string", field="query")
    if len(clean_q) > 500:
        raise OpError(ErrorCode.INVALID, "query must be at most 500 characters", field="query")
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= MAX_LIMIT):
        raise OpError(ErrorCode.INVALID, f"limit must be an integer between 1 and {MAX_LIMIT}", field="limit")

    db = pool or get_pool()
    pattern = f"%{escape_ilike(clean_q)}%"
    ref_shorthand = normalize_reference_query(clean_q)
    ref_pattern = f"%{escape_ilike(ref_shorthand)}%" if ref_shorthand else pattern
    archived = set() if include_archived else await db_task_archive.archived_ids(pool=db)

    hits: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str | None]] = set()

    def _add(hit: dict[str, Any]) -> None:
        tid = hit["task_id"]
        if not include_archived and tid in archived:
            return
        dedupe = (hit["kind"], tid, hit.get("matched_ref") or hit.get("seat_key"))
        if dedupe in seen_keys:
            return
        seen_keys.add(dedupe)
        hits.append(hit)

    # 1a. Reference hits from entity_watches (PR URLs / entity_ref mapped to task_id)
    watch_rows = await db.fetch(
        """
        SELECT ew.entity_kind, ew.entity_ref, ew.metadata_json, ew.updated_at,
               t.id AS task_id, t.title AS task_title, t.status AS task_status, t.project_id
        FROM entity_watches ew
        JOIN tasks t ON t.id = ew.metadata_json->>'task_id'
        WHERE ($3::text IS NULL OR t.project_id = $3)
          AND (
              ew.entity_ref ILIKE $1 ESCAPE '\\'
              OR ew.entity_ref ILIKE $2 ESCAPE '\\'
              OR COALESCE(ew.metadata_json->>'pr_url', '') ILIKE $1 ESCAPE '\\'
              OR COALESCE(ew.metadata_json->>'pr_url', '') ILIKE $2 ESCAPE '\\'
          )
        ORDER BY ew.updated_at DESC
        LIMIT $4
        """,
        pattern,
        ref_pattern,
        project_id,
        limit,
    )
    for row in watch_rows:
        ref = str(row["entity_ref"] or "")
        _add({
            "kind": "reference",
            "task_id": str(row["task_id"]),
            "task_title": str(row["task_title"] or ""),
            "task_status": str(row["task_status"] or ""),
            "project_id": str(row["project_id"]) if row["project_id"] is not None else None,
            "seat_key": None,
            "matched_ref": ref,
            "snippet": _snippet(f"{row['entity_kind']}: {ref}", ref_shorthand or clean_q),
            "updated_at": _iso(row["updated_at"]),
        })

    # 1b. Reference hits from task_worktrees.branch
    wt_rows = await db.fetch(
        """
        SELECT w.branch, COALESCE(t.updated_at, w.created_at) AS updated_at, t.id AS task_id, t.title AS task_title,
               t.status AS task_status, t.project_id
        FROM task_worktrees w
        JOIN tasks t ON t.id = w.task_id
        WHERE ($2::text IS NULL OR t.project_id = $2)
          AND w.branch ILIKE $1 ESCAPE '\\'
        ORDER BY COALESCE(t.updated_at, w.created_at) DESC
        LIMIT $3
        """,
        pattern,
        project_id,
        limit,
    )
    for row in wt_rows:
        branch = str(row["branch"] or "")
        _add({
            "kind": "reference",
            "task_id": str(row["task_id"]),
            "task_title": str(row["task_title"] or ""),
            "task_status": str(row["task_status"] or ""),
            "project_id": str(row["project_id"]) if row["project_id"] is not None else None,
            "seat_key": None,
            "matched_ref": branch,
            "snippet": _snippet(f"branch: {branch}", clean_q),
            "updated_at": _iso(row["updated_at"]),
        })

    # 2. Task hits
    task_rows = await db.fetch(
        """
        SELECT id, title, requirement, result_summary, status, project_id,
               COALESCE(updated_at, created_at) AS updated_at
        FROM tasks
        WHERE ($2::text IS NULL OR project_id = $2)
          AND (
              id ILIKE $1 ESCAPE '\\'
              OR COALESCE(title, '') ILIKE $1 ESCAPE '\\'
              OR COALESCE(requirement, '') ILIKE $1 ESCAPE '\\'
              OR COALESCE(result_summary, '') ILIKE $1 ESCAPE '\\'
          )
        ORDER BY COALESCE(updated_at, created_at) DESC
        LIMIT $3
        """,
        pattern,
        project_id,
        limit,
    )
    for row in task_rows:
        source_text = next(
            (
                str(val)
                for val in (row["result_summary"], row["title"], row["requirement"], row["id"])
                if val and clean_q.lower() in str(val).lower()
            ),
            str(row["title"] or row["requirement"] or row["id"]),
        )
        _add({
            "kind": "task",
            "task_id": str(row["id"]),
            "task_title": str(row["title"] or ""),
            "task_status": str(row["status"] or ""),
            "project_id": str(row["project_id"]) if row["project_id"] is not None else None,
            "seat_key": None,
            "matched_ref": None,
            "snippet": _snippet(source_text, clean_q),
            "updated_at": _iso(row["updated_at"]),
        })

    # 3. Live Worker dispatch hits
    worker_rows = await db.fetch(
        """
        SELECT d.id, d.task_id, d.seat_key, d.title, d.spec, d.last_summary, d.updated_at,
               t.title AS task_title, t.status AS task_status, t.project_id
        FROM live_worker_dispatches d
        JOIN tasks t ON t.id = d.task_id
        WHERE d.task_id IS NOT NULL
          AND ($2::text IS NULL OR t.project_id = $2)
          AND (
              d.id ILIKE $1 ESCAPE '\\'
              OR d.seat_key ILIKE $1 ESCAPE '\\'
              OR COALESCE(d.title, '') ILIKE $1 ESCAPE '\\'
              OR COALESCE(d.spec, '') ILIKE $1 ESCAPE '\\'
              OR COALESCE(d.last_summary, '') ILIKE $1 ESCAPE '\\'
          )
        ORDER BY d.updated_at DESC
        LIMIT $3
        """,
        pattern,
        project_id,
        limit,
    )
    for row in worker_rows:
        source_text = next(
            (
                str(val)
                for val in (row["last_summary"], row["title"], row["spec"], row["seat_key"])
                if val and clean_q.lower() in str(val).lower()
            ),
            str(row["last_summary"] or row["title"] or row["seat_key"]),
        )
        _add({
            "kind": "live_worker",
            "task_id": str(row["task_id"]),
            "task_title": str(row["task_title"] or ""),
            "task_status": str(row["task_status"] or ""),
            "project_id": str(row["project_id"]) if row["project_id"] is not None else None,
            "seat_key": str(row["seat_key"] or ""),
            "matched_ref": str(row["id"]),
            "snippet": _snippet(source_text, clean_q),
            "updated_at": _iso(row["updated_at"]),
        })

    # 4. Task Room message hits
    room_rows = await db.fetch(
        """
        SELECT rm.id, rm.task_id, rm.sender_seat, rm.body, rm.created_at,
               t.title AS task_title, t.status AS task_status, t.project_id
        FROM room_messages rm
        JOIN tasks t ON t.id = rm.task_id
        WHERE ($2::text IS NULL OR t.project_id = $2)
          AND (
              rm.sender_seat ILIKE $1 ESCAPE '\\'
              OR rm.body ILIKE $1 ESCAPE '\\'
          )
        ORDER BY rm.created_at DESC
        LIMIT $3
        """,
        pattern,
        project_id,
        limit,
    )
    for row in room_rows:
        _add({
            "kind": "room_message",
            "task_id": str(row["task_id"]),
            "task_title": str(row["task_title"] or ""),
            "task_status": str(row["task_status"] or ""),
            "project_id": str(row["project_id"]) if row["project_id"] is not None else None,
            "seat_key": str(row["sender_seat"] or ""),
            "matched_ref": f"room:{row['id']}",
            "snippet": _snippet(row["body"], clean_q),
            "updated_at": _iso(row["created_at"]),
        })

    trimmed = hits[:limit]
    return {
        "query": clean_q,
        "count": len(trimmed),
        "hits": trimmed,
    }
