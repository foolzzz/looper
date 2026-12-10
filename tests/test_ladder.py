"""The escalation ladder's typed state machine (LD1): pure functions, no database and no model-visible output.

The transition cases cover every row of the ladder migration table:
base -> evidence_retry -> advisor -> strong -> handoff, including the budget and
configuration shortcuts that go straight to handoff.
"""

from __future__ import annotations

import pytest

from looper.agents.ladder import (
    ADVISOR_BLOCKED_STATES,
    BudgetVerdict,
    ConsultState,
    FailureClass,
    FailureSignature,
    LadderLevel,
    RetryPolicy,
    signature_of,
    next_level,
)
from looper.agents.project_execution import (
    DEFAULT_LADDER_REPEAT,
    LADDER_REPEAT_MAX,
    LADDER_REPEAT_MIN,
    LadderMode,
    ProjectExecution,
    ladder_mode,
    ladder_repeat,
    ladder_strong_profile,
)


def check_row(check_id: str, *, state: str = "failed", required: bool = True, type: str = "command",
              protected_changed: tuple[str, ...] = ()) -> dict:
    """A step_check_runs row as the database returns it (only the fields signature_of reads)."""
    return {
        "check_id": check_id,
        "state": state,
        "required": required,
        "type": type,
        "protected_changed": list(protected_changed),
        "error_kind": "timeout" if state == "error" else None,
        "exit_code": 1 if state == "failed" else 0,
    }


# --- FailureSignature.signature_of ---


@pytest.mark.parametrize(("row", "expected"), [
    (check_row("c1"), FailureSignature("c1", FailureClass.EXIT_NONZERO)),
    (check_row("c1", type="artifact"), FailureSignature("c1", FailureClass.ARTIFACT_MISSING)),
    (check_row("c1", state="passed", protected_changed=("src/app.py",)),
     FailureSignature("c1", FailureClass.PROTECTED_CHANGED)),
    (check_row("c1", state="error"), FailureSignature("c1", FailureClass.EXIT_NONZERO)),
    (check_row("c1", state="stale", type="artifact"), FailureSignature("c1", FailureClass.ARTIFACT_MISSING)),
])
def test_signature_of_maps_each_failed_required_check_to_one_typed_failure(row, expected):
    assert signature_of([row]) == (expected,)


def test_protected_changed_outranks_the_other_failure_classes():
    # A check that reported success still fails the gate when it changed a protected path.
    row = check_row("c1", state="passed", type="artifact", protected_changed=("src/app.py",))
    assert signature_of([row]) == (FailureSignature("c1", FailureClass.PROTECTED_CHANGED),)


def test_signature_of_ignores_passed_advisory_running_and_non_required_checks():
    rows = [
        check_row("passed", state="passed"),
        check_row("running", state="running"),
        check_row("advisory", required=False),
        check_row("advisory-passed", state="passed", required=False, protected_changed=("x",)),
    ]
    assert signature_of(rows) == ()


def test_signature_of_deduplicates_repeated_runs_and_keeps_distinct_failures_apart():
    rows = [
        check_row("c1"),
        check_row("c1"),  # another run of the same check: one signature, not two
        check_row("c1", state="passed", protected_changed=("src/app.py",)),  # a different failure of c1
        check_row("c2", type="artifact"),
    ]
    assert signature_of(rows) == (
        FailureSignature("c1", FailureClass.EXIT_NONZERO),
        FailureSignature("c1", FailureClass.PROTECTED_CHANGED),
        FailureSignature("c2", FailureClass.ARTIFACT_MISSING),
    )


# --- BudgetVerdict ---


def test_budget_verdict_without_a_task_cap_always_allows_each_upgrade():
    verdict = BudgetVerdict.evaluate(task_cap_usd=None, spent_usd=999.0,
                                     advisor_consult_budget_usd=1.0, last_attempt_cost_usd=5.0)
    assert verdict == BudgetVerdict(advisor_ok=True, strong_ok=True)


@pytest.mark.parametrize(("spent", "consult", "last_cost", "advisor_ok", "strong_ok"), [
    (9.0, 1.0, 0.5, True, True),    # exactly the consult price left
    (9.5, 1.0, 0.5, False, True),   # enough for the previous attempt, not for a consult
    (9.6, 1.0, 0.5, False, False),  # neither upgrade is affordable
    (0.0, 1.0, 0.0, True, True),
    (10.0, 0.0, 0.0, False, False),  # a spent cap affords nothing, even a free-looking upgrade
])
def test_budget_verdict_compares_the_remaining_cap_with_each_upgrades_price(
        spent, consult, last_cost, advisor_ok, strong_ok):
    verdict = BudgetVerdict.evaluate(task_cap_usd=10.0, spent_usd=spent,
                                     advisor_consult_budget_usd=consult, last_attempt_cost_usd=last_cost)
    assert verdict == BudgetVerdict(advisor_ok=advisor_ok, strong_ok=strong_ok)


