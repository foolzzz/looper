"""Operator-only task Git status/commit/push and PR/CI inspection operations."""

import logging

from ...db import digital_employee_autonomy as db_autonomy
from .. import entity_watch_poller, task_git_pr
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _BOOL, _INT, _NULL_STR, _STR
from ..ops.config import answered

logger = logging.getLogger(__name__)

_NULL_INT = {"type": ["integer", "null"]}

_GIT_FILE = _object({
    "path": _STR,
    "status": {**_STR, "enum": ["added", "modified", "deleted", "renamed", "copied",
                                "type_changed", "conflicted", "untracked", "unknown"]},
    "staged": _BOOL,
}, closed=True)

_GIT_COMMIT = _object({
    "sha": _STR,
    "subject": _STR,
    "author": _STR,
    "at": _STR,
}, closed=True)

_PR_INFO = _object({
    "number": _INT,
    "url": _STR,
    "title": _STR,
    "state": _STR,
    "merge_state_status": _NULL_STR,
    "head_ref": _STR,
    "base_ref": _STR,
}, closed=True)

_PR_CHECK = _object({
    "name": _STR,
    "state": _STR,
    "bucket": {**_STR, "enum": ["pass", "fail", "pending", "skipping", "cancel", "unknown"]},
    "link": _NULL_STR,
    "description": _STR,
    "log_snippet": _NULL_STR,
}, closed=True)

_PR_REVIEW_COMMENT = _object({
    "id": _STR,
    "author": _STR,
    "body": _STR,
    "path": _NULL_STR,
    "line": _NULL_INT,
    "state": _NULL_STR,
    "url": _NULL_STR,
    "created_at": _NULL_STR,
    "resolved": _BOOL,
}, closed=True)

RESULTS = {}
OPERATIONS = (
    Operation(
        "tasks.git_status",
        "POST",
        "/api/v1/tasks/git_status",
        "Read git branch, ahead/behind, changed files and recent commits for a task.",
        "Read git branch, ahead/behind, changed files and recent commits for a task. Uses the task's resolved "
        "repository boundary without preparing or reopening a workspace.",
        _object({"task_id": {**_STR, "minLength": 1}}, ["task_id"], closed=True),
        _object({
            "task_id": _STR,
            "kind": {**_STR, "enum": ["ok", "unavailable"]},
            "branch": _NULL_STR,
            "base_branch": _NULL_STR,
            "ahead": _INT,
            "behind": _INT,
            "files": {**_array(_GIT_FILE), "maxItems": 200},
            "commits": {**_array(_GIT_COMMIT), "maxItems": 10},
            "reason": _NULL_STR,
        }, closed=True),
        risk="read",
        operator_only=True,
        # Reads the task's local git repository with read-only git commands via git_safe.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "tasks.git_commit_push",
        "POST",
        "/api/v1/tasks/git_commit_push",
        "Stage explicit paths, commit, and optionally push a task's branch.",
        "Stage explicit paths, commit, and optionally push a task's branch. Refuses empty or wildcard paths, "
        "secret or lock files, path traversal, detached HEAD, force pushes, and direct pushes to main or master.",
        _object({
            "task_id": {**_STR, "minLength": 1},
            "paths": {**_array({**_STR, "minLength": 1}), "minItems": 1, "maxItems": 200},
            "message": {**_STR, "minLength": 1, "maxLength": 4000},
            "push": {**_BOOL, "default": False},
        }, ["task_id", "paths", "message"], closed=True),
        _object({
            "ok": _BOOL,
            "commit_sha": _NULL_STR,
            "branch": _NULL_STR,
            "pushed": _BOOL,
            "error": _NULL_STR,
        }, closed=True),
        risk="write",
        operator_only=True,
        # Writes commits to the task's local git repository and optionally pushes to its remote.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "tasks.pr_status",
        "POST",
        "/api/v1/tasks/pr_status",
        "Read pull request status, CI checks and review comments for a task.",
        "Read pull request status, CI checks and review comments for a task. Runs bounded read-only gh commands "
        "in the task repository and captures bounded failure log snippets for failing checks.",
        _object({"task_id": {**_STR, "minLength": 1}}, ["task_id"], closed=True),
        _object({
            "task_id": _STR,
            "kind": {**_STR, "enum": ["ok", "no_pr", "gh_unavailable", "unavailable"]},
            "pr": {"oneOf": [_PR_INFO, {"type": "null"}]},
            "checks": {**_array(_PR_CHECK), "maxItems": 100},
            "review_comments": {**_array(_PR_REVIEW_COMMENT), "maxItems": 50},
            "reason": _NULL_STR,
        }, closed=True),
        risk="read",
        operator_only=True,
        # Queries GitHub PR metadata, CI checks and review comments via the local gh CLI.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "tasks.pr_create",
        "POST",
        "/api/v1/tasks/pr_create",
        "Push a task's feature branch and create a pull request via gh.",
        "Push a task's feature branch and create a pull request via gh. Refuses detached HEAD, main or master "
        "branches, and force pushes.",
        _object({
            "task_id": {**_STR, "minLength": 1},
            "title": {**_STR, "minLength": 1, "maxLength": 256},
            "body": {**_STR, "maxLength": 65536, "default": ""},
            "draft": {**_BOOL, "default": False},
            "push_first": {**_BOOL, "default": True},
            "watch": {**_BOOL, "default": True},
        }, ["task_id", "title"], closed=True),
        _object({
            "ok": _BOOL,
            "url": _NULL_STR,
            "number": _NULL_INT,
            "error": _NULL_STR,
        }, closed=True),
        risk="write",
        operator_only=True,
        # Pushes the task's branch and opens a pull request via the local gh CLI.
        level=ActionLevel.MACHINE,
    ),
)


async def _best_effort_enroll_pr_watch(task_id: str, pr_url: str) -> None:
    parsed = entity_watch_poller.parse_github_pr_ref(pr_url)
    if parsed is None:
        return
    repo, number = parsed
    entity_ref = f"{repo}#{number}"
    try:
        await db_autonomy.upsert_watch(
            manager_id="manager",
            entity_kind="github_pr",
            entity_ref=entity_ref,
            metadata={"task_id": task_id, "pr_url": pr_url},
        )
    except Exception:
        logger.debug(
            "tasks.pr_create: best-effort EntityWatch enroll failed for %s (%s)",
            task_id,
            entity_ref,
            exc_info=True,
        )


async def run(server, operation, arguments, principal, headers):
    op_id = operation.operation_id
    if op_id == "tasks.git_status":
        return await answered(task_git_pr.read_git_status(arguments["task_id"]))
    if op_id == "tasks.git_commit_push":
        return await answered(task_git_pr.commit_and_push(
            arguments["task_id"],
            paths=arguments["paths"],
            message=arguments["message"],
            push=arguments.get("push", False),
        ))
    if op_id == "tasks.pr_status":
        return await answered(task_git_pr.read_pr_status(arguments["task_id"]))
    if op_id == "tasks.pr_create":
        result = await answered(task_git_pr.create_pr(
            arguments["task_id"],
            title=arguments["title"],
            body=arguments.get("body", ""),
            draft=arguments.get("draft", False),
            push_first=arguments.get("push_first", True),
        ))
        if arguments.get("watch", True) and isinstance(result, dict) and result.get("ok") and result.get("url"):
            await _best_effort_enroll_pr_watch(arguments["task_id"], str(result["url"]))
        return result
    raise ValueError(f"unknown operation: {op_id}")
