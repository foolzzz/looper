"""Only structured model API failures can start a network pause."""

import pytest

from looper.agents import failures
from looper.agents.failures import Evidence, Failure, FailureCause, Signal
from looper.agents.runtimes import ADAPTERS


@pytest.mark.parametrize("runtime,fields,expected", [
    ("claude-code", {"api_error": "connection_failed"}, True),
    ("codex", {"codex_error_info": {"httpConnectionFailed": {"httpStatusCode": None}}}, True),
    ("api", {"error_kind": "unavailable", "error_status": None}, True),
    ("api", {"error_kind": "unavailable", "error_status": 503}, False),
    ("claude-code", {"api_error_code": "ENOTFOUND"}, True),
    ("claude-code", {"api_error": {"code": "ECONNRESET"}}, True),
    ("claude-code", {"error_source": "model_api", "error_code": "EAI_AGAIN"}, True),
    ("claude-code", {"error_source": "model_api", "exit_reason": "ECONNREFUSED"}, True),
    ("claude-code", {"error_source": "model_api", "code": "ETIMEDOUT"}, False),
    ("claude-code", {"error_source": "tool", "error_code": "ENOTFOUND"}, False),
    ("claude-code", {"error_code": "ECONNREFUSED"}, False),
    ("claude-code", {"result": "Can't reach the API server (ENOTFOUND)"}, False),
    # Codex's own transport layer reports these texts in its error envelope, so they are typed network failures.
    ("codex", {"errors": ["stream disconnected before completion: error sending request"]}, True),
    ("codex", {"errors": ["workspace routing discovery timed out"]}, True),
    ("codex", {"errors": ["error sending request"]}, True),
    # Other Codex text fallbacks stay text signals and never pause.
    ("codex", {"errors": ["Selected model is at capacity"]}, False),
    ("codex", {"errors": ["the turn failed"]}, False),
    ("claude-code", {"api_error_type": "authentication_error"}, False),
    ("claude-code", {"api_error_status": 429}, False),
    ("claude-code", {"api_error_code": "ENOTFOUND", "api_error_status": 401}, False),
])
def test_network_classification_requires_a_model_api_signal(runtime, fields, expected):
    result = {"type": "result", "is_error": True, "subtype": "error_during_execution", **fields}
    assert failures.network_unavailable(ADAPTERS[runtime], result, Evidence()) is expected


@pytest.mark.parametrize("event,expected", [
    ({"type": "assistant", "error": "api_error", "api_error_code": "ENOTFOUND"}, True),
    ({"type": "system", "subtype": "api_error", "api_error": {"code": "ECONNRESET"}}, True),
    ({"type": "tool_result", "api_error_code": "ENOTFOUND"}, False),
    ({"type": "assistant", "message": {"content": [{"text": "ENOTFOUND"}]}}, False),
    ({"type": "system", "subtype": "api_retry", "message": "ENOTFOUND"}, False),
])
def test_stream_evidence_ignores_tool_results_and_free_text(event, expected):
    evidence = Evidence()
    evidence.observe(event)
    result = {"type": "result", "is_error": True, "subtype": "error_during_execution"}
    assert failures.network_unavailable(ADAPTERS["claude-code"], result, evidence) is expected


@pytest.mark.parametrize("later", [
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "Recovered"}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "content": "Done"}]}},
    {"type": "tool_result", "content": "Done"},
    {"type": "assistant", "error": "api_error", "api_error_code": "EINVAL"},
    {"type": "system", "subtype": "api_error", "api_error": {"code": "EINVAL"}},
    {"type": "result", "is_error": True, "api_error_code": "EINVAL"},
    {"type": "result", "is_error": True, "error_kind": "other"},
    {"type": "result", "subtype": "error_max_turns", "is_error": True},
    {"type": "result", "subtype": "success", "is_error": False},
])
def test_recovered_or_superseded_transport_error_does_not_pause(later):
    evidence = Evidence()
    evidence.observe({"type": "system", "subtype": "api_error", "api_error": {"code": "ECONNRESET"}})
    evidence.observe(later)
    result = {"type": "result", "is_error": True, "subtype": "error_during_execution",
              "errors": ["Unrelated execution failure"]}
    evidence.observe(result)
    assert failures.network_unavailable(ADAPTERS["claude-code"], result, evidence) is False


@pytest.mark.parametrize("tail", [
    [],
    [{"type": "system", "subtype": "api_retry"}],
    [{"type": "system", "subtype": "status", "status": "idle"}],
    [{"type": "user", "message": {"content": "Continue"}}],
])
def test_terminal_transport_error_survives_bookkeeping_and_generic_result(tail):
    evidence = Evidence()
    evidence.observe({"type": "assistant", "message": {"content": [{"type": "text", "text": "Progress"}]}})
    evidence.observe({"type": "assistant", "error": "api_error", "api_error_code": "ECONNRESET"})
    for event in tail:
        evidence.observe(event)
    result = {"type": "result", "is_error": True, "subtype": "error_during_execution"}
    evidence.observe(result)
    assert failures.network_unavailable(ADAPTERS["claude-code"], result, evidence) is True


