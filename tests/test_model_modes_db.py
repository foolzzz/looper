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
        assert (await model_modes.update_mode(key, name="My other Claude"))["key"] == key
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
