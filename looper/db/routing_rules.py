"""Deterministic R2 routing rules CRUD, ReDoS-safe regex validation, and routing observability events."""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any, TypedDict

import asyncpg

from . import chat_bindings
from .connection import get_pool

logger = logging.getLogger(__name__)

_Reader = asyncpg.Pool | asyncpg.Connection

MAX_RULE_NAME_LEN = 120
MAX_REGEX_LEN = 256
MAX_REGEX_MATCH_CHARS = 2000
MAX_REPEAT_BOUND = 50
MAX_POOL_IDS = 20
_EVENT_PRUNE_EVERY = 200
_event_write_counter = 0

_VALID_CHANNEL_TYPES = frozenset({"lark", "lark_bot", "telegram"})
_VALID_CHAT_KINDS = frozenset({"direct", "group"})
_VALID_TRIGGER_KINDS = frozenset({"mention", "ambient", "direct"})
_VALID_SENDER_KINDS = frozenset({"operator", "person", "bot"})

_BACKREF_RE = re.compile(r"(?<!\\)\\[1-9]|(?<!\\)\(\?P=")
_LOOKAROUND_RE = re.compile(r"(?<!\\)\(\?(?:=|!|<=|<!)")
_ADJACENT_UNBOUNDED_RE = re.compile(r"(?:\.\*|\.\+)\s*(?:\.\*|\.\+)")


class RoutingRuleAction(StrEnum):
    ROUTE_TO = "route_to"
    NARROW_POOL = "narrow_pool"
    IGNORE = "ignore"


class ReplyAttribution(StrEnum):
    PREFIX = "prefix"
    EXPLICIT_ONLY = "explicit_only"
    HIDDEN = "hidden"


class RoutingRule(TypedDict):
    id: str
    name: str
    enabled: bool
    priority: int
    channel_id: str | None
    channel_type: str | None
    chat_id: str | None
    chat_kind: str | None
    trigger_kind: str | None
    sender_kind: str | None
    text_regex: str | None
    action: RoutingRuleAction
    target_manager_id: str | None
    pool_manager_ids: list[str]
    created_at: datetime
    updated_at: datetime


def _parse_quantifier_at(pattern: str, index: int) -> tuple[bool, int, bool]:
    """Inspect a quantifier starting at ``index``.

    Returns ``(is_quantifier, next_index, repeats_multiple)`` where ``repeats_multiple``
    is True for ``*``, ``+``, or ``{m,n}`` when ``n`` is unbounded or ``> 1``.
    Raises ``ValueError`` when a bounded quantifier exceeds ``MAX_REPEAT_BOUND``.
    """
    if index >= len(pattern):
        return False, index, False
    ch = pattern[index]
    if ch in ("*", "+"):
        nxt = index + 1
        if nxt < len(pattern) and pattern[nxt] in ("?", "+"):
            nxt += 1
        return True, nxt, True
    if ch == "?":
        nxt = index + 1
        if nxt < len(pattern) and pattern[nxt] in ("?", "+"):
            nxt += 1
        return True, nxt, False
    if ch == "{":
        m = re.match(r"\{(\d+)(?:,(\d*))?\}", pattern[index:])
        if m is not None:
            low = int(m.group(1))
            high_raw = m.group(2)
            high: int | None = low if high_raw is None else (None if high_raw == "" else int(high_raw))
            if low > MAX_REPEAT_BOUND or (high is not None and high > MAX_REPEAT_BOUND):
                raise ValueError(f"text_regex repetition bound exceeds maximum ({MAX_REPEAT_BOUND})")
            nxt = index + m.end()
            if nxt < len(pattern) and pattern[nxt] in ("?", "+"):
                nxt += 1
            repeats_multiple = high is None or high > 1
            return True, nxt, repeats_multiple
    return False, index, False


