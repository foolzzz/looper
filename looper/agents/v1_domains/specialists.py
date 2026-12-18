"""Operator `/api/v1/specialists/*` endpoints for Global & Project Resident Specialists and module memory."""

from __future__ import annotations

import asyncio
from typing import Any

from ...db import (
    live_workers as db_live_workers,
    managers as db_managers,
    projects as db_projects,
    specialists as db_specialists,
)
from .. import specialist_memory_distill as distill_mod
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..live_workers import _normalize_owned_path
from ..ops import ErrorCode, OpError

_ID = {"type": "string", "minLength": 1, "maxLength": 96}
_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}

_SECTIONS_SCHEMA = _object(
    {
        "architecture_map": _STR,
        "build_test_commands": _STR,
        "known_pitfalls": _STR,
        "recent_decisions": _STR,
    },
    [],
    closed=True,
)

_SPECIALIST_FIELDS: dict[str, Any] = {
    "id": _STR,
    "scope": {"type": "string", "enum": ["global", "project"]},
    "project_id": _NULL_STR,
    "parent_specialist_id": _NULL_STR,
    "slug": _STR,
    "display_name": _STR,
    "role_kind": {"type": "string", "enum": ["work", "review"]},
    "role_key": _STR,
    "charter": _STR,
    "owned_paths": _array(_STR),
    "profile_id": _NULL_STR,
    "worktree_mode": {"type": "string", "enum": ["shared", "worktree"]},
    "max_concurrency": _INT,
    "direct_chat_enabled": _BOOL,
    "memory_distill_mode": {"type": "string", "enum": ["off", "draft", "auto"]},
    "promoted_from_dispatch_id": _NULL_STR,
    "archived_at": _NULL_STR,
    "created_at": _NULL_STR,
    "updated_at": _NULL_STR,
}

_SPECIALIST = _object(_SPECIALIST_FIELDS, list(_SPECIALIST_FIELDS))

_SPECIALIST_SUMMARY = _object(
    {
        **_SPECIALIST_FIELDS,
        "memory_version": _NULL_INT,
        "memory_updated_at": _NULL_STR,
        "has_pending_draft": _BOOL,
        "active_dispatch_count": _INT,
        "active_direct_chat_dispatch_id": _NULL_STR,
        "active_direct_chat_session_id": _NULL_STR,
    },
    list(_SPECIALIST_FIELDS),
)

_MEMORY = _object(
    {
        "specialist_id": _STR,
        "version": _INT,
        "sections": _OBJ,
        "rendered_markdown": _STR,
        "content_sha256": _STR,
        "last_distilled_dispatch_id": _NULL_STR,
        "last_distilled_at": _NULL_STR,
        "updated_by": {"type": "string", "enum": ["system", "operator", "distiller"]},
        "updated_at": _NULL_STR,
    },
    ["specialist_id", "version", "sections", "rendered_markdown", "content_sha256", "updated_by"],
)

_REVISION = _object(
    {
        "id": _INT,
        "specialist_id": _STR,
        "version": _INT,
        "base_version": _INT,
        "state": {"type": "string", "enum": ["draft", "applied", "rejected", "superseded"]},
        "source_dispatch_id": _NULL_STR,
        "source_task_id": _NULL_STR,
        "sections": _OBJ,
        "diff_summary": _STR,
        "record_id": _NULL_INT,
        "created_at": _NULL_STR,
    },
    ["id", "specialist_id", "version", "base_version", "state", "sections", "diff_summary"],
)

