"""Database storage helpers for Worktree Live Diff inline comments (migration 2960).

Pure DB layer (never imports ``looper.agents``). Persists inline code review comments
bound to a ``worktree_key`` and provides atomic ``FOR UPDATE SKIP LOCKED`` batch claim
primitives so concurrent Worker injection clicks never deliver the same comment twice.
"""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from .connection import get_pool

VALID_SIDES = frozenset({"old", "new"})
VALID_STATUSES = frozenset({"open", "injected", "resolved", "dismissed"})
VALID_UPDATE_STATUSES = frozenset({"open", "resolved", "dismissed"})

MAX_WORKTREE_KEY_LEN = 256
MAX_FILE_PATH_LEN = 1024
MAX_BODY_LEN = 4000
MAX_EXCERPT_LEN = 2000
MAX_LIST_LIMIT = 200

_COLUMNS = (
    "comment_id, worktree_key, file_path, line_start, line_end, side, "
    "body, code_excerpt, status, session_key, injected_run_id, injected_at, "
    "created_by, created_at, updated_at"
)


def new_comment_id() -> str:
    """Return a deterministic-prefix inline comment identifier ``wdc_<12 lowercase hex>``."""
    return f"wdc_{secrets.token_hex(6)}"


def new_injected_run_id() -> str:
    """Return a deterministic-prefix injection batch identifier ``wdr_<12 lowercase hex>``."""
    return f"wdr_{secrets.token_hex(6)}"


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row(record: Any) -> dict[str, Any]:
    return {
        "comment_id": str(record["comment_id"]),
        "worktree_key": str(record["worktree_key"]),
        "file_path": str(record["file_path"]),
        "line_start": int(record["line_start"]),
        "line_end": int(record["line_end"]),
        "side": str(record["side"]),
        "body": str(record["body"]),
        "code_excerpt": str(record["code_excerpt"]),
        "status": str(record["status"]),
        "session_key": record["session_key"],
        "injected_run_id": record["injected_run_id"],
        "injected_at": _iso(record["injected_at"]),
        "created_by": str(record["created_by"]),
        "created_at": _iso(record["created_at"]),
        "updated_at": _iso(record["updated_at"]),
    }


