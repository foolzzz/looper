"""The resident profile switch reports enabled bots without an operator id while it stays on.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import json

import pytest

from looper.agents import api_v1, session_routing
from looper.agents.v1_domains import operator_profile as profile_api
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@pytest.fixture(autouse=True)
def _off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    monkeypatch.setattr(session_routing, "_main_holds_profile", False)


async def _call(name: str, body: dict | None = None) -> dict:
    operation = api_v1.find("POST", "/api/v1/" + name.replace(".", "/"))
    result = await profile_api.run(None, operation, body or {}, api_v1.OPERATOR, {})
    api_v1.validate_arguments(operation.result, result)
    return result


def test_the_enabled_profile_settings_list_bots_without_an_operator_id(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool) -> None:
        await pool.execute(
            "INSERT INTO channel_configs (channel_id, channel_type, display_name, enabled, config) VALUES "
            "('channel-lark', 'lark', 'Example Lark', true, '{}'), "
            "('channel-telegram', 'telegram', 'Example Telegram', true, $1::jsonb), "
            "('channel-off', 'lark_bot', 'Disabled bot', false, '{}')",
            json.dumps({"operator_sender_id": "12345"}))

        off = await _call("profile_settings.get")
        assert off["enabled"] is False and "missing_operator_ids" not in off

        result = await _call("profile_settings.update", {"enabled": True})
        assert result["enabled"] is True
        assert result["missing_operator_ids"] == [
            {"channel_id": "channel-lark", "channel_type": "lark", "name": "Example Lark"}]
        # The read-back keeps the list for as long as the switch is on, so the dashboard notice survives a reload.
        view = await _call("profile_settings.get")
        assert view["missing_operator_ids"] == [
            {"channel_id": "channel-lark", "channel_type": "lark", "name": "Example Lark"}]

        await pool.execute(
            "UPDATE channel_configs SET config = $1::jsonb WHERE channel_id = 'channel-lark'",
            json.dumps({"operator_sender_id": "ou_example"}))
        assert (await _call("profile_settings.get"))["missing_operator_ids"] == []

        disabled = await _call("profile_settings.update", {"enabled": False})
        assert disabled["enabled"] is False and "missing_operator_ids" not in disabled
        assert "missing_operator_ids" not in await _call("profile_settings.get")

    run_db(test, monkeypatch, timeout=30)
