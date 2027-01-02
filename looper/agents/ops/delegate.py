"""Front-desk delegation (``looper_delegate``) and session-level Bot routing tools
(``looper_route_session``, ``looper_session_consult``).

- ``looper_delegate`` stays 100% backward-compatible for single-hop Secretary delegation.
- ``looper_route_session`` performs two-level ``<Bot, Session>`` routing (high-confidence direct
  dispatch to an existing or new ``workspace:web:ws-<32hex>`` Bot Session, low-confidence inline
  disambiguation proposal, and bounded multi-hop re-routing with ``MAX_ROUTE_HOPS = 2`` plus
  ``visited_sessions`` cycle guard).
- ``looper_session_consult`` requests cross-Bot consultation via ``employee_collab`` without
  transferring session ownership.

All tools are mounted dynamically via ``ManagerOps._with_delegation_tools`` (static
``MANAGER_TOOLS`` stays untouched).
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from ...db import bot_sessions as db_bot_sessions
from ...db import managers as db_managers
from ...db import session_routing_events as db_session_routing
from ...db import system_settings as db_system_settings
from .. import employee_collab
from ..employee_collab import CallerTier, CollabError, CollabKind
from ..managers_api import DEFAULT_MANAGER_ID, list_archived_manager_ids
from ..message import MessageEnvelope, MessageType, channel_address, manager_address
from . import Audience, Call, ErrorCode, OpError, RestrictedTool, Risk

logger = logging.getLogger(__name__)

TOOL_NAME = "looper_delegate"
ROUTE_SESSION_TOOL_NAME = "looper_route_session"
SESSION_CONSULT_TOOL_NAME = "looper_session_consult"
SETTING_KEY = "manager.delegation.enabled"
REFUSAL = "delegation to peer Bots is only available in the operator's own direct chat or dashboard"

MAX_ROUTE_HOPS = 2
DEFAULT_DISPATCH_CONFIDENCE = 0.85
MIN_DISPATCH_CONFIDENCE = 0.65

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

SESSION_ROUTING_CONTRACT = """\
## Session-level Bot routing & consult (looper_route_session / looper_session_consult)
Each user message may list active sibling Bots ("Domain leaders") and their recent active sessions ("Active Bot sessions").
- **Prefer `looper_route_session`** when routing work to a specific `<to_bot_id, target_session_key>`:
  - Pass an existing `target_session_key` from "Active Bot sessions" to continue an in-flight topic,
    or pass `target_session_key="new"` (with optional `project_id`) to open a fresh Bot Session.
  - When confidence is low (`< 0.65`) or multiple Bots/sessions could reasonably own the request,
    call `looper_route_session(..., mode="propose", confidence=<0..1>, candidates=[...])` instead of
    blindly dispatching; Looper renders 1-click disambiguation pills for the user.
  - Secondary transfer between peer Bots is bounded (`max_hops = 2`) with cycle detection. If the hop
    limit or a loop is hit, Looper automatically escalates to a `needs_you` proposal card.
- **Use `looper_session_consult`** when you want another Bot's specialist input while keeping
  ownership of the current Session yourself.
- Do not repeat the `[ROUTE_CAPSULE #...]` or `[ROUTE_PROPOSAL #...]` block that Looper appends after your reply.
"""


async def list_enabled_domain_leaders(
    *,
    exclude_bot_id: str | None = DEFAULT_MANAGER_ID,
    pool: Any = None,
) -> list[dict[str, Any]]:
    """Enabled, non-deleted, non-archived Bots (excluding ``exclude_bot_id``). Fails open to ``[]``."""
    try:
        rows = await db_managers.list_managers(pool=pool)
        archived_ids = await list_archived_manager_ids(pool=pool)
    except Exception:
        logger.debug("could not list peer Digital Employees for delegation", exc_info=True)
        return []
    leaders: list[dict[str, Any]] = []
    for row in rows:
        mid = str(row.get("id") or "")
        if not mid or (exclude_bot_id and mid == exclude_bot_id):
            continue
        if not row.get("enabled") or mid in archived_ids:
            continue
        leaders.append(dict(row))
    return leaders


async def has_enabled_domain_leaders(*, exclude_bot_id: str | None = DEFAULT_MANAGER_ID, pool: Any = None) -> bool:
    return bool(await list_enabled_domain_leaders(exclude_bot_id=exclude_bot_id, pool=pool))


def _setting_truthy(raw: Any) -> bool:
    if raw is True:
        return True
    if not isinstance(raw, str):
        return False
    text = raw.strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text.startswith("{"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return False
        return isinstance(parsed, Mapping) and parsed.get("enabled") is True
    return False


async def _setting_enabled(*, pool: Any = None) -> bool:
    try:
        stored = await db_system_settings.get_settings((SETTING_KEY,), pool=pool)
    except Exception:
        logger.debug("could not read %s setting; delegation stays off", SETTING_KEY, exc_info=True)
        return False
    return _setting_truthy(stored.get(SETTING_KEY))


async def enabled(*, pool: Any = None) -> bool:
    """Whether ``looper_delegate`` is active on the default Manager (opt-in setting + enabled peer employees)."""
    if not await _setting_enabled(pool=pool):
        return False
    return await has_enabled_domain_leaders(exclude_bot_id=DEFAULT_MANAGER_ID, pool=pool)


async def enabled_for_manager(manager_id: str, *, pool: Any = None) -> bool:
    """Whether session-level routing/consult tools are active for ``manager_id`` (Secretary or enabled peer Bot)."""
    if not await _setting_enabled(pool=pool):
        return False
    if manager_id == DEFAULT_MANAGER_ID:
        return await has_enabled_domain_leaders(exclude_bot_id=DEFAULT_MANAGER_ID, pool=pool)
    # Peer Bots need at least one other active peer or the built-in Secretary, plus delegation on.
    return await has_enabled_domain_leaders(exclude_bot_id=manager_id, pool=pool)


def format_domain_leaders_section(leaders: Sequence[Mapping[str, Any]]) -> list[str]:
    """Render compact ``Domain leaders:`` lines injected into the Coordinator's turn context."""
    if not leaders:
        return []
    lines = ["Domain leaders (use looper_route_session or looper_delegate for work in their domain):"]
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


