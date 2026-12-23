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
        assert [m["key"] for m in initial["modes"]] == ["claude", "deepseek", "deepseek-ark", "gemini"]
        assert all(m["builtin"] for m in initial["modes"])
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


@pytest.mark.parametrize("name", ["", "a" * 241, "bad\nname", "-flag", "Claude", "DeepSeek", "Gemini"])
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
        # Processor uses now support independent per-use pins, so differing processor profiles are valid.
        assert reasons["processor.subscription"] == []
    run_db(check, monkeypatch)


def test_custom_mode_allows_distinct_processor_profiles_and_switches_cleanly(monkeypatch):
    async def check(pool):
        assignments = dict(model_modes.CLAUDE)
        assignments["processor.subscription"] = model_modes.CLAUDE["explorer"]
        assignments["processor.extraction"] = model_modes.CLAUDE["leads_check"]
        saved = await model_modes.create_mode("Split processor", assignments)
        assert saved["usable"]
        applied = await model_modes.switch_mode(saved["key"], acknowledge=True)
        assert applied["status"] == "applied"
        assert applied["mode"]["current"] and applied["mode"]["deviations"] == []
        by_id = {row["id"]: row for row in (await list_uses())["uses"]}
        assert by_id["processor.subscription"]["profile"]["profile_id"] == model_modes.CLAUDE["explorer"]
        assert by_id["processor.extraction"]["profile"]["profile_id"] == model_modes.CLAUDE["leads_check"]
        assert by_id["processor.intent_recognition"]["profile"]["profile_id"] == model_modes.CLAUDE["processor.intent_recognition"]
        # Switching back to claude mode clears the per-use processor pins cleanly.
        back = await model_modes.switch_mode("claude", acknowledge=True)
        assert back["status"] == "applied" and back["mode"]["deviations"] == []
        assert await pool.fetchval("SELECT count(*) FROM model_use_profile_overrides") == 0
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


def test_builtin_deepseek_switches_with_a_complete_runner_binding(monkeypatch):
    from looper.agents.agent_settings import AgentType, load_agent_settings
    from looper.agents.mode_selection import ChoiceSource, run_selection
    from looper.agents.runtimes import ADAPTERS, dsh, pricing
    from looper.agents.runtimes.dsh_runner import DshRunnerRuntime

    runner = DshRunnerRuntime(None, dsh=None)

    async def check(pool):
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) "
            "VALUES ('rt-dsh', 'DSH', 'dsh', 'native', $1)",
            [item.value for item in runner.capabilities])
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type) "
            "VALUES ('provider-mode-dsh', 'Mode fixture', 'api_key', 'deepseek')")
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('provider-mode-dsh', 'anthropic-messages', 'https://api.deepseek.com/anthropic')")
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name, background_model) "
            "VALUES ('model-fixture-deepseek-flash', 'provider-mode-dsh', 'anthropic-messages', "
            "'deepseek-flash[1m]', 'deepseek-flash')")
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id, effort) "
            "VALUES ('agent-fixture-deepseek-flash', 'dsh/deepseek-flash', 'rt-dsh', "
            "'model-fixture-deepseek-flash', 'high')")

        async def reasons(use):
            mode = await model_modes.get_mode("deepseek")
            return next(item["reasons"] for item in mode["items"] if item["use_id"] == use)

        monkeypatch.setitem(ADAPTERS, "dsh", dsh.DshRuntime())
        assert "not_claude_code" in await reasons("task_manager")
        monkeypatch.setitem(ADAPTERS, "dsh", runner)
        assert "api_key_missing" in await reasons("worker")
        await pool.execute("INSERT INTO llm_provider_secrets VALUES ('provider-mode-dsh', 'synthetic-test-value')")
        # Effective pricing via BUILTIN_PRICES passes even with NULL raw columns; clearing BUILTIN_PRICES surfaces prices_incomplete.
        with monkeypatch.context() as empty_prices:
            empty_prices.setattr(pricing, "BUILTIN_PRICES", {})
            assert "prices_incomplete" in await reasons("manager")
        assert await reasons("explorer") == []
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
        assert marker["assigned_profile_id"] == "agent-fixture-deepseek-flash"
        assert marker["runtime_differs"] and marker["provider_differs"]
        assert (await model_modes.switch_mode("claude", acknowledge=True))["mode"]["current"]
    run_db(check, monkeypatch)


