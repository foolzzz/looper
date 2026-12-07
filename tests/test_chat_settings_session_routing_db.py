"""Settings → Chat turns session routing on and sets the resident cap (assistant layer RFC, section 5.3).

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from looper.agents import session_routing
from tests.db_support import DSN, run_db
from tests.test_api_v1_chat_session_controls_db import _api
from tests.test_chat_settings_ledger_db import _call

NOT_ISOLATED = {"group_turns_isolated": False, "group_isolation_reason": None}

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@pytest.fixture(autouse=True)
def _off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    monkeypatch.setattr(session_routing, "_main_holds_profile", False)
    monkeypatch.setattr(session_routing, "_max_resident", session_routing.DEFAULT_MAX_RESIDENT)


def test_turning_routing_on_stores_it_applies_it_and_lists_the_bots_without_an_operator_id(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        await pool.execute(
            "INSERT INTO channel_configs (channel_id, channel_type, display_name, enabled, config) VALUES "
            "('channel-lark', 'lark', 'Example Lark', true, '{}'), "
            "('channel-telegram', 'telegram', 'Example Telegram', true, $1::jsonb)",
            json.dumps({"operator_sender_id": "12345"}))
        async with _api(tmp_path, pool, None) as (call, _):
            status, answer = await call("session_routing.get")
            assert status == 200 and answer["result"] == {"session_routing_enabled": False, "max_resident": 2,
                                                          **NOT_ISOLATED}
            status, answer = await call("session_routing.update", {"session_routing_enabled": True, "max_resident": 3})
            assert status == 200
            result = answer["result"]
            status, answer = await call("session_routing.get")
            assert status == 200 and answer["result"] == {"session_routing_enabled": True, "max_resident": 3,
                                                          "group_turns_isolated": True,
                                                          "group_isolation_reason": "routing"}
        assert (result["session_routing_enabled"], result["max_resident"]) == (True, 3)
        assert result["missing_operator_ids"] == [
            {"channel_id": "channel-lark", "channel_type": "lark", "name": "Example Lark"}]
        assert session_routing.routes("manager") and session_routing.max_resident() == 3
        stored = dict(await pool.fetch("SELECT key, value FROM system_settings WHERE key = ANY($1)",
                                       [session_routing.ROUTING_KEY, session_routing.MAX_RESIDENT_KEY]))
        assert stored == {session_routing.ROUTING_KEY: "true", session_routing.MAX_RESIDENT_KEY: "3"}
        restored = await _call("session_routing.update", {"session_routing_enabled": None, "max_resident": None})
        assert (restored["session_routing_enabled"], restored["max_resident"]) == (False, 2)
        assert "missing_operator_ids" not in restored and not session_routing.routes("manager")
        assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key = ANY($1)",
                                   [session_routing.ROUTING_KEY, session_routing.MAX_RESIDENT_KEY]) == 0

    run_db(test, monkeypatch, timeout=30)


@pytest.mark.parametrize("value", [0, 17, 2.5, True, "2"])
def test_a_cap_outside_one_to_sixteen_is_refused_and_nothing_is_stored(value: Any,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        refused = await _call("session_routing.update", {"max_resident": value, "session_routing_enabled": True})
        assert refused.code.value == "invalid"
        assert not await pool.fetchval("SELECT count(*) FROM system_settings WHERE key = ANY($1)",
                                       [session_routing.MAX_RESIDENT_KEY, session_routing.ROUTING_KEY])

    run_db(test, monkeypatch, timeout=30)


@pytest.mark.parametrize("body", [{"session_routing_enabled": True}, {"max_resident": 4}])
def test_a_client_cannot_set_the_session_routing_settings(body: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
                                                         tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        async with _api(tmp_path, pool, None) as (call, _):
            status, answer = await call("session_routing.update", body, client=True)
            assert status == 403 and answer["error"]["code"] == "forbidden"
            assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key = ANY($1)",
                                       [session_routing.ROUTING_KEY, session_routing.MAX_RESIDENT_KEY,
                                        "chat.stop_enabled"]) == 0

    run_db(test, monkeypatch, timeout=30)


async def _codex_manager_profile(pool) -> str:
    """A registered codex Agent Profile (FULL-only runtime) selected for the default Manager's role layer."""
    from looper.agents import agent_settings
    from looper.agents.runtimes import adapter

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
    # Routing is still off here, so the setup save itself must not warn.
    view = await agent_settings.update_role("manager", {"profile_id": "profile-synthetic-codex"})
    assert "warnings" not in view
    return "profile-synthetic-codex"


def test_turning_routing_on_warns_when_the_manager_runtime_lacks_platform_tools(
        monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _codex_manager_profile(pool)
        result = await _call("session_routing.update", {"session_routing_enabled": True})
        assert result["session_routing_enabled"] is True  # the explicit value was stored, not refused
        assert result["warnings"] == [{
            "reason": "restricted_sessions_unsupported",
            "message": result["warnings"][0]["message"], "fixes": result["warnings"][0]["fixes"]}]
        assert result["warnings"][0]["fixes"] and all(result["warnings"][0]["fixes"])
        assert await pool.fetchval("SELECT value FROM system_settings WHERE key = $1",
                                   session_routing.ROUTING_KEY) == "true"
        # Turning it off succeeds without a warning even while a held flag could keep groups isolated.
        off = await _call("session_routing.update", {"session_routing_enabled": False})
        assert "warnings" not in off and off["session_routing_enabled"] is False

    run_db(test, monkeypatch, timeout=30)


def test_turning_routing_on_warns_not_when_the_runtime_declares_the_mode(
        monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        # A fresh installation's Manager runs the built-in claude-code profile, whose adapter declares the mode.
        result = await _call("session_routing.update", {"session_routing_enabled": True})
        assert result["session_routing_enabled"] is True and "warnings" not in result

    run_db(test, monkeypatch, timeout=30)
