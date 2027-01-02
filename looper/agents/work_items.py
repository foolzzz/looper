"""Unified Work Items service: state machine, Needs You validation, Waiting wake binding, and bridges.

Implements Track A of RFC M1 (v2.16.0):
- Default-off switch ``work_items.enabled`` (``false`` by default) ensuring zero drift
  for existing installations when disabled.
- Strict state machine transitions with optimistic locking (``expected_version`` -> 409).
- Deterministic human-readability validation for ``needs_you`` ``asks[]`` and ``answers[]``.
- Mandatory wake source binding for ``waiting`` items with 72-hour default fallback ``wake_at``.
- Bidirectional bridge & deduplication with ``UserGate`` and ``CompletionLedger``.
- SSE event emission (``work_item.updated``, ``work_item.needs_you``) via ``Broadcaster``.
- Owner wakeup (Live Worker ``send_to_worker`` or Manager ``MessageBus``) upon answer/wake.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import ledger as db_ledger
from ..db import system_settings as db_settings
from ..db import work_items as db_work_items
from . import work_items_validator as validator
from .message import AgentAddress, MessageEnvelope, MessageType, manager_address

logger = logging.getLogger(__name__)

ENABLED_KEY = "work_items.enabled"
DEFAULT_ENABLED = False
DEFAULT_WAITING_HOURS = 72

ALLOWED_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "planned": frozenset({"in_progress", "waiting", "needs_you", "done", "cancelled"}),
    "in_progress": frozenset({"waiting", "needs_you", "done", "cancelled", "planned"}),
    "waiting": frozenset({"in_progress", "needs_you", "done", "cancelled"}),
    "needs_you": frozenset({"in_progress", "waiting", "done", "cancelled"}),
    "done": frozenset({"in_progress"}),
    "cancelled": frozenset({"planned"}),
}

_ALLOWED_ANSWER_NEXT_STATUSES = frozenset({"in_progress", "done", "cancelled"})


def is_enabled_value(raw: str | None) -> bool:
    return DEFAULT_ENABLED if raw is None else raw.strip().lower() == "true"


async def enabled(*, pool=None) -> bool:
    """Whether Work Items convergence is enabled (defaults to False)."""
    settings = await db_settings.get_settings([ENABLED_KEY], pool=pool)
    return is_enabled_value(settings.get(ENABLED_KEY))


async def set_enabled(value: bool | None, *, pool=None) -> dict[str, bool]:
    if value is not None and not isinstance(value, bool):
        raise ValueError("enabled must be true, false, or null")
    await db_settings.put_settings(
        {ENABLED_KEY: None if value is None else str(value).lower()},
        pool=pool,
    )
    return {"enabled": await enabled(pool=pool)}


def _parse_datetime(raw: Any, *, field_name: str) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    raise db_work_items.WorkItemValidationError(
        f"{field_name} must be a valid ISO-8601 timestamp",
        reason=f"invalid_{field_name}",
    )


def _validate_title_summary(title: str | None, summary: str | None) -> tuple[str | None, str | None]:
    clean_title = None
    if title is not None:
        clean_title = str(title).strip()
        if not clean_title or len(clean_title) > 200:
            raise db_work_items.WorkItemValidationError(
                "title must be between 1 and 200 characters",
                reason="invalid_title",
            )
    clean_summary = None
    if summary is not None:
        clean_summary = str(summary)
        if len(clean_summary) > 2000:
            raise db_work_items.WorkItemValidationError(
                "summary must be at most 2000 characters",
                reason="invalid_summary",
            )
    return clean_title, clean_summary


async def _validate_waiting_binding(
    *,
    wake_source_kind: str | None,
    wake_source_id: str | None,
    wake_at: datetime | None,
    pool=None,
) -> tuple[str, str | None, datetime]:
    if not wake_source_kind or wake_source_kind not in db_work_items.VALID_WAKE_SOURCE_KINDS:
        raise db_work_items.WorkItemValidationError(
            "waiting status requires wake_source_kind (automation, watch, webhook, or timer)",
            reason="wake_source_required",
        )
    clean_source_id = str(wake_source_id).strip() if wake_source_id else None
    if wake_source_kind == "timer":
        if wake_at is None:
            raise db_work_items.WorkItemValidationError(
                "timer waiting status requires an explicit wake_at timestamp",
                reason="wake_at_required",
            )
        return "timer", clean_source_id, wake_at

    if not clean_source_id:
        raise db_work_items.WorkItemValidationError(
            f"wake_source_kind={wake_source_kind!r} requires wake_source_id",
            reason="wake_source_id_required",
        )
    active = await db_work_items.check_wake_source_active(
        wake_source_kind,
        clean_source_id,
        pool=pool,
    )
    if not active:
        raise db_work_items.WorkItemValidationError(
            f"wake source {wake_source_kind}:{clean_source_id} does not exist or is not active",
            reason="wake_source_not_active",
        )
    resolved_wake_at = wake_at or (datetime.now(timezone.utc) + timedelta(hours=DEFAULT_WAITING_HOURS))
    return wake_source_kind, clean_source_id, resolved_wake_at


async def emit_work_item_sse(
    broadcaster: Any,
    item: Mapping[str, Any],
    *,
    pool=None,
) -> None:
    """Publish ``work_item.updated`` (and ``work_item.needs_you`` when applicable)."""
    if broadcaster is None or not hasattr(broadcaster, "publish_topic"):
        return
    needs_you_count: int | None
    try:
        needs_you_count = await db_work_items.count_needs_you(pool=pool)
    except Exception:
        logger.debug("work_items: failed to count needs_you for SSE", exc_info=True)
        needs_you_count = None

    try:
        broadcaster.publish_topic(
            "work_item.updated",
            {
                "item_id": item["item_id"],
                "status": item["status"],
                "version": item["version"],
                "manager_id": item["manager_id"],
                "title": item["title"],
                "needs_you_count": needs_you_count,
            },
        )
        from .v1_domains.dashboard import (
            publish_task_board_updated,
            resolve_work_item_board_projection,
        )

        projection = await resolve_work_item_board_projection(item, pool=pool)
        publish_task_board_updated(
            broadcaster,
            task_id=projection["task_id"],
            work_item_id=projection["work_item_id"],
            next_column=projection["next_column"],
            needs_you_count=needs_you_count,
            active_worker_count=projection["active_worker_count"],
        )
        if item["status"] == "needs_you":
            broadcaster.publish_topic(
                "work_item.needs_you",
                {
                    "item_id": item["item_id"],
                    "title": item["title"],
                    "manager_id": item["manager_id"],
                    "asks_count": len(item.get("asks") or []),
                    "needs_you_since": item.get("needs_you_since"),
                },
            )
    except Exception:
        logger.warning("work_items: failed to publish SSE event for %s", item.get("item_id"), exc_info=True)


async def wake_work_item_owner_detailed(
    item: Mapping[str, Any],
    *,
    reason: str,
    answers: Sequence[Mapping[str, Any]] | None = None,
    live_workers: Any = None,
    bus: Any = None,
    pool=None,
) -> tuple[bool, str]:
    """Wake the Live Worker or Manager session bound to ``item``.

    Returns ``(ok, outcome)`` where ``outcome`` is one of ``"live_worker"``,
    ``"manager_session"``, ``"unbound"``, or ``"failed"``.
    """
    dispatch_id = str(item.get("worker_dispatch_id") or "").strip() or None
    session_key = str(item.get("session_key") or "").strip() or None
    manager_id = str(item.get("manager_id") or "manager")

    if not dispatch_id and not session_key:
        return False, "unbound"

    if answers is not None:
        summary_lines = [f"[WorkItem Answered] {item['title']}"]
        for ans in answers:
            sel = ", ".join(ans.get("selected") or [])
            ft = str(ans.get("free_text") or "").strip()
            part = " | ".join(p for p in (sel, ft) if p)
            summary_lines.append(f"- {ans['ask_id']}: {part}")
        wake_text = "\n".join(summary_lines)
    else:
        wake_text = (
            f"[WorkItem Wake] {item['title']} ({reason}). "
            "Please review current state and continue or escalate if human input is needed."
        )

    if dispatch_id and live_workers is not None and hasattr(live_workers, "send_to_worker"):
        try:
            task_id = str(item.get("task_id") or "").strip() or None
            if task_id is None:
                from ..db import live_workers as db_live_workers

                dispatch = await db_live_workers.get_dispatch(str(dispatch_id), pool=pool)
                if dispatch is not None:
                    task_id = str(dispatch.get("task_id") or "").strip() or None
            if not task_id:
                raise LookupError(f"live worker dispatch {dispatch_id!r} not found or has no task_id")
            await live_workers.send_to_worker(
                task_id=task_id,
                to=str(dispatch_id),
                body=wake_text,
                kind="instruct",
                delivery="steer",
            )
            return True, "live_worker"
        except Exception:
            logger.info(
                "work_items: live worker %s unavailable for wakeup; falling back to manager session",
                dispatch_id,
                exc_info=True,
            )

    if session_key and bus is not None and hasattr(bus, "publish"):
        try:
            clean_session_key = session_key
            is_operator_thread = clean_session_key.startswith("op-")
            payload: dict[str, Any] = {
                "kind": "work_item_wakeup",
                "item_id": item["item_id"],
                "session_key": clean_session_key,
                "reason": reason,
                "text": wake_text,
                "answers": list(answers) if answers is not None else [],
            }
            if is_operator_thread:
                payload["channel_context"] = {
                    "chat_id": clean_session_key,
                    "session_id": clean_session_key,
                }
            envelope = MessageEnvelope.create(
                correlation_id=str(item["item_id"]),
                source=AgentAddress(
                    agent_type="channel" if is_operator_thread else "system",
                    agent_id="work_items",
                    channel="web" if is_operator_thread else "system",
                ),
                target=manager_address(manager_id),
                message_type=MessageType.USER_MESSAGE,
                payload=payload,
                metadata={
                    "target_session_key": clean_session_key,
                    "work_item_wakeup": {
                        "item_id": item["item_id"],
                        "session_key": clean_session_key,
                        "reason": reason,
                    },
                },
            )
            await bus.publish(envelope)
            return True, "manager_session"
        except Exception:
            logger.warning(
                "work_items: failed to wake manager session %s for %s",
                session_key,
                item["item_id"],
                exc_info=True,
            )
            return False, "failed"
    return False, "failed"


async def wake_work_item_owner(
    item: Mapping[str, Any],
    *,
    reason: str,
    answers: Sequence[Mapping[str, Any]] | None = None,
    live_workers: Any = None,
    bus: Any = None,
    pool=None,
) -> bool:
    """Wake the Live Worker or Manager session bound to ``item``."""
    ok, _ = await wake_work_item_owner_detailed(
        item,
        reason=reason,
        answers=answers,
        live_workers=live_workers,
        bus=bus,
        pool=pool,
    )
    return ok


async def create_work_item(
    *,
    title: str,
    summary: str = "",
    status: str = "planned",
    priority: str = "normal",
    manager_id: str = "manager",
    project_id: str | None = None,
    session_key: str | None = None,
    worker_dispatch_id: str | None = None,
    source_kind: str | None = None,
    source_ref: str | None = None,
    asks: Sequence[Mapping[str, Any]] | None = None,
    wake_source_kind: str | None = None,
    wake_source_id: str | None = None,
    wake_at: Any = None,
    wake_reason: str = "",
    links: Sequence[Mapping[str, Any]] = (),
    created_by: str = "system",
    actor_kind: str = "user",
    actor_id: str = "operator",
    via: str = "api",
    idempotent_source: bool = False,
    broadcaster: Any = None,
    pool=None,
) -> tuple[dict[str, Any], bool]:
    clean_title, clean_summary = _validate_title_summary(title, summary)
    assert clean_title is not None and clean_summary is not None

    if status not in db_work_items.VALID_STATUSES:
        raise db_work_items.WorkItemValidationError(f"invalid status: {status!r}", reason="invalid_status")
    if priority not in db_work_items.VALID_PRIORITIES:
        raise db_work_items.WorkItemValidationError(f"invalid priority: {priority!r}", reason="invalid_priority")
    if (source_kind is None) != (source_ref is None):
        raise db_work_items.WorkItemValidationError(
            "source_kind and source_ref must both be provided or both omitted",
            reason="invalid_source_pair",
        )
    if source_kind is not None and source_kind not in db_work_items.VALID_SOURCE_KINDS:
        raise db_work_items.WorkItemValidationError(f"invalid source_kind: {source_kind!r}", reason="invalid_source")

    norm_asks: list[dict[str, Any]] = []
    if asks is not None and len(asks) > 0:
        norm_asks = validator.validate_needs_you_asks(asks)
    elif status == "needs_you":
        norm_asks = validator.validate_needs_you_asks(asks)

    parsed_wake_at = _parse_datetime(wake_at, field_name="wake_at")
    resolved_wake_kind: str | None = wake_source_kind
    resolved_wake_id: str | None = wake_source_id
    resolved_wake_at: datetime | None = parsed_wake_at
    if status == "waiting":
        resolved_wake_kind, resolved_wake_id, resolved_wake_at = await _validate_waiting_binding(
            wake_source_kind=wake_source_kind,
            wake_source_id=wake_source_id,
            wake_at=parsed_wake_at,
            pool=pool,
        )

    for link in links:
        if not isinstance(link, Mapping):
            raise db_work_items.WorkItemValidationError("each link must be an object", reason="invalid_link")
        if link.get("target_kind") not in db_work_items.VALID_TARGET_KINDS:
            raise db_work_items.WorkItemValidationError(
                f"invalid link target_kind: {link.get('target_kind')!r}",
                reason="invalid_link",
            )
        if not str(link.get("target_ref") or "").strip():
            raise db_work_items.WorkItemValidationError("link target_ref is required", reason="invalid_link")
        rel = str(link.get("relation") or "related")
        if rel not in db_work_items.VALID_RELATIONS:
            raise db_work_items.WorkItemValidationError(f"invalid link relation: {rel!r}", reason="invalid_link")

    item, created = await db_work_items.create_item(
        title=clean_title,
        summary=clean_summary,
        status=status,
        priority=priority,
        manager_id=manager_id,
        project_id=project_id,
        session_key=session_key,
        worker_dispatch_id=worker_dispatch_id,
        source_kind=source_kind,
        source_ref=str(source_ref).strip() if source_ref is not None else None,
        asks=norm_asks,
        wake_source_kind=resolved_wake_kind,
        wake_source_id=resolved_wake_id,
        wake_at=resolved_wake_at,
        wake_reason=str(wake_reason or ""),
        links=links,
        created_by=created_by,
        actor_kind=actor_kind,
        actor_id=actor_id,
        via=via,
        idempotent_source=idempotent_source,
        pool=pool,
    )
    await emit_work_item_sse(broadcaster, item, pool=pool)
    return item, created


async def update_work_item(
    item_id: str,
    *,
    expected_version: int | None = None,
    title: str | None = None,
    summary: str | None = None,
    priority: str | None = None,
    asks: Sequence[Mapping[str, Any]] | None = None,
    wake_at: Any = None,
    actor_kind: str = "user",
    actor_id: str = "operator",
    via: str = "api",
    broadcaster: Any = None,
    pool=None,
) -> dict[str, Any]:
    clean_title, clean_summary = _validate_title_summary(title, summary)
    if priority is not None and priority not in db_work_items.VALID_PRIORITIES:
        raise db_work_items.WorkItemValidationError(f"invalid priority: {priority!r}", reason="invalid_priority")
    norm_asks: list[dict[str, Any]] | None = None
    if asks is not None:
        norm_asks = validator.validate_needs_you_asks(asks)
    parsed_wake_at = _parse_datetime(wake_at, field_name="wake_at")

    item = await db_work_items.update_item(
        item_id,
        expected_version=expected_version,
        title=clean_title,
        summary=clean_summary,
        priority=priority,
        asks=norm_asks,
        wake_at=parsed_wake_at,
        actor_kind=actor_kind,
        actor_id=actor_id,
        via=via,
        pool=pool,
    )
    await emit_work_item_sse(broadcaster, item, pool=pool)
    return item


async def set_work_item_status(
    item_id: str,
    status: str,
    *,
    expected_version: int | None = None,
    asks: Sequence[Mapping[str, Any]] | None = None,
    wake_source_kind: str | None = None,
    wake_source_id: str | None = None,
    wake_at: Any = None,
    wake_reason: str | None = None,
    note: str = "",
    reopen: bool = False,
    actor_kind: str = "user",
    actor_id: str = "operator",
    via: str = "api",
    broadcaster: Any = None,
    pool=None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if status not in db_work_items.VALID_STATUSES:
        raise db_work_items.WorkItemValidationError(f"invalid status: {status!r}", reason="invalid_status")

    existing_res = await db_work_items.get_item(item_id, pool=pool)
    current = existing_res["item"]
    cur_status = current["status"]

    if cur_status != status:
        allowed = ALLOWED_TRANSITIONS.get(cur_status, frozenset())
        if status not in allowed:
            raise db_work_items.WorkItemConflict(
                f"transition from {cur_status!r} to {status!r} is not allowed",
                reason="invalid_transition",
                current_version=current["version"],
                current_status=cur_status,
            )
        if cur_status in db_work_items.TERMINAL_STATUSES and not reopen:
            raise db_work_items.WorkItemConflict(
                f"work item in terminal status {cur_status!r} requires explicit reopen=true to transition to {status!r}",
                reason="terminal_requires_reopen",
                current_version=current["version"],
                current_status=cur_status,
            )

    norm_asks: list[dict[str, Any]] | None = None
    if status == "needs_you":
        candidate_asks = asks if asks is not None else current.get("asks")
        norm_asks = validator.validate_needs_you_asks(candidate_asks)
    elif asks is not None:
        norm_asks = validator.validate_needs_you_asks(asks)

    parsed_wake_at = _parse_datetime(wake_at, field_name="wake_at")
    resolved_wake_kind: str | None = wake_source_kind
    resolved_wake_id: str | None = wake_source_id
    resolved_wake_at: datetime | None = parsed_wake_at
    if status == "waiting":
        resolved_wake_kind, resolved_wake_id, resolved_wake_at = await _validate_waiting_binding(
            wake_source_kind=wake_source_kind,
            wake_source_id=wake_source_id,
            wake_at=parsed_wake_at,
            pool=pool,
        )

    effective_expected_version = expected_version if expected_version is not None else int(current["version"])

    item, event = await db_work_items.set_status(
        item_id,
        status,
        expected_version=effective_expected_version,
        asks=norm_asks,
        wake_source_kind=resolved_wake_kind,
        wake_source_id=resolved_wake_id,
        wake_at=resolved_wake_at,
        wake_reason=wake_reason,
        note=note,
        reopen=reopen,
        allowed_transitions=ALLOWED_TRANSITIONS,
        actor_kind=actor_kind,
        actor_id=actor_id,
        via=via,
        pool=pool,
    )
    if status in db_work_items.TERMINAL_STATUSES:
        await _sync_terminal_to_source(item, resolution=note, pool=pool)
    await emit_work_item_sse(broadcaster, item, pool=pool)
    return item, event


async def answer_work_item(
    item_id: str,
    answers: Sequence[Mapping[str, Any]],
    *,
    expected_version: int | None = None,
    next_status: str = "in_progress",
    via: str = "api",
    actor_kind: str = "user",
    actor_id: str = "operator",
    broadcaster: Any = None,
    live_workers: Any = None,
    bus: Any = None,
    pool=None,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    if next_status not in _ALLOWED_ANSWER_NEXT_STATUSES:
        raise db_work_items.WorkItemValidationError(
            f"next_status must be one of {sorted(_ALLOWED_ANSWER_NEXT_STATUSES)}",
            reason="invalid_next_status",
        )
    existing_res = await db_work_items.get_item(item_id, pool=pool)
    current = existing_res["item"]
    if current["status"] != "needs_you":
        raise db_work_items.WorkItemConflict(
            f"work item {item_id} is in status {current['status']!r}, expected 'needs_you'",
            reason="not_needs_you",
            current_version=current["version"],
            current_status=current["status"],
        )
    norm_answers = validator.validate_needs_you_answers(current.get("asks") or [], answers)
    effective_expected_version = expected_version if expected_version is not None else int(current["version"])

    gate_sync_result: dict[str, Any] = {}

    def _validate_locked_answers(locked_asks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        try:
            return validator.validate_needs_you_answers(locked_asks, answers)
        except validator.NeedsYouValidationError as exc:
            raise db_work_items.WorkItemConflict(
                f"work item asks changed before answer could be applied: {exc}",
                reason="asks_changed",
                current_asks=locked_asks,
            ) from None

    async def _sync_user_gate_in_tx(
        conn: Any,
        locked_item: dict[str, Any],
        resolved_answers: list[dict[str, Any]],
    ) -> None:
        if locked_item.get("source_kind") != "user_gate" or not locked_item.get("source_ref"):
            return
        step_id = str(locked_item["source_ref"]).strip()
        if not step_id:
            return
        from ..db import user_gates as db_user_gates

        reply_text = _format_gate_reply_text(resolved_answers)
        outcome = await db_user_gates.add_user_message_by_step_id_in_conn(
            conn,
            step_id,
            {"text": reply_text, "kind": "message", "via": via, "from_operator": True},
        )
        status_code = outcome["status"]
        if status_code == "not_found":
            raise db_work_items.WorkItemConflict(
                f"linked user gate {step_id!r} not found",
                reason="source_gate_not_found",
                current_version=int(locked_item["version"]),
                current_status=str(locked_item["status"]),
                current_asks=list(locked_item.get("asks") or []),
            )
        if status_code in ("closed", "task_completed"):
            gate_state = str(outcome.get("gate_state") or "closed")
            raise db_work_items.WorkItemConflict(
                f"linked user gate {step_id!r} is {gate_state} and cannot accept answers",
                reason="source_gate_closed",
                current_version=int(locked_item["version"]),
                current_status=str(locked_item["status"]),
                current_asks=list(locked_item.get("asks") or []),
            )
        gate_sync_result.update(outcome)

    item, event = await db_work_items.answer_item(
        item_id,
        norm_answers,
        expected_version=effective_expected_version,
        validate_answers=_validate_locked_answers,
        on_locked_conn=_sync_user_gate_in_tx,
        next_status=next_status,
        actor_kind=actor_kind,
        actor_id=actor_id,
        via=via,
        pool=pool,
    )

    if gate_sync_result.get("status") == "added":
        await _notify_user_gate_after_commit(gate_sync_result, bus=bus)
    if next_status in db_work_items.TERMINAL_STATUSES:
        await _sync_terminal_to_source(item, resolution="answered", pool=pool)

    woke = await wake_work_item_owner(
        item,
        reason="answered",
        answers=norm_answers,
        live_workers=live_workers,
        bus=bus,
        pool=pool,
    )
    await emit_work_item_sse(broadcaster, item, pool=pool)
    return item, event, woke


async def done_work_item(
    item_id: str,
    *,
    expected_version: int | None = None,
    resolution: str = "",
    actor_kind: str = "user",
    actor_id: str = "operator",
    via: str = "api",
    broadcaster: Any = None,
    pool=None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    return await set_work_item_status(
        item_id,
        "done",
        expected_version=expected_version,
        note=resolution,
        actor_kind=actor_kind,
        actor_id=actor_id,
        via=via,
        broadcaster=broadcaster,
        pool=pool,
    )


async def cancel_work_item(
    item_id: str,
    *,
    expected_version: int | None = None,
    reason: str = "",
    actor_kind: str = "user",
    actor_id: str = "operator",
    via: str = "api",
    broadcaster: Any = None,
    pool=None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    return await set_work_item_status(
        item_id,
        "cancelled",
        expected_version=expected_version,
        note=reason,
        actor_kind=actor_kind,
        actor_id=actor_id,
        via=via,
        broadcaster=broadcaster,
        pool=pool,
    )


# --- Bidirectional bridges: UserGate & CompletionLedger ---


async def upsert_from_user_gate(
    *,
    step_id: str,
    task_id: str,
    topic: str,
    agenda: Sequence[Mapping[str, Any]] = (),
    manager_id: str = "manager",
    project_id: str | None = None,
    session_key: str | None = None,
    broadcaster: Any = None,
    pool=None,
) -> tuple[dict[str, Any], bool]:
    """Idempotently mirror an open UserGate into a ``needs_you`` Work Item."""
    asks: list[dict[str, Any]] = []
    open_agenda = [a for a in agenda if isinstance(a, Mapping) and a.get("status", "open") == "open"]
    for idx, entry in enumerate(open_agenda[: validator.MAX_ASKS]):
        raw_q = str(entry.get("question") or entry.get("topic") or topic)
        question = validator.sanitize_human_question(raw_q)
        raw_opts = entry.get("options") or []
        opts: list[dict[str, Any]] = []
        for oidx, opt in enumerate(raw_opts[: validator.MAX_OPTIONS]):
            if isinstance(opt, Mapping):
                label_text = validator.sanitize_human_question(
                    str(opt.get("label") or opt.get("text") or f"选项 {oidx + 1}"),
                    fallback=f"选项 {oidx + 1}",
                )[: validator.MAX_OPTION_LABEL_CHARS]
            else:
                label_text = validator.sanitize_human_question(
                    str(opt),
                    fallback=f"选项 {oidx + 1}",
                )[: validator.MAX_OPTION_LABEL_CHARS]
            opts.append({"key": f"opt_{oidx + 1}", "label": label_text})
        asks.append({
            "id": f"q{idx + 1}",
            "question": question,
            "options": opts,
            "recommended_index": 0 if opts else None,
            "multi_select": False,
            "allow_free_text": True,
        })
    if not asks:
        asks.append({
            "id": "q1",
            "question": validator.sanitize_human_question(topic),
            "options": [],
            "recommended_index": None,
            "multi_select": False,
            "allow_free_text": True,
        })

    clean_title = validator.sanitize_human_question(topic, fallback="任务关卡等待确认")[:200]
    return await create_work_item(
        title=clean_title,
        summary="",
        status="needs_you",
        priority="high",
        manager_id=manager_id,
        project_id=project_id,
        session_key=session_key,
        source_kind="user_gate",
        source_ref=step_id,
        asks=asks,
        links=[
            {"target_kind": "user_gate", "target_ref": step_id, "relation": "owns"},
            {"target_kind": "task", "target_ref": task_id, "relation": "blocks"},
        ],
        created_by="user_gate_bridge",
        actor_kind="system",
        actor_id="user_gate_bridge",
        via="system",
        idempotent_source=True,
        broadcaster=broadcaster,
        pool=pool,
    )


async def sync_user_gate_closed(
    step_id: str,
    *,
    gate_state: str,
    broadcaster: Any = None,
    pool=None,
) -> dict[str, Any] | None:
    """When a UserGate closes directly, advance its mirrored Work Item to done/cancelled."""
    existing = await db_work_items.find_active_by_source("user_gate", step_id, pool=pool)
    if existing is None:
        return None
    target = "done" if gate_state == "passed" else "cancelled"
    item, _ = await set_work_item_status(
        existing["item_id"],
        target,
        note=f"user_gate closed with state={gate_state}",
        actor_kind="system",
        actor_id="user_gate_bridge",
        via="system",
        broadcaster=broadcaster,
        pool=pool,
    )
    return item


async def upsert_from_ledger(
    *,
    ledger_ref: str,
    title: str,
    summary: str = "",
    needs_decision: bool = True,
    manager_id: str = "manager",
    project_id: str | None = None,
    broadcaster: Any = None,
    pool=None,
) -> tuple[dict[str, Any], bool]:
    """Idempotently mirror an open CompletionLedger entry into a Work Item."""
    clean_title = validator.sanitize_human_question(title, fallback="账本待确认事项")[:200]
    asks = (
        [{
            "id": "q1",
            "question": validator.sanitize_human_question(title, fallback="请确认此账本事项的处理方式？"),
            "options": [
                {"key": "confirm", "label": "确认完成"},
                {"key": "defer", "label": "稍后处理"},
            ],
            "recommended_index": 0,
            "multi_select": False,
            "allow_free_text": True,
        }]
        if needs_decision
        else []
    )
    return await create_work_item(
        title=clean_title,
        summary=summary[:2000],
        status="needs_you" if needs_decision else "planned",
        priority="normal",
        manager_id=manager_id,
        project_id=project_id,
        source_kind="ledger",
        source_ref=ledger_ref,
        asks=asks,
        links=[{"target_kind": "ledger", "target_ref": ledger_ref, "relation": "owns"}],
        created_by="ledger_bridge",
        actor_kind="system",
        actor_id="ledger_bridge",
        via="system",
        idempotent_source=True,
        broadcaster=broadcaster,
        pool=pool,
    )


async def reconcile_closed_user_gate_work_items(
    *,
    broadcaster: Any = None,
    limit: int = 100,
    pool=None,
) -> list[dict[str, Any]]:
    """Close any active user_gate Work Items whose underlying UserGate is already closed."""
    stale = await db_work_items.list_active_items_with_closed_user_gates(limit=limit, pool=pool)
    synced: list[dict[str, Any]] = []
    for row in stale:
        try:
            updated = await sync_user_gate_closed(
                str(row["step_id"]),
                gate_state=str(row["gate_state"]),
                broadcaster=broadcaster,
                pool=pool,
            )
            if updated is not None:
                synced.append(updated)
        except Exception:
            logger.warning(
                "work_items: failed to reconcile closed user_gate %s",
                row.get("step_id"),
                exc_info=True,
            )
    return synced


def _format_gate_reply_text(answers: Sequence[Mapping[str, Any]]) -> str:
    parts = []
    for ans in answers:
        sel = ", ".join(ans.get("selected") or [])
        ft = str(ans.get("free_text") or "").strip()
        parts.append(" / ".join(p for p in (sel, ft) if p))
    return "; ".join(p for p in parts if p) or "Answered via Work Item"


async def _notify_user_gate_after_commit(
    gate_sync_result: Mapping[str, Any],
    *,
    bus: Any = None,
) -> None:
    """Best-effort post-commit notification to wake the task Planner and dismiss mobile push."""
    from .message import planner_address

    task_id = str(gate_sync_result.get("task_id") or "")
    step_key = str(gate_sync_result.get("step_key") or "")
    gate = gate_sync_result.get("gate") or {}
    if bus is not None and hasattr(bus, "publish") and task_id and step_key:
        try:
            await bus.publish(
                MessageEnvelope.create(
                    source=AgentAddress(agent_type="system", agent_id="work_items", channel="system"),
                    target=planner_address(task_id),
                    message_type=MessageType.GATE_MESSAGE,
                    payload={"task_id": task_id, "gate": step_key},
                )
            )
        except Exception:
            logger.warning(
                "work_items: gate reply persisted for %s/%s but planner notification failed",
                task_id,
                step_key,
                exc_info=True,
            )
    try:
        from . import mobile_push

        dismiss_id = str(gate.get("gate_id") or gate.get("step_id") or "")
        if dismiss_id and task_id and step_key:
            mobile_push.schedule_dismiss(
                dismiss_id,
                event_kind="gate_opened",
                collapse_id=mobile_push.collapse_id_for_event(
                    "gate_opened", dismiss_id, task_id=task_id, step_key=step_key
                ),
            )
    except Exception:
        logger.debug("work_items: failed to schedule gate push dismiss", exc_info=True)


async def _sync_terminal_to_source(
    item: Mapping[str, Any],
    *,
    resolution: str = "",
    pool=None,
) -> None:
    """Reverse bridge: when a ledger-sourced WorkItem becomes done/cancelled, update ledger."""
    if item.get("source_kind") != "ledger" or not item.get("source_ref"):
        return
    ref = str(item["source_ref"])
    try:
        ledger_id = db_ledger.parse_id(ref)
        action = "close" if item["status"] == "done" else "cancel"
        actor = db_ledger.Actor(kind="user", via="api", actor_id="operator")
        await db_ledger.apply(
            action,
            actor,
            item_id=ledger_id,
            note=resolution or f"synced from work item {item['item_id']}",
            db=pool,
        )
    except Exception:
        logger.warning("work_items: failed to sync terminal status to ledger %s", ref, exc_info=True)