def test_deepseek_mode_auto_materializes_profile_on_switch(monkeypatch):
    from looper.agents.runtimes import ADAPTERS
    from looper.agents.runtimes.dsh_runner import DshRunnerRuntime
    from tests.subscription_support import source

    runner = DshRunnerRuntime(None, dsh=None)

    async def check(pool):
        monkeypatch.setitem(ADAPTERS, "dsh", runner)
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) "
            "VALUES ('rt-dsh', 'DSH', 'dsh', 'native', $1)",
            [item.value for item in runner.capabilities])
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type) "
            "VALUES ('provider-ds-auto', 'DeepSeek', 'api_key', 'deepseek')")
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('provider-ds-auto', 'anthropic-messages', 'https://api.deepseek.com/anthropic')")
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name, background_model) "
            "VALUES ('model-ds-auto', 'provider-ds-auto', 'anthropic-messages', 'deepseek-flash[1m]', 'deepseek-flash')")
        await pool.execute("INSERT INTO llm_provider_secrets VALUES ('provider-ds-auto', 'synthetic-test-value')")

        # Ready to materialize without any pre-existing dsh/deepseek-flash profile row.
        preview = await model_modes.get_mode("deepseek")
        assert preview["usable"] is True
        assert await pool.fetchval("SELECT count(*) FROM agent_profiles WHERE name = 'dsh/deepseek-flash'") == 0

        # Needs acknowledgement must NOT materialize the profile prematurely.
        await pool.execute("INSERT INTO projects(id,name) VALUES ('project-ds','DS fixture')")
        await source(pool, "ds-source")
        await pool.execute(
            "INSERT INTO schedules(id,project_id,name,cron,timezone,requirement,kind) "
            "VALUES ('ds-schedule','project-ds','DS fixture','0 9 * * *','UTC','Extract','subscription')")
        await pool.execute(
            "INSERT INTO subscriptions(schedule_id,source_id,chat_kinds,sender_kinds,max_age_minutes,"
            "max_events,text_max_chars,output_kind,target_confirmed_at,target_confirmed_version) "
            "VALUES ('ds-schedule','ds-source','{p2p}','{user}',180,500,200,'push',now(),'fixture')")
        ack = await model_modes.switch_mode("deepseek")
        assert ack["status"] == "needs_acknowledgement"
        assert ack["affected_subscriptions"] == 1
        assert await pool.fetchval("SELECT count(*) FROM agent_profiles WHERE name = 'dsh/deepseek-flash'") == 0

        # Acknowledged switch atomically creates dsh/deepseek-flash and writes all role layers.
        applied = await model_modes.switch_mode("deepseek", acknowledge=True)
        assert applied["status"] == "applied"
        assert applied["mode"]["usable"] is True
        assert applied["mode"]["current"] is True
        created_id = await pool.fetchval("SELECT id FROM agent_profiles WHERE name = 'dsh/deepseek-flash'")
        assert created_id is not None
        assert all(item["profile_id"] == created_id for item in applied["mode"]["items"] if not item["follows"])
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='explorer'") == created_id
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='task_manager'") == created_id

        # Non-unique matching flash models cannot auto-materialize when no profile exists.
        await model_modes.switch_mode("claude", acknowledge=True)
        await pool.execute("DELETE FROM agent_profiles WHERE id = $1", created_id)
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name) "
            "VALUES ('model-ds-auto-2', 'provider-ds-auto', 'anthropic-messages', 'deepseek-flash')")
        ambiguous = await model_modes.get_mode("deepseek")
        assert ambiguous["usable"] is False
    run_db(check, monkeypatch)