def format_active_session_directory(sessions: Sequence[Mapping[str, Any]]) -> list[str]:
    """Render bounded ``Active Bot sessions:`` lines alongside ``Domain leaders:``."""
    if not sessions:
        return []
    lines = [
        'Active Bot sessions (pass target_session_key to looper_route_session to continue, or "new" to start fresh):'
    ]
    for row in list(sessions)[: db_session_routing.MAX_DIRECTORY_TOTAL_LIMIT]:
        bid = str(row.get("bot_id") or "")
        bname = str(row.get("bot_name") or bid)
        skey = str(row.get("session_key") or "")
        title = " ".join(str(row.get("title") or skey).split())[:80]
        pname = str(row.get("project_name") or row.get("project_id") or "").strip()
        proj_tag = f" [project={pname}]" if pname else ""
        lines.append(f"  - {bid} ({bname}) · {skey} · {title}{proj_tag}")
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


def _format_session_route_message(
    *,
    event_id: str,
    from_bot_id: str,
    from_bot_name: str,
    subject: str,
    brief: str,
    handoff_summary: str,
    hop_depth: int,
    route_kind: str,
) -> str:
    header = "SESSION CONSULT" if route_kind == "consult" else "ROUTED SESSION HANDOFF"
    lines = [
        f"[{header} #{event_id}]",
        f"From: {from_bot_name} ({from_bot_id}) · hop {hop_depth}/{MAX_ROUTE_HOPS}",
        f"Subject: {subject}",
    ]
    if handoff_summary:
        lines.extend(["", "Handoff Summary:", handoff_summary])
    lines.extend(["", brief])
    return "\n".join(lines)


def _capabilities_of(row: Mapping[str, Any]) -> tuple[str, ...]:
    tools = str(row.get("tools") or "tasks")
    if tools == "all":
        return ("tasks", "projects", "schedules", "settings", "delegate")
    return ("tasks", "projects", "schedules")


