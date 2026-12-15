"""Global Routing Phase 3: Unified ``InboundEvent`` Bus.

Normalizes inbound signals from five sources (``channel``, ``webhook``,
``github``, ``schedule``, ``message_stream``) into a single typed
``InboundEvent`` envelope and enforces four non-bypassable safety invariants
before any Digital Employee turn is dispatched:

1. **Idempotent Deduplication**: duplicate ``dedupe_key`` events short-circuit
   with ``decision="deduped"`` without re-dispatching or mutating watches.
2. **Anti-Self-Loop Guard**: events authored by any configured Looper bot
   identity are dropped immediately with ``decision="self_loop_ignored"``.
3. **Monotonic Security Profile Ceiling Intersection**: an untrusted external
   event can never escalate a Digital Employee's capabilities beyond
   ``manager_capabilities ∩ source_ceiling``.
4. **EntityWatch Integration**: matching events honor ``EntityWatch`` bot
   allowlist filtering (``decision="bot_filtered"``) and human-takeover
   auto-pause (``record_human_activity`` -> ``decision="human_takeover_paused"``).

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any

from ..db import digital_employee_autonomy as db_autonomy
from ..db import inbound_bus_and_learning as db_inbound
from . import entity_watch


class SourceKind(str, Enum):
    CHANNEL = "channel"
    WEBHOOK = "webhook"
    GITHUB = "github"
    SCHEDULE = "schedule"
    MESSAGE_STREAM = "message_stream"


class EventDecision(str, Enum):
    DISPATCHED = "dispatched"
    DEDUPED = "deduped"
    SELF_LOOP_IGNORED = "self_loop_ignored"
    BOT_FILTERED = "bot_filtered"
    HUMAN_TAKEOVER_PAUSED = "human_takeover_paused"
    UNMATCHED = "unmatched"


DEFAULT_SELF_BOT_IDENTITIES: frozenset[str] = frozenset({
    "looper",
    "looper-bot",
    "looper[bot]",
})

# Default per-source capability ceilings. External / untrusted sources are
# strictly narrower than direct operator channels and never include shell or
# unguarded mutation privileges.
DEFAULT_SOURCE_CAPABILITY_CEILINGS: Mapping[SourceKind, frozenset[str]] = MappingProxyType({
    SourceKind.CHANNEL: frozenset({
        "chat",
        "tasks.read",
        "tasks.create",
        "tasks.instruct",
        "files.read",
        "vault.read",
        "skills",
        "mcp",
        "schedules.read",
    }),
    SourceKind.SCHEDULE: frozenset({
        "chat",
        "tasks.read",
        "tasks.create",
        "files.read",
        "vault.read",
        "skills",
        "mcp",
        "schedules.read",
    }),
    SourceKind.WEBHOOK: frozenset({
        "chat",
        "tasks.read",
        "files.read",
        "vault.read",
    }),
    SourceKind.GITHUB: frozenset({
        "chat",
        "tasks.read",
        "files.read",
        "vault.read",
        "github.read",
        "github.comment",
        "github.check",
    }),
    SourceKind.MESSAGE_STREAM: frozenset({
        "chat",
        "tasks.read",
        "vault.read",
    }),
})


class InboundBusError(ValueError):
    """Typed validation error for InboundEvent Bus operations."""


def parse_source_kind(value: SourceKind | str) -> SourceKind:
    if isinstance(value, SourceKind):
        return value
    try:
        return SourceKind(str(value).strip().lower())
    except ValueError:
        allowed = ", ".join(item.value for item in SourceKind)
        raise InboundBusError(f"unsupported source_kind {value!r}; expected one of: {allowed}") from None


def _normalize_identity(name: str) -> str:
    return (name or "").strip().lower().lstrip("@")


def _normalize_caps(caps: Iterable[str] | None) -> frozenset[str]:
    if caps is None:
        return frozenset()
    if isinstance(caps, (str, bytes)):
        raise InboundBusError("capabilities must be an iterable of capability names, not a string")
    return frozenset(
        cleaned
        for item in caps
        if (cleaned := str(item).strip().lower())
    )


def is_self_bot_author(
    author_id: str,
    bot_identities: Collection[str] | None = None,
) -> bool:
    """Return True when ``author_id`` matches a configured Looper bot identity."""
    normalized = _normalize_identity(author_id)
    if not normalized:
        return False
    identities = DEFAULT_SELF_BOT_IDENTITIES if bot_identities is None else bot_identities
    allowed = {_normalize_identity(item) for item in identities if _normalize_identity(item)}
    return normalized in allowed


def intersect_capability_ceiling(
    manager_caps: Iterable[str],
    source_ceiling: Iterable[str],
) -> frozenset[str]:
    """Monotonic security profile ceiling intersection: ``manager_caps ∩ source_ceiling``.

    Guarantees an untrusted external event can NEVER escalate a Digital
    Employee's capabilities beyond either its own profile or the source's
    capability ceiling. Wildcard ``"*"`` never grants unenumerated capabilities.
    """
    mgr = _normalize_caps(manager_caps)
    ceiling = _normalize_caps(source_ceiling)
    if not mgr or not ceiling:
        return frozenset()
    mgr_explicit = mgr - {"*"}
    ceiling_explicit = ceiling - {"*"}
    if "*" in mgr and "*" in ceiling:
        # Never allow two wildcards to produce an unbounded set.
        return mgr_explicit & ceiling_explicit
    if "*" in mgr:
        return ceiling_explicit
    if "*" in ceiling:
        return mgr_explicit
    return mgr_explicit & ceiling_explicit


@dataclass(frozen=True)
class InboundEvent:
    """Unified typed event envelope across channels, webhooks, GitHub, schedules, and streams."""

    source_kind: SourceKind
    dedupe_key: str
    source_ref: str = ""
    subject_key: str = ""
    author_id: str = ""
    is_bot: bool = False
    is_human_takeover_signal: bool = False
    routed_manager_id: str | None = None
    entity_kind: str = ""
    entity_ref: str = ""
    fingerprint: str = ""
    title: str = ""
    body: str = ""
    payload_summary: Mapping[str, Any] = field(default_factory=dict)
    source_capability_ceiling: tuple[str, ...] | None = None
    event_id: str = ""

    def __post_init__(self) -> None:
        kind = parse_source_kind(self.source_kind)
        dedupe = (self.dedupe_key or "").strip()
        if not dedupe:
            raise InboundBusError("dedupe_key must be a non-empty string")
        object.__setattr__(self, "source_kind", kind)
        object.__setattr__(self, "dedupe_key", dedupe)
        object.__setattr__(self, "source_ref", (self.source_ref or "").strip())
        object.__setattr__(self, "subject_key", (self.subject_key or "").strip())
        object.__setattr__(self, "author_id", (self.author_id or "").strip())
        object.__setattr__(self, "entity_kind", (self.entity_kind or "").strip())
        object.__setattr__(self, "entity_ref", (self.entity_ref or "").strip())
        object.__setattr__(self, "fingerprint", (self.fingerprint or "").strip())
        if self.routed_manager_id is not None:
            cleaned_mgr = str(self.routed_manager_id).strip()
            object.__setattr__(self, "routed_manager_id", cleaned_mgr or None)
        if self.source_capability_ceiling is not None:
            normalized = tuple(sorted(_normalize_caps(self.source_capability_ceiling)))
            object.__setattr__(self, "source_capability_ceiling", normalized)
        object.__setattr__(
            self,
            "payload_summary",
            dict(self.payload_summary) if isinstance(self.payload_summary, Mapping) else {},
        )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> InboundEvent:
        ceiling_raw = raw.get("source_capability_ceiling")
        ceiling = tuple(str(c) for c in ceiling_raw) if ceiling_raw is not None else None
        return cls(
            source_kind=parse_source_kind(raw.get("source_kind", "")),
            dedupe_key=str(raw.get("dedupe_key") or ""),
            source_ref=str(raw.get("source_ref") or ""),
            subject_key=str(raw.get("subject_key") or ""),
            author_id=str(raw.get("author_id") or ""),
            is_bot=bool(raw.get("is_bot", False)),
            is_human_takeover_signal=bool(raw.get("is_human_takeover_signal", False)),
            routed_manager_id=(
                str(raw["routed_manager_id"]).strip()
                if raw.get("routed_manager_id") is not None
                else None
            ),
            entity_kind=str(raw.get("entity_kind") or ""),
            entity_ref=str(raw.get("entity_ref") or ""),
            fingerprint=str(raw.get("fingerprint") or ""),
            title=str(raw.get("title") or ""),
            body=str(raw.get("body") or ""),
            payload_summary=raw.get("payload_summary") or {},
            source_capability_ceiling=ceiling,
            event_id=str(raw.get("event_id") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "source_kind": self.source_kind.value,
            "dedupe_key": self.dedupe_key,
            "source_ref": self.source_ref,
            "subject_key": self.subject_key,
            "author_id": self.author_id,
            "is_bot": self.is_bot,
            "is_human_takeover_signal": self.is_human_takeover_signal,
            "routed_manager_id": self.routed_manager_id,
            "entity_kind": self.entity_kind,
            "entity_ref": self.entity_ref,
            "fingerprint": self.fingerprint,
            "title": self.title,
            "payload_summary": dict(self.payload_summary),
            "source_capability_ceiling": (
                list(self.source_capability_ceiling)
                if self.source_capability_ceiling is not None
                else None
            ),
        }


@dataclass(frozen=True)
class InboundDispatchResult:
    """Structured result returned after routing an ``InboundEvent`` through the bus."""

    decision: EventDecision
    deduped: bool
    event_record: dict[str, Any]
    routed_manager_id: str | None = None
    watch: dict[str, Any] | None = None
    effective_capabilities: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision.value,
            "deduped": self.deduped,
            "event": dict(self.event_record),
            "routed_manager_id": self.routed_manager_id,
            "watch": dict(self.watch) if self.watch is not None else None,
            "effective_capabilities": list(self.effective_capabilities),
            "reason": self.reason,
        }


def effective_capabilities_for_event(
    event: InboundEvent,
    manager_capabilities: Iterable[str] | None = None,
) -> frozenset[str]:
    """Compute effective capabilities for ``event`` under monotonic ceiling intersection."""
    default_ceiling = DEFAULT_SOURCE_CAPABILITY_CEILINGS[event.source_kind]
    source_ceiling = (
        frozenset(event.source_capability_ceiling)
        if event.source_capability_ceiling is not None
        else default_ceiling
    )
    if manager_capabilities is None:
        return source_ceiling
    return intersect_capability_ceiling(manager_capabilities, source_ceiling)


def _match_watch(
    watches: list[dict[str, Any]],
    *,
    entity_ref: str,
    subject_key: str,
    entity_kind: str,
) -> dict[str, Any] | None:
    targets = {ref for ref in (entity_ref, subject_key) if ref}
    if not targets:
        return None
    candidates = [w for w in watches if str(w.get("entity_ref") or "") in targets]
    if not candidates:
        return None
    if entity_kind:
        same_kind = [w for w in candidates if str(w.get("entity_kind") or "") == entity_kind]
        if same_kind:
            candidates = same_kind
    active = [w for w in candidates if str(w.get("state") or "") != entity_watch.WatchState.RESOLVED.value]
    return active[0] if active else candidates[0]


def _safe_summary(
    event: InboundEvent,
    *,
    effective_caps: tuple[str, ...],
    reason: str,
) -> dict[str, Any]:
    summary: dict[str, Any] = dict(event.payload_summary)
    if event.title:
        summary["title"] = event.title[:200]
    if event.entity_kind:
        summary["entity_kind"] = event.entity_kind
    if event.entity_ref:
        summary["entity_ref"] = event.entity_ref
    if event.fingerprint:
        summary["fingerprint"] = event.fingerprint
    summary["effective_capabilities"] = list(effective_caps)
    if reason:
        summary["reason"] = reason
    return summary


async def process_inbound_event(
    event: InboundEvent | Mapping[str, Any],
    *,
    manager_capabilities: Iterable[str] | None = None,
    bot_identities: Collection[str] | None = None,
    pool=None,
) -> InboundDispatchResult:
    """Route and persist a unified ``InboundEvent`` enforcing all Phase 3 safety guards."""
    ev = event if isinstance(event, InboundEvent) else InboundEvent.from_mapping(event)

    # 1. Idempotent deduplication check (before any side effects or watch mutation).
    existing = await db_inbound.get_inbound_event_by_dedupe_key(ev.dedupe_key, pool=pool)
    if existing is not None:
        return InboundDispatchResult(
            decision=EventDecision.DEDUPED,
            deduped=True,
            event_record=existing,
            routed_manager_id=existing.get("routed_manager_id"),
            watch=None,
            effective_capabilities=(),
            reason=f"duplicate dedupe_key {ev.dedupe_key!r}",
        )

    # 2. Anti-self-loop guard: drop events authored by our own Looper bot identities.
    if is_self_bot_author(ev.author_id, bot_identities=bot_identities):
        reason = f"ignored self-bot author {ev.author_id!r}"
        record, inserted = await db_inbound.record_inbound_event(
            dedupe_key=ev.dedupe_key,
            source_kind=ev.source_kind.value,
            source_ref=ev.source_ref,
            subject_key=ev.subject_key,
            author_id=ev.author_id,
            is_self_bot=True,
            routed_manager_id=ev.routed_manager_id,
            watch_id=None,
            decision=EventDecision.SELF_LOOP_IGNORED.value,
            payload_summary=_safe_summary(ev, effective_caps=(), reason=reason),
            event_id=ev.event_id or None,
            pool=pool,
        )
        if not inserted:
            return InboundDispatchResult(
                decision=EventDecision.DEDUPED,
                deduped=True,
                event_record=record,
                routed_manager_id=record.get("routed_manager_id"),
                reason=f"duplicate dedupe_key {ev.dedupe_key!r}",
            )
        return InboundDispatchResult(
            decision=EventDecision.SELF_LOOP_IGNORED,
            deduped=False,
            event_record=record,
            routed_manager_id=ev.routed_manager_id,
            reason=reason,
        )

    # 3. Resolve owning Digital Employee (Manager) and matching EntityWatch.
    routed_manager_id = ev.routed_manager_id
    if routed_manager_id is None and ev.source_kind in (SourceKind.SCHEDULE, SourceKind.WEBHOOK) and ev.source_ref:
        binding = await db_autonomy.get_owned_trigger_by_ref(
            ev.source_kind.value,
            ev.source_ref,
            pool=pool,
        )
        if binding is not None:
            routed_manager_id = str(binding["manager_id"])

    watch: dict[str, Any] | None = None
    if ev.entity_ref or ev.subject_key:
        watches = await db_autonomy.list_watches(routed_manager_id, pool=pool)
        watch = _match_watch(
            watches,
            entity_ref=ev.entity_ref,
            subject_key=ev.subject_key,
            entity_kind=ev.entity_kind,
        )
        if watch is not None and routed_manager_id is None:
            routed_manager_id = str(watch["manager_id"])

    if routed_manager_id is None and watch is None:
        reason = "no matching Digital Employee or EntityWatch found for inbound event"
        record, inserted = await db_inbound.record_inbound_event(
            dedupe_key=ev.dedupe_key,
            source_kind=ev.source_kind.value,
            source_ref=ev.source_ref,
            subject_key=ev.subject_key,
            author_id=ev.author_id,
            is_self_bot=False,
            routed_manager_id=None,
            watch_id=None,
            decision=EventDecision.UNMATCHED.value,
            payload_summary=_safe_summary(ev, effective_caps=(), reason=reason),
            event_id=ev.event_id or None,
            pool=pool,
        )
        if not inserted:
            return InboundDispatchResult(
                decision=EventDecision.DEDUPED,
                deduped=True,
                event_record=record,
                routed_manager_id=record.get("routed_manager_id"),
                reason=f"duplicate dedupe_key {ev.dedupe_key!r}",
            )
        return InboundDispatchResult(
            decision=EventDecision.UNMATCHED,
            deduped=False,
            event_record=record,
            routed_manager_id=None,
            watch=None,
            reason=reason,
        )

    watch_id = str(watch["watch_id"]) if watch is not None else None

    # 4. EntityWatch bot allowlist filtering.
    if watch is not None and ev.is_bot:
        if not entity_watch.is_bot_comment_allowed(watch, author=ev.author_id, is_bot=True):
            reason = f"bot {ev.author_id!r} is not in watch {watch_id!r} bot_allowlist"
            record, inserted = await db_inbound.record_inbound_event(
                dedupe_key=ev.dedupe_key,
                source_kind=ev.source_kind.value,
                source_ref=ev.source_ref,
                subject_key=ev.subject_key,
                author_id=ev.author_id,
                is_self_bot=False,
                routed_manager_id=routed_manager_id,
                watch_id=watch_id,
                decision=EventDecision.BOT_FILTERED.value,
                payload_summary=_safe_summary(ev, effective_caps=(), reason=reason),
                event_id=ev.event_id or None,
                pool=pool,
            )
            if not inserted:
                return InboundDispatchResult(
                    decision=EventDecision.DEDUPED,
                    deduped=True,
                    event_record=record,
                    routed_manager_id=record.get("routed_manager_id"),
                    watch=watch,
                    reason=f"duplicate dedupe_key {ev.dedupe_key!r}",
                )
            return InboundDispatchResult(
                decision=EventDecision.BOT_FILTERED,
                deduped=False,
                event_record=record,
                routed_manager_id=routed_manager_id,
                watch=watch,
                reason=reason,
            )

    # 5. Human-takeover auto-pause enforcement on matched EntityWatch.
    if watch is not None:
        already_paused = (
            str(watch.get("state") or "") == entity_watch.WatchState.HUMAN_TAKEOVER_PAUSED.value
            or bool(watch.get("human_takeover", False))
        )
        if ev.is_human_takeover_signal and not ev.is_bot:
            paused_model = entity_watch.record_human_activity(
                watch,
                actor=ev.author_id,
                summary=ev.title or f"human activity via {ev.source_kind.value}",
            )
            next_fp = ev.fingerprint or paused_model.last_fingerprint
            updated_watch = await db_autonomy.update_watch(
                watch_id,
                state=paused_model.state.value,
                last_fingerprint=next_fp,
                human_takeover=paused_model.human_takeover,
                metadata=paused_model.metadata,
                pool=pool,
            )
            watch = updated_watch or paused_model.to_dict()
            reason = f"human takeover by {ev.author_id or 'operator'} paused watch {watch_id!r}"
            record, inserted = await db_inbound.record_inbound_event(
                dedupe_key=ev.dedupe_key,
                source_kind=ev.source_kind.value,
                source_ref=ev.source_ref,
                subject_key=ev.subject_key,
                author_id=ev.author_id,
                is_self_bot=False,
                routed_manager_id=routed_manager_id,
                watch_id=watch_id,
                decision=EventDecision.HUMAN_TAKEOVER_PAUSED.value,
                payload_summary=_safe_summary(ev, effective_caps=(), reason=reason),
                event_id=ev.event_id or None,
                pool=pool,
            )
            if not inserted:
                return InboundDispatchResult(
                    decision=EventDecision.DEDUPED,
                    deduped=True,
                    event_record=record,
                    routed_manager_id=record.get("routed_manager_id"),
                    watch=watch,
                    reason=f"duplicate dedupe_key {ev.dedupe_key!r}",
                )
            return InboundDispatchResult(
                decision=EventDecision.HUMAN_TAKEOVER_PAUSED,
                deduped=False,
                event_record=record,
                routed_manager_id=routed_manager_id,
                watch=watch,
                reason=reason,
            )

        if already_paused:
            if ev.fingerprint and ev.fingerprint != str(watch.get("last_fingerprint") or ""):
                updated_watch = await db_autonomy.update_watch(
                    watch_id,
                    state=str(watch["state"]),
                    last_fingerprint=ev.fingerprint,
                    pool=pool,
                )
                if updated_watch is not None:
                    watch = updated_watch
            reason = f"watch {watch_id!r} is paused due to active human takeover"
            record, inserted = await db_inbound.record_inbound_event(
                dedupe_key=ev.dedupe_key,
                source_kind=ev.source_kind.value,
                source_ref=ev.source_ref,
                subject_key=ev.subject_key,
                author_id=ev.author_id,
                is_self_bot=False,
                routed_manager_id=routed_manager_id,
                watch_id=watch_id,
                decision=EventDecision.HUMAN_TAKEOVER_PAUSED.value,
                payload_summary=_safe_summary(ev, effective_caps=(), reason=reason),
                event_id=ev.event_id or None,
                pool=pool,
            )
            if not inserted:
                return InboundDispatchResult(
                    decision=EventDecision.DEDUPED,
                    deduped=True,
                    event_record=record,
                    routed_manager_id=record.get("routed_manager_id"),
                    watch=watch,
                    reason=f"duplicate dedupe_key {ev.dedupe_key!r}",
                )
            return InboundDispatchResult(
                decision=EventDecision.HUMAN_TAKEOVER_PAUSED,
                deduped=False,
                event_record=record,
                routed_manager_id=routed_manager_id,
                watch=watch,
                reason=reason,
            )

        # Keep tracked fingerprint fresh when a new commit/state arrives on an active watch.
        if ev.fingerprint and ev.fingerprint != str(watch.get("last_fingerprint") or ""):
            updated_watch = await db_autonomy.update_watch(
                watch_id,
                state=str(watch["state"]),
                last_fingerprint=ev.fingerprint,
                pool=pool,
            )
            if updated_watch is not None:
                watch = updated_watch

    # 6. Monotonic security ceiling intersection & dispatch audit log.
    effective_caps = tuple(sorted(effective_capabilities_for_event(ev, manager_capabilities)))
    reason = f"dispatched to {routed_manager_id}"
    record, inserted = await db_inbound.record_inbound_event(
        dedupe_key=ev.dedupe_key,
        source_kind=ev.source_kind.value,
        source_ref=ev.source_ref,
        subject_key=ev.subject_key,
        author_id=ev.author_id,
        is_self_bot=False,
        routed_manager_id=routed_manager_id,
        watch_id=watch_id,
        decision=EventDecision.DISPATCHED.value,
        payload_summary=_safe_summary(ev, effective_caps=effective_caps, reason=reason),
        event_id=ev.event_id or None,
        pool=pool,
    )
    if not inserted:
        return InboundDispatchResult(
            decision=EventDecision.DEDUPED,
            deduped=True,
            event_record=record,
            routed_manager_id=record.get("routed_manager_id"),
            watch=watch,
            effective_capabilities=(),
            reason=f"duplicate dedupe_key {ev.dedupe_key!r}",
        )
    return InboundDispatchResult(
        decision=EventDecision.DISPATCHED,
        deduped=False,
        event_record=record,
        routed_manager_id=routed_manager_id,
        watch=watch,
        effective_capabilities=effective_caps,
        reason=reason,
    )
