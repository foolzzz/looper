"""Durable EntityWatch state machine and Fingerprint-Guarded Action Gate.

Tracks long-lived external entities (pull requests, incidents, deployments,
tickets) with:
- Typed ``WatchState`` enum and explicit validated transition table;
- Automatic 3-strike auto-remediation circuit breaker (``attempt_count >= max_attempts``
  -> ``circuit_broken``, flagging operator Gate escalation);
- Automatic human-takeover auto-pause (``record_human_activity`` -> ``human_takeover_paused``);
- Bot allowlist filtering for automated review comments;
- Fingerprint-Guarded Action Gate (``verify_action_fingerprint`` raising
  ``FingerprintDriftError`` / HTTP 409 ``fingerprint_drifted`` when the remote
  SHA or diff changed before an approved action executes).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Any


class WatchState(str, Enum):
    WATCHING = "watching"
    TRIAGING = "triaging"
    WAITING_GATE = "waiting_gate"
    ACTING = "acting"
    HUMAN_TAKEOVER_PAUSED = "human_takeover_paused"
    CIRCUIT_BROKEN = "circuit_broken"
    RESOLVED = "resolved"


VALID_TRANSITIONS: Mapping[WatchState, frozenset[WatchState]] = MappingProxyType(
    {
        WatchState.WATCHING: frozenset({
            WatchState.TRIAGING,
            WatchState.WAITING_GATE,
            WatchState.HUMAN_TAKEOVER_PAUSED,
            WatchState.CIRCUIT_BROKEN,
            WatchState.RESOLVED,
        }),
        WatchState.TRIAGING: frozenset({
            WatchState.WATCHING,
            WatchState.WAITING_GATE,
            WatchState.ACTING,
            WatchState.HUMAN_TAKEOVER_PAUSED,
            WatchState.CIRCUIT_BROKEN,
            WatchState.RESOLVED,
        }),
        WatchState.WAITING_GATE: frozenset({
            WatchState.ACTING,
            WatchState.WATCHING,
            WatchState.HUMAN_TAKEOVER_PAUSED,
            WatchState.CIRCUIT_BROKEN,
            WatchState.RESOLVED,
        }),
        WatchState.ACTING: frozenset({
            WatchState.WATCHING,
            WatchState.TRIAGING,
            WatchState.WAITING_GATE,
            WatchState.HUMAN_TAKEOVER_PAUSED,
            WatchState.CIRCUIT_BROKEN,
            WatchState.RESOLVED,
        }),
        WatchState.HUMAN_TAKEOVER_PAUSED: frozenset({
            WatchState.WATCHING,
            WatchState.RESOLVED,
        }),
        WatchState.CIRCUIT_BROKEN: frozenset({
            WatchState.WATCHING,
            WatchState.WAITING_GATE,
            WatchState.RESOLVED,
        }),
        WatchState.RESOLVED: frozenset({
            WatchState.WATCHING,
        }),
    }
)


class WatchError(ValueError):
    """Base typed error for EntityWatch invariant violations."""

    code: str = "invalid"


class InvalidWatchTransitionError(WatchError):
    """Raised when a watch state transition violates ``VALID_TRANSITIONS``."""

    code: str = "conflict"

    def __init__(self, current: WatchState, target: WatchState, message: str | None = None) -> None:
        self.current = current
        self.target = target
        super().__init__(
            message or f"invalid watch transition: {current.value!r} -> {target.value!r}"
        )


class FingerprintDriftError(WatchError):
    """Raised when a watched entity's remote fingerprint changed before execution (409)."""

    code: str = "fingerprint_drifted"

    def __init__(
        self,
        *,
        watch_id: str,
        expected_fingerprint: str,
        actual_fingerprint: str,
    ) -> None:
        self.watch_id = watch_id
        self.expected_fingerprint = expected_fingerprint
        self.actual_fingerprint = actual_fingerprint
        super().__init__(
            f"fingerprint drifted for watch {watch_id!r}: "
            f"expected {expected_fingerprint!r}, current is {actual_fingerprint!r}"
        )


