"""Operator-only Multi-Repo Workspace Groups v1 API (``/api/v1/workspace_groups/*``)."""

from __future__ import annotations

import re

from ...db import projects as db_projects, tasks as db_tasks
from .. import multirepo
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {**_STR, "minLength": 1}
_SLUG_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9._-]+")

COMPANION_REPO_INPUT = _object(
    {
        "alias": {**_STR, "minLength": 1, "maxLength": 32},
        "path": _NON_EMPTY,
        "default_branch": {**_STR, "maxLength": 128},
        "role": {**_STR, "maxLength": multirepo.MAX_ROLE_CHARS},
    },
    ["alias", "path"],
    closed=True,
)

COMPANION_REPO_VIEW = _object(
    {
        "alias": _STR,
        "path": _STR,
        "default_branch": _STR,
        "role": _STR,
    },
    closed=True,
)

WORKSPACE_GROUP_VIEW = _object(
    {
        "project_id": _STR,
        "primary_work_dir": _NULL_STR,
        "companion_repos": _array(COMPANION_REPO_VIEW),
        "worktree_base": _NULL_STR,
    },
    closed=True,
)

PROVISIONED_WORKTREE_VIEW = _object(
    {
        "alias": _STR,
        "repo_path": _STR,
        "worktree_path": _STR,
        "branch": _STR,
        "default_branch": _STR,
        "role": _STR,
        "created_branch": _BOOL,
    },
    closed=True,
)

PROVISION_RESULT_VIEW = _object(
    {
        "ok": _BOOL,
        "project_id": _STR,
        "task_slug": _STR,
        "branch": _STR,
        "worktree_base": _STR,
        "worktrees": _array(PROVISIONED_WORKTREE_VIEW),
        "failed_alias": _NULL_STR,
        "error": _NULL_STR,
        "rolled_back": _array(_STR),
        "rollback_errors": _array(_STR),
    },
    closed=True,
)

REPO_FILE_STATUS_VIEW = _object(
    {
        "path": _STR,
        "status": {
            **_STR,
            "enum": [
                "added",
                "modified",
                "deleted",
                "renamed",
                "copied",
                "type_changed",
                "conflicted",
                "untracked",
                "unknown",
            ],
        },
        "staged": _BOOL,
    },
    closed=True,
)

REPO_STATUS_VIEW = _object(
    {
        "alias": _STR,
        "role": _STR,
        "is_primary": _BOOL,
        "repo_path": _STR,
        "active_path": _STR,
        "worktree_path": _NULL_STR,
        "worktree_active": _BOOL,
        "ok": _BOOL,
        "error": _NULL_STR,
        "branch": _NULL_STR,
        "default_branch": _STR,
        "staged_count": _INT,
        "unstaged_count": _INT,
        "untracked_count": _INT,
        "dirty_count": _INT,
        "clean": _BOOL,
        "ahead": _INT,
        "behind": _INT,
        "diff_summary": _STR,
        "files": _array(REPO_FILE_STATUS_VIEW),
    },
    closed=True,
)

AGGREGATE_STATUS_VIEW = _object(
    {
        "project_id": _STR,
        "task_slug": _NULL_STR,
        "worktree_base": _NULL_STR,
        "branch_aligned": _BOOL,
        "dirty_repos": _INT,
        "total_repos": _INT,
        "provisioned_count": _INT,
        "repos": _array(REPO_STATUS_VIEW),
    },
    closed=True,
)

CLEANUP_REPO_RESULT_VIEW = _object(
    {
        "alias": _STR,
        "worktree_path": _STR,
        "status": {**_STR, "enum": ["removed", "not_found", "refused_dirty", "error"]},
        "dirty_count": _INT,
        "branch_deleted": _BOOL,
        "error": _NULL_STR,
    },
    closed=True,
)

CLEANUP_RESULT_VIEW = _object(
    {
        "ok": _BOOL,
        "project_id": _STR,
        "task_slug": _STR,
        "worktree_base": _STR,
        "force": _BOOL,
        "results": _array(CLEANUP_REPO_RESULT_VIEW),
    },
    closed=True,
)

SCHEMAS = {
    "WorkspaceGroupCompanionInput": COMPANION_REPO_INPUT,
    "WorkspaceGroupCompanion": COMPANION_REPO_VIEW,
    "WorkspaceGroup": WORKSPACE_GROUP_VIEW,
    "WorkspaceGroupProvisionedWorktree": PROVISIONED_WORKTREE_VIEW,
    "WorkspaceGroupProvisionResult": PROVISION_RESULT_VIEW,
    "WorkspaceGroupRepoStatus": REPO_STATUS_VIEW,
    "WorkspaceGroupAggregateStatus": AGGREGATE_STATUS_VIEW,
    "WorkspaceGroupCleanupRepoResult": CLEANUP_REPO_RESULT_VIEW,
    "WorkspaceGroupCleanupResult": CLEANUP_RESULT_VIEW,
}
RESULTS: dict[str, dict] = {}


def _op(action: str, summary: str, request: dict, result: dict, *, risk: str, level: ActionLevel) -> Operation:
    return Operation(
        "workspace_groups." + action,
        "POST",
        "/api/v1/workspace_groups/" + action,
        summary,
        summary,
        request,
        result,
        risk=risk,
        operator_only=True,
        level=level,
    )