def test_deepseek_mode_switch_handles_concurrent_profile_creation_races(monkeypatch):
    """switch_mode re-checks under lock_model and handles UniqueViolationError on insert_profile."""
    import asyncpg
    from looper.agents.ops import ErrorCode
    from looper.agents.runtimes import ADAPTERS
    from looper.agents.runtimes.dsh_runner import DshRunnerRuntime
    from looper.db import profile_registry as db_profiles

    runner = DshRunnerRuntime(None, dsh=None)

    async def check(pool):
        monkeypatch.setitem(ADAPTERS, "dsh", runner)
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) "
            "VALUES ('rt-dsh', 'DSH', 'dsh', 'native', $1)",
            [item.value for item in runner.capabilities])
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type) "
            "VALUES ('provider-ds-race', 'DeepSeek', 'api_key', 'deepseek')")
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('provider-ds-race', 'anthropic-messages', 'https://api.deepseek.com/anthropic')")
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name, background_model) "
            "VALUES ('model-ds-race', 'provider-ds-race', 'anthropic-messages', 'deepseek-flash[1m]', 'deepseek-flash')")
        await pool.execute("INSERT INTO llm_provider_secrets VALUES ('provider-ds-race', 'synthetic-test-value')")

        # Race 1: another writer creates dsh/deepseek-flash right as lock_model executes.
        real_lock_model = db_profiles.lock_model
        insert_calls = [0]
        real_insert_profile = db_profiles.insert_profile

        async def counting_insert(*args, **kwargs):
            insert_calls[0] += 1
            return await real_insert_profile(*args, **kwargs)

        race1_done = [False]

        async def lock_model_with_concurrent_create(conn, model_id):
            if not race1_done[0]:
                race1_done[0] = True
                # Insert on a separate pool connection to simulate a concurrent create_profile transaction.
                await pool.execute(
                    "INSERT INTO agent_profiles (id, name, runtime_id, model_id, effort, agent_teams, web_search) "
                    "VALUES ('agent-ds-race-1', 'dsh/deepseek-flash', 'rt-dsh', 'model-ds-race', NULL, false, true)")
            return await real_lock_model(conn, model_id)

        monkeypatch.setattr(db_profiles, "lock_model", lock_model_with_concurrent_create)
        monkeypatch.setattr(db_profiles, "insert_profile", counting_insert)
        applied1 = await model_modes.switch_mode("deepseek", acknowledge=True)
        assert applied1["status"] == "applied"
        assert insert_calls[0] == 0  # re-check under lock avoided duplicate insert
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='worker'") == "agent-ds-race-1"

        # Race 2: concurrent insert lands right before insert_profile executes, triggering UniqueViolationError.
        monkeypatch.setattr(db_profiles, "lock_model", real_lock_model)
        await model_modes.switch_mode("claude", acknowledge=True)
        await pool.execute("DELETE FROM agent_profiles WHERE id = 'agent-ds-race-1'")

        race2_done = [False]

        async def insert_profile_with_unique_race(fields, *, pool=None):
            if not race2_done[0]:
                race2_done[0] = True
                # Insert the competing winner on the same connection right before real_insert_profile's savepoint
                # (a separate connection would block on lock_model's FOR UPDATE row lock).
                await pool.execute(
                    "INSERT INTO agent_profiles (id, name, runtime_id, model_id, effort, agent_teams, web_search) "
                    "VALUES ('agent-ds-race-2', 'dsh/deepseek-flash', 'rt-dsh', 'model-ds-race', NULL, false, true)")
            return await real_insert_profile(fields, pool=pool)

        monkeypatch.setattr(db_profiles, "insert_profile", insert_profile_with_unique_race)
        applied2 = await model_modes.switch_mode("deepseek", acknowledge=True)
        assert applied2["status"] == "applied"
        assert applied2["mode"]["current"] is True
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='worker'") == "agent-ds-race-2"

        # Race 3: UniqueViolationError where the winner is deleted before re-read -> CONFLICT, no NULL role layers.
        monkeypatch.setattr(db_profiles, "insert_profile", real_insert_profile)
        await model_modes.switch_mode("claude", acknowledge=True)
        await pool.execute("DELETE FROM agent_profiles WHERE id = 'agent-ds-race-2'")
        before_worker = await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='worker'")
        assert before_worker is not None

        async def insert_profile_unique_then_vanished(fields, *, pool=None):
            raise asyncpg.UniqueViolationError("duplicate key value violates unique constraint")

        monkeypatch.setattr(db_profiles, "insert_profile", insert_profile_unique_then_vanished)
        with pytest.raises(OpError) as exc_vanished:
            await model_modes.switch_mode("deepseek", acknowledge=True)
        assert exc_vanished.value.code is ErrorCode.CONFLICT
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='worker'") == before_worker
        assert await pool.fetchval("SELECT active_key FROM model_mode_state") == "claude"

        # Race 4: candidate model replaced before lock_model -> CONFLICT, no NULL role layers.
        monkeypatch.setattr(db_profiles, "insert_profile", real_insert_profile)
        race4_done = [False]

        async def lock_model_with_candidate_swap(conn, model_id):
            if not race4_done[0]:
                race4_done[0] = True
                # Swap the flash model out for another valid flash model on a separate connection before lock_model.
                await pool.execute("DELETE FROM llm_models WHERE id = 'model-ds-race'")
                await pool.execute(
                    "INSERT INTO llm_models (id, provider_id, protocol, name, background_model) "
                    "VALUES ('model-ds-race-new', 'provider-ds-race', 'anthropic-messages', "
                    "'deepseek-flash[1m]', 'deepseek-flash')")
            return await real_lock_model(conn, model_id)

        monkeypatch.setattr(db_profiles, "lock_model", lock_model_with_candidate_swap)
        with pytest.raises(OpError) as exc_swapped:
            await model_modes.switch_mode("deepseek", acknowledge=True)
        assert exc_swapped.value.code is ErrorCode.CONFLICT
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='worker'") == before_worker
        assert await pool.fetchval("SELECT active_key FROM model_mode_state") == "claude"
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


