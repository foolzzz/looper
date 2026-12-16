"""Operator-only project workspace file tree, bounded file preview, and optimistic-lock file writes."""

from __future__ import annotations

from typing import Any

from ...db import projects as db_projects
from .. import task_files
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, OpError
from ..ops.config import answered
from ..projects import HTTP_404, RequestError

_TREE_REASON = {**_NULL_STR, "enum": ["workspace_missing", "io_error", None]}
_FILE_REASON = {**_NULL_STR, "enum": ["workspace_missing", "not_found", "not_a_file", "io_error", None]}
_ENCODING = {**_NULL_STR, "enum": ["utf-8", "base64", None]}

RESULTS: dict[str, dict[str, Any]] = {}
OPERATIONS = (
    Operation(
        "projects.files_list",
        "POST",
        "/api/v1/projects/files_list",
        "List files in a project's workspace.",
        "List files in a project's workspace. Returns a bounded relative directory tree inside the project's "
        "work_dir, excluding build and VCS directories and symlinks.",
        _object(
            {
                "project_id": {**_STR, "minLength": 1},
                "max_entries": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 500},
            },
            ["project_id"],
            closed=True,
        ),
        _object(
            {
                "project_id": _STR,
                "kind": {**_STR, "enum": ["ok", "unavailable"]},
                "entries": {
                    **_array(
                        _object(
                            {
                                "path": _STR,
                                "kind": {**_STR, "enum": ["file", "dir"]},
                                "size": _INT,
                            },
                            closed=True,
                        )
                    ),
                    "maxItems": 2000,
                },
                "truncated": _BOOL,
                "reason": _TREE_REASON,
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        # Reads the project's local workspace directory tree without mutating files.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "projects.file_read",
        "POST",
        "/api/v1/projects/file_read",
        "Read a bounded preview of a file in a project's workspace.",
        "Read a bounded preview of a file in a project's workspace. Refuses path traversal and symlink escapes, "
        "returning UTF-8 text, base64 data URIs for supported images, or binary metadata up to the byte cap.",
        _object(
            {
                "project_id": {**_STR, "minLength": 1},
                "path": {**_STR, "minLength": 1},
                "max_bytes": {"type": "integer", "minimum": 1, "maximum": 1_048_576, "default": 262_144},
            },
            ["project_id", "path"],
            closed=True,
        ),
        _object(
            {
                "project_id": _STR,
                "kind": {**_STR, "enum": ["ok", "unavailable"]},
                "path": _STR,
                "encoding": _ENCODING,
                "mime_type": _NULL_STR,
                "content": _STR,
                "size": _INT,
                "truncated": _BOOL,
                "binary": _BOOL,
                "sha256": _NULL_STR,
                "reason": _FILE_REASON,
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        # Reads a confined file inside the project's local workspace directory.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "projects.file_write",
        "POST",
        "/api/v1/projects/file_write",
        "Write UTF-8 text to an existing file in a project's workspace.",
        "Write UTF-8 text to an existing file in a project's workspace. Refuses path traversal, symlink escapes, "
        "binary files, payloads over 1 MiB, and stale expected_sha256 digests with 409 conflict.",
        _object(
            {
                "project_id": {**_STR, "minLength": 1},
                "path": {**_STR, "minLength": 1},
                "content": _STR,
                "expected_sha256": {**_STR, "minLength": 1},
            },
            ["project_id", "path", "content", "expected_sha256"],
            closed=True,
        ),
        _object(
            {
                "path": _STR,
                "sha256": _STR,
                "bytes_written": _INT,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        # Atomically updates a confined text file inside the project's local workspace directory.
        level=ActionLevel.MACHINE,
    ),
)


async def _resolve_project_root(project_id: str):
    project = await db_projects.get_project(project_id)
    if project is None:
        raise RequestError(HTTP_404, "project not found")
    work_dir = str(project.get("work_dir") or "").strip()
    return await task_files.resolve_workspace_root(work_dir)


async def read_project_file_tree(
    project_id: str, *, max_entries: int = task_files.DEFAULT_MAX_ENTRIES,
) -> dict[str, Any]:
    if type(max_entries) is not int or not 1 <= max_entries <= task_files.HARD_MAX_ENTRIES:
        raise ValueError(f"max_entries must be an integer from 1 to {task_files.HARD_MAX_ENTRIES}")
    root, reason = await _resolve_project_root(project_id)
    if root is None:
        return {
            "project_id": project_id,
            "kind": "unavailable",
            "entries": [],
            "truncated": False,
            "reason": reason or "workspace_missing",
        }
    result = await task_files.read_directory_tree(root, max_entries=max_entries)
    return {"project_id": project_id, **result}


async def read_project_file_content(
    project_id: str, path: str, *, max_bytes: int = task_files.DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    if type(max_bytes) is not int or not 1 <= max_bytes <= task_files.HARD_MAX_BYTES:
        raise OpError(ErrorCode.INVALID, f"max_bytes must be an integer from 1 to {task_files.HARD_MAX_BYTES}", field="max_bytes")
    normalized = task_files._normalize_rel_path(path)
    if normalized is None:
        raise OpError(ErrorCode.INVALID_PATH, "path must be a relative path inside the project workspace", field="path")
    root, reason = await _resolve_project_root(project_id)
    if root is None:
        return {
            "project_id": project_id,
            "kind": "unavailable",
            "path": normalized,
            "encoding": None,
            "mime_type": None,
            "content": "",
            "size": 0,
            "truncated": False,
            "binary": False,
            "sha256": None,
            "reason": reason or "workspace_missing",
        }
    try:
        result = await task_files.read_directory_file(root, normalized, max_bytes=max_bytes)
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID_PATH, str(exc), field="path") from None
    return {"project_id": project_id, **result}


async def write_project_file_content(
    project_id: str, path: str, content: str, expected_sha256: str,
) -> dict[str, Any]:
    normalized = task_files._normalize_rel_path(path)
    if normalized is None:
        raise OpError(
            ErrorCode.INVALID_PATH,
            "path must be a relative path inside the project workspace",
            field="path",
        )
    if not isinstance(expected_sha256, str) or not expected_sha256.strip():
        raise OpError(ErrorCode.INVALID, "expected_sha256 is required", field="expected_sha256")
    root, reason = await _resolve_project_root(project_id)
    if root is None:
        raise OpError(
            ErrorCode.CONFLICT,
            f"project workspace is unavailable ({reason or 'workspace_missing'})",
        )
    return await task_files.write_directory_file(root, normalized, content, expected_sha256)


async def run(server, operation, arguments, principal, headers):
    _ = (server, principal, headers)
    if operation.operation_id == "projects.files_list":
        return await answered(
            read_project_file_tree(
                arguments["project_id"],
                max_entries=arguments.get("max_entries", task_files.DEFAULT_MAX_ENTRIES),
            )
        )
    if operation.operation_id == "projects.file_read":
        return await answered(
            read_project_file_content(
                arguments["project_id"],
                arguments["path"],
                max_bytes=arguments.get("max_bytes", task_files.DEFAULT_MAX_BYTES),
            )
        )
    return await answered(
        write_project_file_content(
            arguments["project_id"],
            arguments["path"],
            arguments["content"],
            arguments["expected_sha256"],
        )
    )