OPERATIONS = (
    _op(
        "get",
        "Get a project's multi-repo workspace group configuration; operator only.",
        _object({"project_id": _STR, "task_id": _STR}, [], closed=True),
        WORKSPACE_GROUP_VIEW,
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    _op(
        "set",
        "Validate and save a project's companion repositories; operator only.",
        _object(
            {
                "project_id": _NON_EMPTY,
                "companion_repos": {
                    **_array(COMPANION_REPO_INPUT),
                    "maxItems": multirepo.MAX_COMPANION_REPOS,
                },
                "worktree_base": _NULL_STR,
            },
            ["project_id", "companion_repos"],
            closed=True,
        ),
        WORKSPACE_GROUP_VIEW,
        risk="write",
        level=ActionLevel.MACHINE,
    ),
    _op(
        "provision_task_worktrees",
        "Atomically provision aligned git worktrees across a project's workspace group; operator only.",
        _object(
            {
                "project_id": _STR,
                "task_id": _STR,
                "task_slug": _STR,
                "branch": _NULL_STR,
                "worktree_base": _NULL_STR,
                "include_primary": {**_BOOL, "default": True},
            },
            [],
            closed=True,
        ),
        PROVISION_RESULT_VIEW,
        risk="write",
        level=ActionLevel.MACHINE,
    ),
    _op(
        "aggregate_status",
        "Gather cross-repo branch, dirty counts, ahead/behind, and diff summary; operator only.",
        _object(
            {
                "project_id": _STR,
                "task_id": _STR,
                "task_slug": _NULL_STR,
                "worktree_base": _NULL_STR,
            },
            [],
            closed=True,
        ),
        AGGREGATE_STATUS_VIEW,
        risk="read",
        level=ActionLevel.INSIDE,
    ),
    _op(
        "cleanup_task_worktrees",
        "Safely remove provisioned task worktrees across a workspace group; operator only.",
        _object(
            {
                "project_id": _STR,
                "task_id": _STR,
                "task_slug": _STR,
                "force": {**_BOOL, "default": False},
                "delete_branch": {**_BOOL, "default": False},
                "branch": _NULL_STR,
                "worktree_base": _NULL_STR,
                "include_primary": {**_BOOL, "default": True},
            },
            [],
            closed=True,
        ),
        CLEANUP_RESULT_VIEW,
        risk="write",
        level=ActionLevel.MACHINE,
    ),
)


def _derive_slug_from_task_id(task_id: str) -> str:
    cleaned = _SLUG_SANITIZE_RE.sub("-", task_id.strip()).strip("-.")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"task-{cleaned}" if cleaned else "task"
    return cleaned[:64]


async def _resolve_project_and_slug(
    arguments: dict,
    *,
    require_slug: bool = False,
) -> tuple[dict, str | None]:
    project_id = str(arguments.get("project_id") or "").strip()
    task_id = str(arguments.get("task_id") or "").strip()
    raw_slug = arguments.get("task_slug")
    slug = str(raw_slug).strip() if isinstance(raw_slug, str) and raw_slug.strip() else None

    task = None
    if task_id:
        task = await db_tasks.get_task(task_id)
        if task is None:
            raise PublicOpError(ErrorCode.NOT_FOUND, "task not found")
        if not project_id:
            project_id = str(task.get("project_id") or "").strip()
        if not slug:
            slug = _derive_slug_from_task_id(task_id)

    if not project_id:
        raise PublicOpError(ErrorCode.INVALID, "project_id or task_id is required")

    project = await db_projects.get_project(project_id)
    if project is None:
        raise PublicOpError(ErrorCode.NOT_FOUND, "project not found")

    if require_slug and not slug:
        raise PublicOpError(ErrorCode.INVALID, "task_slug or task_id is required")

    return project, slug


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.rsplit(".", 1)[1]
    runtime_root = getattr(server, "_runtime_root", None) if server is not None else None
    try:
        if action == "get":
            project, _ = await _resolve_project_and_slug(arguments)
            return await multirepo.get_workspace_group(
                project["id"],
                project_work_dir=project.get("work_dir"),
            )

        if action == "set":
            project_id = str(arguments["project_id"]).strip()
            project = await db_projects.get_project(project_id)
            if project is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, "project not found")
            return await multirepo.set_workspace_group(
                project["id"],
                arguments["companion_repos"],
                worktree_base=arguments.get("worktree_base"),
                project_work_dir=project.get("work_dir"),
            )

        if action == "provision_task_worktrees":
            project, slug = await _resolve_project_and_slug(arguments, require_slug=True)
            assert slug is not None
            return await multirepo.provision_task_worktrees(
                project["id"],
                task_slug=slug,
                branch=arguments.get("branch"),
                worktree_base=arguments.get("worktree_base"),
                include_primary=bool(arguments.get("include_primary", True)),
                project_work_dir=project.get("work_dir"),
                runtime_root=runtime_root,
            )

        if action == "aggregate_status":
            project, slug = await _resolve_project_and_slug(arguments)
            return await multirepo.aggregate_status(
                project["id"],
                task_slug=slug,
                worktree_base=arguments.get("worktree_base"),
                project_work_dir=project.get("work_dir"),
                runtime_root=runtime_root,
            )

        if action == "cleanup_task_worktrees":
            project, slug = await _resolve_project_and_slug(arguments, require_slug=True)
            assert slug is not None
            return await multirepo.cleanup_task_worktrees(
                project["id"],
                task_slug=slug,
                force=bool(arguments.get("force", False)),
                delete_branch=bool(arguments.get("delete_branch", False)),
                branch=arguments.get("branch"),
                worktree_base=arguments.get("worktree_base"),
                include_primary=bool(arguments.get("include_primary", True)),
                project_work_dir=project.get("work_dir"),
                runtime_root=runtime_root,
            )

        raise ValueError(f"unknown operation: {operation.operation_id}")
    except PublicOpError:
        raise
    except multirepo.MultiRepoError as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