def test_exact_use_id_attribution_for_derived_and_legacy_task_manager_launches(monkeypatch):
    from looper.agents.agent_settings import Access, AgentType, Launch, load_agent_settings
    from looper.agents.mode_selection import ChoiceSource, record_launch, selection_for_record

    async def check(pool):
        await model_modes.switch_mode("claude", acknowledge=True)
        alt_sonnet = model_modes.CLAUDE["explorer"]
        alt_opus = model_modes.CLAUDE["worker"]

        cases = [
            (AgentType.WORKER, "consult", Access.CONSULT, alt_sonnet, model_modes.CLAUDE["worker"]),
            (AgentType.REVIEWER, "consult", Access.CONSULT, alt_sonnet, model_modes.CLAUDE["reviewer"]),
            (AgentType.PLANNER, "gate", Access.FULL, alt_sonnet, model_modes.CLAUDE["planner"]),
            (AgentType.MANAGER, "manager.background", Access.FULL, alt_sonnet, model_modes.CLAUDE["manager"]),
            (AgentType.PROCESSOR, "processor.extraction", Access.FULL, alt_sonnet, model_modes.CLAUDE["processor.extraction"]),
            (AgentType.PROCESSOR, "processor.intent_recognition", Access.FULL, alt_sonnet,
             model_modes.CLAUDE["processor.intent_recognition"]),
            (AgentType.PROCESSOR, "processor.leads_backfill", Access.FULL, alt_sonnet,
             model_modes.CLAUDE["processor.leads_backfill"]),
            (AgentType.TASK_MANAGER, "task_manager", Access.FULL, alt_opus, model_modes.CLAUDE["task_manager"]),
        ]
        for role, use_id, access, chosen_id, expected_assigned in cases:
            settings = await load_agent_settings(
                role, profile_id=chosen_id, static=True)
            launch = Launch(settings, role=role, access=access, use_id=use_id)
            with record_launch(launch, ChoiceSource.OPERATOR):
                marked = await selection_for_record(pool)
            assert marked is not None, use_id
            assert marked["use_id"] == use_id
            assert marked["assigned_profile_id"] == expected_assigned
            assert marked["chosen_profile_id"] == chosen_id

        # manager.handoff is exempt from outside-mode attribution.
        handoff_settings = await load_agent_settings(AgentType.MANAGER, profile_id=alt_sonnet, static=True)
        handoff_launch = Launch(handoff_settings, role=AgentType.MANAGER, use_id="manager.handoff")
        with record_launch(handoff_launch, ChoiceSource.OPERATOR):
            assert await selection_for_record(pool) is None

    run_db(check, monkeypatch)


