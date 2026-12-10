"""Codex's own transport errors open a network pause through the recorder the tiers use."""
from __future__ import annotations

import pytest

from looper.agents.agent_settings import AgentType, AgentSettings, Launch
from looper.agents.claude_cli import ClaudeRunRecorder
from looper.agents.profile_registry import (
    Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec,
)
from looper.agents.runtimes import ApiProtocol, VendorType
from looper.agents.runtimes.codex import CodexRuntime
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

TRANSPORT_MESSAGES = (
    "stream disconnected before completion",
    "workspace routing discovery timed out",
    "error sending request",
)


def _codex_launch() -> Launch:
    """A Codex launch at the runtime binding boundary, like test_codex_home_layout's."""
    vendor = VendorType.CODEX_LOGIN
    provider = ProviderSpec("provider-codex", "Example Codex", vendor, vendor.auth_kind,
                            vendor.oauth_runtime_type)
    model = ModelSpec("model-codex", provider.id, "gpt-synthetic", ApiProtocol.OPENAI_RESPONSES)
    resolved = ResolvedModel(model, provider, Endpoint(provider.id, model.protocol, ""))
    profile = ResolvedAgentProfile("profile-codex", "Example Codex", RuntimeSpec(
        "rt-codex", "Codex", "codex", "codex", CodexRuntime.capabilities), model.id, "low",
        resolved_model=resolved)
    return Launch(AgentSettings(profile=profile), role=AgentType.TASK_MANAGER, use_id="task_manager")


@pytest.mark.parametrize("message", TRANSPORT_MESSAGES)
def test_a_codex_transport_envelope_is_network_unavailable_at_the_recorder(monkeypatch, tmp_path, message):
    """The 18009 event pair (system codex_error + result error_during_execution) reads as a model transport failure
    at the exact entry point Planner._exchange and Worker._record_run call: recorder.network_unavailable()."""
    async def body(pool):
        launch = _codex_launch()
        async with ClaudeRunRecorder(agent_id="planner-codex", task_id="task-codex", command=["codex"],
                                     cwd=str(tmp_path), input_text="synthetic", launch=launch) as recorder:
            recorder.account({"type": "system", "subtype": "init", "session_id": "synthetic-session"})
            recorder.account({"type": "system", "subtype": "codex_error", "message": message})
            result = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "session_id": "synthetic-session", "errors": [message]}
            recorder.account(result)
            await recorder.finish(output_text="", result_event=result, error="Codex run failed")
        assert recorder.network_unavailable() is True

    run_db(body, monkeypatch, timeout=30)


@pytest.mark.parametrize("event", [
    {"type": "assistant", "message": {"role": "assistant",
                                      "content": [{"type": "text", "text": "workspace routing discovery timed out"}]}},
    {"type": "tool_result", "content": "workspace routing discovery timed out"},
])
def test_the_same_words_outside_codex_s_envelope_do_not_pause(monkeypatch, tmp_path, event):
    async def body(pool):
        launch = _codex_launch()
        async with ClaudeRunRecorder(agent_id="worker-codex", task_id="task-codex-negative", command=["codex"],
                                     cwd=str(tmp_path), input_text="synthetic", launch=launch) as recorder:
            recorder.account({"type": "system", "subtype": "init", "session_id": "synthetic-session"})
            recorder.account(event)
            result = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "session_id": "synthetic-session", "errors": ["the turn failed"]}
            recorder.account(result)
            await recorder.finish(output_text="", result_event=result, error="Codex run failed")
        assert recorder.network_unavailable() is False

    run_db(body, monkeypatch, timeout=30)


def test_a_non_transport_codex_error_is_unchanged(monkeypatch, tmp_path):
    async def body(pool):
        launch = _codex_launch()
        async with ClaudeRunRecorder(agent_id="worker-codex", task_id="task-codex-other", command=["codex"],
                                     cwd=str(tmp_path), input_text="synthetic", launch=launch) as recorder:
            result = {"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "session_id": "synthetic-session", "errors": ["Selected model is at capacity"]}
            recorder.account(result)
            await recorder.finish(output_text="", result_event=result, error="Codex run failed")
        assert recorder.network_unavailable() is False

    run_db(body, monkeypatch, timeout=30)
