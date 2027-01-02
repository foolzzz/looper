"""Operator-only Remote Devbox Worktree Diff & SSH Port-Forwarding API (`/api/v1/remote_worktree/*`)."""

from __future__ import annotations

import logging
from typing import Any

from .. import remote_worktree as rw_service
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, OpError, PublicOpError

logger = logging.getLogger(__name__)

_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}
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
    closed=True,
)

_HUNK_LINE = _object(
    {
        "kind": _LINE_KIND,
        "old_line": _NULL_INT,
        "new_line": _NULL_INT,
        "text": _STR,
    },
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
    closed=True,
)

_PORT_FORWARD_VIEW = _object(
    {
        "forward_id": _STR,
        "host_id": _STR,
        "host_name": _STR,
        "local_port": _INT,
        "local_url": _STR,
        "remote_port": _INT,
        "task_id": _NULL_STR,
        "worktree_key": _NULL_STR,
        "healthy": _BOOL,
        "created_at": _STR,
    },
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "remote_worktree.diff_files",
        "POST",
        "/api/v1/remote_worktree/diff_files",
        "List changed files in a remote SSH Devbox worktree.",
        "List changed files in a remote SSH Devbox worktree. Runs read-only git commands over SSH on an allowlisted execution host and returns worktree_diff.files schema.",
        _object(
            {
                "host_id": {**_STR, "minLength": 1, "maxLength": 128},
                "worktree_path": {**_STR, "minLength": 1, "maxLength": 1024},
                "base_ref": _NULL_STR,
                "include_untracked": _BOOL,
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            ["host_id", "worktree_path"],
            closed=True,
        ),
        _object(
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
            closed=True,
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "remote_worktree.file_patch",
        "POST",
        "/api/v1/remote_worktree/file_patch",
        "Read a bounded diff patch for one file in a remote SSH Devbox worktree.",
        "Read a bounded diff patch for one file in a remote SSH Devbox worktree. Rejects path traversal and enforces 512 KiB / 8000-line limits.",
        _object(
            {
                "host_id": {**_STR, "minLength": 1, "maxLength": 128},
                "worktree_path": {**_STR, "minLength": 1, "maxLength": 1024},
                "file_path": {**_STR, "minLength": 1, "maxLength": 1024},
                "base_ref": _NULL_STR,
                "context_lines": {"type": "integer", "minimum": 0, "maximum": 20},
            },
            ["host_id", "worktree_path", "file_path"],
            closed=True,
        ),
        _object(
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
            closed=True,
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "remote_worktree.port_forward_start",
        "POST",
        "/api/v1/remote_worktree/port_forward_start",
        "Start a loopback-only SSH local port forward to a remote Devbox dev-server port.",
        "Start a loopback-only SSH local port forward to a remote Devbox dev-server port. Binds 127.0.0.1:<local_port> -> remote 127.0.0.1:<remote_port> (max 4 per host).",
        _object(
            {
                "host_id": {**_STR, "minLength": 1, "maxLength": 128},
                "remote_port": {"type": "integer", "minimum": 1024, "maximum": 65535},
                "task_id": _NULL_STR,
                "worktree_key": _NULL_STR,
            },
            ["host_id", "remote_port"],
            closed=True,
        ),
        _PORT_FORWARD_VIEW,
        risk="write",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "remote_worktree.port_forward_stop",
        "POST",
        "/api/v1/remote_worktree/port_forward_stop",
        "Stop an active loopback SSH local port forward.",
        "Stop an active loopback SSH local port forward. Terminates the managed SSH forwarding child process and releases its local loopback port.",
        _object(
            {
                "forward_id": {**_STR, "minLength": 1, "maxLength": 64},
            },
            ["forward_id"],
            closed=True,
        ),
        _object({"forward_id": _STR, "stopped": _BOOL}, closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "remote_worktree.port_forward_list",
        "POST",
        "/api/v1/remote_worktree/port_forward_list",
        "List active managed loopback SSH local port forwards.",
        "List active managed loopback SSH local port forwards. Returns active local loopback forwards and their health status.",
        _object(
            {
                "host_id": _NULL_STR,
                "task_id": _NULL_STR,
            },
            [],
            closed=True,
        ),
        _object({"forwards": _array(_PORT_FORWARD_VIEW)}, closed=True),
        risk="read",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
)


async def run(
    server: Any,
    operation: Operation,
    arguments: dict[str, Any],
    principal: Any,
    headers: Any,
) -> dict[str, Any]:
    del server, principal, headers
    op_id = operation.operation_id
    mgr = rw_service.get_port_forward_manager()
    try:
        if op_id == "remote_worktree.diff_files":
            return await rw_service.list_remote_diff_files(
                host_id=str(arguments["host_id"]),
                worktree_path=str(arguments["worktree_path"]),
                base_ref=arguments.get("base_ref"),
                include_untracked=bool(arguments.get("include_untracked", True)),
                limit=int(arguments.get("limit") or 200),
            )
        if op_id == "remote_worktree.file_patch":
            return await rw_service.get_remote_file_patch(
                host_id=str(arguments["host_id"]),
                worktree_path=str(arguments["worktree_path"]),
                file_path=str(arguments["file_path"]),
                base_ref=arguments.get("base_ref"),
                context_lines=int(arguments.get("context_lines", 3)),
            )
        if op_id == "remote_worktree.port_forward_start":
            return await mgr.start(
                host_id=str(arguments["host_id"]),
                remote_port=int(arguments["remote_port"]),
                task_id=arguments.get("task_id"),
                worktree_key=arguments.get("worktree_key"),
            )
        if op_id == "remote_worktree.port_forward_stop":
            forward_id = str(arguments["forward_id"])
            if not mgr.has_forward(forward_id):
                await rw_service.require_remote_preview_enabled()
            return await mgr.stop(forward_id)
        if op_id == "remote_worktree.port_forward_list":
            await rw_service.require_remote_preview_enabled()
            return {
                "forwards": mgr.list_forwards(
                    host_id=arguments.get("host_id"),
                    task_id=arguments.get("task_id"),
                )
            }
    except PublicOpError:
        raise
    except OpError:
        raise
    except Exception as exc:
        logger.warning("remote_worktree op failed op=%s error_type=%s", op_id, type(exc).__name__)
        raise OpError(ErrorCode.UNAVAILABLE, "remote worktree operation unavailable") from None
    raise OpError(ErrorCode.NOT_FOUND, f"unknown remote_worktree operation: {op_id}")
