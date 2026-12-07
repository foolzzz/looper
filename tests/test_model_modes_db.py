import pytest

from looper.agents import model_modes
from looper.agents.model_uses import list_uses
from looper.agents.ops import OpError
from tests.db_support import run_db


def test_save_copy_update_and_delete_preserve_global_profiles(monkeypatch):
    async def check(pool):
        before = await list_uses()
        initial = await model_modes.list_modes()
        assert initial["current_key"] == "claude"
        assert not initial["modes"][1]["usable"]
        saved = await model_modes.copy_mode("claude", "My Claude")
        assert saved["usable"]
        key = saved["key"]
        with pytest.raises(OpError) as duplicate:
            await model_modes.copy_mode("claude", "  MY CLAUDE  ")
        assert duplicate.value.details["reason"] == "name_conflict"
        assert (await model_modes.update_mode(key, name="My other Claude"))["key"] == key
        with pytest.raises(OpError) as readonly:
            await model_modes.update_mode("claude", name="Renamed")
        assert readonly.value.details["reason"] == "builtin_readonly"
        with pytest.raises(OpError) as error:
            await model_modes.delete_mode("claude")
        assert error.value.details["reason"] == "builtin_readonly"
        await model_modes.delete_mode(key)
        assert before == await list_uses()
    run_db(check, monkeypatch)


@pytest.mark.parametrize("name", ["", "a" * 241, "bad\nname", "-flag", "Claude"])
def test_custom_name_validation(monkeypatch, name):
    async def check(pool):
        with pytest.raises(OpError):
            await model_modes.copy_mode("claude", name)
    run_db(check, monkeypatch)


def test_incompatible_presets_are_saved_as_unusable(monkeypatch):
    async def check(pool):
        assignments = dict(model_modes.CLAUDE)
        assignments["worker"] = assignments["explorer"]
        assignments["processor.subscription"] = assignments["explorer"]
        saved = await model_modes.create_mode("Mismatched seats", assignments)
        assert not saved["usable"]
        reasons = {item["use_id"]: item["reasons"] for item in saved["items"]}
        assert "seat_profiles_differ" in reasons["consult"]
        assert "shared_role_layer" in reasons["processor.subscription"]
    run_db(check, monkeypatch)


def test_switch_rejects_incompatible_mode_without_writing(monkeypatch):
    async def check(pool):
        assignments = dict(model_modes.CLAUDE)
        assignments["worker"] = assignments["explorer"]
        saved = await model_modes.create_mode("Mixed seats", assignments)
        before = await pool.fetch("SELECT * FROM agent_setting_layers")
        with pytest.raises(OpError) as error:
            await model_modes.switch_mode(saved["key"], acknowledge=True)
        assert error.value.details["reason"] == "mode_unusable"
        assert before == await pool.fetch("SELECT * FROM agent_setting_layers")
    run_db(check, monkeypatch)


