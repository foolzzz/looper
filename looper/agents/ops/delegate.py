"""Front-desk delegation tool (``looper_delegate``) for handing work to active peer Digital Employees.

Mounted dynamically on the default Manager (``manager``) only when at least one
enabled, non-archived peer Digital Employee exists, keeping static
``MANAGER_TOOLS`` and default-off baselines untouched.

Enforces four invariants:
1. Only the default Manager (``manager``) in an operator's direct turn may delegate
   (single-hop ``hop_depth=0``; delegated turns can never re-delegate).
2. Persists a typed ``handoff`` collaboration record in ``employee_collab_requests``
   via ``employee_collab.send_collab_request`` (monotonic capability intersection).
3. Publishes an asynchronous ``USER_MESSAGE`` envelope to the target Digital Employee
   preserving the originating channel/thread context so downstream tasks anchor
   gates and completion notices back to the operator's conversation.
4. Appends a compact 1-line receipt block to ``turn.blocks`` rendered as a
   collapsible capsule in the dashboard chat stream.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from ...db import managers as db_managers
from ...db import system_settings as db_system_settings
from .. import employee_collab
from ..employee_collab import CallerTier, CollabError, CollabKind
from ..managers_api import DEFAULT_MANAGER_ID, list_archived_manager_ids
from ..message import MessageEnvelope, MessageType, channel_address, manager_address
from . import Audience, Call, ErrorCode, OpError, RestrictedTool, Risk

logger = logging.getLogger(__name__)

TOOL_NAME = "looper_delegate"
SETTING_KEY = "manager.delegation.enabled"
REFUSAL = "delegation to peer Bots is only available in the operator's own direct chat or dashboard"

DELEGATION_CONTRACT = """\
## Peer Bot delegation (looper_delegate)
You are the built-in Secretary Bot (秘书), the user-facing coordinator. Each user message lists active peer Bots (Coordinators) under "Domain leaders" (their id, name, scope and specialty).
- Quick read-only questions, status checks, memory or simple replies: answer directly without delegating.
- Domain-scoped work that clearly belongs to an active peer Bot: delegate in one turn with
  `looper_delegate(to_manager_id, subject, brief)` instead of interrogating the user about which Project to pick.
  Pass all user requirements, links, constraints and context in `brief`. The target Bot autonomously
  inspects running tasks or creates and starts tasks across its Projects and dynamically manages Workers.
- Do not repeat the 1-line delegation receipt block that Looper appends after your reply.
- If the target Bot is unavailable or no peer owns the domain, handle the request directly or create
  and start the task on an unambiguous existing project in one turn.
"""


async def list_enabled_domain_leaders(*, pool: Any = None) -> list[dict[str, Any]]:
    """Enabled, non-deleted, non-archived peer Digital Employees (``id != 'manager'``). Fails open to ``[]``."""
    try:
        rows = await db_managers.list_managers(pool=pool)
        archived_ids = await list_archived_manager_ids(pool=pool)
    except Exception:
        logger.debug("could not list peer Digital Employees for delegation", exc_info=True)
        return []
    leaders: list[dict[str, Any]] = []
    for row in rows:
        mid = str(row.get("id") or "")
        if not mid or mid == DEFAULT_MANAGER_ID:
            continue
        if not row.get("enabled") or mid in archived_ids:
            continue
        leaders.append(dict(row))
    return leaders


async def has_enabled_domain_leaders(*, pool: Any = None) -> bool:
    return bool(await list_enabled_domain_leaders(pool=pool))


def _setting_truthy(raw: Any) -> bool:
    if raw is True:
        return True
    if not isinstance(raw, str):
        return False
    text = raw.strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text.startswith("{"):
        import json

        try:
            parsed = json.loads(raw)
        except ValueError:
            return False
        return isinstance(parsed, Mapping) and parsed.get("enabled") is True
    return False


async def enabled(*, pool: Any = None) -> bool:
    """Whether ``looper_delegate`` is active on the default Manager (opt-in setting + enabled peer employees)."""
    try:
        stored = await db_system_settings.get_settings((SETTING_KEY,), pool=pool)
    except Exception:
        logger.debug("could not read %s setting; delegation stays off", SETTING_KEY, exc_info=True)
        return False
    if not _setting_truthy(stored.get(SETTING_KEY)):
        return False
    return await has_enabled_domain_leaders(pool=pool)


def format_domain_leaders_section(leaders: Sequence[Mapping[str, Any]]) -> list[str]:
    """Render compact ``Domain leaders:`` lines injected into the default Manager's turn context."""
    if not leaders:
        return []
    lines = ["Domain leaders (use looper_delegate for work in their domain):"]
    for row in leaders:
        mid = str(row.get("id") or "")
        name = str(row.get("name") or mid)
        hint = str(row.get("routing_hint") or row.get("description") or "").strip()
        scope = str(row.get("task_scope") or "own")
        aliases = [f"#{a}" for a in (row.get("routing_aliases") or ()) if isinstance(a, str) and a.strip()]
        meta_parts = [f"scope={scope}"]
        if aliases:
            meta_parts.append("aliases=" + ",".join(aliases[:4]))
        meta = ", ".join(meta_parts)
        summary = f" — {hint[:160]}" if hint else ""
        lines.append(f"  - {mid} ({name}; {meta}){summary}")
    lines.append("")
    return lines


