import logging

import pytest

from looper.agents.agent_settings import AgentType, AgentSettings, Launch
from looper.agents.cost_guard import Guard
from looper.agents.cost_guard_settings import Config, Mode
from looper.agents.claude_cli import ClaudeRunRecorder
from looper.agents.profile_registry import (
    Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec,
)
from looper.agents.runtimes import ApiProtocol, AuthKind, VendorType
from looper.agents.runtimes.codex import CodexStream
from looper.agents.runtimes.grok import GrokStream
from looper.agents.runtimes.pricing import usage_event
from looper.agents.run_usage import Usage
from looper.db import llm_records, projects, tasks
from tests.db_support import run_db


def _launch(runtime, vendor, auth, model, **prices):
    provider = ProviderSpec("provider", "Provider", vendor, auth, runtime if auth is AuthKind.OAUTH else None)
    spec = ModelSpec("model", provider.id, model, ApiProtocol.OPENAI_RESPONSES, **prices)
    endpoint = Endpoint(provider.id, spec.protocol, "https://example.invalid" if auth is AuthKind.API_KEY else "")
    resolved = ResolvedModel(spec, provider, endpoint)
    profile = ResolvedAgentProfile("profile", "Profile", RuntimeSpec("runtime", runtime, runtime, runtime),
                                   spec.id, resolved_model=resolved)
    return Launch(AgentSettings(profile=profile), role=AgentType.TASK_MANAGER, use_id="task_manager")


@pytest.mark.parametrize(("runtime", "agent_id", "group", "reported"), [
    ("codex", "reviewer-1", "by_model", None),
    ("coco", "manager", "manager_by_model", None),
    ("codex", "reviewer-1", "by_model", "runtime-model"),
], ids=["codex", "coco", "runtime-override"])
def test_settlement_model(runtime, agent_id, group, reported, monkeypatch, tmp_path, caplog):
    model = "launch-model"
    vendor = VendorType.CODEX_LOGIN if runtime == "codex" else VendorType.COCO_LOGIN
    launch = _launch(runtime, vendor, AuthKind.OAUTH, model, input_usd_per_mtok=2, output_usd_per_mtok=4,
                     cache_read_usd_per_mtok=1, cache_write_usd_per_mtok=2)

    async def test(pool):
        project = await projects.create_project(name="Settlement models", pool=pool)
        await tasks.create_task(task_id="task-model", requirement="test", project_id=project["id"], pool=pool)
        recorder = ClaudeRunRecorder(agent_id=agent_id, task_id="task-model", command=[],
                                     cwd=str(tmp_path), input_text="test", launch=launch)
        stream = CodexStream(model=model, runtime=runtime)
        init, = stream.translate({"type": "thread.started", "thread_id": "thread-test"})
        if reported:
            init["model"] = reported
        await recorder.start()
        await recorder.record(init)
        await recorder.record(init)  # Repeated init events still produce only one diagnostic.
        usage, result = stream.translate({"type": "turn.completed", "usage": {"input_tokens": 10}})
        await recorder.record(usage)
        await recorder.finish(output_text="done", result_event=result)

        row = await llm_records.get_record(recorder.record_id, pool=pool)
        costs = await llm_records.task_costs(["task-model"], pool=pool)
        expected = reported or model
        assert (row["model"], [entry["model"] for entry in costs["task-model"][group]]) == (expected, [expected])
        if not reported:
            assert row["cost_usd"] == pytest.approx(.00002)
            assert costs["task-model"][group][0]["cost_usd"] == pytest.approx(.00002)
        differences = [record for record in caplog.records if record.name == "looper.agents.claude_cli"
                       and model in record.getMessage()]
        assert len(differences) == int(reported is not None)
        if reported:
            assert reported in differences[0].getMessage()

    with caplog.at_level(logging.INFO, logger="looper.agents.claude_cli"):
        run_db(test, monkeypatch)


