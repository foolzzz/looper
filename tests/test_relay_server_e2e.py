"""End-to-end integration tests for ``RelayServer`` + ``RelayClient`` + real local HTTP/SSE upstreams."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import h11
import httpx
import pytest
import websockets.asyncio.client
import websockets.exceptions

from looper.agents import mobile_auth, operator_auth, request_guard
from looper.relay.client import RelayClient, RelayClientConfig, RelayEnrollError, enroll_remote
from looper.relay.protocol import (
    WS_CLOSE_SUPERSEDED,
    generate_relay_token,
    hash_secret,
)
from looper.relay.server import RelayServer, RelayServerConfig
from looper.relay.state import RelayStateStore
from tests.time_scale_support import time_scale

DOMAIN = "relay-test.example"
CONTROL_HOST = f"relay.{DOMAIN}"


class _LocalHTTPUpstream:
    """Minimal real HTTP/1.1 asyncio test upstream supporting chunked/SSE streaming & auth checks."""

    def __init__(
        self,
        handler: Callable[[str, str, dict[str, str], bytes, str, asyncio.StreamWriter, h11.Connection], Awaitable[None]],
    ) -> None:
        self._handler = handler
        self._server: asyncio.AbstractServer | None = None
        self.port: int = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._on_conn, host="127.0.0.1", port=0)
        self.port = int(self._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _on_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        peer_ip = str(peer[0]) if peer else ""
        conn = h11.Connection(h11.SERVER)
        try:
            req: h11.Request | None = None
            body = bytearray()
            while True:
                ev = conn.next_event()
                if ev is h11.NEED_DATA:
                    data = await reader.read(65536)
                    conn.receive_data(data)
                    if not data:
                        return
                elif isinstance(ev, h11.Request):
                    req = ev
                elif isinstance(ev, h11.Data):
                    body.extend(ev.data)
                elif isinstance(ev, h11.EndOfMessage):
                    break
                else:
                    return
            assert req is not None
            method = req.method.decode("ascii")
            target = req.target.decode("latin-1")
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in req.headers}
            await self._handler(method, target, headers, bytes(body), peer_ip, writer, conn)
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            if not writer.is_closing():
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass


async def _send_upstream_json(
    writer: asyncio.StreamWriter, conn: h11.Connection, status: int, payload: dict[str, Any]
) -> None:
    body = json.dumps(payload).encode("utf-8")
    writer.write(
        conn.send(
            h11.Response(
                status_code=status,
                headers=[
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"connection", b"close"),
                ],
            )
        )
    )
    writer.write(conn.send(h11.Data(data=body)))
    writer.write(conn.send(h11.EndOfMessage()))
    await writer.drain()


def _make_client_config(
    *,
    relay_port: int,
    slug: str,
    token: str,
    local_port: int,
    extra_headers: dict[str, str] | None = None,
) -> RelayClientConfig:
    return RelayClientConfig(
        relay_url=f"ws://{CONTROL_HOST}/v1/tunnel",
        slug=slug,
        token=token,
        local_port=local_port,
        connect_host="127.0.0.1",
        connect_port=relay_port,
        extra_headers=extra_headers or {"X-Forwarded-Proto": "https"},
        backoff_initial_s=0.05,
        backoff_max_s=0.2,
        auth_failed_backoff_s=60.0,
    )


def test_enroll_tls_allow_rate_limit_and_healthz(tmp_path: Path):
    async def scenario() -> None:
        state = RelayStateStore.open_volume(tmp_path / "data")
        join_secret = state.consume_initial_join_secret()
        assert join_secret is not None

        server = RelayServer(
            RelayServerConfig(
                domain=DOMAIN,
                listen_host="127.0.0.1",
                listen_port=0,
                enroll_rate_limit_max=4,
                enroll_rate_limit_window_s=60.0,
            ),
            state,
        )
        await server.start()
        try:
            base = f"http://127.0.0.1:{server.bound_port}"
            async with httpx.AsyncClient(base_url=base, trust_env=False) as http:
                # Healthz on loopback
                hz = await http.get("/_relay/healthz", headers={"Host": CONTROL_HOST})
                assert hz.status_code == 200
                hz_data = hz.json()
                assert hz_data["ok"] is True
                assert hz_data["mode"] == "volume"
                assert hz_data["active_tunnels"] == 0
                assert hz_data["active_streams"] == 0
                assert hz_data["uptime_s"] >= 0

                # On-Demand TLS ask: control host allowed, unknown slug denied, proxied ask denied
                assert (await http.get(f"/_relay/tls-allow?domain={CONTROL_HOST}")).status_code == 200
                assert (await http.get(f"/_relay/tls-allow?domain=alice-mac.{DOMAIN}")).status_code == 403
                assert (
                    await http.get(
                        f"/_relay/tls-allow?domain={CONTROL_HOST}",
                        headers={"X-Forwarded-For": "203.0.113.1"},
                    )
                ).status_code == 403

                # Plaintext enroll rejected when allow_insecure_http=False and X-Forwarded-Proto != https
                plain = await http.post(
                    "/v1/enroll",
                    headers={"Host": CONTROL_HOST},
                    json={"slug": "alice-mac", "join_secret": join_secret},
                )
                assert plain.status_code == 403
                assert plain.json()["error"] == "https_required"

                # Successful enrollment via enroll_remote helper
                enrolled = await enroll_remote(
                    base,
                    "alice-mac",
                    join_secret,
                    extra_headers={"Host": CONTROL_HOST, "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10"},
                )
                assert enrolled["slug"] == "alice-mac"
                assert enrolled["token"].startswith("looper_rly_")
                assert enrolled["public_url"] == f"https://alice-mac.{DOMAIN}"

                # Now tls-allow approves alice-mac
                assert (await http.get(f"/_relay/tls-allow?domain=alice-mac.{DOMAIN}")).status_code == 200

                # Duplicate slug returns 409 slug_taken (squatting prevention)
                with pytest.raises(RelayEnrollError) as exc_info:
                    await enroll_remote(
                        base,
                        "alice-mac",
                        join_secret,
                        extra_headers={
                            "Host": CONTROL_HOST,
                            "X-Forwarded-Proto": "https",
                            "X-Forwarded-For": "203.0.113.10",
                        },
                    )
                assert exc_info.value.status_code == 409
                assert exc_info.value.error_code == "slug_taken"

                # Wrong join_secret returns 401
                with pytest.raises(RelayEnrollError) as bad_sec:
                    await enroll_remote(
                        base,
                        "bob-mac",
                        "looper_join_wrong_secret_1234",
                        extra_headers={
                            "Host": CONTROL_HOST,
                            "X-Forwarded-Proto": "https",
                            "X-Forwarded-For": "203.0.113.10",
                        },
                    )
                assert bad_sec.value.status_code == 401

                # 4th attempt from same IP allowed (wrong secret), 5th triggers 429 rate_limited
                r4 = await http.post(
                    "/v1/enroll",
                    headers={"Host": CONTROL_HOST, "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10"},
                    json={"slug": "carol-mac", "join_secret": "wrong"},
                )
                assert r4.status_code == 401
                r5 = await http.post(
                    "/v1/enroll",
                    headers={"Host": CONTROL_HOST, "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10"},
                    json={"slug": "carol-mac", "join_secret": join_secret},
                )
                assert r5.status_code == 429
                assert r5.json()["error"] == "rate_limited"
                assert int(r5.headers["retry-after"]) >= 1

                # Revoking immediately causes tls-allow to reject
                await server.revoke_and_disconnect("alice-mac")
                assert (await http.get(f"/_relay/tls-allow?domain=alice-mac.{DOMAIN}")).status_code == 403
        finally:
            await server.stop()

    asyncio.run(scenario())


def test_static_yaml_hot_reload_and_generation_takeover(tmp_path: Path):
    async def scenario() -> None:
        token = generate_relay_token()
        yaml_path = tmp_path / "relay.yaml"
        yaml_path.write_text(
            f"""
