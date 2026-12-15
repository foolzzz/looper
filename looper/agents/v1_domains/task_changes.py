"""Operator-only task file metadata and bounded unified diffs, without workspace preparation."""

from .. import task_changes
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _STR, _NULL_STR, _BOOL, _INT
from ..ops.config import answered


_FILE_STATUS = {**_STR, "enum": ["added", "modified", "deleted", "renamed", "copied",
                                 "type_changed", "conflicted", "untracked", "unknown"]}
_REASON = {**_NULL_STR, "enum": ["not_git", "workspace_missing",
                                 "branch_missing", "branch_changed", "git_error", None]}
_SCOPE = {**_NULL_STR, "enum": ["task_branch", "working_tree", None]}

RESULTS = {}
OPERATIONS = (
    Operation("tasks.changes", "POST", "/api/v1/tasks/changes", "Read a task's changed files.",
        "Read a task's changed files. Task branches include net changes since their base; in-place workspaces "
        "include only uncommitted changes. At most 200 entries, with an explicit truncation flag.",
        _object({"task_id": {**_STR, "minLength": 1},
                 "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100}},
                ["task_id"], closed=True),
        _object({"task_id": _STR, "kind": {**_STR, "enum": ["ok", "unavailable"]},
                 "scope": _SCOPE,
                 "files": {**_array(_object({"path": _STR,
                     "status": _FILE_STATUS,
                     "old_path": _NULL_STR}, closed=True)), "maxItems": 200},
                 "truncated": _BOOL, "reason": _REASON}, closed=True),
        risk="read", operator_only=True,
        # Reads the task's local repository by running read-only git commands.
        level=ActionLevel.MACHINE),
    Operation("tasks.diff", "POST", "/api/v1/tasks/diff", "Read bounded unified diffs for a task's changed files.",
        "Read bounded unified diffs for a task's changed files (optionally filtered to a single relative path). "
        "Uses the same repository and branch boundaries as tasks.changes, and caps returned patch size.",
        _object({"task_id": {**_STR, "minLength": 1},
                 "path": {**_STR, "minLength": 1},
                 "context_lines": {"type": "integer", "minimum": 0, "maximum": 20, "default": 3}},
                ["task_id"], closed=True),
        _object({"task_id": _STR, "kind": {**_STR, "enum": ["ok", "unavailable"]},
                 "scope": _SCOPE,
                 "files": {**_array(_object({
                     "path": _STR,
                     "status": _FILE_STATUS,
                     "old_path": _NULL_STR,
                     "binary": _BOOL,
                     "truncated": _BOOL,
                     "additions": _INT,
                     "deletions": _INT,
                     "patch": _STR,
                 }, closed=True)), "maxItems": 50},
                 "truncated": _BOOL, "reason": _REASON}, closed=True),
        risk="read", operator_only=True,
        # Reads the task's local repository by running read-only git commands and bounded untracked file reads.
        level=ActionLevel.MACHINE),
)


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "tasks.diff":
        return await answered(task_changes.read_diff(
            arguments["task_id"],
            path=arguments.get("path"),
            context_lines=arguments.get("context_lines", 3),
        ))
    return await answered(task_changes.read(arguments["task_id"], limit=arguments.get("limit", 100)))