def _route_block_line(tag: str, event_id: str, payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"))
    return f"[{tag} #{event_id}]{encoded}"


def _extract_route_lineage(call: Call) -> tuple[str, int, list[str]]:
    """Read current session key, hop depth, and visited session trail from the inbound envelope."""
    turn = call.turn
    envelope = turn.envelope
    meta = envelope.metadata if envelope is not None and isinstance(envelope.metadata, Mapping) else {}
    raw_skey = str(meta.get("target_session_key") or "").strip()
    if not raw_skey:
        raw_chat = str(turn.chat or "").strip()
        if raw_chat.startswith("ws-"):
            raw_skey = f"workspace:web:{raw_chat}"
        elif raw_chat.startswith("op-"):
            raw_skey = f"operator:web:{raw_chat}"
        elif raw_chat:
            raw_skey = raw_chat
        else:
            raw_skey = "main"
    try:
        prev_hop = max(0, int(meta.get("hop_depth") or 0))
    except (TypeError, ValueError):
        prev_hop = 0
    raw_visited = meta.get("visited_sessions")
    visited = [str(item) for item in raw_visited if isinstance(item, str) and item.strip()] if isinstance(raw_visited, list) else []
    current_marker = f"{call.manager_id}:{raw_skey}"
    if current_marker not in visited:
        visited.append(current_marker)
    return raw_skey, prev_hop, visited


async def _bot_display_name(bot_id: str) -> str:
    if bot_id == DEFAULT_MANAGER_ID:
        return "秘书"
    try:
        row = await db_managers.get_manager(bot_id)
    except Exception:
        row = None
    if row and row.get("name"):
        return str(row["name"]).strip() or bot_id
    return bot_id


async def _validate_active_target_bot(to_bot_id: str, *, platform: Any) -> dict[str, Any]:
    target_row = await db_managers.get_manager(to_bot_id)
    if target_row is None:
        raise OpError(ErrorCode.NOT_FOUND, f"Bot {to_bot_id!r} not found")
    archived_ids = await list_archived_manager_ids()
    if not target_row.get("enabled") or to_bot_id in archived_ids:
        raise OpError(
            ErrorCode.CONFLICT,
            f"Bot {target_row.get('name') or to_bot_id!r} ({to_bot_id}) is disabled or archived",
        )
    fleet = getattr(platform, "managers", None)
    if fleet is not None and hasattr(fleet, "get") and fleet.get(to_bot_id) is None:
        raise OpError(
            ErrorCode.UNAVAILABLE,
            f"Bot {target_row.get('name') or to_bot_id!r} ({to_bot_id}) is not running yet",
        )
    return dict(target_row)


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

    if existing_task_row is not None and routed_task_id is not None:
        from ...db import task_archive as db_task_archive

        await db_task_archive.unarchive_task(routed_task_id)
        if existing_task_row.get("coordinator_mode") != "employee" or not existing_task_row.get("coordinator_session_key"):
            await db_live_workers.set_task_coordinator(
                routed_task_id,
                coordinator_mode="employee",
                coordinator_session_key=routed_session_key,
            )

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


async def _run_route_session(call: Call) -> dict[str, Any]:
    from .service import operator_call

    turn = call.turn
    envelope = turn.envelope
    if turn.autonomous or turn.group or not await operator_call(turn):
        raise OpError(ErrorCode.FORBIDDEN, REFUSAL)

    args = call.arguments
    mode = str(args.get("mode") or "dispatch").strip()
    if mode not in ("dispatch", "propose"):
        raise OpError(ErrorCode.INVALID, "mode must be 'dispatch' or 'propose'")

    raw_confidence = args.get("confidence", DEFAULT_DISPATCH_CONFIDENCE)
    try:
        confidence = float(raw_confidence)
    except (TypeError, ValueError):
        raise OpError(ErrorCode.INVALID, "confidence must be a number between 0 and 1") from None
    if not (0.0 <= confidence <= 1.0):
        raise OpError(ErrorCode.INVALID, "confidence must be between 0.0 and 1.0")

    subject = " ".join(str(args.get("subject") or "").split())
    brief = str(args.get("brief") or "").strip()
    if not subject or len(subject) > 160:
        raise OpError(ErrorCode.INVALID, "subject must be 1 to 160 characters")
    if not brief or len(brief) > 8000:
        raise OpError(ErrorCode.INVALID, "brief must be 1 to 8000 characters")

    handoff_summary = str(args.get("handoff_summary") or "").strip()[:4000]
    project_id = str(args.get("project_id") or "").strip() or None
    to_bot_id = str(args.get("to_bot_id") or "").strip()
    requested_skey = str(args.get("target_session_key") or "new").strip() or "new"

    raw_candidates = args.get("candidates")
    normalized_candidates: list[dict[str, Any]] = []
    if isinstance(raw_candidates, list):
        for item in raw_candidates[:6]:
            if not isinstance(item, Mapping):
                continue
            c_bot = str(item.get("to_bot_id") or "").strip()
            if not c_bot:
                continue
            c_skey = str(item.get("target_session_key") or "new").strip() or "new"
            c_name = str(item.get("to_bot_name") or "").strip() or await _bot_display_name(c_bot)
            c_label = str(item.get("label") or "").strip() or (
                f"{c_name} · 新建会话" if c_skey == "new" else f"{c_name} · {c_skey}"
            )
            entry: dict[str, Any] = {
                "to_bot_id": c_bot,
                "to_bot_name": c_name,
                "target_session_key": c_skey,
                "label": c_label,
            }
            if item.get("reason"):
                entry["reason"] = str(item["reason"]).strip()[:200]
            if item.get("confidence") is not None:
                try:
                    entry["confidence"] = float(item["confidence"])
                except (TypeError, ValueError):
                    pass
            normalized_candidates.append(entry)

    if not to_bot_id and normalized_candidates:
        to_bot_id = str(normalized_candidates[0]["to_bot_id"])
        if requested_skey == "new":
            requested_skey = str(normalized_candidates[0].get("target_session_key") or "new")
    if not to_bot_id:
        raise OpError(ErrorCode.INVALID, "to_bot_id is required (or provide at least one candidate)")

    source_session_key, prev_hop, visited = _extract_route_lineage(call)
    next_hop = prev_hop + 1
    from_bot_id = call.manager_id
    from_bot_name = await _bot_display_name(from_bot_id)
    route_kind = "auto_route" if from_bot_id == DEFAULT_MANAGER_ID else "transfer"
    target_mode = "new_session" if requested_skey == "new" else "existing_session"

    # Low-confidence or explicit proposal mode: persist proposal without blind dispatch.
    if mode == "propose" or confidence < MIN_DISPATCH_CONFIDENCE:
        if not normalized_candidates:
            to_name = await _bot_display_name(to_bot_id)
            normalized_candidates = [
                {
                    "to_bot_id": to_bot_id,
                    "to_bot_name": to_name,
                    "target_session_key": requested_skey,
                    "label": f"{to_name} · 新建会话" if requested_skey == "new" else f"{to_name} · {requested_skey}",
                    "confidence": confidence,
                }
            ]
        event = await db_session_routing.create_route_event(
            source_bot_id=from_bot_id,
            source_session_key=source_session_key,
            source_message_id=turn.message_id,
            from_bot_id=from_bot_id,
            to_bot_id=to_bot_id,
            target_session_key=requested_skey,
            target_mode=target_mode,
            route_kind=route_kind,
            confidence=confidence,
            hop_depth=min(next_hop, 3),
            visited_sessions=visited,
            project_id=project_id,
            subject=subject,
            brief=brief,
            handoff_summary=handoff_summary or None,
            candidates=normalized_candidates,
            state="proposed",
        )
        proposal_payload = {
            "event_id": event["id"],
            "state": "proposed",
            "needs_you": False,
            "reason": "low_confidence" if confidence < MIN_DISPATCH_CONFIDENCE else "disambiguation",
            "from_bot_id": from_bot_id,
            "from_bot_name": from_bot_name,
            "subject": subject,
            "confidence": confidence,
            "hop_depth": event["hop_depth"],
            "candidates": normalized_candidates,
        }
        turn.blocks.append(_route_block_line("ROUTE_PROPOSAL", event["id"], proposal_payload))
        return {
            "event_id": event["id"],
            "status": "proposed",
            "confidence": confidence,
            "candidates": normalized_candidates,
            "shown_to_user": "Looper adds the interactive [ROUTE_PROPOSAL] card after your reply; do not repeat it.",
        }

    # Bounded hop & cycle guard: never loop between Bots; escalate to needs_you proposal.
    target_marker = f"{to_bot_id}:{requested_skey}"
    bot_already_visited = (
        to_bot_id == from_bot_id
        or target_marker in visited
        or any(entry == to_bot_id or entry.startswith(f"{to_bot_id}:") for entry in visited)
    )
    if next_hop > MAX_ROUTE_HOPS or bot_already_visited:
        reason = "hop_limit_exceeded" if next_hop > MAX_ROUTE_HOPS else "cycle_detected"
        to_name = await _bot_display_name(to_bot_id)
        escalation_candidates = normalized_candidates or [
            {
                "to_bot_id": to_bot_id,
                "to_bot_name": to_name,
                "target_session_key": requested_skey,
                "label": f"{to_name} · 新建会话" if requested_skey == "new" else f"{to_name} · {requested_skey}",
                "reason": reason,
            }
        ]
        event = await db_session_routing.create_route_event(
            source_bot_id=from_bot_id,
            source_session_key=source_session_key,
            source_message_id=turn.message_id,
            from_bot_id=from_bot_id,
            to_bot_id=to_bot_id,
            target_session_key=requested_skey,
            target_mode=target_mode,
            route_kind=route_kind,
            confidence=confidence,
            hop_depth=min(next_hop, 3),
            visited_sessions=visited,
            project_id=project_id,
            subject=subject,
            brief=brief,
            handoff_summary=handoff_summary or None,
            candidates=escalation_candidates,
            state="needs_you",
        )
        proposal_payload = {
            "event_id": event["id"],
            "state": "needs_you",
            "needs_you": True,
            "reason": reason,
            "from_bot_id": from_bot_id,
            "from_bot_name": from_bot_name,
            "to_bot_id": to_bot_id,
            "to_bot_name": to_name,
            "subject": subject,
            "confidence": confidence,
            "hop_depth": event["hop_depth"],
            "max_hops": MAX_ROUTE_HOPS,
            "candidates": escalation_candidates,
        }
        turn.blocks.append(_route_block_line("ROUTE_PROPOSAL", event["id"], proposal_payload))
        return {
            "event_id": event["id"],
            "status": "needs_you",
            "reason": reason,
            "hop_depth": next_hop,
            "max_hops": MAX_ROUTE_HOPS,
            "visited_sessions": visited,
            "shown_to_user": "Looper adds the escalation [ROUTE_PROPOSAL] card after your reply; do not repeat it.",
        }

    # High-confidence dispatch within hop & cycle bounds.
    target_row = await _validate_active_target_bot(to_bot_id, platform=call.platform)
    target_name = str(target_row.get("name") or to_bot_id).strip() or to_bot_id
    bus = getattr(call.platform, "bus", None)
    if bus is None:
        raise OpError(ErrorCode.UNAVAILABLE, "message bus is unavailable; cannot dispatch session route right now")

    # Check for an existing direct-route event from the same source message to support safe retries.
    reusable_event: dict[str, Any] | None = None
    if turn.message_id:
        prior = await db_session_routing.find_route_event_by_source_message(
            source_bot_id=from_bot_id,
            source_session_key=source_session_key,
            source_message_id=turn.message_id,
            to_bot_id=to_bot_id,
            subject=subject,
        )
        if prior is not None and prior.get("state") == "routed":
            prior_skey = str(prior["target_session_key"])
            prior_sess = await db_bot_sessions.get_session(bot_id=to_bot_id, session_key=prior_skey)
            prior_chat_sid = str(prior_sess["chat_session_id"]) if prior_sess else prior_skey
            prior_legacy_tid = prior_sess.get("legacy_task_id") if prior_sess else None
            return {
                "event_id": prior["id"],
                "status": "routed",
                "route_kind": str(prior.get("route_kind") or route_kind),
                "to_bot_id": to_bot_id,
                "to_bot_name": target_name,
                "target_session_key": prior_skey,
                "chat_session_id": prior_chat_sid,
                "target_mode": str(prior.get("target_mode") or target_mode),
                "auto_restored": False,
                "hop_depth": int(prior.get("hop_depth") or next_hop),
                "visited_sessions": list(prior.get("visited_sessions") or visited),
                "shown_to_user": "Looper adds the 1-line [ROUTE_CAPSULE] receipt after your reply; do not repeat it.",
                "legacy_task_id": prior_legacy_tid,
            }
        if (
            prior is not None
            and prior.get("state") in ("proposed", "needs_you")
            and prior.get("correlation_id") is None
            and str(prior.get("target_session_key") or "new") != "new"
        ):
            reusable_event = prior

    auto_restored = False
    effective_requested_skey = (
        str(reusable_event["target_session_key"]) if reusable_event is not None else requested_skey
    )
    if effective_requested_skey == "new":
        target_session = await db_bot_sessions.create_session(
            bot_id=to_bot_id,
            title=subject,
            project_id=project_id,
        )
        resolved_skey = str(target_session["session_key"])
        chat_session_id = str(target_session["chat_session_id"])
        legacy_task_id = target_session.get("legacy_task_id")
        target_mode = "new_session"
    else:
        existing = await db_bot_sessions.get_session(bot_id=to_bot_id, session_key=effective_requested_skey)
        if existing is None:
            raise OpError(
                ErrorCode.NOT_FOUND,
                f"Bot Session ({to_bot_id!r}, {effective_requested_skey!r}) not found",
            )
        if existing.get("lifecycle_state") == "archived":
            restored = await db_bot_sessions.set_lifecycle_state(
                to_bot_id,
                effective_requested_skey,
                state="active",
                clear_auto_archive=True,
            )
            if restored is not None:
                existing = restored
            auto_restored = True
        resolved_skey = str(existing["session_key"])
        chat_session_id = str(existing["chat_session_id"])
        legacy_task_id = existing.get("legacy_task_id")
        project_id = project_id or existing.get("project_id")
        target_mode = "existing_session"

    next_visited = [*visited, f"{to_bot_id}:{resolved_skey}"]
    pending_candidate = [
        {
            "to_bot_id": to_bot_id,
            "to_bot_name": target_name,
            "target_session_key": resolved_skey,
            "label": f"{target_name} · {resolved_skey}",
            "confidence": confidence,
        }
    ]
    if reusable_event is not None:
        event_id = str(reusable_event["id"])
        correlation_id = f"route-{event_id}"
        claimed = await db_session_routing.claim_route_event_for_confirm(
            event_id,
            to_bot_id=to_bot_id,
            target_session_key=resolved_skey,
            target_mode=target_mode,
            correlation_id=correlation_id,
            visited_sessions=next_visited,
        )
        if claimed is None:
            raise OpError(ErrorCode.CONFLICT, f"route event {event_id!r} is already being dispatched")
        event = claimed
    else:
        event_id = db_session_routing.new_route_event_id()
        correlation_id = f"route-{event_id}"
        # Persist pending dispatch state BEFORE publishing so a crash or bus error never leaves a false 'routed' row.
        event = await db_session_routing.create_route_event(
            event_id=event_id,
            source_bot_id=from_bot_id,
            source_session_key=source_session_key,
            source_message_id=turn.message_id,
            from_bot_id=from_bot_id,
            to_bot_id=to_bot_id,
            target_session_key=resolved_skey,
            target_mode=target_mode,
            route_kind=route_kind,
            confidence=confidence,
            hop_depth=next_hop,
            visited_sessions=next_visited,
            project_id=project_id,
            subject=subject,
            brief=brief,
            handoff_summary=handoff_summary or None,
            candidates=pending_candidate,
            state="proposed",
            correlation_id=correlation_id,
        )

    origin_channel_id = (
        (envelope.metadata.get("origin_channel_id") if envelope is not None else None)
        or turn.channel_id
        or (f"channel-{turn.channel}" if turn.channel else "channel-web")
    )
    origin_context = (
        dict(envelope.payload.get("channel_context"))
        if envelope is not None and isinstance(envelope.payload.get("channel_context"), Mapping)
        else {k: v for k, v in (("sender_id", turn.sender),) if v}
    )
    origin_context["session_id"] = chat_session_id
    origin_context["chat_id"] = chat_session_id
    origin_source = (
        envelope.source
        if envelope is not None
        else channel_address(turn.channel or "web", origin_channel_id)
    )
    routed_text = _format_session_route_message(
        event_id=event["id"],
        from_bot_id=from_bot_id,
        from_bot_name=from_bot_name,
        subject=subject,
        brief=brief,
        handoff_summary=handoff_summary,
        hop_depth=next_hop,
        route_kind=route_kind,
    )
    routed_meta: dict[str, Any] = {
        "origin_channel_id": origin_channel_id,
        "target_session_key": resolved_skey,
        "route_event_id": event["id"],
        "hop_depth": next_hop,
        "visited_sessions": next_visited,
        "session_route": {
            "event_id": event["id"],
            "from_bot_id": from_bot_id,
            "to_bot_id": to_bot_id,
            "target_session_key": resolved_skey,
            "route_kind": route_kind,
            "hop_depth": next_hop,
        },
        "reply_route": {
            "session_id": chat_session_id,
            "message_id": f"{correlation_id}:reply",
        },
    }
    if legacy_task_id:
        routed_meta["task_id"] = legacy_task_id

    outbound = replace(
        MessageEnvelope.create(
            source=origin_source,
            target=manager_address(to_bot_id),
            message_type=MessageType.USER_MESSAGE,
            payload={
                "text": routed_text,
                "channel_context": origin_context,
            },
            correlation_id=correlation_id,
            metadata=routed_meta,
        ),
        message_id=correlation_id,
    )
    try:
        await bus.publish(outbound)
    except Exception as exc:
        with contextlib.suppress(Exception):
            await db_session_routing.release_route_event_claim(
                event["id"],
                correlation_id=correlation_id,
                state="needs_you",
                target_session_key=resolved_skey,
                target_mode="existing_session",
                handoff_summary=handoff_summary or f"Delivery failed: {exc}",
            )
        raise OpError(ErrorCode.UNAVAILABLE, f"failed to publish routed session message: {exc}") from None

    finalized = await db_session_routing.finalize_route_event_delivery(
        event["id"],
        correlation_id=correlation_id,
        to_bot_id=to_bot_id,
        target_session_key=resolved_skey,
        target_mode=target_mode,
        visited_sessions=next_visited,
    )
    if finalized is not None:
        event = finalized

    capsule_payload = {
        "event_id": event["id"],
        "state": "routed",
        "route_kind": route_kind,
        "from_bot_id": from_bot_id,
        "from_bot_name": from_bot_name,
        "to_bot_id": to_bot_id,
        "to_bot_name": target_name,
        "target_session_key": resolved_skey,
        "chat_session_id": chat_session_id,
        "legacy_task_id": legacy_task_id,
        "target_mode": target_mode,
        "subject": subject,
        "project_id": project_id,
        "confidence": confidence,
        "hop_depth": next_hop,
    }
    turn.blocks.append(_route_block_line("ROUTE_CAPSULE", event["id"], capsule_payload))
    return {
        "event_id": event["id"],
        "status": "routed",
        "route_kind": route_kind,
        "to_bot_id": to_bot_id,
        "to_bot_name": target_name,
        "target_session_key": resolved_skey,
        "chat_session_id": chat_session_id,
        "target_mode": target_mode,
        "auto_restored": auto_restored,
        "hop_depth": next_hop,
        "visited_sessions": next_visited,
        "correlation_id": correlation_id,
        "shown_to_user": "Looper adds the interactive [ROUTE_CAPSULE] after your reply; do not repeat it.",
    }


async def _run_session_consult(call: Call) -> dict[str, Any]:
    from .service import operator_call

    turn = call.turn
    envelope = turn.envelope
    if turn.autonomous or turn.group or not await operator_call(turn):
        raise OpError(ErrorCode.FORBIDDEN, REFUSAL)

    args = call.arguments
    to_bot_id = str(args.get("to_bot_id") or "").strip()
    subject = " ".join(str(args.get("subject") or "").split())
    question = str(args.get("question") or "").strip()
    target_session_key = str(args.get("target_session_key") or "main").strip() or "main"

    if not to_bot_id or to_bot_id == call.manager_id:
        raise OpError(ErrorCode.INVALID, "to_bot_id must name a different active Bot")
    if not subject or len(subject) > 160:
        raise OpError(ErrorCode.INVALID, "subject must be 1 to 160 characters")
    if not question or len(question) > 8000:
        raise OpError(ErrorCode.INVALID, "question must be 1 to 8000 characters")

    source_session_key, prev_hop, visited = _extract_route_lineage(call)
    next_hop = prev_hop + 1
    if next_hop > MAX_ROUTE_HOPS:
        raise OpError(
            ErrorCode.CONFLICT,
            f"consult hop_depth {next_hop} exceeds max allowed depth {MAX_ROUTE_HOPS}",
        )

    target_row = await _validate_active_target_bot(to_bot_id, platform=call.platform)
    target_name = str(target_row.get("name") or to_bot_id).strip() or to_bot_id
    from_bot_name = await _bot_display_name(call.manager_id)
    from_row = await db_managers.get_manager(call.manager_id) or {"tools": "all"}

    try:
        collab_result = await employee_collab.send_collab_request(
            from_manager_id=call.manager_id,
            to_manager_id=to_bot_id,
            collab_kind=CollabKind.QUESTION,
            caller_tier=CallerTier.MANAGER,
            subject=subject,
            hop_depth=prev_hop,
            payload={
                "question": question,
                "source_session_key": source_session_key,
                "target_session_key": target_session_key,
                "origin_message_id": turn.message_id,
            },
            from_capabilities=_capabilities_of(from_row),
            to_capabilities=_capabilities_of(target_row),
        )
    except CollabError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None

    collab_id = str(collab_result["request"]["collab_id"])
    event_id = db_session_routing.new_route_event_id()
    next_visited = [*visited, f"{to_bot_id}:{target_session_key}"]
    correlation_id = f"consult-{collab_id}"

    event = await db_session_routing.create_route_event(
        event_id=event_id,
        source_bot_id=call.manager_id,
        source_session_key=source_session_key,
        source_message_id=turn.message_id,
        from_bot_id=call.manager_id,
        to_bot_id=to_bot_id,
        target_session_key=target_session_key,
        target_mode="existing_session",
        route_kind="consult",
        confidence=1.0,
        hop_depth=next_hop,
        visited_sessions=next_visited,
        subject=subject,
        brief=question,
        state="routed",
        correlation_id=correlation_id,
    )

    bus = getattr(call.platform, "bus", None)
    if bus is not None:
        origin_channel_id = (
            (envelope.metadata.get("origin_channel_id") if envelope is not None else None)
            or turn.channel_id
            or (f"channel-{turn.channel}" if turn.channel else "channel-web")
        )
        origin_source = (
            envelope.source
            if envelope is not None
            else channel_address(turn.channel or "web", origin_channel_id)
        )
        origin_context = (
            dict(envelope.payload.get("channel_context"))
            if envelope is not None and isinstance(envelope.payload.get("channel_context"), Mapping)
            else {k: v for k, v in (("session_id", turn.chat), ("chat_id", turn.chat), ("sender_id", turn.sender)) if v}
        )
        consult_text = _format_session_route_message(
            event_id=event["id"],
            from_bot_id=call.manager_id,
            from_bot_name=from_bot_name,
            subject=subject,
            brief=question,
            handoff_summary=f"Consult request #{collab_id} (ownership remains with {call.manager_id}).",
            hop_depth=next_hop,
            route_kind="consult",
        )
        outbound = replace(
            MessageEnvelope.create(
                source=origin_source,
                target=manager_address(to_bot_id),
                message_type=MessageType.USER_MESSAGE,
                payload={"text": consult_text, "channel_context": origin_context},
                correlation_id=correlation_id,
                metadata={
                    "origin_channel_id": origin_channel_id,
                    "target_session_key": target_session_key,
                    "route_event_id": event["id"],
                    "consult_collab_id": collab_id,
                    "hop_depth": next_hop,
                    "visited_sessions": next_visited,
                },
            ),
            message_id=correlation_id,
        )
        await bus.publish(outbound)

    capsule_payload = {
        "event_id": event["id"],
        "collab_id": collab_id,
        "state": "routed",
        "route_kind": "consult",
        "from_bot_id": call.manager_id,
        "from_bot_name": from_bot_name,
        "to_bot_id": to_bot_id,
        "to_bot_name": target_name,
        "target_session_key": target_session_key,
        "chat_session_id": target_session_key.removeprefix("workspace:web:")
        if target_session_key.startswith("workspace:web:")
        else None,
        "target_mode": "existing_session",
        "subject": subject,
        "hop_depth": next_hop,
    }
    turn.blocks.append(_route_block_line("ROUTE_CAPSULE", event["id"], capsule_payload))
    return {
        "event_id": event["id"],
        "collab_id": collab_id,
        "status": "consulted",
        "to_bot_id": to_bot_id,
        "to_bot_name": target_name,
        "target_session_key": target_session_key,
        "hop_depth": next_hop,
        "shown_to_user": "Looper adds the [ROUTE_CAPSULE] consult receipt after your reply; do not repeat it.",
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

ROUTE_SESSION_TOOL = RestrictedTool(
    name=ROUTE_SESSION_TOOL_NAME,
    description=(
        "Route work directly to a target Bot and Session (<to_bot_id, target_session_key>), either continuing "
        "an active session from 'Active Bot sessions' or creating a fresh workspace session ('new'). Supports "
        "low-confidence disambiguation proposals (mode='propose' or confidence < 0.65) and bounded peer Bot "
        "transfers (max_hops = 2) with automatic cycle guard."
    ),
    schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["subject", "brief"],
        "properties": {
            "to_bot_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "description": "Target Bot id from Domain leaders (optional if candidates is supplied in propose mode).",
            },
            "target_session_key": {
                "type": "string",
                "minLength": 1,
                "maxLength": 256,
                "description": "Existing session_key from Active Bot sessions, or 'new' to create a fresh Bot Session.",
            },
            "subject": {
                "type": "string",
                "minLength": 1,
                "maxLength": 160,
                "description": "Short title for the routed work or new Bot Session.",
            },
            "brief": {
                "type": "string",
                "minLength": 1,
                "maxLength": 8000,
                "description": "Complete user intent, context, links, and constraints.",
            },
            "project_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 96,
                "description": "Optional project_id to bind when creating a new Bot Session.",
            },
            "mode": {
                "type": "string",
                "enum": ["dispatch", "propose"],
                "description": "dispatch (default when confidence >= 0.65) or propose (render inline disambiguation pills).",
            },
            "confidence": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "description": "Routing confidence in [0, 1]. Values below 0.65 automatically degrade to a proposal.",
            },
            "handoff_summary": {
                "type": "string",
                "maxLength": 4000,
                "description": "Optional structured handoff brief summarizing prior findings before transferring.",
            },
            "candidates": {
                "type": "array",
                "maxItems": 6,
                "description": "Candidate <Bot, Session> targets shown as 1-click pills when proposing.",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["to_bot_id"],
                    "properties": {
                        "to_bot_id": {"type": "string", "minLength": 1, "maxLength": 64},
                        "to_bot_name": {"type": "string", "maxLength": 120},
                        "target_session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                        "label": {"type": "string", "maxLength": 160},
                        "reason": {"type": "string", "maxLength": 200},
                        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                    },
                },
            },
        },
    },
    risk=Risk.WRITE,
    audience=Audience.OPERATOR,
    refusal=REFUSAL,
    run=_run_route_session,
)

