"""Security & HTTP contract tests for mobile_auth, /api/mobile/*, HTTPS gate, scope enforcement and stream teardown."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from looper.agents import mobile_auth
from looper.db import mobile_devices as db_mobile
from tests.db_support import DSN, run_db, until
from tests.test_api_v1_auth import _bearer, _send, _send_raw, _serving
from tests.test_operator_auth import TOKEN

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def test_mobile_https_transport_gate_matrix():
    # Local dev / iOS Simulator (direct loopback, no proxy headers) -> allowed.
    assert mobile_auth.is_mobile_transport_allowed({}, peer_host="127.0.0.1") is True
    assert mobile_auth.is_mobile_transport_allowed({}, peer_host="::1") is True
    # Local reverse proxy (cloudflared / tailscale serve) with https -> allowed.
    assert mobile_auth.is_mobile_transport_allowed(
        {"x-forwarded-proto": "https", "x-forwarded-for": "198.51.100.7"}, peer_host="127.0.0.1"
    ) is True
    assert mobile_auth.is_mobile_transport_allowed(
        {"forwarded": "for=198.51.100.7;proto=https"}, peer_host="127.0.0.1"
    ) is True
    # Proxied plaintext HTTP -> rejected.
    assert mobile_auth.is_mobile_transport_allowed(
        {"x-forwarded-proto": "http", "x-forwarded-for": "198.51.100.7"}, peer_host="127.0.0.1"
    ) is False
    # Proxy header present without https -> rejected.
    assert mobile_auth.is_mobile_transport_allowed(
        {"x-forwarded-for": "198.51.100.7"}, peer_host="127.0.0.1"
    ) is False
    # Non-loopback remote peer (plaintext HTTP), even with spoofed X-Forwarded-Proto -> rejected.
    assert mobile_auth.is_mobile_transport_allowed({}, peer_host="198.51.100.7") is False
    assert mobile_auth.is_mobile_transport_allowed(
        {"x-forwarded-proto": "https"}, peer_host="198.51.100.7"
    ) is False


def test_pairing_exchange_rate_limit_replay_and_bootstrap(monkeypatch, tmp_path: Path):
    async def check(pool):
        async with _serving(tmp_path) as server:
            created = await db_mobile.create_pairing_code(scope="full", label="My Phone", ttl_seconds=60, pool=pool)

            # Plaintext remote HTTP to /api/mobile/pair/exchange is rejected with 403 https_required.
            status, _, body = await _send(
                server,
                "POST /api/mobile/pair/exchange",
                {"X-Forwarded-Proto": "http", "X-Forwarded-For": "198.51.100.20"},
                json.dumps({"code": created["code"], "name": "iPhone", "platform": "ios"}),
            )
            assert status == 403 and body["error"] == "https_required"

            # Valid exchange via HTTPS proxy succeeds and includes device_id & server_name.
            status, _, body = await _send(
                server,
                "POST /api/mobile/pair/exchange",
                {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.21"},
                json.dumps({"code": created["code"], "name": "iPhone 16 Pro", "platform": "ios", "os_version": "18.3"}),
            )
            assert status == 200, body
            assert body["device_id"].startswith("dev-")
            assert body["device_token"].startswith("looper_dev_")
            assert body["scope"] == "full"
            assert body["server_version"]
            assert body["server_name"]
            device_token = body["device_token"]
            device_id = body["device_id"]

            # Replaying the same code fails with 401 and leaks no version/internals.
            status, _, replay_body = await _send(
                server,
                "POST /api/mobile/pair/exchange",
                {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.21"},
                json.dumps({"code": created["code"], "name": "Attacker", "platform": "ios"}),
            )
            assert status == 401
            assert "server_version" not in replay_body and "device_token" not in replay_body

            # Rate limiting: 10 attempts per minute per IP; 11th returns 429 + Retry-After.
            for idx in range(10):
                st, _, _ = await _send(
                    server,
                    "POST /api/mobile/pair/exchange",
                    {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.99"},
                    json.dumps({"code": f"bad-code-{idx}", "name": "Probe", "platform": "ios"}),
                )
                assert st == 401
            st, hdrs, limited = await _send(
                server,
                "POST /api/mobile/pair/exchange",
                {"X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.99"},
                json.dumps({"code": "bad-code-11", "name": "Probe", "platform": "ios"}),
            )
            assert st == 429 and limited["error"] == "rate_limited" and int(hdrs["retry-after"]) >= 1

            # GET /api/mobile/bootstrap with device token over HTTPS proxy succeeds.
            st, _, boot = await _send(
                server,
                "GET /api/mobile/bootstrap",
                {**_bearer(device_token), "X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.21"},
            )
            assert st == 200, boot
            assert boot["device_id"] == device_id
            assert boot["device_scope"] == "full"
            assert boot["server_name"]
            assert boot["server_version"]
            assert ":" in boot["event_seq"]
            assert isinstance(boot["active_tasks"], list)
            assert isinstance(boot["pending_gates"], list)
            assert isinstance(boot["pending_client_requests"], list)
            assert "managers_count" in boot and "routing_mode" in boot

            # POST /api/mobile/push_token updates push token.
            st, _, push_res = await _send(
                server,
                "POST /api/mobile/push_token",
                {**_bearer(device_token), "X-Forwarded-Proto": "https"},
                json.dumps({
                    "push_provider": "apns",
                    "push_token": "aabbccddeeff001122334455",
                    "live_activity_tokens": {"task-99": "la-99"},
                }),
            )
            assert st == 200 and push_res["has_push_token"] is True and push_res["live_activity_count"] == 1

            # Plaintext remote HTTP with looper_dev_ token on /api/v1/* is rejected 403 https_required.
            st, _, err = await _send(
                server,
                "GET /api/v1/whoami",
                {**_bearer(device_token), "X-Forwarded-Proto": "http"},
            )
            assert st == 403 and err["error"]["details"]["reason"] == "https_required"

            # Direct non-loopback peer with looper_dev_ is rejected 403 https_required.
            st, _, err = await _send(
                server,
                "GET /api/v1/whoami",
                _bearer(device_token),
                peer="198.51.100.50",
            )
            assert st == 403 and err["error"]["details"]["reason"] == "https_required"

            # Operator token is STILL rejected from a remote peer (never relaxed!).
            st, _, op_err = await _send(
                server,
                "GET /api/v1/whoami",
                {**_bearer(TOKEN), "X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.50"},
            )
            assert st == 401
            st, _, op_err2 = await _send(
                server,
                "GET /api/v1/whoami",
                _bearer(TOKEN),
                peer="198.51.100.50",
            )
            assert st == 401

            # POST /api/mobile/disconnect self-revokes device; subsequent calls get 401.
            st, _, disc = await _send(
                server,
                "POST /api/mobile/disconnect",
                {**_bearer(device_token), "X-Forwarded-Proto": "https"},
            )
            assert st == 200 and disc["disconnected"] is True
            st, _, _ = await _send(
                server,
                "GET /api/v1/whoami",
                {**_bearer(device_token), "X-Forwarded-Proto": "https"},
            )
            assert st == 401
            st, _, _ = await _send(
                server,
                "GET /api/mobile/bootstrap",
                {**_bearer(device_token), "X-Forwarded-Proto": "https"},
            )
            assert st == 401

    run_db(check, monkeypatch)


def test_read_only_device_scope_enforced_on_v1(monkeypatch, tmp_path: Path):
    async def check(pool):
        async with _serving(tmp_path) as server:
            created = await db_mobile.create_pairing_code(scope="read_only", label="Viewer iPad", pool=pool)
            exchanged = await db_mobile.exchange_pairing_code(created["code"], name="Viewer iPad", platform="ios", pool=pool)
            assert exchanged is not None
            _dev, ro_token = exchanged

            # Read-only device CAN read whoami, mobile bootstrap, and update its own push token.
            st, _, who = await _send(server, "GET /api/v1/whoami", _bearer(ro_token))
            assert st == 200 and who["status"] == "ok"

            st, _, boot = await _send(server, "GET /api/mobile/bootstrap", _bearer(ro_token))
            assert st == 200
            assert boot["device_scope"] == "read_only"

            st, _, pt = await _send(
                server,
                "POST /api/mobile/push_token",
                _bearer(ro_token),
                json.dumps({"push_provider": "apns_sandbox", "push_token": "11223344"}),
            )
            assert st == 200 and pt["has_push_token"] is True

            # Read-only device CANNOT invoke mutating v1 operations (403 device_read_only).
            for path, payload in (
                ("/api/v1/tasks/create", {"project_id": "p-1", "requirement": "hi"}),
                ("/api/v1/mobile_devices/pair_create", {}),
                ("/api/v1/mobile_devices/revoke", {"device_id": "dev-123456789012"}),
                ("/api/v1/operator_chat/send", {"text": "hello"}),
            ):
                st, _, err = await _send(server, f"POST {path}", _bearer(ro_token), json.dumps(payload))
                assert st == 403, (path, st, err)
                assert err["error"]["details"]["reason"] == "device_read_only"

    run_db(check, monkeypatch)


def test_revoke_immediately_terminates_active_mobile_sse_stream(monkeypatch, tmp_path: Path):
    async def check(pool):
        async with _serving(tmp_path, listen=True) as server:
            created = await db_mobile.create_pairing_code(scope="full", label="Live iPhone", pool=pool)
            exchanged = await db_mobile.exchange_pairing_code(created["code"], name="Live iPhone", platform="ios", pool=pool)
            assert exchanged is not None
            dev, dev_token = exchanged

            reader, writer = await asyncio.open_connection("127.0.0.1", server._port)
            writer.write((
                f"GET /api/mobile/events HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server._port}\r\n"
                f"Authorization: Bearer {dev_token}\r\n\r\n"
            ).encode("utf-8"))
            await writer.drain()
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2)
                assert b"200 OK" in head and b"text/event-stream" in head
                await until(lambda: dev["device_id"] in server._device_streams, timeout=2)

                # Revoke the device via v1 API: stream must terminate immediately!
                status, _, rev_body = await _send(
                    server,
                    "POST /api/v1/mobile_devices/revoke",
                    _bearer(TOKEN),
                    json.dumps({"device_id": dev["device_id"]}),
                )
                assert status == 200 and rev_body["result"]["closed_streams"] >= 1

                # Connection closes promptly with EOF (no hanging stream).
                remaining = await asyncio.wait_for(reader.read(), timeout=2)
                assert remaining == b""
                await until(lambda: dev["device_id"] not in server._device_streams, timeout=2)
            finally:
                writer.close()
                await writer.wait_closed()

    run_db(check, monkeypatch)