@pytest.mark.parametrize(("auth", "vendor", "currency"), [
    (AuthKind.API_KEY, VendorType.CUSTOM, "provider_priced_usd"),
    (AuthKind.OAUTH, VendorType.CODEX_LOGIN, "equivalent_usd"),
], ids=["api-key", "subscription"])
@pytest.mark.parametrize(("close", "failed_turn"), [
    ("finish", False),
    ("end_left_open", False),
    ("finish", True),
    ("end_left_open", True),
], ids=["finish", "end_left_open", "failed-turn-finish", "failed-turn-end_left_open"])
def test_settlement_without_model_call_rebuilds_as_known_zero(
    auth, vendor, currency, close, failed_turn, monkeypatch, tmp_path,
):
    launch = _launch("codex", vendor, auth, "launch-model")

    async def test(pool):
        recorder = ClaudeRunRecorder(agent_id="manager", task_id=None, command=[], cwd=str(tmp_path),
                                     input_text="test", launch=launch, whole_process=True)
        await recorder.start()
        error = OSError("synthetic runtime failure")
        result = None
        if failed_turn:
            stream = CodexStream(model=launch.model)
            init, = stream.translate({"type": "thread.started", "thread_id": "thread-test"})
            await recorder.record(init)
            result, = stream.translate({"type": "turn.failed", "error": {"message": str(error)}})
            await recorder.record(result)
        if close == "finish":
            await recorder.finish(output_text=None, result_event=result, error=str(error))
        else:
            await recorder.end_left_open(error)

        row = await llm_records.get_record(recorder.record_id, pool=pool)
        guard = Guard(Config(mode=Mode.OBSERVE), pool=pool)
        await guard.rebuild()
        counter = next(c for c in guard.snapshot()["counters"] if c["scope"] == "global_day")
        assert (row["model"], row["cost_usd"], counter["currency"], counter["spent_usd"],
                counter["cost_status"], counter["costless_runs"], counter["unpriced_models"],
                counter["subscription_unpriced_runs"]) == (None, None, currency, 0, "known", 1, {}, 0)

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("auth", "vendor", "currency"), [
    (AuthKind.API_KEY, VendorType.CUSTOM, "provider_priced_usd"),
    (AuthKind.OAUTH, VendorType.CODEX_LOGIN, "equivalent_usd"),
], ids=["api-key", "subscription"])
@pytest.mark.parametrize("close", ["finish", "end_left_open"])
def test_settlement_zero_tokens_without_model_call_rebuilds_as_known_zero(
    auth, vendor, currency, close, monkeypatch, tmp_path,
):
    launch = _launch("codex", vendor, auth, "launch-model")
    zero_usage = Usage(input_tokens=0, output_tokens=0, cache_read_tokens=0,
                       cache_creation_tokens=0, cache_creation_1h_tokens=0)

    async def test(pool):
        recorder = ClaudeRunRecorder(agent_id="manager", task_id=None, command=[], cwd=str(tmp_path),
                                     input_text="test", launch=launch, whole_process=True)
        await recorder.start()
        error = OSError("synthetic runtime failure")
        stream = CodexStream(model=launch.model)
        init, = stream.translate({"type": "thread.started", "thread_id": "thread-test"})
        await recorder.record(init)
        await recorder.record(usage_event(None, zero_usage, usage_complete=False))
        result, = stream.translate({"type": "turn.failed", "error": {"message": str(error)}})
        result["usage"] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_creation": {"ephemeral_1h_input_tokens": 0},
        }
        await recorder.record(result)
        if close == "finish":
            await recorder.finish(output_text=None, result_event=result, error=str(error))
        else:
            await recorder.end_left_open(error)

        row = await llm_records.get_record(recorder.record_id, pool=pool)
        guard = Guard(Config(mode=Mode.OBSERVE), pool=pool)
        await guard.rebuild()
        counter = next(c for c in guard.snapshot()["counters"] if c["scope"] == "global_day")
        assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"],
                row["cache_creation_tokens"]) == (0, 0, 0, 0)
        assert (row["model"], row["cost_usd"], counter["currency"], counter["spent_usd"],
                counter["cost_status"], counter["costless_runs"], counter["unpriced_models"],
                counter["subscription_unpriced_runs"]) == (None, None, currency, 0, "known", 1, {}, 0)

    run_db(test, monkeypatch)


@pytest.mark.parametrize("usage", [Usage(input_tokens=10), Usage(cost_usd=.125)], ids=["tokens", "cost"])
def test_settlement_usage_alone_supports_launch_model(usage, monkeypatch, tmp_path):
    launch = _launch("codex", VendorType.CODEX_LOGIN, AuthKind.OAUTH, "launch-model")

    async def test(pool):
        recorder = ClaudeRunRecorder(agent_id="manager", task_id=None, command=[], cwd=str(tmp_path),
                                     input_text="test", launch=launch)
        await recorder.start()
        await recorder.finish(output_text=None, result_event=None, usage=usage, error="interrupted")
        row = await llm_records.get_record(recorder.record_id, pool=pool)
        assert (row["model"], row["input_tokens"], row["cost_usd"]) == (
            launch.model, usage.input_tokens, usage.cost_usd)

    run_db(test, monkeypatch)


