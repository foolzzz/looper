"""Database storage helpers for Page Annotations (migration 2880).

Pure DB layer (never imports ``looper.agents``). Persists browser tab element/region
annotations and provides atomic consumption primitives so concurrent Worker injection
requests never deliver the same annotation twice.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .connection import get_pool

VALID_SELECTION_MODES = frozenset({"element", "region"})
VALID_SEVERITIES = frozenset({"bug", "ux", "copy", "question"})
VALID_STATUSES = frozenset({"open", "consumed", "dismissed"})

MAX_TAB_ID_LEN = 64
MAX_WORKTREE_KEY_LEN = 256
MAX_COMMENT_LEN = 2000
MAX_EXCERPT_LEN = 300
MAX_LIST_LIMIT = 200

_COLUMNS = (
    "annotation_id, tab_id, worktree_key, session_key, selection_mode, "
    "page_url, page_title, css_selector, ax_role, ax_name, snapshot_ref, "
    "element_text_excerpt, viewport_rect_json, crop_screenshot_path, "
    "severity, comment_text, status, created_by, consumed_by_session, "
    "consumed_by_dispatch, consumed_at, created_at, updated_at"
)


def new_annotation_id() -> str:
    """Return a deterministic-prefix annotation identifier ``bta_<12 lowercase hex>``."""
    return f"bta_{secrets.token_hex(6)}"


def _decode_json_object(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _row(record: Any) -> dict[str, Any]:
    return {
        "annotation_id": str(record["annotation_id"]),
        "tab_id": str(record["tab_id"]),
        "worktree_key": str(record["worktree_key"]),
        "session_key": record["session_key"],
        "selection_mode": str(record["selection_mode"]),
        "page_url": str(record["page_url"]),
        "page_title": str(record["page_title"]),
        "css_selector": str(record["css_selector"]),
        "ax_role": str(record["ax_role"]),
        "ax_name": str(record["ax_name"]),
        "snapshot_ref": record["snapshot_ref"],
        "element_text_excerpt": str(record["element_text_excerpt"]),
        "viewport_rect": _decode_json_object(record["viewport_rect_json"]),
        "crop_screenshot_path": str(record["crop_screenshot_path"]),
        "severity": str(record["severity"]),
        "comment_text": str(record["comment_text"]),
        "status": str(record["status"]),
        "created_by": str(record["created_by"]),
        "consumed_by_session": record["consumed_by_session"],
        "consumed_by_dispatch": record["consumed_by_dispatch"],
        "consumed_at": _iso(record["consumed_at"]),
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


async def create_annotation(
    *,
    tab_id: str,
    worktree_key: str,
    page_url: str,
    comment_text: str,
    annotation_id: str | None = None,
    session_key: str | None = None,
    selection_mode: str = "element",
    page_title: str = "",
    css_selector: str = "",
    ax_role: str = "",
    ax_name: str = "",
    snapshot_ref: str | None = None,
    element_text_excerpt: str = "",
    viewport_rect: Mapping[str, Any] | None = None,
    crop_screenshot_path: str = "",
    severity: str = "ux",
    created_by: str = "operator",
    pool: Any = None,
) -> dict[str, Any]:
    """Insert a new ``open`` browser tab annotation and return the stored record."""
    clean_tab_id = _clean_required(tab_id, field="tab_id", max_len=MAX_TAB_ID_LEN)
    clean_worktree = _clean_required(worktree_key, field="worktree_key", max_len=MAX_WORKTREE_KEY_LEN)
    clean_url = _clean_required(page_url, field="page_url", max_len=4096)
    clean_comment = _clean_required(comment_text, field="comment_text", max_len=MAX_COMMENT_LEN)
    if selection_mode not in VALID_SELECTION_MODES:
        raise ValueError(f"selection_mode must be one of {sorted(VALID_SELECTION_MODES)}")
    if severity not in VALID_SEVERITIES:
        raise ValueError(f"severity must be one of {sorted(VALID_SEVERITIES)}")
    if viewport_rect is not None and not isinstance(viewport_rect, Mapping):
        raise ValueError("viewport_rect must be an object")

    ann_id = _clean_required(annotation_id, field="annotation_id", max_len=64) if annotation_id else new_annotation_id()
    excerpt = (element_text_excerpt or "")[:MAX_EXCERPT_LEN]
    rect_json = json.dumps(dict(viewport_rect) if viewport_rect else {}, separators=(",", ":"), ensure_ascii=False)
    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"""
        INSERT INTO browser_tab_annotations (
            annotation_id, tab_id, worktree_key, session_key, selection_mode,
            page_url, page_title, css_selector, ax_role, ax_name, snapshot_ref,
            element_text_excerpt, viewport_rect_json, crop_screenshot_path,
            severity, comment_text, status, created_by
        )
        VALUES (
            $1, $2, $3, $4, $5,
            $6, $7, $8, $9, $10, $11,
            $12, $13::jsonb, $14,
            $15, $16, 'open', $17
        )
        RETURNING {_COLUMNS}
        """,
        ann_id,
        clean_tab_id,
        clean_worktree,
        _clean_optional_str(session_key),
        selection_mode,
        clean_url,
        (page_title or "")[:512],
        (css_selector or "")[:1024],
        (ax_role or "")[:128],
        (ax_name or "")[:512],
        _clean_optional_str(snapshot_ref),
        excerpt,
        rect_json,
        (crop_screenshot_path or "")[:1024],
        severity,
        clean_comment,
        (created_by or "operator").strip() or "operator",
    )
    return _row(record)


async def get_annotation(annotation_id: str, *, pool: Any = None) -> dict[str, Any] | None:
    """Fetch one annotation by ID, or ``None`` if absent."""
    conn = pool or get_pool()
    record = await conn.fetchrow(
        f"SELECT {_COLUMNS} FROM browser_tab_annotations WHERE annotation_id = $1",
        annotation_id,
    )
    return _row(record) if record is not None else None


async def list_annotations(
    *,
    tab_id: str | None = None,
    worktree_key: str | None = None,
    session_key: str | None = None,
    status: str | None = None,
    limit: int = 100,
    pool: Any = None,
) -> list[dict[str, Any]]:
    """List annotations filtered by tab, worktree, session, and/or status."""
    if status is not None and status not in VALID_STATUSES:
        raise ValueError(f"status must be one of {sorted(VALID_STATUSES)}")
    capped_limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    clauses: list[str] = []
    args: list[Any] = []
    if tab_id is not None:
        args.append(tab_id.strip())
        clauses.append(f"tab_id = ${len(args)}")
    if worktree_key is not None:
        args.append(worktree_key.strip())
        clauses.append(f"worktree_key = ${len(args)}")
    if session_key is not None:
        args.append(session_key.strip())
        clauses.append(f"session_key = ${len(args)}")
    if status is not None:
        args.append(status)
        clauses.append(f"status = ${len(args)}")
    args.append(capped_limit)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    conn = pool or get_pool()
    records = await conn.fetch(
        f"""
        SELECT {_COLUMNS}
          FROM browser_tab_annotations
          {where}
         ORDER BY created_at DESC, annotation_id DESC
         LIMIT ${len(args)}
        """,
        *args,
    )
    return [_row(record) for record in records]


async def update_annotation(
    annotation_id: str,
    *,
    comment_text: str | None = None,
    severity: str | None = None,
    status: str | None = None,
    pool: Any = None,
) -> dict[str, Any] | None:
    """Update an annotation's comment, severity, or mark an ``open`` annotation ``dismissed``.

    Consumed annotations are immutable and rejected with ``ValueError``; transitioning to
    ``consumed`` must go through :func:`claim_open_annotations`.
    """
    if comment_text is None and severity is None and status is None:
        raise ValueError("at least one of comment_text, severity, or status is required")
    if status is not None and status != "dismissed":
        raise ValueError("status update only supports 'dismissed' (use inject to consume)")
    if severity is not None and severity not in VALID_SEVERITIES:
        raise ValueError(f"severity must be one of {sorted(VALID_SEVERITIES)}")
    clean_comment: str | None = None
    if comment_text is not None:
        clean_comment = _clean_required(comment_text, field="comment_text", max_len=MAX_COMMENT_LEN)

    conn = pool or get_pool()
    existing = await get_annotation(annotation_id, pool=conn)
    if existing is None:
        return None
    if existing["status"] == "consumed":
        raise ValueError("consumed annotations cannot be modified")
    if status == "dismissed" and existing["status"] != "open":
        raise ValueError(f"cannot dismiss annotation in status {existing['status']!r}")

    sets: list[str] = ["updated_at = now()"]
    args: list[Any] = [annotation_id]
    if clean_comment is not None:
        args.append(clean_comment)
        sets.append(f"comment_text = ${len(args)}")
    if severity is not None:
        args.append(severity)
        sets.append(f"severity = ${len(args)}")
    if status == "dismissed":
        sets.append("status = 'dismissed'")

    record = await conn.fetchrow(
        f"""
        UPDATE browser_tab_annotations
           SET {', '.join(sets)}
         WHERE annotation_id = $1
           AND status <> 'consumed'
         RETURNING {_COLUMNS}
        """,
        *args,
    )
    return _row(record) if record is not None else None


async def claim_open_annotations(
    *,
    annotation_ids: Sequence[str] | None = None,
    tab_id: str | None = None,
    worktree_key: str | None = None,
    consumed_by_session: str | None = None,
    consumed_by_dispatch: str | None = None,
    pool: Any = None,
) -> list[dict[str, Any]]:
    """Atomically transition matching ``open`` annotations to ``consumed`` and return them.

    Uses a single ``UPDATE ... WHERE status = 'open' RETURNING ...`` statement so
    concurrent injection calls can never claim the same annotation twice.
    """
    ids = [str(item).strip() for item in (annotation_ids or ()) if str(item).strip()]
    if not ids and not (tab_id and tab_id.strip()) and not (worktree_key and worktree_key.strip()):
        raise ValueError("provide annotation_ids, tab_id, or worktree_key to claim annotations")

    args: list[Any] = [
        _clean_optional_str(consumed_by_session),
        _clean_optional_str(consumed_by_dispatch),
    ]
    clauses: list[str] = ["status = 'open'"]
    if ids:
        args.append(ids)
        clauses.append(f"annotation_id = ANY(${len(args)}::text[])")
    if tab_id is not None and tab_id.strip():
        args.append(tab_id.strip())
        clauses.append(f"tab_id = ${len(args)}")
    if worktree_key is not None and worktree_key.strip():
        args.append(worktree_key.strip())
        clauses.append(f"worktree_key = ${len(args)}")

    conn = pool or get_pool()
    records = await conn.fetch(
        f"""
        UPDATE browser_tab_annotations
           SET status = 'consumed',
               consumed_by_session = $1,
               consumed_by_dispatch = $2,
               consumed_at = now(),
               updated_at = now()
         WHERE {' AND '.join(clauses)}
         RETURNING {_COLUMNS}
        """,
        *args,
    )
    rows = [_row(record) for record in records]
    rows.sort(key=lambda item: (item["created_at"] or "", item["annotation_id"]))
    return rows


async def reopen_annotations(annotation_ids: Sequence[str], *, pool: Any = None) -> int:
    """Compensate a failed delivery by restoring claimed ``consumed`` annotations to ``open``."""
    ids = [str(item).strip() for item in annotation_ids if str(item).strip()]
    if not ids:
        return 0
    conn = pool or get_pool()
    records = await conn.fetch(
        """
        UPDATE browser_tab_annotations
           SET status = 'open',
               consumed_by_session = NULL,
               consumed_by_dispatch = NULL,
               consumed_at = NULL,
               updated_at = now()
         WHERE annotation_id = ANY($1::text[])
           AND status = 'consumed'
         RETURNING annotation_id
        """,
        ids,
    )
    return len(records)
