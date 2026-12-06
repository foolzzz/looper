"""Review-specific aggregation; acceptance uses the shared condition evaluator."""
from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Mapping

from .conditions import Condition, Leaf, State, StepOutcome, evaluate, leaves, parse


if TYPE_CHECKING:
    from .planner import PlanStep, TaskPlan


def acceptance(condition: Condition, seats: Mapping[str, str]) -> dict[str, Any]:
    if isinstance(condition, Leaf):
        return {"step": seats[condition.step], "on": "passed"}
    children = [acceptance(child, seats) for child in condition.of]
    return {"k_of": condition.k, "of": children} if condition.form == "k_of" else {condition.form: children}


def state(plan: TaskPlan, target: PlanStep, results: Mapping[str, dict[str, Any]] | None = None) -> State:
    results = results or {}

    def outcome(seat_id: str) -> StepOutcome:
        seat = plan.step(seat_id)
        # A verdict only counts for the target's current attempt: a seat still holding an earlier round's
        # verdict is treated as pending until it reviews the new attempt.
        if seat is not None and seat.status != "skipped" and seat.retries != target.retries:
            return StepOutcome()
        return StepOutcome.from_step(
            SimpleNamespace(kind="review", status=seat.status if seat is not None else "skipped",
                            result=results.get(seat_id, seat.result if seat is not None else None)))

    return evaluate(parse(target.accept_when, "accept_when"), outcome)


def blocking(result: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    return [f for f in (result or {}).get("findings", []) if f.get("severity") == "blocking"]


def merged(plan: TaskPlan, target: PlanStep) -> dict[str, Any]:
    return {"verify_passed": state(plan, target) is State.SATISFIED,
            "verify_findings": [{**finding, "member": seat.role or "builtin"}
                                for seat in plan.steps if seat.reviews == target.step_id
                                for finding in (seat.result or {}).get("findings", [])]}


def report(plan: TaskPlan, target: PlanStep) -> list[str]:
    required = leaves(parse(target.accept_when, "accept_when"))
    lines, locations = [], {}
    for seat in (s for s in plan.steps if s.reviews == target.step_id):
        result = seat.result or {}
        verdict = "pending" if seat.status != "verified" else "PASS" if StepOutcome.from_step(seat).passed is State.SATISFIED else "FAIL"
        lines.append(f"{seat.role or 'builtin'} ({'required' if seat.step_id in required else 'advisory'}): "
                     f"{verdict} — {len(blocking(result))} blocking")
        for index, finding in enumerate(result.get("findings", [])):
            locations.setdefault(finding["where"], []).append(
                f"- {seat.role or 'builtin'} finding {index} ({finding['severity']}): {finding['text']}")
    lines.append("Panel findings by location")
    for where, findings in locations.items():
        lines.extend([where, *findings])
    return lines