domain: {DOMAIN}
tunnels:
  alice-mac:
    token_sha256: "{hash_secret(token)}"
    enabled: true
""",
            encoding="utf-8",
        )
        state = RelayStateStore.open_static_yaml(yaml_path)
        server = RelayServer(RelayServerConfig(domain=DOMAIN, listen_host="127.0.0.1", listen_port=0), state)

        async def ok_handler(method, target, headers, body, peer_ip, writer, conn):
            await _send_upstream_json(writer, conn, 200, {"ok": True, "path": target})

        upstream = _LocalHTTPUpstream(ok_handler)
        await upstream.start()
        await server.start()
        client: RelayClient | None = None
        try:
            base = f"http://127.0.0.1:{server.bound_port}"
            async with httpx.AsyncClient(base_url=base, trust_env=False) as http:
                # Static mode disables /v1/enroll
                dis = await http.post(
                    "/v1/enroll",
                    headers={"Host": CONTROL_HOST, "X-Forwarded-Proto": "https"},
                    json={"slug": "bob-mac", "join_secret": "anything"},
                )
                assert dis.status_code == 403
                assert dis.json()["error"] == "enroll_disabled"

                # Offline slug returns 503 tunnel_offline with no internal headers
                off = await http.get("/ping", headers={"Host": f"alice-mac.{DOMAIN}", "X-Forwarded-Proto": "https"})
                assert off.status_code == 503
                assert off.json() == {"error": "tunnel_offline", "slug": "alice-mac"}
                assert "server" not in off.headers

            # Connect first raw WebSocket session (generation 1)
            ws1 = await websockets.asyncio.client.connect(
                f"ws://{CONTROL_HOST}/v1/tunnel",
                host="127.0.0.1",
                port=server.bound_port,
                proxy=None,
                compression=None,
                additional_headers={
                    "Authorization": f"Bearer {token}",
                    "X-Looper-Relay-Slug": "alice-mac",
                    "X-Forwarded-Proto": "https",
                },
            )
            hello1 = json.loads(await ws1.recv())
            assert hello1["type"] == "hello" and hello1["generation"] == 1
            assert server.tunnel_generation("alice-mac") == 1

            # Connect RelayClient (generation 2) -> supersedes ws1 with WS Close 4001!
            client = RelayClient(_make_client_config(relay_port=server.bound_port, slug="alice-mac", token=token, local_port=upstream.port))
            await client.start()
            assert await client.wait_connected(timeout=5.0)
            assert server.tunnel_generation("alice-mac") == 2

            with pytest.raises(websockets.exceptions.ConnectionClosed) as closed1:
                await asyncio.wait_for(ws1.recv(), timeout=3.0)
            assert closed1.value.rcvd is not None and closed1.value.rcvd.code == WS_CLOSE_SUPERSEDED

            # Verify status_snapshot contains no secret token
            snap = client.status_snapshot()
            assert snap["state"] == "connected"
            assert snap["public_url"] == f"https://alice-mac.{DOMAIN}"
            assert snap["connected_since"] is not None
            assert token not in json.dumps(snap)

            # Data request flows through generation 2 cleanly
            async with httpx.AsyncClient(base_url=base, trust_env=False) as http:
                ok = await http.get("/hello", headers={"Host": f"alice-mac.{DOMAIN}", "X-Forwarded-Proto": "https"})
                assert ok.status_code == 200
                assert ok.json() == {"ok": True, "path": "/hello"}

                # Hot reload YAML disabling alice-mac kicks live tunnel with 4002
                yaml_path.write_text(
                    f"""
