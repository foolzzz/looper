"""Per-message steering has its own default-off, operator-only key; the global switch's contract is untouched."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, chat_settings, mid_turn_input
from looper.agents.action_levels import ActionLevel
from looper.agents.mid_turn_input import MidTurnMode
from looper.agents.ops.clients import ClientOps
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401
from tests.test_mid_turn_input_settings import settings  # noqa: F401
from tests.test_operator_auth import TOKEN


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    monkeypatch.setattr(chat_settings, "_mid_turn_on_demand", False, raising=False)


@pytest.mark.parametrize("enabled,on_demand,manager,expected", [
    (False, False, "manager", MidTurnMode.OFF),
    (False, True, "manager", MidTurnMode.ON_DEMAND),
    (True, False, "manager", MidTurnMode.ALL),
    (True, True, "manager", MidTurnMode.ALL),
    (False, False, "manager-other", MidTurnMode.OFF),
    (True, True, "manager-other", MidTurnMode.ALL),
    (False, True, "manager-other", MidTurnMode.ON_DEMAND),
    (False, False, "planner-task-1", MidTurnMode.OFF),
    (False, True, "planner-task-1", MidTurnMode.ON_DEMAND),
    (True, False, "task-manager-task-1", MidTurnMode.ALL),
    (True, True, "", MidTurnMode.OFF),
])
def test_mode_table(monkeypatch, enabled, on_demand, manager, expected):
    monkeypatch.setattr(chat_settings, "_mid_turn_input_enabled", enabled)
    monkeypatch.setattr(chat_settings, "_mid_turn_on_demand", on_demand)
    assert mid_turn_input.mode(manager) is expected
    assert mid_turn_input.enabled(manager) is (expected is not MidTurnMode.OFF)


def test_setting_defaults_off_loads_persists_and_resets(settings):
    stored, writes = settings

    async def check():
        await chat_settings.load()
        assert chat_settings.mid_turn_on_demand() is False
        assert await chat_settings.update_mid_turn_steer(True) == {"on_demand": True}
        assert stored[chat_settings.MID_TURN_ON_DEMAND_KEY] == "true"
        chat_settings.set_mid_turn_on_demand(False)
        await chat_settings.load()
        assert chat_settings.mid_turn_on_demand() is True
        assert chat_settings.mid_turn_input_enabled() is False  # the global switch is a separate key
        assert await chat_settings.update_mid_turn_steer(None) == {"on_demand": False}
        assert chat_settings.MID_TURN_ON_DEMAND_KEY not in stored
        stored[chat_settings.MID_TURN_ON_DEMAND_KEY] = "garbage"
        await chat_settings.load()
        assert chat_settings.mid_turn_on_demand() is False

    asyncio.run(check())


@pytest.mark.parametrize("value", ["true", 1, [], {}])
def test_invalid_value_changes_nothing(settings, value):
    async def check():
        with pytest.raises(ValueError, match="true, false or null"):
            await chat_settings.update_mid_turn_steer(value)
        assert settings == ({}, [])
    asyncio.run(check())


def test_failed_persistence_does_not_turn_it_on(monkeypatch, settings):
    monkeypatch.setattr(chat_settings.db_settings, "put_settings", AsyncMock(side_effect=OSError("unavailable")))

    async def check():
        with pytest.raises(OSError):
            await chat_settings.update_mid_turn_steer(True)
        assert chat_settings.mid_turn_on_demand() is False
    asyncio.run(check())


def test_chat_settings_view_does_not_gain_the_key(settings):
    async def check():
        await chat_settings.load()
        assert set(await chat_settings.settings_view()) == {"stop_enabled", "completion_turns", "completion_turns_is_default",
                                                            "research_order", "research_order_is_default",
                                                            "ledger_enabled", "ledger_enabled_is_default"}
        with pytest.raises(ValueError, match="unknown setting"):
            await chat_settings.update({"mid_turn_on_demand": True})
    asyncio.run(check())


@pytest.mark.parametrize("action", ["get", "update"])
@pytest.mark.usefixtures("clients")
def test_client_token_cannot_read_or_change_it(tmp_path, monkeypatch, settings, action):
    operation = api_v1.find("POST", f"/api/v1/mid_turn_steer/{action}")
    assert operation is not None and operation.operator_only and operation.tool is None
    assert operation.level is ActionLevel.INSIDE
    run = AsyncMock(side_effect=AssertionError("client reached operator setting"))
    monkeypatch.setattr(api_v1.domain_for(operation), "run", run)

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, _, answer = await _send(server, f"POST {operation.path}", _bearer(CLIENT_TOKEN),
                                            json.dumps({"on_demand": True} if action == "update" else {}))
            assert status == 403 and answer["error"]["code"] == "forbidden"
            run.assert_not_awaited()
            assert settings[1] == []
    asyncio.run(check())


def test_operator_can_read_enable_and_reset_through_v1(tmp_path, monkeypatch, settings):
    from looper.db import manager_actions

    monkeypatch.setattr(manager_actions, "record", AsyncMock(return_value=1))

    async def check():
        await chat_settings.load()
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            for action, body, expected in (("get", {}, False), ("update", {"on_demand": True}, True),
                                           ("get", {}, True), ("update", {"on_demand": None}, False)):
                status, _, answer = await _send(server, f"POST /api/v1/mid_turn_steer/{action}",
                                                _bearer(TOKEN), json.dumps(body))
                assert status == 200 and answer["result"] == {"on_demand": expected}, answer
    asyncio.run(check())


def test_update_is_high_risk_with_an_explicit_impact(settings):
    operation = api_v1.find("POST", "/api/v1/mid_turn_steer/update")
    assert operation.risk == "high" and operation.confirms

    async def check():
        impact = await api_v1.domain_for(operation).impact(
            None, operation, {"on_demand": True}, api_v1.OPERATOR, {})
        assert "manager.mid_turn_input.on_demand to true" in impact
        assert settings == ({}, [])
    asyncio.run(check())
