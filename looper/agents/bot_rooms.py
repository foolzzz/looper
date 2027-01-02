"""Multi-Bot Group Rooms routing, bounded fanout, anti-echo convergence, and wake dispatcher.

Implements Track B of Looper v2.19.0:
- Default-off fail-closed switch ``bot_collab.rooms.enabled`` (``false`` by default).
- Explicit ``@Bot`` mention routing via ``bot_collab_guards.extract_mentions``, excluding
  archived/disabled/muted/observer bots and self-mentions.
- Bounded per-message fanout (``max_wakes_per_message = 2``, hard cap ``1..4``).
- Pure polite ack / sign-off echo suppression (``is_polite_ack_echo``).
- Continuous auto-round counter with convergence nudge at ``max_auto_rounds - 1`` and
  circuit breaker at ``max_auto_rounds`` (appending a ``system`` summary message).
- Durable PG outbox (``bot_group_room_wake_outbox``) surviving hot restarts.
- Optional ``work_item_id`` linkage via ``work_item_links(target_kind='bot_group_room')``.
- SSE broadcast (``bot_room.message``) via ``Broadcaster``.
"""

from __future__ import annotations

import dataclasses
import inspect
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..db import bot_rooms as db_bot_rooms
from ..db import managers as db_managers
from ..db import system_settings as db_settings
from ..db import work_items as db_work_items
from . import bot_collab_guards as guards
from .managers_api import list_archived_manager_ids
from .message import AgentAddress, MessageEnvelope, MessageType, manager_address
from .ops import ErrorCode, PublicOpError

logger = logging.getLogger(__name__)

ENABLED_KEY = "bot_collab.rooms.enabled"
DEFAULT_MAX_WAKES_KEY = "bot_collab.rooms.default_max_wakes_per_message"
DEFAULT_MAX_AUTO_ROUNDS_KEY = "bot_collab.rooms.default_max_auto_rounds"

DEFAULT_ENABLED = False
DEFAULT_MAX_WAKES_PER_MESSAGE = 2
MIN_MAX_WAKES_PER_MESSAGE = 1
MAX_MAX_WAKES_PER_MESSAGE = 4

DEFAULT_MAX_AUTO_ROUNDS = 6
MIN_MAX_AUTO_ROUNDS = 2
MAX_MAX_AUTO_ROUNDS = 20

MAX_ROOM_NAME_CHARS = 120
MAX_ROOM_TOPIC_CHARS = 1000
OUTBOX_MAX_ATTEMPTS = 5
OUTBOX_CLAIM_LEASE_SECONDS = 30.0
OUTBOX_RECONCILE_MAX_BATCHES = 50

_DEFAULT_LIST_PENDING_OUTBOX = db_bot_rooms.list_pending_outbox
_DEFAULT_CLAIM_PENDING_OUTBOX = db_bot_rooms.claim_pending_outbox


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False

VALID_ROOM_STATUSES: frozenset[str] = frozenset({"active", "archived"})
VALID_MEMBER_ROLES: frozenset[str] = frozenset({"coordinator", "member", "observer"})
VALID_SENDER_KINDS: frozenset[str] = frozenset({"operator", "bot", "system"})

WAKE_SUPPRESSED_POLITE_ACK = guards.WAKE_SUPPRESSED_POLITE_ACK
WAKE_SUPPRESSED_NO_MENTION = "no_explicit_mention"
WAKE_SUPPRESSED_FANOUT_CAPPED = "fanout_capped"
WAKE_SUPPRESSED_AUTO_ROUND_LIMIT = "auto_round_limit"
WAKE_SUPPRESSED_OBSERVER_OR_MUTED = "observer_or_muted"

_ROOM_RATE_LIMITER = guards.BotCollabRateLimiter(max_per_window=30, window_seconds=60.0)


def _truthy(raw: str | None) -> bool:
    return DEFAULT_ENABLED if raw is None else raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(raw: str | None, *, default: int, lo: int, hi: int) -> int:
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except ValueError:
        return default
    return val if lo <= val <= hi else default


def clamp_max_wakes(value: int | None, *, default: int = DEFAULT_MAX_WAKES_PER_MESSAGE) -> int:
    if value is None:
        return default
    if type(value) is not int or value < MIN_MAX_WAKES_PER_MESSAGE or value > MAX_MAX_WAKES_PER_MESSAGE:
        raise PublicOpError(
            ErrorCode.INVALID,
            f"max_wakes_per_message must be an integer between {MIN_MAX_WAKES_PER_MESSAGE} and {MAX_MAX_WAKES_PER_MESSAGE}",
            details={"reason": "invalid_max_wakes_per_message"},
        )
    return value


