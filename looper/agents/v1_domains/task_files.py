"""Operator-only task file tree, file preview, optimistic-lock file writes, and local port discovery."""

from .. import task_files
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops.config import answered

_TREE_REASON = {**_NULL_STR, "enum": ["workspace_missing", "io_error", None]}
_FILE_REASON = {**_NULL_STR, "enum": ["workspace_missing", "not_found", "not_a_file", "io_error", None]}
_ENCODING = {**_NULL_STR, "enum": ["utf-8", "base64", None]}

RESULTS = {}
OPERATIONS = (
    Operation(
        "tasks.files_list",
        "POST",
        "/api/v1/tasks/files_list",
        "List files in a task's workspace.",
        "List files in a task's workspace. Returns a bounded relative directory tree inside the task's "
        "active worktree or workspace directory, excluding build and VCS directories and symlinks.",
        _object(
            {
                "task_id": {**_STR, "minLength": 1},
                "max_entries": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 500},
            },
            ["task_id"],
            closed=True,
        ),
        _object(
            {
                "task_id": _STR,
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
        # Reads the task's local workspace directory tree without mutating files.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "tasks.file_read",
        "POST",
        "/api/v1/tasks/file_read",
        "Read a bounded preview of a file in a task's workspace.",
        "Read a bounded preview of a file in a task's workspace. Refuses path traversal and symlink escapes, "
        "returning UTF-8 text, base64 data URIs for supported images, or binary metadata up to the byte cap.",
        _object(
            {
                "task_id": {**_STR, "minLength": 1},
                "path": {**_STR, "minLength": 1},
                "max_bytes": {"type": "integer", "minimum": 1, "maximum": 1_048_576, "default": 262_144},
            },
            ["task_id", "path"],
            closed=True,
        ),
        _object(
            {
                "task_id": _STR,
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
        # Reads a confined file inside the task's local workspace directory.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "tasks.file_write",
        "POST",
        "/api/v1/tasks/file_write",
        "Write UTF-8 text to a file in a task's workspace with optimistic locking.",
        "Write UTF-8 text to an existing file in a task's workspace. Refuses path traversal, symlink escapes, "
        "binary files, payloads over 1 MiB, and stale expected_sha256 digests with 409 conflict.",
        _object(
            {
                "task_id": {**_STR, "minLength": 1},
                "path": {**_STR, "minLength": 1},
                "content": _STR,
                "expected_sha256": {**_STR, "minLength": 1},
            },
            ["task_id", "path", "content", "expected_sha256"],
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
        # Atomically updates a confined text file inside the task's local workspace directory.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "tasks.ports_list",
        "POST",
        "/api/v1/tasks/ports_list",
        "Discover local loopback TCP ports for task preview.",
        "Discover local loopback TCP ports for task preview. Runs a bounded read-only port lookup for the "
        "current user, excluding Looper's own server port and PostgreSQL ports.",
        _object({"task_id": {**_STR, "minLength": 1}}, ["task_id"], closed=True),
        _object(
            {
                "task_id": _STR,
                "ports": {
                    **_array(
                        _object(
                            {
                                "port": _INT,
                                "host": _STR,
                                "process": _STR,
                                "pid": _INT,
                                "url": _STR,
                            },
                            closed=True,
                        )
                    ),
                    "maxItems": 50,
                },
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        # Runs a read-only local lsof lookup owned by the current UID.
        level=ActionLevel.MACHINE,
    ),
)


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "tasks.files_list":
        return await answered(
            task_files.read_file_tree(
                arguments["task_id"],
                max_entries=arguments.get("max_entries", task_files.DEFAULT_MAX_ENTRIES),
            )
        )
    if operation.operation_id == "tasks.file_read":
        return await answered(
            task_files.read_file_content(
                arguments["task_id"],
                arguments["path"],
                max_bytes=arguments.get("max_bytes", task_files.DEFAULT_MAX_BYTES),
            )
        )
    if operation.operation_id == "tasks.file_write":
        return await answered(
            task_files.write_file_content(
                arguments["task_id"],
                arguments["path"],
                arguments["content"],
                arguments["expected_sha256"],
            )
        )
    server_port = getattr(server, "_port", None)
    exclude = (server_port,) if isinstance(server_port, int) and server_port > 0 else ()
    return await answered(task_files.list_local_ports(arguments["task_id"], exclude_ports=exclude))
