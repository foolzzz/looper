"""Lifecycle tests for Host Credential Broker startup/shutdown and live config sync."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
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


@dataclass(frozen=True)
class _FakeLaunch:
    profile: Any
    settings: Any = None
    llmrec: Any = None
    credential_broker_route: credential_broker.BrokerRoute | None = None


def _make_fake_launch(upstream_url: str) -> _FakeLaunch:
    provider = SimpleNamespace(
        id="prov-test-renew",
        auth="api_key",
        api_key="sk-real-upstream-secret-only-on-host",
        base_url=upstream_url,
    )
    runtime = SimpleNamespace(type="dsh")
    profile = SimpleNamespace(provider=provider, runtime=runtime)
    return _FakeLaunch(profile=profile)


async def _start_echo_upstream() -> tuple[asyncio.Server, str]:
    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.read(4096)
            body = b'{"ok":true}'
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    return server, f"http://127.0.0.1:{port}"


def test_active_worker_lease_renews_and_revokes_cleanly(tmp_path: Path) -> None:
    async def scenario() -> None:
        upstream, upstream_url = await _start_echo_upstream()
        try:
            broker = await credential_broker.sync_global_broker(
                tmp_path,
                config={"enabled": True, "default_ttl_seconds": 1, "listen_mode": "loopback"},
            )
            assert broker is not None
            alive = True
            launch = await credential_broker.attach_broker_route(
                _make_fake_launch(upstream_url),
                run_id="live-lw-active-01",
                session_key="task-active-01",
                is_alive=lambda: alive,
                max_lifetime_seconds=30.0,
            )
            route = launch.credential_broker_route
            assert route is not None

            async with httpx.AsyncClient(trust_env=False) as client:
                # Wait past the initial 1s TTL; background renewal must keep the lease valid.
                await asyncio.sleep(1.4)
                resp = await client.post(
                    f"{route.routed_base_url}/v1/messages",
                    headers={"x-api-key": route.token},
                    json={"ping": True},
                )
                assert resp.status_code == 200, resp.text
                kinds = [e["event_kind"] for e in broker.lease_store.audit_log]
                assert "renewed" in kinds
                assert "rejected_expired" not in kinds

                # Stopping the worker immediately cancels renewal and revokes the lease.
                alive = False
                revoked = await credential_broker.release_broker_route(launch, reason="session_stopped")
                assert revoked is True
                assert route.lease_id not in broker._renewal_tasks

                resp_after = await client.post(
                    f"{route.routed_base_url}/v1/messages",
                    headers={"x-api-key": route.token},
                    json={"ping": True},
                )
                assert resp_after.status_code == 401
                assert resp_after.json()["error"]["code"] == "broker_lease_revoked"
        finally:
            upstream.close()
            await upstream.wait_closed()

    asyncio.run(scenario())


def test_unrenewed_and_capped_leases_expire_fail_closed(tmp_path: Path) -> None:
    async def scenario() -> None:
        upstream, upstream_url = await _start_echo_upstream()
        try:
            broker = await credential_broker.sync_global_broker(
                tmp_path,
                config={"enabled": True, "default_ttl_seconds": 1, "listen_mode": "loopback"},
            )
            assert broker is not None

            # 1) Unrenewed lease expires fail-closed after TTL.
            launch_no_renew = await credential_broker.attach_broker_route(
                _make_fake_launch(upstream_url),
                run_id="live-lw-norenew-01",
                auto_renew=False,
            )
            route_no_renew = launch_no_renew.credential_broker_route
            assert route_no_renew is not None

            # 2) Lease whose is_alive becomes False stops renewing and expires fail-closed.
            worker_alive = False
            launch_dead = await credential_broker.attach_broker_route(
                _make_fake_launch(upstream_url),
                run_id="live-lw-dead-01",
                is_alive=lambda: worker_alive,
            )
            route_dead = launch_dead.credential_broker_route
            assert route_dead is not None

            # 3) Lease with tight max_lifetime_seconds stops renewing at the cap.
            launch_capped = await credential_broker.attach_broker_route(
                _make_fake_launch(upstream_url),
                run_id="live-lw-capped-01",
                is_alive=lambda: True,
                max_lifetime_seconds=1.1,
            )
            route_capped = launch_capped.credential_broker_route
            assert route_capped is not None

            await asyncio.sleep(1.35)

            async with httpx.AsyncClient(trust_env=False) as client:
                for route in (route_no_renew, route_dead, route_capped):
                    resp = await client.post(
                        f"{route.routed_base_url}/v1/messages",
                        headers={"x-api-key": route.token},
                        json={"ping": True},
                    )
                    assert resp.status_code == 401
                    assert resp.json()["error"]["code"] == "broker_lease_expired"

            expired_events = [
                e for e in broker.lease_store.audit_log if e["event_kind"] == "rejected_expired"
            ]
            assert len(expired_events) == 3
        finally:
            upstream.close()
            await upstream.wait_closed()

    asyncio.run(scenario())


def test_lease_store_renew_lease_rejects_expired_or_revoked() -> None:
    async def scenario() -> None:
        store = credential_broker.LeaseStore()
        t0 = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        issued = await store.issue_lease(
            run_id="run-renew-unit",
            provider_id="prov-a",
            runtime_type="dsh",
            allowed_upstream_host="api.example.com",
            upstream_base_url="https://api.example.com",
            ttl_seconds=60,
            now=t0,
        )
        # Renewing while active extends expires_at.
        renewed = await store.renew_lease(
            issued.lease.lease_id,
            extend_seconds=60,
            now=t0 + timedelta(seconds=30),
        )
        assert renewed is not None
        assert renewed.expires_at == t0 + timedelta(seconds=90)

        # Renewing after expiry returns None (fail-closed).
        assert await store.renew_lease(
            issued.lease.lease_id,
            extend_seconds=60,
            now=t0 + timedelta(seconds=91),
        ) is None

        # Renewing after revoke returns None.
        issued2 = await store.issue_lease(
            run_id="run-renew-unit-2",
            provider_id="prov-a",
            runtime_type="dsh",
            allowed_upstream_host="api.example.com",
            upstream_base_url="https://api.example.com",
            ttl_seconds=60,
            now=t0,
        )
        await store.revoke_lease(issued2.lease.lease_id, reason="done", now=t0 + timedelta(seconds=5))
        assert await store.renew_lease(
            issued2.lease.lease_id,
            extend_seconds=60,
            now=t0 + timedelta(seconds=10),
        ) is None

    asyncio.run(scenario())