def _format_handoff_message(
    *,
    subject: str,
    brief: str,
    project_hint: str,
    auto_start: bool,
    collab_id: str,
) -> str:
    lines = [
        f"[DELEGATED HANDOFF #{collab_id}]",
        f"Subject: {subject}",
    ]
    if project_hint:
        lines.append(f"Project hint: {project_hint}")
    lines.append(f"Auto-start new tasks: {'yes' if auto_start else 'no'}")
    lines.extend([
        "",
        brief,
        "",
        "Instructions for this delegated intake turn:",
        "- Inspect active tasks if relevant; if an existing active task matches, steer it with looper_task_instruct.",
        "- Otherwise select the matching existing project(s) from your Projects list and call looper_task_create"
        + (" with start=True" if auto_start else "")
        + " directly without asking the operator to pick a project.",
        "- Ask a follow-up question ONLY when requirements are genuinely ambiguous, a new project/directory is needed, "
        "or the action has destructive/external side effects.",
    ])
    return "\n".join(lines)


def _capabilities_of(row: Mapping[str, Any]) -> tuple[str, ...]:
    tools = str(row.get("tools") or "tasks")
    if tools == "all":
        return ("tasks", "projects", "schedules", "settings", "delegate")
    return ("tasks", "projects", "schedules")


