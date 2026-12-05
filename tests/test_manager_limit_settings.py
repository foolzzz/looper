"""The operator-only setting that caps how many Managers can be enabled at once.

No database: the system_settings table is replaced in memory. The unset row keeps the built-in limit of 8, the
value is an integer in a typed range, and only the operator can read or change it through v1.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, manager_limit_settings
from looper.agents.ops.clients import ClientOps
from looper.agents.ops.service import MANAGER_TOOLS
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401
from tests.test_operator_auth import TOKEN


@pytest.fixture
def settings(monkeypatch):
    stored = {}
    writes = []

    async def read(keys):
        return {key: stored[key] for key in keys if key in stored}

    async def write(values):
        writes.append(values)
        for key, value in values.items():
            if value is None:
                stored.pop(key, None)
            else:
                stored[key] = value

    monkeypatch.setattr(manager_limit_settings.system_settings, "get_settings", read)
    monkeypatch.setattr(manager_limit_settings.system_settings, "put_settings", write)
    manager_limit_settings.reset_alerts_for_tests()
    return stored, writes


def test_unset_row_is_the_built_in_limit_everywhere(settings):
    async def check():
        assert await manager_limit_settings.get_limit() == 8
        view = await manager_limit_settings.view()
        assert view == {"limit": 8, "source": "built-in", "built_in": 8}
        assert settings == ({}, [])
    asyncio.run(check())


def test_a_stored_value_is_read_and_null_restores_the_default(settings):
    async def check():
        assert await manager_limit_settings.update(5) == {"limit": 5, "source": "setting", "built_in": 8}
        assert settings[0] == {manager_limit_settings.KEY: "5"}
        assert await manager_limit_settings.get_limit() == 5
        assert await manager_limit_settings.update(None) == {"limit": 8, "source": "built-in", "built_in": 8}
        assert manager_limit_settings.KEY not in settings[0]
        assert len(settings[1]) == 2
    asyncio.run(check())


@pytest.mark.parametrize("value", [0, -1, 33, 100, True, False, "5", 5.0, [], {}])
def test_values_outside_the_typed_range_are_refused_without_writing(settings, value):
    async def check():
        with pytest.raises(ValueError, match="limit must be an integer from 1 to 32"):
            await manager_limit_settings.update(value)
        assert settings == ({}, [])
        assert await manager_limit_settings.get_limit() == 8
    asyncio.run(check())


def test_get_limit_reads_through_the_given_connection(settings, monkeypatch):
    calls = []

    async def read(keys, *, pool=None):
        calls.append((keys, pool))
        return {}

    monkeypatch.setattr(manager_limit_settings.system_settings, "get_settings", read)

    class Connection:
        def __init__(self, table_present):
            self.table_present = table_present
            self.guard_calls = 0

        async def fetchval(self, statement):
            assert statement == "SELECT to_regclass('system_settings') IS NOT NULL"
            self.guard_calls += 1
            return self.table_present

    async def check():
        connection = Connection(True)
        assert await manager_limit_settings.get_limit(connection) == 8
        assert calls == [([manager_limit_settings.KEY], connection)]
        assert connection.guard_calls == 1
        # Without a connection the read keeps the pool's own connection selection.
        assert await manager_limit_settings.get_limit() == 8
        assert calls[-1] == ([manager_limit_settings.KEY], None)
        # An unmigrated database answers the built-in default without touching system_settings.
        unmigrated = Connection(False)
        assert await manager_limit_settings.get_limit(unmigrated) == 8
        assert unmigrated.guard_calls == 1 and len(calls) == 2
    asyncio.run(check())


def test_a_corrupt_stored_row_falls_back_to_the_default(settings):
    async def check():
        settings[0][manager_limit_settings.KEY] = "garbage"
        assert await manager_limit_settings.get_limit() == 8
        settings[0][manager_limit_settings.KEY] = "0"
        assert await manager_limit_settings.get_limit() == 8
        settings[0][manager_limit_settings.KEY] = "33"
        assert await manager_limit_settings.get_limit() == 8
    asyncio.run(check())


@pytest.mark.parametrize("action", ["get", "update"])
@pytest.mark.usefixtures("clients")
def test_an_api_client_cannot_read_or_change_the_limit(tmp_path, monkeypatch, settings, action):
    operation = api_v1.find("POST", f"/api/v1/manager_limit_settings/{action}")
    assert operation is not None and operation.operator_only and operation.tool is None
    assert all(manager_limit_settings.KEY not in json.dumps(tool.schema) for tool in MANAGER_TOOLS)
    run = AsyncMock(side_effect=AssertionError("agent token reached the setting"))
    monkeypatch.setattr(api_v1.domain_for(operation), "run", run)

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            body = json.dumps({"limit": 4} if action == "update" else {})
            status, _, answer = await _send(server, f"POST {operation.path}", _bearer(CLIENT_TOKEN), body)
            assert status == 403 and answer["error"]["code"] == "forbidden"
            run.assert_not_awaited()
            assert settings[1] == []
    asyncio.run(check())


def test_operator_reads_and_updates_the_limit_through_v1(tmp_path, monkeypatch, settings):
    from looper.db import manager_actions

    monkeypatch.setattr(manager_actions, "record", AsyncMock(return_value=1))

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, _, answer = await _send(server, "POST /api/v1/manager_limit_settings/get",
                                            _bearer(TOKEN), json.dumps({}))
            assert status == 200 and answer["result"] == {"limit": 8, "source": "built-in", "built_in": 8}
            status, _, answer = await _send(server, "POST /api/v1/manager_limit_settings/update",
                                            _bearer(TOKEN), json.dumps({"limit": 4}))
            assert status == 200 and answer["result"] == {"limit": 4, "source": "setting", "built_in": 8}
            status, _, answer = await _send(server, "POST /api/v1/manager_limit_settings/update",
                                            _bearer(TOKEN), json.dumps({"limit": None}))
            assert status == 200 and answer["result"] == {"limit": 8, "source": "built-in", "built_in": 8}
    asyncio.run(check())


def test_update_declares_high_risk_confirmation(settings):
    operation = api_v1.find("POST", "/api/v1/manager_limit_settings/update")
    assert operation.risk == "high" and operation.confirms

    async def check():
        impact = await api_v1.domain_for(operation).impact(
            None, operation, {"limit": 4}, api_v1.OPERATOR, {})
        assert impact and "4" in impact
        assert settings == ({}, [])
    asyncio.run(check())
