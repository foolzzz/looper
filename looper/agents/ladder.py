"""The escalation ladder's typed state machine (the escalation ladder design, LD1).

Every function here is pure and derives its result only from durable observations
(``step_check_runs`` and ``step_attempts`` rows, advisor consult states and the task's
budget), so restarting a Planner computes the same level. This module does no IO and
renders no model-visible text: the Planner wiring is a later change and, while the
project's ``ladder`` switch is off, nothing in this module is reached.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Mapping, NamedTuple, Sequence


class LadderLevel(StrEnum):
    """The five ladder levels, in escalation order (the difficulty-selected profile level is not built)."""

    BASE = "base"
    EVIDENCE_RETRY = "evidence_retry"
    ADVISOR = "advisor"
    STRONG = "strong"
    HANDOFF = "handoff"


class FailureClass(StrEnum):
    """Why one required check did not pass; the failure half of a :class:`FailureSignature`."""

    EXIT_NONZERO = "exit_nonzero"
    ARTIFACT_MISSING = "artifact_missing"
    PROTECTED_CHANGED = "protected_changed"


@dataclass(frozen=True)
class FailureSignature:
    """One repeated-failure identity: a check and the class of its failure.

    The normalized output hash is recorded on the check run as evidence but deliberately takes no part in this
    identity: noisy output would otherwise make the same failure look new every time.
    """

    check_id: str
    failure: FailureClass


class ConsultState(StrEnum):
    """The terminal state of an advisor consult a ladder step may react to."""

    BLOCKED = "blocked"
    FAILED = "failed"
    OVER_BUDGET = "over_budget"
    ANSWERED = "answered"


# A consult that came back without usable advice skips the advisor level (the design's migration table).
ADVISOR_BLOCKED_STATES = frozenset(
    {ConsultState.BLOCKED, ConsultState.FAILED, ConsultState.OVER_BUDGET})


@dataclass(frozen=True)
class BudgetVerdict:
    """Whether each budget-gated upgrade is affordable from the task's remaining spend cap.

    A task without a cap can always afford an upgrade. The advisor upgrade needs the price of one consult left;
    the strong upgrade needs at least what the previous attempt cost.
    """

    advisor_ok: bool
    strong_ok: bool

    @classmethod
    def evaluate(cls, *, task_cap_usd: float | None, spent_usd: float,
                 advisor_consult_budget_usd: float, last_attempt_cost_usd: float) -> BudgetVerdict:
        if task_cap_usd is None:
            return cls(True, True)
        remaining = max(0.0, task_cap_usd - spent_usd)
        if remaining <= 0:  # a spent cap affords nothing, whatever the last attempt cost
            return cls(False, False)
        return cls(advisor_ok=remaining >= advisor_consult_budget_usd,
                   strong_ok=remaining >= last_attempt_cost_usd)


class LadderTransition(NamedTuple):
    """The next level and a machine-stable reason; ``reason`` is never empty, including when the level stays."""

    level: LadderLevel
    reason: str


class RetryPolicyKind(StrEnum):
    CLASSIC = "classic"
    LADDER = "ladder"


@dataclass(frozen=True)
class RetryPolicy:
    """Who owns a step's retries. A ladder-managed step gets a fixed three retries (evidence, advisor, strong),
    independent of the project's classic ``max_step_retries``."""

    kind: RetryPolicyKind
    max_step_retries: int

    @classmethod
    def classic(cls, max_step_retries: int) -> RetryPolicy:
        return cls(RetryPolicyKind.CLASSIC, max_step_retries)

    @classmethod
    def ladder(cls) -> RetryPolicy:
        return cls(RetryPolicyKind.LADDER, LADDER_MANAGED_RETRIES)


# One evidence retry, one advisor retry and one strong-profile retry.
LADDER_MANAGED_RETRIES = 3

# A check run that never passed. A "passed" run that changed a protected path is also a failure
# (mirrors looper.agents.acceptance_result.ResultState.of without importing its DB-facing module).
_NON_PASSED_STATES = frozenset({"failed", "error", "stale"})