def clamp_max_auto_rounds(value: int | None, *, default: int = DEFAULT_MAX_AUTO_ROUNDS) -> int:
    if value is None:
        return default
    if type(value) is not int or value < MIN_MAX_AUTO_ROUNDS or value > MAX_MAX_AUTO_ROUNDS:
        raise PublicOpError(
            ErrorCode.INVALID,
            f"max_auto_rounds must be an integer between {MIN_MAX_AUTO_ROUNDS} and {MAX_MAX_AUTO_ROUNDS}",
            details={"reason": "invalid_max_auto_rounds"},
        )
    return value


def validate_room_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned or len(cleaned) > MAX_ROOM_NAME_CHARS:
        raise PublicOpError(
            ErrorCode.INVALID,
            f"room name must be between 1 and {MAX_ROOM_NAME_CHARS} characters",
            details={"reason": "invalid_room_name"},
        )
    return cleaned


def validate_member_role(role: str) -> str:
    normalized = (role or "").strip().lower()
    if normalized not in VALID_MEMBER_ROLES:
        allowed = ", ".join(sorted(VALID_MEMBER_ROLES))
        raise PublicOpError(
            ErrorCode.INVALID,
            f"unsupported room member role {role!r}; expected one of: {allowed}",
            details={"reason": "invalid_member_role"},
        )
    return normalized


async def enabled(*, pool: Any = None) -> bool:
    """Whether Multi-Bot Group Rooms is enabled (defaults to False)."""
    try:
        settings = await db_settings.get_settings((ENABLED_KEY,), pool=pool)
    except Exception:
        logger.debug("bot_rooms: failed to read %s; defaulting to disabled", ENABLED_KEY, exc_info=True)
        return DEFAULT_ENABLED
    return _truthy(settings.get(ENABLED_KEY))


async def get_settings(*, pool: Any = None) -> dict[str, Any]:
    stored = await db_settings.get_settings(
        (ENABLED_KEY, DEFAULT_MAX_WAKES_KEY, DEFAULT_MAX_AUTO_ROUNDS_KEY),
        pool=pool,
    )
    return {
        "enabled": _truthy(stored.get(ENABLED_KEY)),
        "default_max_wakes_per_message": _parse_int(
            stored.get(DEFAULT_MAX_WAKES_KEY),
            default=DEFAULT_MAX_WAKES_PER_MESSAGE,
            lo=MIN_MAX_WAKES_PER_MESSAGE,
            hi=MAX_MAX_WAKES_PER_MESSAGE,
        ),
        "default_max_auto_rounds": _parse_int(
            stored.get(DEFAULT_MAX_AUTO_ROUNDS_KEY),
            default=DEFAULT_MAX_AUTO_ROUNDS,
            lo=MIN_MAX_AUTO_ROUNDS,
            hi=MAX_MAX_AUTO_ROUNDS,
        ),
    }