@dataclass(frozen=True)
class EntityWatch:
    """In-memory typed snapshot of an ``entity_watches`` row."""

    watch_id: str
    manager_id: str
    entity_kind: str
    entity_ref: str
    state: WatchState = WatchState.WATCHING
    last_fingerprint: str = ""
    attempt_count: int = 0
    max_attempts: int = 3
    human_takeover: bool = False
    bot_allowlist: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    updated_at: str | None = None
    created_at: str | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> EntityWatch:
        state_val = raw.get("state", WatchState.WATCHING.value)
        state = state_val if isinstance(state_val, WatchState) else WatchState(str(state_val))
        allowlist = raw.get("bot_allowlist")
        if allowlist is None:
            allowlist = raw.get("bot_allowlist_json") or ()
        metadata = raw.get("metadata")
        if metadata is None:
            metadata = raw.get("metadata_json") or {}
        return cls(
            watch_id=str(raw.get("watch_id") or ""),
            manager_id=str(raw.get("manager_id") or ""),
            entity_kind=str(raw.get("entity_kind") or ""),
            entity_ref=str(raw.get("entity_ref") or ""),
            state=state,
            last_fingerprint=str(raw.get("last_fingerprint") or ""),
            attempt_count=max(0, int(raw.get("attempt_count", 0))),
            max_attempts=max(1, int(raw.get("max_attempts", 3))),
            human_takeover=bool(raw.get("human_takeover", False)),
            bot_allowlist=tuple(str(b).strip() for b in allowlist if str(b).strip()),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
            updated_at=str(raw["updated_at"]) if raw.get("updated_at") is not None else None,
            created_at=str(raw["created_at"]) if raw.get("created_at") is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "watch_id": self.watch_id,
            "manager_id": self.manager_id,
            "entity_kind": self.entity_kind,
            "entity_ref": self.entity_ref,
            "state": self.state.value,
            "last_fingerprint": self.last_fingerprint,
            "attempt_count": self.attempt_count,
            "max_attempts": self.max_attempts,
            "human_takeover": self.human_takeover,
            "bot_allowlist": list(self.bot_allowlist),
            "metadata": dict(self.metadata),
            "updated_at": self.updated_at,
            "created_at": self.created_at,
        }


def _coerce_watch(watch: EntityWatch | Mapping[str, Any]) -> EntityWatch:
    return watch if isinstance(watch, EntityWatch) else EntityWatch.from_mapping(watch)


def parse_watch_state(value: WatchState | str) -> WatchState:
    if isinstance(value, WatchState):
        return value
    try:
        return WatchState(str(value))
    except ValueError:
        allowed = ", ".join(s.value for s in WatchState)
        raise WatchError(f"unknown watch state {value!r}; expected one of: {allowed}") from None


def validate_transition(current: WatchState, target: WatchState) -> None:
    """Validate that ``current -> target`` is permitted by ``VALID_TRANSITIONS``."""
    if current == target:
        return
    if target not in VALID_TRANSITIONS[current]:
        raise InvalidWatchTransitionError(current, target)


def transition_watch(
    watch: EntityWatch | Mapping[str, Any],
    target_state: WatchState | str,
    *,
    fingerprint: str | None = None,
    increment_attempt: bool = False,
    reset_attempts: bool = False,
    clear_human_takeover: bool = False,
    reason: str = "",
) -> tuple[EntityWatch, bool]:
    """Advance ``watch`` to ``target_state`` enforcing transitions and 3-strike breaker.

    Returns ``(updated_watch, circuit_breaker_tripped)``.
    When ``attempt_count`` reaches or exceeds ``max_attempts`` during remediation,
    the watch automatically transitions to ``WatchState.CIRCUIT_BROKEN`` and marks
    ``metadata["escalate_to_gate"] = True``.
    """
    current = _coerce_watch(watch)
    target = parse_watch_state(target_state)
    validate_transition(current.state, target)

    meta = dict(current.metadata)
    if reason:
        meta["last_transition_reason"] = reason

    attempt_count = 0 if reset_attempts else current.attempt_count
    if increment_attempt:
        attempt_count += 1

    human_takeover = current.human_takeover
    if target is WatchState.HUMAN_TAKEOVER_PAUSED:
        human_takeover = True
    elif target is WatchState.WATCHING and (
        clear_human_takeover or current.state is WatchState.HUMAN_TAKEOVER_PAUSED
    ):
        human_takeover = False

    next_fingerprint = current.last_fingerprint if fingerprint is None else str(fingerprint).strip()

    # 3-strike auto-remediation circuit breaker: if attempts hit max_attempts while
    # acting or recording a failed attempt, force circuit_broken and escalate to Gate.
    tripped = False
    final_state = target
    if (
        (increment_attempt or target is WatchState.ACTING)
        and attempt_count >= current.max_attempts
        and target not in (WatchState.RESOLVED, WatchState.HUMAN_TAKEOVER_PAUSED)
    ):
        final_state = WatchState.CIRCUIT_BROKEN
        tripped = True
        meta["circuit_breaker_tripped"] = True
        meta["circuit_breaker_reason"] = reason or "max_attempts_reached"
        meta["escalate_to_gate"] = True
    elif final_state is WatchState.WATCHING and reset_attempts:
        meta.pop("circuit_breaker_tripped", None)
        meta.pop("circuit_breaker_reason", None)
        meta.pop("escalate_to_gate", None)

    updated = replace(
        current,
        state=final_state,
        last_fingerprint=next_fingerprint,
        attempt_count=attempt_count,
        human_takeover=human_takeover,
        metadata=meta,
    )
    return updated, tripped


