"""Async Bot Mail engine, Peer Bot Directory discovery, Work Items linkage, and crash-safe wake dispatcher.

Implements Track A of Looper v2.19.0:
- Default-off fail-closed switch ``bot_collab.mail.enabled`` (``false`` by default).
- Tri-state semantics: ``question`` (keeps sender ownership, wakes recipient, reply auto-wakes sender),
  ``handoff`` (transfers ownership + Work Item linkage, worker tier forbidden with 403),
  and ``status`` (NEVER wakes; rejected with 400 directing callers to Work Items).
- Anti-echo & anti-loop guards via ``bot_collab_guards``.
- Durable PG outbox (``bot_mail_wake_outbox``) with startup reconciliation.
- SSE broadcast (``bot_mail.updated``) via ``Broadcaster``.
"""

from __future__ import annotations

import dataclasses
import inspect
import logging
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from ..db import bot_mail as db_bot_mail
from ..db import managers as db_managers
from ..db import system_settings as db_settings
from ..db import work_items as db_work_items
from ..db.connection import PoolNotInitializedError
from . import bot_collab_guards as guards
from . import work_items as work_items_service
from .employee_collab import CallerTier
from .managers_api import list_archived_manager_ids
from .message import MessageEnvelope, MessageType, manager_address
from .ops import ErrorCode, PublicOpError

logger = logging.getLogger(__name__)

ENABLED_KEY = "bot_collab.mail.enabled"
MAX_HOPS_KEY = "bot_collab.mail.max_hops"
DEFAULT_ENABLED = False
DEFAULT_MAX_HOPS = guards.DEFAULT_MAX_HOPS

DIRECTORY_ENTRY_MAX_CHARS = 200
DIRECTORY_SECTION_MAX_CHARS = 2_000
OUTBOX_MAX_ATTEMPTS = 5
OUTBOX_CLAIM_LEASE_SECONDS = 30.0
OUTBOX_RECONCILE_MAX_BATCHES = 50

_DEFAULT_LIST_PENDING_OUTBOX = db_bot_mail.list_pending_outbox
_DEFAULT_CLAIM_PENDING_OUTBOX = db_bot_mail.claim_pending_outbox


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False

_MAIL_RATE_LIMITER = guards.BotCollabRateLimiter(max_per_window=30, window_seconds=60.0)


def _truthy(raw: str | None) -> bool:
    return DEFAULT_ENABLED if raw is None else raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_max_hops(raw: str | None) -> int:
    if raw is None or not str(raw).strip():
        return DEFAULT_MAX_HOPS
    try:
        val = int(str(raw).strip())
    except ValueError:
        return DEFAULT_MAX_HOPS
    if guards.MIN_MAX_HOPS <= val <= guards.MAX_MAX_HOPS:
        return val
    return DEFAULT_MAX_HOPS


async def enabled(*, pool: Any = None) -> bool:
    """Whether Async Bot Mail is enabled (defaults to False)."""
    try:
        settings = await db_settings.get_settings((ENABLED_KEY,), pool=pool)
    except Exception:
        logger.debug("bot_mail: failed to read %s; defaulting to disabled", ENABLED_KEY, exc_info=True)
        return DEFAULT_ENABLED
    return _truthy(settings.get(ENABLED_KEY))


async def get_settings(*, pool: Any = None) -> dict[str, Any]:
    stored = await db_settings.get_settings((ENABLED_KEY, MAX_HOPS_KEY), pool=pool)
    return {
        "enabled": _truthy(stored.get(ENABLED_KEY)),
        "max_hops": _parse_max_hops(stored.get(MAX_HOPS_KEY)),
    }


