import logging

import pytest

from looper.agents.agent_settings import AgentSettings, Launch
from looper.agents.claude_cli import ClaudeRunRecorder
from looper.agents.profile_registry import (
    Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec,
)
from looper.agents.runtimes import ApiProtocol, AuthKind, VendorType
from looper.agents.runtimes.codex import CodexStream
from looper.db import llm_records, projects, tasks
from tests.db_support import run_db


@pytest.mark.parametrize(("runtime", "agent_id", "group", "reported"), [
    ("codex", "reviewer-1", "by_model", None),
    ("coco", "manager", "manager_by_model", None),
    ("codex", "reviewer-1", "by_model", "runtime-model"),
], ids=["codex", "coco", "runtime-override"])
def test_settlement_model(runtime, agent_id, group, reported, monkeypatch, tmp_path, caplog):
    model = "launch-model"
    vendor = VendorType.CODEX_LOGIN if runtime == "codex" else VendorType.COCO_LOGIN
    provider = ProviderSpec("provider", "Provider", vendor, AuthKind.OAUTH, runtime)
    spec = ModelSpec("model", provider.id, model, ApiProtocol.OPENAI_RESPONSES)
    resolved = ResolvedModel(spec, provider, Endpoint(provider.id, spec.protocol, ""))
    profile = ResolvedAgentProfile("profile", "Profile", RuntimeSpec("runtime", runtime, runtime, runtime),
                                   spec.id, resolved_model=resolved)
    launch = Launch(AgentSettings(profile=profile))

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
        differences = [record for record in caplog.records if record.name == "looper.agents.claude_cli"
                       and model in record.getMessage()]
        assert len(differences) == int(reported is not None)
        if reported:
            assert reported in differences[0].getMessage()

    with caplog.at_level(logging.INFO, logger="looper.agents.claude_cli"):
        run_db(test, monkeypatch)