@pytest.mark.parametrize("init_model", [None, "init-model"], ids=["missing-init-model", "init-model-wins"])
def test_grok_later_reported_model_groups_priced_settlement(init_model, monkeypatch, tmp_path):
    launch = _launch("grok", VendorType.GROK_LOGIN, AuthKind.OAUTH, "launch-model")
    reported = "routed-model"

    async def test(pool):
        project = await projects.create_project(name="Grok settlement", pool=pool)
        await tasks.create_task(task_id="task-grok", requirement="test", project_id=project["id"], pool=pool)
        persisted = []
        for agent_id, amount in (("reviewer-1", .125), ("manager", .25)):
            recorder = ClaudeRunRecorder(agent_id=agent_id, task_id="task-grok", command=[],
                                         cwd=str(tmp_path), input_text="test", launch=launch)
            stream = GrokStream(model=launch.model)
            init = {"type": "system", "subtype": "init", "session_id": "test"}
            if init_model is not None:
                init["model"] = init_model
            await recorder.start()
            for raw in (init, {"type": "assistant", "message": {"model": reported, "usage": {"input_tokens": 10}}}):
                for event in stream.translate(raw):
                    await recorder.record(event)
            result, = stream.translate({"type": "result", "subtype": "success", "total_cost_usd": amount})
            await recorder.finish(output_text="done", result_event=result)
            row = await llm_records.get_record(recorder.record_id, pool=pool)
            persisted.append((row["model"], row["metadata"]["model_reported"], row["cost_usd"]))

        costs = (await llm_records.task_costs(["task-grok"], pool=pool))["task-grok"]
        expected = init_model or reported
        assert persisted == [(expected, reported, .125), (expected, reported, .25)]
        assert [(entry["model"], entry["cost_usd"]) for entry in costs["by_model"]] == [(expected, .125)]
        assert [(entry["model"], entry["cost_usd"]) for entry in costs["manager_by_model"]] == [(expected, .25)]

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("launch_model", "init_model", "auth", "vendor", "expect_diff"), [
    ("opus", "claude-opus-5-5", AuthKind.OAUTH, VendorType.CLAUDE_SUBSCRIPTION, False),
    ("opus[1m]", "claude-opus-5-5[1m]", AuthKind.OAUTH, VendorType.CLAUDE_SUBSCRIPTION, False),
    ("opus", "claude-sonnet-5-5", AuthKind.OAUTH, VendorType.CLAUDE_SUBSCRIPTION, True),
    ("opus", "claude-opus-5-5", AuthKind.API_KEY, VendorType.CUSTOM, True),
], ids=["oauth-alias-same", "oauth-alias-1m-same", "oauth-alias-different", "api-key-no-alias-map"])
def test_claude_code_alias_matching_reported_model_logs_no_difference(
    launch_model, init_model, auth, vendor, expect_diff, monkeypatch, tmp_path, caplog,
):
    provider = ProviderSpec("provider", "Provider", vendor, auth,
                            "claude-code" if auth is AuthKind.OAUTH else None)
    spec = ModelSpec("model", provider.id, launch_model, ApiProtocol.ANTHROPIC_MESSAGES)
    endpoint = Endpoint(provider.id, spec.protocol, "https://example.invalid" if auth is AuthKind.API_KEY else "")
    resolved = ResolvedModel(spec, provider, endpoint)
    profile = ResolvedAgentProfile("profile", "Profile", RuntimeSpec("runtime", "claude-code", "claude-code", "claude-code"),
                                   spec.id, resolved_model=resolved)
    launch = Launch(AgentSettings(profile=profile), role=AgentType.TASK_MANAGER, use_id="task_manager")

    async def test(pool):
        recorder = ClaudeRunRecorder(agent_id="manager", task_id=None, command=[],
                                     cwd=str(tmp_path), input_text="test", launch=launch)
        await recorder.start()
        await recorder.record({"type": "system", "subtype": "init", "session_id": "s1", "model": init_model})
        await recorder.finish(output_text="done", result_event={"type": "result", "subtype": "success", "total_cost_usd": 0.01})
        row = await llm_records.get_record(recorder.record_id, pool=pool)
        assert row["model"] == init_model
        differences = [record for record in caplog.records if record.name == "looper.agents.claude_cli"
                       and "differs from launch model" in record.getMessage()]
        assert len(differences) == int(expect_diff)

    with caplog.at_level(logging.INFO, logger="looper.agents.claude_cli"):
        run_db(test, monkeypatch)