async def set_settings(
    *,
    enabled_value: bool | None = None,
    max_hops: int | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    updates: dict[str, str | None] = {}
    if enabled_value is not None:
        if not isinstance(enabled_value, bool):
            raise PublicOpError(
                ErrorCode.INVALID,
                "enabled must be a boolean",
                details={"reason": "invalid_enabled"},
            )
        updates[ENABLED_KEY] = str(enabled_value).lower()
    if max_hops is not None:
        clamped = guards.clamp_max_hops(max_hops)
        updates[MAX_HOPS_KEY] = str(clamped)
    if updates:
        await db_settings.put_settings(updates, pool=pool)
    return await get_settings(pool=pool)


async def require_enabled(*, pool: Any = None) -> dict[str, Any]:
    """Fail-closed gate: raises 403 FORBIDDEN (``feature_disabled``) when Bot Mail is off."""
    cfg = await get_settings(pool=pool)
    if not cfg["enabled"]:
        raise PublicOpError(
            ErrorCode.FORBIDDEN,
            "Async Bot Mail is disabled (enable bot_collab.mail.enabled in settings first)",
            details={"reason": "feature_disabled"},
        )
    return cfg


def _compact_entry_text(text: str, limit: int) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _format_scope(row: Mapping[str, Any]) -> str:
    scope_ids = row.get("scope_project_ids") or ()
    task_scope = str(row.get("task_scope") or "all")
    if scope_ids:
        return f"projects:{','.join(str(pid) for pid in scope_ids[:4])}"
    return task_scope


def _bot_capabilities(row: Mapping[str, Any]) -> list[str]:
    caps: list[str] = []
    tools_val = str(row.get("tools") or "all").strip().lower()
    if tools_val == "all":
        caps.extend(["tasks", "projects", "schedules", "settings", "bot_mail"])
    elif tools_val == "tasks":
        caps.extend(["tasks", "schedules", "bot_mail"])
    else:
        caps.append("bot_mail")
    task_scope = str(row.get("task_scope") or "all").strip().lower()
    caps.append(f"task_scope:{task_scope}")
    return caps


async def list_peer_bot_directory(
    exclude_bot_id: str | None = None,
    *,
    query: str | None = None,
    pool: Any = None,
) -> list[dict[str, Any]]:
    """Return active, non-archived peer Bots with compact directory metadata."""
    rows = await db_managers.list_managers(pool=pool)
    archived_ids = await list_archived_manager_ids(pool=pool)
    needle = (query or "").strip().lower()
    bots: list[dict[str, Any]] = []
    for row in rows:
        bot_id = str(row.get("id") or "").strip()
        if not bot_id or (exclude_bot_id and bot_id == exclude_bot_id):
            continue
        if not row.get("enabled") or bot_id in archived_ids:
            continue
        name = _compact_entry_text(str(row.get("name") or bot_id), 64)
        description = _compact_entry_text(str(row.get("description") or ""), 120)
        routing_hint = _compact_entry_text(str(row.get("routing_hint") or ""), 120)
        scope = _compact_entry_text(_format_scope(row), 80)
        aliases = [str(a).strip() for a in (row.get("routing_aliases") or ()) if str(a).strip()][:6]
        if needle:
            haystack = " ".join([bot_id, name, description, routing_hint, scope, *aliases]).lower()
            if needle not in haystack:
                continue
        bots.append({
            "id": bot_id,
            "name": name,
            "description": description,
            "routing_hint": routing_hint,
            "scope": scope,
            "aliases": aliases,
        })
    return bots


def format_peer_bot_directory_section(
    bots: Sequence[Mapping[str, Any]],
    *,
    max_chars: int = DIRECTORY_SECTION_MAX_CHARS,
) -> list[str]:
    """Render compact ``Peer Bots Directory:`` lines bounded to ``max_chars``."""
    if not bots:
        return []
    header = (
        "Peer Bots Directory (async Bot Mail: use looper_bot_mail_send for question/handoff; "
        "record status on Work Items instead of mailing):"
    )
    lines = [header]
    total = len(header)
    for bot in bots:
        bot_id = str(bot.get("id") or "")
        name = str(bot.get("name") or bot_id)
        desc = str(bot.get("routing_hint") or bot.get("description") or "").strip()
        scope = str(bot.get("scope") or "").strip()
        aliases = [str(a) for a in (bot.get("aliases") or ()) if str(a).strip()]
        details_parts = []
        if desc:
            details_parts.append(desc)
        if scope:
            details_parts.append(f"scope={scope}")
        if aliases:
            details_parts.append(f"aliases={','.join(aliases[:3])}")
        detail = "; ".join(details_parts)
        raw_line = f"  - {bot_id} ({name}): {detail}" if detail else f"  - {bot_id} ({name})"
        line = _compact_entry_text(raw_line, DIRECTORY_ENTRY_MAX_CHARS)
        if total + len(line) + 1 > max_chars:
            break
        lines.append(line)
        total += len(line) + 1
    if len(lines) == 1:
        return []
    lines.append("")
    return lines


async def _resolve_active_bot(bot_id: str, *, pool: Any = None) -> dict[str, Any]:
    row = await db_managers.get_manager(bot_id, pool=pool)
    if row is None or not row.get("enabled"):
        raise PublicOpError(
            ErrorCode.NOT_FOUND,
            f"bot {bot_id!r} not found or disabled",
            details={"reason": "bot_not_found", "bot_id": bot_id},
        )
    archived_ids = await list_archived_manager_ids(pool=pool)
    if bot_id in archived_ids:
        raise PublicOpError(
            ErrorCode.NOT_FOUND,
            f"bot {bot_id!r} is archived",
            details={"reason": "bot_not_found", "bot_id": bot_id},
        )
    return dict(row)


def emit_bot_mail_sse(
    broadcaster: Any,
    *,
    thread: Mapping[str, Any],
    message: Mapping[str, Any] | None = None,
) -> None:
    """Publish ``bot_mail.updated`` via ``Broadcaster``."""
    if broadcaster is None or not hasattr(broadcaster, "publish_topic"):
        return
    try:
        payload = {
            "type": "bot_mail.updated",
            "thread_id": thread["thread_id"],
            "message_id": message["message_id"] if message is not None else None,
            "kind": message["message_kind"] if message is not None else thread["kind"],
            "status": thread["status"],
            "from_bot_id": message["from_bot_id"] if message is not None else thread["initiator_bot_id"],
            "to_bot_id": message["to_bot_id"] if message is not None else thread["current_owner_bot_id"],
            "work_item_id": thread.get("work_item_id"),
            "wakes_target": bool(message["wakes_target"]) if message is not None else False,
            "wake_suppressed_reason": message.get("wake_suppressed_reason") if message is not None else None,
            "updated_at": thread.get("updated_at"),
        }
        broadcaster.publish_topic("bot_mail.updated", payload)
    except Exception:
        logger.warning("bot_mail: failed to publish SSE event for %s", thread.get("thread_id"), exc_info=True)


def _format_wake_prompt(item: Mapping[str, Any]) -> str:
    kind = str(item.get("message_kind") or "question")
    subject = str(item.get("subject") or "")
    from_bot = str(item.get("from_bot_id") or "")
    thread_id = str(item.get("thread_id") or "")
    message_id = str(item.get("message_id") or "")
    work_item_id = item.get("work_item_id")
    body = str(item.get("body") or "")
    lines = [
        f"[Bot Mail:{kind}] From: {from_bot} | Thread: {thread_id} | Message: {message_id}",
        f"Subject: {subject}",
    ]
    if work_item_id:
        lines.append(f"Linked Work Item: {work_item_id}")
    lines.extend([
        "",
        body,
        "",
        "Instructions: If you need to respond to the sender Bot, call looper_bot_mail_reply(message_id, body). "
        "Record status/progress updates on the linked Work Item instead of sending mail. "
        "Do NOT send pure acknowledgement/thanks replies (e.g. '收到'/'thanks'/'ok').",
    ])
    return "\n".join(lines)


class BotMailWakeDispatcher:
    """Dispatches durable ``bot_mail_wake_outbox`` rows to recipient Bots via ``MessageBus``."""

    def __init__(
        self,
        bus: Any = None,
        *,
        max_attempts: int = OUTBOX_MAX_ATTEMPTS,
        lease_seconds: float = OUTBOX_CLAIM_LEASE_SECONDS,
        retry_backoff_seconds: float = 0.0,
    ) -> None:
        self._bus = bus
        self._max_attempts = max(1, int(max_attempts))
        self._lease_seconds = max(1.0, float(lease_seconds))
        self._retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))

    async def dispatch_pending(
        self,
        *,
        bus: Any = None,
        pool: Any = None,
        limit: int = 100,
    ) -> dict[str, int]:
        active_bus = bus if bus is not None else self._bus
        if active_bus is None:
            return {"dispatched": 0, "failed": 0, "dead_letter": 0}
        if (
            db_bot_mail.list_pending_outbox is not _DEFAULT_LIST_PENDING_OUTBOX
            and db_bot_mail.claim_pending_outbox is _DEFAULT_CLAIM_PENDING_OUTBOX
        ):
            pending = await db_bot_mail.list_pending_outbox(
                max_attempts=self._max_attempts,
                limit=limit,
                pool=pool,
            )
        else:
            pending = await db_bot_mail.claim_pending_outbox(
                max_attempts=self._max_attempts,
                limit=limit,
                lease_seconds=self._lease_seconds,
                pool=pool,
            )
        dispatched = 0
        failed = 0
        dead_letter = 0
        for item in pending:
            outbox_id = int(item["outbox_id"])
            claim_token = item.get("claim_token")
            stable_delivery_id = f"botmail-wake-{item['message_id']}"
            envelope = dataclasses.replace(
                MessageEnvelope.create(
                    source=manager_address(str(item["from_bot_id"])),
                    target=manager_address(str(item["target_bot_id"])),
                    message_type=MessageType.USER_MESSAGE,
                    payload={"text": _format_wake_prompt(item)},
                    correlation_id=f"botmail-{item['message_id']}",
                    metadata={
                        "bot_mail_wake": {
                            "thread_id": item["thread_id"],
                            "message_id": item["message_id"],
                            "delivery_id": stable_delivery_id,
                            "kind": item["message_kind"],
                            "from_bot_id": item["from_bot_id"],
                            "work_item_id": item.get("work_item_id"),
                            "hop_no": int(item.get("hop_no") or 1),
                            "target_host_id": item.get("target_host_id"),
                        }
                    },
                ),
                message_id=stable_delivery_id,
            )
            try:
                await active_bus.publish(envelope)
            except Exception as exc:
                failed += 1
                backoff = self._retry_backoff_seconds * (2 ** min(4, int(item.get("attempts") or 0)))
                fail_kwargs: dict[str, Any] = {"max_attempts": self._max_attempts, "pool": pool}
                if claim_token is not None and _accepts_kwarg(db_bot_mail.record_outbox_failure, "claim_token"):
                    fail_kwargs["claim_token"] = claim_token
                if _accepts_kwarg(db_bot_mail.record_outbox_failure, "backoff_seconds"):
                    fail_kwargs["backoff_seconds"] = backoff
                new_status = await db_bot_mail.record_outbox_failure(
                    outbox_id,
                    str(exc),
                    **fail_kwargs,
                )
                if new_status == "dead_letter":
                    dead_letter += 1
                    logger.error(
                        "bot_mail_outbox_dead_letter outbox_id=%s thread_id=%s message_id=%s target_bot=%s error=%s",
                        outbox_id,
                        item["thread_id"],
                        item["message_id"],
                        item["target_bot_id"],
                        exc,
                    )
                else:
                    logger.warning(
                        "bot_mail_outbox_retry outbox_id=%s thread_id=%s target_bot=%s error=%s",
                        outbox_id,
                        item["thread_id"],
                        item["target_bot_id"],
                        exc,
                    )
                continue

            try:
                ack_kwargs: dict[str, Any] = {"pool": pool}
                if claim_token is not None and _accepts_kwarg(db_bot_mail.mark_outbox_dispatched, "claim_token"):
                    ack_kwargs["claim_token"] = claim_token
                acked = await db_bot_mail.mark_outbox_dispatched(outbox_id, **ack_kwargs)
                if acked is None or acked:
                    dispatched += 1
            except Exception as exc:
                # Publish succeeded; do NOT overwrite with a failure record.
                logger.warning(
                    "bot_mail_outbox_ack_unknown outbox_id=%s thread_id=%s message_id=%s target_bot=%s error=%s",
                    outbox_id,
                    item["thread_id"],
                    item["message_id"],
                    item["target_bot_id"],
                    exc,
                )
        return {"dispatched": dispatched, "failed": failed, "dead_letter": dead_letter}


