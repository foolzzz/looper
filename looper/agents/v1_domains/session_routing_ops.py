"""Session-level routing, Route Capsule error-correction, and Bot ownership transfer `/api/v1/session_routing/*` endpoints."""

from __future__ import annotations

import contextlib
import uuid
from typing import Any

from ...db import bot_sessions as db_bot_sessions
from ...db import managers as db_managers
from ...db import projects as db_projects
from ...db import session_routing_events as db_session_routing
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..managers_api import DEFAULT_MANAGER_ID, list_archived_manager_ids
from ..message import MessageEnvelope, MessageType, channel_address, manager_address
from ..ops import ErrorCode, OpError
from . import sessions as sessions_domain

_NULL_NUM: dict[str, Any] = {"type": ["number", "null"]}

_ROUTE_EVENT_VIEW = _object(
    {
        "id": _STR,
        "source_bot_id": _STR,
        "source_session_key": _STR,
        "source_message_id": _NULL_STR,
        "from_bot_id": _STR,
        "to_bot_id": _STR,
        "target_session_key": _STR,
        "target_mode": {"type": "string", "enum": ["existing_session", "new_session"]},
        "route_kind": {
            "type": "string",
            "enum": ["auto_route", "transfer", "consult", "manual_reroute", "reassigned", "recalled"],
        },
        "confidence": _NULL_NUM,
        "hop_depth": _INT,
        "visited_sessions": _array(_STR),
        "project_id": _NULL_STR,
        "subject": _STR,
        "brief": _STR,
        "handoff_summary": _NULL_STR,
        "candidates": _array(_OBJ),
        "state": {"type": "string", "enum": ["proposed", "routed", "rerouted", "recalled", "needs_you"]},
        "rerouted_to_event_id": _NULL_STR,
        "correlation_id": _NULL_STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    [
        "id",
        "source_bot_id",
        "source_session_key",
        "from_bot_id",
        "to_bot_id",
        "target_session_key",
        "target_mode",
        "route_kind",
        "hop_depth",
        "state",
    ],
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "session_routing.events_list",
        "POST",
        "/api/v1/session_routing/events_list",
        "List session routing events for a Bot or Session.",
        "List session routing events for a Bot or Session. Filters optionally by bot_id, session_key, and event state.",
        _object(
            {
                "bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                "state": {"type": "string", "enum": ["proposed", "routed", "rerouted", "recalled", "needs_you"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            [],
            closed=True,
        ),
        _object({"events": _array(_ROUTE_EVENT_VIEW)}, ["events"]),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "session_routing.reroute",
        "POST",
        "/api/v1/session_routing/reroute",
        "Reroute an existing routing event to a different Bot and Session.",
        "Reroute an existing routing event to a different Bot and Session. Interrupts any in-flight turn on the previous target, dispatches the brief to the new target, and records a routing correction learning sample.",
        _object(
            {
                "event_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "to_bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "target_session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                "project_id": {"type": ["string", "null"], "maxLength": 96},
                "handoff_summary": {"type": "string", "maxLength": 4000},
            },
            ["event_id", "to_bot_id"],
            closed=True,
        ),
        _object(
            {
                "original_event": _ROUTE_EVENT_VIEW,
                "new_event": _ROUTE_EVENT_VIEW,
                "target_session": _OBJ,
                "stopped_previous": _BOOL,
                "learning_tag": _STR,
            },
            ["original_event", "new_event", "target_session", "stopped_previous", "learning_tag"],
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "session_routing.recall",
        "POST",
        "/api/v1/session_routing/recall",
        "Recall a routed session dispatch and stop the target turn.",
        "Recall a routed session dispatch and stop the target turn. Marks the routing event recalled and interrupts any active turn on the target Bot Session.",
        _object(
            {
                "event_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "reason": {"type": "string", "maxLength": 1000},
            },
            ["event_id"],
            closed=True,
        ),
        _object(
            {
                "event": _ROUTE_EVENT_VIEW,
                "stopped_target": _BOOL,
            },
            ["event", "stopped_target"],
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "session_routing.reassign_bot",
        "POST",
        "/api/v1/session_routing/reassign_bot",
        "Transfer a live Bot Session to another Bot while preserving visible chat history.",
        "Transfer a live Bot Session to another Bot while preserving visible chat history. Clears provider session state and populates a structured handoff brief for the new Bot.",
        _object(
            {
                "from_bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                "to_bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "handoff_summary": {"type": "string", "maxLength": 4000},
            },
            ["from_bot_id", "session_key", "to_bot_id"],
            closed=True,
        ),
        _object(
            {
                "session": _OBJ,
                "route_event": _ROUTE_EVENT_VIEW,
                "chat_session_id": _STR,
                "handoff_brief": _STR,
                "learning_tag": _STR,
            },
            ["session", "route_event", "chat_session_id", "handoff_brief", "learning_tag"],
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "session_routing.confirm_proposal",
        "POST",
        "/api/v1/session_routing/confirm_proposal",
        "Confirm and dispatch a pending routing disambiguation or escalation proposal.",
        "Confirm and dispatch a pending routing disambiguation or escalation proposal. Resolves or creates the selected target Bot Session and delivers the brief.",
        _object(
            {
                "event_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "to_bot_id": {"type": "string", "minLength": 1, "maxLength": 96},
                "target_session_key": {"type": "string", "minLength": 1, "maxLength": 256},
                "candidate_index": {"type": "integer", "minimum": 0, "maximum": 20},
                "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
                "project_id": {"type": ["string", "null"], "maxLength": 96},
            },
            ["event_id"],
            closed=True,
        ),
        _object(
            {
                "event": _ROUTE_EVENT_VIEW,
                "target_session": _OBJ,
                "correlation_id": _NULL_STR,
            },
            ["event", "target_session", "correlation_id"],
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


async def _validate_bot_active(bot_id: str) -> dict[str, Any]:
    bid = bot_id.strip()
    if bid == DEFAULT_MANAGER_ID:
        row = await db_managers.get_manager(bid)
        return dict(row) if row is not None else {"id": DEFAULT_MANAGER_ID, "name": "秘书", "enabled": True}
    row = await db_managers.get_manager(bid)
    if row is None:
        raise OpError(ErrorCode.NOT_FOUND, f"bot {bid!r} not found")
    archived_ids = await list_archived_manager_ids()
    if not row.get("enabled") or bid in archived_ids:
        raise OpError(ErrorCode.CONFLICT, f"bot {bid!r} is disabled or archived")
    return dict(row)


async def _stop_bot_session_best_effort(server, bot_id: str, session_key: str, *, via: str) -> bool:
    fleet = getattr(server, "_managers", None) if server is not None else None
    if fleet is None or not hasattr(fleet, "get"):
        return False
    agent = fleet.get(bot_id)
    if agent is None or not hasattr(agent, "stop_coordinator_session"):
        return False
    with contextlib.suppress(Exception):
        return bool(await agent.stop_coordinator_session(session_key, via=via))
    return False


async def _resolve_or_create_target_session(
    *,
    to_bot_id: str,
    target_session_key: str,
    title: str,
    project_id: str | None,
) -> tuple[dict[str, Any], str]:
    skey = (target_session_key or "new").strip() or "new"
    if project_id:
        proj = await db_projects.get_project(project_id)
        if proj is None:
            raise OpError(ErrorCode.NOT_FOUND, f"project {project_id!r} not found")
    if skey == "new":
        created = await db_bot_sessions.create_session(
            bot_id=to_bot_id,
            title=title or None,
            project_id=project_id,
        )
        return created, "new_session"
    existing = await db_bot_sessions.get_session(bot_id=to_bot_id, session_key=skey)
    if existing is None:
        raise OpError(ErrorCode.NOT_FOUND, f"bot session ({to_bot_id!r}, {skey!r}) not found")
    if existing.get("lifecycle_state") == "archived":
        restored = await db_bot_sessions.set_lifecycle_state(
            to_bot_id,
            skey,
            state="active",
            clear_auto_archive=True,
        )
        if restored is not None:
            existing = restored
    return existing, "existing_session"


def _build_visited_sessions(
    orig: dict[str, Any],
    *,
    to_bot_id: str,
    target_session_key: str,
) -> list[str]:
    visited: list[str] = []
    for item in orig.get("visited_sessions") or []:
        text = str(item).strip()
        if text and text not in visited:
            visited.append(text)
    src_bot = str(orig.get("source_bot_id") or "").strip()
    src_skey = str(orig.get("source_session_key") or "").strip()
    if src_bot and src_skey:
        src_marker = f"{src_bot}:{src_skey}"
        if src_marker not in visited:
            visited.append(src_marker)
    target_marker = f"{to_bot_id}:{target_session_key}"
    if target_marker not in visited:
        visited.append(target_marker)
    return visited


def _resolve_confirm_target(orig: dict[str, Any], arguments: dict[str, Any]) -> tuple[str, str, bool]:
    """Resolve ``(to_bot_id, target_session_key, explicit_selection)`` without mixing bot and session across candidates."""
    candidates = [c for c in (orig.get("candidates") or []) if isinstance(c, dict)]
    if "candidate_index" in arguments and arguments["candidate_index"] is not None:
        idx = int(arguments["candidate_index"])
        if idx < 0 or idx >= len(candidates):
            raise OpError(ErrorCode.INVALID, f"candidate_index {idx} is out of range (0..{max(0, len(candidates) - 1)})")
        chosen = candidates[idx]
        c_bot = str(chosen.get("to_bot_id") or "").strip()
        c_skey = str(chosen.get("target_session_key") or "new").strip() or "new"
        if not c_bot:
            raise OpError(ErrorCode.INVALID, f"candidate at index {idx} is missing to_bot_id")
        return c_bot, c_skey, True

    arg_bot = str(arguments.get("to_bot_id") or "").strip()
    arg_skey = str(arguments.get("target_session_key") or "").strip()

    if arg_bot and arg_skey:
        return arg_bot, arg_skey, True

    if arg_bot and not arg_skey:
        matching_keys: list[str] = []
        for cand in candidates:
            if str(cand.get("to_bot_id") or "").strip() == arg_bot:
                skey = str(cand.get("target_session_key") or "new").strip() or "new"
                if skey not in matching_keys:
                    matching_keys.append(skey)
        if len(matching_keys) == 1:
            return arg_bot, matching_keys[0], True
        if len(matching_keys) > 1:
            raise OpError(
                ErrorCode.INVALID,
                f"multiple candidate sessions match bot {arg_bot!r}; specify target_session_key or candidate_index",
            )
        if arg_bot == str(orig.get("to_bot_id") or "").strip():
            return arg_bot, str(orig.get("target_session_key") or "new").strip() or "new", True
        raise OpError(
            ErrorCode.INVALID,
            f"target_session_key is required when confirming bot {arg_bot!r} that is not a unique candidate",
        )

    first_cand = candidates[0] if candidates else {}
    default_bot = str(orig.get("to_bot_id") or first_cand.get("to_bot_id") or "").strip()
    if arg_skey and not arg_bot:
        if not default_bot:
            raise OpError(ErrorCode.INVALID, "to_bot_id is required to confirm proposal")
        return default_bot, arg_skey, True

    default_skey = str(
        orig.get("target_session_key")
        or first_cand.get("target_session_key")
        or "new"
    ).strip() or "new"
    if not default_bot:
        raise OpError(ErrorCode.INVALID, "to_bot_id is required to confirm proposal")
    return default_bot, default_skey, False


def _matches_settled_target(
    event: dict[str, Any],
    *,
    requested_bot_id: str,
    requested_session_key: str,
    explicit_selection: bool,
) -> bool:
    if not explicit_selection:
        return True
    if str(event.get("to_bot_id") or "").strip() != requested_bot_id:
        return False
    settled_skey = str(event.get("target_session_key") or "").strip()
    if requested_session_key == settled_skey:
        return True
    if requested_session_key == "new" and event.get("target_mode") == "new_session":
        return True
    return False


async def _deliver_routed_brief(
    server,
    *,
    target_session: dict[str, Any],
    event_id: str,
    text: str,
    hop_depth: int,
    visited_sessions: list[str],
    correlation_id: str | None = None,
) -> str:
    stable_corr = (correlation_id or "").strip() or f"route-{event_id}"
    if server is None:
        return stable_corr
    bot_id = str(target_session["bot_id"])
    skey = str(target_session["session_key"])
    route_context = {
        "route_event_id": event_id,
        "hop_depth": hop_depth,
        "visited_sessions": list(visited_sessions),
        "target_session_key": skey,
        "session_route": {
            "event_id": event_id,
            "to_bot_id": bot_id,
            "target_session_key": skey,
            "hop_depth": hop_depth,
        },
    }
    if hasattr(server, "_deliver_chat"):
        delivered = await sessions_domain._dispatch_root_session_message(
            server,
            session_row=target_session,
            text=text,
            message_id=stable_corr,
            route_context=route_context,
        )
        return str(delivered["correlation_id"])
    bus = getattr(server, "_bus", None)
    if bus is not None and hasattr(bus, "publish"):
        chat_sid = str(target_session["chat_session_id"])
        env = MessageEnvelope.create(
            source=channel_address("web", "channel-web"),
            target=manager_address(bot_id),
            message_type=MessageType.USER_MESSAGE,
            payload={
                "text": text,
                "channel_context": {"session_id": chat_sid, "chat_id": chat_sid},
            },
            correlation_id=stable_corr,
            metadata={
                "origin_channel_id": "channel-web",
                "target_session_key": skey,
                "route_event_id": event_id,
                "hop_depth": hop_depth,
                "visited_sessions": list(visited_sessions),
                "session_route": route_context["session_route"],
                "reply_route": {"session_id": chat_sid, "message_id": f"{stable_corr}:reply"},
            },
        )
        await bus.publish(env)
    return stable_corr


async def run(server, operation, arguments, principal, headers):
    del principal, headers
    op_id = operation.operation_id

    if op_id == "session_routing.events_list":
        try:
            events = await db_session_routing.list_route_events_for_session(
                bot_id=arguments.get("bot_id"),
                session_key=arguments.get("session_key"),
                state=arguments.get("state"),
                limit=int(arguments.get("limit") or 50),
            )
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        return {"events": events}

    if op_id == "session_routing.reroute":
        event_id = str(arguments["event_id"]).strip()
        to_bot_id = str(arguments["to_bot_id"]).strip()
        target_skey = str(arguments.get("target_session_key") or "new").strip() or "new"
        project_id = arguments.get("project_id")
        handoff_summary = str(arguments.get("handoff_summary") or "").strip()

        orig = await db_session_routing.get_route_event(event_id)
        if orig is None:
            raise OpError(ErrorCode.NOT_FOUND, f"route event {event_id!r} not found")
        if orig["state"] in ("recalled", "rerouted"):
            raise OpError(
                ErrorCode.CONFLICT,
                f"route event {event_id!r} is already {orig['state']} and cannot be rerouted",
            )
        await _validate_bot_active(to_bot_id)

        stopped_prev = False
        if orig["state"] == "routed":
            stopped_prev = await _stop_bot_session_best_effort(
                server,
                str(orig["to_bot_id"]),
                str(orig["target_session_key"]),
                via="session_reroute",
            )

        effective_project = project_id if "project_id" in arguments else orig.get("project_id")
        target_session, target_mode = await _resolve_or_create_target_session(
            to_bot_id=to_bot_id,
            target_session_key=target_skey,
            title=str(orig.get("subject") or ""),
            project_id=effective_project,
        )
        resolved_skey = str(target_session["session_key"])

        new_event_id = db_session_routing.new_route_event_id()
        brief_parts = [f"[MANUAL REROUTE #{new_event_id} from {orig['to_bot_id']}]"]
        if orig.get("subject"):
            brief_parts.append(f"Subject: {orig['subject']}")
        if handoff_summary:
            brief_parts.extend(["", "Handoff Summary:", handoff_summary])
        if orig.get("brief"):
            brief_parts.extend(["", str(orig["brief"])])
        deliver_text = "\n".join(brief_parts)

        visited = _build_visited_sessions(orig, to_bot_id=to_bot_id, target_session_key=resolved_skey)
        stable_corr = f"route-{new_event_id}"
        correlation_id = await _deliver_routed_brief(
            server,
            target_session=target_session,
            event_id=new_event_id,
            text=deliver_text,
            hop_depth=0,
            visited_sessions=visited,
            correlation_id=stable_corr,
        )

        new_event = await db_session_routing.create_route_event(
            event_id=new_event_id,
            source_bot_id=str(orig["source_bot_id"]),
            source_session_key=str(orig["source_session_key"]),
            source_message_id=orig.get("source_message_id"),
            from_bot_id=str(orig["to_bot_id"]),
            to_bot_id=to_bot_id,
            target_session_key=resolved_skey,
            target_mode=target_mode,
            route_kind="manual_reroute",
            confidence=1.0,
            hop_depth=0,
            visited_sessions=visited,
            project_id=target_session.get("project_id"),
            subject=str(orig.get("subject") or ""),
            brief=str(orig.get("brief") or ""),
            handoff_summary=handoff_summary or None,
            state="routed",
            correlation_id=correlation_id,
        )
        updated_orig = await db_session_routing.mark_route_event_state(
            event_id,
            state="rerouted",
            rerouted_to_event_id=new_event["id"],
            handoff_summary=handoff_summary or orig.get("handoff_summary"),
        )
        learning_tag = f"routing_correction:{orig['to_bot_id']}->{to_bot_id}"
        await db_session_routing.record_routing_correction_learning(
            from_bot_id=str(orig["to_bot_id"]),
            to_bot_id=to_bot_id,
            subject=str(orig.get("subject") or ""),
            reason=handoff_summary or f"Operator rerouted event {event_id}",
            session_key=resolved_skey,
            project_id=target_session.get("project_id"),
        )
        return {
            "original_event": updated_orig or orig,
            "new_event": new_event,
            "target_session": target_session,
            "stopped_previous": stopped_prev,
            "learning_tag": learning_tag,
        }

    if op_id == "session_routing.recall":
        event_id = str(arguments["event_id"]).strip()
        reason = str(arguments.get("reason") or "").strip() or None
        orig = await db_session_routing.get_route_event(event_id)
        if orig is None:
            raise OpError(ErrorCode.NOT_FOUND, f"route event {event_id!r} not found")
        if orig["state"] == "recalled":
            raise OpError(ErrorCode.CONFLICT, f"route event {event_id!r} is already recalled")

        stopped_target = False
        if orig["state"] == "routed":
            stopped_target = await _stop_bot_session_best_effort(
                server,
                str(orig["to_bot_id"]),
                str(orig["target_session_key"]),
                via="session_recall",
            )
        updated = await db_session_routing.mark_route_event_state(
            event_id,
            state="recalled",
            handoff_summary=reason or orig.get("handoff_summary"),
        )
        return {
            "event": updated or orig,
            "stopped_target": stopped_target,
        }

    if op_id == "session_routing.reassign_bot":
        from_bot_id = str(arguments["from_bot_id"]).strip()
        session_key = str(arguments["session_key"]).strip()
        to_bot_id = str(arguments["to_bot_id"]).strip()
        handoff_summary = str(arguments.get("handoff_summary") or "").strip() or None

        if from_bot_id == to_bot_id:
            raise OpError(ErrorCode.INVALID, "to_bot_id must differ from from_bot_id")
        await _validate_bot_active(to_bot_id)
        await _stop_bot_session_best_effort(server, from_bot_id, session_key, via="session_reassign")

        try:
            res = await db_session_routing.reassign_session_owner(
                from_bot_id=from_bot_id,
                session_key=session_key,
                to_bot_id=to_bot_id,
                handoff_summary=handoff_summary,
            )
        except LookupError as exc:
            raise OpError(ErrorCode.NOT_FOUND, str(exc)) from None
        except ValueError as exc:
            raise OpError(ErrorCode.CONFLICT, str(exc)) from None

        return {
            "session": res["session"],
            "route_event": res["route_event"],
            "chat_session_id": res["chat_session_id"],
            "handoff_brief": res["handoff_brief"],
            "learning_tag": res["learning_tag"],
        }

    if op_id == "session_routing.confirm_proposal":
        event_id = str(arguments["event_id"]).strip()
        orig = await db_session_routing.get_route_event(event_id)
        if orig is None:
            raise OpError(ErrorCode.NOT_FOUND, f"route event {event_id!r} not found")

        to_bot_id, target_skey, explicit_selection = _resolve_confirm_target(orig, arguments)

        async def _replay_settled(settled: dict[str, Any]) -> dict[str, Any]:
            if _matches_settled_target(
                settled,
                requested_bot_id=to_bot_id,
                requested_session_key=target_skey,
                explicit_selection=explicit_selection,
            ):
                settled_session = await db_bot_sessions.get_session(
                    bot_id=str(settled["to_bot_id"]),
                    session_key=str(settled["target_session_key"]),
                )
                if settled_session is not None:
                    return {
                        "event": settled,
                        "target_session": settled_session,
                        "correlation_id": settled.get("correlation_id"),
                    }
            raise OpError(
                ErrorCode.CONFLICT,
                f"route event {event_id!r} was already confirmed to "
                f"{settled['to_bot_id']}:{settled['target_session_key']}",
            )

        if orig["state"] == "routed":
            return await _replay_settled(orig)
        if orig["state"] not in ("proposed", "needs_you"):
            raise OpError(
                ErrorCode.CONFLICT,
                f"route event {event_id!r} has state {orig['state']!r}; only proposed or needs_you events can be confirmed",
            )

        await _validate_bot_active(to_bot_id)
        effective_project = arguments.get("project_id") if "project_id" in arguments else orig.get("project_id")
        if effective_project:
            proj = await db_projects.get_project(str(effective_project))
            if proj is None:
                raise OpError(ErrorCode.NOT_FOUND, f"project {effective_project!r} not found")
        if target_skey != "new":
            existing_check = await db_bot_sessions.get_session(bot_id=to_bot_id, session_key=target_skey)
            if existing_check is None:
                raise OpError(ErrorCode.NOT_FOUND, f"bot session ({to_bot_id!r}, {target_skey!r}) not found")

        stable_corr = f"route-{event_id}"
        initial_mode = "new_session" if target_skey == "new" else "existing_session"
        claimed = await db_session_routing.claim_route_event_for_confirm(
            event_id,
            to_bot_id=to_bot_id,
            target_session_key=target_skey,
            target_mode=initial_mode,
            correlation_id=stable_corr,
        )
        if claimed is None:
            current = await db_session_routing.get_route_event(event_id)
            if current is not None and current["state"] == "routed":
                return await _replay_settled(current)
            raise OpError(
                ErrorCode.CONFLICT,
                f"route event {event_id!r} is already being confirmed or has changed state",
            )

        pinned_skey: str | None = None
        pinned_mode: str | None = None
        try:
            target_session, target_mode = await _resolve_or_create_target_session(
                to_bot_id=to_bot_id,
                target_session_key=target_skey,
                title=str(orig.get("subject") or ""),
                project_id=effective_project,
            )
            if str(target_session.get("bot_id") or "") != to_bot_id:
                raise OpError(
                    ErrorCode.CONFLICT,
                    f"resolved session bot {target_session.get('bot_id')!r} does not match requested bot {to_bot_id!r}",
                )
            resolved_skey = str(target_session["session_key"])
            pinned_skey = resolved_skey
            pinned_mode = target_mode
            visited = _build_visited_sessions(orig, to_bot_id=to_bot_id, target_session_key=resolved_skey)

            deliver_parts = [f"[CONFIRMED ROUTE #{event_id}]"]
            if orig.get("subject"):
                deliver_parts.append(f"Subject: {orig['subject']}")
            if orig.get("handoff_summary"):
                deliver_parts.extend(["", "Handoff Summary:", str(orig["handoff_summary"])])
            if orig.get("brief"):
                deliver_parts.extend(["", str(orig["brief"])])
            deliver_text = "\n".join(deliver_parts)

            correlation_id = await _deliver_routed_brief(
                server,
                target_session=target_session,
                event_id=event_id,
                text=deliver_text,
                hop_depth=0,
                visited_sessions=visited,
                correlation_id=stable_corr,
            )
            updated = await db_session_routing.finalize_route_event_delivery(
                event_id,
                correlation_id=stable_corr,
                to_bot_id=to_bot_id,
                target_session_key=resolved_skey,
                target_mode=target_mode,
                visited_sessions=visited,
            )
            if updated is None:
                updated = await db_session_routing.mark_route_event_state(
                    event_id,
                    state="routed",
                    to_bot_id=to_bot_id,
                    target_session_key=resolved_skey,
                    target_mode=target_mode,
                    correlation_id=correlation_id,
                    visited_sessions=visited,
                )
            return {
                "event": updated or claimed,
                "target_session": target_session,
                "correlation_id": correlation_id,
            }
        except Exception:
            with contextlib.suppress(Exception):
                await db_session_routing.release_route_event_claim(
                    event_id,
                    correlation_id=stable_corr,
                    target_session_key=pinned_skey,
                    target_mode=pinned_mode,
                )
            raise

    raise OpError(ErrorCode.INVALID, f"unknown session_routing operation: {op_id}")