domain: {DOMAIN}
tunnels:
  alice-mac:
    token_sha256: "{hash_secret(token)}"
    enabled: false
""",
                    encoding="utf-8",
                )
                kicked = await server.reload_state()
                assert kicked == 1

                # Wait briefly for client to process 4002 close -> auth_failed
                for _ in range(50):
                    if client.status_snapshot()["state"] == "auth_failed":
                        break
                    await asyncio.sleep(0.02)
                assert client.status_snapshot()["state"] == "auth_failed"
                assert client.status_snapshot()["last_error"] == "revoked"

                after = await http.get("/hello", headers={"Host": f"alice-mac.{DOMAIN}", "X-Forwarded-Proto": "https"})
                assert after.status_code == 503
                assert after.json() == {"error": "tunnel_offline", "slug": "alice-mac"}
        finally:
            if client is not None:
                await client.stop()
            await server.stop()
            await upstream.stop()

    asyncio.run(scenario())


def test_concurrent_streams_backpressure_and_413_limits(tmp_path: Path):
    async def scenario() -> None:
        state = RelayStateStore.open_volume(tmp_path / "data")
        join_secret = state.consume_initial_join_secret()
        assert join_secret is not None
        _, token = state.enroll("worker-1", join_secret)

        # Tight limits to exercise 413, max_streams, and stream_window backpressure quickly.
        server = RelayServer(
            RelayServerConfig(
                domain=DOMAIN,
                listen_host="127.0.0.1",
                listen_port=0,
                max_streams_per_tunnel=4,
                max_body_bytes=128 * 1024,
                stream_window_bytes=32 * 1024,
            ),
            state,
        )

        gate = asyncio.Event()

        async def echo_handler(method, target, headers, body, peer_ip, writer, conn):
            if target.startswith("/slow"):
                await gate.wait()
                await _send_upstream_json(writer, conn, 200, {"target": target})
                return
            if target == "/big-download":
                # 160 KiB > 32 KiB stream_window_bytes -> forces multiple stream_window acks!
                big = b"A" * (160 * 1024)
                writer.write(
                    conn.send(
                        h11.Response(
                            status_code=200,
                            headers=[
                                (b"content-type", b"application/octet-stream"),
                                (b"content-length", str(len(big)).encode("ascii")),
                                (b"connection", b"close"),
                            ],
                        )
                    )
                )
                writer.write(conn.send(h11.Data(data=big)))
                writer.write(conn.send(h11.EndOfMessage()))
                await writer.drain()
                return
            await _send_upstream_json(writer, conn, 200, {"method": method, "target": target, "len": len(body)})

        upstream = _LocalHTTPUpstream(echo_handler)
        await upstream.start()
        await server.start()
        client = RelayClient(_make_client_config(relay_port=server.bound_port, slug="worker-1", token=token, local_port=upstream.port))
        await client.start()
        try:
            assert await client.wait_connected(timeout=5.0)
            base = f"http://127.0.0.1:{server.bound_port}"
            data_headers = {"Host": f"worker-1.{DOMAIN}", "X-Forwarded-Proto": "https"}

            async with httpx.AsyncClient(base_url=base, trust_env=False) as http:
                # 1. Oversized Content-Length -> eager 413
                r413 = await http.post("/upload", headers=data_headers, content=b"x" * (128 * 1024 + 1))
                assert r413.status_code == 413
                assert r413.json()["error"] == "payload_too_large"

                # 2. Oversized chunked request body -> mid-stream 413
                async def oversized_chunks():
                    for _ in range(5):
                        yield b"y" * (32 * 1024)

                r413_chunked = await http.post("/upload", headers=data_headers, content=oversized_chunks())
                assert r413_chunked.status_code == 413

                # 3. Large upload + download exceeding stream_window_bytes (exercises backpressure acks)
                r_up = await http.post("/upload", headers=data_headers, content=b"z" * (96 * 1024))
                assert r_up.status_code == 200
                assert r_up.json()["len"] == 96 * 1024

                r_down = await http.get("/big-download", headers=data_headers)
                assert r_down.status_code == 200
                assert len(r_down.content) == 160 * 1024

                # 4. Concurrent multi-stream + max_streams_per_tunnel enforcement
                slow_tasks = [
                    asyncio.create_task(http.get(f"/slow/{i}", headers=data_headers)) for i in range(4)
                ]
                deadline = time.monotonic() + 5.0 * time_scale()
                while time.monotonic() < deadline and server.active_streams < 4:
                    await asyncio.sleep(0.02)
                assert server.active_streams == 4

                r_overflow = await http.get("/overflow", headers=data_headers)
                assert r_overflow.status_code == 503
                assert r_overflow.json()["error"] == "too_many_streams"

                gate.set()
                results = await asyncio.gather(*slow_tasks)
                assert [r.status_code for r in results] == [200, 200, 200, 200]
                assert {r.json()["target"] for r in results} == {f"/slow/{i}" for i in range(4)}
        finally:
            gate.set()
            await client.stop()
            await server.stop()
            await upstream.stop()

    asyncio.run(scenario())


def test_sse_zero_buffering_and_disconnect_cancels_upstream(tmp_path: Path):
    async def scenario() -> None:
        state = RelayStateStore.open_volume(tmp_path / "data")
        join_secret = state.consume_initial_join_secret()
        assert join_secret is not None
        _, token = state.enroll("sse-mac", join_secret)

        server = RelayServer(RelayServerConfig(domain=DOMAIN, listen_host="127.0.0.1", listen_port=0), state)

        allow_second_event = asyncio.Event()
        upstream_disconnected = asyncio.Event()

        async def sse_handler(method, target, headers, body, peer_ip, writer, conn):
            writer.write(
                conn.send(
                    h11.Response(
                        status_code=200,
                        headers=[
                            (b"content-type", b"text/event-stream"),
                            (b"cache-control", b"no-cache"),
                            (b"transfer-encoding", b"chunked"),
                        ],
                    )
                )
            )
            writer.write(conn.send(h11.Data(data=b"id: 1\ndata: first-frame\n\n")))
            await writer.drain()

            # Do NOT send second frame until the external client has ALREADY received frame 1!
            await allow_second_event.wait()
            writer.write(conn.send(h11.Data(data=b"id: 2\ndata: second-frame\n\n")))
            await writer.drain()

            # Wait for client disconnect via periodic heartbeats / write detection or EOF
            try:
                while True:
                    await asyncio.sleep(0.05)
                    writer.write(conn.send(h11.Data(data=b": keepalive\n\n")))
                    await writer.drain()
            except (ConnectionError, OSError):
                upstream_disconnected.set()

        upstream = _LocalHTTPUpstream(sse_handler)
        await upstream.start()
        await server.start()
        client = RelayClient(_make_client_config(relay_port=server.bound_port, slug="sse-mac", token=token, local_port=upstream.port))
        await client.start()
        try:
            assert await client.wait_connected(timeout=5.0)

            reader, writer = await asyncio.open_connection("127.0.0.1", server.bound_port)
            raw_req = (
                f"GET /api/mobile/events HTTP/1.1\r\n"
                f"Host: sse-mac.{DOMAIN}\r\n"
                f"X-Forwarded-Proto: https\r\n"
                f"Accept: text/event-stream\r\n"
                f"\r\n"
            ).encode("ascii")
            writer.write(raw_req)
            await writer.drain()

            # Frame 1 MUST arrive immediately without waiting for frame 2 or stream end!
            buf = b""
            while b"data: first-frame\n\n" not in buf:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=3.0)
                assert chunk, "connection closed before first SSE event"
                buf += chunk
            assert b"HTTP/1.1 200" in buf
            assert b"text/event-stream" in buf.lower()
            assert b"second-frame" not in buf

            # Release frame 2 and confirm immediate delivery
            allow_second_event.set()
            while b"data: second-frame\n\n" not in buf:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=3.0)
                assert chunk
                buf += chunk

            # External client disconnects abruptly -> Relay MUST send stream_cancel -> upstream closes promptly!
            writer.close()
            await writer.wait_closed()

            await asyncio.wait_for(upstream_disconnected.wait(), timeout=3.0)
            for _ in range(50):
                if server.active_streams == 0 and client.status_snapshot()["active_streams"] == 0:
                    break
                await asyncio.sleep(0.02)
            assert server.active_streams == 0
            assert client.status_snapshot()["active_streams"] == 0
        finally:
            await client.stop()
            await server.stop()
            await upstream.stop()

    asyncio.run(scenario())


def test_real_mobile_auth_and_operator_auth_boundaries_through_relay(tmp_path: Path):
    """Verify real ``operator_auth`` blocks ``operator-token`` while ``mobile_auth`` allows ``looper_dev_``."""

    async def scenario() -> None:
        state = RelayStateStore.open_volume(tmp_path / "data")
        join_secret = state.consume_initial_join_secret()
        assert join_secret is not None
        _, token = state.enroll("mac-auth", join_secret)

        # Enable --allow-insecure-http on loopback so we can ALSO verify plaintext http is blocked by mobile_auth.
        server = RelayServer(
            RelayServerConfig(
                domain=DOMAIN,
                listen_host="127.0.0.1",
                listen_port=0,
                allow_insecure_http=True,
            ),
            state,
        )

        operator_secret = "op_secret_token_for_boundary_check_1234567890"
        device_secret = "looper_dev_paired_device_token_1234567890"

        async def real_auth_upstream(method, target, headers, body, peer_ip, writer, conn):
            # 1. Exact request_guard check as in looper serve (bind_host="127.0.0.1")
            guard_err = request_guard.refusal(headers, bind_host="127.0.0.1")
            if guard_err is not None:
                await _send_upstream_json(writer, conn, 403, {"error": "request_guard", "detail": guard_err})
                return

            # 2. Exact operator_auth check: operator-token MUST fail NOT_LOCAL when proxied through Relay!
            if operator_auth.is_operator(headers, token=operator_secret):
                if not operator_auth.direct_local(headers, peer_host=peer_ip, bind_host="127.0.0.1"):
                    await _send_upstream_json(writer, conn, 403, {"error": "not_local", "detail": operator_auth.NOT_LOCAL})
                    return
                await _send_upstream_json(writer, conn, 200, {"auth": "operator"})
                return

            # 3. Exact mobile_auth check: looper_dev_ requires is_mobile_transport_allowed == True!
            if mobile_auth.is_device_bearer(headers):
                if not mobile_auth.is_mobile_transport_allowed(headers, peer_host=peer_ip):
                    await _send_upstream_json(writer, conn, 403, {"error": "https_required"})
                    return
                if operator_auth.bearer(headers) != device_secret:
                    await _send_upstream_json(writer, conn, 401, {"error": "invalid_device_token"})
                    return
                await _send_upstream_json(
                    writer,
                    conn,
                    200,
                    {
                        "auth": "mobile_device",
                        "forwarded_host": headers.get("x-forwarded-host"),
                        "forwarded_proto": headers.get("x-forwarded-proto"),
                        "client_ip": mobile_auth.client_ip_hint(headers, peer_host=peer_ip),
                    },
                )
                return

            await _send_upstream_json(writer, conn, 401, {"error": "unauthorized"})

        upstream = _LocalHTTPUpstream(real_auth_upstream)
        await upstream.start()
        await server.start()
        client = RelayClient(_make_client_config(relay_port=server.bound_port, slug="mac-auth", token=token, local_port=upstream.port))
        await client.start()
        try:
            assert await client.wait_connected(timeout=5.0)
            base = f"http://127.0.0.1:{server.bound_port}"

            async with httpx.AsyncClient(base_url=base, trust_env=False) as http:
                # A. operator-token sent via Relay HTTPS -> MUST be blocked with 403 NOT_LOCAL!
                r_op = await http.get(
                    "/api/v1/system/status",
                    headers={
                        "Host": f"mac-auth.{DOMAIN}",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-For": "203.0.113.55",
                        "Authorization": f"Bearer {operator_secret}",
                    },
                )
                assert r_op.status_code == 403
                assert r_op.json()["error"] == "not_local"

                # B. looper_dev_ token sent via Relay HTTPS -> MUST succeed!
                r_dev = await http.get(
                    "/api/mobile/bootstrap",
                    headers={
                        "Host": f"mac-auth.{DOMAIN}",
                        "X-Forwarded-Proto": "https",
                        "X-Forwarded-For": "203.0.113.55",
                        "Authorization": f"Bearer {device_secret}",
                    },
                )
                assert r_dev.status_code == 200
                data = r_dev.json()
                assert data["auth"] == "mobile_device"
                assert data["forwarded_host"] == f"mac-auth.{DOMAIN}"
                assert data["forwarded_proto"] == "https"
                assert data["client_ip"] == "203.0.113.55"

                # C. looper_dev_ token sent via Relay plaintext HTTP (without X-Forwarded-Proto: https)
                #    -> mobile_auth.is_mobile_transport_allowed MUST reject with 403 https_required!
                r_plain = await http.get(
                    "/api/mobile/bootstrap",
                    headers={
                        "Host": f"mac-auth.{DOMAIN}",
                        "Authorization": f"Bearer {device_secret}",
                    },
                )
                assert r_plain.status_code == 403
                assert r_plain.json()["error"] == "https_required"
        finally:
            await client.stop()
            await server.stop()
            await upstream.stop()

    asyncio.run(scenario())


def test_client_enters_auth_failed_on_401_handshake(tmp_path: Path):
    async def scenario() -> None:
        state = RelayStateStore.open_volume(tmp_path / "data")
        server = RelayServer(RelayServerConfig(domain=DOMAIN, listen_host="127.0.0.1", listen_port=0), state)
        await server.start()
        client = RelayClient(
            _make_client_config(
                relay_port=server.bound_port,
                slug="unknown-mac",
                token="looper_rly_invalid_token_1234567890",
                local_port=8767,
            )
        )
        await client.start()
        try:
            deadline = time.monotonic() + 5.0 * time_scale()
            while time.monotonic() < deadline and client.status_snapshot()["state"] != "auth_failed":
                await asyncio.sleep(0.02)
            snap = client.status_snapshot()
            assert snap["state"] == "auth_failed"
            assert snap["last_error"] == "http_401"
            assert snap["reconnect_count"] >= 1
        finally:
            await client.stop()
            await server.stop()

    asyncio.run(scenario())


def test_native_tls_https_long_connection_custom_path_and_sse_streaming(tmp_path: Path):
    """Native TLS RelayServer with custom --base-path, single-host /s/<slug>/* routing,
    pure HTTPS long-connection tunnel (GET /stream + POST /send), SSE streaming, and revocation."""
    import time

    from looper.agents import direct_tls

    async def scenario() -> None:
        tls_dir = tmp_path / "tls"
        tls_dir.mkdir()
        tls_cfg = direct_tls.prepare_tls(runtime_root=tls_dir, tls_self_signed=True)
        assert tls_cfg.ssl_context is not None

        state = RelayStateStore.open_volume(tmp_path / "data")
        join_secret = state.consume_initial_join_secret()
        assert join_secret is not None

        custom_base = "/_apps/looper-relay"
        single_host = "gateway.example.test"
        server = RelayServer(
            RelayServerConfig(
                domain=single_host,
                control_host=single_host,
                base_path=custom_base,
                listen_host="127.0.0.1",
                listen_port=0,
                ssl_context=tls_cfg.ssl_context,
                http_keepalive_s=1.0,
            ),
            state,
        )

        async def upstream_handler(
            method: str,
            target: str,
            headers: dict[str, str],
            body: bytes,
            peer_ip: str,
            writer: asyncio.StreamWriter,
            conn: h11.Connection,
        ) -> None:
            if target.startswith("/api/echo"):
                await _send_upstream_json(
                    writer,
                    conn,
                    200,
                    {
                        "method": method,
                        "target": target,
                        "body": body.decode("utf-8"),
                        "forwarded_proto": headers.get("x-forwarded-proto"),
                        "device_token": headers.get("x-looper-device-token"),
                        "relay_token_leaked": "x-looper-relay-token" in headers,
                    },
                )
                return
            if target == "/api/sse":
                writer.write(
                    conn.send(
                        h11.Response(
                            status_code=200,
                            headers=[
                                (b"content-type", b"text/event-stream"),
                                (b"cache-control", b"no-cache"),
                                (b"transfer-encoding", b"chunked"),
                            ],
                        )
                    )
                )
                await writer.drain()
                for idx in range(3):
                    chunk = f"data: tick-{idx}\n\n".encode("utf-8")
                    writer.write(conn.send(h11.Data(data=chunk)))
                    await writer.drain()
                    await asyncio.sleep(0.05)
                writer.write(conn.send(h11.EndOfMessage()))
                await writer.drain()
                return
            await _send_upstream_json(writer, conn, 404, {"error": "not_found"})

        upstream = _LocalHTTPUpstream(upstream_handler)
        await upstream.start()
        await server.start()
        try:
            # 1. Native HTTPS enroll over self-signed TLS without X-Forwarded-Proto header!
            enroll_base = f"https://127.0.0.1:{server.bound_port}{custom_base}/v1/tunnel"
            enrolled = await enroll_remote(
                enroll_base,
                "studio-mac",
                join_secret,
                extra_headers={"Host": single_host},
                verify=False,
            )
            token = enrolled["token"]
            assert enrolled["public_url"] == f"https://{single_host}{custom_base}/s/studio-mac"
            assert enrolled["http_tunnel_url"] == f"https://{single_host}{custom_base}/v1/tunnel"

            # 2. Connect RelayClient using pure HTTPS long-connection transport + custom Authorization gateway token!
            client = RelayClient(
                RelayClientConfig(
                    relay_url=f"https://{single_host}{custom_base}/v1/tunnel",
                    slug="studio-mac",
                    token=token,
                    local_port=upstream.port,
                    transport="https",
                    relay_verify=False,
                    connect_host="127.0.0.1",
                    connect_port=server.bound_port,
                    extra_headers={"Authorization": "Bearer outer_gateway_token_123"},
                    backoff_initial_s=0.05,
                    backoff_max_s=0.2,
                )
            )
            await client.start()
            try:
                assert await client.wait_connected(timeout=5.0) is True
                snap = client.status_snapshot()
                assert snap["state"] == "connected"
                assert snap["active_transport"] == "https"
                assert snap["public_url"] == f"https://{single_host}{custom_base}/s/studio-mac"

                async with httpx.AsyncClient(
                    base_url=f"https://127.0.0.1:{server.bound_port}",
                    verify=False,
                    trust_env=False,
                ) as http:
                    # 3. Single-host path-based data request strips /_apps/looper-relay/s/studio-mac & preserves query!
                    resp = await http.post(
                        f"{custom_base}/s/studio-mac/api/echo?foo=bar",
                        headers={
                            "Host": single_host,
                            "Authorization": "Bearer outer_gateway_token_123",
                            "X-Looper-Device-Token": "looper_dev_demo_token_xyz",
                        },
                        content=b"hello-https-tunnel",
                    )
                    assert resp.status_code == 200, resp.text
                    payload = resp.json()
                    assert payload["method"] == "POST"
                    assert payload["target"] == "/api/echo?foo=bar"
                    assert payload["body"] == "hello-https-tunnel"
                    assert payload["forwarded_proto"] == "https"
                    assert payload["device_token"] == "looper_dev_demo_token_xyz"
                    assert payload["relay_token_leaked"] is False

                    # 4. Real-time SSE streaming over HTTPS long-connection tunnel (zero buffering).
                    seen: list[tuple[str, float]] = []
                    t0 = time.monotonic()
                    async with http.stream(
                        "GET",
                        f"{custom_base}/s/studio-mac/api/sse",
                        headers={"Host": single_host},
                    ) as sse_resp:
                        assert sse_resp.status_code == 200
                        async for line in sse_resp.aiter_lines():
                            if line.startswith("data: "):
                                seen.append((line[6:], time.monotonic() - t0))
                    assert [item[0] for item in seen] == ["tick-0", "tick-1", "tick-2"]
                    assert seen[0][1] < 0.5

                # 5. Revoke kicks HTTP SSE tunnel immediately and moves client to auth_failed.
                await server.revoke_and_disconnect("studio-mac")
                deadline = time.monotonic() + 5.0 * time_scale()
                while time.monotonic() < deadline and client.status_snapshot()["state"] != "auth_failed":
                    await asyncio.sleep(0.02)
                assert client.status_snapshot()["state"] == "auth_failed"
            finally:
                await client.stop()
        finally:
            await server.stop()
            await upstream.stop()

    asyncio.run(scenario())


def test_auto_transport_falls_back_to_https_when_gateway_blocks_ws_upgrade(tmp_path: Path):
    """Simulate a corporate gateway that swallows Upgrade: websocket with 200 HTML while forwarding HTTPS /stream & /send."""

    async def scenario() -> None:
        state = RelayStateStore.open_volume(tmp_path / "data")
        join_secret = state.consume_initial_join_secret()
        assert join_secret is not None
        _, token = state.enroll("box-mac", join_secret)

        single_host = "proxy.example.test"
        base_path = "/gw/relay"
        server = RelayServer(
            RelayServerConfig(
                domain=single_host,
                control_host=single_host,
                base_path=base_path,
                default_slug="box-mac",
                listen_host="127.0.0.1",
                listen_port=0,
            ),
            state,
        )

        async def upstream_handler(
            method: str,
            target: str,
            headers: dict[str, str],
            body: bytes,
            peer_ip: str,
            writer: asyncio.StreamWriter,
            conn: h11.Connection,
        ) -> None:
            await _send_upstream_json(writer, conn, 200, {"ok": True, "path": target})

        upstream = _LocalHTTPUpstream(upstream_handler)
        await upstream.start()
        await server.start()

        # Lightweight TCP proxy that returns 200 text/html on Upgrade: websocket,
        # and forwards all plain HTTP/HTTPS requests transparently to RelayServer!
        ws_blocks = 0

        async def proxy_conn(c_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter) -> None:
            nonlocal ws_blocks
            buf = bytearray()
            try:
                while b"\r\n\r\n" not in buf:
                    chunk = await c_reader.read(8192)
                    if not chunk:
                        return
                    buf.extend(chunk)
                if b"upgrade: websocket" in bytes(buf).lower():
                    ws_blocks += 1
                    html = b"<html><body>WebSocket blocked by gateway</body></html>"
                    c_writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: "
                        + str(len(html)).encode()
                        + b"\r\nConnection: close\r\n\r\n"
                        + html
                    )
                    await c_writer.drain()
                    return
                u_reader, u_writer = await asyncio.open_connection("127.0.0.1", server.bound_port)
                u_writer.write(bytes(buf))
                await u_writer.drain()

                async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                    try:
                        while True:
                            data = await src.read(65536)
                            if not data:
                                break
                            dst.write(data)
                            await dst.drain()
                    except Exception:
                        pass
                    finally:
                        try:
                            dst.close()
                        except Exception:
                            pass

                await asyncio.gather(_pipe(c_reader, u_writer), _pipe(u_reader, c_writer))
            finally:
                try:
                    c_writer.close()
                except Exception:
                    pass

        proxy = await asyncio.start_server(proxy_conn, "127.0.0.1", 0)
        proxy_port = int(proxy.sockets[0].getsockname()[1])

        client = RelayClient(
            RelayClientConfig(
                relay_url=f"ws://{single_host}{base_path}/v1/tunnel",
                slug="box-mac",
                token=token,
                local_port=upstream.port,
                transport="auto",
                connect_host="127.0.0.1",
                connect_port=proxy_port,
                extra_headers={"X-Forwarded-Proto": "https"},
                backoff_initial_s=0.05,
                backoff_max_s=0.2,
            )
        )
        await client.start()
        try:
            assert await client.wait_connected(timeout=5.0) is True
            assert ws_blocks == 1
            snap = client.status_snapshot()
            assert snap["state"] == "connected"
            assert snap["active_transport"] == "https"
            # default_slug advertises <base_path> directly!
            assert snap["public_url"] == f"https://{single_host}{base_path}"

            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{proxy_port}", trust_env=False) as http:
                r = await http.get(
                    f"{base_path}/api/mobile/ping",
                    headers={"Host": single_host, "X-Forwarded-Proto": "https"},
                )
                assert r.status_code == 200, r.text
                assert r.json() == {"ok": True, "path": "/api/mobile/ping"}
        finally:
            await client.stop()
            proxy.close()
            await proxy.wait_closed()
            await server.stop()
            await upstream.stop()

    asyncio.run(scenario())


def test_auto_transport_falls_back_to_https_when_waf_rejects_client_ws_frames(tmp_path: Path):
    """Simulate an L7 WAF proxy that completes WS 101 + server hello, then rejects client WS frames
    with a WAF JSON error frame + CLOSE 1000 while forwarding HTTPS /stream and /send normally."""
    import websockets.frames

    async def scenario() -> None:
        state = RelayStateStore.open_volume(tmp_path / "data")
        join_secret = state.consume_initial_join_secret()
        assert join_secret is not None
        _, token = state.enroll("waf-mac", join_secret)

        single_host = "waf.example.test"
        base_path = "/apps/looper-relay"
        server = RelayServer(
            RelayServerConfig(
                domain=single_host,
                control_host=single_host,
                base_path=base_path,
                listen_host="127.0.0.1",
                listen_port=0,
            ),
            state,
        )

        async def upstream_handler(
            method: str,
            target: str,
            headers: dict[str, str],
            body: bytes,
            peer_ip: str,
            writer: asyncio.StreamWriter,
            conn: h11.Connection,
        ) -> None:
            await _send_upstream_json(writer, conn, 200, {"ok": True, "path": target})

        upstream = _LocalHTTPUpstream(upstream_handler)
        await upstream.start()
        await server.start()

        ws_frame_blocks = 0

        async def waf_proxy_conn(c_reader: asyncio.StreamReader, c_writer: asyncio.StreamWriter) -> None:
            nonlocal ws_frame_blocks
            buf = bytearray()
            try:
                while b"\r\n\r\n" not in buf:
                    chunk = await c_reader.read(8192)
                    if not chunk:
                        return
                    buf.extend(chunk)
                u_reader, u_writer = await asyncio.open_connection("127.0.0.1", server.bound_port)
                u_writer.write(bytes(buf))
                await u_writer.drain()

                if b"upgrade: websocket" in bytes(buf).lower():
                    # Forward server 101 handshake + server hello frame to client, then block the first
                    # client->server WebSocket frame with a WAF JSON text frame + CLOSE 1000.
                    srv_buf = bytearray()
                    while b"\r\n\r\n" not in srv_buf:
                        chunk = await u_reader.read(8192)
                        if not chunk:
                            return
                        srv_buf.extend(chunk)
                    c_writer.write(bytes(srv_buf))
                    await c_writer.drain()
                    # Also forward server's hello WS frame if not already in srv_buf.
                    sep_idx = srv_buf.index(b"\r\n\r\n") + 4
                    if len(srv_buf) == sep_idx:
                        hello_chunk = await u_reader.read(8192)
                        if hello_chunk:
                            c_writer.write(hello_chunk)
                            await c_writer.drain()
                    # Wait for the client's first WS frame (the auto-mode probe), then inject WAF rejection!
                    first_client_frame = await c_reader.read(4096)
                    if first_client_frame:
                        ws_frame_blocks += 1
                        waf_msg = websockets.frames.Frame(
                            websockets.frames.OP_TEXT,
                            b'{"Message":"request rejected by WAF: invalid JSON schema"}',
                        ).serialize(mask=False)
                        close_frame = websockets.frames.Frame(
                            websockets.frames.OP_CLOSE,
                            b"\x03\xe8disconnect",
                        ).serialize(mask=False)
                        c_writer.write(waf_msg + close_frame)
                        await c_writer.drain()
                    u_writer.close()
                    return

                async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
                    try:
                        while True:
                            data = await src.read(65536)
                            if not data:
                                break
                            dst.write(data)
                            await dst.drain()
                    except Exception:
                        pass
                    finally:
                        try:
                            dst.close()
                        except Exception:
                            pass

                await asyncio.gather(_pipe(c_reader, u_writer), _pipe(u_reader, c_writer))
            finally:
                try:
                    c_writer.close()
                except Exception:
                    pass

        proxy = await asyncio.start_server(waf_proxy_conn, "127.0.0.1", 0)
        proxy_port = int(proxy.sockets[0].getsockname()[1])

        # Also test base-URL-only (without /v1/tunnel suffix) auto-resolution through WAF!
        client = RelayClient(
            RelayClientConfig(
                relay_url=f"ws://{single_host}{base_path}",
                slug="waf-mac",
                token=token,
                local_port=upstream.port,
                transport="auto",
                connect_host="127.0.0.1",
                connect_port=proxy_port,
                extra_headers={"X-Forwarded-Proto": "https"},
                backoff_initial_s=0.05,
                backoff_max_s=0.2,
            )
        )
        await client.start()
        try:
            assert await client.wait_connected(timeout=5.0 * time_scale()) is True
            assert ws_frame_blocks == 1
            snap = client.status_snapshot()
            assert snap["state"] == "connected"
            assert snap["active_transport"] == "https"
            assert snap["reconnect_count"] == 0
            assert snap["public_url"] == f"https://{single_host}{base_path}/s/waf-mac"

            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{proxy_port}", trust_env=False) as http:
                r = await http.get(
                    f"{base_path}/s/waf-mac/api/mobile/ping",
                    headers={"Host": single_host, "X-Forwarded-Proto": "https"},
                )
                assert r.status_code == 200, r.text
                assert r.json() == {"ok": True, "path": "/api/mobile/ping"}
        finally:
            await client.stop()
            proxy.close()
            await proxy.wait_closed()
            await server.stop()
            await upstream.stop()

    asyncio.run(scenario())