def _clean_required(value: str, *, field: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a non-empty string")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len:
        raise ValueError(f"{field} length must be between 1 and {max_len}")
    return cleaned


def _clean_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


async def create_comment(
    *,
    worktree_key: str,
    file_path: str,
    line_start: int,
    body: str,
    line_end: int | None = None,
    side: str = "new",
    code_excerpt: str = "",
    session_key: str | None = None,
    created_by: str = "operator",
    comment_id: str | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Insert a new ``open`` worktree diff inline comment and return the stored record."""
    clean_wt = _clean_required(worktree_key, field="worktree_key", max_len=MAX_WORKTREE_KEY_LEN)
    clean_path = _clean_required(file_path, field="file_path", max_len=MAX_FILE_PATH_LEN)
    clean_body = _clean_required(body, field="body", max_len=MAX_BODY_LEN)
    if type(line_start) is not int or line_start < 1:
        raise ValueError("line_start must be a positive integer")
    eff_end = line_start if line_end is None else line_end
    if type(eff_end) is not int or eff_end < line_start:
        raise ValueError("line_end must be an integer >= line_start")
    if side not in VALID_SIDES:
        raise ValueError(f"side must be one of {sorted(VALID_SIDES)}")

    excerpt = (code_excerpt or "")[:MAX_EXCERPT_LEN]
    cid = _clean_required(comment_id, field="comment_id", max_len=64) if comment_id else new_comment_id()
    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"""
        INSERT INTO worktree_diff_comments (
            comment_id, worktree_key, file_path, line_start, line_end, side,
            body, code_excerpt, status, session_key, created_by
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'open', $9, $10)
        RETURNING {_COLUMNS}
        """,
        cid,
        clean_wt,
        clean_path,
        line_start,
        eff_end,
        side,
        clean_body,
        excerpt,
        _clean_optional_str(session_key),
        (created_by or "operator").strip() or "operator",
    )
    return _row(record)


async def get_comment(comment_id: str, *, pool: Any = None) -> dict[str, Any] | None:
    """Fetch one inline comment by ID, or ``None`` if absent."""
    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"SELECT {_COLUMNS} FROM worktree_diff_comments WHERE comment_id = $1",
        comment_id,
    )
    return _row(record) if record is not None else None


async def list_comments(
    *,
    worktree_key: str,
    file_path: str | None = None,
    status: str | None = None,
    limit: int = 100,
    pool: Any = None,
) -> list[dict[str, Any]]:
    """List inline comments for ``worktree_key``, optionally filtered by file_path/status."""
    clean_wt = _clean_required(worktree_key, field="worktree_key", max_len=MAX_WORKTREE_KEY_LEN)
    if status is not None and status not in VALID_STATUSES:
        raise ValueError(f"status must be one of {sorted(VALID_STATUSES)}")
    capped_limit = max(1, min(int(limit), MAX_LIST_LIMIT))

    clauses: list[str] = ["worktree_key = $1"]
    args: list[Any] = [clean_wt]
    if file_path is not None and file_path.strip():
        args.append(file_path.strip())
        clauses.append(f"file_path = ${len(args)}")
    if status is not None:
        args.append(status)
        clauses.append(f"status = ${len(args)}")
    args.append(capped_limit)

    conn = pool or get_pool()
    records = await conn.fetch(
        f"""
        SELECT {_COLUMNS}
          FROM worktree_diff_comments
         WHERE {' AND '.join(clauses)}
         ORDER BY created_at ASC, comment_id ASC
         LIMIT ${len(args)}
        """,
        *args,
    )
    return [_row(record) for record in records]


async def count_open_comments(worktree_key: str, *, pool: Any = None) -> int:
    """Count ``open`` inline comments for ``worktree_key``."""
    clean_wt = _clean_required(worktree_key, field="worktree_key", max_len=MAX_WORKTREE_KEY_LEN)
    conn = pool or get_pool()
    val = await conn.fetchval(
        "SELECT COUNT(*) FROM worktree_diff_comments WHERE worktree_key = $1 AND status = 'open'",
        clean_wt,
    )
    return int(val or 0)


async def count_open_comments_by_file(worktree_key: str, *, pool: Any = None) -> dict[str, int]:
    """Return ``{file_path: open_comment_count}`` for ``worktree_key``."""
    clean_wt = _clean_required(worktree_key, field="worktree_key", max_len=MAX_WORKTREE_KEY_LEN)
    conn = pool or get_pool()
    records = await conn.fetch(
        """
        SELECT file_path, COUNT(*) AS cnt
          FROM worktree_diff_comments
         WHERE worktree_key = $1 AND status = 'open'
         GROUP BY file_path
        """,
        clean_wt,
    )
    return {str(rec["file_path"]): int(rec["cnt"]) for rec in records}


async def update_comment(
    comment_id: str,
    *,
    body: str | None = None,
    status: str | None = None,
    pool: Any = None,
) -> dict[str, Any] | None:
    """Update an inline comment's body and/or transition status (``open``/``resolved``/``dismissed``).

    Transitioning to ``injected`` must go through :func:`claim_open_comments`.
    """
    if body is None and status is None:
        raise ValueError("at least one of body or status is required")
    if status is not None and status not in VALID_UPDATE_STATUSES:
        raise ValueError(f"status update must be one of {sorted(VALID_UPDATE_STATUSES)}")
    clean_body: str | None = None
    if body is not None:
        clean_body = _clean_required(body, field="body", max_len=MAX_BODY_LEN)

    conn = pool or get_pool()
    existing = await get_comment(comment_id, pool=conn)
    if existing is None:
        return None

    sets: list[str] = ["updated_at = now()"]
    args: list[Any] = [comment_id]
    if clean_body is not None:
        args.append(clean_body)
        sets.append(f"body = ${len(args)}")
    if status is not None:
        args.append(status)
        sets.append(f"status = ${len(args)}")
        if status == "open":
            sets.append("injected_run_id = NULL")
            sets.append("injected_at = NULL")

    record = await conn.fetchrow(
        f"""
        UPDATE worktree_diff_comments
           SET {', '.join(sets)}
         WHERE comment_id = $1
         RETURNING {_COLUMNS}
        """,
        *args,
    )
    return _row(record) if record is not None else None


async def _claim_in_connection(
    conn: Any,
    *,
    worktree_key: str,
    ids: list[str],
    run_id: str,
) -> list[dict[str, Any]]:
    clauses: list[str] = ["worktree_key = $1", "status = 'open'"]
    args: list[Any] = [worktree_key]
    if ids:
        args.append(ids)
        clauses.append(f"comment_id = ANY(${len(args)}::text[])")

    locked = await conn.fetch(
        f"""
        SELECT comment_id
          FROM worktree_diff_comments
         WHERE {' AND '.join(clauses)}
         ORDER BY file_path ASC, line_start ASC, created_at ASC, comment_id ASC
           FOR UPDATE SKIP LOCKED
        """,
        *args,
    )
    claimed_ids = [str(rec["comment_id"]) for rec in locked]
    if not claimed_ids:
        return []

    updated = await conn.fetch(
        f"""
        UPDATE worktree_diff_comments
           SET status = 'injected',
               injected_run_id = $1,
               injected_at = now(),
               updated_at = now()
         WHERE comment_id = ANY($2::text[])
           AND status = 'open'
         RETURNING {_COLUMNS}
        """,
        run_id,
        claimed_ids,
    )
    rows = [_row(record) for record in updated]
    rows.sort(key=lambda item: (item["file_path"], item["line_start"], item["created_at"] or "", item["comment_id"]))
    return rows


async def claim_open_comments(
    *,
    worktree_key: str,
    comment_ids: Sequence[str] | None = None,
    injected_run_id: str | None = None,
    pool: Any = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Atomically lock and claim matching ``open`` comments using ``FOR UPDATE SKIP LOCKED``.

    Returns ``(injected_run_id, claimed_rows)``. When no open rows are available (e.g.
    already claimed by a concurrent request), returns ``("", [])``.
    """
    clean_wt = _clean_required(worktree_key, field="worktree_key", max_len=MAX_WORKTREE_KEY_LEN)
    ids = [str(item).strip() for item in (comment_ids or ()) if str(item).strip()]
    run_id = (injected_run_id or "").strip() or new_injected_run_id()

    target = pool or get_pool()
    if hasattr(target, "acquire"):
        async with target.acquire() as conn:
            async with conn.transaction():
                rows = await _claim_in_connection(conn, worktree_key=clean_wt, ids=ids, run_id=run_id)
    elif hasattr(target, "transaction"):
        async with target.transaction():
            rows = await _claim_in_connection(target, worktree_key=clean_wt, ids=ids, run_id=run_id)
    else:
        rows = await _claim_in_connection(target, worktree_key=clean_wt, ids=ids, run_id=run_id)

    if not rows:
        return "", []
    return run_id, rows


async def reopen_comments(
    comment_ids: Sequence[str],
    *,
    injected_run_id: str | None = None,
    pool: Any = None,
) -> int:
    """Compensate a failed delivery by restoring claimed ``injected`` comments back to ``open``."""
    ids = [str(item).strip() for item in comment_ids if str(item).strip()]
    if not ids:
        return 0
    conn = pool or get_pool()
    if injected_run_id:
        records = await conn.fetch(
            """
            UPDATE worktree_diff_comments
               SET status = 'open',
                   injected_run_id = NULL,
                   injected_at = NULL,
                   updated_at = now()
             WHERE comment_id = ANY($1::text[])
               AND status = 'injected'
               AND injected_run_id = $2
             RETURNING comment_id
            """,
            ids,
            injected_run_id,
        )
    else:
        records = await conn.fetch(
            """
            UPDATE worktree_diff_comments
               SET status = 'open',
                   injected_run_id = NULL,
                   injected_at = NULL,
                   updated_at = now()
             WHERE comment_id = ANY($1::text[])
               AND status = 'injected'
             RETURNING comment_id
            """,
            ids,
        )
    return len(records)