async def reconcile_pending_wakes(
    *,
    bus: Any,
    pool: Any = None,
    batch_limit: int = 100,
    max_batches: int = OUTBOX_RECONCILE_MAX_BATCHES,
    retry_backoff_seconds: float = 0.0,
) -> dict[str, int]:
    """Startup and periodic hook: drain due pending durable outbox rows in bounded batches."""
    if not await enabled(pool=pool):
        return {"dispatched": 0, "failed": 0, "dead_letter": 0}
    dispatcher = BotMailWakeDispatcher(bus=bus, retry_backoff_seconds=retry_backoff_seconds)
    totals = {"dispatched": 0, "failed": 0, "dead_letter": 0}
    for _ in range(max(1, int(max_batches))):
        batch = await dispatcher.dispatch_pending(pool=pool, limit=batch_limit)
        totals["dispatched"] += batch["dispatched"]
        totals["failed"] += batch["failed"]
        totals["dead_letter"] += batch["dead_letter"]
        if batch["dispatched"] + batch["failed"] < batch_limit:
            break
    return totals


class _DeduplicatedMailReplay(Exception):
    """Internal control-flow signal to roll back a savepoint when an idempotent write deduplicates."""

    def __init__(self, thread: dict[str, Any], message: dict[str, Any]) -> None:
        super().__init__("deduplicated")
        self.thread = thread
        self.message = message