def test_switch_rolls_back_when_second_role_write_fails(monkeypatch):
    async def check(pool):
        before = await pool.fetch("SELECT * FROM agent_setting_layers")
        calls = 0
        real = model_modes.agent_setting_layers.put_layer

        async def fail_second(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("second write")
            return await real(*args, **kwargs)

        monkeypatch.setattr(model_modes.agent_setting_layers, "put_layer", fail_second)
        with pytest.raises(RuntimeError, match="second write"):
            await model_modes.switch_mode("claude", acknowledge=True)
        assert calls == 2
        assert before == await pool.fetch("SELECT * FROM agent_setting_layers")
        assert await pool.fetchval("SELECT active_key FROM model_mode_state") is None
    run_db(check, monkeypatch)


def test_combined_acknowledgement_keeps_existing_steps_and_overrides(monkeypatch):
    async def check(pool):
        assignments = dict(model_modes.CLAUDE)
        assignments["worker"] = assignments["reviewer"] = assignments["explorer"]
        saved = await model_modes.create_mode("Sonnet seats", assignments)
        from looper.db import agent_setting_layers

        await agent_setting_layers.put_layer("role", "worker", None, {"harness_prompt": "Synthetic harness"})
        await pool.execute(
            "INSERT INTO llm_records(agent_id, status, run_kind, metadata) "
            "VALUES ('worker-fixture', 'running', 'worker', jsonb_build_object('profile_id', $1::text))",
            model_modes.CLAUDE["worker"])
        before = await pool.fetch("SELECT * FROM agent_setting_layers")
        result = await model_modes.switch_mode(saved["key"])
        assert result["status"] == "needs_acknowledgement"
        assert result["running_steps"] == {"worker": 1, "reviewer": 0}
        assert before == await pool.fetch("SELECT * FROM agent_setting_layers")
        result = await model_modes.switch_mode(saved["key"], acknowledge=True)
        assert result["status"] == "applied"
        assert result["mode"]["current"]
        assert await pool.fetchval(
            "SELECT harness_prompt FROM agent_setting_layers WHERE scope='role' AND role='worker'"
        ) == "Synthetic harness"
        assert await pool.fetchval("SELECT metadata->>'profile_id' FROM llm_records") == model_modes.CLAUDE["worker"]
        with pytest.raises(OpError) as error:
            await model_modes.delete_mode(saved["key"])
        assert error.value.details["reason"] == "mode_in_use"
    run_db(check, monkeypatch)


def test_save_current_can_select_without_rewriting_roles(monkeypatch):
    async def check(pool):
        before = await pool.fetch("SELECT * FROM agent_setting_layers")
        saved = await model_modes.save_current("Current", use=True)
        assert saved["mode"]["current"]
        assert (await model_modes.list_modes())["current_key"] == saved["mode"]["key"]
        assert before == await pool.fetch("SELECT * FROM agent_setting_layers")
    run_db(check, monkeypatch)


def test_config_round_trip_preserves_modes_without_switching(monkeypatch):
    import json

    from looper.agents import config_transfer

    async def check(pool):
        await model_modes.save_current("Portable", use=True)
        async with pool.acquire() as conn:
            exported = json.loads("".join([chunk async for chunk in config_transfer.export_chunks(
                conn, include_projects=False, include_secrets=True)]))
            modes = exported["modes"]
            assert modes["active"] == "Portable"
            assert modes.keys() == {"active", "custom"}
            assert modes["custom"][0].keys() == {"name", "assignments"}
            assert modes["custom"][0]["assignments"]["worker"] == "claude-code/opus"
            assert exported["format"] == "looper-config/v5"
            await conn.execute("DELETE FROM model_mode_state")
            await conn.execute("DELETE FROM model_modes")
            before = await conn.fetch("SELECT * FROM agent_setting_layers")
            doc = {"format": exported["format"], "modes": modes}
            await config_transfer.run_import(conn, doc, apply=False)
            assert not await conn.fetchval("SELECT count(*) FROM model_modes")
            await config_transfer.run_import(conn, doc, apply=True)
            assert before == await conn.fetch("SELECT * FROM agent_setting_layers")
            assert await conn.fetchval("SELECT name FROM model_modes") == "Portable"
            active = await conn.fetchval("SELECT active_key FROM model_mode_state")
            assert active.startswith("mode-")
            await config_transfer.run_import(conn, {"format": "looper-config/v4"}, apply=True)
            assert await conn.fetchval("SELECT active_key FROM model_mode_state") == active
            with pytest.raises(config_transfer.ConfigFileError):
                await config_transfer.run_import(conn, {"format": "looper-config/v4", "modes": modes}, apply=True)
    run_db(check, monkeypatch)


def test_migration_is_additive_for_existing_model_use_assignments(monkeypatch):
    from looper.db import agent_setting_layers
    from looper.db.migrations import model_modes as migration

    async def check(pool):
        for worker in (None, model_modes.CLAUDE["explorer"]):
            await agent_setting_layers.put_layer("role", "worker", None, {"profile_id": worker})
            await pool.execute("DROP TABLE model_mode_state, model_mode_assignments, model_modes")
            await pool.execute("DELETE FROM schema_migrations WHERE name='model_modes'")
            before = await list_uses()
            async with pool.acquire() as conn, conn.transaction():
                assert await migration.apply(conn, sql="", state=None)
            assert await list_uses() == before
            assert await pool.fetchval("SELECT count(*) FROM model_modes") == 0
            assert await pool.fetchval("SELECT count(*) FROM model_mode_state") == 0
    run_db(check, monkeypatch)


def test_a_deleted_profile_leaves_the_custom_mode_with_its_saved_name(monkeypatch):
    from looper.agents.profile_registry import delete_profile

    async def check(pool):
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "SELECT 'agent-mode-fixture', 'Fixture Profile', runtime_id, model_id "
            "FROM agent_profiles WHERE id = $1", model_modes.CLAUDE["worker"])
        assignments = {**model_modes.CLAUDE, "worker": "agent-mode-fixture", "reviewer": "agent-mode-fixture"}
        mode = await model_modes.create_mode("Fixture mode", assignments)
        assert mode["usable"]
        await delete_profile("agent-mode-fixture")
        detail = await model_modes.get_mode(mode["key"])
        worker = next(item for item in detail["items"] if item["use_id"] == "worker")
        assert worker["profile_name"] == "Fixture Profile" and worker["reasons"] == ["profile_missing"]
        with pytest.raises(OpError, match="mode unusable"):
            await model_modes.switch_mode(mode["key"], acknowledge=True)
    run_db(check, monkeypatch)