def record_remediation_attempt(
    watch: EntityWatch | Mapping[str, Any],
    *,
    succeeded: bool,
    reason: str = "",
) -> tuple[EntityWatch, bool]:
    """Record a remediation attempt; trips 3-strike circuit breaker on repeated failure."""
    current = _coerce_watch(watch)
    if succeeded:
        updated, _ = transition_watch(
            current,
            WatchState.WATCHING,
            reset_attempts=True,
            reason=reason or "remediation_succeeded",
        )
        return updated, False
    return transition_watch(
        current,
        WatchState.TRIAGING if current.state is WatchState.ACTING else current.state,
        increment_attempt=True,
        reason=reason or "remediation_failed",
    )


def record_human_activity(
    watch: EntityWatch | Mapping[str, Any],
    *,
    actor: str = "",
    summary: str = "",
) -> EntityWatch:
    """Automatically pause a watch when a human takes over the tracked entity."""
    current = _coerce_watch(watch)
    meta = dict(current.metadata)
    if actor:
        meta["human_takeover_actor"] = actor.strip()
    if summary:
        meta["human_takeover_summary"] = summary.strip()
    if current.state is WatchState.RESOLVED:
        return replace(current, human_takeover=True, metadata=meta)
    validate_transition(current.state, WatchState.HUMAN_TAKEOVER_PAUSED)
    return replace(
        current,
        state=WatchState.HUMAN_TAKEOVER_PAUSED,
        human_takeover=True,
        metadata=meta,
    )


def _normalize_actor(name: str) -> str:
    return name.strip().lower().lstrip("@")


def is_bot_comment_allowed(
    watch_or_allowlist: EntityWatch | Mapping[str, Any] | Sequence[str],
    *,
    author: str,
    is_bot: bool = True,
) -> bool:
    """Return True if a comment should be processed rather than ignored as bot noise.

    Human comments (``is_bot=False``) pass through. Automated bot comments pass only
    when ``author`` explicitly matches an entry in ``bot_allowlist`` (case-insensitive,
    ignoring leading ``@``).
    """
    if not is_bot:
        return True
    normalized_author = _normalize_actor(author)
    if not normalized_author:
        return False
    if isinstance(watch_or_allowlist, EntityWatch):
        allowlist = watch_or_allowlist.bot_allowlist
    elif isinstance(watch_or_allowlist, Mapping):
        allowlist = _coerce_watch(watch_or_allowlist).bot_allowlist
    else:
        allowlist = tuple(str(item) for item in watch_or_allowlist)
    allowed = {_normalize_actor(entry) for entry in allowlist if _normalize_actor(entry)}
    return normalized_author in allowed


def filter_automated_comments(
    watch: EntityWatch | Mapping[str, Any],
    comments: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Keep human comments and allowlisted bot comments; drop non-allowlisted bot noise."""
    coerced = _coerce_watch(watch)
    kept: list[dict[str, Any]] = []
    for comment in comments:
        author = str(comment.get("author") or "")
        is_bot = bool(
            comment.get("is_bot")
            or str(comment.get("author_type") or "").lower() == "bot"
            or author.strip().lower().endswith("[bot]")
        )
        if is_bot_comment_allowed(coerced, author=author, is_bot=is_bot):
            kept.append(dict(comment))
    return kept


def verify_action_fingerprint(
    watch: EntityWatch | Mapping[str, Any],
    expected_fingerprint: str,
) -> dict[str, Any]:
    """Fingerprint-Guarded Action Gate.

    Raises ``FingerprintDriftError`` (mapped to HTTP 409 ``fingerprint_drifted``)
    whenever the entity's tracked fingerprint is missing or differs from
    ``expected_fingerprint`` (e.g., new commits landed after Gate approval).
    """
    current = _coerce_watch(watch)
    expected = (expected_fingerprint or "").strip()
    if not expected:
        raise WatchError("expected_fingerprint must be a non-empty string")
    actual = current.last_fingerprint.strip()
    if not actual or actual != expected:
        raise FingerprintDriftError(
            watch_id=current.watch_id,
            expected_fingerprint=expected,
            actual_fingerprint=actual,
        )
    paused_or_blocked = current.state in (
        WatchState.HUMAN_TAKEOVER_PAUSED,
        WatchState.CIRCUIT_BROKEN,
        WatchState.RESOLVED,
    )
    return {
        "verified": True,
        "watch_id": current.watch_id,
        "fingerprint": actual,
        "state": current.state.value,
        "action_permitted": not paused_or_blocked,
    }