def test_budget_verdict_fails_closed_on_strong_upgrade_when_last_attempt_cost_is_none():
    verdict = BudgetVerdict.evaluate(task_cap_usd=10.0, spent_usd=1.0,
                                     advisor_consult_budget_usd=1.0, last_attempt_cost_usd=None)
    assert verdict == BudgetVerdict(advisor_ok=True, strong_ok=False)


# --- next_level: every row of the ladder migration table ---


def sig(check_id: str = "c1", failure: FailureClass = FailureClass.EXIT_NONZERO) -> FailureSignature:
    return FailureSignature(check_id, failure)


def transition(**kwargs):
    kwargs.setdefault("current", LadderLevel.BASE)
    kwargs.setdefault("signatures", (sig(),))
    kwargs.setdefault("signature_counts", {sig(): 1})
    kwargs.setdefault("repeat", DEFAULT_LADDER_REPEAT)
    kwargs.setdefault("advisor_enabled", True)
    kwargs.setdefault("consult_state", None)
    kwargs.setdefault("strong_profile_configured", True)
    kwargs.setdefault("budget", BudgetVerdict(True, True))
    return next_level(**kwargs)


def test_base_goes_to_evidence_retry_on_the_first_failed_required_check():
    assert transition() == (LadderLevel.EVIDENCE_RETRY, "required_check_failed_first_time")


def test_a_step_without_a_failed_required_check_never_moves_the_ladder():
    # Worker run errors, timeouts and rejected reviews keep the classic flow (decision A3).
    assert transition(signatures=()) == (LadderLevel.BASE, "no_required_check_failure")
    assert transition(current=LadderLevel.ADVISOR, signatures=(),
                      signature_counts={}) == (LadderLevel.ADVISOR, "no_required_check_failure")


def test_evidence_retry_stays_until_the_same_signature_reaches_ladder_repeat():
    counts = {sig(): 1}
    assert transition(current=LadderLevel.EVIDENCE_RETRY, signature_counts=counts, repeat=2) == (
        LadderLevel.EVIDENCE_RETRY, "below_repeat_threshold")
    counts = {sig(): 2}
    assert transition(current=LadderLevel.EVIDENCE_RETRY, signature_counts=counts,
                      repeat=2) == (LadderLevel.ADVISOR, "repeat_threshold_reached")


def test_ladder_repeat_three_needs_a_third_occurrence_before_the_advisor():
    assert transition(current=LadderLevel.EVIDENCE_RETRY, signature_counts={sig(): 2}, repeat=3) == (
        LadderLevel.EVIDENCE_RETRY, "below_repeat_threshold")
    assert transition(current=LadderLevel.EVIDENCE_RETRY, signature_counts={sig(): 3}, repeat=3) == (
        LadderLevel.ADVISOR, "repeat_threshold_reached")


def test_evidence_retry_goes_to_handoff_when_the_advisor_is_disabled():
    assert transition(current=LadderLevel.EVIDENCE_RETRY, signature_counts={sig(): 2},
                      advisor_enabled=False) == (LadderLevel.HANDOFF, "advisor_disabled")


def test_evidence_retry_goes_to_handoff_when_the_advisor_upgrade_cannot_afford_its_consult():
    # Mutation guard: removing the budget check must turn this red.
    assert transition(current=LadderLevel.EVIDENCE_RETRY, signature_counts={sig(): 2},
                      budget=BudgetVerdict(advisor_ok=False, strong_ok=True)) == (
        LadderLevel.HANDOFF, "budget")


@pytest.mark.parametrize("state", sorted(ADVISOR_BLOCKED_STATES, key=lambda s: s.value))
def test_advisor_blocked_failed_or_over_budget_skips_to_strong(state):
    assert transition(current=LadderLevel.ADVISOR, consult_state=state,
                      signature_counts={sig(): 2}) == (
        LadderLevel.STRONG, "advisor_consult_unanswered")


def test_advisor_answered_but_the_required_check_still_fails_goes_to_strong():
    assert transition(current=LadderLevel.ADVISOR, consult_state=ConsultState.ANSWERED,
                      signature_counts={sig(): 3}) == (
        LadderLevel.STRONG, "required_check_still_failing_after_advice")