async def _run(call: Call) -> dict[str, Any]:
    from .service import operator_call

    if call.manager_id != DEFAULT_MANAGER_ID:
        raise OpError(
            ErrorCode.FORBIDDEN,
            "only the front-desk Manager may delegate work to peer Digital Employees (single-hop limit)",
        )
    turn = call.turn
    envelope = turn.envelope
    if envelope is not None and isinstance(envelope.metadata, Mapping) and envelope.metadata.get("delegated_handoff"):
        raise OpError(
            ErrorCode.FORBIDDEN,
            "cannot re-delegate inside an already delegated handoff turn (hop_depth limit = 1)",
        )
    if turn.autonomous or turn.group or not await operator_call(turn):
        raise OpError(ErrorCode.FORBIDDEN, REFUSAL)

    to_manager_id = str(call.arguments.get("to_manager_id") or "").strip()
    subject = " ".join(str(call.arguments.get("subject") or "").split())
    brief = str(call.arguments.get("brief") or "").strip()
    project_hint = " ".join(str(call.arguments.get("project_hint") or "").split())
    auto_start = bool(call.arguments.get("auto_start", True))
    req_task_id = str(call.arguments.get("task_id") or "").strip() or None
    raw_session_mode = call.arguments.get("session_mode")
    if raw_session_mode is not None and raw_session_mode not in ("new_task", "existing_task", "home"):
        raise OpError(ErrorCode.INVALID, "session_mode must be 'new_task', 'existing_task', or 'home'")

    if not subject or len(subject) > 160:
        raise OpError(ErrorCode.INVALID, "subject must be 1 to 160 characters")
    if not brief or len(brief) > 8000:
        raise OpError(ErrorCode.INVALID, "brief must be 1 to 8000 characters")

    # 3-way deterministic session routing resolution:
    # Path 1: existing_task (task_id provided or session_mode == "existing_task")
    # Path 2: new_task (pre-creates employee task + routes directly to task:web:<new_task_id>)
    # Path 3: home (routes to target's main session without creating a task)
    from ...db import live_workers as db_live_workers, projects as db_projects, tasks as db_tasks
    from .. import live_workers as live_workers_mod
    from ..session_routing import task_key

    routed_task_id: str | None = None
    routed_session_key = "main"
    existing_task_row: dict[str, Any] | None = None

    if req_task_id or raw_session_mode == "existing_task":
        if not req_task_id:
            raise OpError(ErrorCode.INVALID, "task_id is required when session_mode is 'existing_task'")
        existing_task_row = await db_tasks.get_task(req_task_id)
        if existing_task_row is None:
            raise OpError(ErrorCode.NOT_FOUND, f"task {req_task_id!r} not found")
        task_owner = str(existing_task_row.get("manager_id") or "").strip()
        if not to_manager_id:
            to_manager_id = task_owner
        elif task_owner and task_owner != to_manager_id:
            raise OpError(
                ErrorCode.CONFLICT,
                f"task {req_task_id!r} belongs to Digital Employee {task_owner!r}, not {to_manager_id!r}",
            )
        routed_task_id = req_task_id
        routed_session_key = str(existing_task_row.get("coordinator_session_key") or task_key(req_task_id).text)

    if not to_manager_id or to_manager_id == DEFAULT_MANAGER_ID:
        raise OpError(ErrorCode.INVALID, "to_manager_id must name an active peer Digital Employee (not 'manager')")

    target_row = await db_managers.get_manager(to_manager_id)
    if target_row is None:
        raise OpError(ErrorCode.NOT_FOUND, f"Digital Employee {to_manager_id!r} not found")
    archived_ids = await list_archived_manager_ids()
    if not target_row.get("enabled") or to_manager_id in archived_ids:
        raise OpError(
            ErrorCode.CONFLICT,
            f"Digital Employee {target_row.get('name') or to_manager_id!r} ({to_manager_id}) is disabled or archived",
        )

    bus = getattr(call.platform, "bus", None)
    if bus is None:
        raise OpError(ErrorCode.UNAVAILABLE, "message bus is unavailable; cannot dispatch delegation right now")
    fleet = getattr(call.platform, "managers", None)
    if fleet is not None and hasattr(fleet, "get") and fleet.get(to_manager_id) is None:
        raise OpError(
            ErrorCode.UNAVAILABLE,
            f"Digital Employee {target_row.get('name') or to_manager_id!r} ({to_manager_id}) is not running yet",
        )

    # Mutate existing task state only after target Digital Employee validation succeeds.
    if existing_task_row is not None and routed_task_id is not None:
        from ...db import task_archive as db_task_archive

        await db_task_archive.unarchive_task(routed_task_id)
        if existing_task_row.get("coordinator_mode") != "employee" or not existing_task_row.get("coordinator_session_key"):
            await db_live_workers.set_task_coordinator(
                routed_task_id,
                coordinator_mode="employee",
                coordinator_session_key=routed_session_key,
            )

    # Path 2: pre-create an employee-coordinated task when session_mode == "new_task" (or default while live_workers is on).
    if routed_task_id is None and raw_session_mode != "home":
        want_new_task = raw_session_mode == "new_task" or await live_workers_mod.enabled()
        if want_new_task:
            import uuid

            resolved_project: dict[str, Any] | None = None
            projects = await db_projects.list_projects()
            if project_hint:
                for p in projects:
                    if p.get("id") == project_hint or p.get("name") == project_hint:
                        resolved_project = p
                        break
            if resolved_project is None and projects:
                resolved_project = projects[0]
            if resolved_project is None:
                resolved_project = await db_projects.create_project(
                    name=project_hint or "default",
                    work_dir=str(getattr(call.platform, "runtime_root", None) or "."),
                )
            new_tid = f"task-{uuid.uuid4().hex[:10]}"
            coord_key = task_key(new_tid).text
            await db_tasks.create_task(
                task_id=new_tid,
                project_id=str(resolved_project["id"]),
                requirement=brief[:2000],
                work_dir=str(resolved_project.get("work_dir") or "."),
                status="executing" if auto_start else db_tasks.READY,
                title=subject,
                manager_id=to_manager_id,
            )
            await db_live_workers.set_task_coordinator(
                new_tid,
                coordinator_mode="employee",
                coordinator_session_key=coord_key,
            )
            routed_task_id = new_tid
            routed_session_key = coord_key
            turn.task_ids.add(new_tid)

    target_name = str(target_row.get("name") or to_manager_id).strip() or to_manager_id
    origin_channel_id = (
        (envelope.metadata.get("origin_channel_id") if envelope is not None else None)
        or turn.channel_id
        or (f"channel-{turn.channel}" if turn.channel else "channel-web")
    )
    origin_context = (
        dict(envelope.payload.get("channel_context"))
        if envelope is not None and isinstance(envelope.payload.get("channel_context"), Mapping)
        else {k: v for k, v in (("session_id", turn.chat), ("chat_id", turn.chat), ("sender_id", turn.sender)) if v}
    )

    try:
        collab_result = await employee_collab.send_collab_request(
            from_manager_id=DEFAULT_MANAGER_ID,
            to_manager_id=to_manager_id,
            collab_kind=CollabKind.HANDOFF,
            caller_tier=CallerTier.MANAGER,
            subject=subject,
            hop_depth=0,
            payload={
                "brief": brief,
                "project_hint": project_hint,
                "auto_start": auto_start,
                "origin_message_id": turn.message_id,
                "origin_channel_id": origin_channel_id,
                "target_name": target_name,
            },
            from_capabilities=("tasks", "projects", "schedules", "settings", "delegate"),
            to_capabilities=_capabilities_of(target_row),
        )
    except CollabError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None

    collab_id = str(collab_result["request"]["collab_id"])
    handoff_text = _format_handoff_message(
        subject=subject,
        brief=brief,
        project_hint=project_hint,
        auto_start=auto_start,
        collab_id=collab_id,
    )

    origin_source = (
        envelope.source
        if envelope is not None
        else channel_address(turn.channel or "web", origin_channel_id)
    )
    delegated_meta: dict[str, Any] = {
        "origin_channel_id": origin_channel_id,
        "delegated_handoff": {
            "collab_id": collab_id,
            "from_manager_id": DEFAULT_MANAGER_ID,
            "to_manager_id": to_manager_id,
            "target_name": target_name,
            "subject": subject,
            "project_hint": project_hint,
            "auto_start": auto_start,
            **({"task_id": routed_task_id} if routed_task_id else {}),
        },
    }
    if routed_task_id is not None:
        delegated_meta["task_id"] = routed_task_id
        delegated_meta["target_session_key"] = routed_session_key
    if envelope is not None and "reply_route" in envelope.metadata:
        delegated_meta["reply_route"] = envelope.metadata["reply_route"]
    elif routed_task_id is not None:
        from ...db.chat import task_thread

        delegated_meta["reply_route"] = {
            "session_id": task_thread(routed_task_id),
            "message_id": f"delegated-{collab_id}:reply",
        }

    handoff_envelope = replace(
        MessageEnvelope.create(
            source=origin_source,
            target=manager_address(to_manager_id),
            message_type=MessageType.USER_MESSAGE,
            payload={
                "text": handoff_text,
                "channel_context": origin_context,
            },
            correlation_id=f"delegated-{collab_id}",
            metadata=delegated_meta,
        ),
        message_id=f"delegated-{collab_id}",
    )
    await bus.publish(handoff_envelope)

    if routed_task_id:
        receipt = f"⚡ 已转交 {target_name}（{to_manager_id}）跟进：{subject}（协作单 #{collab_id} · 任务 #{routed_task_id}）"
    else:
        receipt = f"⚡ 已转交 {target_name}（{to_manager_id}）跟进：{subject}（协作单 #{collab_id}）"
    turn.blocks.append(receipt)
    return {
        "collab_id": collab_id,
        "to_manager_id": to_manager_id,
        "target_name": target_name,
        "subject": subject,
        "status": "delegated",
        "routed_session_key": routed_session_key,
        "task_id": routed_task_id,
        "shown_to_user": "Looper adds the 1-line delegation receipt after your reply; do not repeat it.",
    }


