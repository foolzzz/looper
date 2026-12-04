"""A save of the processor's Agent Profile says which provider a subscription's next run goes to.

The notice is a typed field of the save's answer (``notices``), one per enabled subscription whose provider changed,
with the subscription's own configured ``max_events`` and ``max_age_minutes``. Without a change of provider the
answer has no such field. Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from looper.agents import agent_settings, api_v1, schedules
from looper.agents.v1_domains import global_settings
from looper.db import agent_setting_layers
from tests import subscription_support as stream
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

OTHER = "profile-other-provider"  # a Claude Code profile on a second account
HAIKU = "agent-claude-code-haiku-5-5"  # the built-in account's other model: the provider is the same
MAX_EVENTS, MAX_AGE = 7, 95  # neither is a default
NOW = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def logged_in(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fine(profile: Any, *, wait: bool = True) -> str | None:
        return None

    monkeypatch.setattr(agent_settings, "_login_problem", fine)


async def _world(pool: Any, *, enabled: bool = True, project: str = "p-one", schedule: str = "s-one",
                 events: int = 3) -> None:
    await pool.execute("INSERT INTO llm_providers (id, name, auth, oauth_runtime_type, vendor_type) VALUES "
                       "('prov-other', 'other-account', 'oauth', 'claude-code', 'claude-subscription') "
                       "ON CONFLICT DO NOTHING")
    await pool.execute("INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) VALUES "
                       "('prov-other', 'anthropic-messages', '') ON CONFLICT DO NOTHING")
    await pool.execute("INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
                       "('model-other', 'prov-other', 'opus', 'anthropic-messages') ON CONFLICT DO NOTHING")
    await pool.execute("INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
                       "($1, 'other profile', 'rt-claude-code', 'model-other') ON CONFLICT DO NOTHING", OTHER)
    await stream.source(pool)
    await pool.execute("INSERT INTO projects (id, name) VALUES ($1, $1) ON CONFLICT DO NOTHING", project)
    await pool.execute(
        "INSERT INTO schedules (id, project_id, name, cron, timezone, requirement, kind, enabled, run_budget_usd) "
        "VALUES ($1, $2, $1, '*/5 * * * *', 'UTC', 'Read', 'subscription', $3, 0.5)", schedule, project, enabled)
    await pool.execute(
        "INSERT INTO subscriptions (schedule_id, source_id, chat_kinds, sender_kinds, max_age_minutes, max_events, "
        "text_max_chars, output_kind) VALUES ($1, $2, '{group}', '{user}', $3, $4, 200, 'push')",
        schedule, stream.SOURCE, MAX_AGE, MAX_EVENTS)
    for n in range(events):
        await stream.add(pool, f"message {n}", sent_at=NOW - timedelta(minutes=5 + n))


def _only(answer: dict[str, Any]) -> dict[str, Any]:
    [notice] = answer["notices"]
    return notice


def test_a_role_save_to_another_provider_carries_the_configured_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)
        notice = _only(await agent_settings.update_role("processor", {"profile_id": OTHER}))
        assert notice == {"kind": "processor_provider_change", "provider_id": "prov-other",
                          "provider": "other-account", "previous_provider": "claude-subscription",
                          "schedule_id": "s-one", "schedule_name": "s-one", "project_id": "p-one",
                          "max_events": MAX_EVENTS, "max_age_minutes": MAX_AGE}
        # The same profile saved again changes nothing: no notice.
        assert "notices" not in await agent_settings.update_role("processor", {"profile_id": OTHER})

    run_db(test, monkeypatch)


def test_the_same_provider_is_not_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)
        answer = await agent_settings.update_role("processor", {"profile_id": HAIKU})
        assert "notices" not in answer and "notices_omitted" not in answer

    run_db(test, monkeypatch)


def test_a_save_without_a_profile_choice_or_for_another_role_has_no_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)
        assert "notices" not in await agent_settings.update_role("processor", {"run_budget_usd": 1.5})
        assert "notices" not in await agent_settings.update_role("planner", {"profile_id": OTHER})
        assert "notices" not in await agent_settings.update_project("p-one", {"profile_id": OTHER})

    run_db(test, monkeypatch)


def test_clearing_back_to_the_inherited_profile_names_the_provider_it_returns_to(
        monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)
        await agent_settings.update_role("processor", {"profile_id": OTHER})
        notice = _only(await agent_settings.update_role("processor", {"profile_id": None}))
        assert (notice["provider"], notice["previous_provider"]) == ("claude-subscription", "other-account")

    run_db(test, monkeypatch)


def test_a_provider_that_cannot_run_is_no_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)

        async def refuses_other(profile: Any, *, wait: bool = True) -> str | None:
            return "not signed in" if profile.provider.id == "prov-other" else None

        monkeypatch.setattr(agent_settings, "_login_problem", refuses_other)
        assert "notices" not in await agent_settings.update_role("processor", {"profile_id": OTHER})

    run_db(test, monkeypatch)


@pytest.mark.parametrize("events,notified", [(2, True), (0, False)])
def test_a_first_choice_after_a_refusal_needs_something_held_back(
        monkeypatch: pytest.MonkeyPatch, events: int, notified: bool) -> None:
    async def test(pool: Any) -> None:
        await _world(pool, events=events)
        await agent_setting_layers.put_layer("role", "processor", None, {"profile_id": OTHER})
        failing = {"on": True}

        async def refuses_other(profile: Any, *, wait: bool = True) -> str | None:
            return "not signed in" if failing["on"] and profile.provider.id == "prov-other" else None

        monkeypatch.setattr(agent_settings, "_login_problem", refuses_other)
        # Before the save the processor does not run (its chosen account is not signed in); the save moves it to
        # a profile that can.
        answer = await agent_settings.update_role("processor", {"profile_id": HAIKU})
        if notified:
            notice = _only(answer)
            assert (notice["provider"], notice["previous_provider"]) == ("claude-subscription", None)
        else:
            assert "notices" not in answer

    run_db(test, monkeypatch)


def test_a_message_outside_the_window_or_after_the_cursor_is_not_held_back(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool, events=0)
        await stream.add(pool, "too old", sent_at=NOW - timedelta(minutes=MAX_AGE + 30))
        seq = await stream.add(pool, "read already", sent_at=NOW - timedelta(minutes=3))
        await pool.execute("UPDATE subscriptions SET cursor_seq = $1 WHERE schedule_id = 's-one'", seq)
        await agent_setting_layers.put_layer("role", "processor", None, {"profile_id": OTHER})

        async def refuses_other(profile: Any, *, wait: bool = True) -> str | None:
            return "not signed in" if profile.provider.id == "prov-other" else None

        monkeypatch.setattr(agent_settings, "_login_problem", refuses_other)
        assert "notices" not in await agent_settings.update_role("processor", {"profile_id": HAIKU})

    run_db(test, monkeypatch)


def test_a_project_save_reaches_that_projects_subscriptions_only(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)
        await _world(pool, project="p-two", schedule="s-two")
        answer = await agent_settings.update_project("p-one", {"profile_id": OTHER}, role="processor")
        assert _only(answer)["schedule_id"] == "s-one"
        assert "notices" not in await agent_settings.update_project("p-two", {"run_budget_usd": 2}, role="processor")

    run_db(test, monkeypatch)


def test_a_role_save_names_every_enabled_subscription_and_skips_a_disabled_one(
        monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)
        await _world(pool, project="p-two", schedule="s-two")
        await _world(pool, project="p-three", schedule="s-off", enabled=False)
        answer = await agent_settings.update_role("processor", {"profile_id": OTHER})
        assert sorted(n["schedule_id"] for n in answer["notices"]) == ["s-one", "s-two"]

    run_db(test, monkeypatch)


def test_a_schedules_own_choice_carries_the_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)
        answer = await schedules.update_schedule("s-one", {"profile_overrides": {"processor": OTHER}})
        assert _only(answer)["provider"] == "other-account" and "schedule" in answer
        # Choosing a profile of the provider it already runs on, or saving without a profile field: nothing.
        again = await schedules.update_schedule("s-one", {"profile_overrides": {"processor": OTHER}})
        assert "notices" not in again
        assert "notices" not in await schedules.update_schedule("s-one", {"name": "renamed"})
        # An empty choice replaces every override: the processor falls back to the inherited provider.
        back = await schedules.update_schedule("s-one", {"profile_overrides": {}})
        assert _only(back)["provider"] == "claude-subscription"

    run_db(test, monkeypatch)


def test_the_answers_schema_accepts_the_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)
        answer = await agent_settings.update_role("processor", {"profile_id": OTHER})
        api_v1.validate_arguments(global_settings.AGENT_SETTINGS, answer)
        project = await agent_settings.update_project("p-one", {"profile_id": HAIKU}, role="processor")
        api_v1.validate_arguments(global_settings.PROJECT_AGENT_SETTINGS, project)
        # The role layer chose the other account just above, so the project's choice moves the processor back.
        assert (_only(project)["provider"], _only(project)["previous_provider"]) == (
            "claude-subscription", "other-account")

    run_db(test, monkeypatch)


# --- every entry point that changes a processor's profile carries the same notice ---


async def _use_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from looper.agents.v1_domains import model_uses

    operation = next(op for op in model_uses.OPERATIONS if op.operation_id == name)
    answer = await model_uses.run(None, operation, arguments, api_v1.OPERATOR, {})
    api_v1.validate_arguments(operation.result, answer)
    return answer


def test_the_model_uses_page_carries_the_notice_and_its_schema_accepts_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)
        answer = await _use_call("model_uses.set", {"use_id": "processor.subscription", "profile_id": OTHER})
        assert answer["status"] == "applied"
        notice = _only(answer)
        assert (notice["provider"], notice["max_events"], notice["max_age_minutes"]) == (
            "other-account", MAX_EVENTS, MAX_AGE)
        # The same choice again, a profile of the provider it already runs on: no field at all.
        again = await _use_call("model_uses.set", {"use_id": "processor.subscription", "profile_id": OTHER})
        assert "notices" not in again
        # Clearing returns the processor to the built-in provider: that is a change too.
        back = await _use_call("model_uses.clear", {"use_id": "processor.subscription"})
        assert _only(back)["provider"] == "claude-subscription"

    run_db(test, monkeypatch)


def test_the_model_uses_page_has_no_notice_for_a_use_that_is_not_the_processor(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _world(pool)
        answer = await _use_call("model_uses.set", {"use_id": "planner", "profile_id": OTHER})
        assert answer["status"] == "applied" and "notices" not in answer

    run_db(test, monkeypatch)


def test_the_schedule_admin_operation_carries_the_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        from types import SimpleNamespace

        from looper.agents.v1_domains import schedule_writes

        await _world(pool)
        operation = next(op for op in schedule_writes.OPERATIONS if op.operation_id == "schedule_admin.update")
        server = SimpleNamespace(_runtime_root=None, _scheduler=None)
        answer = await schedule_writes.run(server, operation, {
            "schedule_id": "s-one", "fields": {"profile_overrides": {"processor": OTHER}}}, api_v1.OPERATOR, {})
        api_v1.validate_arguments(operation.result, answer)
        assert _only(answer)["provider"] == "other-account"

    run_db(test, monkeypatch)


def test_the_manager_tools_carry_the_notice_and_say_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        from looper.agents.ops import Call, Turn
        from looper.agents.ops import schedules as ops_schedules
        from looper.agents.ops import settings as ops_settings

        await _world(pool)
        turn = Turn(None, None)
        row = await pool.fetchrow("SELECT * FROM schedules WHERE id = 's-one'")
        answer = await ops_schedules._update(
            Call({"schedule": "s-one", "fields": {"profiles": {"processor": OTHER}}}, turn, None), dict(row), {})
        assert _only(answer)["provider"] == "other-account"
        said = [block for block in turn.blocks if "other-account" in block]
        assert said and f"最多 {MAX_EVENTS} 条" in said[0] and "1小时35分钟" in said[0]
        # Choosing the processor's profile through the settings tool says it as well (no schedule override now).
        turn = Turn(None, None)
        answer = await ops_settings._set(Call({"role": "processor", "values": {"profile": HAIKU}}, turn, None))
        assert answer["effective"]["processor"]["profile"]["value"]
        assert "notices" not in answer  # the schedule's own choice still decides: the provider did not change
        turn = Turn(None, None)
        await agent_settings.update_project("p-one", {"profile_id": None}, role="processor")
        await schedules.update_schedule("s-one", {"profile_overrides": {}})
        answer = await ops_settings._set(Call({"role": "processor", "values": {"profile": OTHER}}, turn, None))
        assert _only(answer)["provider"] == "other-account"
        assert any("other-account" in block for block in turn.blocks)

    run_db(test, monkeypatch)


# --- a failure of the notice never fails or alters a committed save ---


def test_a_failing_notice_read_after_the_save_is_logged_and_the_save_answers(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    async def test(pool: Any) -> None:
        from looper.agents import processor_provider_notice as module

        await _world(pool)
        real = module._subscriptions
        calls = {"n": 0}

        async def second_read_fails(project_id: str | None, schedule_id: str | None) -> list[dict[str, Any]]:
            calls["n"] += 1
            if calls["n"] > 1:
                raise RuntimeError("database went away")
            return await real(project_id, schedule_id)

        monkeypatch.setattr(module, "_subscriptions", second_read_fails)
        answer = await agent_settings.update_role("processor", {"profile_id": OTHER})
        assert "notices" not in answer and "roles" in answer
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope = 'role' AND role = 'processor'") == OTHER

    run_db(test, monkeypatch)


def test_a_failing_snapshot_before_the_save_does_not_stop_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        from looper.agents import processor_provider_notice as module

        await _world(pool)

        async def broken(project_id: str | None, schedule_id: str | None) -> list[dict[str, Any]]:
            raise RuntimeError("database went away")

        monkeypatch.setattr(module, "_subscriptions", broken)
        answer = await agent_settings.update_role("processor", {"profile_id": OTHER})
        assert "notices" not in answer and "roles" in answer

    run_db(test, monkeypatch)


def test_the_computation_reads_at_most_scan_max_subscriptions(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        from looper.agents import processor_provider_notice as module

        monkeypatch.setattr(module, "SCAN_MAX", 2)
        for n in range(4):
            await _world(pool, project=f"p-{n}", schedule=f"s-{n}")
        answer = await agent_settings.update_role("processor", {"profile_id": OTHER})
        assert sorted(n["schedule_id"] for n in answer["notices"]) == ["s-0", "s-1"]

    run_db(test, monkeypatch)


def test_fact_lines_say_the_window_in_chinese_units() -> None:
    from looper.agents import processor_provider_notice as module

    answer = {"notices": [{"schedule_name": "收件", "max_events": 5, "max_age_minutes": 1500, "provider": "acct"}],
              "notices_omitted": 2}
    assert module.fact_lines(answer) == [
        "「收件」下一次运行会把待处理的消息（最多 5 条、最近 1天1小时以内）发给 acct，按它计费。",
        "另有 2 个订阅同样受影响。"]
    assert module.fact_lines({}) == []
    assert module.carried({"notices": [1], "x": 2}) == {"notices": [1]}