def test_confirmed_subscriptions_and_saved_overrides_are_reported_together(monkeypatch):
    from looper.db import agent_setting_layers, tasks
    from tests.subscription_support import source

    async def check(pool):
        await pool.execute("INSERT INTO projects(id,name) VALUES ('project-mode','Mode fixture')")
        await source(pool, "mode-source")
        await pool.execute(
            "INSERT INTO schedules(id,project_id,name,cron,timezone,requirement,kind) "
            "VALUES ('mode-schedule','project-mode','Mode fixture','0 9 * * *','UTC','Extract','subscription')")
        await pool.execute(
            "INSERT INTO subscriptions(schedule_id,source_id,chat_kinds,sender_kinds,max_age_minutes,"
            "max_events,text_max_chars,output_kind,target_confirmed_at,target_confirmed_version) "
            "VALUES ('mode-schedule','mode-source','{p2p}','{user}',180,500,200,'push',now(),'fixture')")
        await tasks.create_task(task_id="mode-task", project_id="project-mode", requirement="Example",
                                work_dir="/workspace", status="stopped", pool=pool)
        profile = model_modes.CLAUDE["explorer"]
        await pool.execute("INSERT INTO task_profile_overrides(task_id,role,profile_id) "
                           "VALUES ('mode-task','worker',$1)", profile)
        await agent_setting_layers.put_layer("role_project", "worker", "project-mode", {"profile_id": profile})
        values = {key: profile if key.startswith("processor.") else val for key, val in model_modes.CLAUDE.items()}
        saved = await model_modes.create_mode("Mode with overrides", values)
        assert saved["usable"]
        result = await model_modes.switch_mode(saved["key"])
        assert result["status"] == "needs_acknowledgement"
        assert result["affected_subscriptions"] == 1
        assert result["unchanged_overrides"]["project"] == result["unchanged_overrides"]["task"] == 1
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='processor'") is None
        await model_modes.switch_mode(saved["key"], acknowledge=True)
        assert await pool.fetchval("SELECT profile_id FROM task_profile_overrides WHERE task_id='mode-task'") == profile
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role_project' AND role='worker'") == profile
    run_db(check, monkeypatch)


