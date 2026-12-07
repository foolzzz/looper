"""The listener of a degraded start: unauthenticated typed liveness, a typed 503 on every database-backed API,
and the file-based sign-in/dashboard paths still open. No database."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from looper.agents import operator_auth
from looper.agents.degraded import HINT, REASON, DatabaseDegraded
from looper.agents.http_server import AgentHTTPServer


async def _server(tmp_path, *, degraded):
    (tmp_path / "index.html").write_text("<html>dashboard</html>")
    # With a password record the file-based login page renders its form; without one it shows the no-password page.
    operator_auth.set_password(tmp_path, "admin", "synthetic-password")
    server = AgentHTTPServer(
        host="127.0.0.1", port=0, operator_token="operator-token", static_dir=tmp_path,
        runtime_root=tmp_path, web_adapter=SimpleNamespace(), task_router=SimpleNamespace(),
        supervisor=SimpleNamespace(), degraded=degraded)
    await server.start()
    return server


async def _exchange(port: int, raw: str) -> tuple[int, dict, dict | str]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(raw.encode())
        await writer.drain()
        data = await reader.read()
    finally:
        writer.close()
        await writer.wait_closed()
    head, _, payload = data.decode().partition("\r\n\r\n")
    status = int(head.split("\r\n", 1)[0].split()[1])
    try:
        headers = {key.lower(): value for key, value in
                   (line.split(": ", 1) for line in head.split("\r\n")[1:])}
        return status, headers, json.loads(payload)
    except json.JSONDecodeError:
        return status, {}, payload


def _request(line: str, headers: dict[str, str] | None = None, body: str = "{}") -> str:
    head = line + "\r\n" + "".join(f"{key}: {value}\r\n" for key, value in (headers or {}).items())
    return f"{head}Content-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n{body}"


def test_degraded_health_is_open_without_a_credential_and_carries_the_typed_body(tmp_path) -> None:
    since = datetime(2030, 1, 1, tzinfo=timezone.utc)

    async def run() -> None:
        state = DatabaseDegraded(since=since)
        state.record_failure("PostgresConnectionError", now_monotonic=0.0)
        server = await _server(tmp_path, degraded=state)
        try:
            status, headers, body = await _exchange(
                server._port, _request("POST /api/v1/system/health HTTP/1.1"))
            assert status == 200 and headers["cache-control"] == "no-store"
            assert body == {
                "state": "degraded", "reason": REASON, "since": since.isoformat(),
                "attempts": 1, "last_error_class": "PostgresConnectionError"}
            assert "postgresql" not in json.dumps(body).lower()
        finally:
            await server.stop()

    asyncio.run(run())


def test_every_database_backed_api_is_a_typed_503_before_authentication(tmp_path) -> None:
    async def run() -> None:
        server = await _server(tmp_path, degraded=DatabaseDegraded(
            since=datetime(2030, 1, 1, tzinfo=timezone.utc)))
        try:
            for path in ("/api/v1/system/status", "/api/v1/tasks/list", "/api/v1/whoami"):
                status, _, body = await _exchange(server._port, _request(f"POST {path} HTTP/1.1"))
                assert status == 503, path
                assert body["status"] == "error" and body["error"]["code"] == "unavailable"
                assert body["error"]["details"] == {"reason": REASON}
                assert HINT in body["error"]["message"]
        finally:
            await server.stop()

    asyncio.run(run())


def test_sign_in_and_dashboard_paths_stay_open_while_degraded(tmp_path) -> None:
    async def run() -> None:
        server = await _server(tmp_path, degraded=DatabaseDegraded(
            since=datetime(2030, 1, 1, tzinfo=timezone.utc)))
        try:
            # The file-based login page needs no database and no session.
            status, _, body = await _exchange(server._port, _request("GET /login HTTP/1.1", body=""))
            assert status == 200 and "<form" in body
            # The dashboard static page redirects an unsigned visitor to the same login page.
            status, _, body = await _exchange(server._port, _request("GET / HTTP/1.1", body=""))
            assert status == 200 and "<form" in body
            # The sign-in link path is not taken by the degraded 503 guard; the normal operator gate answers.
            status, _, body = await _exchange(
                server._port, _request("POST /api/sign_in_link HTTP/1.1"))
            assert status == 401 and body == {"error": operator_auth.REFUSAL}
        finally:
            await server.stop()

    asyncio.run(run())


def test_attaching_the_full_services_clears_degraded_routing_without_a_rebind(tmp_path) -> None:
    async def run() -> None:
        server = await _server(tmp_path, degraded=DatabaseDegraded(
            since=datetime(2030, 1, 1, tzinfo=timezone.utc)))
        port = server._port
        try:
            status, _, body = await _exchange(port, _request("POST /api/v1/system/health HTTP/1.1"))
            assert status == 200 and body["state"] == "degraded"
            server.attach_services(
                drain=SimpleNamespace(),
                web_adapter=SimpleNamespace(), task_router=SimpleNamespace(), supervisor=SimpleNamespace())
            assert server._degraded is None and server.listening and server._port == port
            # Normal routing returns: the liveness route now needs a credential instead of answering degraded.
            status, _, body = await _exchange(port, _request("POST /api/v1/system/health HTTP/1.1"))
            assert status == 401
            status, _, _ = await _exchange(port, _request("POST /api/v1/whoami HTTP/1.1"))
            assert status == 401
        finally:
            await server.stop()

    asyncio.run(run())


def test_a_server_without_a_degraded_state_routes_normally(tmp_path) -> None:
    async def run() -> None:
        server = await _server(tmp_path, degraded=None)
        try:
            status, _, _ = await _exchange(
                server._port, _request("POST /api/v1/system/health HTTP/1.1"))
            assert status == 401  # no degraded short-circuit: the normal operator gate answers
        finally:
            await server.stop()

    asyncio.run(run())


def test_recovery_registers_the_channels_catch_up_checks(tmp_path) -> None:
    """A degraded start has no channels yet; after recovery, a dropped Lark catch-up window is a Needs-you item
    exactly as after a normal start."""
    from looper.agents import attention

    dropped = {"id": "lark_catchup:lark:oc_chat::1:dropped:stale", "label": "Lark catch-up dropped",
               "status": "fail", "detail": "oc_chat: window; dropped", "fix": "Check the chat."}

    async def run() -> None:
        server = await _server(tmp_path, degraded=DatabaseDegraded(
            since=datetime(2030, 1, 1, tzinfo=timezone.utc)))
        try:
            assert await attention._catchup_items() == []
            server.attach_services(
                drain=SimpleNamespace(), web_adapter=SimpleNamespace(), task_router=SimpleNamespace(),
                supervisor=SimpleNamespace(), channels=SimpleNamespace(catchup_checks=lambda: [dropped]))
            items = await attention._catchup_items()
            assert [item["key"] for item in items] == [dropped["id"]]
            assert items[0]["facts"]["state"] == "dropped"
        finally:
            await server.stop()
        # The stopped server clears its own registration.
        assert await attention._catchup_items() == []

    asyncio.run(run())
