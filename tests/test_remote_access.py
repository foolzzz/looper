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
    assert params["fp"] == [fp]
    assert "alt" not in params
    assert direct_only["cert_sha256"] == fp
    assert [ep["kind"] for ep in direct_only["endpoints"]] == ["direct_lan"]

    # Mode "relay" rejected when Relay is disabled.
    with pytest.raises(ValueError, match="relay"):
        ctrl.build_pairing_uri("code-1", mode="relay")

    # Enable Relay (without starting network client by setting state directly via persisted config).
    ctrl._relay_enabled = True
    ctrl._relay_public_url = "https://alice-mac.example.test"

    # Mode "both": Direct LAN primary + Relay alt + fp.
    dual = ctrl.build_pairing_uri("code-2", mode="both")
    dual_params = urllib.parse.parse_qs(urllib.parse.urlsplit(dual["pairing_uri"]).query)
    assert dual_params["url"] == ["https://192.168.1.50:8767"]
    assert dual_params["alt"] == ["https://alice-mac.example.test"]
    assert dual_params["fp"] == [fp]
    assert [ep["kind"] for ep in dual["endpoints"]] == ["direct_lan", "relay"]

    # Mode "direct": only direct LAN + fp, no Relay alt.
    only_dir = ctrl.build_pairing_uri("code-3", mode="direct")
    dir_params = urllib.parse.parse_qs(urllib.parse.urlsplit(only_dir["pairing_uri"]).query)
    assert dir_params["url"] == ["https://192.168.1.50:8767"]
    assert "alt" not in dir_params
    assert dir_params["fp"] == [fp]

    # Mode "relay": only Relay URL, NO self-signed fp (Relay uses standard CA HTTPS).
    only_rly = ctrl.build_pairing_uri("code-4", mode="relay")
    rly_params = urllib.parse.parse_qs(urllib.parse.urlsplit(only_rly["pairing_uri"]).query)
    assert rly_params["url"] == ["https://alice-mac.example.test"]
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

        # 3. Private LAN plaintext HTTP is rejected by default (allow_private_lan_http=False).
        st, _, err = await _send(server, "GET /api/v1/whoami", _bearer(full_dev_token), peer="192.168.1.99")
        assert st == 403 and err["error"]["details"]["reason"] == "https_required"

        # 4. Operator enables allow_private_lan_http via v1 API.
        st, _, body = await _send(
            server,
            "POST /api/v1/remote_access/configure_direct",
            _bearer(TOKEN),
            json.dumps({"allow_private_lan_http": True, "bonjour_enabled": False}),
        )
        assert st == 200, body
        assert body["result"]["direct"]["allow_private_lan_http"] is True

        # 5. Private LAN peer with looper_dev_ is now ALLOWED; public IP is STILL 403; operator-token is STILL 401!
        st, _, who = await _send(server, "GET /api/v1/whoami", _bearer(full_dev_token), peer="192.168.1.99")
        assert st == 200 and who["status"] == "ok"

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
        assert [ep["url"] for ep in res["endpoints"]] == [
            "https://192.168.1.50:8767",
            "https://lab-mac.example.test",
        ]
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(res["pairing_uri"]).query)
        assert q["url"] == ["https://192.168.1.50:8767"]
        assert q["alt"] == ["https://lab-mac.example.test"]
        assert q["fp"] == [fp]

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
