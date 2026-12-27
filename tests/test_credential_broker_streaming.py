"""Streaming SSE zero-buffering, multi-runtime protocol passthrough, UDS transport,
and host-side 401 OAuth refresh / 429 account rotation tests for Host Credential Broker.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any

import h11
import httpx
import pytest

from looper.agents.credential_broker import (
    HostCredentialBrokerServer,
    LeaseStore,
    UpstreamCredential,
    UpstreamCredentialResolver,
)


class _StandInUpstream:
    """Minimal h11 async HTTP server that records inbound headers and streams SSE chunks."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self._server: asyncio.Server | None = None
        self.port: int = 0
        self.requests: list[dict[str, Any]] = []

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self.port

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = h11.Connection(h11.SERVER)
        try:
            req: h11.Request | None = None
            body = bytearray()
            while True:
                ev = conn.next_event()
                if ev is h11.NEED_DATA:
                    data = await reader.read(65536)
                    if not data:
                        return
                    conn.receive_data(data)
                elif isinstance(ev, h11.Request):
                    req = ev
                elif isinstance(ev, h11.Data):
                    body.extend(ev.data)
                elif isinstance(ev, h11.EndOfMessage):
                    break
            assert req is not None
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in req.headers}
            record = {
                "method": req.method.decode("ascii"),
                "target": req.target.decode("latin-1"),
                "headers": headers,
                "body": bytes(body),
            }
            self.requests.append(record)
            await self._handler(record, conn, writer)
        finally:
            try:
                writer.close()
            except Exception:
                pass


def test_all_five_runtimes_zero_buffer_sse_streaming_and_header_injection(tmp_path):
    asyncio.run(_test_all_five_runtimes_zero_buffer_sse(tmp_path))


async def _test_all_five_runtimes_zero_buffer_sse(tmp_path):
    second_chunk_gate = asyncio.Event()
    chunk1_sent_at: list[float] = []

    async def sse_handler(record: dict[str, Any], conn: h11.Connection, writer: asyncio.StreamWriter) -> None:
        writer.write(
            conn.send(
                h11.Response(
                    status_code=200,
                    headers=[
                        (b"content-type", b"text/event-stream"),
                        (b"transfer-encoding", b"chunked"),
                        (b"connection", b"close"),
                    ],
                )
            )
        )
        chunk1_sent_at.append(time.monotonic())
        writer.write(conn.send(h11.Data(data=b"event: message_start\ndata: {\"chunk\":1}\n\n")))
        await writer.drain()
        # Wait until the downstream client confirms receipt of chunk 1 -> proves zero buffering!
        async with asyncio.timeout(5.0):
            await second_chunk_gate.wait()
        writer.write(conn.send(h11.Data(data=b"event: message_stop\ndata: {\"chunk\":2}\n\n")))
        writer.write(conn.send(h11.EndOfMessage()))
        await writer.drain()

    upstream = _StandInUpstream(sse_handler)
    port = await upstream.start()

    store = LeaseStore()
    resolver = UpstreamCredentialResolver()
    cases = [
        ("claude-code", "anthropic-messages", "api_key", "sk-ant-real-1", "/v1/messages", "x-api-key", "sk-ant-real-1"),
        ("codex", "openai-responses", "api_key", "sk-openai-real-2", "/v1/responses", "authorization", "Bearer sk-openai-real-2"),
        ("dsh", "anthropic-messages", "api_key", "sk-dsh-real-3", "/v1/messages", "x-api-key", "sk-dsh-real-3"),
        ("dsh", "openai-chat", "api_key", "sk-dsh-oa-4", "/v1/chat/completions", "authorization", "Bearer sk-dsh-oa-4"),
        ("agy", "openai-chat", "oauth", "ya29.real-agy-5", "/v1/models:stream", "authorization", "Bearer ya29.real-agy-5"),
        ("grok", "openai-responses", "oauth", "xai-real-6", "/v1/chat/completions", "authorization", "Bearer xai-real-6"),
    ]

    broker = HostCredentialBrokerServer(
        tmp_path,
        lease_store=store,
        resolver=resolver,
        listen_mode="loopback",
        allow_loopback_upstream=True,
    )
    await broker.start()
    try:
        async with httpx.AsyncClient(base_url=broker.loopback_url, trust_env=False) as client:
            for idx, (rt, proto, auth_kind, secret, path, expected_hdr, expected_val) in enumerate(cases):
                provider_id = f"prov_{idx}"
                resolver.register_credential(
                    UpstreamCredential(
                        auth_kind=auth_kind,
                        secret=secret,
                        provider_id=provider_id,
                        runtime_type=rt,
                        account_id=f"acct_{idx}" if auth_kind == "oauth" else None,
                    )
                )
                issued = await store.issue_lease(
                    run_id=f"run_{idx}",
                    session_key=f"sess_{idx}",
                    provider_id=provider_id,
                    runtime_type=rt,
                    allowed_upstream_host="127.0.0.1",
                    upstream_base_url=f"http://127.0.0.1:{port}",
                    protocol=proto,
                    auth_kind=auth_kind,
                    account_id=f"acct_{idx}" if auth_kind == "oauth" else None,
                )
                second_chunk_gate.clear()
                chunk1_sent_at.clear()

                received: list[bytes] = []
                async with client.stream(
                    "POST",
                    f"/r/{issued.lease.lease_id}{path}",
                    headers={
                        "x-api-key": issued.token,
                        "anthropic-version": "2023-06-01",
                        "anthropic-beta": "prompt-caching-2024-07-31",
                    },
                    json={"stream": True},
                ) as resp:
                    assert resp.status_code == 200
                    assert resp.headers.get("x-accel-buffering") == "no"
                    assert resp.headers.get("cache-control") == "no-cache"
                    async for raw in resp.aiter_raw():
                        if not raw:
                            continue
                        received.append(raw)
                        if b"\"chunk\":1" in b"".join(received) and not second_chunk_gate.is_set():
                            # Chunk 1 arrived while upstream is still blocked on second_chunk_gate!
                            latency_ms = (time.monotonic() - chunk1_sent_at[0]) * 1000.0
                            assert latency_ms < 250.0
                            second_chunk_gate.set()

                joined = b"".join(received)
                assert b"\"chunk\":1" in joined
                assert b"\"chunk\":2" in joined

                # Verify upstream saw real host credential and NEVER the child lcb_ token.
                last_req = upstream.requests[-1]
                assert last_req["headers"][expected_hdr] == expected_val
                assert issued.token not in json.dumps(last_req["headers"])
                if rt == "claude-code":
                    assert last_req["headers"]["anthropic-version"] == "2023-06-01"
                    assert last_req["headers"]["anthropic-beta"] == "prompt-caching-2024-07-31"
    finally:
        await broker.close()
        await upstream.close()


