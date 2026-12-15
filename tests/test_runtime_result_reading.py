"""How a runtime reads a finished run's result: refused, rate limited, which models answered.

The defaults are Claude Code's own logic (what ``spawn`` read inline before the adapters owned it). DSH reports
the same facts in its own result shape: the turn's ``stop_reason`` is the typed end reason and its error."""

from __future__ import annotations

from typing import Any

import pytest

from looper.agents import failures, runtimes
from looper.agents.failures import Evidence, FailureCause
from looper.agents.model_call import Execution
from looper.agents.spawn import ChildResult, _refusal

CLAUDE = runtimes.adapter("claude-code")
DSH = runtimes.adapter("dsh")


def _dsh_result(error: dict[str, Any] | None = None, *, model: str = "deepseek-flash") -> dict[str, Any]:
    """A DSH run's result as ``DshStream`` builds it, with the turn's end reason (a typed error or completed)."""
    reason = {"kind": "error", "error": error} if error is not None else {"kind": "completed"}
    return {"type": "result", "subtype": "error_during_execution" if error else "success",
            "is_error": error is not None, "result": "", "stop_reason": reason,
            "modelUsage": {model: {"inputTokens": 17, "outputTokens": 5}}}


REFUSED = {"message": "the provider refused to answer", "code": "CONTENT_REFUSED"}
LIMITED = {"message": "too many requests", "code": "RATE_LIMIT", "status": 429, "providerRetryAfterMs": 1000}


@pytest.mark.parametrize(("result", "refused", "limited"), [
    ({"stop_reason": "refusal"}, True, False),
    ({"stop_reason": "end_turn"}, False, False),
    ({"api_error_status": 429, "is_error": True}, False, True),
    ({"api_error_status": 500, "is_error": True}, False, False),
    ({"api_error_status": "429"}, False, False),
    ({}, False, False),
])
def test_the_default_reading_is_claude_codes_own(result: dict[str, Any], refused: bool, limited: bool) -> None:
    assert CLAUDE.refused(result) is refused
    assert CLAUDE.rate_limited(result) is limited


@pytest.mark.parametrize(("result", "models"), [
    ({"modelUsage": {"claude-sonnet-5-5": {}}}, ("claude-sonnet-5-5",)),
    ({"modelUsage": {"claude-opus-5-5": {}, "claude-haiku-5-5": {}}}, ("claude-haiku-5-5", "claude-opus-5-5")),
    ({"modelUsage": {}}, ()),
    ({}, ()),
])
def test_the_default_models_are_the_model_usage_keys_sorted(result: dict[str, Any], models: tuple[str, ...]) -> None:
    assert CLAUDE.answered_models(result) == models


@pytest.mark.parametrize(("model", "result", "why"), [
    ("claude-opus-5-5", {"stop_reason": "refusal"}, "its model refused to answer"),
    ("claude-opus-5-5", {"stop_reason": "end_turn", "modelUsage": {"claude-opus-5-5": {}}}, None),
    ("claude-opus-5-5", {"stop_reason": "end_turn", "modelUsage": {"claude-sonnet-5-5": {}}},
     "another model answered (claude-sonnet-5-5)"),
    ("opus", {"modelUsage": {"claude-opus-5-5-20261001": {}}}, None),  # an alias is the model it runs
    ("opus", {"modelUsage": {"claude-sonnet-5-5": {}}}, "another model answered (claude-sonnet-5-5)"),
    ("haiku", {"modelUsage": {"claude-haiku-5-5": {}, "claude-opus-5-5": {}}}, "another model answered (claude-opus-5-5)"),
    ("claude-opus-5-5", {"stop_reason": "end_turn"}, None),
    # a usage that is not a mapping never says another model answered (the record keeps what it always kept)
    ("claude-opus-5-5", {"modelUsage": ["x"]}, None),
    ("claude-opus-5-5", {"modelUsage": "abc"}, None),
])
def test_spawn_reads_claude_code_results_as_before(model: str, result: dict[str, Any], why: str | None) -> None:
    assert _refusal(result, model, runtime=CLAUDE) == why


def test_the_runtime_is_required_so_a_result_never_silently_uses_claude_code() -> None:
    with pytest.raises(TypeError):
        _refusal({"stop_reason": "refusal"}, "deepseek-flash")


def test_a_claude_shaped_refusal_is_not_read_as_one_for_another_runtime() -> None:
    # Claude Code's refusal shape must never be applied to another runtime's result. The same result is not a
    # refusal when the run went through DSH, while Claude Code still flags it.
    claude_shaped = {"stop_reason": "refusal"}
    assert _refusal(claude_shaped, "deepseek-flash", runtime=DSH) is None
    assert _refusal(claude_shaped, "claude-opus-5-5", runtime=CLAUDE) == "its model refused to answer"


def test_dsh_refusal_is_the_error_stop_with_its_code() -> None:
    assert DSH.refused(_dsh_result(REFUSED)) is True
    assert DSH.refused(_dsh_result(LIMITED)) is False
    assert DSH.refused(_dsh_result()) is False
    assert DSH.refused({"stop_reason": "refusal"}) is False  # Claude Code's shape is not DSH's
    assert DSH.refused({"stop_reason": {"kind": "error", "error": "CONTENT_REFUSED"}}) is False
    assert DSH.refused({}) is False


@pytest.mark.parametrize(("error", "limited"), [
    (LIMITED, True),
    ({"message": "x", "code": "RATE_LIMIT"}, True),
    ({"message": "x", "status": 429}, True),
    ({"message": "x", "code": "PROVIDER_ERROR", "status": 500}, False),
    (REFUSED, False),
    (None, False),
])
def test_dsh_rate_limit_is_status_429_or_its_code(error: dict[str, Any] | None, limited: bool) -> None:
    assert DSH.rate_limited(_dsh_result(error)) is limited
    assert DSH.rate_limited({"api_error_status": 429}) is False


def test_dsh_models_are_not_observable() -> None:
    assert DSH.answered_models(_dsh_result()) is None


def test_spawn_judges_a_dsh_refusal_and_does_not_check_the_model() -> None:
    assert _refusal(_dsh_result(REFUSED), "deepseek-flash", runtime=DSH) == "its model refused to answer"
    # DSH names only the model it asked for; another name in modelUsage proves nothing and is not compared
    assert _refusal(_dsh_result(model="some-other-model"), "deepseek-flash", runtime=DSH) is None


def test_a_dsh_rate_limit_is_classified_as_one_and_other_results_stay_unknown() -> None:
    evidence = Evidence()
    assert failures.classify(DSH, _dsh_result(LIMITED), evidence).cause is FailureCause.RATE_LIMIT
    assert failures.classify(DSH, _dsh_result(REFUSED), evidence).cause is FailureCause.UNKNOWN
    assert DSH.failure_signal(_dsh_result(), evidence) is None
    assert DSH.failure_signal(None, evidence) is None


def test_the_record_names_models_not_verified_only_when_they_are_not() -> None:
    answered = ChildResult("ok", 1, 0.1, models=("claude-opus-5-5",))
    assert answered.models_verified is True
    assert answered.round() == {"record_id": 1, "cost_usd": 0.1, "models": ["claude-opus-5-5"], "failure": None}
    unseen = ChildResult("ok", 1, 0.1, models=None)
    assert unseen.models_verified is False
    assert unseen.round() == {"record_id": 1, "cost_usd": 0.1, "models": [], "failure": None,
                              "models_verified": False}
    assert Execution("ok", models=None).round()["models_verified"] is False
    assert "models_verified" not in Execution("ok", models=("m",)).round()