_COMMIT_RES = _object(
    {
        "revision_id": _INT,
        "specialist_id": _STR,
        "version": _INT,
        "base_version": _INT,
        "active_version": _INT,
        "state": _STR,
        "applied": _BOOL,
        "cas_conflict": _BOOL,
        "demoted_to_draft": _BOOL,
        "content_sha256": _STR,
        "memory": {"oneOf": [_MEMORY, {"type": "null"}]},
    },
    ["revision_id", "specialist_id", "version", "base_version", "active_version", "state", "applied"],
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "specialists.list",
        "POST",
        "/api/v1/specialists/list",
        "List Global and Project Resident Specialists.",
        "List Global and Project Resident Specialists. Supports filtering by scope, project_id, archive status, and manager project scope.",
        _object(
            {
                "scope": {"type": "string", "enum": ["global", "project", "all"]},
                "project_id": _ID,
                "status": {"type": "string", "enum": ["active", "archived", "all"]},
                "role_kind": {"type": "string", "enum": ["work", "review"]},
                "manager_id": _ID,
            },
            [],
            closed=True,
        ),
        _object({"specialists": _array(_SPECIALIST_SUMMARY)}, ["specialists"]),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "specialists.get",
        "POST",
        "/api/v1/specialists/get",
        "Read one resident specialist, its active module memory, and recent revisions.",
        "Read one resident specialist, its active module memory, and recent revisions. Also lists active dispatches.",
        _object(
            {
                "specialist_id": _ID,
                "revisions_limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            ["specialist_id"],
            closed=True,
        ),
        _object(
            {
                "specialist": _SPECIALIST,
                "memory": {"oneOf": [_MEMORY, {"type": "null"}]},
                "revisions": _array(_REVISION),
                "active_dispatches": _array(_OBJ),
                "active_direct_chat_dispatch_id": _NULL_STR,
                "active_direct_chat_session_id": _NULL_STR,
            },
            ["specialist", "memory", "revisions", "active_dispatches"],
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "specialists.create",
        "POST",
        "/api/v1/specialists/create",
        "Create a Global or Project Resident Specialist.",
        "Create a Global or Project Resident Specialist. Enforces scope/project_id mutual exclusion and slug uniqueness.",
        _object(
            {
                "scope": {"type": "string", "enum": ["global", "project"]},
                "project_id": _ID,
                "parent_specialist_id": _ID,
                "slug": {"type": "string", "minLength": 1, "maxLength": 64},
                "display_name": {"type": "string", "minLength": 1, "maxLength": 80},
                "role_kind": {"type": "string", "enum": ["work", "review"]},
                "role_key": {"type": "string", "minLength": 1, "maxLength": 64},
                "charter": {"type": "string", "maxLength": 8000},
                "owned_paths": _array(_STR),
                "profile_id": _ID,
                "worktree_mode": {"type": "string", "enum": ["shared", "worktree"]},
                "max_concurrency": {"type": "integer", "minimum": 1, "maximum": 8},
                "direct_chat_enabled": _BOOL,
                "memory_distill_mode": {"type": "string", "enum": ["off", "draft", "auto"]},
            },
            ["scope", "slug", "display_name"],
            closed=True,
        ),
        _object({"specialist": _SPECIALIST}, ["specialist"]),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "specialists.update",
        "POST",
        "/api/v1/specialists/update",
        "Update a resident specialist's charter, paths, concurrency, or memory mode.",
        "Update a resident specialist's charter, paths, concurrency, or memory mode. Does not modify frozen in-flight dispatches.",
        _object(
            {
                "specialist_id": _ID,
                "slug": {"type": "string", "minLength": 1, "maxLength": 64},
                "display_name": {"type": "string", "minLength": 1, "maxLength": 80},
                "role_kind": {"type": "string", "enum": ["work", "review"]},
                "role_key": {"type": "string", "minLength": 1, "maxLength": 64},
                "charter": {"type": "string", "maxLength": 8000},
                "owned_paths": _array(_STR),
                "profile_id": _NULL_STR,
                "worktree_mode": {"type": "string", "enum": ["shared", "worktree"]},
                "max_concurrency": {"type": "integer", "minimum": 1, "maximum": 8},
                "direct_chat_enabled": _BOOL,
                "memory_distill_mode": {"type": "string", "enum": ["off", "draft", "auto"]},
                "parent_specialist_id": _NULL_STR,
            },
            ["specialist_id"],
            closed=True,
        ),
        _object({"specialist": _SPECIALIST}, ["specialist"]),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "specialists.archive",
        "POST",
        "/api/v1/specialists/archive",
        "Archive or restore a resident specialist.",
        "Archive or restore a resident specialist. Archived specialists keep history and cannot accept new dispatches.",
        _object(
            {
                "specialist_id": _ID,
                "restore": _BOOL,
            },
            ["specialist_id"],
            closed=True,
        ),
        _object({"specialist": _SPECIALIST}, ["specialist"]),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "specialists.promote_from_dispatch",
        "POST",
        "/api/v1/specialists/promote_from_dispatch",
        "Promote an ephemeral live worker dispatch into a resident specialist.",
        "Promote an ephemeral live worker dispatch into a resident specialist. Optionally enqueues initial module memory distillation.",
        _object(
            {
                "dispatch_id": _ID,
                "scope": {"type": "string", "enum": ["global", "project"]},
                "project_id": _ID,
                "slug": {"type": "string", "minLength": 1, "maxLength": 64},
                "display_name": {"type": "string", "minLength": 1, "maxLength": 80},
                "charter": {"type": "string", "maxLength": 8000},
                "owned_paths": _array(_STR),
                "worktree_mode": {"type": "string", "enum": ["shared", "worktree"]},
                "max_concurrency": {"type": "integer", "minimum": 1, "maximum": 8},
                "direct_chat_enabled": _BOOL,
                "memory_distill_mode": {"type": "string", "enum": ["off", "draft", "auto"]},
                "trigger_distill": _BOOL,
            },
            ["dispatch_id"],
            closed=True,
        ),
        _object({"specialist": _SPECIALIST, "distill_enqueued": _BOOL}, ["specialist", "distill_enqueued"]),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "specialists.memory.update",
        "POST",
        "/api/v1/specialists/memory/update",
        "Manually edit a resident specialist's 4-section module memory.",
        "Manually edit a resident specialist's 4-section module memory. Commits atomically under the specialist advisory lock.",
        _object(
            {
                "specialist_id": _ID,
                "sections": _SECTIONS_SCHEMA,
                "diff_summary": {"type": "string", "maxLength": 500},
            },
            ["specialist_id", "sections"],
            closed=True,
        ),
        _COMMIT_RES,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "specialists.memory.approve_draft",
        "POST",
        "/api/v1/specialists/memory/approve_draft",
        "Approve a draft module memory revision with CAS version checking.",
        "Approve a draft module memory revision with CAS version checking. Pass force=true to override a stale base_version conflict.",
        _object(
            {
                "specialist_id": _ID,
                "version": {"type": "integer", "minimum": 1},
                "force": _BOOL,
            },
            ["specialist_id", "version"],
            closed=True,
        ),
        _COMMIT_RES,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "specialists.memory.rollback",
        "POST",
        "/api/v1/specialists/memory/rollback",
        "Roll back a resident specialist's active memory to a previous revision.",
        "Roll back a resident specialist's active memory to a previous revision. Allocates a new monotonic applied version.",
        _object(
            {
                "specialist_id": _ID,
                "target_version": {"type": "integer", "minimum": 1},
            },
            ["specialist_id", "target_version"],
            closed=True,
        ),
        _COMMIT_RES,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "specialists.direct_chat.close",
        "POST",
        "/api/v1/specialists/direct_chat/close",
        "Explicitly close a direct-chat specialist dispatch and clean its worktree.",
        "Explicitly close a direct-chat specialist dispatch and clean its worktree. Returns 409 Conflict with dirty/unmerged files unless force=true.",
        _object(
            {
                "dispatch_id": _ID,
                "force": _BOOL,
            },
            ["dispatch_id"],
            closed=True,
        ),
        _object(
            {"dispatch_id": _STR, "state": _STR, "worktree_removed": _BOOL},
            ["dispatch_id", "state", "worktree_removed"],
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


def _validate_slug(raw: str) -> str:
    cleaned = raw.strip().lower()
    if db_specialists.SLUG_RE.fullmatch(cleaned) is None:
        raise OpError(
            ErrorCode.INVALID,
            f"invalid specialist slug {raw!r}: must match ^[a-z0-9][a-z0-9._-]{{0,63}}$",
            field="slug",
        )
    return cleaned


def _validate_paths(raw: Any) -> list[str]:
    if not raw:
        return []
    return [_normalize_owned_path(p) for p in raw if str(p).strip()]


def _live_workers(server: Any) -> Any:
    pool = getattr(server, "_live_workers", None) or getattr(server, "live_workers", None)
    if pool is None:
        raise OpError(ErrorCode.UNAVAILABLE, "live worker pool is not running")
    return pool


async def _allowed_projects_for_manager(manager_id: str | None) -> list[str] | None:
    if not manager_id:
        return None
    row = await db_managers.get_manager(manager_id)
    if row is None:
        raise OpError(ErrorCode.NOT_FOUND, f"no Manager {manager_id!r}")
    if row.get("task_scope") == "projects":
        return list(row.get("scope_project_ids") or ())
    return None


def _commit_payload(res: distill_mod.CommitResult, memory: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "revision_id": res.revision_id,
        "specialist_id": res.specialist_id,
        "version": res.version,
        "base_version": res.base_version,
        "active_version": res.active_version,
        "state": res.state,
        "applied": res.applied,
        "cas_conflict": res.cas_conflict,
        "demoted_to_draft": res.demoted_to_draft,
        "content_sha256": res.content_sha256,
        "memory": memory,
    }


async def run(server: Any, operation: Operation, arguments: dict[str, Any], principal: Any, headers: Any) -> dict[str, Any]:
    del principal, headers
    op = operation.operation_id

    if op == "specialists.list":
        allowed = await _allowed_projects_for_manager(arguments.get("manager_id"))
        scope = arguments.get("scope")
        rows = await db_specialists.list_specialists(
            scope=None if scope in (None, "all") else str(scope),
            project_id=arguments.get("project_id"),
            status=str(arguments.get("status") or "active"),
            role_kind=arguments.get("role_kind"),
            allowed_project_ids=allowed,
        )
        return {"specialists": rows}

    if op == "specialists.get":
        sid = str(arguments["specialist_id"])
        spec = await db_specialists.get_specialist(sid)
        if spec is None:
            raise OpError(ErrorCode.NOT_FOUND, f"resident specialist {sid!r} not found")
        memory = await db_specialists.get_memory(sid)
        revisions = await db_specialists.list_memory_revisions(sid, limit=int(arguments.get("revisions_limit") or 20))
        dispatches = await db_live_workers.list_dispatches(
            specialist_id=sid,
            states=("starting", "working", "idle", "stopping"),
        )
        from ..live_workers import serialize_worker

        serialized_dispatches = [serialize_worker(d) for d in dispatches]
        active_dc = next(
            (d for d in reversed(serialized_dispatches) if d.get("dispatch_kind") == "direct_chat" and d.get("state") in ("starting", "working", "idle")),
            None,
        )
        dc_id = str(active_dc["dispatch_id"]) if active_dc is not None else None
        return {
            "specialist": spec,
            "memory": memory,
            "revisions": revisions,
            "active_dispatches": serialized_dispatches,
            "active_direct_chat_dispatch_id": dc_id,
            "active_direct_chat_session_id": f"worker-chat:{dc_id}" if dc_id else None,
        }

    if op == "specialists.create":
        scope = str(arguments["scope"])
        project_id = arguments.get("project_id")
        if scope == "global" and project_id is not None:
            raise OpError(ErrorCode.INVALID, "global specialist cannot specify project_id", field="project_id")
        if scope == "project":
            if not project_id:
                raise OpError(ErrorCode.INVALID, "project specialist requires project_id", field="project_id")
            if await db_projects.get_project(str(project_id)) is None:
                raise OpError(ErrorCode.NOT_FOUND, f"project {project_id!r} not found")
        slug = _validate_slug(str(arguments["slug"]))
        display_name = str(arguments["display_name"]).strip()
        if not display_name:
            raise OpError(ErrorCode.INVALID, "display_name must be non-empty", field="display_name")
        owned_paths = _validate_paths(arguments.get("owned_paths"))
        try:
            created = await db_specialists.create_specialist(
                scope=scope,
                project_id=str(project_id) if project_id else None,
                parent_specialist_id=arguments.get("parent_specialist_id"),
                slug=slug,
                display_name=display_name,
                role_kind=str(arguments.get("role_kind") or "work"),
                role_key=str(arguments.get("role_key") or "worker").strip() or "worker",
                charter=str(arguments.get("charter") or ""),
                owned_paths=owned_paths,
                profile_id=arguments.get("profile_id"),
                worktree_mode=str(arguments.get("worktree_mode") or "worktree"),
                max_concurrency=int(arguments.get("max_concurrency") or 2),
                direct_chat_enabled=bool(arguments.get("direct_chat_enabled", True)),
                memory_distill_mode=str(arguments.get("memory_distill_mode") or "auto"),
            )
        except db_specialists.SpecialistConflictError as exc:
            raise OpError(ErrorCode.CONFLICT, str(exc)) from None
        return {"specialist": created}

    if op == "specialists.update":
        sid = str(arguments["specialist_id"])
        existing = await db_specialists.get_specialist(sid)
        if existing is None:
            raise OpError(ErrorCode.NOT_FOUND, f"resident specialist {sid!r} not found")
        fields: dict[str, Any] = {}
        for key in (
            "role_kind",
            "role_key",
            "charter",
            "profile_id",
            "worktree_mode",
            "max_concurrency",
            "direct_chat_enabled",
            "memory_distill_mode",
            "parent_specialist_id",
        ):
            if key in arguments:
                fields[key] = arguments[key]
        if "slug" in arguments:
            fields["slug"] = _validate_slug(str(arguments["slug"]))
        if "display_name" in arguments:
            name = str(arguments["display_name"]).strip()
            if not name:
                raise OpError(ErrorCode.INVALID, "display_name must be non-empty", field="display_name")
            fields["display_name"] = name
        if "owned_paths" in arguments:
            fields["owned_paths"] = _validate_paths(arguments["owned_paths"])
        try:
            updated = await db_specialists.update_specialist(sid, fields)
        except db_specialists.SpecialistConflictError as exc:
            raise OpError(ErrorCode.CONFLICT, str(exc)) from None
        assert updated is not None
        return {"specialist": updated}

    if op == "specialists.archive":
        sid = str(arguments["specialist_id"])
        try:
            updated = await db_specialists.archive_specialist(sid, restore=bool(arguments.get("restore", False)))
        except db_specialists.SpecialistConflictError as exc:
            raise OpError(ErrorCode.CONFLICT, str(exc)) from None
        if updated is None:
            raise OpError(ErrorCode.NOT_FOUND, f"resident specialist {sid!r} not found")
        return {"specialist": updated}

    if op == "specialists.promote_from_dispatch":
        did = str(arguments["dispatch_id"])
        dispatch = await db_live_workers.get_dispatch(did)
        if dispatch is None:
            raise OpError(ErrorCode.NOT_FOUND, f"live worker dispatch {did!r} not found")
        inferred_project = arguments.get("project_id") or dispatch.get("project_id")
        if inferred_project is None and dispatch.get("task_id"):
            from ...db import tasks as db_tasks

            task = await db_tasks.get_task(str(dispatch["task_id"]))
            if task is not None:
                inferred_project = task.get("project_id")
        scope = str(arguments.get("scope") or ("project" if inferred_project else "global"))
        if scope == "project":
            if not inferred_project:
                raise OpError(ErrorCode.INVALID, "promoting to scope='project' requires project_id", field="project_id")
            if await db_projects.get_project(str(inferred_project)) is None:
                raise OpError(ErrorCode.NOT_FOUND, f"project {inferred_project!r} not found")
            eff_project: str | None = str(inferred_project)
        else:
            eff_project = None

        raw_slug = arguments.get("slug") or db_specialists.derive_slug(
            str(dispatch.get("seat_key") or dispatch.get("title") or did)
        )
        slug = _validate_slug(str(raw_slug))
        display_name = str(
            arguments.get("display_name") or dispatch.get("title") or dispatch.get("seat_key") or slug
        ).strip()[:80]
        charter = str(
            arguments["charter"] if "charter" in arguments else (dispatch.get("role_charter") or "")
        )
        owned_paths = (
            _validate_paths(arguments["owned_paths"])
            if "owned_paths" in arguments
            else list(dispatch.get("owned_paths") or ())
        )
        mode = str(arguments.get("memory_distill_mode") or "auto")
        try:
            specialist = await db_specialists.create_specialist(
                scope=scope,
                project_id=eff_project,
                slug=slug,
                display_name=display_name,
                role_kind=str(dispatch.get("role_kind") or "work"),
                role_key=str(dispatch.get("role_key") or "worker"),
                charter=charter,
                owned_paths=owned_paths,
                profile_id=dispatch.get("profile_id"),
                worktree_mode=str(arguments.get("worktree_mode") or dispatch.get("worktree_mode") or "worktree"),
                max_concurrency=int(arguments.get("max_concurrency") or 2),
                direct_chat_enabled=bool(arguments.get("direct_chat_enabled", True)),
                memory_distill_mode=mode,
                promoted_from_dispatch_id=did,
            )
        except db_specialists.SpecialistConflictError as exc:
            raise OpError(ErrorCode.CONFLICT, str(exc)) from None

        if not dispatch.get("specialist_id"):
            await db_live_workers.update_dispatch(did, {"specialist_id": specialist["id"]})

        distill_enqueued = False
        if bool(arguments.get("trigger_distill", True)) and mode != "off":
            pool = getattr(server, "_live_workers", None) or getattr(server, "live_workers", None)
            distill_svc = getattr(pool, "memory_distill", None) if pool is not None else None
            if distill_svc is not None:
                from ..live_workers import _git_diff_stat

                work_dir = str(dispatch.get("work_dir") or "")
                diff_stat = await asyncio.to_thread(_git_diff_stat, work_dir) if work_dir else ""
                job = distill_mod.DistillJob(
                    specialist_id=specialist["id"],
                    mode=mode,
                    base_version=0,
                    display_name=specialist["display_name"],
                    dispatch_id=f"promote:{did}",
                    input_payload=distill_mod.DistillInput(
                        specialist_id=specialist["id"],
                        previous_sections={},
                        display_name=specialist["display_name"],
                        spec=str(dispatch.get("spec") or ""),
                        last_summary=str(dispatch.get("last_summary") or ""),
                        files_modified=list(dispatch.get("files_modified") or ()),
                        diff_stat=diff_stat,
                        work_dir=work_dir or None,
                        source_dispatch_id=did,
                        source_task_id=str(dispatch["task_id"]) if dispatch.get("task_id") else None,
                        project_id=eff_project,
                    ),
                )
                distill_enqueued = bool(distill_svc.enqueue(job))

        return {"specialist": specialist, "distill_enqueued": distill_enqueued}

    if op == "specialists.memory.update":
        sid = str(arguments["specialist_id"])
        spec = await db_specialists.get_specialist(sid)
        if spec is None:
            raise OpError(ErrorCode.NOT_FOUND, f"resident specialist {sid!r} not found")
        current = await db_specialists.get_memory(sid)
        merged = {**(current["sections"] if current else {}), **dict(arguments["sections"])}
        base_ver = int(current["version"]) if current else 0
        res = await distill_mod.commit_distilled_memory(
            sid,
            merged,
            base_version=base_ver,
            mode="auto",
            diff_summary=str(arguments.get("diff_summary") or "Manual operator update"),
            display_name=str(spec["display_name"]),
            updated_by="operator",
        )
        if res.cas_conflict and not res.applied:
            # Retry once against the latest version for operator manual edits.
            latest = await db_specialists.get_memory(sid)
            res = await distill_mod.commit_distilled_memory(
                sid,
                merged,
                base_version=int(latest["version"]) if latest else 0,
                mode="auto",
                diff_summary=str(arguments.get("diff_summary") or "Manual operator update"),
                display_name=str(spec["display_name"]),
                updated_by="operator",
            )
        memory = await db_specialists.get_memory(sid)
        return _commit_payload(res, memory)

    if op == "specialists.memory.approve_draft":
        sid = str(arguments["specialist_id"])
        spec = await db_specialists.get_specialist(sid)
        if spec is None:
            raise OpError(ErrorCode.NOT_FOUND, f"resident specialist {sid!r} not found")
        try:
            res = await distill_mod.approve_draft_revision(
                sid,
                int(arguments["version"]),
                force=bool(arguments.get("force", False)),
                display_name=str(spec["display_name"]),
            )
        except distill_mod.MemoryRevisionNotFoundError as exc:
            raise OpError(ErrorCode.NOT_FOUND, str(exc)) from None
        except distill_mod.MemoryRevisionStateError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        except distill_mod.MemoryVersionConflictError as exc:
            raise OpError(
                ErrorCode.CONFLICT,
                str(exc),
                details={"current_version": exc.active_version},
            ) from None
        memory = await db_specialists.get_memory(sid)
        return _commit_payload(res, memory)

    if op == "specialists.memory.rollback":
        sid = str(arguments["specialist_id"])
        spec = await db_specialists.get_specialist(sid)
        if spec is None:
            raise OpError(ErrorCode.NOT_FOUND, f"resident specialist {sid!r} not found")
        try:
            res = await distill_mod.rollback_memory(
                sid,
                int(arguments["target_version"]),
                display_name=str(spec["display_name"]),
            )
        except distill_mod.MemoryRevisionNotFoundError as exc:
            raise OpError(ErrorCode.NOT_FOUND, str(exc)) from None
        memory = await db_specialists.get_memory(sid)
        return _commit_payload(res, memory)

    if op == "specialists.direct_chat.close":
        pool = _live_workers(server)
        return await pool.close_direct_chat_dispatch(
            str(arguments["dispatch_id"]),
            force=bool(arguments.get("force", False)),
        )

    raise OpError(ErrorCode.INVALID, f"unknown specialists operation {op!r}")