@asynccontextmanager
async def _optional_mail_tx(pool: Any = None) -> AsyncIterator[Any]:
    """Open a single PG transaction when a pool is available, or yield ``None`` for mocked unit tests."""
    db = pool
    if db is None:
        try:
            db = db_bot_mail.get_pool()
        except PoolNotInitializedError:
            yield None
            return
    if not hasattr(db, "acquire"):
        yield None
        return
    async with db.acquire() as conn, conn.transaction():
        yield conn


@asynccontextmanager
async def _optional_savepoint(conn: Any) -> AsyncIterator[None]:
    if conn is None:
        yield
        return
    async with conn.transaction():
        yield


async def _compensate_idempotent_mail_linkage(
    thread: Mapping[str, Any],
    *,
    conn: Any = None,
    pool: Any = None,
) -> None:
    """Repair missing Work Item ownership or link on replay of a partially persisted mail thread."""
    work_item_id = thread.get("work_item_id")
    if not work_item_id:
        return
    wi_id = str(work_item_id)
    thread_id = str(thread["thread_id"])
    kind = str(thread["kind"])
    relation = "owns" if kind == "handoff" else "related"
    try:
        already_linked = await db_work_items.has_link(
            wi_id,
            target_kind="bot_mail_thread",
            target_ref=thread_id,
            relation=relation,
            conn=conn,
            pool=pool,
        )
    except PoolNotInitializedError:
        return
    if already_linked:
        return

    src = str(thread["initiator_bot_id"])
    dst = str(thread["current_owner_bot_id"])

    async def _repair(active_conn: Any) -> None:
        if await db_work_items.has_link(
            wi_id,
            target_kind="bot_mail_thread",
            target_ref=thread_id,
            relation=relation,
            conn=active_conn,
            pool=pool,
        ):
            return
        try:
            bundle = await db_work_items.get_item(wi_id, conn=active_conn, pool=pool)
        except db_work_items.WorkItemNotFound:
            return
        if kind == "handoff" and bundle["item"]["manager_id"] == src:
            await db_work_items.transfer_owner(
                wi_id,
                new_manager_id=dst,
                handoff_from=src,
                thread_id=thread_id,
                conn=active_conn,
                pool=pool,
            )
        await db_work_items.add_link(
            wi_id,
            target_kind="bot_mail_thread",
            target_ref=thread_id,
            relation=relation,
            metadata={"kind": kind, "from_bot_id": src, "to_bot_id": dst},
            actor_kind="agent",
            actor_id=src,
            conn=active_conn,
            pool=pool,
        )

    if conn is not None:
        await _repair(conn)
        return
    async with _optional_mail_tx(pool) as acquired:
        await _repair(acquired)


