"""L0-L3 Trust Graduation & Bounded Zero-Tool Working-Scratchpad Tidy-up.

Enforces two core Digital Employee safety invariants:
1. High/Critical Stakes Floor: regardless of historical successes or configured
   promotion level, ``high`` and ``critical`` stakes actions ALWAYS require at
   least ``L1_confirm`` (or stricter ``L0_suggest``) operator Gate confirmation.
   Consecutive rejections, failures, or rollbacks trigger an automatic demotion
   circuit breaker once ``consecutive_rejections >= auto_demote_threshold``.
2. Bounded Zero-Tool Working-Scratchpad Tidy-up: deterministic archival of
   duplicate, stale, or over-budget unpinned entries strictly within the
   employee's own ephemeral scratchpad (never mutating authoritative vault
   notes or Playbooks), with atomic ``undo_tidy_batch`` reversal.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from ..db import digital_employee_autonomy as db_autonomy


class AutonomyLevel(str, Enum):
    L0_SUGGEST = "L0_suggest"
    L1_CONFIRM = "L1_confirm"
    L2_ACT_NOTIFY = "L2_act_notify"
    L3_SILENT = "L3_silent"


class StakesLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class TrustOutcome(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


AUTONOMY_ORDER: tuple[AutonomyLevel, ...] = (
    AutonomyLevel.L0_SUGGEST,
    AutonomyLevel.L1_CONFIRM,
    AutonomyLevel.L2_ACT_NOTIFY,
    AutonomyLevel.L3_SILENT,
)
_AUTONOMY_RANK: dict[AutonomyLevel, int] = {lvl: idx for idx, lvl in enumerate(AUTONOMY_ORDER)}

STAKES_ORDER: tuple[StakesLevel, ...] = (
    StakesLevel.LOW,
    StakesLevel.MEDIUM,
    StakesLevel.HIGH,
    StakesLevel.CRITICAL,
)
_STAKES_RANK: dict[StakesLevel, int] = {lvl: idx for idx, lvl in enumerate(STAKES_ORDER)}
HIGH_STAKES: frozenset[StakesLevel] = frozenset({StakesLevel.HIGH, StakesLevel.CRITICAL})

DEFAULT_PROMOTION_THRESHOLD = 5
DEFAULT_SCRATCHPAD_MAX_ACTIVE = 50
DEFAULT_SCRATCHPAD_STALE_DAYS = 14


def parse_autonomy_level(value: AutonomyLevel | str) -> AutonomyLevel:
    if isinstance(value, AutonomyLevel):
        return value
    try:
        return AutonomyLevel(str(value))
    except ValueError:
        allowed = ", ".join(lvl.value for lvl in AUTONOMY_ORDER)
        raise ValueError(f"unknown autonomy_level {value!r}; expected one of: {allowed}") from None


def parse_stakes_level(value: StakesLevel | str) -> StakesLevel:
    if isinstance(value, StakesLevel):
        return value
    try:
        return StakesLevel(str(value))
    except ValueError:
        allowed = ", ".join(lvl.value for lvl in STAKES_ORDER)
        raise ValueError(f"unknown stakes_level {value!r}; expected one of: {allowed}") from None


def parse_trust_outcome(value: TrustOutcome | str) -> TrustOutcome:
    if isinstance(value, TrustOutcome):
        return value
    try:
        return TrustOutcome(str(value))
    except ValueError:
        allowed = ", ".join(item.value for item in TrustOutcome)
        raise ValueError(f"unknown outcome {value!r}; expected one of: {allowed}") from None


@dataclass(frozen=True)
class TrustPolicy:
    policy_id: str
    manager_id: str
    action_class: str
    stakes_level: StakesLevel = StakesLevel.MEDIUM
    autonomy_level: AutonomyLevel = AutonomyLevel.L1_CONFIRM
    consecutive_successes: int = 0
    consecutive_rejections: int = 0
    auto_demote_threshold: int = 2
    updated_at: str | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> TrustPolicy:
        return cls(
            policy_id=str(raw.get("policy_id") or ""),
            manager_id=str(raw.get("manager_id") or ""),
            action_class=str(raw.get("action_class") or ""),
            stakes_level=parse_stakes_level(raw.get("stakes_level", StakesLevel.MEDIUM)),
            autonomy_level=parse_autonomy_level(raw.get("autonomy_level", AutonomyLevel.L1_CONFIRM)),
            consecutive_successes=max(0, int(raw.get("consecutive_successes", 0))),
            consecutive_rejections=max(0, int(raw.get("consecutive_rejections", 0))),
            auto_demote_threshold=max(1, int(raw.get("auto_demote_threshold", 2))),
            updated_at=str(raw["updated_at"]) if raw.get("updated_at") is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_id": self.policy_id,
            "manager_id": self.manager_id,
            "action_class": self.action_class,
            "stakes_level": self.stakes_level.value,
            "autonomy_level": self.autonomy_level.value,
            "consecutive_successes": self.consecutive_successes,
            "consecutive_rejections": self.consecutive_rejections,
            "auto_demote_threshold": self.auto_demote_threshold,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class TrustDecision:
    effective_autonomy: AutonomyLevel
    configured_autonomy: AutonomyLevel
    stakes_level: StakesLevel
    requires_gate: bool
    clamped_by_stakes: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective_autonomy": self.effective_autonomy.value,
            "configured_autonomy": self.configured_autonomy.value,
            "stakes_level": self.stakes_level.value,
            "requires_gate": self.requires_gate,
            "clamped_by_stakes": self.clamped_by_stakes,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class TrustOutcomeResult:
    policy: TrustPolicy
    decision: TrustDecision
    outcome: TrustOutcome
    previous_autonomy: AutonomyLevel
    new_autonomy: AutonomyLevel
    demoted: bool
    promotion_eligible: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy.to_dict(),
            "decision": self.decision.to_dict(),
            "outcome": self.outcome.value,
            "previous_autonomy": self.previous_autonomy.value,
            "new_autonomy": self.new_autonomy.value,
            "demoted": self.demoted,
            "promotion_eligible": self.promotion_eligible,
            "reason": self.reason,
        }


def _coerce_policy(policy: TrustPolicy | Mapping[str, Any]) -> TrustPolicy:
    return policy if isinstance(policy, TrustPolicy) else TrustPolicy.from_mapping(policy)


def _max_stakes(a: StakesLevel, b: StakesLevel) -> StakesLevel:
    return a if _STAKES_RANK[a] >= _STAKES_RANK[b] else b


def _demote_one_tier(level: AutonomyLevel) -> AutonomyLevel:
    idx = _AUTONOMY_RANK[level]
    return AUTONOMY_ORDER[max(0, idx - 1)]


def evaluate_autonomy(
    policy: TrustPolicy | Mapping[str, Any],
    stakes: StakesLevel | str | None = None,
) -> TrustDecision:
    """Evaluate effective autonomy level for an action.

    ``high`` and ``critical`` stakes ALWAYS clamp effective autonomy to at most
    ``L1_confirm`` (preserving ``L0_suggest`` if configured even more strictly),
    ensuring an operator Gate is always required regardless of trust promotion.
    """
    coerced = _coerce_policy(policy)
    effective_stakes = (
        _max_stakes(coerced.stakes_level, parse_stakes_level(stakes))
        if stakes is not None
        else coerced.stakes_level
    )
    configured = coerced.autonomy_level

    clamped = False
    effective = configured
    if effective_stakes in HIGH_STAKES and _AUTONOMY_RANK[configured] > _AUTONOMY_RANK[AutonomyLevel.L1_CONFIRM]:
        effective = AutonomyLevel.L1_CONFIRM
        clamped = True
        reason = f"{effective_stakes.value} stakes always require L1_confirm or stricter"
    else:
        reason = f"policy autonomy {configured.value} applied for {effective_stakes.value} stakes"

    requires_gate = effective in (AutonomyLevel.L0_SUGGEST, AutonomyLevel.L1_CONFIRM)
    return TrustDecision(
        effective_autonomy=effective,
        configured_autonomy=configured,
        stakes_level=effective_stakes,
        requires_gate=requires_gate,
        clamped_by_stakes=clamped,
        reason=reason,
    )


def record_trust_outcome(
    policy: TrustPolicy | Mapping[str, Any],
    *,
    outcome: TrustOutcome | str,
    promotion_threshold: int = DEFAULT_PROMOTION_THRESHOLD,
) -> TrustOutcomeResult:
    """Update trust counters and run the automatic demotion circuit breaker.

    - ``approved``: increments ``consecutive_successes`` and resets
      ``consecutive_rejections``. Reports ``promotion_eligible`` only when
      stakes permit promoting to the next tier (never above ``L1_confirm`` for
      ``high``/``critical`` stakes).
    - ``rejected`` | ``failed`` | ``rolled_back``: resets ``consecutive_successes``
      and increments ``consecutive_rejections``. Once
      ``consecutive_rejections >= auto_demote_threshold``, automatically demotes
      ``autonomy_level`` one tier (floored at ``L0_suggest``) and resets
      ``consecutive_rejections`` to 0.
    """
    coerced = _coerce_policy(policy)
    parsed_outcome = parse_trust_outcome(outcome)
    prev_level = coerced.autonomy_level

    if parsed_outcome is TrustOutcome.APPROVED:
        new_successes = coerced.consecutive_successes + 1
        updated = replace(
            coerced,
            consecutive_successes=new_successes,
            consecutive_rejections=0,
        )
        decision = evaluate_autonomy(updated)
        max_rank = (
            _AUTONOMY_RANK[AutonomyLevel.L1_CONFIRM]
            if updated.stakes_level in HIGH_STAKES
            else len(AUTONOMY_ORDER) - 1
        )
        can_promote = (
            new_successes >= max(1, promotion_threshold)
            and _AUTONOMY_RANK[updated.autonomy_level] < max_rank
        )
        return TrustOutcomeResult(
            policy=updated,
            decision=decision,
            outcome=parsed_outcome,
            previous_autonomy=prev_level,
            new_autonomy=updated.autonomy_level,
            demoted=False,
            promotion_eligible=can_promote,
            reason="approved outcome recorded",
        )

    new_rejections = coerced.consecutive_rejections + 1
    demoted = False
    new_level = prev_level
    reason = f"{parsed_outcome.value} recorded ({new_rejections}/{coerced.auto_demote_threshold})"

    if new_rejections >= coerced.auto_demote_threshold:
        candidate_level = _demote_one_tier(prev_level)
        demoted = candidate_level != prev_level
        new_level = candidate_level
        new_rejections = 0
        reason = (
            f"auto-demoted from {prev_level.value} to {new_level.value} after "
            f"{coerced.auto_demote_threshold} consecutive negative outcomes"
            if demoted
            else f"already at minimum autonomy {prev_level.value} after {coerced.auto_demote_threshold} negative outcomes"
        )

    updated = replace(
        coerced,
        autonomy_level=new_level,
        consecutive_successes=0,
        consecutive_rejections=new_rejections,
    )
    decision = evaluate_autonomy(updated)
    return TrustOutcomeResult(
        policy=updated,
        decision=decision,
        outcome=parsed_outcome,
        previous_autonomy=prev_level,
        new_autonomy=new_level,
        demoted=demoted,
        promotion_eligible=False,
        reason=reason,
    )


# --- Bounded Zero-Tool Working-Scratchpad Tidy-up ---


@dataclass(frozen=True)
class ScratchpadEntry:
    entry_id: str
    manager_id: str
    key: str
    content: str = ""
    pinned: bool = False
    archived: bool = False
    tidy_batch_id: str | None = None
    updated_at: datetime | None = None
    created_at: datetime | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ScratchpadEntry:
        return cls(
            entry_id=str(raw.get("entry_id") or ""),
            manager_id=str(raw.get("manager_id") or ""),
            key=str(raw.get("key") or ""),
            content=str(raw.get("content") or ""),
            pinned=bool(raw.get("pinned", False)),
            archived=bool(raw.get("archived", False)),
            tidy_batch_id=str(raw["tidy_batch_id"]) if raw.get("tidy_batch_id") else None,
            updated_at=_parse_dt(raw.get("updated_at")),
            created_at=_parse_dt(raw.get("created_at")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "manager_id": self.manager_id,
            "key": self.key,
            "content": self.content,
            "pinned": self.pinned,
            "archived": self.archived,
            "tidy_batch_id": self.tidy_batch_id,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


@dataclass(frozen=True)
class TidyPlan:
    """Deterministic zero-tool archival plan strictly for ephemeral scratchpad entries."""

    batch_id: str
    archive_entry_ids: tuple[str, ...]
    kept_entry_ids: tuple[str, ...]
    reasons: Mapping[str, str]
    total_active_before: int
    total_active_after: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "archive_entry_ids": list(self.archive_entry_ids),
            "kept_entry_ids": list(self.kept_entry_ids),
            "reasons": dict(self.reasons),
            "total_active_before": self.total_active_before,
            "total_active_after": self.total_active_after,
        }


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _entry_ts(entry: ScratchpadEntry) -> datetime:
    return entry.updated_at or entry.created_at or datetime.min.replace(tzinfo=timezone.utc)


def plan_scratchpad_tidy(
    entries: Sequence[ScratchpadEntry | Mapping[str, Any]],
    *,
    max_active: int = DEFAULT_SCRATCHPAD_MAX_ACTIVE,
    stale_days: int = DEFAULT_SCRATCHPAD_STALE_DAYS,
    now: datetime | None = None,
    batch_id: str | None = None,
) -> TidyPlan:
    """Compute a deterministic, zero-tool archival plan for an employee's scratchpad.

    Rules (strictly scoped to ephemeral scratchpad entries; never touches vault or Playbooks):
    1. Pinned entries are never archived.
    2. Older duplicate unpinned entries sharing the same ``key`` are archived
       (``duplicate_key``), keeping the newest entry per key.
    3. Unpinned entries older than ``stale_days`` are archived (``stale``).
    4. If active entries still exceed ``max_active``, the oldest remaining
       unpinned entries are archived (``over_max_active``) until bounded.
    """
    if max_active < 0:
        raise ValueError("max_active must be >= 0")
    if stale_days < 0:
        raise ValueError("stale_days must be >= 0")

    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    cutoff = current_time - timedelta(days=stale_days)

    coerced = [
        item if isinstance(item, ScratchpadEntry) else ScratchpadEntry.from_mapping(item)
        for item in entries
    ]
    active = [e for e in coerced if not e.archived]
    total_before = len(active)

    pinned = [e for e in active if e.pinned]
    unpinned = [e for e in active if not e.pinned]

    reasons: dict[str, str] = {}
    surviving_unpinned: list[ScratchpadEntry] = []

    # Step 1: deduplicate unpinned entries by key (keep newest by updated_at, entry_id).
    seen_keys: set[str] = set()
    by_newest = sorted(unpinned, key=lambda e: (_entry_ts(e), e.entry_id), reverse=True)
    deduped: list[ScratchpadEntry] = []
    for entry in by_newest:
        norm_key = entry.key.strip().lower()
        if norm_key and norm_key in seen_keys:
            reasons[entry.entry_id] = "duplicate_key"
            continue
        if norm_key:
            seen_keys.add(norm_key)
        deduped.append(entry)

    # Step 2: archive stale unpinned entries.
    for entry in deduped:
        if _entry_ts(entry) < cutoff:
            reasons[entry.entry_id] = "stale"
        else:
            surviving_unpinned.append(entry)

    # Step 3: enforce max_active cap by archiving oldest remaining unpinned entries.
    allowed_unpinned = max(0, max_active - len(pinned))
    if len(surviving_unpinned) > allowed_unpinned:
        # surviving_unpinned is currently sorted newest-first.
        excess = surviving_unpinned[allowed_unpinned:]
        surviving_unpinned = surviving_unpinned[:allowed_unpinned]
        for entry in excess:
            reasons[entry.entry_id] = "over_max_active"

    archive_ids = tuple(
        e.entry_id for e in sorted(unpinned, key=lambda e: (_entry_ts(e), e.entry_id))
        if e.entry_id in reasons
    )
    kept_set = {e.entry_id for e in pinned} | {e.entry_id for e in surviving_unpinned}
    kept_ids = tuple(
        e.entry_id for e in sorted(active, key=lambda e: (_entry_ts(e), e.entry_id), reverse=True)
        if e.entry_id in kept_set
    )
    resolved_batch_id = batch_id or f"tidy-{uuid.uuid4().hex[:12]}"
    return TidyPlan(
        batch_id=resolved_batch_id,
        archive_entry_ids=archive_ids,
        kept_entry_ids=kept_ids,
        reasons=reasons,
        total_active_before=total_before,
        total_active_after=len(kept_ids),
    )


def apply_tidy_plan_entries(
    entries: Sequence[ScratchpadEntry | Mapping[str, Any]],
    plan: TidyPlan,
) -> list[ScratchpadEntry]:
    """Pure helper: apply a ``TidyPlan`` to an in-memory sequence of scratchpad entries."""
    to_archive = set(plan.archive_entry_ids)
    result: list[ScratchpadEntry] = []
    for raw in entries:
        entry = raw if isinstance(raw, ScratchpadEntry) else ScratchpadEntry.from_mapping(raw)
        if entry.entry_id in to_archive and not entry.pinned and not entry.archived:
            result.append(replace(entry, archived=True, tidy_batch_id=plan.batch_id))
        else:
            result.append(entry)
    return result


def revert_tidy_batch_entries(
    entries: Sequence[ScratchpadEntry | Mapping[str, Any]],
    batch_id: str,
) -> list[ScratchpadEntry]:
    """Pure helper: reverse a ``tidy_batch_id`` on an in-memory sequence of scratchpad entries."""
    result: list[ScratchpadEntry] = []
    for raw in entries:
        entry = raw if isinstance(raw, ScratchpadEntry) else ScratchpadEntry.from_mapping(raw)
        if entry.archived and entry.tidy_batch_id == batch_id:
            result.append(replace(entry, archived=False, tidy_batch_id=None))
        else:
            result.append(entry)
    return result


async def undo_tidy_batch(
    batch_id: str,
    *,
    manager_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    """Restore every scratchpad entry archived under ``batch_id`` in PostgreSQL."""
    cleaned = (batch_id or "").strip()
    if not cleaned:
        raise ValueError("batch_id must be a non-empty string")
    restored = await db_autonomy.undo_scratchpad_tidy_batch(
        cleaned,
        manager_id=manager_id,
        pool=pool,
    )
    return {
        "batch_id": cleaned,
        "restored_count": len(restored),
        "restored_entry_ids": [row["entry_id"] for row in restored],
        "entries": restored,
    }
