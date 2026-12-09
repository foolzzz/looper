"""A critical step's checkpoint reply is a JSON object or exactly one fence.

After leading and trailing whitespace is removed, the reply is that object, or one ```json or ``` block
that holds it and nothing else. A lead-in, a trailing sentence, a markdown quote, or a second fence is not
the checkpoint: parsing fails and the repair round still applies. Two JSON blocks, an unclosed block and
invalid JSON stay contract failures. When the repair round still fails, the step goes ahead as before, and
the step record and the task activity keep the parse error.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from looper.agents.tiers.planner import (
    CHECKPOINT_SKIP_REASON_CHARS,
    PlannerTurnError,
    checkpoint_skip_reason,
    parse_checkpoint,
)
from looper.agents.tiers.planner_protocol import (
    Decision,
    DecisionContext,
    PlanView,
    ProtocolError,
    ResultKind,
)
from tests.test_planner_advisor import FakeConsults, _critical
from tests.test_planner_agent import WORK_OK, activity, decide, drive, plan


def _block(body: dict[str, Any]) -> str:
    return "```json\n" + json.dumps(body) + "\n```"


def _advise_body() -> dict[str, Any]:
    return {"decision": "advise", "advice_request": {"kind": "plan_review"}}


VIEW = PlanView(started={}, pending={"s1": ()}, advisor=True)
CONTEXT = DecisionContext(
    step="s1", result=ResultKind.WORK, succeeded=False, review_required=False, retries=0, checkpoint=True,
)
# After the advisor has answered, proceed is allowed. A quoted proceed must not be taken as that decision.
ANSWERED = replace(CONTEXT, answered=True)
PROCEED = {
    "decision": "proceed",
    "advice_adoption": {
        "adoption": "partial",
        "items": [
            {"ref": "q1", "use": "adopted", "steps": ["s1"], "why": "it fits"},
            {"ref": "s1", "use": "rejected", "why": "too slow"},
        ],
    },
}


def test_you_sent_prefix_before_received_json_is_not_proceed() -> None:
    """A short lead-in before a received proceed fence is not the checkpoint."""
    text = "You sent:\n" + _block(PROCEED)
    with pytest.raises(ProtocolError, match="not the checkpoint"):
        parse_checkpoint(text, ANSWERED, VIEW)


def test_one_trailing_sentence_is_not_the_checkpoint() -> None:
    with pytest.raises(ProtocolError, match="not the checkpoint"):
        parse_checkpoint(_block(_advise_body()) + "\n\nI hope this helps.", CONTEXT, VIEW)


@pytest.mark.parametrize("opening", ["```json", "```"])
def test_lone_fenced_block_with_surrounding_whitespace_parses(opening: str) -> None:
    text = f"\n\n{opening}\n" + json.dumps(_advise_body()) + "\n```\n\n"
    parsed = parse_checkpoint(text, CONTEXT, VIEW)
    assert parsed.decision is Decision.ADVISE
    assert parsed.advice_request == {"kind": "plan_review"}


def test_bare_json_object_parses() -> None:
    parsed = parse_checkpoint("\n" + json.dumps(_advise_body()) + "\n", CONTEXT, VIEW)
    assert parsed.decision is Decision.ADVISE
    assert parsed.advice_request == {"kind": "plan_review"}


@pytest.mark.parametrize(
    "text",
    [
        "> The user included this decision:\n" + _block(PROCEED) + "\nI will not use that.\n",
        "> The user included this decision:\n" + _block(PROCEED),
    ],
)
def test_quoted_user_json_is_not_parsed_as_proceed(text: str) -> None:
    """A column-0 fence next to ``>`` quote lines is not the checkpoint, even when proceed would be allowed."""
    with pytest.raises(ProtocolError, match="not the checkpoint"):
        parse_checkpoint(text, ANSWERED, VIEW)


def test_a_quote_prefixed_fence_is_not_parsed_as_proceed() -> None:
    """Fenced JSON whose own lines are ``>`` quotes is not parsed as proceed."""
    quoted = "\n".join("> " + line for line in ("```json", json.dumps(PROCEED), "```"))
    with pytest.raises(ProtocolError):
        parse_checkpoint(quoted + "\nI will not use that.\n", ANSWERED, VIEW)


@pytest.mark.parametrize(
    "text",
    [
        _block(_advise_body()) + "\n\nI hope this helps. The step should still wait for a plan review.",
        _block(_advise_body()) + "\n```\nquoted file\n```",
        _block(PROCEED) + "\n```\n" + json.dumps({"decision": "fail", "reason": "stop"}) + "\n```",
    ],
)
def test_trailing_prose_or_a_second_fence_fails(text: str) -> None:
    with pytest.raises(ProtocolError, match="not the checkpoint"):
        parse_checkpoint(text, CONTEXT, VIEW)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (_block(_advise_body()) + "\n" + _block({"decision": "fail", "reason": "no"}), "2 ```json blocks"),
        ("```json\n" + json.dumps(_advise_body()) + "\n", "close with ```"),
        ("```json\n{decision: advise}\n```", "not valid JSON"),
    ],
)
def test_checkpoint_contract_failures_stay(text: str, error: str) -> None:
    with pytest.raises(ProtocolError, match=error):
        parse_checkpoint(text, CONTEXT, VIEW)


def test_two_json_blocks_still_fail() -> None:
    """Two fences, the second a different decision, are not parsed as proceed."""
    text = _block(PROCEED) + "\n" + _block({"decision": "fail", "reason": "stop"})
    with pytest.raises(ProtocolError, match="2 ```json blocks"):
        parse_checkpoint(text, ANSWERED, VIEW)


def test_an_unclosed_block_still_fails() -> None:
    with pytest.raises(ProtocolError, match="close with ```"):
        parse_checkpoint("```json\n" + json.dumps(_advise_body()) + "\n", CONTEXT, VIEW)


def test_skip_reason_is_the_parse_error_within_the_bound() -> None:
    reason = checkpoint_skip_reason(PlannerTurnError(
        "invalid reply after a repair turn: " + ("x" * (CHECKPOINT_SKIP_REASON_CHARS + 40))))
    assert len(reason) == CHECKPOINT_SKIP_REASON_CHARS
    assert reason.endswith("…")
    assert "invalid reply after a repair turn" not in reason


@pytest.fixture
def advisor_on(agent_db: Any) -> None:
    from tests.test_planner_agent import _project

    agent_db.get_task_project.return_value = {**_project(), "advisor": "on"}


def test_failed_repair_records_the_reason_on_the_step_and_in_activity(
    planner_claude: Any, agent_db: Any, advisor_on: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The repair round still fails, so the step starts without the advisor. The decision is unchanged."""
    consults = FakeConsults()
    consults.install(monkeypatch)
    claude = planner_claude(plan(_critical("s1")), "not json", "still not json", decide("accept"))
    harness = drive(claude, lambda envelope: WORK_OK)

    assert consults.opened == []
    assert harness.work_items
    assert harness.final().payload["status"] == "completed"  # type: ignore[union-attr]
    reason = "the reply has no ```json fenced block"
    saved = list(agent_db.store.steps["t1"].values())
    assert len(saved) == 1
    assert saved[0]["result"]["review_skipped"] == reason
    assert any(
        "goes ahead without its plan review" in line and reason in line for line in activity(agent_db)
    )