def test_switch_rechecks_profiles_after_the_first_preflight(monkeypatch):
    from looper.agents.profile_registry import delete_profile

    async def check(pool):
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "SELECT 'agent-disappears', 'Transient Profile', runtime_id, model_id "
            "FROM agent_profiles WHERE id = $1", model_modes.CLAUDE["worker"])
        values = {**model_modes.CLAUDE, "worker": "agent-disappears", "reviewer": "agent-disappears"}
        mode = await model_modes.create_mode("Transient mode", values)
        real = model_modes.snapshot

        async def delete_after_lock_snapshot(**kwargs):
            state = await real(**kwargs)
            if not await kwargs["pool"].fetchval("SHOW transaction_read_only") == "on":
                if "agent-disappears" in state.names:
                    await delete_profile("agent-disappears")
            return state

        monkeypatch.setattr(model_modes, "snapshot", delete_after_lock_snapshot)
        before = await pool.fetch("SELECT * FROM agent_setting_layers")
        with pytest.raises(OpError) as error:
            await model_modes.switch_mode(mode["key"], acknowledge=True)
        assert error.value.details["reason"] == "mode_unusable"
        assert {"use_id": "worker", "reasons": ["profile_missing"]} in error.value.details["items"]
        assert await pool.fetch("SELECT * FROM agent_setting_layers") == before
    run_db(check, monkeypatch)


@pytest.mark.parametrize("use_id, reason", [("consult", "follows_derived"), ("unknown", "unknown_use")])
def test_assignment_shape_is_checked_on_create_and_update(monkeypatch, use_id, reason):
    async def check(pool):
        saved = await model_modes.copy_mode("claude", "Good definition")
        assignments = {**model_modes.CLAUDE, use_id: model_modes.CLAUDE["worker"]}
        for operation in (model_modes.create_mode("New definition", assignments),
                          model_modes.update_mode(saved["key"], assignments=assignments)):
            with pytest.raises(OpError) as error:
                await operation
            assert {"use_id": use_id, "reasons": [reason]} in error.value.details["items"]
        assert await pool.fetchval("SELECT count(*) FROM model_modes") == 1
    run_db(check, monkeypatch)


@pytest.mark.xfail(strict=True, reason="#2178: deepseek mode under the runner-form DSH awaits a decision")
def test_builtin_deepseek_switches_with_a_complete_runner_binding(monkeypatch):
    from looper.agents.agent_settings import AgentType, load_agent_settings
    from looper.agents.mode_selection import ChoiceSource, run_selection
    from looper.agents.runtimes import ADAPTERS, dsh
    from looper.agents.runtimes.dsh_runner import DshRunnerRuntime
    from looper.agents.runtimes.pricing import BUILTIN_PRICES, PRICE_FIELDS

    runner = DshRunnerRuntime(None, dsh=None)

    async def check(pool):
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) "
            "VALUES ('rt-mode-dsh', 'DSH mode fixture', 'dsh', 'native', $1)",
            [item.value for item in runner.capabilities])
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type) "
            "VALUES ('provider-mode-dsh', 'Mode fixture', 'api_key', 'deepseek')")
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('provider-mode-dsh', 'anthropic-messages', 'https://api.deepseek.com/anthropic')")
        for suffix in ("deepseek-v4-pro", "deepseek-flash"):
            prices = BUILTIN_PRICES[suffix]
            await pool.execute(
                "INSERT INTO llm_models (id, provider_id, protocol, name, background_model, "
                "input_usd_per_mtok, output_usd_per_mtok, cache_read_usd_per_mtok, cache_write_usd_per_mtok) "
                "VALUES ($1, 'provider-mode-dsh', 'anthropic-messages', $2, 'deepseek-flash', $3, $4, $5, $6)",
                f"model-fixture-{suffix}", f"{suffix}[1m]", *(getattr(prices, field) for field in PRICE_FIELDS))
            await pool.execute(
                "INSERT INTO agent_profiles (id, name, runtime_id, model_id, effort) "
                "VALUES ($1, $2, 'rt-mode-dsh', $3, 'high')",
                f"agent-fixture-{suffix}", f"dsh/{suffix}", f"model-fixture-{suffix}")

        async def reasons(use):
            mode = await model_modes.get_mode("deepseek")
            return next(item["reasons"] for item in mode["items"] if item["use_id"] == use)

        monkeypatch.setitem(ADAPTERS, "dsh", dsh.DshRuntime())
        assert "not_claude_code" in await reasons("task_manager")
        monkeypatch.setitem(ADAPTERS, "dsh", runner)
        assert "api_key_missing" in await reasons("worker")
        await pool.execute("INSERT INTO llm_provider_secrets VALUES ('provider-mode-dsh', 'synthetic-test-value')")
        await pool.execute("UPDATE llm_models SET cache_write_usd_per_mtok=NULL WHERE id='model-fixture-deepseek-v4-pro'")
        assert "prices_incomplete" in await reasons("manager")
        await pool.execute("UPDATE llm_models SET cache_write_usd_per_mtok=1.32 WHERE id='model-fixture-deepseek-v4-pro'")
        await pool.execute(
            "UPDATE llm_providers SET env = '[{\"key\":\"REGION\",\"value\":\"fixture\"}]' "
            "WHERE id='provider-mode-dsh'")
        assert "provider_env_unsupported" in await reasons("worker")
        await pool.execute("UPDATE llm_providers SET env = '[]' WHERE id='provider-mode-dsh'")
        result = await model_modes.switch_mode("deepseek", acknowledge=True)
        assert result["status"] == "applied"
        assert result["mode"]["usable"]
        assert any(item["reason"] == "task_manager_runtime_without_sandbox" for item in result["warnings"])
        chosen = await load_agent_settings(AgentType.WORKER, profile_id=model_modes.CLAUDE["worker"], static=True)
        marker = await run_selection("worker", chosen.profile, ChoiceSource.OPERATOR)
        assert marker["assigned_profile_id"] == "agent-fixture-deepseek-v4-pro"
        assert marker["runtime_differs"] and marker["provider_differs"]
        assert (await model_modes.switch_mode("claude", acknowledge=True))["mode"]["current"]
    run_db(check, monkeypatch)


