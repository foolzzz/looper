"""Task-level advisor and advice_check Agent Profile lifecycle, compatibility, and single writer.

Design summary:
- Legacy tasks (``tasks.advisor_profile_state IS NULL``) and projects with ``advisor`` off keep today's
  role -> built-in chain untouched.
- New tasks in projects with ``advisor`` on start in ``pending`` unless the user selected a profile at creation
  (``user``).
- The Planner initializes ``pending`` tasks through ``looper_task_advisor_init`` (``planner`` or ``off``/``declined``).
  A user write always wins and the Planner can never overwrite ``user``.
- ``UNSET_POLICY`` is the single typed decision for a plan saved while the task is still ``pending``.
  It is ``OFF``: the advisor stays off until the Planner or the user picks a profile. ``DEFAULTED`` remains
  so an import, or a row already stored as ``defaulted``, still resolves the visible default chain.
- ``advice_check`` is user-overridable per task and never initialized by the Planner; unset keeps role -> built-in.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from enum import Enum
from typing import Any

import asyncpg

from ..db import agent_spawns as db_spawns, profile_registry as db_profiles, projects as db_projects
from ..db import tasks as db_tasks
from ..db.connection import _connection, get_pool
from .agent_settings import AgentSettings, AgentType, Launch, Layer, load_agent_settings
from .model_uses import REGISTRY, Incompatibility, incompatibilities as model_use_incompatibilities
from .ops import ErrorCode, OpError
from .profile_registry import AgentProfile, RegistryError, ResolvedAgentProfile
from .project_execution import ProjectExecution, format_usd
from .runtimes import ADAPTERS, can_replace_for
from .runtimes.pricing import model_price
from .spawn import MIN_RUN_USD

REASON_MAX_CHARS = 500
_BY_ID = {use.id: use for use in REGISTRY}
ADVISOR_TASK_ROLES = (AgentType.ADVISOR, AgentType.ADVICE_CHECK)


class AdvisorProfileState(str, Enum):
    """Typed lifecycle state of a task's advisor profile (``tasks.advisor_profile_state``)."""

    PENDING = "pending"
    PLANNER = "planner"
    USER = "user"
    OFF = "off"
    DEFAULTED = "defaulted"


class AdvisorProfileCode(str, Enum):
    """Typed reason code for ``off`` or ``defaulted`` states (``tasks.advisor_profile_code``)."""

    NOT_CHOSEN = "not_chosen"
    INCOMPATIBLE = "incompatible"
    DECLINED = "declined"


class AdvisorProfileCaller(str, Enum):
    """Caller identity that determines source attribution; never supplied by untrusted HTTP parameters."""

    PLANNER = "planner"
    USER = "user"
    IMPORT = "import"


class AdvisorUnsetPolicy(str, Enum):
    """What a plan saved while the advisor profile is still pending does. ``OFF`` is active."""

    DEFAULTED = "defaulted"  # stored rows and imports: visible project -> role -> built-in chain
    OFF = "off"              # active policy: no advice until the Planner or the user picks a profile


# A plan saved while the task is still pending turns the advisor off.
UNSET_POLICY: AdvisorUnsetPolicy = AdvisorUnsetPolicy.OFF


def unset_target_state(policy: AdvisorUnsetPolicy | None = None) -> AdvisorProfileState:
    """Target state when a Planner saves a plan while the task's advisor profile is still ``pending``."""
    active = UNSET_POLICY if policy is None else policy
    return AdvisorProfileState.DEFAULTED if active is AdvisorUnsetPolicy.DEFAULTED else AdvisorProfileState.OFF


def allows_advice(state: str | AdvisorProfileState | None) -> bool:
    """Whether consults and checkpoints may run for a task in ``state`` (None = legacy task)."""
    if state is None:
        return True
    parsed = state if isinstance(state, AdvisorProfileState) else AdvisorProfileState(state)
    return parsed in (AdvisorProfileState.PLANNER, AdvisorProfileState.USER, AdvisorProfileState.DEFAULTED)