def test_strict_mode_refuses_spawned_processor_and_task_manager_agent_choices(monkeypatch, tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from looper.agents import processor, spawn
    from looper.agents.agent_settings import AgentType, load_agent_settings
    from looper.agents.mode_selection import ChoiceSource
    from looper.agents.system_prompt import SystemPrompt
    from looper.agents.tiers.task_manager import RefuseReason, Refused, TaskManagerAgent

    async def check(pool):
        await model_modes.switch_mode("claude", acknowledge=True)
        await model_modes.update_mode("claude", strict=True)

        # 1. Spawned/platform role (advisor) refuses agent-chosen outside-mode profile.
        alt = model_modes.CLAUDE["explorer"]
        advisor_settings = replace(
            await load_agent_settings(AgentType.ADVISOR, profile_id=alt, static=True),
            profile_chosen_by="role",
        )
        child = spawn.ChildRun(
            kind=spawn.SpawnKind.ADVISOR, run_id="adv-strict",
            system_prompt=SystemPrompt(text="prompt", layers={}),
            prompt="hello", timeout_s=10, max_turns=1, role=AgentType.ADVISOR, use_id="advisor",
        )
        result = await spawn.run_child(
            child, parent=spawn.SpawnParent("task-strict-adv", None, None),
            settings=advisor_settings, cap_usd=1.0, runtime_root=tmp_path,
        )
        assert result.failure is spawn.ChildFailure.UNAVAILABLE
        assert model_modes.CLAUDE["advisor"] in (result.detail or "")

        # 2. Processor extraction refuses agent-chosen outside-mode profile with exact use_id.
        proc_settings = replace(
            await load_agent_settings(AgentType.PROCESSOR, profile_id=alt, static=True),
            profile_chosen_by="role",
        )
        monkeypatch.setattr(processor, "load_agent_settings", AsyncMock(return_value=proc_settings))
        proc_result = await processor.run(
            owner="ext-strict", instructions="extract", input_text="msg", input_ref={},
            quiet_word="QUIET", runtime_root=tmp_path, budget_usd=1.0, timeout_s=10,
            use_id="processor.extraction",
        )
        assert proc_result.failure is processor.ProcessorFailure.REFUSED
        assert model_modes.CLAUDE["processor.extraction"] in (proc_result.detail or "")

        # 3. TaskManager refuses agent-chosen outside-mode profile, while operator choice proceeds past strict check.
        await pool.execute("INSERT INTO projects(id,name) VALUES ('proj-tm-strict','TM Strict')")
        await pool.execute(
            "INSERT INTO tasks(id,project_id,requirement,work_dir,status) "
            "VALUES ('task-tm-strict','proj-tm-strict','Test','/tmp','ready')")
        tm_alt = model_modes.CLAUDE["worker"]
        tm_settings_role = replace(
            await load_agent_settings(AgentType.TASK_MANAGER, profile_id=tm_alt, static=True),
            profile_chosen_by="role",
        )
        monkeypatch.setattr("looper.agents.tiers.task_manager._off_reason", lambda: None)
        monkeypatch.setattr("looper.agents.tiers.task_manager.task_manager_settings.load_task_manager_settings",
                            AsyncMock(return_value=tm_settings_role))
        agent = TaskManagerAgent(
            SimpleNamespace(closing=False, runtime_root=tmp_path, ops=None, claude_bin="claude", clock=lambda: 0.0),
            "task-tm-strict",
        )
        agent.loaded = True
        with pytest.raises(Refused) as exc:
            await agent._prepare()
        assert exc.value.reason is RefuseReason.OUTSIDE_MODEL_MODE

        refusals = await pool.fetch(
            "SELECT selection->>'use_id' AS use_id, selection->>'source' AS source "
            "FROM model_mode_refusals ORDER BY id")
        assert [(r["use_id"], r["source"]) for r in refusals] == [
            ("advisor", "role"),
            ("processor.extraction", "role"),
            ("task_manager", "role"),
        ]
        assert await pool.fetchval("SELECT count(*) FROM llm_records") == 0

        # Direct operator override on task_manager is NOT refused by strict mode.
        tm_settings_op = await load_agent_settings(AgentType.TASK_MANAGER, profile_id=tm_alt, static=True)
        monkeypatch.setattr("looper.agents.tiers.task_manager.task_manager_settings.load_task_manager_settings",
                            AsyncMock(return_value=tm_settings_op))
        class PassedStrict(Exception):
            pass
        monkeypatch.setattr(agent, "_select_resident", AsyncMock(side_effect=PassedStrict))
        with pytest.raises(PassedStrict):
            await agent._prepare()
        assert await pool.fetchval("SELECT count(*) FROM model_mode_refusals") == 3

    run_db(check, monkeypatch)


def test_builtin_strict_toggle_and_active_custom_mode_reapply(monkeypatch):
    from tests.subscription_support import source

    async def check(pool):
        # Built-in modes allow strict toggle while keeping name & assignments immutable.
        for key in ("claude", "deepseek", "gemini"):
            toggled = await model_modes.update_mode(key, strict=True)
            assert toggled["strict"] is True
            untoggled = await model_modes.update_mode(key, strict=False)
            assert untoggled["strict"] is False
            with pytest.raises(OpError) as err:
                await model_modes.update_mode(key, name="Renamed", strict=True)
            assert err.value.details["reason"] == "builtin_readonly"

        # Active custom mode edit validates, checks subscription acknowledgement, and re-applies role layers atomically.
        custom = await model_modes.copy_mode("claude", "Active Custom")
        key = custom["key"]
        assert (await model_modes.switch_mode(key, acknowledge=True))["status"] == "applied"

        # Incompatible edit on active custom mode is refused without mutating mode or layers.
        bad = {**model_modes.CLAUDE, "worker": model_modes.CLAUDE["explorer"]}
        with pytest.raises(OpError) as bad_err:
            await model_modes.update_mode(key, assignments=bad, acknowledge=True)
        assert bad_err.value.details["reason"] == "mode_unusable"
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='worker'") == model_modes.CLAUDE["worker"]

        # Compatible edit touching processor triggers subscription invalidation acknowledgement first.
        await pool.execute("INSERT INTO projects(id,name) VALUES ('proj-upd','Upd fixture')")
        await source(pool, "upd-source")
        await pool.execute(
            "INSERT INTO schedules(id,project_id,name,cron,timezone,requirement,kind) "
            "VALUES ('upd-sched','proj-upd','Upd fixture','0 9 * * *','UTC','Extract','subscription')")
        await pool.execute(
            "INSERT INTO subscriptions(schedule_id,source_id,chat_kinds,sender_kinds,max_age_minutes,"
            "max_events,text_max_chars,output_kind,target_confirmed_at,target_confirmed_version) "
            "VALUES ('upd-sched','upd-source','{p2p}','{user}',180,500,200,'push',now(),'fixture')")
        sonnet = model_modes.CLAUDE["explorer"]
        updated_assignments = {
            use_id: sonnet if use_id.startswith("processor.") or use_id in ("worker", "reviewer") else val
            for use_id, val in model_modes.CLAUDE.items()
        }
        needs_ack = await model_modes.update_mode(key, assignments=updated_assignments)
        assert needs_ack["status"] == "needs_acknowledgement"
        assert needs_ack["affected_subscriptions"] == 1
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='worker'") == model_modes.CLAUDE["worker"]

        applied = await model_modes.update_mode(key, assignments=updated_assignments, acknowledge=True)
        assert applied["key"] == key
        assert applied["current"] is True
        assert applied["deviations"] == []
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='worker'") == sonnet
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='reviewer'") == sonnet
        assert await pool.fetchval(
            "SELECT profile_id FROM agent_setting_layers WHERE scope='role' AND role='processor'") == sonnet

    run_db(check, monkeypatch)


def test_builtin_gemini_mode_auto_materializes_refreshes_capabilities_and_round_trips(monkeypatch):
    import json

    from looper.agents import chat_settings, config_transfer
    from looper.agents.agent_settings import AgentType, load_agent_settings
    from looper.agents.mode_selection import ChoiceSource, check_choice, run_selection
    from looper.agents.model_uses import REGISTRY
    from looper.agents.runtimes import ADAPTERS
    from looper.agents.runtimes.dsh_runner import DshRunnerRuntime
    from tests.subscription_support import source

    runner = DshRunnerRuntime(None, dsh=None)
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")

    async def check(pool):
        # Settle canonical key set invariants across all three built-in modes.
        assert set(model_modes.GEMINI) == set(model_modes.CLAUDE) == set(model_modes.DEEPSEEK) == set(model_modes.SETTABLE)
        assert model_modes.GEMINI["worker"] == model_modes.GEMINI["reviewer"] == "agy/gemini-4-neon-high"
        assert model_modes.GEMINI["manager"] == "agy/gemini-4-neon-high"
        assert model_modes.GEMINI["explorer"] == "agy/gemini-4-carbon-high"
        assert model_modes.GEMINI["task_manager"] == "agy/gemini-4-carbon-high"
        assert model_modes.GEMINI["chat_router"] == "agy/gemini-4-hydrogen-medium"
        assert model_modes.GEMINI["processor.subscription"] == "agy/gemini-4-hydrogen-medium"

        # Without rt-agy, gemini mode is listed as built-in but unusable.
        without_rt = await model_modes.get_mode("gemini")
        assert without_rt["builtin"] is True and without_rt["usable"] is False

        # Insert rt-agy with STALE pre-upgrade capabilities (missing no_tools) and 0 agy models/profiles.
        # prov-agy-login is already seeded enabled by seeds.sql.
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, executable, capabilities, builtin) "
            "VALUES ('rt-agy', 'Agy', 'agy', 'native', '/usr/local/bin/agy', ARRAY['run', 'mcp', 'add_dirs'], true)"
        )
        assert await pool.fetchval("SELECT count(*) FROM llm_models WHERE provider_id = 'prov-agy-login'") == 0
        assert await pool.fetchval("SELECT count(*) FROM agent_profiles WHERE runtime_id = 'rt-agy'") == 0

        # Preview reports usable: True with zero reasons across ALL 22 REGISTRY uses without mutating the DB.
        preview = await model_modes.get_mode("gemini")
        assert preview["usable"] is True
        assert len(preview["items"]) == len(REGISTRY)
        assert all(item["reasons"] == [] for item in preview["items"])
        assert await pool.fetchval("SELECT count(*) FROM llm_models WHERE provider_id = 'prov-agy-login'") == 0
        assert await pool.fetchval("SELECT count(*) FROM agent_profiles WHERE runtime_id = 'rt-agy'") == 0

        # Disabled prov-agy-login makes gemini unusable.
        await pool.execute("UPDATE llm_providers SET enabled = false WHERE id = 'prov-agy-login'")
        assert (await model_modes.get_mode("gemini"))["usable"] is False
        await pool.execute("UPDATE llm_providers SET enabled = true WHERE id = 'prov-agy-login'")

        # task_manager_direct_sandbox == required flags task_manager cleanly.
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "required")
        req_view = await model_modes.get_mode("gemini")
        assert req_view["usable"] is False
        tm_item = next(item for item in req_view["items"] if item["use_id"] == "task_manager")
        assert "sandbox_required_runtime_unsupported" in tm_item["reasons"]
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")

        # Needs acknowledgement must NOT materialize models/profiles or refresh rt-agy prematurely.
        await pool.execute("INSERT INTO projects(id, name) VALUES ('project-gem', 'Gemini fixture')")
        await source(pool, "gem-source")
        await pool.execute(
            "INSERT INTO schedules(id, project_id, name, cron, timezone, requirement, kind) "
            "VALUES ('gem-sched', 'project-gem', 'Gemini fixture', '0 9 * * *', 'UTC', 'Extract', 'subscription')"
        )
        await pool.execute(
            "INSERT INTO subscriptions(schedule_id, source_id, chat_kinds, sender_kinds, max_age_minutes, "
            "max_events, text_max_chars, output_kind, target_confirmed_at, target_confirmed_version) "
            "VALUES ('gem-sched', 'gem-source', '{p2p}', '{user}', 180, 500, 200, 'push', now(), 'fixture')"
        )
        ack = await model_modes.switch_mode("gemini")
        assert ack["status"] == "needs_acknowledgement"
        assert ack["affected_subscriptions"] == 1
        assert await pool.fetchval("SELECT count(*) FROM llm_models WHERE provider_id = 'prov-agy-login'") == 0
        assert await pool.fetchval("SELECT count(*) FROM agent_profiles WHERE runtime_id = 'rt-agy'") == 0
        assert set(await pool.fetchval("SELECT capabilities FROM agent_runtimes WHERE id = 'rt-agy'")) == {
            "run", "mcp", "add_dirs",
        }

        # Acknowledged switch atomically refreshes rt-agy, inserts 3 models with 0.0 4-field prices,
        # inserts 3 profiles, and switches every explicit REGISTRY use point.
        applied = await model_modes.switch_mode("gemini", acknowledge=True)
        assert applied["status"] == "applied"
        assert applied["mode"]["usable"] is True
        assert applied["mode"]["current"] is True
        assert applied["mode"]["deviations"] == []
        assert any(w["reason"] == "task_manager_runtime_without_sandbox" for w in applied["warnings"])

        refreshed_caps = set(await pool.fetchval("SELECT capabilities FROM agent_runtimes WHERE id = 'rt-agy'"))
        assert refreshed_caps == {c.value for c in ADAPTERS["agy"].capabilities}

        model_rows = await pool.fetch(
            "SELECT name, protocol, input_usd_per_mtok, output_usd_per_mtok, "
            "cache_read_usd_per_mtok, cache_write_usd_per_mtok "
            "FROM llm_models WHERE provider_id = 'prov-agy-login' ORDER BY name"
        )
        assert {r["name"] for r in model_rows} == {
            "gemini-4-neon-high", "gemini-4-carbon-high", "gemini-4-hydrogen-medium",
        }
        for row in model_rows:
            assert row["protocol"] == "openai-responses"
            assert (
                row["input_usd_per_mtok"],
                row["output_usd_per_mtok"],
                row["cache_read_usd_per_mtok"],
                row["cache_write_usd_per_mtok"],
            ) == (0.0, 0.0, 0.0, 0.0)

        profile_ids = {
            row["name"]: row["id"]
            for row in await pool.fetch("SELECT id, name FROM agent_profiles WHERE runtime_id = 'rt-agy'")
        }
        assert set(profile_ids) == {
            "agy/gemini-4-neon-high", "agy/gemini-4-carbon-high", "agy/gemini-4-hydrogen-medium",
        }

        # Every use in model_uses.list has zero problems and resolves to its expected tier profile.
        uses_view = await list_uses()
        by_id = {u["id"]: u for u in uses_view["uses"]}
        assert all(u["problem"] is None for u in uses_view["uses"])
        assert by_id["manager"]["profile"]["profile_id"] == profile_ids["agy/gemini-4-neon-high"]
        assert by_id["worker"]["profile"]["profile_id"] == profile_ids["agy/gemini-4-neon-high"]
        assert by_id["reviewer"]["profile"]["profile_id"] == profile_ids["agy/gemini-4-neon-high"]
        assert by_id["consult"]["profile"]["profile_id"] == profile_ids["agy/gemini-4-neon-high"]
        assert by_id["explorer"]["profile"]["profile_id"] == profile_ids["agy/gemini-4-carbon-high"]
        assert by_id["task_manager"]["profile"]["profile_id"] == profile_ids["agy/gemini-4-carbon-high"]
        assert by_id["chat_router"]["profile"]["profile_id"] == profile_ids["agy/gemini-4-hydrogen-medium"]
        assert by_id["processor.subscription"]["profile"]["profile_id"] == profile_ids["agy/gemini-4-hydrogen-medium"]

        # mode_selection tracks outside-mode choices and enforces strict mode while gemini is active.
        claude_worker = await load_agent_settings(AgentType.WORKER, profile_id=model_modes.CLAUDE["worker"], static=True)
        marker = await run_selection("worker", claude_worker.profile, ChoiceSource.OPERATOR)
        assert marker is not None
        assert marker["mode_id"] == "gemini"
        assert marker["assigned_profile_id"] == profile_ids["agy/gemini-4-neon-high"]
        assert marker["runtime_differs"] is True and marker["provider_differs"] is True

        await model_modes.update_mode("gemini", strict=True)
        with pytest.raises(OpError) as strict_err:
            await check_choice("worker", model_modes.CLAUDE["worker"], ChoiceSource.PLANNER, task_id=None)
        assert strict_err.value.details["reason"] == "outside_model_mode"
        assert strict_err.value.details["allowed_profile_ids"] == [profile_ids["agy/gemini-4-neon-high"]]
        await model_modes.update_mode("gemini", strict=False)

        # config_transfer export/import preserves active: "gemini".
        async with pool.acquire() as conn:
            exported = json.loads("".join([chunk async for chunk in config_transfer.export_chunks(
                conn, include_projects=False, include_secrets=True)]))
            assert exported["modes"]["active"] == "gemini"
            await conn.execute("DELETE FROM model_mode_state")
            await config_transfer.run_import(conn, {"format": exported["format"], "modes": exported["modes"]}, apply=True)
            assert await conn.fetchval("SELECT active_key FROM model_mode_state") == "gemini"

        # Round-trip claude -> gemini -> deepseek -> claude cleanly.
        monkeypatch.setitem(ADAPTERS, "dsh", runner)
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) "
            "VALUES ('rt-dsh', 'DSH', 'dsh', 'native', $1)",
            [item.value for item in runner.capabilities],
        )
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type) "
            "VALUES ('prov-ds-rt', 'DeepSeek', 'api_key', 'deepseek')"
        )
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
            "VALUES ('prov-ds-rt', 'anthropic-messages', 'https://api.deepseek.com/anthropic')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name, background_model) "
            "VALUES ('model-ds-rt', 'prov-ds-rt', 'anthropic-messages', 'deepseek-flash[1m]', 'deepseek-flash')"
        )
        await pool.execute("INSERT INTO llm_provider_secrets VALUES ('prov-ds-rt', 'synthetic-test-value')")

        ds_res = await model_modes.switch_mode("deepseek", acknowledge=True)
        assert ds_res["status"] == "applied" and ds_res["mode"]["current"] is True
        cl_res = await model_modes.switch_mode("claude", acknowledge=True)
        assert cl_res["status"] == "applied" and cl_res["mode"]["current"] is True
        # Existing model row with NULL prices gets backfilled to 0.0 on switch back to gemini.
        await pool.execute(
            "UPDATE llm_models SET input_usd_per_mtok = NULL, output_usd_per_mtok = NULL, "
            "cache_read_usd_per_mtok = NULL, cache_write_usd_per_mtok = NULL "
            "WHERE provider_id = 'prov-agy-login' AND name = 'gemini-4-neon-high'"
        )
        gem_again = await model_modes.switch_mode("gemini", acknowledge=True)
        assert gem_again["status"] == "applied" and gem_again["mode"]["usable"] is True
        backfilled = await pool.fetchrow(
            "SELECT input_usd_per_mtok, output_usd_per_mtok, cache_read_usd_per_mtok, cache_write_usd_per_mtok "
            "FROM llm_models WHERE provider_id = 'prov-agy-login' AND name = 'gemini-4-neon-high'"
        )
        assert tuple(backfilled) == (0.0, 0.0, 0.0, 0.0)

    run_db(check, monkeypatch)