async def send_mail(
    *,
    from_bot_id: str,
    to_bot_id: str,
    kind: str,
    subject: str,
    body: str,
    caller_tier: CallerTier | str = CallerTier.MANAGER,
    work_item_id: str | None = None,
    target_host_id: str | None = None,
    idempotency_key: str | None = None,
    from_capabilities: Iterable[str] | None = None,
    to_capabilities: Iterable[str] | None = None,
    bus: Any = None,
    broadcaster: Any = None,
    rate_limiter: guards.BotCollabRateLimiter | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Send an async ``question`` or ``handoff`` Bot Mail with full safety & Work Item invariants."""
    cfg = await require_enabled(pool=pool)
    clean_kind = guards.validate_mail_send_kind(kind)
    src, dst = guards.validate_no_self_send(from_bot_id, to_bot_id)
    tier = guards.validate_handoff_caller_tier(clean_kind, caller_tier)
    clean_subject = guards.validate_subject(subject)
    clean_body = guards.validate_body(body)
    clean_idem = guards.validate_idempotency_key(idempotency_key)
    clean_work_item_id = str(work_item_id).strip() if work_item_id and str(work_item_id).strip() else None
    clean_host_id = str(target_host_id).strip() if target_host_id and str(target_host_id).strip() else None

    # Idempotency fast-path check before rate-limit consumption.
    if clean_idem:
        existing = await db_bot_mail.find_by_idempotency_key(src, clean_idem, pool=pool)
        if existing is not None:
            await _compensate_idempotent_mail_linkage(existing[0], pool=pool)
            return {"thread": existing[0], "message": existing[1], "deduplicated": True}

    limiter = rate_limiter or _MAIL_RATE_LIMITER
    allowed, retry_after = limiter.check_and_record(f"mail:{src}")
    if not allowed:
        raise PublicOpError(
            ErrorCode.RATE_LIMITED,
            f"bot {src!r} exceeded mail send rate limit; retry after {retry_after}s",
            details={"reason": "mail_rate_limited", "retry_after_seconds": retry_after},
        )

    src_row = await _resolve_active_bot(src, pool=pool)
    dst_row = await _resolve_active_bot(dst, pool=pool)

    eff_caps = guards.compute_effective_capabilities(
        from_capabilities if from_capabilities is not None else _bot_capabilities(src_row),
        to_capabilities if to_capabilities is not None else _bot_capabilities(dst_row),
    )

    should_auto_create_wi = (
        clean_work_item_id is None
        and clean_kind == "handoff"
        and await work_items_service.enabled(pool=pool)
    )
    current_owner = dst if clean_kind == "handoff" else src
    auto_created_wi: dict[str, Any] | None = None

    async with _optional_mail_tx(pool) as conn:
        db_kwargs: dict[str, Any] = {"conn": conn} if conn is not None else {"pool": pool}
        if clean_idem and conn is not None:
            existing = await db_bot_mail.find_by_idempotency_key(src, clean_idem, conn=conn)
            if existing is not None:
                await _compensate_idempotent_mail_linkage(existing[0], conn=conn)
                thread, message, deduplicated = existing[0], existing[1], True
            else:
                thread = message = None  # type: ignore[assignment]
                deduplicated = False
        else:
            thread = message = None  # type: ignore[assignment]
            deduplicated = False

        if not deduplicated:
            try:
                async with _optional_savepoint(conn):
                    resolved_work_item_id = clean_work_item_id
                    if resolved_work_item_id is not None:
                        try:
                            await db_work_items.get_item(resolved_work_item_id, **db_kwargs)
                        except db_work_items.WorkItemNotFound:
                            raise PublicOpError(
                                ErrorCode.NOT_FOUND,
                                f"work item {resolved_work_item_id!r} not found",
                                details={"reason": "work_item_not_found"},
                            ) from None
                    elif should_auto_create_wi:
                        created_wi, _ = await db_work_items.create_item(
                            title=clean_subject,
                            summary=clean_body[:2000],
                            status="in_progress",
                            manager_id=dst,
                            created_by=src,
                            actor_kind="user",
                            actor_id="operator",
                            via="api",
                            **db_kwargs,
                        )
                        auto_created_wi = created_wi
                        resolved_work_item_id = created_wi["item_id"]

                    thread, message, _outbox, deduplicated = await db_bot_mail.create_thread_with_message(
                        subject=clean_subject,
                        kind=clean_kind,
                        from_bot_id=src,
                        to_bot_id=dst,
                        current_owner_bot_id=current_owner,
                        body=clean_body,
                        caller_tier=tier.value,
                        work_item_id=resolved_work_item_id,
                        target_host_id=clean_host_id,
                        max_hops=int(cfg["max_hops"]),
                        effective_capabilities=eff_caps,
                        idempotency_key=clean_idem,
                        wakes_target=True,
                        wake_suppressed_reason=None,
                        **db_kwargs,
                    )
                    if deduplicated:
                        raise _DeduplicatedMailReplay(thread, message)

                    if resolved_work_item_id is not None:
                        if clean_kind == "handoff":
                            await db_work_items.transfer_owner(
                                resolved_work_item_id,
                                new_manager_id=dst,
                                handoff_from=src,
                                thread_id=thread["thread_id"],
                                **db_kwargs,
                            )
                            await db_work_items.add_link(
                                resolved_work_item_id,
                                target_kind="bot_mail_thread",
                                target_ref=thread["thread_id"],
                                relation="owns",
                                metadata={"kind": "handoff", "from_bot_id": src, "to_bot_id": dst},
                                actor_kind="agent",
                                actor_id=src,
                                **db_kwargs,
                            )
                        else:
                            await db_work_items.add_link(
                                resolved_work_item_id,
                                target_kind="bot_mail_thread",
                                target_ref=thread["thread_id"],
                                relation="related",
                                metadata={"kind": "question", "from_bot_id": src, "to_bot_id": dst},
                                actor_kind="agent",
                                actor_id=src,
                                **db_kwargs,
                            )
            except _DeduplicatedMailReplay as replay:
                auto_created_wi = None
                thread, message, deduplicated = replay.thread, replay.message, True
                await _compensate_idempotent_mail_linkage(thread, **db_kwargs)

    if not deduplicated:
        if auto_created_wi is not None:
            await work_items_service.emit_work_item_sse(broadcaster, auto_created_wi, pool=pool)
        emit_bot_mail_sse(broadcaster, thread=thread, message=message)
        if message["wakes_target"] and bus is not None:
            await BotMailWakeDispatcher(bus=bus).dispatch_pending(pool=pool)

    return {"thread": thread, "message": message, "deduplicated": deduplicated}


async def reply_mail(
    *,
    message_id: str,
    from_bot_id: str,
    body: str,
    caller_tier: CallerTier | str = CallerTier.MANAGER,
    idempotency_key: str | None = None,
    bus: Any = None,
    broadcaster: Any = None,
    rate_limiter: guards.BotCollabRateLimiter | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Reply to a Bot Mail message with anti-echo suppression and strict hop-limit circuit breaking."""
    await require_enabled(pool=pool)
    src = (from_bot_id or "").strip()
    if not src:
        raise PublicOpError(ErrorCode.INVALID, "from_bot_id must be non-empty", details={"reason": "invalid_from_bot"})
    clean_body = guards.validate_body(body)
    clean_idem = guards.validate_idempotency_key(idempotency_key)
    tier = guards.validate_handoff_caller_tier("question", caller_tier)

    if clean_idem:
        existing = await db_bot_mail.find_by_idempotency_key(src, clean_idem, pool=pool)
        if existing is not None:
            return {"thread": existing[0], "message": existing[1], "deduplicated": True}

    limiter = rate_limiter or _MAIL_RATE_LIMITER
    allowed, retry_after = limiter.check_and_record(f"mail:{src}")
    if not allowed:
        raise PublicOpError(
            ErrorCode.RATE_LIMITED,
            f"bot {src!r} exceeded mail reply rate limit; retry after {retry_after}s",
            details={"reason": "mail_rate_limited", "retry_after_seconds": retry_after},
        )

    parent = await db_bot_mail.get_message(message_id, pool=pool)
    if parent is None:
        raise PublicOpError(
            ErrorCode.NOT_FOUND,
            f"bot mail message {message_id!r} not found",
            details={"reason": "message_not_found"},
        )

    thread_bundle = await db_bot_mail.get_thread(parent["thread_id"], include_messages=True, pool=pool)
    thread = thread_bundle["thread"]
    messages = thread_bundle.get("messages") or []

    participants = {thread["initiator_bot_id"], thread["current_owner_bot_id"]}
    for msg in messages:
        participants.add(msg["from_bot_id"])
        participants.add(msg["to_bot_id"])
    if src not in participants:
        raise PublicOpError(
            ErrorCode.FORBIDDEN,
            f"bot {src!r} is not a participant in thread {thread['thread_id']!r}",
            details={"reason": "not_thread_participant"},
        )

    if thread["status"] == "closed":
        raise PublicOpError(
            ErrorCode.CONFLICT,
            f"bot mail thread {thread['thread_id']!r} is closed",
            details={"reason": "thread_closed"},
        )
    if thread["status"] == "circuit_broken":
        raise PublicOpError(
            ErrorCode.CONFLICT,
            f"bot mail thread {thread['thread_id']!r} is circuit_broken (hop limit reached)",
            details={"reason": "thread_circuit_broken"},
        )

    to_bot_id = parent["from_bot_id"] if src != parent["from_bot_id"] else parent["to_bot_id"]
    guards.validate_no_self_send(src, to_bot_id)
    await _resolve_active_bot(src, pool=pool)
    await _resolve_active_bot(to_bot_id, pool=pool)

    # Anti-echo & hop-limit decision tree evaluated atomically under the thread row lock.
    def _decide_reply(locked_thread: dict[str, Any]) -> dict[str, Any]:
        if guards.is_polite_ack_echo(clean_body):
            return {
                "wakes_target": False,
                "wake_suppressed_reason": guards.WAKE_SUPPRESSED_POLITE_ACK,
                "new_thread_status": locked_thread["status"],
                "circuit_break_reason": None,
                "hop_no": max(1, int(locked_thread["hop_count"])),
                "increment_hop": False,
            }
        hop_decision = guards.evaluate_hop_limit(int(locked_thread["hop_count"]), int(locked_thread["max_hops"]))
        if not hop_decision.allowed:
            return {
                "wakes_target": False,
                "wake_suppressed_reason": guards.WAKE_SUPPRESSED_HOP_LIMIT,
                "new_thread_status": "circuit_broken",
                "circuit_break_reason": guards.WAKE_SUPPRESSED_HOP_LIMIT,
                "hop_no": max(1, int(locked_thread["hop_count"])),
                "increment_hop": False,
            }
        if locked_thread["kind"] == "handoff":
            if guards.has_substantive_question(clean_body):
                wakes = True
                reason = None
            else:
                wakes = False
                reason = guards.WAKE_SUPPRESSED_HANDOFF_TERMINAL
            return {
                "wakes_target": wakes,
                "wake_suppressed_reason": reason,
                "new_thread_status": "accepted",
                "circuit_break_reason": None,
                "hop_no": hop_decision.next_hop,
                "increment_hop": True,
            }
        return {
            "wakes_target": True,
            "wake_suppressed_reason": None,
            "new_thread_status": "answered",
            "circuit_break_reason": None,
            "hop_no": hop_decision.next_hop,
            "increment_hop": True,
        }

    initial_decision = _decide_reply(thread)
    try:
        updated_thread, reply_msg, _outbox, deduplicated = await db_bot_mail.append_reply_message(
            thread_id=thread["thread_id"],
            parent_message_id=parent["message_id"],
            from_bot_id=src,
            to_bot_id=to_bot_id,
            body=clean_body,
            caller_tier=tier.value,
            hop_no=int(initial_decision["hop_no"]),
            new_thread_status=str(initial_decision["new_thread_status"]),
            circuit_break_reason=initial_decision.get("circuit_break_reason"),
            target_host_id=thread.get("target_host_id"),
            idempotency_key=clean_idem,
            wakes_target=bool(initial_decision["wakes_target"]),
            wake_suppressed_reason=initial_decision.get("wake_suppressed_reason"),
            increment_hop=bool(initial_decision["increment_hop"]),
            decision_fn=_decide_reply,
            pool=pool,
        )
    except db_bot_mail.BotMailConflict as exc:
        raise PublicOpError(ErrorCode.CONFLICT, str(exc), details={"reason": exc.reason}) from None
    except db_bot_mail.BotMailNotFound as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc), details={"reason": exc.reason}) from None

    if not deduplicated and updated_thread["status"] == "circuit_broken" and updated_thread.get("work_item_id"):
        try:
            await db_work_items.add_comment(
                str(updated_thread["work_item_id"]),
                f"[Bot Mail Circuit Broken] Thread {updated_thread['thread_id']} reached max_hops="
                f"{updated_thread['max_hops']}; automatic wakeups halted for operator review.",
                via="system",
                actor_kind="system",
                actor_id="bot_mail",
                pool=pool,
            )
        except Exception:
            logger.debug("bot_mail: could not append circuit-break comment to work item", exc_info=True)

    if not deduplicated:
        emit_bot_mail_sse(broadcaster, thread=updated_thread, message=reply_msg)
        if reply_msg["wakes_target"] and bus is not None:
            await BotMailWakeDispatcher(bus=bus).dispatch_pending(pool=pool)

    return {"thread": updated_thread, "message": reply_msg, "deduplicated": deduplicated}