def test_success_and_local_failure_override_prior_network_evidence():
    evidence = Evidence()
    evidence.observe({"type": "assistant", "error": "api_error", "api_error_code": "ENOTFOUND"})
    success = {"type": "result", "is_error": False, "subtype": "success"}
    assert failures.network_unavailable(ADAPTERS["claude-code"], success, evidence) is False
    failed = {"type": "result", "is_error": True}
    assert failures.network_unavailable(ADAPTERS["claude-code"], failed, evidence,
                                        given=failures.TIMED_OUT) is False
    assert failures.network_unavailable(None, None, Evidence(),
                                        given=Failure(FailureCause.CONNECTION_FAILED)) is True
    assert failures.network_unavailable(None, None, Evidence(),
                                        given=Failure(FailureCause.CONNECTION_FAILED, Signal.TEXT)) is False


@pytest.mark.parametrize("message", [
    "stream disconnected before completion",
    "workspace routing discovery timed out",
    "error sending request",
])
def test_codex_transport_envelope_pauses_but_the_same_words_elsewhere_do_not(message):
    # The recorded outage pair: a system codex_error event plus the failed result's errors[] envelope.
    evidence = Evidence()
    evidence.observe({"type": "system", "subtype": "codex_error", "message": message})
    result = {"type": "result", "subtype": "error_during_execution", "is_error": True, "errors": [message]}
    evidence.observe(result)
    assert failures.network_unavailable(ADAPTERS["codex"], result, evidence) is True
    # The failed result envelope alone carries the same guarantee.
    assert failures.network_unavailable(ADAPTERS["codex"], result, Evidence()) is True
    # A codex_error system event is Codex's error envelope even when the result carries a generic message.
    system_only = Evidence()
    system_only.observe({"type": "system", "subtype": "codex_error", "message": message})
    generic = {"type": "result", "subtype": "error_during_execution", "is_error": True,
               "errors": ["the turn failed"]}
    assert failures.network_unavailable(ADAPTERS["codex"], generic, system_only) is True
    # The same words in the model's reply or a tool's output are not Codex's error envelope.
    for event in (
        {"type": "assistant", "message": {"content": [{"type": "text", "text": message}]}},
        {"type": "tool_result", "content": message},
    ):
        seen = Evidence()
        seen.observe(event)
        assert failures.network_unavailable(ADAPTERS["codex"], dict(generic), seen) is False
    # A successful result never pauses, whatever the stream said.
    success = {"type": "result", "subtype": "success", "is_error": False, "result": message}
    assert failures.network_unavailable(ADAPTERS["codex"], success, evidence) is False


def test_codex_transport_envelope_is_typed_while_other_text_rules_stay_text():
    from looper.agents.failures import classify

    result = {"type": "result", "subtype": "error_during_execution", "is_error": True,
              "errors": ["workspace routing discovery timed out"]}
    assert classify(ADAPTERS["codex"], result, Evidence()) == Failure(FailureCause.CONNECTION_FAILED, Signal.TYPED)
    capacity = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                "errors": ["Selected model is at capacity"]}
    assert classify(ADAPTERS["codex"], capacity, Evidence()) == Failure(
        FailureCause.PROVIDER_OVERLOADED, Signal.TEXT)


@pytest.mark.parametrize("limit,cause", [
    ("exceeded retry limit, last status: 429", FailureCause.RATE_LIMIT),
    ("Selected model is at capacity", FailureCause.PROVIDER_OVERLOADED),
])
def test_a_limit_message_next_to_transport_text_does_not_open_a_network_pause(limit, cause):
    from looper.agents.failures import classify

    result = {"type": "result", "subtype": "error_during_execution", "is_error": True,
              "errors": ["stream disconnected before completion", limit]}
    assert failures.network_unavailable(ADAPTERS["codex"], result, Evidence()) is False
    assert classify(ADAPTERS["codex"], result, Evidence()) == Failure(cause, Signal.TEXT)
    # The same pair split across the system event and the result envelope behaves the same.
    evidence = Evidence()
    evidence.observe({"type": "system", "subtype": "codex_error", "message": "error sending request"})
    evidence.observe({"type": "system", "subtype": "codex_error", "message": limit})
    generic = {"type": "result", "subtype": "error_during_execution", "is_error": True, "errors": ["turn failed"]}
    assert failures.network_unavailable(ADAPTERS["codex"], generic, evidence) is False