@pytest.mark.parametrize("source", ["planner", "role", "operator", "user"])
def test_outside_mode_run_record(monkeypatch, source):
    from looper.agents.agent_settings import AgentType, Launch, load_agent_settings
    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.agents.mode_selection import ChoiceSource
    from looper.db import llm_records

    async def check(pool):
        chosen = model_modes.CLAUDE["explorer"]
        settings = await load_agent_settings(AgentType.WORKER, profile_id=chosen, static=True)
        async def record(settings):
            launch = Launch(settings, role=AgentType.WORKER, use_id="worker")
            recorder = ClaudeRunRecorder(agent_id="worker-fixture", task_id=None, command=[], cwd=".",
                                         input_text="fixture", launch=launch, choice_source=ChoiceSource(source))
            await recorder.start()
            row = await llm_records.get_record(recorder.record_id, pool=pool)
            await recorder.end_left_open()
            return row.get("mode_selection")

        assert await record(settings) is None
        await model_modes.switch_mode("claude", acknowledge=True)
        assert await record(settings) == {
            "outside_mode": True, "mode_id": "claude", "use_id": "worker",
            "assigned_profile_id": model_modes.CLAUDE["worker"], "chosen_profile_id": chosen,
            "source": source, "runtime_differs": False, "provider_differs": False,
        }
        assert await record(await load_agent_settings(AgentType.WORKER, static=True)) is None
        assert (await llm_records.list_records(pool=pool))[1]["mode_selection"]["source"] == source

    run_db(check, monkeypatch)


def test_strict_default_and_operator_override(monkeypatch):
    from looper.agents.mode_selection import ChoiceSource, check_choice

    async def check(pool):
        chosen = model_modes.CLAUDE["explorer"]
        await model_modes.switch_mode("claude", acknowledge=True)
        assert (await model_modes.get_mode("claude"))["strict"] is False
        await check_choice("worker", chosen, ChoiceSource.PLANNER, task_id=None)
        await model_modes.update_mode("claude", strict=True)
        await check_choice("worker", chosen, ChoiceSource.OPERATOR, task_id=None)
        with pytest.raises(OpError) as refusal:
            await check_choice("worker", chosen, ChoiceSource.PLANNER, task_id=None)
        assert refusal.value.details["reason"] == "outside_model_mode"
        assert model_modes.CLAUDE["worker"] in str(refusal.value)
        assert await pool.fetchval("SELECT count(*) FROM llm_records") == 0
        saved = await pool.fetchval("SELECT selection->>'source' FROM model_mode_refusals")
        assert saved == "planner"
        await model_modes.update_mode("claude", strict=False)
        await check_choice("worker", chosen, ChoiceSource.PLANNER, task_id=None)
        assert await pool.fetchval("SELECT count(*) FROM model_mode_refusals") == 1

    run_db(check, monkeypatch)