def _failed(row: Mapping[str, object]) -> bool:
    return row.get("state") in _NON_PASSED_STATES or bool(row.get("protected_changed"))


def _failure_class(row: Mapping[str, object]) -> FailureClass:
    # A protected-path change fails the gate even when the command itself exited cleanly, so it wins.
    if row.get("protected_changed"):
        return FailureClass.PROTECTED_CHANGED
    if row.get("type") == "artifact":
        return FailureClass.ARTIFACT_MISSING
    return FailureClass.EXIT_NONZERO


def signature_of(check_runs: Sequence[Mapping[str, object]]) -> tuple[FailureSignature, ...]:
    """One distinct :class:`FailureSignature` per failed **required** check, sorted for a stable identity.

    Advisory checks and runs that passed cleanly never produce a signature. Several runs of the same check
    collapse to one signature; two different failure classes of one check stay distinct.
    """
    signatures = {
        FailureSignature(str(row["check_id"]), _failure_class(row))
        for row in check_runs
        if row.get("required") and _failed(row)
    }
    return tuple(sorted(signatures, key=lambda item: (item.check_id, item.failure.value)))


def _strong_or_handoff(budget: BudgetVerdict, strong_profile_configured: bool, *,
                       reason: str) -> LadderTransition:
    # The budget gate runs before choosing the profile: an unaffordable upgrade hands off for budget regardless.
    if not budget.strong_ok:
        return LadderTransition(LadderLevel.HANDOFF, "budget")
    if not strong_profile_configured:
        return LadderTransition(LadderLevel.HANDOFF, "no_strong_profile")
    return LadderTransition(LadderLevel.STRONG, reason)


def next_level(*, current: LadderLevel, signatures: Sequence[FailureSignature],
               signature_counts: Mapping[FailureSignature, int], repeat: int,
               advisor_enabled: bool, consult_state: ConsultState | None,
               strong_profile_configured: bool, budget: BudgetVerdict) -> LadderTransition:
    """The ladder's next level from rows the Planner already holds; pure, so a restart reaches the same answer.

    ``signatures`` are this turn's failed required checks; ``signature_counts`` how often each signature has
    appeared across the step's attempts. Worker run errors, timeouts and rejected reviews (no failed required
    check) never move the ladder: they keep the classic flow. At the advisor level the caller passes the
    signatures of the latest check results (still failing), not only this turn's new ones, so that a consult
    that ended unanswered can escalate.
    """
    if current is LadderLevel.HANDOFF:
        return LadderTransition(LadderLevel.HANDOFF, "already_handed_off")
    if not signatures:
        return LadderTransition(current, "no_required_check_failure")
    if current is LadderLevel.BASE:
        return LadderTransition(LadderLevel.EVIDENCE_RETRY, "required_check_failed_first_time")
    if current is LadderLevel.EVIDENCE_RETRY:
        if not any(signature_counts.get(signature, 0) >= repeat for signature in signatures):
            return LadderTransition(LadderLevel.EVIDENCE_RETRY, "below_repeat_threshold")
        if not advisor_enabled:
            return LadderTransition(LadderLevel.HANDOFF, "advisor_disabled")
        if not budget.advisor_ok:
            return LadderTransition(LadderLevel.HANDOFF, "budget")
        return LadderTransition(LadderLevel.ADVISOR, "repeat_threshold_reached")
    if current is LadderLevel.ADVISOR:
        if consult_state in ADVISOR_BLOCKED_STATES:
            return _strong_or_handoff(budget, strong_profile_configured,
                                      reason="advisor_consult_unanswered")
        if consult_state is ConsultState.ANSWERED:
            return _strong_or_handoff(budget, strong_profile_configured,
                                      reason="required_check_still_failing_after_advice")
        # No consult recorded, or it has not finished: only an explicit answer moves the ladder on.
        return LadderTransition(LadderLevel.ADVISOR, "advisor_consult_pending")
    if current is LadderLevel.STRONG:
        return LadderTransition(LadderLevel.HANDOFF, "strong_profile_attempt_failed")
    return LadderTransition(LadderLevel.HANDOFF, "already_handed_off")
