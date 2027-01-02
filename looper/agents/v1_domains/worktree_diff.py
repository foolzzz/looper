"""Operator-only `/api/v1/worktree_diff/*` endpoints (v2.20.0 Track A, migration 2960)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, OpError
from .. import worktree_diff as worktree_diff_service
from ...db import worktree_diff_comments as db_comments

logger = logging.getLogger(__name__)

_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}
_SIDE = {"type": "string", "enum": ["old", "new"]}
_COMMENT_STATUS = {"type": "string", "enum": ["open", "injected", "resolved", "dismissed"]}
_UPDATE_STATUS = {"type": ["string", "null"], "enum": ["open", "resolved", "dismissed", None]}
_FILTER_STATUS = {"type": ["string", "null"], "enum": ["open", "injected", "resolved", "dismissed", None]}
_DELIVERY = {"type": "string", "enum": ["steer", "queue"]}
_DELIVERY_CHANNEL = {"type": "string", "enum": ["live_worker", "session_queue", "session_history", "none"]}
_DELIVERY_MODE = {"type": "string", "enum": ["steer", "queued", "saved"]}
_DIFF_MODE = {"type": "string", "enum": ["unified", "split"]}
_LINE_KIND = {"type": "string", "enum": ["context", "add", "del"]}

_DIFF_FILE = _object(
    {
        "path": _STR,
        "old_path": _NULL_STR,
        "status": _STR,
        "staged": _BOOL,
        "additions": _INT,
        "deletions": _INT,
        "binary": _BOOL,
        "truncated": _BOOL,
        "open_comment_count": _INT,
    },
    [
        "path",
        "old_path",
        "status",
        "staged",
        "additions",
        "deletions",
        "binary",
        "truncated",
        "open_comment_count",
    ],
    closed=True,
)

_HUNK_LINE = _object(
    {
        "kind": _LINE_KIND,
        "old_line": _NULL_INT,
        "new_line": _NULL_INT,
        "text": _STR,
    },
    ["kind", "old_line", "new_line", "text"],
    closed=True,
)

_HUNK = _object(
    {
        "header": _STR,
        "old_start": _INT,
        "old_count": _INT,
        "new_start": _INT,
        "new_count": _INT,
        "lines": _array(_HUNK_LINE),
    },
    ["header", "old_start", "old_count", "new_start", "new_count", "lines"],
    closed=True,
)

_COMMENT = _object(
    {
        "comment_id": _STR,
        "worktree_key": _STR,
        "file_path": _STR,
        "line_start": _INT,
        "line_end": _INT,
        "side": _SIDE,
        "body": _STR,
        "code_excerpt": _STR,
        "status": _COMMENT_STATUS,
        "session_key": _NULL_STR,
        "injected_run_id": _NULL_STR,
        "injected_at": _NULL_STR,
        "created_by": _STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    [
        "comment_id",
        "worktree_key",
        "file_path",
        "line_start",
        "line_end",
        "side",
        "body",
        "code_excerpt",
        "status",
        "session_key",
        "injected_run_id",
        "injected_at",
        "created_by",
        "created_at",
        "updated_at",
    ],
    closed=True,
)

_FILES_REQ = _object(
    {
        "worktree_key": {**_STR, "minLength": 1, "maxLength": 256},
        "base_ref": _NULL_STR,
        "include_untracked": _BOOL,
        "limit": {"type": "integer", "minimum": 1, "maximum": 500},
    },
    ["worktree_key"],
    closed=True,
)

_FILES_RES = _object(
    {
        "worktree_key": _STR,
        "branch": _STR,
        "base_ref": _NULL_STR,
        "head_sha": _STR,
        "files": _array(_DIFF_FILE),
        "truncated": _BOOL,
        "total_additions": _INT,
        "total_deletions": _INT,
    },
    [
        "worktree_key",
        "branch",
        "base_ref",
        "head_sha",
        "files",
        "truncated",
        "total_additions",
        "total_deletions",
    ],
    closed=True,
)

_FILE_PATCH_REQ = _object(
    {
        "worktree_key": {**_STR, "minLength": 1, "maxLength": 256},
        "file_path": {**_STR, "minLength": 1, "maxLength": 1024},
        "base_ref": _NULL_STR,
        "mode": _DIFF_MODE,
        "context_lines": {"type": "integer", "minimum": 0, "maximum": 20},
    },
    ["worktree_key", "file_path"],
    closed=True,
)

_FILE_PATCH_RES = _object(
    {
        "worktree_key": _STR,
        "file_path": _STR,
        "status": _STR,
        "binary": _BOOL,
        "truncated": _BOOL,
        "truncation_reason": _NULL_STR,
        "byte_size": _INT,
        "additions": _INT,
        "deletions": _INT,
        "patch": _STR,
        "hunks": _array(_HUNK),
    },
    [
        "worktree_key",
        "file_path",
        "status",
        "binary",
        "truncated",
        "truncation_reason",
        "byte_size",
        "additions",
        "deletions",
        "patch",
        "hunks",
    ],
    closed=True,
)

_COMMENT_CREATE_REQ = _object(
    {
        "worktree_key": {**_STR, "minLength": 1, "maxLength": 256},
        "file_path": {**_STR, "minLength": 1, "maxLength": 1024},
        "line_start": {"type": "integer", "minimum": 1},
        "line_end": {"type": ["integer", "null"], "minimum": 1},
        "side": _SIDE,
        "body": {**_STR, "minLength": 1, "maxLength": 4000},
        "code_excerpt": {**_STR, "maxLength": 2000},
        "session_key": _NULL_STR,
    },
    ["worktree_key", "file_path", "line_start", "body"],
    closed=True,
)

_COMMENT_LIST_REQ = _object(
    {
        "worktree_key": {**_STR, "minLength": 1, "maxLength": 256},
        "file_path": _NULL_STR,
        "status": _FILTER_STATUS,
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
    ["worktree_key"],
    closed=True,
)

_COMMENT_UPDATE_REQ = _object(
    {
        "comment_id": {**_STR, "minLength": 1, "maxLength": 64},
        "body": {"type": ["string", "null"], "minLength": 1, "maxLength": 4000},
        "status": _UPDATE_STATUS,
    },
    ["comment_id"],
    closed=True,
)

_COMMENTS_INJECT_REQ = _object(
    {
        "worktree_key": {**_STR, "minLength": 1, "maxLength": 256},
        "comment_ids": {**_array({**_STR, "minLength": 1, "maxLength": 64}), "minItems": 1, "maxItems": 100},
        "dispatch_id": _NULL_STR,
        "session_key": _NULL_STR,
        "task_id": _NULL_STR,
        "delivery": _DELIVERY,
    },
    ["worktree_key"],
    closed=True,
)

_COMMENTS_INJECT_RES = _object(
    {
        "injected_count": _INT,
        "comment_ids": _array(_STR),
        "injected_run_id": _NULL_STR,
        "delivery_channel": _DELIVERY_CHANNEL,
        "delivery_mode": _DELIVERY_MODE,
        "target_dispatch_id": _NULL_STR,
        "target_session_key": _NULL_STR,
        "message_preview": _STR,
        "comments_version": _INT,
        "updated_at": _STR,
    },
    [
        "injected_count",
        "comment_ids",
        "injected_run_id",
        "delivery_channel",
        "delivery_mode",
        "target_dispatch_id",
        "target_session_key",
        "message_preview",
    ],
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "worktree_diff.files",
        "POST",
        "/api/v1/worktree_diff/files",
        "List changed files in a registered worktree.",
        "List changed files in a registered worktree. Runs read-only git commands and attaches open inline comment counts.",
        _FILES_REQ,
        _FILES_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "worktree_diff.file_patch",
        "POST",
        "/api/v1/worktree_diff/file_patch",
        "Read a bounded structured diff patch for one file in a worktree.",
        "Read a bounded structured diff patch for one file in a worktree. Rejects path traversal and truncates "
        "oversized or binary files safely.",
        _FILE_PATCH_REQ,
        _FILE_PATCH_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "worktree_diff.comment_create",
        "POST",
        "/api/v1/worktree_diff/comment_create",
        "Create an inline code review comment on a worktree diff line.",
        "Create an inline code review comment on a worktree diff line. Persists the comment for later batch injection.",
        _COMMENT_CREATE_REQ,
        _object(
            {"comment": _COMMENT, "open_count": _INT, "comments_version": _INT, "updated_at": _STR},
            ["comment"],
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "worktree_diff.comment_list",
        "POST",
        "/api/v1/worktree_diff/comment_list",
        "List inline code review comments for a worktree.",
        "List inline code review comments for a worktree. Supports filtering by file_path and status.",
        _COMMENT_LIST_REQ,
        _object(
            {"comments": _array(_COMMENT), "open_count": _INT, "comments_version": _INT, "updated_at": _STR},
            ["comments", "open_count"],
            closed=True,
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "worktree_diff.comment_update",
        "POST",
        "/api/v1/worktree_diff/comment_update",
        "Update or resolve/dismiss an inline code review comment.",
        "Update or resolve/dismiss an inline code review comment. Transitions status to open, resolved, or dismissed.",
        _COMMENT_UPDATE_REQ,
        _object(
            {"comment": _COMMENT, "open_count": _INT, "comments_version": _INT, "updated_at": _STR},
            ["comment"],
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "worktree_diff.comments_inject",
        "POST",
        "/api/v1/worktree_diff/comments_inject",
        "Atomically inject open inline diff comments into the active Worktree worker.",
        "Atomically inject open inline diff comments into the active Worktree worker. Claims comments with "
        "FOR UPDATE SKIP LOCKED and wraps repository excerpts in untrusted content fences.",
        _COMMENTS_INJECT_REQ,
        _COMMENTS_INJECT_RES,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


_WORKTREE_COMMENT_VERSIONS: dict[str, int] = {}
_WORKTREE_COMMENT_UPDATED_AT: dict[str, str] = {}


def _current_comments_state(worktree_key: str) -> tuple[int, str]:
    version = _WORKTREE_COMMENT_VERSIONS.get(worktree_key, 0)
    updated_at = _WORKTREE_COMMENT_UPDATED_AT.get(worktree_key) or datetime.now(timezone.utc).isoformat()
    return version, updated_at


def _bump_comments_state(worktree_key: str) -> tuple[int, str]:
    version = _WORKTREE_COMMENT_VERSIONS.get(worktree_key, 0) + 1
    ts = datetime.now(timezone.utc).isoformat()
    _WORKTREE_COMMENT_VERSIONS[worktree_key] = version
    _WORKTREE_COMMENT_UPDATED_AT[worktree_key] = ts
    return version, ts


def _publish_worktree_diff_updated(
    server: Any,
    *,
    worktree_key: str,
    action: str,
    comment_ids: list[str],
    open_count: int,
    version: int | None = None,
    ts: str | None = None,
    injected_run_id: str | None = None,
    task_id: str | None = None,
) -> None:
    if server is None:
        return
    broadcaster = getattr(server, "_broadcaster", None) or getattr(server, "broadcaster", None)
    publish_topic = getattr(broadcaster, "publish_topic", None) if broadcaster is not None else None
    if not callable(publish_topic):
        return
    event_ts = ts or datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "worktree_key": worktree_key,
        "action": action,
        "comment_ids": comment_ids,
        "injected_run_id": injected_run_id,
        "open_count": open_count,
        "ts": event_ts,
    }
    if version is not None:
        payload["version"] = int(version)
        payload["comments_version"] = int(version)
    try:
        publish_topic(
            "worktree_diff.updated",
            payload,
            task_id=(str(task_id).strip() if task_id and str(task_id).strip() else "*"),
        )
    except Exception:
        logger.warning("failed to publish worktree_diff.updated event", exc_info=True)


async def run(server: Any, operation: Operation, arguments: dict[str, Any], principal: Any, headers: Any) -> dict[str, Any]:
    del principal, headers
    await worktree_diff_service.require_enabled()

    op_id = operation.operation_id
    live_workers = (
        getattr(server, "_live_workers", None) or getattr(server, "live_workers", None)
        if server is not None
        else None
    )

    if op_id == "worktree_diff.files":
        return await worktree_diff_service.list_worktree_files(
            worktree_key=str(arguments["worktree_key"]),
            base_ref=arguments.get("base_ref"),
            include_untracked=bool(arguments.get("include_untracked", True)),
            limit=int(arguments.get("limit") or worktree_diff_service.DEFAULT_DIFF_FILES_LIMIT),
        )

    if op_id == "worktree_diff.file_patch":
        return await worktree_diff_service.get_file_patch(
            worktree_key=str(arguments["worktree_key"]),
            file_path=str(arguments["file_path"]),
            base_ref=arguments.get("base_ref"),
            mode=str(arguments.get("mode") or "unified"),
            context_lines=int(arguments.get("context_lines") if arguments.get("context_lines") is not None else 3),
        )

    if op_id == "worktree_diff.comment_create":
        comment = await worktree_diff_service.create_comment(
            worktree_key=str(arguments["worktree_key"]),
            file_path=str(arguments["file_path"]),
            line_start=int(arguments["line_start"]),
            line_end=arguments.get("line_end"),
            side=str(arguments.get("side") or "new"),
            body=str(arguments["body"]),
            code_excerpt=str(arguments.get("code_excerpt") or ""),
            session_key=arguments.get("session_key"),
        )
        open_count = await db_comments.count_open_comments(comment["worktree_key"])
        version, ts = _bump_comments_state(comment["worktree_key"])
        _publish_worktree_diff_updated(
            server,
            worktree_key=comment["worktree_key"],
            action="comment_created",
            comment_ids=[comment["comment_id"]],
            open_count=open_count,
            version=version,
            ts=ts,
        )
        return {"comment": comment, "open_count": open_count, "comments_version": version, "updated_at": ts}

    if op_id == "worktree_diff.comment_list":
        wt_key = str(arguments["worktree_key"])
        # Snapshot version before the async query so a concurrent write always receives a strictly higher version.
        version, ts = _current_comments_state(wt_key)
        listed = await worktree_diff_service.list_comments(
            worktree_key=wt_key,
            file_path=arguments.get("file_path"),
            status=arguments.get("status"),
            limit=int(arguments.get("limit") or 100),
        )
        return {**listed, "comments_version": version, "updated_at": ts}

    if op_id == "worktree_diff.comment_update":
        comment = await worktree_diff_service.update_comment(
            str(arguments["comment_id"]),
            body=arguments.get("body"),
            status=arguments.get("status"),
        )
        open_count = await db_comments.count_open_comments(comment["worktree_key"])
        version, ts = _bump_comments_state(comment["worktree_key"])
        _publish_worktree_diff_updated(
            server,
            worktree_key=comment["worktree_key"],
            action="comment_updated",
            comment_ids=[comment["comment_id"]],
            open_count=open_count,
            version=version,
            ts=ts,
            injected_run_id=comment.get("injected_run_id"),
        )
        return {"comment": comment, "open_count": open_count, "comments_version": version, "updated_at": ts}

    if op_id == "worktree_diff.comments_inject":
        bus = getattr(server, "_bus", None) or getattr(server, "bus", None)
        wt_key = str(arguments["worktree_key"])
        result = await worktree_diff_service.inject_comments(
            worktree_key=wt_key,
            comment_ids=arguments.get("comment_ids"),
            dispatch_id=arguments.get("dispatch_id"),
            session_key=arguments.get("session_key"),
            task_id=arguments.get("task_id"),
            delivery=str(arguments.get("delivery") or "steer"),
            live_workers=live_workers,
            bus=bus,
        )
        if int(result.get("injected_count") or 0) > 0 and result.get("delivery_channel") not in (None, "", "none"):
            open_count = await db_comments.count_open_comments(wt_key)
            version, ts = _bump_comments_state(wt_key)
            _publish_worktree_diff_updated(
                server,
                worktree_key=wt_key,
                action="comments_injected",
                comment_ids=list(result.get("comment_ids") or ()),
                open_count=open_count,
                version=version,
                ts=ts,
                injected_run_id=result.get("injected_run_id"),
                task_id=arguments.get("task_id"),
            )
            return {**result, "comments_version": version, "updated_at": ts}
        version, ts = _current_comments_state(wt_key)
        return {**result, "comments_version": version, "updated_at": ts}

    raise OpError(ErrorCode.INVALID, f"unknown worktree_diff operation {op_id!r}")