@pytest.mark.parametrize("operator, source", [(True, "operator"), (False, "user")])
def test_manager_run_keeps_source_of_a_saved_session_choice(monkeypatch, operator, source):
    from looper.agents.agent_settings import AgentType, load_agent_settings
    from looper.agents.mode_selection import run_selection, source_for
    from looper.db import agent_sessions

    async def check(pool):
        await model_modes.switch_mode("claude", acknowledge=True)
        await model_modes.update_mode("claude", strict=True)
        chosen = model_modes.CLAUDE["explorer"]
        await agent_sessions.select_profile("manager", chosen, operator=operator)
        settings = await load_agent_settings(AgentType.MANAGER, static=True)
        assert settings.profile.id == chosen
        selection = await run_selection("manager", settings.profile, source_for(settings))
        assert selection["source"] == source

    run_db(check, monkeypatch)


def test_unavailable_mode_audit_keeps_the_run_record(monkeypatch):
    from unittest.mock import AsyncMock

    import asyncpg

    from looper.agents import mode_selection
    from looper.agents.agent_settings import AgentType, Launch, load_agent_settings
    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.db import llm_records

    async def check(pool):
        await model_modes.switch_mode("claude", acknowledge=True)
        settings = await load_agent_settings(AgentType.WORKER, profile_id=model_modes.CLAUDE["explorer"], static=True)
        monkeypatch.setattr(mode_selection, "assignment_for", AsyncMock(side_effect=asyncpg.InterfaceError("fixture")))
        recorder = ClaudeRunRecorder(agent_id="worker-example", task_id=None, command=[], cwd=".",
                                     input_text="sample", launch=Launch(settings, role=AgentType.WORKER, use_id="worker"))
        await recorder.start()
        record = await llm_records.get_record(recorder.record_id, pool=pool)
        assert record["agent_id"] == "worker-example"
        assert "mode_selection" not in record
        await recorder.end_left_open()

    run_db(check, monkeypatch)


def test_record_launch_and_selection_for_record_mark_only_inside_the_context(monkeypatch):
    from looper.agents.agent_settings import AgentType, Launch, load_agent_settings
    from looper.agents.mode_selection import ChoiceSource, record_launch, selection_for_record

    async def check(pool):
        await model_modes.switch_mode("claude", acknowledge=True)
        settings = await load_agent_settings(
            AgentType.WORKER, profile_id=model_modes.CLAUDE["explorer"], static=True)
        launch = Launch(settings, role=AgentType.WORKER, use_id="worker")
        assert await selection_for_record(pool) is None
        with record_launch(launch, ChoiceSource.PLANNER):
            marked = await selection_for_record(pool)
        assert marked == {
            "outside_mode": True, "mode_id": "claude", "use_id": "worker",
            "assigned_profile_id": model_modes.CLAUDE["worker"],
            "chosen_profile_id": model_modes.CLAUDE["explorer"],
            "source": "planner", "runtime_differs": False, "provider_differs": False,
        }
        assert await selection_for_record(pool) is None
        with record_launch(None, ChoiceSource.PLANNER):
            assert await selection_for_record(pool) is None

    run_db(check, monkeypatch)


