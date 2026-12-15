"""Operator-only task workspace multimodal attachments under ``.looper-attachments/``."""

from __future__ import annotations

from .. import task_attachments
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops.config import answered

_ATTACHMENT_RECORD = _object(
    {
        "attachment_id": _STR,
        "filename": _STR,
        "stored_name": _STR,
        "relative_path": _STR,
        "mime_type": _STR,
        "size_bytes": _INT,
        "sha256": _STR,
        "created_at": _STR,
    },
    closed=True,
)

_LIST_REASON = {**_NULL_STR, "enum": ["workspace_missing", None]}

RESULTS = {}
OPERATIONS = (
    Operation(
        "tasks.attachments_list",
        "POST",
        "/api/v1/tasks/attachments_list",
        "List materialized multimodal attachments in a task's workspace.",
        "List materialized multimodal attachments in a task's workspace. Reads the confined "
        ".looper-attachments/ metadata index without following symlinks.",
        _object({"task_id": {**_STR, "minLength": 1}}, ["task_id"], closed=True),
        _object(
            {
                "task_id": _STR,
                "kind": {**_STR, "enum": ["ok", "unavailable"]},
                "directory": _STR,
                "attachments": {**_array(_ATTACHMENT_RECORD), "maxItems": task_attachments.MAX_ATTACHMENTS_PER_TASK},
                "reason": _LIST_REASON,
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        # Reads the confined .looper-attachments directory inside the task's local workspace.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "tasks.attachment_upload",
        "POST",
        "/api/v1/tasks/attachment_upload",
        "Materialize a base64 attachment into a task's workspace.",
        "Materialize a base64 attachment into a task's workspace. Writes a read-only (0o444) file "
        "up to 10 MiB inside .looper-attachments/ with SHA-256 metadata for Planner, Worker, and Reviewer CLIs.",
        _object(
            {
                "task_id": {**_STR, "minLength": 1},
                "filename": {**_STR, "minLength": 1, "maxLength": 255},
                "content_base64": {**_STR, "minLength": 1},
                "mime_type": _NULL_STR,
            },
            ["task_id", "filename", "content_base64"],
            closed=True,
        ),
        _object(
            {
                "task_id": _STR,
                "attachment": _ATTACHMENT_RECORD,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        # Writes a read-only attachment file into the task's local workspace .looper-attachments folder.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "tasks.attachment_delete",
        "POST",
        "/api/v1/tasks/attachment_delete",
        "Delete a materialized attachment from a task's workspace.",
        "Delete a materialized attachment from a task's workspace. Removes the confined file and "
        "updates .looper-attachments/index.json without following symlinks.",
        _object(
            {
                "task_id": {**_STR, "minLength": 1},
                "attachment_id": {**_STR, "minLength": 1, "maxLength": 64},
            },
            ["task_id", "attachment_id"],
            closed=True,
        ),
        _object(
            {
                "task_id": _STR,
                "attachment_id": _STR,
                "deleted": _BOOL,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        # Removes a materialized attachment file from the task's local workspace .looper-attachments folder.
        level=ActionLevel.MACHINE,
    ),
)


async def run(server, operation, arguments, principal, headers):
    op_id = operation.operation_id
    if op_id == "tasks.attachments_list":
        return await answered(task_attachments.list_attachments(arguments["task_id"]))
    if op_id == "tasks.attachment_upload":
        return await answered(
            task_attachments.upload_attachment(
                arguments["task_id"],
                filename=arguments["filename"],
                content_base64=arguments["content_base64"],
                mime_type=arguments.get("mime_type"),
            )
        )
    if op_id == "tasks.attachment_delete":
        return await answered(
            task_attachments.delete_attachment(
                arguments["task_id"],
                attachment_id=arguments["attachment_id"],
            )
        )
    raise ValueError(f"unknown operation: {op_id}")
