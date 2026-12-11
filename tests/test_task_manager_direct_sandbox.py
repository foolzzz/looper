"""The task Manager's runtime checks are decisions by capability and the ``task_manager_direct_sandbox`` setting.

``codex`` stands in for a runtime that can host the task Manager but has no shell sandbox: its adapter gets
``task_manager_launch`` here, the way the DSH runner will declare it later. Claude Code is the sandboxed runtime.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from looper.agents import agent_settings, api_v1, chat_settings, model_use_settings, task_manager_runtime
from looper.agents import task_manager_sandbox, task_manager_settings as settings
from looper.agents.ops import ErrorCode, OpError
from looper.agents.runtimes import ADAPTERS, CLAUDE_CODE, adapter
from looper.agents.tiers import task_manager as tm
from looper.agents.v1_domains import task_manager_direct_sandbox as direct_api
from looper.db import chat, projects, tasks
from tests.db_support import run_db
from tests.test_task_manager_launch import launch
from tests.task_manager_support import NativeTaskManager, Sink

REASON = "sandbox_required_runtime_unsupported"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox_stored", None)
    monkeypatch.setattr(agent_settings, "_login_problem", AsyncMock(return_value=None))
    monkeypatch.setattr(tm, "current_pool", lambda: None)


@pytest.fixture
def sandboxless_host(monkeypatch):
    """Codex can start the task Manager and has no sandbox."""
    monkeypatch.setattr(type(adapter("codex")), "task_manager_launch", True)
    assert adapter("codex").shell_sandbox is False


def _set(monkeypatch, value: str) -> None:
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", value)


# runtime x setting: (runtime, setting) -> the decision
TABLE = [
    ("claude-code", "required", None),
    ("claude-code", "not_required", None),
    ("codex", "required", task_manager_runtime.Problem.SANDBOX_REQUIRED),
    ("codex", "not_required", None),
    ("no-such-runtime", "required", task_manager_runtime.Problem.UNSUPPORTED),
    ("no-such-runtime", "not_required", task_manager_runtime.Problem.UNSUPPORTED),
]


@pytest.mark.parametrize(("runtime", "value", "expected"), TABLE)
def test_decision_per_runtime_and_setting(monkeypatch, sandboxless_host, runtime, value, expected):
    _set(monkeypatch, value)
    assert task_manager_runtime.problem(runtime) is expected


def test_a_runtime_that_cannot_host_the_task_manager_is_unsupported_under_both_values(monkeypatch):
    for value in ("required", "not_required"):
        _set(monkeypatch, value)
        assert task_manager_runtime.problem("codex") is task_manager_runtime.Problem.UNSUPPORTED


def test_only_claude_code_declares_a_sandbox_and_the_launch():
    sandboxed = {name for name, item in ADAPTERS.items() if item.shell_sandbox}
    launching = {name for name, item in ADAPTERS.items() if item.task_manager_launch}
    assert sandboxed == {"claude-code"}
    assert launching == {"claude-code", "agy"}


def test_the_default_is_not_required_and_comes_from_the_default(monkeypatch):
    assert chat_settings.DEFAULT_TASK_MANAGER_DIRECT_SANDBOX == "not_required"
    assert chat_settings.task_manager_direct_sandbox_view() == {
        "value": "not_required", "source": "default", "default": "not_required"}


def test_stored_values_load_and_an_unknown_value_never_relaxes(monkeypatch):
    chat_settings._load_task_manager_direct_sandbox(None)
    assert chat_settings.task_manager_direct_sandbox() == "not_required"
    chat_settings._load_task_manager_direct_sandbox("required")
    assert chat_settings.task_manager_direct_sandbox_view()["source"] == "stored"
    assert chat_settings.task_manager_direct_sandbox() == "required"
    chat_settings._load_task_manager_direct_sandbox("not_required")
    assert chat_settings.task_manager_direct_sandbox() == "not_required"
    chat_settings._load_task_manager_direct_sandbox("garbage")
    assert chat_settings.task_manager_direct_sandbox() == "required"


def test_a_failed_read_at_load_leaves_the_sandbox_required(monkeypatch):
    from looper.agents.browser import browser_settings

    async def unreadable(keys):
        raise OSError("settings unreadable")

    monkeypatch.setattr(chat_settings.db_settings, "get_settings", unreadable)
    monkeypatch.setattr(browser_settings, "note_unreadable", lambda exc: None)
    with pytest.raises(OSError):
        asyncio.run(chat_settings.load())
    assert chat_settings.task_manager_direct_sandbox() == "required"


def test_the_notice_names_what_the_runtime_lacks_only_while_the_sandbox_is_not_required(monkeypatch, sandboxless_host):
    found = task_manager_runtime.notice("codex")
    assert found["reason"] == task_manager_runtime.NO_SANDBOX_NOTICE_REASON
    assert "no OS shell sandbox" in found["message"] and "unrestricted shell" in found["message"]
    assert task_manager_runtime.notice("claude-code") is None
    _set(monkeypatch, "required")
    assert task_manager_runtime.notice("codex") is None


def test_claude_code_command_line_is_the_same_under_both_values(tmp_path, monkeypatch):
    commands = []
    for value in ("required", "not_required"):
        _set(monkeypatch, value)
        commands.append(CLAUDE_CODE.operator_resident_command(
            "claude", cwd=tmp_path, prompt_file=tmp_path / "prompt.md", launch=launch(),
            settings_dir=tmp_path / f"settings-{value}", read_deny=()))
    first, second = ([item for item in command if "settings-" not in item] for command in commands)
    assert first == second
    contents = [json.loads(Path(command[command.index("--settings") + 1]).read_text()) for command in commands]
    assert contents[0] == contents[1]
    assert contents[0]["sandbox"]["enabled"] is True and "--tools" in commands[0]
    assert contents[0] == task_manager_sandbox.settings_content(
        tmp_path, read_deny=(), write_deny=task_manager_sandbox.shared_write_roots(CLAUDE_CODE.environment(launch())))


def test_the_operations_are_operator_only_and_declare_their_level():
    operations = {op.operation_id: op for op in direct_api.OPERATIONS}
    assert set(operations) == {"task_manager_direct_sandbox.get", "task_manager_direct_sandbox.update"}
    for operation in operations.values():
        assert operation.operator_only is True
    update = operations["task_manager_direct_sandbox.update"]
    assert update.summary.startswith("Relaxes a security boundary") and len(update.summary) <= 120
    assert update.level.value == "machine" and update.risk == "high" and update.confirms is True
    levels = json.loads((Path(__file__).parent / "operation_levels.json").read_text())
    assert levels["task_manager_direct_sandbox.update"] == "machine"
    assert levels["task_manager_direct_sandbox.get"] == "inside"


def test_update_answers_old_and_new_and_stores_nothing_but_the_key(monkeypatch):
    stored = {}

    async def put(values, **kwargs):
        stored.update(values)

    monkeypatch.setattr(chat_settings.db_settings, "put_settings", put)

    async def check():
        result = await direct_api.run(None, direct_api.OPERATIONS[1], {"value": "required"}, api_v1.OPERATOR, {})
        assert result == {"value": "required", "source": "stored", "default": "not_required",
                          "previous": "not_required"}
        assert stored == {"task_manager.direct_sandbox": "required"}
        cleared = await direct_api.run(None, direct_api.OPERATIONS[1], {"value": None}, api_v1.OPERATOR, {})
        assert cleared["value"] == "not_required" and cleared["source"] == "default"
        assert cleared["previous"] == "required"
        assert stored["task_manager.direct_sandbox"] is None
        with pytest.raises(ValueError):
            await chat_settings.update_task_manager_direct_sandbox("maybe")

    asyncio.run(check())


# -- the entries that reach the same state (DB) -------------------------------------------------------------------

async def _codex_profile(pool) -> str:
    capabilities = [item.value for item in adapter("codex").capabilities]
    await pool.execute(
        "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) VALUES "
        "('rt-synthetic-codex', 'synthetic codex', 'codex', 'native', $1)", capabilities)
    await pool.execute(
        "INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
        "('model-synthetic-codex', 'prov-codex-login', 'synthetic-model', 'openai-responses')")
    await pool.execute(
        "INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
        "('profile-synthetic-codex', 'synthetic codex profile', 'rt-synthetic-codex', 'model-synthetic-codex')")
    return "profile-synthetic-codex"


async def _task(pool) -> str:
    project = await projects.create_project(name="Direct sandbox", pool=pool)
    await tasks.create_task(task_id="task-direct-sandbox", requirement="Synthetic work",
                            project_id=project["id"], pool=pool)
    return "task-direct-sandbox"


def test_required_refuses_a_sandboxless_runtime_at_every_entry(monkeypatch, sandboxless_host):
    async def check(pool) -> None:
        codex = await _codex_profile(pool)
        task_id = await _task(pool)
        _set(monkeypatch, "required")
        # 1 role layer
        with pytest.raises(agent_settings.SettingsError) as caught:
            await agent_settings.update_role("task_manager", {"profile_id": codex}, operator=True)
        assert caught.value.details == {"reason": REASON, "setting": "task_manager_direct_sandbox"}
        assert await pool.fetchval(
            "SELECT count(*) FROM agent_setting_layers WHERE scope = 'role' AND role = 'task_manager'") == 0
        # 2 model uses
        with pytest.raises(OpError) as refused:
            await model_use_settings.set_use("task_manager", codex, operator=True)
        assert refused.value.details["reason"] == "incompatible_profile"
        assert REASON in refused.value.details["reasons"]
        # 3 the task's own profile
        with pytest.raises(OpError) as refused:
            await settings.set_task_manager_profile(task_id, codex)
        assert refused.value.code is ErrorCode.TASK_MANAGER_RUNTIME_UNSUPPORTED
        assert refused.value.details["reason"] == REASON and "task_manager_direct_sandbox" in str(refused.value)
        event = json.loads(await pool.fetchval(
            "SELECT content FROM chat_messages WHERE session_id = $1 AND role = 'event'", chat.task_thread(task_id)))
        assert event == {"kind": "model_switch_rejected", "profile_id": codex, "reason": REASON}
        # 4 creating a draft validates the same profile
        with pytest.raises(OpError) as refused:
            await settings.validate_task_manager_profile(codex)
        assert refused.value.details["reason"] == REASON
        assert await pool.fetchval("SELECT count(*) FROM task_profile_overrides WHERE task_id = $1", task_id) == 0

    run_db(check, monkeypatch)


def test_clearing_a_choice_falls_back_to_a_role_default_the_setting_now_refuses(monkeypatch, sandboxless_host):
    async def check(pool) -> None:
        codex = await _codex_profile(pool)
        task_id = await _task(pool)
        saved = await agent_settings.update_role("task_manager", {"profile_id": codex}, operator=True)
        # the save carries the factual notice
        assert [item["reason"] for item in saved["warnings"]] == [task_manager_runtime.NO_SANDBOX_NOTICE_REASON]
        await settings.validate_task_manager_profile(None)  # not_required: the role default runs
        _set(monkeypatch, "required")
        with pytest.raises(OpError) as refused:
            await settings.validate_task_manager_profile(None)
        assert refused.value.details["reason"] == REASON
        with pytest.raises(OpError) as refused:
            await settings.set_task_manager_profile(task_id, None)
        assert refused.value.details["reason"] == REASON

    run_db(check, monkeypatch)


def test_not_required_allows_the_sandboxless_runtime_with_a_notice_at_save_and_in_the_view(monkeypatch, sandboxless_host):
    async def check(pool) -> None:
        codex = await _codex_profile(pool)
        result = await model_use_settings.set_use("task_manager", codex, operator=True)
        assert result["status"] == "applied"
        assert [item["reason"] for item in result["warnings"]] == [task_manager_runtime.NO_SANDBOX_NOTICE_REASON]
        row = result["use"]
        assert [item["reason"] for item in row["warnings"]] == [task_manager_runtime.NO_SANDBOX_NOTICE_REASON]
        assert row["requires"] == [] and row["problem"] is None
        # a Claude Code profile carries no notice
        again = await model_use_settings.set_use("task_manager", "agent-claude-code-opus", operator=True)
        assert "warnings" not in again and "warnings" not in again["use"]

    run_db(check, monkeypatch)


def test_model_uses_reports_the_sandbox_requirement_only_while_required(monkeypatch, sandboxless_host):
    from looper.agents import model_uses

    async def check(pool) -> None:
        by_id = {row["id"]: row for row in (await model_uses.list_uses())["uses"]}
        assert by_id["task_manager"]["requires"] == []
        _set(monkeypatch, "required")
        by_id = {row["id"]: row for row in (await model_uses.list_uses())["uses"]}
        assert by_id["task_manager"]["requires"] == ["CLAUDE_CODE_SANDBOX"]
        assert "warnings" not in by_id["task_manager"]

    run_db(check, monkeypatch)


@pytest.mark.parametrize("value", ["required", "not_required"])
def test_a_claude_code_profile_is_accepted_under_both_values(monkeypatch, value):
    async def check(pool) -> None:
        _set(monkeypatch, value)
        await settings.validate_task_manager_profile("agent-claude-code-opus")
        saved = await agent_settings.update_role("task_manager", {"profile_id": "agent-claude-code-opus"}, operator=True)
        assert "warnings" not in saved

    run_db(check, monkeypatch)


def test_launch_refuses_and_stops_a_sandboxless_process_once_the_sandbox_is_required(monkeypatch, tmp_path, sandboxless_host):
    native = NativeTaskManager(monkeypatch, tmp_path)

    async def check(db):
        task_id, _, _ = await native.create(db)
        pool = tm.TaskManagerPool(tmp_path / "runtime", native.executable, max_resident=lambda: 2)
        try:
            profile = native.settings.profile
            native.settings = replace(native.settings, profile=replace(
                profile, runtime=replace(profile.runtime, type="codex"), agent_teams=False))
            stop = AsyncMock()
            resident = pool.agent(task_id).resident
            monkeypatch.setattr(resident, "stop", stop)
            # The process is already running, as it is after a turn under not_required: ``prepare``'s own cleanup
            # (which stops only a process that never started) does not run, so only the launch check's stop can.
            monkeypatch.setattr(type(resident), "started", property(lambda self: True))
            _set(monkeypatch, "required")
            counts = Counter()
            monkeypatch.setattr(tm.task_manager_safety, "refusal_counts", counts)
            sink = Sink()
            result = await pool.submit(task_id, "reply", message_id="message-one", sink=sink)
            assert result.state == "refused" and result.reason.value == REASON
            assert sum(n for (reason, _, _), n in counts.items() if reason == REASON) == 1, counts
            await sink.done()
            assert "task_manager_direct_sandbox" in sink.finals[0][0]
            stop.assert_any_await(kill=True)
            assert native.records("launch") == []
        finally:
            await pool.shutdown()

    run_db(check, monkeypatch, timeout=30)