async def set_settings(
    *,
    enabled_value: bool | None = None,
    default_max_wakes_per_message: int | None = None,
    default_max_auto_rounds: int | None = None,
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
    if default_max_wakes_per_message is not None:
        clamped = clamp_max_wakes(default_max_wakes_per_message)
        updates[DEFAULT_MAX_WAKES_KEY] = str(clamped)
    if default_max_auto_rounds is not None:
        clamped = clamp_max_auto_rounds(default_max_auto_rounds)
        updates[DEFAULT_MAX_AUTO_ROUNDS_KEY] = str(clamped)
    if updates:
        await db_settings.put_settings(updates, pool=pool)
    return await get_settings(pool=pool)


async def require_enabled(*, pool: Any = None) -> dict[str, Any]:
    """Fail-closed gate: raises 403 FORBIDDEN (``feature_disabled``) when Bot Rooms is off."""
    cfg = await get_settings(pool=pool)
    if not cfg["enabled"]:
        raise PublicOpError(
            ErrorCode.FORBIDDEN,
            "Multi-Bot Group Rooms is disabled (enable bot_collab.rooms.enabled in settings first)",
            details={"reason": "feature_disabled"},
        )
    return cfg


@dataclass(frozen=True)
class RoomWakePlan:
    """Deterministic routing outcome for a single group room message."""

    mentions: list[str]
    woken_bots: list[str]
    suppressed_bots: list[str]
    wake_suppressed_reason: str | None
    next_auto_round_count: int
    convergence_nudge: bool
    auto_round_limit_hit: bool


def _member_alias_map(members: Sequence[Mapping[str, Any]]) -> tuple[dict[str, str], set[str]]:
    """Map lowercased ``bot_id``, ``name``, compact name, and aliases -> canonical ``bot_id``.

    Returns ``(unique_lookup, ambiguous_keys)`` so colliding aliases across distinct members
    are never silently reassigned.
    """
    lookup: dict[str, str] = {}
    ambiguous: set[str] = set()

    def _register(key: str, bot_id: str, *, primary: bool = False) -> None:
        if not key:
            return
        if primary:
            lookup[key] = bot_id
            ambiguous.discard(key)
            return
        if key in ambiguous:
            return
        existing = lookup.get(key)
        if existing is None:
            lookup[key] = bot_id
        elif existing != bot_id:
            lookup.pop(key, None)
            ambiguous.add(key)

    # Register exact bot_ids first as unambiguous primary identifiers.
    for member in members:
        bot_id = str(member.get("bot_id") or "").strip()
        if bot_id:
            _register(bot_id.lower(), bot_id, primary=True)

    for member in members:
        bot_id = str(member.get("bot_id") or "").strip()
        if not bot_id:
            continue
        name = str(member.get("name") or "").strip()
        if name:
            _register(name.lower(), bot_id)
            compact = "".join(name.lower().split())
            if compact and compact != name.lower():
                _register(compact, bot_id)
        aliases = member.get("_aliases") or member.get("aliases") or member.get("routing_aliases") or ()
        for alias in aliases:
            clean = str(alias).strip().lower()
            if clean:
                _register(clean, bot_id)
    return lookup, ambiguous


def _is_member_wakeable(member: Mapping[str, Any], *, archived_bot_ids: frozenset[str]) -> bool:
    bot_id = str(member.get("bot_id") or "").strip()
    if not bot_id or bot_id in archived_bot_ids:
        return False
    if member.get("enabled") is False:
        return False
    if member.get("muted") is True:
        return False
    if str(member.get("role") or "member") == "observer":
        return False
    return True


def compute_room_wake_plan(
    *,
    body: str,
    sender_kind: str,
    sender_id: str,
    members: Sequence[Mapping[str, Any]],
    max_wakes_per_message: int = DEFAULT_MAX_WAKES_PER_MESSAGE,
    auto_round_count: int = 0,
    max_auto_rounds: int = DEFAULT_MAX_AUTO_ROUNDS,
    archived_bot_ids: frozenset[str] = frozenset(),
) -> RoomWakePlan:
    """Pure, deterministic routing & anti-echo planner for Multi-Bot Group Rooms.

    Designed for direct zero-DB/zero-LLM verification by unit tests and Track D Eval CI.
    """
    current_rounds = max(0, int(auto_round_count))
    round_cap = max(MIN_MAX_AUTO_ROUNDS, min(int(max_auto_rounds), MAX_MAX_AUTO_ROUNDS))
    fanout_cap = max(MIN_MAX_WAKES_PER_MESSAGE, min(int(max_wakes_per_message), MAX_MAX_WAKES_PER_MESSAGE))

    if sender_kind == "system":
        return RoomWakePlan(
            mentions=[],
            woken_bots=[],
            suppressed_bots=[],
            wake_suppressed_reason=None,
            next_auto_round_count=current_rounds,
            convergence_nudge=False,
            auto_round_limit_hit=False,
        )

    member_by_id = {str(m["bot_id"]): m for m in members if m.get("bot_id")}
    alias_map, ambiguous_aliases = _member_alias_map(members)

    raw_tokens = guards.extract_mentions(
        body,
        known_aliases=(*alias_map.keys(), *ambiguous_aliases),
    )
    mentions: list[str] = []
    seen_mentions: set[str] = set()
    unresolved_mentions: list[str] = []
    for token in raw_tokens:
        key = token.lower()
        if key in ambiguous_aliases:
            unresolved_mentions.append(token)
            continue
        resolved = alias_map.get(key)
        if resolved:
            if resolved not in seen_mentions:
                seen_mentions.add(resolved)
                mentions.append(resolved)
        else:
            unresolved_mentions.append(token)

    # Anti-echo guard: pure polite ack/sign-off from a bot NEVER wakes anyone even with @mentions.
    if sender_kind == "bot" and guards.is_polite_ack_echo(body):
        suppressed = [m for m in mentions if m != sender_id]
        return RoomWakePlan(
            mentions=mentions,
            woken_bots=[],
            suppressed_bots=suppressed,
            wake_suppressed_reason=WAKE_SUPPRESSED_POLITE_ACK,
            next_auto_round_count=current_rounds,
            convergence_nudge=False,
            auto_round_limit_hit=False,
        )

    # Determine candidate targets.
    if sender_kind == "operator":
        next_rounds_on_wake = 0
        if mentions:
            candidates = list(mentions)
        elif unresolved_mentions:
            # Explicit @mention did not resolve unambiguously; never silently reroute to coordinator.
            return RoomWakePlan(
                mentions=[],
                woken_bots=[],
                suppressed_bots=[],
                wake_suppressed_reason=WAKE_SUPPRESSED_NO_MENTION,
                next_auto_round_count=0,
                convergence_nudge=False,
                auto_round_limit_hit=False,
            )
        else:
            # Operator message with no @mention wakes at most 1 active non-muted coordinator.
            coordinator_id = next(
                (
                    str(m["bot_id"])
                    for m in members
                    if str(m.get("role") or "") == "coordinator"
                    and _is_member_wakeable(m, archived_bot_ids=archived_bot_ids)
                ),
                None,
            )
            candidates = [coordinator_id] if coordinator_id else []
            if not candidates:
                return RoomWakePlan(
                    mentions=[],
                    woken_bots=[],
                    suppressed_bots=[],
                    wake_suppressed_reason=WAKE_SUPPRESSED_NO_MENTION,
                    next_auto_round_count=0,
                    convergence_nudge=False,
                    auto_round_limit_hit=False,
                )
    else:
        # Bot sender: strictly requires explicit non-self @mention.
        candidates = [m for m in mentions if m != sender_id]
        if not candidates:
            return RoomWakePlan(
                mentions=mentions,
                woken_bots=[],
                suppressed_bots=[],
                wake_suppressed_reason=WAKE_SUPPRESSED_NO_MENTION,
                next_auto_round_count=current_rounds,
                convergence_nudge=False,
                auto_round_limit_hit=False,
            )
        next_rounds_on_wake = current_rounds + 1

    # Partition candidates into wakeable vs ineligible (observer / muted / disabled / archived).
    eligible: list[str] = []
    ineligible: list[str] = []
    for bot_id in candidates:
        member = member_by_id.get(bot_id)
        if member is not None and _is_member_wakeable(member, archived_bot_ids=archived_bot_ids):
            eligible.append(bot_id)
        else:
            ineligible.append(bot_id)

    if not eligible:
        return RoomWakePlan(
            mentions=mentions,
            woken_bots=[],
            suppressed_bots=ineligible,
            wake_suppressed_reason=WAKE_SUPPRESSED_OBSERVER_OR_MUTED if ineligible else WAKE_SUPPRESSED_NO_MENTION,
            next_auto_round_count=0 if sender_kind == "operator" else current_rounds,
            convergence_nudge=False,
            auto_round_limit_hit=False,
        )

    # Auto-round circuit breaker for bot-to-bot chains.
    if sender_kind == "bot" and current_rounds >= round_cap:
        return RoomWakePlan(
            mentions=mentions,
            woken_bots=[],
            suppressed_bots=[*eligible, *ineligible],
            wake_suppressed_reason=WAKE_SUPPRESSED_AUTO_ROUND_LIMIT,
            next_auto_round_count=current_rounds,
            convergence_nudge=False,
            auto_round_limit_hit=True,
        )

    # Bounded fanout cap.
    woken_bots = eligible[:fanout_cap]
    fanout_dropped = eligible[fanout_cap:]
    suppressed_bots = [*fanout_dropped, *ineligible]

    if fanout_dropped:
        reason: str | None = WAKE_SUPPRESSED_FANOUT_CAPPED
    elif ineligible:
        reason = WAKE_SUPPRESSED_OBSERVER_OR_MUTED
    else:
        reason = None

    convergence_nudge = sender_kind == "bot" and next_rounds_on_wake >= round_cap - 1
    return RoomWakePlan(
        mentions=mentions,
        woken_bots=woken_bots,
        suppressed_bots=suppressed_bots,
        wake_suppressed_reason=reason,
        next_auto_round_count=next_rounds_on_wake,
        convergence_nudge=convergence_nudge,
        auto_round_limit_hit=False,
    )


async def _resolve_active_bot(bot_id: str, *, archived_ids: frozenset[str], pool: Any = None) -> dict[str, Any]:
    row = await db_managers.get_manager(bot_id, pool=pool)
    if row is None or not row.get("enabled") or bot_id in archived_ids:
        raise PublicOpError(
            ErrorCode.NOT_FOUND,
            f"bot {bot_id!r} not found, disabled, or archived",
            details={"reason": "bot_not_found", "bot_id": bot_id},
        )
    return dict(row)


def emit_bot_room_sse(
    broadcaster: Any,
    *,
    room: Mapping[str, Any],
    message: Mapping[str, Any],
) -> None:
    """Publish ``bot_room.message`` via ``Broadcaster``."""
    if broadcaster is None or not hasattr(broadcaster, "publish_topic"):
        return
    try:
        payload = {
            "type": "bot_room.message",
            "room_id": room["room_id"],
            "message_id": message["message_id"],
            "sender_kind": message["sender_kind"],
            "sender_id": message["sender_id"],
            "mentions": list(message.get("mentions") or []),
            "woken_bots": list(message.get("woken_bots") or []),
            "suppressed_bots": list(message.get("suppressed_bots") or []),
            "wake_suppressed_reason": message.get("wake_suppressed_reason"),
            "auto_round_count": int(room.get("auto_round_count") or 0),
            "created_at": message.get("created_at"),
        }
        broadcaster.publish_topic("bot_room.message", payload)
    except Exception:
        logger.warning("bot_rooms: failed to publish SSE event for %s", room.get("room_id"), exc_info=True)


def _format_room_wake_prompt(item: Mapping[str, Any], *, convergence_nudge: bool) -> str:
    room_id = str(item.get("room_id") or "")
    room_name = str(item.get("room_name") or room_id)
    room_topic = str(item.get("room_topic") or "").strip()
    message_id = str(item.get("message_id") or "")
    sender_kind = str(item.get("sender_kind") or "bot")
    sender_id = str(item.get("sender_id") or "")
    work_item_id = item.get("work_item_id")
    body = str(item.get("body") or "")
    auto_rounds = int(item.get("auto_round_count") or 0)
    max_rounds = int(item.get("max_auto_rounds") or DEFAULT_MAX_AUTO_ROUNDS)

    lines = [
        f"[Bot Group Room] Room: {room_name} ({room_id}) | Message: {message_id}",
        f"From ({sender_kind}): {sender_id} | Auto Round: {auto_rounds}/{max_rounds}",
    ]
    if room_topic:
        lines.append(f"Topic: {room_topic}")
    if work_item_id:
        lines.append(f"Linked Work Item: {work_item_id}")
    if convergence_nudge:
        lines.append(
            "[CONVERGENCE NUDGE] This room is approaching its automatic bot-to-bot round limit. "
            "Provide a clear conclusion or escalate to the operator now instead of asking another bot."
        )
    lines.extend([
        "",
        body,
        "",
        "Instructions: Reply in the room with looper_bot_room_post(room_id, body, reply_to_message_id?). "
        "Mention specific peer Bots with @bot_id ONLY when you need their input. "
        "Do NOT post pure acknowledgements ('收到'/'thanks'/'ok') or status-only mentions.",
    ])
    return "\n".join(lines)


class BotRoomWakeDispatcher:
    """Dispatches durable ``bot_group_room_wake_outbox`` rows to recipient Bots via ``MessageBus``."""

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
            db_bot_rooms.list_pending_outbox is not _DEFAULT_LIST_PENDING_OUTBOX
            and db_bot_rooms.claim_pending_outbox is _DEFAULT_CLAIM_PENDING_OUTBOX
        ):
            pending = await db_bot_rooms.list_pending_outbox(
                max_attempts=self._max_attempts,
                limit=limit,
                pool=pool,
            )
        else:
            pending = await db_bot_rooms.claim_pending_outbox(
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
            auto_rounds = int(item.get("auto_round_count") or 0)
            max_rounds = int(item.get("max_auto_rounds") or DEFAULT_MAX_AUTO_ROUNDS)
            convergence_nudge = (
                str(item.get("sender_kind") or "") == "bot" and auto_rounds >= max_rounds - 1
            )
            source = (
                manager_address(str(item["sender_id"]))
                if str(item.get("sender_kind") or "") == "bot"
                else AgentAddress(
                    agent_type="channel",
                    agent_id=str(item.get("sender_id") or "operator"),
                    channel="web",
                )
            )
            stable_delivery_id = f"botroom-wake-{item['message_id']}-{item['target_bot_id']}"
            envelope = dataclasses.replace(
                MessageEnvelope.create(
                    source=source,
                    target=manager_address(str(item["target_bot_id"])),
                    message_type=MessageType.USER_MESSAGE,
                    payload={"text": _format_room_wake_prompt(item, convergence_nudge=convergence_nudge)},
                    correlation_id=f"botroom-{item['message_id']}-{item['target_bot_id']}",
                    metadata={
                        "bot_room_wake": {
                            "room_id": item["room_id"],
                            "message_id": item["message_id"],
                            "delivery_id": stable_delivery_id,
                            "sender_kind": item["sender_kind"],
                            "sender_id": item["sender_id"],
                            "work_item_id": item.get("work_item_id"),
                            "round_no": int(item.get("round_no") or 1),
                            "auto_round_count": auto_rounds,
                            "convergence_nudge": convergence_nudge,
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
                if claim_token is not None and _accepts_kwarg(db_bot_rooms.record_outbox_failure, "claim_token"):
                    fail_kwargs["claim_token"] = claim_token
                if _accepts_kwarg(db_bot_rooms.record_outbox_failure, "backoff_seconds"):
                    fail_kwargs["backoff_seconds"] = backoff
                new_status = await db_bot_rooms.record_outbox_failure(
                    outbox_id,
                    str(exc),
                    **fail_kwargs,
                )
                if new_status == "dead_letter":
                    dead_letter += 1
                    logger.error(
                        "bot_room_outbox_dead_letter outbox_id=%s room_id=%s message_id=%s target_bot=%s error=%s",
                        outbox_id,
                        item["room_id"],
                        item["message_id"],
                        item["target_bot_id"],
                        exc,
                    )
                else:
                    logger.warning(
                        "bot_room_outbox_retry outbox_id=%s room_id=%s target_bot=%s error=%s",
                        outbox_id,
                        item["room_id"],
                        item["target_bot_id"],
                        exc,
                    )
                continue

            try:
                ack_kwargs: dict[str, Any] = {"pool": pool}
                if claim_token is not None and _accepts_kwarg(db_bot_rooms.mark_outbox_dispatched, "claim_token"):
                    ack_kwargs["claim_token"] = claim_token
                acked = await db_bot_rooms.mark_outbox_dispatched(outbox_id, **ack_kwargs)
                if acked is None or acked:
                    dispatched += 1
            except Exception as exc:
                # Publish succeeded; do NOT overwrite with a failure record.
                logger.warning(
                    "bot_room_outbox_ack_unknown outbox_id=%s room_id=%s message_id=%s target_bot=%s error=%s",
                    outbox_id,
                    item["room_id"],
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
    """Startup and periodic hook: drain due pending durable group room outbox rows in bounded batches."""
    if not await enabled(pool=pool):
        return {"dispatched": 0, "failed": 0, "dead_letter": 0}
    dispatcher = BotRoomWakeDispatcher(bus=bus, retry_backoff_seconds=retry_backoff_seconds)
    totals = {"dispatched": 0, "failed": 0, "dead_letter": 0}
    for _ in range(max(1, int(max_batches))):
        batch = await dispatcher.dispatch_pending(pool=pool, limit=batch_limit)
        totals["dispatched"] += batch["dispatched"]
        totals["failed"] += batch["failed"]
        totals["dead_letter"] += batch["dead_letter"]
        if batch["dispatched"] + batch["failed"] < batch_limit:
            break
    return totals


async def create_room(
    *,
    name: str,
    topic: str = "",
    member_bot_ids: Sequence[str],
    coordinator_bot_id: str | None = None,
    work_item_id: str | None = None,
    target_host_id: str | None = None,
    max_wakes_per_message: int | None = None,
    max_auto_rounds: int | None = None,
    created_by: str = "operator",
    pool: Any = None,
) -> dict[str, Any]:
    """Create a Multi-Bot Group Room with validated active members and optional Work Item link."""
    cfg = await require_enabled(pool=pool)
    clean_name = validate_room_name(name)
    clean_topic = str(topic or "").strip()[:MAX_ROOM_TOPIC_CHARS]
    clean_work_item_id = str(work_item_id).strip() if work_item_id and str(work_item_id).strip() else None
    clean_host_id = str(target_host_id).strip() if target_host_id and str(target_host_id).strip() else None
    clean_coord = str(coordinator_bot_id).strip() if coordinator_bot_id and str(coordinator_bot_id).strip() else None

    wakes_cap = clamp_max_wakes(max_wakes_per_message, default=int(cfg["default_max_wakes_per_message"]))
    rounds_cap = clamp_max_auto_rounds(max_auto_rounds, default=int(cfg["default_max_auto_rounds"]))

    deduped_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in member_bot_ids:
        bid = str(raw_id or "").strip()
        if bid and bid not in seen:
            seen.add(bid)
            deduped_ids.append(bid)
    if clean_coord and clean_coord not in seen:
        seen.add(clean_coord)
        deduped_ids.insert(0, clean_coord)
    if not deduped_ids:
        raise PublicOpError(
            ErrorCode.INVALID,
            "member_bot_ids must include at least one active bot",
            details={"reason": "empty_members"},
        )

    archived_ids = frozenset(await list_archived_manager_ids(pool=pool))
    for bid in deduped_ids:
        await _resolve_active_bot(bid, archived_ids=archived_ids, pool=pool)

    if clean_work_item_id is not None:
        try:
            await db_work_items.get_item(clean_work_item_id, pool=pool)
        except db_work_items.WorkItemNotFound:
            raise PublicOpError(
                ErrorCode.NOT_FOUND,
                f"work item {clean_work_item_id!r} not found",
                details={"reason": "work_item_not_found"},
            ) from None

    member_tuples = [
        (bid, "coordinator" if bid == clean_coord else "member", False)
        for bid in deduped_ids
    ]
    room, members = await db_bot_rooms.create_room(
        name=clean_name,
        topic=clean_topic,
        members=member_tuples,
        work_item_id=clean_work_item_id,
        target_host_id=clean_host_id,
        max_wakes_per_message=wakes_cap,
        max_auto_rounds=rounds_cap,
        created_by=created_by,
        pool=pool,
    )

    if clean_work_item_id is not None:
        await db_work_items.add_link(
            clean_work_item_id,
            target_kind="bot_group_room",
            target_ref=room["room_id"],
            relation="related",
            metadata={"room_name": room["name"]},
            actor_kind="user",
            actor_id=created_by,
            pool=pool,
        )

    return {"room": room, "members": members}


async def update_room_members(
    *,
    room_id: str,
    add_bot_ids: Sequence[str] = (),
    remove_bot_ids: Sequence[str] = (),
    roles: Mapping[str, str] | None = None,
    muted: Mapping[str, bool] | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    await require_enabled(pool=pool)
    clean_adds = [str(b).strip() for b in (add_bot_ids or ()) if str(b).strip()]
    clean_removes = [str(b).strip() for b in (remove_bot_ids or ()) if str(b).strip()]
    validated_roles: dict[str, str] = {}
    if roles:
        for bid, role in roles.items():
            validated_roles[str(bid).strip()] = validate_member_role(role)
    validated_muted: dict[str, bool] = {}
    if muted:
        for bid, is_muted in muted.items():
            if not isinstance(is_muted, bool):
                raise PublicOpError(
                    ErrorCode.INVALID,
                    f"muted value for {bid!r} must be a boolean",
                    details={"reason": "invalid_muted"},
                )
            validated_muted[str(bid).strip()] = is_muted

    if clean_adds:
        archived_ids = frozenset(await list_archived_manager_ids(pool=pool))
        for bid in clean_adds:
            await _resolve_active_bot(bid, archived_ids=archived_ids, pool=pool)

    try:
        members = await db_bot_rooms.update_members(
            room_id,
            add_bot_ids=clean_adds,
            remove_bot_ids=clean_removes,
            roles=validated_roles or None,
            muted=validated_muted or None,
            pool=pool,
        )
    except db_bot_rooms.BotRoomNotFound as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc), details={"reason": exc.reason}) from None
    except db_bot_rooms.BotRoomConflict as exc:
        raise PublicOpError(ErrorCode.CONFLICT, str(exc), details={"reason": exc.reason}) from None
    return {"room_id": room_id, "members": members}


async def post_message(
    *,
    room_id: str,
    sender_kind: str,
    sender_id: str,
    body: str,
    reply_to_message_id: str | None = None,
    idempotency_key: str | None = None,
    bus: Any = None,
    broadcaster: Any = None,
    rate_limiter: guards.BotCollabRateLimiter | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Post a message to a Multi-Bot Group Room with bounded fanout, anti-echo, and durable wake outbox."""
    await require_enabled(pool=pool)
    clean_sender_kind = (sender_kind or "").strip().lower()
    if clean_sender_kind not in ("operator", "bot"):
        raise PublicOpError(
            ErrorCode.INVALID,
            f"unsupported sender_kind {sender_kind!r}",
            details={"reason": "invalid_sender_kind"},
        )
    clean_sender_id = (sender_id or "").strip()
    if not clean_sender_id:
        raise PublicOpError(
            ErrorCode.INVALID,
            "sender_id must be non-empty",
            details={"reason": "invalid_sender_id"},
        )
    clean_body = guards.validate_body(body)
    clean_idem = guards.validate_idempotency_key(idempotency_key)
    clean_reply_to = str(reply_to_message_id).strip() if reply_to_message_id and str(reply_to_message_id).strip() else None

    if clean_idem:
        existing = await db_bot_rooms.find_message_by_idempotency_key(room_id, clean_sender_id, clean_idem, pool=pool)
        if existing is not None:
            bundle = await db_bot_rooms.get_room(room_id, include_members=False, include_messages=False, pool=pool)
            return {
                "room": bundle["room"],
                "message": existing,
                "woken_bots": list(existing["woken_bots"]),
                "suppressed_bots": list(existing["suppressed_bots"]),
                "system_message": None,
                "deduplicated": True,
            }

    limiter = rate_limiter or _ROOM_RATE_LIMITER
    allowed, retry_after = limiter.check_and_record(f"room:{room_id}:{clean_sender_id}")
    if not allowed:
        raise PublicOpError(
            ErrorCode.RATE_LIMITED,
            f"sender {clean_sender_id!r} exceeded group room post rate limit; retry after {retry_after}s",
            details={"reason": "room_post_rate_limited", "retry_after_seconds": retry_after},
        )

    archived_ids = frozenset(await list_archived_manager_ids(pool=pool))

    def _plan_in_tx(locked_room: dict[str, Any], members: list[dict[str, Any]]) -> dict[str, Any]:
        plan = compute_room_wake_plan(
            body=clean_body,
            sender_kind=clean_sender_kind,
            sender_id=clean_sender_id,
            members=members,
            max_wakes_per_message=int(locked_room["max_wakes_per_message"]),
            auto_round_count=int(locked_room["auto_round_count"]),
            max_auto_rounds=int(locked_room["max_auto_rounds"]),
            archived_bot_ids=archived_ids,
        )
        system_body: str | None = None
        if plan.auto_round_limit_hit:
            system_body = (
                f"[Auto-Round Limit Reached] Room {locked_room['name']} ({room_id}) reached "
                f"max_auto_rounds={locked_room['max_auto_rounds']}. Automatic bot wakeups are paused "
                f"until an operator posts to reset the counter."
            )
        round_no = max(1, plan.next_auto_round_count if clean_sender_kind == "bot" else 1)
        return {
            "mentions": plan.mentions,
            "woken_bots": plan.woken_bots,
            "suppressed_bots": plan.suppressed_bots,
            "wake_suppressed_reason": plan.wake_suppressed_reason,
            "round_no": round_no,
            "new_auto_round_count": plan.next_auto_round_count,
            "system_convergence_body": system_body,
        }

    try:
        updated_room, message, _outbox_rows, system_msg, deduplicated = await db_bot_rooms.append_message_with_wakes(
            room_id=room_id,
            sender_kind=clean_sender_kind,
            sender_id=clean_sender_id,
            body=clean_body,
            reply_to_message_id=clean_reply_to,
            idempotency_key=clean_idem,
            plan_fn=_plan_in_tx,
            pool=pool,
        )
    except db_bot_rooms.BotRoomNotFound as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc), details={"reason": exc.reason}) from None
    except db_bot_rooms.BotRoomConflict as exc:
        raise PublicOpError(ErrorCode.CONFLICT, str(exc), details={"reason": exc.reason}) from None
    except db_bot_rooms.BotRoomForbidden as exc:
        raise PublicOpError(ErrorCode.FORBIDDEN, str(exc), details={"reason": exc.reason}) from None

    if not deduplicated:
        emit_bot_room_sse(broadcaster, room=updated_room, message=message)
        if system_msg is not None:
            emit_bot_room_sse(broadcaster, room=updated_room, message=system_msg)
        if message["woken_bots"] and bus is not None:
            await BotRoomWakeDispatcher(bus=bus).dispatch_pending(pool=pool)

    return {
        "room": updated_room,
        "message": message,
        "woken_bots": list(message["woken_bots"]),
        "suppressed_bots": list(message["suppressed_bots"]),
        "system_message": system_msg,
        "deduplicated": deduplicated,
    }


async def archive_room(room_id: str, *, pool: Any = None) -> dict[str, Any]:
    await require_enabled(pool=pool)
    try:
        return await db_bot_rooms.archive_room(room_id, pool=pool)
    except db_bot_rooms.BotRoomNotFound as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc), details={"reason": exc.reason}) from None