def test_401_oauth_single_flight_refresh_and_429_account_rotation(tmp_path):
    asyncio.run(_test_401_and_429(tmp_path))


async def _test_401_and_429(tmp_path):
    refresh_calls = 0
    rotate_calls = 0

    async def upstream_handler(record: dict[str, Any], conn: h11.Connection, writer: asyncio.StreamWriter) -> None:
        auth = record["headers"].get("authorization", "")
        if auth == "Bearer ya29.expired":
            body = b'{"error":"unauthorized"}'
            status = 401
        elif auth == "Bearer ya29.rate_limited":
            body = b'{"error":"rate_limited"}'
            status = 429
        elif auth in ("Bearer ya29.refreshed", "Bearer ya29.backup_acct"):
            body = json.dumps({"ok": True, "seen_auth": "redacted_in_test"}).encode("utf-8")
            status = 200
        else:
            body = b'{"error":"unexpected_auth"}'
            status = 403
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

    upstream = _StandInUpstream(upstream_handler)
    port = await upstream.start()

    async def fake_refresh(provider_id: str, account_id: str, runtime_type: str) -> UpstreamCredential:
        nonlocal refresh_calls
        refresh_calls += 1
        return UpstreamCredential(
            auth_kind="oauth",
            secret="ya29.refreshed",
            provider_id=provider_id,
            runtime_type=runtime_type,
            account_id=account_id,
        )

    async def fake_rotate(provider_id: str, runtime_type: str, failed_account_id: str | None) -> UpstreamCredential:
        nonlocal rotate_calls
        rotate_calls += 1
        return UpstreamCredential(
            auth_kind="oauth",
            secret="ya29.backup_acct",
            provider_id=provider_id,
            runtime_type=runtime_type,
            account_id="acct_backup_2",
        )

    store = LeaseStore()
    resolver = UpstreamCredentialResolver(refresh_fn=fake_refresh, rotate_fn=fake_rotate)
    resolver.register_credential(
        UpstreamCredential(
            auth_kind="oauth",
            secret="ya29.expired",
            provider_id="agy-login",
            runtime_type="agy",
            account_id="acct_1",
        )
    )
    resolver.register_credential(
        UpstreamCredential(
            auth_kind="oauth",
            secret="ya29.rate_limited",
            provider_id="codex-login",
            runtime_type="codex",
            account_id="acct_rl_1",
        )
    )

    broker = HostCredentialBrokerServer(
        tmp_path,
        lease_store=store,
        resolver=resolver,
        listen_mode="loopback",
        allow_loopback_upstream=True,
    )
    await broker.start()
    try:
        lease_401 = await store.issue_lease(
            run_id="run_401",
            session_key="sess_401",
            provider_id="agy-login",
            runtime_type="agy",
            allowed_upstream_host="127.0.0.1",
            upstream_base_url=f"http://127.0.0.1:{port}",
            protocol="openai-chat",
            auth_kind="oauth",
            account_id="acct_1",
        )
        lease_429 = await store.issue_lease(
            run_id="run_429",
            session_key="sess_429",
            provider_id="codex-login",
            runtime_type="codex",
            allowed_upstream_host="127.0.0.1",
            upstream_base_url=f"http://127.0.0.1:{port}",
            protocol="openai-responses",
            auth_kind="oauth",
            account_id="acct_rl_1",
        )

        async with httpx.AsyncClient(base_url=broker.loopback_url, trust_env=False) as client:
            # 1. 401 triggers host OAuth refresh & transparent retry
            r1 = await client.post(
                f"/r/{lease_401.lease.lease_id}/v1/generate",
                headers={"Authorization": f"Bearer {lease_401.token}"},
                json={"prompt": "hi"},
            )
            assert r1.status_code == 200
            assert r1.json()["ok"] is True
            assert refresh_calls == 1
            assert "ya29.expired" not in r1.text
            assert "ya29.refreshed" not in r1.text

            # 2. 429 triggers host multi-account rotation & transparent retry
            r2 = await client.post(
                f"/r/{lease_429.lease.lease_id}/v1/responses",
                headers={"Authorization": f"Bearer {lease_429.token}"},
                json={"input": "hi"},
            )
            assert r2.status_code == 200
            assert r2.json()["ok"] is True
            assert rotate_calls == 1
            assert lease_429.lease.account_id == "acct_backup_2"
            assert "ya29.backup_acct" not in r2.text

        audit_kinds = [ev["event_kind"] for ev in store.audit_log]
        assert "oauth_refreshed" in audit_kinds
        assert "account_rotated" in audit_kinds
        assert broker.stats["oauth_refreshes"] == 1
        assert broker.stats["account_rotations"] == 1
    finally:
        await broker.close()
        await upstream.close()


def test_uds_transport_permissions_and_healthz():
    asyncio.run(_test_uds_transport())


async def _test_uds_transport():
    # Use a short /tmp path so macOS AF_UNIX 104-byte limit is never exceeded.
    with tempfile.TemporaryDirectory(prefix="lcb_", dir="/tmp") as short_dir:
        root = Path(short_dir)
        store = LeaseStore()
        broker = HostCredentialBrokerServer(
            root,
            lease_store=store,
            listen_mode="both",
            allow_loopback_upstream=True,
        )
        status = await broker.start()
        try:
            assert status["running"] is True
            assert broker.uds_path is not None
            assert broker.uds_path.exists()
            assert stat.S_IMODE(os.stat(broker.broker_dir).st_mode) == 0o700
            assert stat.S_IMODE(os.stat(broker.uds_path).st_mode) == 0o600
            meta_file = broker.broker_dir / "broker.json"
            assert stat.S_IMODE(os.stat(meta_file).st_mode) == 0o600

            transport = httpx.AsyncHTTPTransport(uds=str(broker.uds_path))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                r = await client.get("/healthz")
                assert r.status_code == 200
                assert r.json()["ok"] is True
        finally:
            await broker.close()
            assert not (root / ".local" / "broker" / "broker.sock").exists()