SESSION_CONSULT_TOOL = RestrictedTool(
    name=SESSION_CONSULT_TOOL_NAME,
    description=(
        "Consult another active Bot for specialist advice without transferring ownership of the current Session. "
        "Records a typed employee collaboration question and appends a compact consult capsule."
    ),
    schema={
        "type": "object",
        "additionalProperties": False,
        "required": ["to_bot_id", "subject", "question"],
        "properties": {
            "to_bot_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "description": "Target specialist Bot id to consult.",
            },
            "subject": {
                "type": "string",
                "minLength": 1,
                "maxLength": 160,
                "description": "Concise consultation topic.",
            },
            "question": {
                "type": "string",
                "minLength": 1,
                "maxLength": 8000,
                "description": "Specific question and relevant context for the consulted Bot.",
            },
            "target_session_key": {
                "type": "string",
                "minLength": 1,
                "maxLength": 256,
                "description": "Optional existing session_key on the consulted Bot (defaults to 'main').",
            },
        },
    },
    risk=Risk.WRITE,
    audience=Audience.OPERATOR,
    refusal=REFUSAL,
    run=_run_session_consult,
)

ROUTING_TOOLS: tuple[RestrictedTool, ...] = (ROUTE_SESSION_TOOL, SESSION_CONSULT_TOOL)
ROUTING_TOOL_NAMES: frozenset[str] = frozenset({ROUTE_SESSION_TOOL_NAME, SESSION_CONSULT_TOOL_NAME})
ALL_DELEGATION_TOOL_NAMES: frozenset[str] = frozenset({TOOL_NAME, ROUTE_SESSION_TOOL_NAME, SESSION_CONSULT_TOOL_NAME})
