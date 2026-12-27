"""Lifecycle tests for Host Credential Broker startup/shutdown and live config sync."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import credential_broker
from looper.agents.v1_domains import credential_broker as v1_broker


@pytest.fixture(autouse=True)
def _reset_broker_state():
    yield
    asyncio.run(credential_broker.stop_global_broker())


def test_sync_global_broker_starts_reconfigures_and_stops(tmp_path: Path) -> None:
    async def scenario() -> None:
        # Disabled config leaves broker stopped.
        broker = await credential_broker.sync_global_broker(
            tmp_path,
            config={"enabled": False, "default_ttl_seconds": 900, "listen_mode": "loopback"},
        )
        assert broker is None
        assert credential_broker.get_global_broker() is None

        # Enabling starts the server and registers global singleton.
        started = await credential_broker.sync_global_broker(
            tmp_path,
            config={"enabled": True, "default_ttl_seconds": 900, "listen_mode": "loopback"},
        )
        assert started is not None
        assert started.running is True
        assert started.loopback_url is not None
        assert started.loopback_url.startswith("http://127.0.0.1:")
        assert credential_broker.get_global_broker() is started

        # Same mode is idempotent (reuses running server instance).
        same = await credential_broker.sync_global_broker(
            tmp_path,
            config={"enabled": True, "default_ttl_seconds": 900, "listen_mode": "loopback"},
        )
        assert same is started

        # Disabling stops the running server and clears the singleton.
        stopped = await credential_broker.sync_global_broker(
            tmp_path,
            config={"enabled": False, "default_ttl_seconds": 900, "listen_mode": "loopback"},
        )
        assert stopped is None
        assert started.running is False
        assert credential_broker.get_global_broker() is None

    asyncio.run(scenario())


def test_v1_update_config_syncs_global_broker_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = {"enabled": False, "default_ttl_seconds": 900, "listen_mode": "loopback"}

    async def fake_update_config(
        *, enabled=None, default_ttl_seconds=None, listen_mode=None, pool=None
    ) -> dict[str, Any]:
        del pool
        if enabled is not None:
            stored["enabled"] = bool(enabled)
        if default_ttl_seconds is not None:
            stored["default_ttl_seconds"] = int(default_ttl_seconds)
        if listen_mode is not None:
            stored["listen_mode"] = str(listen_mode)
        return dict(stored)

    monkeypatch.setattr(v1_broker.db_broker, "update_config", fake_update_config)

    op = next(op for op in v1_broker.OPERATIONS if op.operation_id == "credential_broker.update_config")
    fake_server = SimpleNamespace(_runtime_root=tmp_path)

    async def scenario() -> None:
        res_on = await v1_broker.run(
            fake_server,
            op,
            {"enabled": True, "listen_mode": "loopback"},
            principal=None,
            headers={},
        )
        assert res_on["config"]["enabled"] is True
        active = credential_broker.get_global_broker()
        assert active is not None and active.running is True

        res_off = await v1_broker.run(
            fake_server,
            op,
            {"enabled": False},
            principal=None,
            headers={},
        )
        assert res_off["config"]["enabled"] is False
        assert credential_broker.get_global_broker() is None
        assert active.running is False

    asyncio.run(scenario())