def test_check_manager_choices_refuses_a_role_profile_off_the_api(monkeypatch):
    from looper.agents.mode_selection import check_manager_choices
    from looper.agents.ops import API_CHANNEL, OpError, Turn

    async def check(pool):
        await model_modes.switch_mode("claude", acknowledge=True)
        await model_modes.update_mode("claude", strict=True)
        chosen = model_modes.CLAUDE["explorer"]
        turn = Turn(channel="lark", chat="oc-mode")
        with pytest.raises(OpError) as refusal:
            await check_manager_choices(turn, {"processor": chosen}, task_id="task-mode")
        assert refusal.value.details["reason"] == "outside_model_mode"
        assert refusal.value.details["allowed_profile_ids"] == [model_modes.CLAUDE["processor.subscription"]]
        saved = await pool.fetchrow(
            "SELECT selection->>'use_id' AS use_id, selection->>'source' AS source "
            "FROM model_mode_refusals WHERE task_id = 'task-mode'")
        assert (saved["use_id"], saved["source"]) == ("processor.subscription", "role")
        await check_manager_choices(Turn(channel=API_CHANNEL, chat="api"), {"processor": chosen})
        assert await pool.fetchval("SELECT count(*) FROM model_mode_refusals") == 1

    run_db(check, monkeypatch)


def test_schedule_override_is_refused_while_the_mode_is_strict(monkeypatch):
    from types import SimpleNamespace

    from looper.agents.mode_selection import ChoiceSource
    from looper.agents.ops import API_CHANNEL, Call, OpError, Turn
    from looper.agents.ops.schedules import _check_model_mode

    async def check(pool):
        await model_modes.switch_mode("claude", acknowledge=True)
        chosen = model_modes.CLAUDE["explorer"]
        overrides = {"profile_overrides": {"worker": chosen}}
        chat = Call(arguments={}, turn=Turn(channel="lark", chat="oc-mode"), platform=SimpleNamespace())
        assert await _check_model_mode(chat, overrides) is ChoiceSource.ROLE
        assert await pool.fetchval("SELECT count(*) FROM model_mode_refusals") == 0
        await model_modes.update_mode("claude", strict=True)
        with pytest.raises(OpError) as refusal:
            await _check_model_mode(chat, overrides)
        assert refusal.value.details["reason"] == "outside_model_mode"
        assert refusal.value.details["allowed_profile_ids"] == [model_modes.CLAUDE["worker"]]
        assert await pool.fetchval("SELECT selection->>'source' FROM model_mode_refusals") == "role"
        api = Call(arguments={}, turn=Turn(channel=API_CHANNEL, chat="api"), platform=SimpleNamespace())
        assert await _check_model_mode(api, overrides) is None
        assert await _check_model_mode(chat, {"profile_overrides": {"worker": model_modes.CLAUDE["worker"]}}) is ChoiceSource.ROLE
        assert await pool.fetchval("SELECT count(*) FROM model_mode_refusals") == 1
        assert await pool.fetchval("SELECT count(*) FROM schedules") == 0

    run_db(check, monkeypatch)


def test_settings_role_write_is_refused_while_the_mode_is_strict(monkeypatch):
    from types import SimpleNamespace

    from looper.agents.ops import API_CHANNEL, Call, OpError, Turn
    from looper.agents.ops.settings import _set

    async def check(pool):
        await model_modes.switch_mode("claude", acknowledge=True)
        await model_modes.update_mode("claude", strict=True)
        chosen = model_modes.CLAUDE["explorer"]
        arguments = {"role": "worker", "values": {"profile": chosen}}
        before = await pool.fetchval("SELECT profile_id FROM agent_setting_layers WHERE scope = 'role' AND role = 'worker'")
        with pytest.raises(OpError) as refusal:
            await _set(Call(arguments=arguments, turn=Turn(channel="lark", chat="oc-mode"), platform=SimpleNamespace()))
        assert refusal.value.details["reason"] == "outside_model_mode"
        assert refusal.value.details["allowed_profile_ids"] == [model_modes.CLAUDE["worker"]]
        assert await pool.fetchval("SELECT selection->>'source' FROM model_mode_refusals") == "role"
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope = 'role' AND role = 'worker'") == before
        try:
            await _set(Call(arguments=arguments, turn=Turn(channel=API_CHANNEL, chat="api"), platform=SimpleNamespace()))
        except OpError as exc:
            assert exc.details.get("reason") != "outside_model_mode"
        else:
            assert await pool.fetchval(
                "SELECT profile_id FROM agent_setting_layers WHERE scope = 'role' AND role = 'worker'") == chosen

    run_db(check, monkeypatch)


