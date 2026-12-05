"""The host admission operations refuse a client (agent) principal and never reach their handler."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1
from looper.agents.ops.clients import ClientOps
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401

_BODIES = {"get": {}, "update": {"mode": "enforce"}, "release": {"owner": "w-1"}}


@pytest.mark.parametrize("action", ["get", "update", "release"])
@pytest.mark.usefixtures("clients")
def test_client_principal_cannot_read_or_change_host_admission(tmp_path, monkeypatch, action):
    operation = api_v1.find("POST", f"/api/v1/host_admission/{action}")
    assert operation is not None and operation.operator_only and operation.tool is None
    run = AsyncMock(side_effect=AssertionError("a client token reached host admission"))
    monkeypatch.setattr(api_v1.domain_for(operation), "run", run)

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, _, answer = await _send(server, f"POST {operation.path}", _bearer(CLIENT_TOKEN),
                                            json.dumps(_BODIES[action]))
            assert status == 403 and answer["error"]["code"] == "forbidden"
            run.assert_not_awaited()

    asyncio.run(check())