def validate_safe_regex(pattern: str) -> re.Pattern[str]:
    """Validate and compile a routing rule ``text_regex``, rejecting catastrophic backtracking patterns."""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("text_regex must be a non-empty string or null")
    if len(pattern) > MAX_REGEX_LEN:
        raise ValueError(f"text_regex must be at most {MAX_REGEX_LEN} characters")
    if _BACKREF_RE.search(pattern):
        raise ValueError("text_regex cannot contain backreferences")
    if _LOOKAROUND_RE.search(pattern):
        raise ValueError("text_regex cannot contain lookaround assertions")
    if _ADJACENT_UNBOUNDED_RE.search(pattern):
        raise ValueError("text_regex contains adjacent unbounded wildcards that may cause excessive backtracking")

    # Walk the pattern to reject nested quantifiers (e.g. (a+)+, ((a*))+ ) and quantified alternations (a|aa)+.
    # Each stack frame tracks [has_inner_quantifier, has_alternation].
    stack: list[list[bool]] = [[False, False]]
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            continue
        if ch == "(":
            stack.append([False, False])
            i += 1
            # Skip non-capturing / inline-flag prefix like (?: or (?i) so '?' isn't misread as a quantifier.
            if i < n and pattern[i] == "?":
                i += 1
                while i < n and pattern[i] in "aiLmsux-":
                    i += 1
                if i < n and pattern[i] == ":":
                    i += 1
            continue
        if ch == "|":
            stack[-1][1] = True
            i += 1
            continue
        if ch == ")":
            if len(stack) > 1:
                inner_quant, inner_alt = stack.pop()
                is_q, nxt, repeats_mult = _parse_quantifier_at(pattern, i + 1)
                if repeats_mult and (inner_quant or inner_alt):
                    raise ValueError(
                        "text_regex contains nested or ambiguous repetition inside a quantified group (ReDoS risk)"
                    )
                if inner_quant or is_q:
                    stack[-1][0] = True
                i = nxt
                continue
            i += 1
            continue
        is_q, nxt, _ = _parse_quantifier_at(pattern, i)
        if is_q:
            # Check for immediate double quantifier like a+* or a++ (excluding lazy *? / +? / ?? handled above).
            next_is_q, _, _ = _parse_quantifier_at(pattern, nxt)
            if next_is_q:
                raise ValueError("text_regex contains overlapping consecutive quantifiers")
            stack[-1][0] = True
            i = nxt
            continue
        i += 1

    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"text_regex is not a valid regular expression: {exc}") from None