def test_builtin_deepseek_ark_auto_materializes_prefers_ark_and_enforces_strict_mode(monkeypatch):
    from looper.agents import chat_settings
    from looper.agents.agent_settings import AgentType, load_agent_settings
    from looper.agents.mode_selection import ChoiceSource, check_choice, run_selection
    from looper.agents.runtimes import ADAPTERS
    from looper.agents.runtimes.dsh_acp import DshAcpRuntime

    acp = DshAcpRuntime()
    monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "not_required")

    async def check(pool):
        monkeypatch.setitem(ADAPTERS, "dsh", acp)
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) "
            "VALUES ('rt-dsh', 'DSH', 'dsh', 'native', $1)",
            [item.value for item in acp.capabilities],
        )
        # Seed two openai-chat providers (one generic gateway, one Ark with default DeepSeek preset env)
        # to verify Ark tie-breaking and that foreign CLAUDE_CODE_* preset env vars do not block DSH modes.
        await pool.execute(
            "INSERT INTO llm_providers (id, name, auth, vendor_type, env) VALUES "
            "('prov-generic-gw', 'Generic Gateway', 'api_key', 'custom', '[]'::jsonb), "
            "('prov-ark-plan', 'ark-agent-plan', 'api_key', 'deepseek', "
            "'[{\"key\":\"CLAUDE_CODE_AUTO_COMPACT_WINDOW\",\"value\":\"786432\"}]'::jsonb)"
        )
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) VALUES "
            "('prov-generic-gw', 'openai-chat', 'https://gw.example.invalid/v1'), "
            "('prov-ark-plan', 'openai-chat', 'http://127.0.0.1:18322/v1')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, protocol, name, context_window) VALUES "
            "('model-generic-flash', 'prov-generic-gw', 'openai-chat', 'deepseek-v4.1-flash', 1048576), "
            "('model-ark-flash', 'prov-ark-plan', 'openai-chat', 'deepseek-v4.1-flash-1214', 1048576)"
        )
        await pool.execute(
            "INSERT INTO llm_provider_secrets VALUES "
            "('prov-generic-gw', 'synthetic-key-1'), ('prov-ark-plan', 'synthetic-key-2')"
        )

        # Preview resolves the unique Ark candidate cleanly without creating any profile yet.
        preview = await model_modes.get_mode("deepseek-ark")
        assert preview["builtin"] is True
        assert preview["usable"] is True
        assert all(item["reasons"] == [] for item in preview["items"])
        assert await pool.fetchval("SELECT count(*) FROM agent_profiles WHERE name = 'dsh/deepseek-ark'") == 0

        # Switching atomically materializes dsh/deepseek-ark bound to model-ark-flash.
        applied = await model_modes.switch_mode("deepseek-ark", acknowledge=True)
        assert applied["status"] == "applied"
        assert applied["mode"]["current"] is True
        assert applied["mode"]["usable"] is True
        created = await pool.fetchrow("SELECT id, model_id FROM agent_profiles WHERE name = 'dsh/deepseek-ark'")
        assert created is not None and created["model_id"] == "model-ark-flash"

        # mode_selection tracks outside-mode choices and enforces strict mode for deepseek-ark.
        claude_worker = await load_agent_settings(AgentType.WORKER, profile_id=model_modes.CLAUDE["worker"], static=True)
        marker = await run_selection("worker", claude_worker.profile, ChoiceSource.OPERATOR)
        assert marker is not None
        assert marker["mode_id"] == "deepseek-ark"
        assert marker["assigned_profile_id"] == created["id"]

        await model_modes.update_mode("deepseek-ark", strict=True)
        with pytest.raises(OpError) as strict_err:
            await check_choice("worker", model_modes.CLAUDE["worker"], ChoiceSource.PLANNER, task_id=None)
        assert strict_err.value.details["reason"] == "outside_model_mode"
        assert strict_err.value.details["allowed_profile_ids"] == [created["id"]]
        await model_modes.update_mode("deepseek-ark", strict=False)

    run_db(check, monkeypatch)