async def close_thread(
    thread_id: str,
    *,
    reason: str | None = None,
    broadcaster: Any = None,
    pool: Any = None,
) -> dict[str, Any]:
    await require_enabled(pool=pool)
    try:
        thread = await db_bot_mail.close_thread(thread_id, reason=reason, pool=pool)
    except db_bot_mail.BotMailNotFound as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc), details={"reason": exc.reason}) from None
    emit_bot_mail_sse(broadcaster, thread=thread, message=None)
    return thread


async def read_work_item_for_bot(
    work_item_id: str,
    *,
    event_limit: int = 20,
    pool: Any = None,
) -> dict[str, Any]:
    """Read a shared Work Item, its latest events (including status comments), and its links."""
    await require_enabled(pool=pool)
    try:
        bundle = await db_work_items.get_item(
            work_item_id,
            include_events=True,
            include_links=True,
            pool=pool,
        )
    except db_work_items.WorkItemNotFound:
        raise PublicOpError(
            ErrorCode.NOT_FOUND,
            f"work item {work_item_id!r} not found",
            details={"reason": "work_item_not_found"},
        ) from None
    events = list(bundle.get("events") or [])
    if len(events) > event_limit:
        events = events[-event_limit:]
    return {
        "item": bundle["item"],
        "events": events,
        "links": list(bundle.get("links") or []),
    }