def _row_to_rule(row: asyncpg.Record) -> RoutingRule:
    return RoutingRule(
        id=str(row["id"]),
        name=str(row["name"]),
        enabled=bool(row["enabled"]),
        priority=int(row["priority"]),
        channel_id=row["channel_id"],
        channel_type=row["channel_type"],
        chat_id=row["chat_id"],
        chat_kind=row["chat_kind"],
        trigger_kind=row["trigger_kind"],
        sender_kind=row["sender_kind"],
        text_regex=row["text_regex"],
        action=RoutingRuleAction(row["action"]),
        target_manager_id=row["target_manager_id"],
        pool_manager_ids=list(row["pool_manager_ids"] or ()),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _clean_opt_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string or null")
    cleaned = value.strip()
    return cleaned or None


async def _validate_rule_fields(
    conn: _Reader,
    *,
    name: Any,
    enabled: Any,
    priority: Any,
    channel_id: Any,
    channel_type: Any,
    chat_id: Any,
    chat_kind: Any,
    trigger_kind: Any,
    sender_kind: Any,
    text_regex: Any,
    action: Any,
    target_manager_id: Any,
    pool_manager_ids: Any,
) -> dict[str, Any]:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_RULE_NAME_LEN:
        raise ValueError(f"name must be a non-empty string of at most {MAX_RULE_NAME_LEN} characters")
    clean_name = name.strip()

    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")

    if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 10000:
        raise ValueError("priority must be an integer between 0 and 10000")

    clean_channel_id = _clean_opt_str(channel_id, "channel_id")
    clean_channel_type = _clean_opt_str(channel_type, "channel_type")
    if clean_channel_id is not None:
        ch_row = await chat_bindings._channel(clean_channel_id, conn)
        if clean_channel_type is not None and clean_channel_type != ch_row["channel_type"]:
            raise ValueError("channel_type does not match channel_id")
    if clean_channel_type is not None and clean_channel_type not in _VALID_CHANNEL_TYPES:
        raise ValueError("channel_type must be 'lark', 'lark_bot', or 'telegram'")

    clean_chat_id = _clean_opt_str(chat_id, "chat_id")
    if clean_chat_id is not None and clean_channel_id is not None:
        chat_bindings._chat_id(clean_channel_id, clean_chat_id)

    clean_chat_kind = _clean_opt_str(chat_kind, "chat_kind")
    if clean_chat_kind is not None and clean_chat_kind not in _VALID_CHAT_KINDS:
        raise ValueError("chat_kind must be 'direct' or 'group'")

    clean_trigger_kind = _clean_opt_str(trigger_kind, "trigger_kind")
    if clean_trigger_kind is not None and clean_trigger_kind not in _VALID_TRIGGER_KINDS:
        raise ValueError("trigger_kind must be 'mention', 'ambient', or 'direct'")

    clean_sender_kind = _clean_opt_str(sender_kind, "sender_kind")
    if clean_sender_kind is not None and clean_sender_kind not in _VALID_SENDER_KINDS:
        raise ValueError("sender_kind must be 'operator', 'person', or 'bot'")

    clean_regex: str | None
    if text_regex is None or (isinstance(text_regex, str) and text_regex == ""):
        clean_regex = None
    else:
        validate_safe_regex(text_regex)
        clean_regex = text_regex

    try:
        parsed_action = RoutingRuleAction(action)
    except (TypeError, ValueError):
        raise ValueError("action must be 'route_to', 'narrow_pool', or 'ignore'") from None

    clean_target = _clean_opt_str(target_manager_id, "target_manager_id")
    if pool_manager_ids is None:
        clean_pool: list[str] = []
    elif isinstance(pool_manager_ids, (list, tuple)):
        if len(pool_manager_ids) > MAX_POOL_IDS:
            raise ValueError(f"pool_manager_ids accepts at most {MAX_POOL_IDS} manager IDs")
        seen: set[str] = set()
        clean_pool = []
        for item in pool_manager_ids:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("pool_manager_ids must contain non-empty manager IDs")
            mid = item.strip()
            chat_bindings._manager_id(mid)
            if mid not in seen:
                seen.add(mid)
                clean_pool.append(mid)
    else:
        raise ValueError("pool_manager_ids must be a list of manager IDs")

    if parsed_action is RoutingRuleAction.IGNORE:
        if clean_target is not None or clean_pool:
            raise ValueError("ignore rules must not set target_manager_id or pool_manager_ids")
    elif parsed_action is RoutingRuleAction.ROUTE_TO:
        if clean_target is None:
            raise ValueError("route_to rules require target_manager_id")
        if clean_pool:
            raise ValueError("route_to rules must not set pool_manager_ids")
        chat_bindings._manager_id(clean_target)
    elif parsed_action is RoutingRuleAction.NARROW_POOL:
        if clean_target is not None:
            raise ValueError("narrow_pool rules must not set target_manager_id")
        if not clean_pool:
            raise ValueError("narrow_pool rules require at least one manager in pool_manager_ids")

    referenced = [*([] if clean_target is None else [clean_target]), *clean_pool]
    if referenced:
        live = await conn.fetch(
            "SELECT id FROM managers WHERE id = ANY($1::text[]) AND deleted_at IS NULL",
            referenced,
        )
        live_ids = {str(r["id"]) for r in live}
        missing = [mid for mid in referenced if mid not in live_ids]
        if missing:
            raise LookupError(f"Manager not found: {missing[0]}")

    return {
        "name": clean_name,
        "enabled": enabled,
        "priority": priority,
        "channel_id": clean_channel_id,
        "channel_type": clean_channel_type,
        "chat_id": clean_chat_id,
        "chat_kind": clean_chat_kind,
        "trigger_kind": clean_trigger_kind,
        "sender_kind": clean_sender_kind,
        "text_regex": clean_regex,
        "action": parsed_action.value,
        "target_manager_id": clean_target,
        "pool_manager_ids": clean_pool,
    }


_RULE_COLS = (
    "id, name, enabled, priority, channel_id, channel_type, chat_id, chat_kind, "
    "trigger_kind, sender_kind, text_regex, action, target_manager_id, pool_manager_ids, "
    "created_at, updated_at"
)


async def list_rules(
    *,
    enabled_only: bool = False,
    channel_id: str | None = None,
    pool: _Reader | None = None,
) -> list[RoutingRule]:
    reader = pool or get_pool()
    if channel_id is not None:
        await chat_bindings._channel(channel_id, reader)
    rows = await reader.fetch(
        f"SELECT {_RULE_COLS} FROM routing_rules "
        "WHERE ($1::boolean = false OR enabled = true) "
        "AND ($2::text IS NULL OR channel_id = $2) "
        "ORDER BY priority ASC, id ASC",
        enabled_only,
        channel_id,
    )
    return [_row_to_rule(row) for row in rows]


async def get_rule(rule_id: str, *, pool: _Reader | None = None) -> RoutingRule | None:
    if not isinstance(rule_id, str) or not rule_id.strip():
        return None
    reader = pool or get_pool()
    row = await reader.fetchrow(f"SELECT {_RULE_COLS} FROM routing_rules WHERE id = $1", rule_id.strip())
    return _row_to_rule(row) if row is not None else None


async def create_rule(
    *,
    name: str,
    action: RoutingRuleAction | str,
    enabled: bool = True,
    priority: int = 100,
    channel_id: str | None = None,
    channel_type: str | None = None,
    chat_id: str | None = None,
    chat_kind: str | None = None,
    trigger_kind: str | None = None,
    sender_kind: str | None = None,
    text_regex: str | None = None,
    target_manager_id: str | None = None,
    pool_manager_ids: Sequence[str] = (),
    rule_id: str | None = None,
    pool: _Reader | None = None,
) -> RoutingRule:
    reader = pool or get_pool()
    if rule_id is not None:
        if not isinstance(rule_id, str) or not rule_id.strip() or len(rule_id.strip()) > 64:
            raise ValueError("id must be a non-empty string of at most 64 characters")
        final_id = rule_id.strip()
    else:
        final_id = f"rule-{uuid.uuid4().hex[:12]}"

    async def _insert(conn: asyncpg.Connection) -> RoutingRule:
        validated = await _validate_rule_fields(
            conn,
            name=name,
            enabled=enabled,
            priority=priority,
            channel_id=channel_id,
            channel_type=channel_type,
            chat_id=chat_id,
            chat_kind=chat_kind,
            trigger_kind=trigger_kind,
            sender_kind=sender_kind,
            text_regex=text_regex,
            action=action,
            target_manager_id=target_manager_id,
            pool_manager_ids=list(pool_manager_ids),
        )
        row = await conn.fetchrow(
            "INSERT INTO routing_rules ("
            "id, name, enabled, priority, channel_id, channel_type, chat_id, chat_kind, "
            "trigger_kind, sender_kind, text_regex, action, target_manager_id, pool_manager_ids"
            ") VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14) "
            f"RETURNING {_RULE_COLS}",
            final_id,
            validated["name"],
            validated["enabled"],
            validated["priority"],
            validated["channel_id"],
            validated["channel_type"],
            validated["chat_id"],
            validated["chat_kind"],
            validated["trigger_kind"],
            validated["sender_kind"],
            validated["text_regex"],
            validated["action"],
            validated["target_manager_id"],
            validated["pool_manager_ids"],
        )
        return _row_to_rule(row)

    if isinstance(reader, asyncpg.Pool):
        async with reader.acquire() as conn, conn.transaction():
            return await _insert(conn)
    return await _insert(reader)


async def update_rule(
    rule_id: str,
    fields: Mapping[str, Any],
    *,
    pool: _Reader | None = None,
) -> RoutingRule | None:
    if not isinstance(rule_id, str) or not rule_id.strip():
        raise ValueError("rule_id must be a non-empty string")
    rid = rule_id.strip()
    allowed_fields = {
        "name",
        "enabled",
        "priority",
        "channel_id",
        "channel_type",
        "chat_id",
        "chat_kind",
        "trigger_kind",
        "sender_kind",
        "text_regex",
        "action",
        "target_manager_id",
        "pool_manager_ids",
    }
    unknown = sorted(set(fields) - allowed_fields)
    if unknown:
        raise ValueError(f"unknown routing rule field: {unknown[0]!r}")

    reader = pool or get_pool()

    async def _update(conn: asyncpg.Connection) -> RoutingRule | None:
        existing = await conn.fetchrow(f"SELECT {_RULE_COLS} FROM routing_rules WHERE id = $1 FOR UPDATE", rid)
        if existing is None:
            return None
        merged = {
            "name": fields["name"] if "name" in fields else existing["name"],
            "enabled": fields["enabled"] if "enabled" in fields else existing["enabled"],
            "priority": fields["priority"] if "priority" in fields else existing["priority"],
            "channel_id": fields["channel_id"] if "channel_id" in fields else existing["channel_id"],
            "channel_type": fields["channel_type"] if "channel_type" in fields else existing["channel_type"],
            "chat_id": fields["chat_id"] if "chat_id" in fields else existing["chat_id"],
            "chat_kind": fields["chat_kind"] if "chat_kind" in fields else existing["chat_kind"],
            "trigger_kind": fields["trigger_kind"] if "trigger_kind" in fields else existing["trigger_kind"],
            "sender_kind": fields["sender_kind"] if "sender_kind" in fields else existing["sender_kind"],
            "text_regex": fields["text_regex"] if "text_regex" in fields else existing["text_regex"],
            "action": fields["action"] if "action" in fields else existing["action"],
            "target_manager_id": (
                fields["target_manager_id"] if "target_manager_id" in fields else existing["target_manager_id"]
            ),
            "pool_manager_ids": (
                fields["pool_manager_ids"] if "pool_manager_ids" in fields else list(existing["pool_manager_ids"] or ())
            ),
        }
        # When switching action type without supplying the now-incompatible target/pool field, clear the stale one.
        if "action" in fields and fields["action"] != existing["action"]:
            if fields["action"] == RoutingRuleAction.IGNORE.value:
                if "target_manager_id" not in fields:
                    merged["target_manager_id"] = None
                if "pool_manager_ids" not in fields:
                    merged["pool_manager_ids"] = []
            elif fields["action"] == RoutingRuleAction.ROUTE_TO.value and "pool_manager_ids" not in fields:
                merged["pool_manager_ids"] = []
            elif fields["action"] == RoutingRuleAction.NARROW_POOL.value and "target_manager_id" not in fields:
                merged["target_manager_id"] = None

        validated = await _validate_rule_fields(conn, **merged)
        row = await conn.fetchrow(
            "UPDATE routing_rules SET "
            "name = $2, enabled = $3, priority = $4, channel_id = $5, channel_type = $6, "
            "chat_id = $7, chat_kind = $8, trigger_kind = $9, sender_kind = $10, text_regex = $11, "
            "action = $12, target_manager_id = $13, pool_manager_ids = $14, updated_at = now() "
            f"WHERE id = $1 RETURNING {_RULE_COLS}",
            rid,
            validated["name"],
            validated["enabled"],
            validated["priority"],
            validated["channel_id"],
            validated["channel_type"],
            validated["chat_id"],
            validated["chat_kind"],
            validated["trigger_kind"],
            validated["sender_kind"],
            validated["text_regex"],
            validated["action"],
            validated["target_manager_id"],
            validated["pool_manager_ids"],
        )
        return _row_to_rule(row) if row is not None else None

    if isinstance(reader, asyncpg.Pool):
        async with reader.acquire() as conn, conn.transaction():
            return await _update(conn)
    return await _update(reader)


async def delete_rule(rule_id: str, *, pool: _Reader | None = None) -> bool:
    if not isinstance(rule_id, str) or not rule_id.strip():
        raise ValueError("rule_id must be a non-empty string")
    reader = pool or get_pool()
    return (
        await reader.fetchval("DELETE FROM routing_rules WHERE id = $1 RETURNING true", rule_id.strip()) is True
    )


async def record_routing_event(
    *,
    channel_id: str,
    chat_kind: str,
    trigger_kind: str,
    principal_kind: str,
    action: str,
    route_layer: str,
    manager_id: str | None = None,
    matched_rule_id: str | None = None,
    confidence: float | None = None,
    router_latency_ms: float | None = None,
    r0_pruned_count: int = 0,
    reason: str = "",
    pool: _Reader | None = None,
) -> None:
    """Persist one structured routing decision event (never stores message text, names, or secrets)."""
    global _event_write_counter
    reader = pool or get_pool()
    await reader.execute(
        "INSERT INTO chat_routing_events ("
        "channel_id, chat_kind, trigger_kind, principal_kind, action, route_layer, "
        "manager_id, matched_rule_id, confidence, router_latency_ms, r0_pruned_count, reason"
        ") VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)",
        channel_id,
        chat_kind,
        trigger_kind,
        principal_kind,
        action,
        route_layer,
        manager_id,
        matched_rule_id,
        confidence,
        router_latency_ms,
        max(0, int(r0_pruned_count)),
        (reason or "")[:120],
    )
    _event_write_counter += 1
    if _event_write_counter % _EVENT_PRUNE_EVERY == 0:
        try:
            await reader.execute(
                "DELETE FROM chat_routing_events WHERE created_at < now() - interval '30 days'"
            )
        except Exception:
            logger.debug("could not prune old chat_routing_events", exc_info=True)


async def routing_metrics(days: int = 7, *, pool: _Reader | None = None) -> dict[str, Any]:
    """Aggregate Global Message Routing observability metrics over the last ``days`` days."""
    reader = pool or get_pool()
    summary = await reader.fetchrow(
        "SELECT "
        "count(*) AS total, "
        "count(*) FILTER (WHERE action = 'route') AS routed, "
        "count(*) FILTER (WHERE action = 'ignore') AS ignored, "
        "count(*) FILTER (WHERE route_layer IN ('fallback_default', 'ambient_fallback_ignore')) AS fallback_count, "
        "count(*) FILTER (WHERE route_layer = 'ambient_rate_limited') AS rate_limited_count, "
        "coalesce(sum(r0_pruned_count), 0) AS r0_pruned_total, "
        "count(*) FILTER (WHERE route_layer IN ('intent_router', 'intent_ignore') "
        "  OR (route_layer IN ('fallback_default', 'ambient_fallback_ignore') AND router_latency_ms IS NOT NULL)) AS r4_calls, "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY router_latency_ms) "
        "  FILTER (WHERE router_latency_ms IS NOT NULL) AS r4_latency_p50_ms, "
        "percentile_cont(0.95) WITHIN GROUP (ORDER BY router_latency_ms) "
        "  FILTER (WHERE router_latency_ms IS NOT NULL) AS r4_latency_p95_ms, "
        "count(*) FILTER (WHERE router_latency_ms IS NOT NULL "
        "  AND reason IN ('router_failed', 'invalid_manager_id')) AS r4_error_count "
        "FROM chat_routing_events "
        "WHERE created_at >= now() - make_interval(days => $1)",
        int(days),
    )
    layer_rows = await reader.fetch(
        "SELECT route_layer, count(*) AS n FROM chat_routing_events "
        "WHERE created_at >= now() - make_interval(days => $1) "
        "GROUP BY route_layer ORDER BY route_layer",
        int(days),
    )
    manager_rows = await reader.fetch(
        "SELECT manager_id, count(*) AS n FROM chat_routing_events "
        "WHERE created_at >= now() - make_interval(days => $1) AND manager_id IS NOT NULL "
        "GROUP BY manager_id ORDER BY manager_id",
        int(days),
    )

    total = int(summary["total"] or 0)
    routed = int(summary["routed"] or 0)
    ignored = int(summary["ignored"] or 0)
    fallback_count = int(summary["fallback_count"] or 0)
    rate_limited_count = int(summary["rate_limited_count"] or 0)
    r0_pruned_total = int(summary["r0_pruned_total"] or 0)
    r4_calls = int(summary["r4_calls"] or 0)
    r4_error_count = int(summary["r4_error_count"] or 0)
    r4_error_rate = (r4_error_count / r4_calls) if r4_calls > 0 else None
    r4_p50 = float(summary["r4_latency_p50_ms"]) if summary["r4_latency_p50_ms"] is not None else None
    r4_p95 = float(summary["r4_latency_p95_ms"]) if summary["r4_latency_p95_ms"] is not None else None

    return {
        "total": total,
        "routed": routed,
        "ignored": ignored,
        "ignore_rate": (ignored / total) if total > 0 else None,
        "fallback_rate": (fallback_count / total) if total > 0 else None,
        "rate_limited_count": rate_limited_count,
        "r0_pruned_total": r0_pruned_total,
        "by_layer": {str(r["route_layer"]): int(r["n"]) for r in layer_rows},
        "by_manager": {str(r["manager_id"]): int(r["n"]) for r in manager_rows},
        "r4_calls": r4_calls,
        "r4_latency_p50_ms": round(r4_p50, 1) if r4_p50 is not None else None,
        "r4_latency_p95_ms": round(r4_p95, 1) if r4_p95 is not None else None,
        "r4_error_count": r4_error_count,
        "r4_error_rate": r4_error_rate,
        "r4_alert": bool(r4_calls >= 5 and r4_error_rate is not None and r4_error_rate > 0.2),
    }