def _clean_reason(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise OpError(ErrorCode.INVALID, "reason must be a string")
    text = " ".join(raw.split())
    if len(text) > REASON_MAX_CHARS:
        raise OpError(ErrorCode.INVALID, f"reason has {len(text)} characters; at most {REASON_MAX_CHARS} are allowed")
    return text


def _parse_profile(row: Mapping[str, Any]) -> AgentProfile | None:
    try:
        return ResolvedAgentProfile.from_row(row)
    except (KeyError, TypeError, ValueError, AttributeError, RegistryError):
        try:
            return AgentProfile.from_row(row)
        except (KeyError, TypeError, ValueError, AttributeError, RegistryError):
            return None


def incompatibilities_for(
    role: AgentType,
    profile: AgentProfile | None,
    *,
    allowed_ids: frozenset[str] | None = None,
    present: frozenset[str] | None = None,
) -> tuple[str, ...]:
    """Typed incompatibility codes for ``profile`` running ``role`` (``advisor`` or ``advice_check``).

    Matches both ``model_uses.incompatibilities`` and the spawn launch checks (``NO_TOOLS``,
    ``NOT_GATEWAY_TRANSLATED``, ``serves_role``, ``can_replace_for``, ``price_blocks_cap``, non-ACP),
    plus ``not_allowed`` when ``allowed_ids`` restricts Planner selection.
    """
    if role not in ADVISOR_TASK_ROLES:
        raise ValueError(f"role must be advisor or advice_check, got {role!r}")
    if profile is None:
        return (Incompatibility.BINDING_INVALID.value,)
    use = _BY_ID[role.value]
    reasons: list[str] = [code.value for code in model_use_incompatibilities(use, profile, present=present)]
    if profile.runtime.type == "acp":
        reasons.append(Incompatibility.RUNTIME_EXCLUDES_ROLE.value)
    adapter = ADAPTERS.get(profile.runtime.type)
    if adapter is not None:
        launch = Launch(AgentSettings(profile=profile), role=role, use_id=role.value)
        if not can_replace_for(adapter, launch):
            reasons.append("runtime_cannot_replace_prompt")
    if allowed_ids is not None and profile.id not in allowed_ids:
        reasons.append("not_allowed")
    return tuple(dict.fromkeys(reasons))


def _price_view(profile: AgentProfile | None) -> dict[str, float | None]:
    if isinstance(profile, ResolvedAgentProfile):
        price = model_price(profile.resolved_model, profile.model)
        return {"input": price.input_usd_per_mtok, "output": price.output_usd_per_mtok}
    return {"input": None, "output": None}


def _profile_summary(profile: AgentProfile) -> dict[str, Any]:
    return {
        "profile_id": profile.id,
        "name": profile.name,
        "model": profile.model,
        "effort": profile.effort or None,
        "runtime": profile.runtime.name,
        "provider": profile.provider.name,
    }


def _match_profile(rows: list[dict[str, Any]], wanted: str) -> dict[str, Any] | None:
    return next((p for p in rows if p["id"] == wanted), None) or next(
        (p for p in rows if str(p["name"]).casefold() == wanted.strip().casefold()), None
    )


async def _allowed_ids_for_project(
    project_id: str | None, *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> tuple[frozenset[str] | None, bool]:
    if not project_id:
        return None, False
    listed = await db_projects.allowed_profiles(project_id, pool=pool)
    if not listed:
        return None, False
    return frozenset(row["id"] for row in listed), True


async def compatible_profiles_catalog(
    role: AgentType,
    *,
    project_id: str | None = None,
    for_planner: bool = False,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Every registered profile annotated with compatibility for ``role`` (sorted by name, id)."""
    rows = await db_profiles.list_profiles(pool=pool)
    present = await db_profiles.api_keys_set(pool=pool)
    allowed_ids, restricted = await _allowed_ids_for_project(project_id, pool=pool) if for_planner else (None, False)
    result: list[dict[str, Any]] = []
    for row in rows:
        profile = _parse_profile(row)
        reasons = incompatibilities_for(role, profile, allowed_ids=allowed_ids, present=present)
        result.append({
            "profile_id": str(row.get("id") or ""),
            "name": str(row.get("name") or ""),
            "runtime": profile.runtime.type if profile is not None else str(row.get("runtime_type") or ""),
            "model": profile.model if profile is not None else str(row.get("model") or ""),
            "effort": (profile.effort or None) if profile is not None else row.get("effort"),
            "usd_per_million_tokens": _price_view(profile),
            "compatible": not reasons,
            "reasons": list(reasons),
        })
    result.sort(key=lambda item: (item["name"], item["profile_id"]))
    return result, restricted


def check_advisor_profile_compatibility(
    role: AgentType,
    name: str,
    profile: AgentProfile | None,
    *,
    allowed_ids: frozenset[str] | None = None,
    present: frozenset[str] | None = None,
) -> None:
    """Validate ``profile`` compatibility for ``role``; raise typed ``OpError`` on failure.

    Shared by ``validate_advisor_profile`` (operator API, task writes, Planner tool) and ``config_transfer``
    project-default import so every write path enforces the exact same compatibility rules.
    """
    reasons = incompatibilities_for(role, profile, allowed_ids=allowed_ids, present=present)
    if reasons:
        code = ErrorCode.FORBIDDEN if reasons == ("not_allowed",) else ErrorCode.INVALID
        raise OpError(
            code,
            f"Agent Profile {name!r} cannot run {role.value}: {', '.join(reasons)}",
            details={"reason": "incompatible_profile", "reasons": list(reasons)},
        )


async def validate_advisor_profile(
    role: AgentType,
    wanted: str,
    *,
    project_id: str | None = None,
    for_planner: bool = False,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> tuple[dict[str, Any], AgentProfile]:
    """Resolve ``wanted`` (id or name) and validate compatibility for ``role``; raise typed ``OpError`` on failure."""
    if not isinstance(wanted, str) or not wanted.strip():
        raise OpError(ErrorCode.INVALID, "profile_id must be a non-empty profile id or name")
    rows = await db_profiles.list_profiles(pool=pool)
    match = _match_profile(rows, wanted)
    if match is None:
        names = ", ".join(str(p["name"]) for p in rows[:20])
        raise OpError(
            ErrorCode.INVALID,
            f"no Agent Profile {wanted!r}; registered: {names}",
            details={"reason": "unknown_profile", "reasons": ["unknown_profile"]},
        )
    profile = _parse_profile(match)
    present = await db_profiles.api_keys_set(pool=pool)
    allowed_ids, _ = await _allowed_ids_for_project(project_id, pool=pool) if for_planner else (None, False)
    check_advisor_profile_compatibility(
        role, str(match["name"]), profile, allowed_ids=allowed_ids, present=present,
    )
    assert profile is not None
    return match, profile


async def resolve_default_advisor(
    project: Mapping[str, Any] | None, *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Visible default chain for a new task's advisor: project default -> role layer -> built-in fable.

    Preserves typed binding/compatibility failures instead of falling through to another layer or returning
    a fallback profile ID that would launch a different model.
    """
    present = await db_profiles.api_keys_set(pool=pool)
    project_default_id = (project or {}).get("advisor_default_profile_id")
    if project_default_id:
        row = await db_profiles.get_profile(project_default_id, pool=pool)
        if row is None:
            return {
                "profile_id": None,
                "name": str(project_default_id),
                "source": "project",
                "profile": None,
                "usd_per_million_tokens": {"input": None, "output": None},
                "error": f"project default advisor Agent Profile {project_default_id!r} no longer exists",
                "reasons": ["unknown_profile"],
            }
        profile = _parse_profile(row)
        if profile is None:
            display = str(row.get("name") or project_default_id)
            return {
                "profile_id": None,
                "name": display,
                "source": "project",
                "profile": None,
                "usd_per_million_tokens": {"input": None, "output": None},
                "error": f"project default advisor Agent Profile {display!r} has an invalid binding",
                "reasons": [Incompatibility.BINDING_INVALID.value],
            }
        reasons = incompatibilities_for(AgentType.ADVISOR, profile, present=present)
        if reasons:
            return {
                "profile_id": None,
                "name": profile.name,
                "source": "project",
                "profile": _profile_summary(profile),
                "usd_per_million_tokens": _price_view(profile),
                "error": f"project default advisor Agent Profile {profile.name!r} cannot run advisor: {', '.join(reasons)}",
                "reasons": list(reasons),
            }
        return {
            "profile_id": profile.id,
            "name": profile.name,
            "source": "project",
            "profile": _profile_summary(profile),
            "usd_per_million_tokens": _price_view(profile),
            "error": None,
            "reasons": [],
        }

    settings = await load_agent_settings(AgentType.ADVISOR, static=True)
    source = "role" if settings.profile_source is Layer.ROLE else "builtin"
    if settings.error:
        return {
            "profile_id": None,
            "name": None,
            "source": source,
            "profile": None,
            "usd_per_million_tokens": {"input": None, "output": None},
            "error": settings.error,
            "reasons": [Incompatibility.BINDING_INVALID.value],
        }
    if settings.profile_error:
        resolved = isinstance(settings.profile, ResolvedAgentProfile)
        incompat = list(incompatibilities_for(AgentType.ADVISOR, settings.profile, present=present)) if resolved else []
        return {
            "profile_id": None,
            "name": settings.profile.name,
            "source": source,
            "profile": _profile_summary(settings.profile) if resolved else None,
            "usd_per_million_tokens": _price_view(settings.profile) if resolved else {"input": None, "output": None},
            "error": settings.profile_error,
            "reasons": incompat or [Incompatibility.BINDING_INVALID.value],
        }
    reasons = incompatibilities_for(AgentType.ADVISOR, settings.profile, present=present)
    if reasons:
        return {
            "profile_id": None,
            "name": settings.profile.name,
            "source": source,
            "profile": _profile_summary(settings.profile),
            "usd_per_million_tokens": _price_view(settings.profile),
            "error": f"{source} default advisor Agent Profile {settings.profile.name!r} cannot run advisor: {', '.join(reasons)}",
            "reasons": list(reasons),
        }
    return {
        "profile_id": settings.profile.id,
        "name": settings.profile.name,
        "source": source,
        "profile": _profile_summary(settings.profile),
        "usd_per_million_tokens": _price_view(settings.profile),
        "error": None,
        "reasons": [],
    }


async def prepare_task_advisor_on_create(
    project: Mapping[str, Any] | None,
    advisor_profile_id: str | None,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> tuple[str | None, str | None]:
    """Determine ``(advisor_profile_state, advisor_profile_id)`` for a newly created task.

    When project ``advisor`` is off: refuses a supplied ``advisor_profile_id`` (leaving no task row) and returns
    ``(None, None)``. When on: returns ``('user', matched_id)`` if selected, else ``('pending', None)``.
    """
    advisor_on = ProjectExecution.from_row(project).advisor_on
    wanted = advisor_profile_id.strip() if isinstance(advisor_profile_id, str) else advisor_profile_id
    if not wanted:
        return (AdvisorProfileState.PENDING.value, None) if advisor_on else (None, None)
    if not advisor_on:
        raise OpError(
            ErrorCode.INVALID,
            "advisor_profile_id: this project has the advisor turned off; enable the advisor first",
            details={"reason": "advisor_off"},
        )
    match, _ = await validate_advisor_profile(AgentType.ADVISOR, wanted, for_planner=False, pool=pool)
    return AdvisorProfileState.USER.value, str(match["id"])


async def initial_task_advisor_fields(
    project: Mapping[str, Any] | None = None,
    *,
    project_id: str | None = None,
    advisor_profile_id: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, str]:
    """Shared task-creation initializer for ``tasks.advisor_profile_state`` / ``advisor_profile_id``.

    Used by every production task-creation path (``projects.create_task_core``, ``Scheduler._create_task``,
    and ``TaskRouter._handle_task_request``) so new tasks in advisor-enabled projects never land with legacy ``NULL``.
    """
    if project is None and project_id:
        project = await db_projects.get_project(project_id, pool=pool)
    state, profile_id = await prepare_task_advisor_on_create(project, advisor_profile_id, pool=pool)
    fields: dict[str, str] = {}
    if state is not None:
        fields["advisor_profile_state"] = state
    if profile_id is not None:
        fields["advisor_profile_id"] = profile_id
    return fields


async def set_task_advisor_profile(
    task_id: str,
    *,
    caller: AdvisorProfileCaller,
    profile_id: str | None,
    reason: str = "",
    exported_state: str | None = None,
    exported_code: str | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Single writer for ``tasks.advisor_profile_*``.

    Source attribution is derived solely from ``caller``; API/UI callers always pass ``USER`` and cannot
    self-report ``planner``.
    """
    from .projects import AGENTS_EDITABLE_STATUSES, EDITABLE_STATUSES

    cleaned_reason = _clean_reason(reason)
    pool = pool or get_pool()
    async with _connection(pool) as conn:
        own = not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            task = await db_tasks.get_task(task_id, pool=conn, for_update=True)
            if task is None:
                raise OpError(ErrorCode.NOT_FOUND, f"task {task_id!r} not found")
            project = await db_projects.get_project(task["project_id"], pool=conn)
            advisor_on = ProjectExecution.from_row(project).advisor_on
            current_state = task.get("advisor_profile_state")

            if caller is AdvisorProfileCaller.PLANNER:
                if not advisor_on:
                    raise OpError(ErrorCode.FORBIDDEN, "this task's project has the advisor turned off")
                if task["status"] not in EDITABLE_STATUSES:
                    raise OpError(ErrorCode.FORBIDDEN, f"task {task_id} has ended ({task['status']})")
                if current_state == AdvisorProfileState.USER.value:
                    chosen_name = task.get("advisor_profile_id") or "a user profile"
                    if task.get("advisor_profile_id"):
                        row = await db_profiles.get_profile(task["advisor_profile_id"], pool=conn)
                        if row is not None:
                            chosen_name = str(row["name"])
                    raise OpError(
                        ErrorCode.FORBIDDEN,
                        f"the user chose {chosen_name} for this task's advisor; their choice stands over yours. "
                        "Nothing changed.",
                        details={"reason": "user_pinned"},
                    )
                if current_state != AdvisorProfileState.PENDING.value:
                    raise OpError(
                        ErrorCode.FORBIDDEN,
                        f"this task's advisor profile is already {current_state or 'legacy'} and cannot be "
                        "initialized by the Planner",
                        details={"reason": "not_pending"},
                    )
                if not cleaned_reason:
                    raise OpError(ErrorCode.INVALID, "reason is required when setting or declining the advisor profile")
                if profile_id is None:
                    await db_tasks.update_advisor_profile(
                        task_id,
                        state=AdvisorProfileState.OFF.value,
                        profile_id=None,
                        code=AdvisorProfileCode.DECLINED.value,
                        reason=cleaned_reason,
                        pool=conn,
                    )
                    return {
                        "task_id": task_id,
                        "state": AdvisorProfileState.OFF.value,
                        "code": AdvisorProfileCode.DECLINED.value,
                        "profile_id": None,
                        "name": None,
                        "source": "planner",
                        "reason": cleaned_reason,
                    }
                match, _ = await validate_advisor_profile(
                    AgentType.ADVISOR, profile_id, project_id=task["project_id"], for_planner=True, pool=conn,
                )
                from .mode_selection import ChoiceSource, check_choice

                # Use the outer pool when we own the transaction so a recorded refusal survives rollback.
                await check_choice(
                    "advisor", str(match["id"]), ChoiceSource.PLANNER, task_id=task_id, pool=pool if own else conn,
                )
                await db_tasks.update_advisor_profile(
                    task_id,
                    state=AdvisorProfileState.PLANNER.value,
                    profile_id=str(match["id"]),
                    code=None,
                    reason=cleaned_reason,
                    pool=conn,
                )
                return {
                    "task_id": task_id,
                    "state": AdvisorProfileState.PLANNER.value,
                    "code": None,
                    "profile_id": str(match["id"]),
                    "name": str(match["name"]),
                    "source": "planner",
                    "reason": cleaned_reason,
                }

            if caller is AdvisorProfileCaller.USER:
                if not advisor_on:
                    raise OpError(
                        ErrorCode.INVALID,
                        "this task's project has the advisor turned off; enable the advisor on the project first",
                        details={"reason": "advisor_off"},
                    )
                if task["status"] not in AGENTS_EDITABLE_STATUSES:
                    raise OpError(
                        ErrorCode.CONFLICT,
                        f"the task is {task['status']}: only a task that can still run, or run again after a restart, "
                        "can change its advisor profile",
                    )
                if profile_id is None:
                    if current_state is None:
                        return {
                            "task_id": task_id,
                            "state": None,
                            "code": None,
                            "profile_id": None,
                            "name": None,
                            "source": "legacy",
                            "reason": None,
                        }
                    if task["status"] in (db_tasks.READY, db_tasks.DRAFT):
                        await db_tasks.update_advisor_profile(
                            task_id, state=AdvisorProfileState.PENDING.value, profile_id=None, code=None,
                            reason=None, pool=conn,
                        )
                        return {
                            "task_id": task_id,
                            "state": AdvisorProfileState.PENDING.value,
                            "code": None,
                            "profile_id": None,
                            "name": None,
                            "source": "pending",
                            "reason": None,
                        }
                    target = unset_target_state()
                    await db_tasks.update_advisor_profile(
                        task_id, state=target.value, profile_id=None,
                        code=AdvisorProfileCode.NOT_CHOSEN.value, reason=cleaned_reason or None, pool=conn,
                    )
                    return {
                        "task_id": task_id,
                        "state": target.value,
                        "code": AdvisorProfileCode.NOT_CHOSEN.value,
                        "profile_id": None,
                        "name": None,
                        "source": target.value,
                        "reason": cleaned_reason or None,
                    }
                match, _ = await validate_advisor_profile(
                    AgentType.ADVISOR, profile_id, project_id=task["project_id"], for_planner=False, pool=conn,
                )
                await db_tasks.update_advisor_profile(
                    task_id,
                    state=AdvisorProfileState.USER.value,
                    profile_id=str(match["id"]),
                    code=None,
                    reason=cleaned_reason or None,
                    pool=conn,
                )
                return {
                    "task_id": task_id,
                    "state": AdvisorProfileState.USER.value,
                    "code": None,
                    "profile_id": str(match["id"]),
                    "name": str(match["name"]),
                    "source": "user",
                    "reason": cleaned_reason or None,
                }

            # AdvisorProfileCaller.IMPORT: preserve exported state only when valid and compatible;
            # never fabricate "planner" unless the export literally carried "planner" and the profile is compatible.
            if exported_state is None:
                if profile_id is not None:
                    raise OpError(ErrorCode.INVALID, "legacy NULL advisor state cannot carry a profile_id")
                await db_tasks.update_advisor_profile(
                    task_id, state=None, profile_id=None, code=None, reason=None, pool=conn,
                )
                return {"task_id": task_id, "state": None, "code": None, "profile_id": None, "name": None,
                        "source": "legacy", "reason": None}
            try:
                target_state = AdvisorProfileState(exported_state)
            except ValueError:
                raise OpError(ErrorCode.INVALID, f"unknown advisor_profile_state {exported_state!r}") from None
            if target_state in (AdvisorProfileState.PLANNER, AdvisorProfileState.USER):
                if not profile_id:
                    raise OpError(ErrorCode.INVALID, f"advisor_profile_state {target_state.value!r} requires profile_id")
                match, _ = await validate_advisor_profile(
                    AgentType.ADVISOR, profile_id, project_id=task["project_id"], for_planner=False, pool=conn,
                )
                await db_tasks.update_advisor_profile(
                    task_id, state=target_state.value, profile_id=str(match["id"]), code=None,
                    reason=cleaned_reason or None, pool=conn,
                )
                return {
                    "task_id": task_id, "state": target_state.value, "code": None,
                    "profile_id": str(match["id"]), "name": str(match["name"]),
                    "source": target_state.value, "reason": cleaned_reason or None,
                }
            if profile_id is not None:
                raise OpError(ErrorCode.INVALID, f"advisor_profile_state {target_state.value!r} cannot carry profile_id")
            code_val: str | None = None
            if exported_code is not None:
                try:
                    code_val = AdvisorProfileCode(exported_code).value
                except ValueError:
                    raise OpError(ErrorCode.INVALID, f"unknown advisor_profile_code {exported_code!r}") from None
            await db_tasks.update_advisor_profile(
                task_id, state=target_state.value, profile_id=None, code=code_val,
                reason=cleaned_reason or None, pool=conn,
            )
            return {
                "task_id": task_id, "state": target_state.value, "code": code_val,
                "profile_id": None, "name": None, "source": target_state.value, "reason": cleaned_reason or None,
            }


async def set_task_advice_check_profile(
    task_id: str,
    *,
    profile_id: str | None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Set or clear a task's user-chosen ``advice_check`` profile override (Planner never calls this)."""
    from .projects import AGENTS_EDITABLE_STATUSES

    pool = pool or get_pool()
    async with _connection(pool) as conn:
        own = not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            task = await db_tasks.get_task(task_id, pool=conn, for_update=True)
            if task is None:
                raise OpError(ErrorCode.NOT_FOUND, f"task {task_id!r} not found")
            project = await db_projects.get_project(task["project_id"], pool=conn)
            if not ProjectExecution.from_row(project).advisor_on:
                raise OpError(
                    ErrorCode.INVALID,
                    "this task's project has the advisor turned off; enable the advisor on the project first",
                    details={"reason": "advisor_off"},
                )
            if task["status"] not in AGENTS_EDITABLE_STATUSES:
                raise OpError(
                    ErrorCode.CONFLICT,
                    f"the task is {task['status']}: only a task that can still run, or run again after a restart, "
                    "can change its advice_check profile",
                )
            if profile_id is None:
                await db_tasks.update_advice_check_profile(task_id, None, pool=conn)
                return {"task_id": task_id, "role": "advice_check", "profile_id": None, "name": None,
                        "source": "default"}
            match, _ = await validate_advisor_profile(
                AgentType.ADVICE_CHECK, profile_id, project_id=task["project_id"], for_planner=False, pool=conn,
            )
            await db_tasks.update_advice_check_profile(task_id, str(match["id"]), pool=conn)
            return {"task_id": task_id, "role": "advice_check", "profile_id": str(match["id"]),
                    "name": str(match["name"]), "source": "user"}


async def finalize_unset_advisor_profile(
    task_id: str,
    *,
    last_rejected: tuple[str, tuple[str, ...]] | None = None,
    policy: AdvisorUnsetPolicy | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Transition a task still in ``pending`` when the Planner saves its plan without choosing a profile.

    Returns the written state summary, or None when the task was no longer ``pending``.
    """
    pool = pool or get_pool()
    async with _connection(pool) as conn:
        own = not conn.is_in_transaction()
        async with conn.transaction() if own else nullcontext():
            task = await db_tasks.get_task(task_id, pool=conn, for_update=True)
            if task is None or task.get("advisor_profile_state") != AdvisorProfileState.PENDING.value:
                return None
            target = unset_target_state(policy)
            if last_rejected is not None:
                wanted, reasons = last_rejected
                code = AdvisorProfileCode.INCOMPATIBLE.value
                reason = f"{wanted}: {', '.join(reasons)}"[:REASON_MAX_CHARS]
            else:
                code = AdvisorProfileCode.NOT_CHOSEN.value
                reason = "Planner saved the plan without choosing an advisor profile"
            await db_tasks.update_advisor_profile(
                task_id, state=target.value, profile_id=None, code=code, reason=reason, pool=conn,
            )
            return {"task_id": task_id, "state": target.value, "code": code, "reason": reason}


async def snapshot_profiles_for_consult(
    task_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> tuple[str | None, str | None]:
    """Snapshot ``(advisor_profile_id, judge_profile_id)`` when a consult opens.

    - Legacy tasks (``advisor_profile_state IS NULL``) return ``advisor_profile_id = None`` so ``_ask`` keeps
      reading the role -> built-in chain per round without altering pre-upgrade tasks.
    - ``planner`` / ``user`` return the task's stored ``advisor_profile_id``.
    - ``defaulted`` resolves the visible default chain (project -> role -> built-in) and snapshots it for the consult.
    - ``pending`` / ``off`` refuse to open a consult.
    - ``advice_check`` returns ``tasks.advice_check_profile_id`` when overridden, else ``None`` (legacy role/built-in).
    """
    pool = pool or get_pool()
    task = await db_tasks.get_task(task_id, pool=pool)
    if task is None:
        return None, None
    state = task.get("advisor_profile_state")
    if state is None:
        advisor_id = None
    elif state in (AdvisorProfileState.PLANNER.value, AdvisorProfileState.USER.value):
        advisor_id = task.get("advisor_profile_id")
    elif state == AdvisorProfileState.DEFAULTED.value:
        project = await db_projects.get_project(task["project_id"], pool=pool) if task.get("project_id") else None
        default = await resolve_default_advisor(project, pool=pool)
        if default.get("error") or not default.get("profile_id"):
            raise OpError(
                ErrorCode.CONFLICT,
                default.get("error") or f"default advisor profile ({default.get('source')}) is unavailable",
                details={
                    "reason": "advisor_default_unavailable",
                    "source": default.get("source"),
                    "reasons": list(default.get("reasons") or ()),
                },
            )
        advisor_id = default["profile_id"]
    else:
        raise OpError(
            ErrorCode.CONFLICT,
            f"cannot open advisor consult while task advisor profile state is {state}",
            details={"reason": f"advisor_{state}"},
        )
    judge_id = task.get("advice_check_profile_id")
    return advisor_id, judge_id


async def snapshot_consult_choice_sources(
    task_id: str, *, pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> tuple[str | None, str | None]:
    """Choice source attribution for ``open_consult``: ``(advisor_source, judge_source)``.

    Returns ``(None, None)`` for pre-upgrade legacy ``NULL`` tasks without a judge override so
    ``agent_spawns.brief`` stays byte-identical on legacy runs.
    """
    pool = pool or get_pool()
    task = await db_tasks.get_task(task_id, pool=pool)
    if task is None:
        return None, None
    state = task.get("advisor_profile_state")
    if state == AdvisorProfileState.PLANNER.value:
        advisor_source: str | None = "planner"
    elif state == AdvisorProfileState.USER.value:
        advisor_source = "user"
    elif state == AdvisorProfileState.DEFAULTED.value:
        advisor_source = "operator"
    else:
        advisor_source = None
    judge_source = "user" if task.get("advice_check_profile_id") else None
    return advisor_source, judge_source


async def _resolve_task_advice_check(
    task: Mapping[str, Any],
    *,
    present: frozenset[str],
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Resolve a task's effective ``advice_check`` profile without silently falling back on a broken user override."""
    override_id = task.get("advice_check_profile_id")
    if override_id:
        row = await db_profiles.get_profile(override_id, pool=pool)
        if row is None:
            return {
                "override_profile_id": override_id,
                "profile_id": None,
                "name": str(override_id),
                "profile": None,
                "source": "user",
                "usd_per_million_tokens": {"input": None, "output": None},
                "error": f"advice_check Agent Profile {override_id!r} no longer exists",
                "reasons": ["unknown_profile"],
            }
        parsed = _parse_profile(row)
        if parsed is None:
            display = str(row.get("name") or override_id)
            return {
                "override_profile_id": override_id,
                "profile_id": None,
                "name": display,
                "profile": None,
                "source": "user",
                "usd_per_million_tokens": {"input": None, "output": None},
                "error": f"advice_check Agent Profile {display!r} has an invalid binding",
                "reasons": [Incompatibility.BINDING_INVALID.value],
            }
        incompat = list(incompatibilities_for(AgentType.ADVICE_CHECK, parsed, present=present))
        return {
            "override_profile_id": override_id,
            "profile_id": parsed.id,
            "name": parsed.name,
            "profile": _profile_summary(parsed),
            "source": "user",
            "usd_per_million_tokens": _price_view(parsed),
            "error": (
                f"advice_check Agent Profile {parsed.name!r} cannot run advice_check: {', '.join(incompat)}"
                if incompat else None
            ),
            "reasons": incompat,
        }

    settings = await load_agent_settings(AgentType.ADVICE_CHECK, static=True)
    source = "role" if settings.profile_source is Layer.ROLE else "builtin"
    if settings.error:
        return {
            "override_profile_id": None,
            "profile_id": None,
            "name": None,
            "profile": None,
            "source": source,
            "usd_per_million_tokens": {"input": None, "output": None},
            "error": settings.error,
            "reasons": [Incompatibility.BINDING_INVALID.value],
        }
    if settings.profile_error:
        resolved = isinstance(settings.profile, ResolvedAgentProfile)
        incompat = (
            list(incompatibilities_for(AgentType.ADVICE_CHECK, settings.profile, present=present))
            if resolved else []
        )
        return {
            "override_profile_id": None,
            "profile_id": settings.profile.id if resolved else None,
            "name": settings.profile.name,
            "profile": _profile_summary(settings.profile) if resolved else None,
            "source": source,
            "usd_per_million_tokens": _price_view(settings.profile) if resolved else {"input": None, "output": None},
            "error": settings.profile_error,
            "reasons": incompat or [Incompatibility.BINDING_INVALID.value],
        }
    incompat = list(incompatibilities_for(AgentType.ADVICE_CHECK, settings.profile, present=present))
    return {
        "override_profile_id": None,
        "profile_id": settings.profile.id,
        "name": settings.profile.name,
        "profile": _profile_summary(settings.profile),
        "source": source,
        "usd_per_million_tokens": _price_view(settings.profile),
        "error": (
            f"{source} advice_check Agent Profile {settings.profile.name!r} cannot run advice_check: "
            f"{', '.join(incompat)}"
            if incompat else None
        ),
        "reasons": incompat,
    }


async def planner_advisor_init_read(
    task: Mapping[str, Any],
    project: Mapping[str, Any] | None,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Read payload for ``looper_task_advisor_init`` (design section 5.3)."""
    execution = ProjectExecution.from_row(project)
    limits = execution.advisor_limits
    catalog, restricted = await compatible_profiles_catalog(
        AgentType.ADVISOR, project_id=task.get("project_id"), for_planner=True, pool=pool,
    )
    compatible = [
        {
            "profile_id": item["profile_id"],
            "name": item["name"],
            "runtime": item["runtime"],
            "model": item["model"],
            "effort": item["effort"],
            "usd_per_million_tokens": item["usd_per_million_tokens"],
        }
        for item in catalog if item["compatible"]
    ]
    task_consults, _, task_spent = await db_spawns.usage(task["id"], None, pool=pool)
    task_budget_left = (
        None if limits.budget_usd is None else max(0.0, round(limits.budget_usd - task_spent, 4))
    )
    task_consults_left = (
        None if limits.consults_per_task is None else max(0, limits.consults_per_task - task_consults)
    )
    # Judge profile that will run for this task (user task override if set, else role -> built-in sonnet).
    present = await db_profiles.api_keys_set(pool=pool)
    judge = await _resolve_task_advice_check(task, present=present, pool=pool)
    judge_label = judge["name"] or "the configured judge"
    suggested = await resolve_default_advisor(project, pool=pool)
    return {
        "profiles": compatible,
        "restricted": restricted,
        "empty_reason": None if compatible else "none_compatible",
        "limits": {
            "consult_budget_usd": limits.consult_budget_usd,
            "task_budget_usd_left": task_budget_left,
            "task_budget_unlimited": limits.budget_usd is None,
            "consults_per_task_left": task_consults_left,
            "consults_per_task_unlimited": limits.consults_per_task is None,
            "consults_per_step": limits.consults_per_step,
            "consults_per_step_unlimited": limits.consults_per_step is None,
            "min_run_usd": MIN_RUN_USD,
        },
        "judge": {
            "profile_id": judge["profile_id"],
            "name": judge["name"],
            "source": judge["source"],
            "usd_per_million_tokens": judge["usd_per_million_tokens"],
            **({"error": judge["error"], "reasons": judge["reasons"]} if judge.get("error") else {}),
            "note": (
                f"The judge ({judge_label}) deducts from the same per-consult budget "
                f"(${format_usd(limits.consult_budget_usd)}) first; the advisor round starts only if at least "
                f"${format_usd(MIN_RUN_USD)} remains."
            ),
        },
        "suggested": {
            "profile_id": suggested["profile_id"],
            "name": suggested["name"],
            "source": suggested["source"],
            **({"error": suggested["error"], "reasons": suggested["reasons"]} if suggested.get("error") else {}),
            "note": (
                "Suggestion only. It is not used unless you choose it with looper_task_advisor_init. "
                "Saving the plan without a choice turns the advisor off for this task."
            ),
        },
        "note": (
            "Choose only from profiles listed above (profile_id plus required reason). "
            "If the requirement or user names a compatible profile here, choose it; otherwise pick one whose price "
            "fits the per-consult budget after the judge round. "
            "A price of null means Looper does not know it, not that it is free. "
            "If profiles is empty (none_compatible), call with profile_id null and a reason; do not invent an id. "
            "Saving the plan without choosing a profile turns the advisor off for this task."
        ),
    }


async def task_advisor_view(
    task: Mapping[str, Any],
    project: Mapping[str, Any] | None,
    *,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Task Agents UI and API view for a task's advisor and advice_check configuration."""
    state = task.get("advisor_profile_state")
    code = task.get("advisor_profile_code")
    reason = task.get("advisor_profile_reason")
    stored_id = task.get("advisor_profile_id")
    default = await resolve_default_advisor(project, pool=pool)
    present = await db_profiles.api_keys_set(pool=pool)

    effective_profile: dict[str, Any] | None = None
    effective_error: str | None = None
    effective_reasons: list[str] = []
    source: str | None = None
    if state is None:
        # Pre-upgrade legacy task: role -> built-in fable (never project default).
        settings = await load_agent_settings(AgentType.ADVISOR, static=True)
        source = "role" if settings.profile_source is Layer.ROLE else "builtin"
        if settings.error:
            effective_profile = None
            effective_error = settings.error
            effective_reasons = [Incompatibility.BINDING_INVALID.value]
        elif settings.profile_error:
            resolved = isinstance(settings.profile, ResolvedAgentProfile)
            effective_profile = _profile_summary(settings.profile) if resolved else None
            effective_error = settings.profile_error
            effective_reasons = (
                list(incompatibilities_for(AgentType.ADVISOR, settings.profile, present=present)) if resolved else []
            ) or [Incompatibility.BINDING_INVALID.value]
        else:
            effective_profile = _profile_summary(settings.profile)
            incompat = list(incompatibilities_for(AgentType.ADVISOR, settings.profile, present=present))
            if incompat:
                effective_error = f"{source} advisor Agent Profile {settings.profile.name!r} cannot run advisor: {', '.join(incompat)}"
                effective_reasons = incompat
    elif state in (AdvisorProfileState.PLANNER.value, AdvisorProfileState.USER.value):
        source = state
        if stored_id:
            row = await db_profiles.get_profile(stored_id, pool=pool)
            if row is None:
                effective_error = f"advisor Agent Profile {stored_id!r} no longer exists"
                effective_reasons = ["unknown_profile"]
            else:
                parsed = _parse_profile(row)
                if parsed is None:
                    effective_error = f"advisor Agent Profile {row.get('name') or stored_id!r} has an invalid binding"
                    effective_reasons = [Incompatibility.BINDING_INVALID.value]
                else:
                    effective_profile = _profile_summary(parsed)
                    incompat = list(incompatibilities_for(AgentType.ADVISOR, parsed, present=present))
                    if incompat:
                        effective_error = f"advisor Agent Profile {parsed.name!r} cannot run advisor: {', '.join(incompat)}"
                        effective_reasons = incompat
    elif state == AdvisorProfileState.DEFAULTED.value:
        effective_profile = default["profile"]
        source = default["source"]
        effective_error = default["error"]
        effective_reasons = list(default["reasons"])
    else:
        effective_profile = None
        source = state  # "pending" or "off"

    advisor_catalog, _ = await compatible_profiles_catalog(AgentType.ADVISOR, for_planner=False, pool=pool)
    judge_catalog, _ = await compatible_profiles_catalog(AgentType.ADVICE_CHECK, for_planner=False, pool=pool)

    judge = await _resolve_task_advice_check(task, present=present, pool=pool)

    return {
        "state": state,
        "code": code,
        "reason": reason,
        "legacy": state is None,
        "profile": effective_profile,
        "source": source,
        "error": effective_error,
        "reasons": effective_reasons,
        "default_profile": default["profile"],
        "default_source": default["source"],
        "default_error": default["error"],
        "default_reasons": list(default["reasons"]),
        "compatible_profiles": [
            {"profile_id": item["profile_id"], "name": item["name"],
             "compatible": item["compatible"], "reasons": item["reasons"]}
            for item in advisor_catalog
        ],
        "advice_check": {
            "override_profile_id": judge["override_profile_id"],
            "profile": judge["profile"],
            "source": judge["source"],
            "error": judge["error"],
            "reasons": list(judge["reasons"]),
            "compatible_profiles": [
                {"profile_id": item["profile_id"], "name": item["name"],
                 "compatible": item["compatible"], "reasons": item["reasons"]}
                for item in judge_catalog
            ],
        },
    }


def off_summary_line(code: str | None, reason: str | None) -> str:
    """Typed task summary line when a task's advisor is ``off`` (never mislabels skipped checkpoints as failed)."""
    label = {
        AdvisorProfileCode.NOT_CHOSEN.value: "规划者未选定顾问模型 (not_chosen)",
        AdvisorProfileCode.INCOMPATIBLE.value: "规划者所选顾问模型不兼容 (incompatible)",
        AdvisorProfileCode.DECLINED.value: "规划者停用了本任务的顾问 (declined)",
    }.get(code or "", code or "off")
    detail = f"：{reason}" if reason else ""
    return f"本任务未启用顾问：{label}{detail}"