@pytest.mark.parametrize("state", [None])
def test_advisor_without_an_explicit_answer_stays_put_and_never_reaches_strong(state):
    # An unknown or unfinished consult must not count as answered.
    assert transition(current=LadderLevel.ADVISOR, consult_state=state, signature_counts={sig(): 3}) == (
        LadderLevel.ADVISOR, "advisor_consult_pending")


def test_strong_upgrade_checks_budget_before_the_profile():
    assert transition(current=LadderLevel.ADVISOR, consult_state=ConsultState.ANSWERED,
                      budget=BudgetVerdict(advisor_ok=True, strong_ok=False)) == (
        LadderLevel.HANDOFF, "budget")


def test_strong_upgrade_hands_off_when_no_strong_profile_is_configured():
    # The strong profile defaults to empty, which skips the strong level instead of inventing one.
    assert transition(current=LadderLevel.ADVISOR, consult_state=ConsultState.ANSWERED,
                      strong_profile_configured=False) == (
        LadderLevel.HANDOFF, "no_strong_profile")


def test_strong_that_still_fails_hands_off_with_a_user_gate_reason():
    assert transition(current=LadderLevel.STRONG, signature_counts={sig(): 4}) == (
        LadderLevel.HANDOFF, "strong_profile_attempt_failed")


def test_handoff_is_terminal_and_every_transition_carries_a_non_empty_reason():
    for level in LadderLevel:
        moved = transition(current=level, signatures=(sig(),) if level is not LadderLevel.HANDOFF else (),
                           signature_counts={sig(): 9}, consult_state=ConsultState.ANSWERED)
        assert moved.reason
    assert transition(current=LadderLevel.HANDOFF, signatures=(), signature_counts={}) == (
        LadderLevel.HANDOFF, "already_handed_off")


# --- RetryPolicy ---


def test_retry_policy_ladder_fixes_three_retries_independently_of_the_classic_setting():
    ladder = RetryPolicy.ladder()
    assert ladder.kind.value == "ladder" and ladder.max_step_retries == 3
    classic = RetryPolicy.classic(max_step_retries=7)
    assert classic.kind.value == "classic" and classic.max_step_retries == 7


# --- Settings parsing (the project execution layer) ---


def test_ladder_mode_parses_only_the_typed_off_on_choice():
    assert ladder_mode(None) is LadderMode.OFF
    assert ladder_mode("off") is LadderMode.OFF
    assert ladder_mode("on") is LadderMode.ON
    for bad in ("ON", True, "yes", 1):
        with pytest.raises(ValueError, match="ladder must be off or on"):
            ladder_mode(bad)


@pytest.mark.parametrize("value", [LADDER_REPEAT_MIN, LADDER_REPEAT_MAX, None])
def test_ladder_repeat_accepts_the_reserved_range_and_null_for_the_default(value):
    assert ladder_repeat(value) == value
    assert DEFAULT_LADDER_REPEAT == LADDER_REPEAT_MIN == 2 and LADDER_REPEAT_MAX == 3


@pytest.mark.parametrize("bad", [1, 4, 0, True, "2", 2.0])
def test_ladder_repeat_rejects_everything_outside_two_to_three(bad):
    # Mutation guard: widening or dropping this check must turn this red.
    with pytest.raises(ValueError, match="ladder_repeat"):
        ladder_repeat(bad)


def test_ladder_strong_profile_is_a_trimmed_name_or_null_but_never_an_empty_string():
    assert ladder_strong_profile(None) is None
    assert ladder_strong_profile("  opus-high ") == "opus-high"
    for bad in ("", "  ", "x" * 201, 123):
        with pytest.raises(ValueError, match="ladder_strong_profile"):
            ladder_strong_profile(bad)


def test_the_ladder_is_default_off_and_absent_from_every_default_project_view():
    # LD1 only stores settings: a project that set nothing exposes no ladder field and keeps the classic
    # retry count, so prompts, tool lists and command lines stay byte-identical until an operator opts in.
    execution = ProjectExecution.from_row({})
    assert execution.ladder_on is False
    assert execution.ladder_repeat_count == DEFAULT_LADDER_REPEAT
    assert execution.ladder_strong_profile_name is None
    view = execution.view()
    assert not any(field.startswith("ladder") for field in view)


def test_ladder_off_keeps_protocol_and_system_prompt_untouched():
    # Planner wiring stays strictly behind the project's ``ladder`` switch: the reply contract
    # and system prompt carry no ladder text, keeping ladder-off runs byte-identical.
    import pathlib

    agents = pathlib.Path(__file__).resolve().parents[1] / "looper" / "agents"
    for module in (agents / "tiers" / "planner_protocol.py", agents / "system_prompt.py"):
        assert "ladder" not in module.read_text(encoding="utf-8").lower()
