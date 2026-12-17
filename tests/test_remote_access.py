"""Integration tests for RemoteAccessController, /api/v1/remote_access/*, multi-endpoint pairing and Relay E2E."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from looper import cli, loopercli
from looper.agents import api_v1, direct_tls, mobile_push
from looper.agents.http_server import AgentHTTPServer
from looper.agents.ops.clients import ClientOps
from looper.agents.remote_access import (
    CONFIG_FILE_NAME,
    RELAY_TOKEN_FILE_NAME,
    RemoteAccessController,
)
from looper.db import api_clients, mobile_devices as db_mobile_devices
from looper.relay.server import RelayServer, RelayServerConfig
from looper.relay.state import RelayStateStore
from tests.test_api_v1_auth import CLIENT, CLIENT_TOKEN, _bearer, _send
from tests.test_operator_auth import TOKEN, ManagerOps

DOMAIN = "relay-test.example"
CONTROL_HOST = f"relay.{DOMAIN}"


def _make_server(
    tmp_path: Path,
    *,
    host: str = "127.0.0.1",
    tls_config: direct_tls.TLSConfig | None = None,
    remote_access: RemoteAccessController | None = None,
) -> AgentHTTPServer:
    (tmp_path / "index.html").write_text("<html>dashboard</html>", encoding="utf-8")
    return AgentHTTPServer(
        host=host,
        port=0,
        operator_token=TOKEN,
        static_dir=tmp_path,
        runtime_root=tmp_path,
        web_adapter=SimpleNamespace(),
        task_router=SimpleNamespace(),
        supervisor=SimpleNamespace(),
        manager_ops=ManagerOps(),
        client_ops=ClientOps(SimpleNamespace()),
        tls_config=tls_config,
        remote_access=remote_access,
    )


def test_controller_persistence_0600_and_zero_secret_leak(tmp_path: Path) -> None:
    async def scenario() -> None:
        ctrl = RemoteAccessController(
            runtime_root=tmp_path,
            listen_host="0.0.0.0",
            listen_port=8767,
            tls_mode="self_signed",
            cert_sha256="b" * 64,
            server_name="studio-mac",
            lan_ip_provider=lambda: ["192.168.1.50"],
        )
        await ctrl.configure_direct(
            allow_private_lan_http=True,
            public_url="https://direct.example.test/",
            bonjour_enabled=False,
        )
        secret_token = "looper_rly_super_secret_token_value_123456"
        await ctrl.configure_relay(
            enabled=False,
            url="https://relay.example.test",
            slug="studio-mac",
            token=secret_token,
            public_url="https://studio-mac.example.test",
        )

        cfg_path = tmp_path / CONFIG_FILE_NAME
        tok_path = tmp_path / RELAY_TOKEN_FILE_NAME
        assert cfg_path.is_file()
        assert tok_path.is_file()
        assert stat.S_IMODE(os.stat(cfg_path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(tok_path).st_mode) == 0o600

        cfg_text = cfg_path.read_text(encoding="utf-8")
        assert secret_token not in cfg_text
        assert tok_path.read_text(encoding="utf-8").strip() == secret_token

        snap = ctrl.status_snapshot()
        assert secret_token not in json.dumps(snap)
        assert snap["direct"]["public_url"] == "https://direct.example.test"
        assert snap["direct"]["allow_private_lan_http"] is True
        assert snap["relay"]["enabled"] is False
        assert snap["relay"]["state"] == "disabled"
        assert snap["relay"]["has_token"] is True
        assert snap["relay"]["url"] == "wss://relay.example.test/v1/tunnel"

        # Reloading from disk restores settings & token presence without leaking token.
        reloaded = RemoteAccessController(
            runtime_root=tmp_path,
            listen_host="0.0.0.0",
            listen_port=8767,
            tls_mode="self_signed",
            cert_sha256="b" * 64,
            lan_ip_provider=lambda: ["192.168.1.50"],
        )
        reloaded_snap = reloaded.status_snapshot()
        assert reloaded_snap["direct"]["allow_private_lan_http"] is True
        assert reloaded_snap["direct"]["public_url"] == "https://direct.example.test"
        assert reloaded_snap["relay"]["slug"] == "studio-mac"
        assert reloaded_snap["relay"]["has_token"] is True
        assert secret_token not in json.dumps(reloaded_snap)

    asyncio.run(scenario())


def test_build_pairing_uri_direct_only_and_dual_endpoints(tmp_path: Path) -> None:
    fp = "c" * 64
    ctrl = RemoteAccessController(
        runtime_root=tmp_path,
        listen_host="0.0.0.0",
        listen_port=8767,
        tls_mode="self_signed",
        cert_sha256=fp,
        server_name="alice-mac",
        lan_ip_provider=lambda: ["192.168.1.50"],
    )

    # Relay disabled -> direct-only URI, no alt=, fp= included for self-signed TLS.
    direct_only = ctrl.build_pairing_uri("code-1", mode="both")
    parsed = urllib.parse.urlsplit(direct_only["pairing_uri"])
    params = urllib.parse.parse_qs(parsed.query)
    assert parsed.scheme == "looper" and parsed.netloc == "pair"
    assert params["url"] == ["https://192.168.1.50:8767"]
    assert params["code"] == ["code-1"]
    assert params["ek"] == ["direct_lan"]
    assert params["fp"] == [fp]
    assert "alt" not in params
    assert direct_only["cert_sha256"] == fp
    assert direct_only["loopback_only"] is False
    assert [ep["kind"] for ep in direct_only["endpoints"]] == ["direct_lan"]

    # Mode "relay" rejected when Relay is disabled.
    with pytest.raises(ValueError, match="relay"):
        ctrl.build_pairing_uri("code-1", mode="relay")

    # Enable Relay (without starting network client by setting state directly via persisted config).
    ctrl._relay_enabled = True
    ctrl._relay_public_url = "https://alice-mac.example.test"

    # Mode "both": Direct LAN primary + Relay alt + ek + fp.
    dual = ctrl.build_pairing_uri("code-2", mode="both")
    dual_params = urllib.parse.parse_qs(urllib.parse.urlsplit(dual["pairing_uri"]).query)
    assert dual_params["url"] == ["https://192.168.1.50:8767"]
    assert dual_params["alt"] == ["https://alice-mac.example.test"]
    assert dual_params["ek"] == ["direct_lan,relay"]
    assert dual_params["fp"] == [fp]
    assert [ep["kind"] for ep in dual["endpoints"]] == ["direct_lan", "relay"]

    # Explicit domain-based direct_public pointing at self-signed host gets ek=direct_public,relay and fp=.
    pub_host = ctrl.build_pairing_uri("code-2b", public_url="https://alice-mac.local:8767", mode="both")
    pub_params = urllib.parse.parse_qs(urllib.parse.urlsplit(pub_host["pairing_uri"]).query)
    assert pub_params["ek"] == ["direct_public,relay"]
    assert pub_params["fp"] == [fp]
    assert pub_host["endpoints"][0]["tls_pinned"] is True

    # CA-terminated reverse proxy / tunnel on default 443 does NOT get self-signed tls_pinned.
    tunnel = ctrl.build_pairing_uri("code-2c", public_url="https://demo.trycloudflare.com", mode="direct")
    tunnel_params = urllib.parse.parse_qs(urllib.parse.urlsplit(tunnel["pairing_uri"]).query)
    assert tunnel_params["ek"] == ["direct_public"]
    assert "fp" not in tunnel_params
    assert tunnel["endpoints"][0]["tls_pinned"] is False

    # Mode "direct": only direct LAN + fp, no Relay alt.
    only_dir = ctrl.build_pairing_uri("code-3", mode="direct")
    dir_params = urllib.parse.parse_qs(urllib.parse.urlsplit(only_dir["pairing_uri"]).query)
    assert dir_params["url"] == ["https://192.168.1.50:8767"]
    assert dir_params["ek"] == ["direct_lan"]
    assert "alt" not in dir_params
    assert dir_params["fp"] == [fp]

    # Mode "relay": only Relay URL, NO self-signed fp (Relay uses standard CA HTTPS).
    only_rly = ctrl.build_pairing_uri("code-4", mode="relay")
    rly_params = urllib.parse.parse_qs(urllib.parse.urlsplit(only_rly["pairing_uri"]).query)
    assert rly_params["url"] == ["https://alice-mac.example.test"]
    assert rly_params["ek"] == ["relay"]
    assert "alt" not in rly_params
    assert "fp" not in rly_params
    assert only_rly["cert_sha256"] is None


def test_remote_access_v1_permissions_private_lan_gate_and_pair_create(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    full_dev_token = "looper_dev_" + "f" * 40
    ro_dev_token = "looper_dev_" + "r" * 40
    devices = {
        full_dev_token: {"device_id": "dev-full123456", "scope": "full", "name": "Owner iPhone"},
        ro_dev_token: {"device_id": "dev-read123456", "scope": "read_only", "name": "Viewer iPad"},
    }

    async def fake_lookup(token: str, *, ip_hint: str = "", pool: Any = None) -> tuple[dict[str, Any] | None, str | None]:
        dev = devices.get(token)
        return (dev, None) if dev else (None, "invalid")

    async def fake_client_find(token: str, **_: Any) -> dict[str, Any] | None:
        return CLIENT if token == CLIENT_TOKEN else None

    async def fake_client_touch(client_id: str, **_: Any) -> None:
        return None

    async def fake_create_pairing_code(*, scope: str = "full", label: str = "", ttl_seconds: int = 60, pool: Any = None) -> dict[str, Any]:
        return {
            "code": "pair-code-xyz-12345",
            "scope": scope,
            "label": label,
            "expires_at": "2026-12-14T12:00:00Z",
            "ttl_seconds": ttl_seconds,
        }

    async def fake_load_public_url(pool: Any = None) -> str:
        return ""

    async def fake_save_public_url(url: str, pool: Any = None) -> None:
        return None

    monkeypatch.setattr(db_mobile_devices, "lookup_device_token", fake_lookup)
    monkeypatch.setattr(db_mobile_devices, "create_pairing_code", fake_create_pairing_code)
    monkeypatch.setattr(mobile_push, "load_public_url", fake_load_public_url)
    monkeypatch.setattr(mobile_push, "save_public_url", fake_save_public_url)
    monkeypatch.setattr(api_clients, "find", fake_client_find)
    monkeypatch.setattr(api_clients, "touch", fake_client_touch)

    # All 4 remote_access operations must be operator_only.
    for op_id in (
        "remote_access.status",
        "remote_access.configure_direct",
        "remote_access.configure_relay",
        "remote_access.relay_join",
    ):
        op = next(o for o in api_v1.operations() if o.operation_id == op_id)
        assert op.operator_only is True, op_id

    async def scenario() -> None:
        fp = "e" * 64
        ctrl = RemoteAccessController(
            runtime_root=tmp_path,
            listen_host="0.0.0.0",
            listen_port=8767,
            tls_mode="self_signed",
            cert_sha256=fp,
            server_name="lab-mac",
            lan_ip_provider=lambda: ["192.168.1.50"],
        )
        server = _make_server(tmp_path, host="0.0.0.0", remote_access=ctrl)

        # 1. API client (lpc_) is denied 403 on all remote_access.* operations.
        for path, payload in (
            ("/api/v1/remote_access/status", {}),
            ("/api/v1/remote_access/configure_direct", {"allow_private_lan_http": True}),
            ("/api/v1/remote_access/configure_relay", {"enabled": False}),
            ("/api/v1/remote_access/relay_join", {"relay_url": "wss://relay.example.test", "slug": "lab", "join_secret": "sec"}),
        ):
            st, _, _ = await _send(server, f"POST {path}", _bearer(CLIENT_TOKEN), json.dumps(payload))
            assert st == 403, (path, st)

        # 2. Read-only mobile device is denied 403 device_read_only on mutating remote_access.* ops.
        for path, payload in (
            ("/api/v1/remote_access/configure_direct", {"allow_private_lan_http": True}),
            ("/api/v1/remote_access/configure_relay", {"enabled": False}),
            ("/api/v1/remote_access/relay_join", {"relay_url": "wss://relay.example.test", "slug": "lab", "join_secret": "sec"}),
        ):
            st, _, err = await _send(server, f"POST {path}", _bearer(ro_dev_token), json.dumps(payload))
            assert st == 403, (path, st, err)
            assert err["error"]["details"]["reason"] == "device_read_only"

        # 3. Private LAN plaintext HTTP is rejected by default with distinct private_lan_http_disabled error.
        st, _, err = await _send(server, "GET /api/v1/whoami", _bearer(full_dev_token), peer="192.168.1.99")
        assert st == 403 and err["error"]["details"]["reason"] == "private_lan_http_disabled"
        assert "Allow Private LAN HTTP" in err["error"]["message"]
        assert "--tls-self-signed" in err["error"]["message"]

        # Same distinct code + message on /api/mobile/ping and /api/mobile/pair/exchange from private LAN HTTP.
        st, _, ping_err = await _send(server, "GET /api/mobile/ping", _bearer(full_dev_token), peer="192.168.1.99")
        assert st == 403
        assert ping_err["code"] == "private_lan_http_disabled"
        assert "Allow Private LAN HTTP" in ping_err["message"]

        st, _, pair_err = await _send(
            server,
            "POST /api/mobile/pair/exchange",
            {},
            json.dumps({"code": "abc", "name": "iPhone"}),
            peer="192.168.1.99",
        )
        assert st == 403
        assert pair_err["code"] == "private_lan_http_disabled"
        assert "Allow Private LAN HTTP" in pair_err["message"]

        # Public internet plaintext HTTP STILL returns https_required on /api/mobile/ping.
        st, _, pub_ping_err = await _send(server, "GET /api/mobile/ping", _bearer(full_dev_token), peer="198.51.100.50")
        assert st == 403 and pub_ping_err["error"] == "https_required"

        # 4. Operator enables allow_private_lan_http via v1 API.
        st, _, body = await _send(
            server,
            "POST /api/v1/remote_access/configure_direct",
            _bearer(TOKEN),
            json.dumps({"allow_private_lan_http": True, "bonjour_enabled": False}),
        )
        assert st == 200, body
        assert body["result"]["direct"]["allow_private_lan_http"] is True
        assert body["result"]["direct"]["loopback_only"] is False

        # 5. Private LAN peer with looper_dev_ is now ALLOWED; GET /api/mobile/ping returns fast 200 ok;
        # public IP is STILL 403; operator-token is STILL 401!
        st, _, who = await _send(server, "GET /api/v1/whoami", _bearer(full_dev_token), peer="192.168.1.99")
        assert st == 200 and who["status"] == "ok"

        st, _, ping_ok = await _send(server, "GET /api/mobile/ping", _bearer(full_dev_token), peer="192.168.1.99")
        assert st == 200
        assert ping_ok["ok"] is True
        assert ping_ok["version"]
        assert ping_ok["server_name"]

        # Unauthorized GET /api/mobile/ping returns 401.
        st, _, _ = await _send(server, "GET /api/mobile/ping", {}, peer="127.0.0.1")
        assert st == 401

        st, _, pub_err = await _send(server, "GET /api/v1/whoami", _bearer(full_dev_token), peer="198.51.100.50")
        assert st == 403 and pub_err["error"]["details"]["reason"] == "https_required"

        # operator-token from private LAN is STILL rejected (NOT_LOCAL invariant never relaxed!).
        st, _, _ = await _send(server, "GET /api/v1/whoami", _bearer(TOKEN), peer="192.168.1.99")
        assert st == 401

        # 6. mobile_devices.pair_create automatically includes direct LAN + optional Relay endpoints & fp.
        ctrl._relay_enabled = True
        ctrl._relay_public_url = "https://lab-mac.example.test"
        st, _, paired = await _send(
            server,
            "POST /api/v1/mobile_devices/pair_create",
            _bearer(TOKEN),
            json.dumps({"scope": "full", "mode": "both"}),
        )
        assert st == 200, paired
        res = paired["result"]
        assert res["cert_sha256"] == fp
        assert res["loopback_only"] is False
        assert [ep["url"] for ep in res["endpoints"]] == [
            "https://192.168.1.50:8767",
            "https://lab-mac.example.test",
        ]
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(res["pairing_uri"]).query)
        assert q["url"] == ["https://192.168.1.50:8767"]
        assert q["alt"] == ["https://lab-mac.example.test"]
        assert q["ek"] == ["direct_lan,relay"]
        assert q["fp"] == [fp]

    asyncio.run(scenario())


def test_request_guard_allows_tunnel_override_hosts_and_loopback_only_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dev_token = "looper_dev_" + "t" * 40
    saved_public_url = {"value": ""}

    async def fake_lookup(token: str, *, ip_hint: str = "", pool: Any = None) -> tuple[dict[str, Any] | None, str | None]:
        if token == dev_token:
            return {"device_id": "dev-tunnel123456", "scope": "full", "name": "Tunnel iPhone"}, None
        return None, "invalid"

    async def fake_create_pairing_code(*, scope: str = "full", label: str = "", ttl_seconds: int = 60, pool: Any = None) -> dict[str, Any]:
        return {
            "code": "pair-code-tunnel-1234",
            "scope": scope,
            "label": label,
            "expires_at": "2026-12-16T12:00:00Z",
            "ttl_seconds": ttl_seconds,
        }

    async def fake_load_public_url(pool: Any = None) -> str:
        return saved_public_url["value"]

    async def fake_save_public_url(url: str, pool: Any = None) -> str:
        saved_public_url["value"] = url.strip().rstrip("/")
        return saved_public_url["value"]

    monkeypatch.setattr(db_mobile_devices, "lookup_device_token", fake_lookup)
    monkeypatch.setattr(db_mobile_devices, "create_pairing_code", fake_create_pairing_code)
    monkeypatch.setattr(mobile_push, "load_public_url", fake_load_public_url)
    monkeypatch.setattr(mobile_push, "save_public_url", fake_save_public_url)

    async def scenario() -> None:
        server = _make_server(tmp_path, host="127.0.0.1")

        # Loopback-only server reports loopback_only=True in remote_access.status and pair_create.
        st, _, status_body = await _send(server, "POST /api/v1/remote_access/status", _bearer(TOKEN), "{}")
        assert st == 200
        assert status_body["result"]["direct"]["loopback_only"] is True

        st, _, loop_pair = await _send(server, "POST /api/v1/mobile_devices/pair_create", _bearer(TOKEN), "{}")
        assert st == 200
        assert loop_pair["result"]["loopback_only"] is True

        # Before registering the tunnel URL, Host: my-tunnel.trycloudflare.com is blocked by request_guard (403).
        st, _, blocked = await _send(
            server,
            "GET /api/mobile/ping",
            {**_bearer(dev_token), "Host": "my-tunnel.trycloudflare.com", "X-Forwarded-Proto": "https"},
        )
        assert st == 403 and "is not this server" in blocked["error"]

        # pair_create with public_url override registers the hostname into RemoteAccessController!
        st, _, paired = await _send(
            server,
            "POST /api/v1/mobile_devices/pair_create",
            _bearer(TOKEN),
            json.dumps({"public_url": "https://my-tunnel.trycloudflare.com"}),
        )
        assert st == 200, paired
        assert paired["result"]["loopback_only"] is False

        # Now iPhone requests via Cloudflare Tunnel Host header succeed with 200 (never 403!).
        st, _, ok_ping = await _send(
            server,
            "GET /api/mobile/ping",
            {**_bearer(dev_token), "Host": "my-tunnel.trycloudflare.com", "X-Forwarded-Proto": "https"},
        )
        assert st == 200 and ok_ping["ok"] is True

        # udid_watch_create with public_url override also registers its hostname so /ios/udid works over tunnel.
        st, _, udid_watch = await _send(
            server,
            "POST /api/v1/mobile_devices/udid_watch_create",
            _bearer(TOKEN),
            json.dumps({"public_url": "https://udid-box.ts.net"}),
        )
        assert st == 200 and udid_watch["result"]["loopback_only"] is False
        st, _, _ = await _send(
            server,
            "GET /api/mobile/ping",
            {**_bearer(dev_token), "Host": "udid-box.ts.net", "X-Forwarded-Proto": "https"},
        )
        assert st == 200

        # A freshly restarted server seeds saved mobile_push.load_public_url() at start()!
        restarted = _make_server(tmp_path, host="127.0.0.1")
        await restarted.start()
        try:
            assert "my-tunnel.trycloudflare.com" in restarted._remote_access.extra_allowed_hosts()
            st, _, restarted_ping = await _send(
                restarted,
                "GET /api/mobile/ping",
                {**_bearer(dev_token), "Host": "my-tunnel.trycloudflare.com", "X-Forwarded-Proto": "https"},
            )
            assert st == 200 and restarted_ping["ok"] is True
        finally:
            await restarted.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("use_tls", [False, True])
def test_e2e_relay_join_and_tunnel_through_real_relay_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, use_tls: bool
) -> None:
    device_token = "looper_dev_" + "e" * 40
    fake_device = {"device_id": "dev-e2e123456789", "scope": "full", "name": "iPhone E2E"}

    async def fake_lookup(token: str, *, ip_hint: str = "", pool: Any = None) -> tuple[dict[str, Any] | None, str | None]:
        if token == device_token:
            return fake_device, None
        return None, "invalid"

    monkeypatch.setattr(db_mobile_devices, "lookup_device_token", fake_lookup)

    async def scenario() -> None:
        relay_data = tmp_path / "relay-data"
        state = RelayStateStore.open_volume(relay_data)
        join_secret = state.consume_initial_join_secret()
        assert join_secret is not None

        relay_server = RelayServer(
            RelayServerConfig(
                domain=DOMAIN,
                listen_host="127.0.0.1",
                listen_port=0,
            ),
            state,
        )
        await relay_server.start()

        host_root = tmp_path / "host-root"
        host_root.mkdir()
        tls_cfg = (
            direct_tls.prepare_tls(runtime_root=host_root, tls_self_signed=True)
            if use_tls
            else direct_tls.TLSConfig(mode="off")
        )
        http_server = _make_server(host_root, host="127.0.0.1", tls_config=tls_cfg)
        await http_server.start()
        try:
            # One-step enrollment + tunnel startup via RemoteAccessController.relay_join!
            joined = await http_server._remote_access.relay_join(
                relay_url=f"ws://{CONTROL_HOST}/v1/tunnel",
                slug="alice-mac",
                join_secret=join_secret,
                connect_host="127.0.0.1",
                connect_port=relay_server.bound_port,
                extra_headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.42"},
            )
            assert joined["relay"]["enabled"] is True
            assert joined["relay"]["slug"] == "alice-mac"
            assert joined["relay"]["public_url"] == f"https://alice-mac.{DOMAIN}"
            assert joined["relay"]["has_token"] is True

            # Verify token saved with mode 0600 and absent from remote-access.json.
            tok_path = host_root / RELAY_TOKEN_FILE_NAME
            cfg_path = host_root / CONFIG_FILE_NAME
            assert stat.S_IMODE(os.stat(tok_path).st_mode) == 0o600
            saved_token = tok_path.read_text(encoding="utf-8").strip()
            assert saved_token.startswith("looper_rly_")
            assert saved_token not in cfg_path.read_text(encoding="utf-8")
            assert join_secret not in cfg_path.read_text(encoding="utf-8")

            client = http_server._remote_access.relay_client
            assert client is not None
            assert await client.wait_connected(timeout=5.0) is True

            status = http_server._remote_access.status_snapshot()
            assert status["relay"]["state"] == "connected"
            assert status["relay"]["connected_since"] is not None
            assert any(ep["kind"] == "relay" and ep["url"] == f"https://alice-mac.{DOMAIN}" for ep in status["recommended_endpoints"])

            # End-to-end data plane request through real RelayServer -> RelayClient -> AgentHTTPServer!
            relay_base = f"http://127.0.0.1:{relay_server.bound_port}"
            async with httpx.AsyncClient(base_url=relay_base, trust_env=False) as http:
                resp = await http.get(
                    "/api/v1/whoami",
                    headers={
                        "Host": f"alice-mac.{DOMAIN}",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-For": "203.0.113.55",
                        "Authorization": f"Bearer {device_token}",
                    },
                )
                assert resp.status_code == 200, resp.text
                data = resp.json()
                assert data["status"] == "ok"
                assert data["result"]["principal"] == "operator"

                # operator-token MUST be rejected over Relay (401 NOT_LOCAL invariant!).
                op_resp = await http.get(
                    "/api/v1/whoami",
                    headers={
                        "Host": f"alice-mac.{DOMAIN}",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-For": "203.0.113.55",
                        "Authorization": f"Bearer {TOKEN}",
                    },
                )
                assert op_resp.status_code == 401

                # Disable Relay -> tunnel closes and RelayServer returns 503 tunnel_offline.
                disabled = await http_server._remote_access.configure_relay(enabled=False)
                assert disabled["relay"]["enabled"] is False
                assert disabled["relay"]["state"] == "disabled"

                # Poll briefly until RelayServer observes the WebSocket close.
                offline = None
                for _ in range(30):
                    offline = await http.get(
                        "/api/v1/whoami",
                        headers={
                            "Host": f"alice-mac.{DOMAIN}",
                            "X-Forwarded-Proto": "https",
                            "Authorization": f"Bearer {device_token}",
                        },
                    )
                    if offline.status_code == 503:
                        break
                    await asyncio.sleep(0.05)
                assert offline is not None and offline.status_code == 503
                assert offline.json()["error"] == "tunnel_offline"
        finally:
            await http_server.stop()
            await relay_server.stop()

    asyncio.run(scenario())


def test_cli_flags_and_loopercli_remote_access_commands() -> None:
    # looper serve TLS flags exist and default to off.
    parser = cli.build_parser()
    default_args = parser.parse_args(["serve"])
    assert default_args.tls_cert is None
    assert default_args.tls_key is None
    assert default_args.tls_self_signed is False

    self_signed_args = parser.parse_args(["serve", "--tls-self-signed"])
    assert self_signed_args.tls_self_signed is True

    custom_args = parser.parse_args(["serve", "--tls-cert", "/tmp/c.pem", "--tls-key", "/tmp/k.pem"])
    assert custom_args.tls_cert == "/tmp/c.pem"
    assert custom_args.tls_key == "/tmp/k.pem"

    # loopercli automatically exposes remote-access subcommands from the OpenAPI document.
    cli_parser = loopercli.build_parser(api_v1.document())
    for argv in (
        ["remote-access", "status"],
        ["remote-access", "configure-direct", "--allow-private-lan-http"],
        ["remote-access", "configure-relay", "--no-enabled"],
        ["remote-access", "relay-join", "--relay-url", "wss://relay.example.test", "--slug", "mac", "--join-secret", "sec"],
    ):
        parsed = cli_parser.parse_args(argv)
        assert parsed.command == "remote-access"


def test_gateway_auth_coexistence_and_relay_headers_0600_persistence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Verify X-Looper-Device-Token authenticates looper_dev_ alongside an outer gateway Authorization
    header, strictly rejects operator-token via X-Looper-Device-Token, and persists relay extra_headers
    in a 0600 file with zero leak into remote-access.json or status_snapshot()."""
    from looper.agents.remote_access import RELAY_HEADERS_FILE_NAME

    dev_token = "looper_dev_" + "g" * 40
    fake_device = {"device_id": "dev-gw1234567890", "scope": "full", "name": "Gateway iPhone"}

    async def fake_lookup(token: str, *, ip_hint: str = "", pool: Any = None) -> tuple[dict[str, Any] | None, str | None]:
        if token == dev_token:
            return fake_device, None
        return None, "invalid"

    monkeypatch.setattr(db_mobile_devices, "lookup_device_token", fake_lookup)

    async def scenario() -> None:
        host_root = tmp_path / "host"
        host_root.mkdir()
        server = _make_server(host_root, host="127.0.0.1")
        await server.start()
        try:
            gw_secret = "Bearer outer_gateway_super_secret_token_999"
            await server._remote_access.configure_relay(
                enabled=False,
                url="https://gateway.example.test/_apps/looper-relay/v1/tunnel",
                slug="studio-mac",
                token="looper_rly_secret_tok_1234567890",
                public_url="https://gateway.example.test/_apps/looper-relay/s/studio-mac",
                transport="https",
                extra_headers={"Authorization": gw_secret},
            )
            hdr_path = host_root / RELAY_HEADERS_FILE_NAME
            cfg_path = host_root / CONFIG_FILE_NAME
            assert hdr_path.is_file()
            assert stat.S_IMODE(os.stat(hdr_path).st_mode) == 0o600
            assert gw_secret not in cfg_path.read_text(encoding="utf-8")
            snap = server._remote_access.status_snapshot()
            assert gw_secret not in json.dumps(snap)
            assert snap["relay"]["transport"] == "https"
            assert snap["relay"]["has_extra_headers"] is True

            # Mobile device authenticates via X-Looper-Device-Token while Authorization holds outer gateway token!
            st, _, who = await _send(
                server,
                "GET /api/v1/whoami",
                {
                    "Host": "gateway.example.test",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "203.0.113.88",
                    "Authorization": gw_secret,
                    "X-Looper-Device-Token": dev_token,
                },
            )
            assert st == 200, who
            assert who["status"] == "ok"

            st_ping, _, ping = await _send(
                server,
                "GET /api/mobile/ping",
                {
                    "Host": "gateway.example.test",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "203.0.113.88",
                    "Authorization": gw_secret,
                    "X-Looper-Device-Token": dev_token,
                },
            )
            assert st_ping == 200 and ping["ok"] is True

            # operator-token passed in X-Looper-Device-Token MUST be rejected (401)!
            st_op, _, _ = await _send(
                server,
                "GET /api/v1/whoami",
                {
                    "Host": "gateway.example.test",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "203.0.113.88",
                    "X-Looper-Device-Token": TOKEN,
                },
            )
            assert st_op == 401
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_relay_join_and_configure_relay_with_custom_base_path_url_without_tunnel_suffix(
    tmp_path: Path,
) -> None:
    """Passing a base URL with a custom prefix (without /v1/tunnel) to relay_join() preserves
    <base_path>/v1/tunnel and connects cleanly in both https and auto modes."""

    async def scenario() -> None:
        state = RelayStateStore.open_volume(tmp_path / "relay-data")
        join_secret = state.consume_initial_join_secret()
        assert join_secret is not None

        single_host = "gateway.example.test"
        custom_base = "/_apps/looper-relay"
        relay = RelayServer(
            RelayServerConfig(
                domain=single_host,
                control_host=single_host,
                base_path=custom_base,
                listen_host="127.0.0.1",
                listen_port=0,
            ),
            state,
        )
        host_root = tmp_path / "host"
        host_root.mkdir()
        server = _make_server(host_root, host="127.0.0.1")
        await relay.start()
        await server.start()
        try:
            # Join using ONLY the custom base URL (no /v1/tunnel or /v1/enroll suffix).
            snap = await server._remote_access.relay_join(
                relay_url=f"http://{single_host}{custom_base}",
                slug="prefix-mac",
                join_secret=join_secret,
                transport="https",
                connect_host="127.0.0.1",
                connect_port=relay.bound_port,
                extra_headers={"X-Forwarded-Proto": "https"},
            )
            assert snap["relay"]["url"] == f"ws://{single_host}{custom_base}/v1/tunnel"
            assert snap["relay"]["public_url"] == f"https://{single_host}{custom_base}/s/prefix-mac"

            client = server._remote_access.relay_client
            assert client is not None
            assert await client.wait_connected(timeout=5.0) is True
            status = server._remote_access.status_snapshot()["relay"]
            assert status["state"] == "connected"
            assert status["active_transport"] == "https"
            assert status["reconnect_count"] == 0
        finally:
            await server._remote_access.configure_relay(enabled=False)
            await server.stop()
            await relay.stop()

    asyncio.run(scenario())