TOOL = RestrictedTool(
    name=TOOL_NAME,
    description=(
        "Hand off a domain-scoped request in one turn to an active peer Digital Employee listed under "
        "'Domain leaders'. Pass a short subject and a complete brief with user intent, links and constraints. "
        "The target Digital Employee inspects running tasks or creates and starts tasks across its Projects "
        "autonomously without forcing the user to pick a project."
    ),
    schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["subject", "brief"],
        "properties": {
            "to_manager_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "description": "The target peer Digital Employee id from the Domain leaders list (optional when task_id is given).",
            },
            "task_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 96,
                "description": "Optional existing task id to route directly to its per-task coordinator session.",
            },
            "session_mode": {
                "type": "string",
                "enum": ["new_task", "existing_task", "home"],
                "description": "Routing mode: new_task (create per-task session), existing_task (route to task_id), or home (main session).",
            },
            "subject": {
                "type": "string",
                "minLength": 1,
                "maxLength": 160,
                "description": "Concise title of the delegated work item.",
            },
            "brief": {
                "type": "string",
                "minLength": 1,
                "maxLength": 8000,
                "description": "Full user intent, context, links, acceptance criteria and constraints.",
            },
            "project_hint": {
                "type": "string",
                "maxLength": 120,
                "description": "Optional project name hint if the user mentioned one.",
            },
            "auto_start": {
                "type": "boolean",
                "description": "Whether the target Digital Employee should start newly created tasks immediately (default true).",
            },
        },
    },
    risk=Risk.WRITE,
    audience=Audience.OPERATOR,
    refusal=REFUSAL,
    run=_run,
)
