"""The cross-runtime fallback switch and the profile save notice, against a real database."""

import pytest

from looper.agents import fallback_policy, profile_registry
from looper.agents.v1_domains import cross_runtime_fallback as switch_api
from looper.agents.model_uses import list_uses
from looper.db import system_settings
from tests.db_support import DSN, run_with_models
from tests.test_api_v1_profiles_db import _api

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


async def _create(call, runtime_id, protocol, **fields):
    model = (await profile_registry.create_model({
        "provider_id": "prov-test", "name": fields["name"].lower().replace(" ", "-"), "protocol": protocol}))["model"]
    status, result = await call("profiles.create", {"runtime_id": runtime_id, "model_id": model["model_id"], **fields})
    assert status == 200, result
    return result["result"]


async def _runtimes(pool):
    await pool.execute("INSERT INTO agent_runtimes (id, name, type, executable, capabilities, builtin) "
                       "VALUES ('rt-pi-x', 'pi-x', 'pi', '/x/pi', ARRAY['run'], false)")


def test_the_switch_round_trips_and_a_null_restores_the_default(monkeypatch):
    async def run(pool):
        get, update = switch_api.OPERATIONS
        assert await switch_api.run(None, get, {}, None, {}) == {"mode": "allow"}  # no row
        assert await system_settings.get_settings([fallback_policy.KEY], pool=pool) == {}
        assert await switch_api.run(None, update, {"mode": "refuse"}, None, {}) == {"mode": "refuse"}
        assert await system_settings.get_settings([fallback_policy.KEY], pool=pool) == {fallback_policy.KEY: "refuse"}
        assert (await list_uses())["cross_runtime_fallback"] == "refuse"
        assert await switch_api.run(None, update, {"mode": None}, None, {}) == {"mode": "allow"}
        assert await system_settings.get_settings([fallback_policy.KEY], pool=pool) == {}
        with pytest.raises(Exception):
            await switch_api.run(None, update, {"mode": "deny"}, None, {})
    run_with_models(run, monkeypatch)


def test_a_save_notes_a_crossing_chain_only_while_the_switch_is_refuse(tmp_path, monkeypatch):
    async def run(pool):
        await _runtimes(pool)
        async with _api(tmp_path, pool) as call:
            target = (await _create(call, "rt-claude-code", "anthropic-messages", name="Target"))["profile"]
            created = await _create(call, "rt-pi-x", "openai-chat", name="Source",
                                    fallback_profile_id=target["profile_id"])
            assert "fallback_notices" not in created  # no row: allow, nothing to say
            source_id = created["profile"]["profile_id"]
            await system_settings.put_settings({fallback_policy.KEY: "refuse"}, pool=pool)
            status, answer = await call("profiles.update", {"profile_id": source_id, "fields": {"name": "Source 2"}})
            assert status == 200, answer
            (notice,) = answer["result"]["fallback_notices"]
            assert notice["kind"] == "cross_runtime_fallback"
            assert [step["runtime"] for step in notice["chain"]] == ["pi", "claude-code"]
            status, answer = await call("profiles.update", {"profile_id": source_id,
                                                            "fields": {"fallback_profile_id": None}})
            assert status == 200 and "fallback_notices" not in answer["result"]
    run_with_models(run, monkeypatch)