@pytest.mark.parametrize(("profile_source", "refused_source"), [
    ("planner_task", "planner"),
    ("task_role", "role"),
    ("session", None),
])
def test_worker_start_refuses_planner_and_role_profiles(monkeypatch, tmp_path, profile_source, refused_source):
    from dataclasses import replace

    from looper.agents.agent_settings import AgentType, Layer, load_agent_settings
    from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
    from looper.agents.tiers.worker import WorkerConfig, WorkerPool

    class Continued(Exception):
        pass

    async def check(pool):
        await model_modes.switch_mode("claude", acknowledge=True)
        await model_modes.update_mode("claude", strict=True)
        settings = await load_agent_settings(
            AgentType.WORKER, profile_id=model_modes.CLAUDE["explorer"], static=True)
        settings = replace(settings, profile_source=Layer(profile_source))
        work = tmp_path / "work"
        work.mkdir()
        monkeypatch.setattr(
            "looper.agents.tiers.worker.Launch", lambda *args, **kwargs: (_ for _ in ()).throw(Continued("continued")))
        pool_agent = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        envelope = MessageEnvelope.create(
            source=planner_address("task-mode"), target=worker_address("worker-mode"),
            message_type=MessageType.WORK_ITEM,
            payload={"task_id": "step-mode", "parent_task_id": "task-mode", "instruction": "Inspect the evidence.",
                     "context": {"work_dir": str(work)}})
        if refused_source is None:
            with pytest.raises(Continued):
                await pool_agent._prepare(envelope, agent_settings=settings)
            assert await pool.fetchval("SELECT count(*) FROM model_mode_refusals") == 0
            return
        result = await pool_agent._prepare(envelope, agent_settings=settings)
        assert result["status"] == "failed"
        assert result["refused"] == "outside_model_mode"
        assert model_modes.CLAUDE["worker"] in result["error"]
        saved = await pool.fetchrow("SELECT selection->>'source' AS source FROM model_mode_refusals")
        assert saved["source"] == refused_source
        assert await pool.fetchval("SELECT count(*) FROM llm_records") == 0

    run_db(check, monkeypatch)


def test_manager_accounting_runs_leave_mode_selection_empty(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from looper.agents.agent_settings import AgentType, Launch, load_agent_settings
    from looper.agents.session_profile import Effect
    from looper.agents.tiers.manager import MAIN_SESSION, ManagerAgent

    async def check(pool):
        await model_modes.switch_mode("claude", acknowledge=True)
        settings = await load_agent_settings(
            AgentType.MANAGER, profile_id=model_modes.CLAUDE["explorer"], static=True)
        launch = Launch(settings, role=AgentType.MANAGER, use_id="manager")
        session = SimpleNamespace(process=SimpleNamespace(launch=launch), session_id="session-mode")
        manager = SimpleNamespace(
            agent_id="manager", _log="manager", _process=SimpleNamespace(launch=launch),
            _load_agent_settings=AsyncMock(return_value=settings), _sessions={MAIN_SESSION: session})
        await ManagerAgent._record_new_session(
            manager, SimpleNamespace(payload={"text": "/new"}), {"channel": "web"}, "previous-session",
            model_modes.CLAUDE["explorer"])
        await ManagerAgent._record_profile_choice(
            manager, None, model_modes.CLAUDE["explorer"], Effect.STARTS, {"channel": "web"}, "command",
            "switched", "/profile explorer")
        rows = await pool.fetch(
            "SELECT metadata ? 'session_reset' AS new_session, metadata ? 'session_profile' AS profile_choice, "
            "mode_selection FROM llm_records ORDER BY id")
        assert [tuple(row) for row in rows] == [(True, False, None), (False, True, None)]

    run_db(check, monkeypatch)
