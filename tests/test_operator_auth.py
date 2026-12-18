"""The operator's API credential does not grant access to agent tools, or reach agents."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper import cli
from looper.agents import auth_commands, operator_auth
from looper.agents.http_server import AgentHTTPServer
from tests.time_scale_support import time_scale

TOKEN = "operator_" + "a" * 32
AGENT = "agent_" + "b" * 32
NAVIGATE = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}


class ManagerOps:
    def authorized(self, header: str | None) -> bool:
        return header == f"Bearer {AGENT}"

    def session_for(self, header: str | None) -> str | None:
        return "main" if self.authorized(header) else None

    def refuse(self, path: str) -> None:
        pass

    def listing(self) -> list:
        return []

    async def current_listing(self, *, session_key: str | None = None) -> list:
        return []

    def binding_report(self) -> dict:
        return {"enforced": False, "mismatches": 0, "by": []}


@asynccontextmanager
async def _server(tmp_path: Path, token: str | None = TOKEN) -> AsyncIterator[int]:
    (tmp_path / "index.html").write_text("<html>dashboard</html>")
    (tmp_path / "assets").mkdir(exist_ok=True)
    (tmp_path / "assets" / "app.js").write_text("console.log('dashboard');")
    server = AgentHTTPServer(
        port=0, operator_token=token, static_dir=tmp_path,
        web_adapter=SimpleNamespace(), task_router=SimpleNamespace(), supervisor=SimpleNamespace(),
        manager_ops=ManagerOps(),
    )
    await server.start()
    try:
        yield server._server.sockets[0].getsockname()[1]
    finally:
        await server.stop()


async def _exchange(port: int, request: str) -> tuple[int, dict[str, str], str]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(request.encode())
        await writer.drain()
        deadline = 2 * time_scale()
        head_raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=deadline)
        head = head_raw[:-4].decode()
        lines = head.split("\r\n")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            key, value = line.split(": ", 1)
            key = key.lower()
            headers[key] = headers[key] + "\n" + value if key in headers else value
        if "content-length" in headers:
            length = int(headers["content-length"])
            body = (await asyncio.wait_for(reader.readexactly(length), timeout=deadline)).decode() if length else ""
        else:
            body = (await asyncio.wait_for(reader.read(), timeout=deadline)).decode()
    finally:
        writer.close()
        await writer.wait_closed()
    return int(lines[0].split()[1]), headers, body


def _request(port: int, line: str, headers: dict[str, str] | None = None, body: str = "") -> str:
    fields = {"Host": f"127.0.0.1:{port}", **(headers or {})}
    if body:
        fields.setdefault("Content-Type", "application/json")
        fields["Content-Length"] = str(len(body.encode()))
    return f"{line} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in fields.items()) + "\r\n" + body


@pytest.mark.parametrize(
    ("line", "credential", "expected"),
    [
        ("GET /", None, 200),
        ("GET /api/nothing-here", None, 401),
        ("GET /api/nothing-here", "wrong", 401),
        ("GET /api/nothing-here", "operator", 404),
        ("GET /api/nothing-here", "cookie", 401),
        ("GET /api/nothing-here", "session", 404),
        ("GET /api/nothing-here", "other_port", 401),
        ("GET /api/nothing-here", "agent", 401),
        ("GET /api/nothing-here", "agent_and_session", 404),
        ("GET /api/nothing-here", "mixed_case_bearer", 404),
        ("POST /api/v1/operator_chat/stop", "agent", 401),
        ("POST /api/v1/operator_chat/turn", "agent", 401),
        ("POST /api/v1/ops/gates/list", None, 401),
        ("POST /api/v1/ops/gates/list", "agent", 401),
        ("POST /api/v1/tasks/role_update", None, 401),
        ("POST /api/v1/tasks/role_update", "agent", 401),
        ("OPTIONS /api/tasks/create", None, 401),
        ("GET /api/agent/v1/tools", "agent", 200),
        ("GET /api/agent/v1/tools", "operator", 401),
        ("GET /api/agent/v1/tools", None, 401),
        ("OPTIONS /api/agent/v1/tools", None, 401),
        ("OPTIONS /api/agent/v1/tools", "agent", 404),
        ("OPTIONS /api/tasks/create", "operator", 404),
    ],
)
def test_route_credentials(tmp_path: Path, transport: str, line: str, credential: str | None, expected: int) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            port = server._port
            session = await _sign_in(server)
            credentials = {
                None: {},
                "wrong": {"Authorization": "Bearer wrong"},
                "operator": {"Authorization": f"Bearer {TOKEN}"},
                "agent": {"Authorization": f"Bearer {AGENT}"},
                "cookie": {"Cookie": f"other=value; looper_operator_{port}={TOKEN}"},
                "other_port": {"Cookie": f"looper_operator_{port + 1}={TOKEN}"},
                "session": session,
                "agent_and_session": {"Authorization": f"Bearer {AGENT}", **session},
                "mixed_case_bearer": {"Authorization": f"bEaReR {TOKEN}"},
            }
            body = '{"prompt": "changed"}' if line.startswith("PUT ") else ""
            status, headers, answer = await _send(server, line, credentials[credential], body)
            assert status == expected
            if status == 401:
                assert "operator-token" not in answer
                assert "error" in json.loads(answer)
                if "/api/agent/v1/" not in line:
                    assert headers["www-authenticate"] == 'Bearer realm="looper"'
            if line == "GET /api/agent/v1/tools" and status == 200:
                assert json.loads(answer) == {"tools": []}

    asyncio.run(run())


def test_upload_is_refused_before_reading_the_body(tmp_path: Path, transport: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            status, _, _ = await _send(server, "POST /api/v1/config/import_upload", {"Content-Length": "1000000"})
            assert status == 401

    asyncio.run(run())


def test_subprocess_with_inherited_environment_cannot_write_operator_routes(tmp_path: Path) -> None:
    script = """
import sys
import urllib.parse
import urllib.error
import urllib.request
request = urllib.request.Request(sys.argv[1], data=b'{}', method='POST',
                                 headers={'Content-Type': 'application/json'})
try:
    with urllib.request.urlopen(request, timeout=float(sys.argv[2])) as response:
        print(response.status)
except urllib.error.HTTPError as error:
    print(error.code)
"""

    async def run() -> None:
        async with _server(tmp_path) as port:
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", script, f"http://127.0.0.1:{port}/api/v1/tasks/role_update",
                 str(5 * time_scale())],
                env=dict(os.environ), capture_output=True, text=True, timeout=10 * time_scale(),
            )
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == "401"

    asyncio.run(run())


def _assert_signed_out(headers: dict[str, str], body: str, port: int) -> None:
    assert "<html>dashboard</html>" not in body and "looper dashboard" in body
    assert f"looper_session_{port}=" not in headers.get("set-cookie", "")
    assert TOKEN not in body and TOKEN not in json.dumps(headers)


async def _link(server: AgentHTTPServer, headers: dict[str, str] | None = None, *, method: str = "POST"
                ) -> tuple[int, dict[str, str], str]:
    return await _send(server, f"{method} /api/sign_in_link",
                       {"Authorization": f"Bearer {TOKEN}"} if headers is None else headers)


def link_session(server: AgentHTTPServer) -> dict[str, str]:
    """The cookie header of a session like the one a sign-in link makes, without the exchange."""
    session_id = server._sessions.create(operator_auth.LINK_SESSION)
    return {"Cookie": f"{server._session_cookie_name()}={session_id}"}


async def _path(server: AgentHTTPServer) -> str:
    status, _, body = await _link(server)
    assert status == 200, body
    return json.loads(body)["path"]


async def _sign_in(server: AgentHTTPServer) -> dict[str, str]:
    """The cookie header of a browser that followed a sign-in link."""
    status, headers, _ = await _send(server, f"GET {await _path(server)}")
    assert status == 200
    return {"Cookie": next(line for line in headers["set-cookie"].splitlines()
                           if line.startswith("looper_session_")).split(";", 1)[0]}


@pytest.mark.parametrize("path", ["/", "/index.html", "/tasks/task-1", "/login"])
@pytest.mark.parametrize("headers", [{}, NAVIGATE])
def test_a_page_load_without_a_session_gets_the_login_page(tmp_path: Path, transport: str, path: str,
                                                          headers: dict[str, str]) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            status, response, body = await _send(server, f"GET {path}", headers)
            assert status == 200
            _assert_signed_out(response, body, server._port)
            assert "set-cookie" not in response
            _policies(response)

    asyncio.run(run())


def test_a_sign_in_link_signs_a_local_browser_in_once(tmp_path: Path, transport: str,
                                                      caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")

    async def run() -> str:
        async with _login_server(tmp_path, transport) as server:
            status, headers, body = await _link(server)
            assert status == 200 and headers["cache-control"] == "no-store"
            answer = json.loads(body)
            assert set(answer) == {"path", "expires_in"} and answer["expires_in"] == 60
            path = answer["path"]
            assert path.startswith("/login?code=") and TOKEN not in path
            status, headers, body = await _send(server, f"GET {path}", NAVIGATE)
            assert status == 200
            _policies(headers)
            # A page of this server moves on, so the browser sends the SameSite=Strict cookie whoever opened the link.
            assert '<meta http-equiv="refresh" content="0;url=/">' in body
            cookie, *attributes = headers["set-cookie"].split("; ")
            name, value = cookie.split("=", 1)
            assert name == f"looper_session_{server._port}"
            assert set(attributes) == {"Path=/", "HttpOnly", "SameSite=Strict", "Max-Age=604800"}
            assert value != TOKEN and TOKEN not in json.dumps(headers) + body
            assert path.split("=", 1)[1] != value
            session = {"Cookie": cookie}
            assert (await _send(server, "GET /api/nothing-here", session))[0] == 404
            status, headers, body = await _send(server, "GET /", session)
            assert status == 200 and "<html>dashboard</html>" in body and "set-cookie" not in headers
            assert headers["cache-control"] == "no-store"
            status, headers, _ = await _send(server, "GET /login", session)
            assert status == 303 and headers["location"] == "/"
            # Used up.
            status, headers, body = await _send(server, f"GET {path}", NAVIGATE)
            assert status == 401 and "set-cookie" not in headers
            assert "expired or was already used" in body
            # A browser already signed in just goes on.
            status, headers, _ = await _send(server, f"GET {path}", session)
            assert status == 303 and headers["location"] == "/" and "set-cookie" not in headers
            return path.split("=", 1)[1]

    code = asyncio.run(run())
    assert code not in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize("kind", ["expired", "unknown", "token", "password_set", "restart"])
def test_a_sign_in_link_stops_working(tmp_path: Path, transport: str, kind: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            now = [1.0]
            server._sign_in_codes = operator_auth.SignInCodes(clock=lambda: now[0])
            path = await _path(server)
            if kind == "expired":
                now[0] += 60
            elif kind in ("unknown", "token"):
                path = "/login?code=" + {"unknown": "x" * 43, "token": TOKEN}[kind]
            elif kind == "password_set":
                status, _, answer = await _send(server, "POST /api/v1/auth/set_password",
                                                {"Authorization": f"Bearer {TOKEN}"}, json.dumps({"password": PASSWORD}))
                assert status == 200, answer
            else:
                server._sign_in_codes = operator_auth.SignInCodes()
            status, headers, body = await _send(server, f"GET {path}", NAVIGATE)
            assert status == 401 and "set-cookie" not in headers
            _assert_signed_out(headers, body, server._port)

    asyncio.run(run())


def test_a_sign_in_link_works_until_it_expires(tmp_path: Path, transport: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            now = [1.0]
            server._sign_in_codes = operator_auth.SignInCodes(clock=lambda: now[0])
            path = await _path(server)
            now[0] += 59.9
            assert "set-cookie" in (await _send(server, f"GET {path}"))[1]

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["forwarded", "x_forwarded_for", "host", "peer"])
def test_only_a_direct_local_request_uses_a_sign_in_link(tmp_path: Path, kind: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, "memory") as server:
            server._host = "0.0.0.0"
            path = await _path(server)
            headers = {"forwarded": {"Forwarded": "for=10.0.0.8"},
                       "x_forwarded_for": {"X-Forwarded-For": "10.0.0.8"},
                       "host": {"Host": "10.0.0.5:1234"}, "peer": {}}[kind]
            peer = "10.0.0.5" if kind == "peer" else "127.0.0.1"
            status, response, body = await _send(server, f"GET {path}", headers, peer=peer)
            assert status == 401 and "set-cookie" not in response
            _assert_signed_out(response, body, server._port)
            # Neither can such a request ask for one.
            status, _, body = await _send(server, "POST /api/sign_in_link",
                                          {"Authorization": f"Bearer {TOKEN}", **headers}, peer=peer)
            assert status == 401 and "code=" not in body  # not from this machine: not even the token is taken
            # The refusal did not use the link up.
            assert "set-cookie" in (await _send(server, f"GET {path}"))[1]

    asyncio.run(run())


@pytest.mark.parametrize(("credential", "method", "expected"), [
    ("none", "POST", 401), ("wrong", "POST", 401), ("agent", "POST", 401), ("cookie", "POST", 401),
    ("memory", "POST", 401), ("session", "POST", 403), ("operator", "GET", 405), ("operator", "POST", 200),
])
def test_only_the_operator_token_asks_for_a_sign_in_link(tmp_path: Path, transport: str, credential: str,
                                                        method: str, expected: int) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            headers = {"none": {}, "wrong": {"Authorization": "Bearer wrong"},
                       "agent": {"Authorization": f"Bearer {AGENT}"},
                       "cookie": {"Cookie": f"looper_operator_{server._port}={TOKEN}"},
                       "memory": {"Authorization": f"Bearer {operator_auth.retrieval_token(TOKEN)}"},
                       "operator": {"Authorization": f"Bearer {TOKEN}"},
                       "session": await _sign_in(server) if credential == "session" else {}}[credential]
            status, _, body = await _link(server, headers, method=method)
            assert status == expected
            assert ("code=" in body) is (expected == 200)

    asyncio.run(run())


@pytest.mark.parametrize("path", ["/", "/login"])
def test_a_token_cookie_opens_no_page_and_is_removed(tmp_path: Path, transport: str, path: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            name = f"looper_operator_{server._port}"
            status, headers, body = await _send(server, f"GET {path}", {**NAVIGATE, "Cookie": f"{name}={TOKEN}"})
            assert status == 200
            _assert_signed_out(headers, body, server._port)
            assert headers["set-cookie"] == f"{name}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
            status, headers, _ = await _send(server, f"GET {await _path(server)}", {"Cookie": f"{name}={TOKEN}"})
            assert f"{name}=; Path=/; Max-Age=0" in headers["set-cookie"]

    asyncio.run(run())


def test_a_sign_in_link_session_ends_by_expiry_and_sign_out(tmp_path: Path, transport: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            now = [1.0]
            server._sessions = operator_auth.Sessions(clock=lambda: now[0])
            session = await _sign_in(server)
            now[0] += 604800
            assert (await _send(server, "GET /api/nothing-here", session))[0] == 401
            session = await _sign_in(server)
            # A dashboard behind an https address still signs this machine's http page out.
            server._dashboard_url = "https://dashboard.example"
            status, _, _ = await _send(server, "POST /logout", {
                **session, "Origin": f"http://127.0.0.1:{server._port}"})
            assert status == 303
            assert (await _send(server, "GET /api/nothing-here", session))[0] == 401

    asyncio.run(run())


def test_a_forwarded_sign_out_needs_the_dashboards_scheme(tmp_path: Path, transport: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            session = await _sign_in(server)
            server._dashboard_url = "https://dashboard.example"
            status, _, _ = await _send(server, "POST /logout", {
                **session, "Origin": f"http://127.0.0.1:{server._port}", "X-Forwarded-For": "10.0.0.8"})
            assert status == 403
            assert (await _send(server, "GET /api/nothing-here", session))[0] == 404

    asyncio.run(run())


def test_setting_a_password_through_the_api_ends_sign_ins(tmp_path: Path, transport: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            session = await _sign_in(server)
            path = await _path(server)
            status, _, body = await _send(server, "POST /api/v1/auth/set_password",
                                          {"Authorization": f"Bearer {TOKEN}"}, '{"password": "synthetic-password"}')
            assert status == 200, body
            assert (await _send(server, "GET /api/nothing-here", session))[0] == 401
            assert (await _send(server, f"GET {path}"))[0] == 401

    asyncio.run(run())


def test_sign_in_codes_are_single_use_expire_and_are_capped() -> None:
    now = [0.0]
    codes = operator_auth.SignInCodes(clock=lambda: now[0])
    first = codes.create()
    assert codes.redeem(first) and not codes.redeem(first)
    made = [codes.create() for _ in range(21)]
    assert len(set(made)) == 21 and not codes.redeem(made[0])
    assert codes.redeem(made[1])
    now[0] = 60.0
    assert not codes.redeem(made[2])


def test_a_socket_carries_the_same_exchange(tmp_path: Path) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, "socket") as server:
            status, _, answer = await _send(server, "GET /api/nothing-here")
            assert status == 401 and "error" in json.loads(answer)
            status, _, _ = await _send(server, "GET /api/nothing-here", {"Authorization": f"Bearer {TOKEN}"})
            assert status == 404
            status, headers, body = await _send(server, "GET /", NAVIGATE)
            assert status == 200
            _assert_signed_out(headers, body, server._port)
            session = await _sign_in(server)
            status, _, body = await _send(server, "GET /", session)
            assert status == 200 and "dashboard</html>" in body

    asyncio.run(run())


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/", {}),
        ("/", {**NAVIGATE, "Sec-Fetch-Dest": "iframe"}),
        ("/assets/app.js", {**NAVIGATE, "Sec-Fetch-Dest": "script"}),
        ("/", {**NAVIGATE, "X-Forwarded-For": "10.0.0.9"}),
        ("/", {**NAVIGATE, "Forwarded": "for=10.0.0.9"}),
    ],
)
def test_other_requests_do_not_sign_in(tmp_path: Path, transport: str, path: str, headers: dict[str, str]) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            status, response, _ = await _send(server, f"GET {path}", headers)
            assert status == 200
            assert "set-cookie" not in response
            assert response["cache-control"] == ("public, max-age=3600" if path.endswith(".js") else "no-store")

    asyncio.run(run())


@pytest.mark.parametrize(
    ("host", "peer", "expected"),
    [
        ("127.0.0.1:18834", "10.0.0.5", False),
        ("evil.example:18834", "127.0.0.1", False),
        ("[::1]:18834", "::1", True),
        ("localhost:18834", "127.0.0.1", True),
        ("127.0.0.1:18834", None, False),
    ],
)
def test_a_direct_local_request_has_a_loopback_host_and_peer(host: str, peer: str | None, expected: bool) -> None:
    headers = {"host": host, **{k.lower(): v for k, v in NAVIGATE.items()}}
    assert operator_auth.direct_loopback(headers, peer_host=peer) is expected


class MemoryWriter:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    peer = "127.0.0.1"

    # The address the connection arrived on: this machine's, whoever the peer is.
    sock = "127.0.0.1"

    def get_extra_info(self, name: str) -> tuple[str, int]:
        return (self.sock if name == "sockname" else self.peer, 12345)

    def close(self) -> None:
        pass

    async def drain(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


@pytest.fixture
def transport() -> str:
    """How a request reaches the server. Both ways run the same ``_handle_connection``, so the tests below take it
    from memory; ``test_a_socket_carries_the_same_exchange`` is the one on a real socket."""
    return "memory"


@asynccontextmanager
async def _login_server(tmp_path: Path, transport: str, token: str = TOKEN) -> AsyncIterator[AgentHTTPServer]:
    (tmp_path / "index.html").write_text("<html>dashboard</html>")
    server = AgentHTTPServer(
        port=0, operator_token=token, static_dir=tmp_path, runtime_root=tmp_path,
        web_adapter=SimpleNamespace(), task_router=SimpleNamespace(), supervisor=SimpleNamespace(),
        manager_ops=ManagerOps(), dashboard_url="http://dashboard.example",
    )
    (tmp_path / "assets").mkdir(exist_ok=True)
    (tmp_path / "assets" / "app.js").write_text("console.log(1)")
    if transport == "socket":
        await server.start()
    try:
        yield server
    finally:
        if transport == "socket":
            await server.stop()


async def _send(server: AgentHTTPServer, line: str, headers: dict[str, str] | None = None, body: str = "", *,
                peer: str = "127.0.0.1") -> tuple[int, dict[str, str], str]:
    request = _request(server._port, line, headers, body)
    if server._server is not None:
        return await _exchange(server._port, request)
    reader = asyncio.StreamReader()
    reader.feed_data(request.encode())
    reader.feed_eof()
    writer = MemoryWriter()
    writer.peer = peer
    await server._handle_connection(reader, writer)
    head, _, body = writer.data.decode().partition("\r\n\r\n")
    lines = head.split("\r\n")
    fields: dict[str, str] = {}
    for line in lines[1:]:
        key, value = line.split(": ", 1)
        key = key.lower()
        fields[key] = fields[key] + "\n" + value if key in fields else value
    return int(lines[0].split()[1]), fields, body


@pytest.mark.parametrize("query_key", ["token", "code"])
def test_query_does_not_sign_in(tmp_path: Path, transport: str, query_key: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            status, headers, body = await _send(server, f"GET /?{query_key}={TOKEN}")
            assert status == 200 and "<html>dashboard</html>" not in body
            assert "set-cookie" not in headers
            assert headers["cache-control"] == "no-store"
            assert headers["referrer-policy"] == "same-origin"

    asyncio.run(run())


@pytest.mark.parametrize(("line", "credential", "expected"), [
    ("OPTIONS /api/agent/v1/tools", None, 401),
    ("OPTIONS /api/agent/v1/tools", AGENT, 404),
    ("OPTIONS /api/tasks/create", TOKEN, 404),
    ("OPTIONS /", None, 204),
])
def test_options_authentication(tmp_path: Path, transport: str, line: str, credential: str | None,
                                expected: int) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            status, _, _ = await _send(server, line, {"Authorization": f"Bearer {credential}"} if credential else {})
            assert status == expected

    asyncio.run(run())


def test_server_without_operator_token_refuses_api_and_does_not_sign_in(tmp_path: Path, transport: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            server._operator_token = None
            status, _, _ = await _send(server, "GET /api/nothing-here", {"Authorization": f"Bearer {TOKEN}"})
            assert status == 401
            status, headers, _ = await _send(server, "GET /", NAVIGATE)
            assert status == 200
            assert "set-cookie" not in headers

    asyncio.run(run())


def test_token_is_created_private_and_kept(tmp_path: Path) -> None:
    runtime_root = tmp_path / "runtime"
    token = operator_auth.ensure_token(runtime_root)
    path = operator_auth.token_path(runtime_root)
    assert path == runtime_root / "operator-token"
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,}", token)
    assert path.read_text() == token + "\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(runtime_root.stat().st_mode) == 0o700
    assert operator_auth.ensure_token(runtime_root) == token
    assert operator_auth.read_token(runtime_root) == token
    assert token not in os.environ.values()


def test_unsafe_runtime_root_is_refused(tmp_path: Path) -> None:
    tmp_path.chmod(0o777)
    with pytest.raises(operator_auth.OperatorTokenError, match="not writable by group or others"):
        operator_auth.ensure_token(tmp_path)
    assert not operator_auth.token_path(tmp_path).exists()


def test_group_writable_runtime_root_is_refused(tmp_path: Path) -> None:
    """Another member of the group could put something else in the token file's place."""
    tmp_path.chmod(0o775)
    with pytest.raises(operator_auth.OperatorTokenError, match="not writable by group or others"):
        operator_auth.ensure_token(tmp_path)
    assert not operator_auth.token_path(tmp_path).exists()


def test_runtime_root_owner_is_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    uid = os.getuid()
    monkeypatch.setattr(operator_auth.os, "getuid", lambda: uid + 1)
    with pytest.raises(operator_auth.OperatorTokenError, match="owned by uid"):
        operator_auth.ensure_token(tmp_path)
    assert not operator_auth.token_path(tmp_path).exists()


@pytest.mark.parametrize("symlink", [False, True])
def test_existing_runtime_root_can_be_publicly_readable(tmp_path: Path, symlink: bool) -> None:
    root = tmp_path / "runtime"
    root.mkdir(mode=0o755)
    if symlink:
        link = tmp_path / "link"
        link.symlink_to(root, target_is_directory=True)
        root = link
    token = operator_auth.ensure_token(root)
    assert operator_auth.ensure_token(root) == token
    assert stat.S_IMODE(root.stat().st_mode) == 0o755


def test_token_owner_is_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = operator_auth.token_path(tmp_path)
    path.write_text(TOKEN)
    path.chmod(0o600)
    real_fstat = os.fstat

    def fstat(fd: int) -> os.stat_result:
        info = real_fstat(fd)
        if stat.S_ISREG(info.st_mode):
            fields = list(info)
            fields[4] = info.st_uid + 1
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(operator_auth.os, "fstat", fstat)
    with pytest.raises(operator_auth.OperatorTokenError, match="owned by uid"):
        operator_auth.ensure_token(tmp_path)


def test_token_read_is_bounded(tmp_path: Path) -> None:
    path = operator_auth.token_path(tmp_path)
    path.write_text("a" * 4097)
    path.chmod(0o600)
    with pytest.raises(operator_auth.OperatorTokenError, match="not a token"):
        operator_auth.ensure_token(tmp_path)


def test_token_permissions_are_refused_without_chmod(tmp_path: Path) -> None:
    path = operator_auth.token_path(tmp_path)
    path.write_text(TOKEN + "\n")
    path.chmod(0o644)
    with pytest.raises(operator_auth.OperatorTokenError, match="chmod 600"):
        operator_auth.ensure_token(tmp_path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_token_swap_cannot_change_the_validated_contents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = operator_auth.token_path(tmp_path)
    path.write_text(TOKEN)
    path.chmod(0o600)
    target = tmp_path / "target"
    target.write_text(AGENT)
    swapped = False
    real_fstat, real_lstat = os.fstat, os.lstat
    lstats = 0

    def swap(info: os.stat_result) -> os.stat_result:
        nonlocal swapped
        if not swapped and stat.S_ISREG(info.st_mode):
            swapped = True
            path.unlink()
            path.symlink_to(target)
        return info

    def lstat(*args: object, **kwargs: object) -> os.stat_result:
        nonlocal lstats
        info = real_lstat(*args, **kwargs)
        lstats += 1
        # The old reader stats once for existence, then again to validate.
        return swap(info) if lstats == 2 else info

    monkeypatch.setattr(operator_auth.os, "fstat", lambda fd: swap(real_fstat(fd)))
    monkeypatch.setattr(operator_auth.os, "lstat", lstat)
    try:
        assert operator_auth.ensure_token(tmp_path) == TOKEN
    except operator_auth.OperatorTokenError:
        pass
    assert swapped


def test_invalid_token_names_the_file_and_explains_recovery(tmp_path: Path) -> None:
    path = operator_auth.token_path(tmp_path)
    path.write_text("not a token!")
    path.chmod(0o600)
    with pytest.raises(operator_auth.OperatorTokenError) as error:
        operator_auth.ensure_token(tmp_path)
    assert str(path) in str(error.value)
    assert "delete it and start looper serve again to make a new one" in str(error.value)


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_token_must_be_a_regular_file(tmp_path: Path, kind: str) -> None:
    path = operator_auth.token_path(tmp_path)
    if kind == "symlink":
        target = tmp_path / "target"
        target.write_text(TOKEN)
        path.symlink_to(target)
    else:
        path.mkdir()
    with pytest.raises(operator_auth.OperatorTokenError):
        operator_auth.ensure_token(tmp_path)


def test_a_fifo_in_the_token_files_place_is_refused_without_blocking(tmp_path: Path) -> None:
    path = operator_auth.token_path(tmp_path)
    os.mkfifo(path, 0o600)
    outcome: list[BaseException | str] = []

    def ensure() -> None:
        try:
            outcome.append(operator_auth.ensure_token(tmp_path))
        except BaseException as exc:  # noqa: BLE001 - handed to the test thread
            outcome.append(exc)

    thread = threading.Thread(target=ensure, daemon=True)
    thread.start()
    thread.join(timeout=5 * time_scale())
    if thread.is_alive():  # a blocking open waits for a writer: give it one so the thread ends
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        thread.join(timeout=5 * time_scale())
        pytest.fail("opening the token file blocked on a FIFO")
    assert isinstance(outcome[0], operator_auth.OperatorTokenError)
    assert "not a regular file" in str(outcome[0])


def test_missing_token_is_not_created_by_reader(tmp_path: Path) -> None:
    assert operator_auth.read_token(tmp_path) is None
    assert not operator_auth.token_path(tmp_path).exists()



PASSWORD = "correct horse battery"
USER = "private-operator"


def test_password_record_is_private_scrypt_and_changes_salt(tmp_path: Path) -> None:
    root = tmp_path / "new"
    operator_auth.set_password(root, USER, PASSWORD)
    path = root / operator_auth.PASSWORD_FILE
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text()
    assert len(text.splitlines()) == 1 and PASSWORD not in text
    data = json.loads(text)
    assert set(data) == {"user", "scheme", "n", "r", "p", "salt", "hash"}
    assert (data["user"], data["scheme"], data["n"], data["r"], data["p"]) == (USER, "scrypt", 32768, 8, 1)
    record = operator_auth.load_password(root)
    assert len(record.salt) == 16 and len(record.hash) == 32
    assert operator_auth.verify(record, USER, PASSWORD)
    assert not operator_auth.verify(record, "wrong", PASSWORD)
    assert not operator_auth.verify(record, USER, "wrong")
    operator_auth.set_password(root, USER, PASSWORD)
    assert operator_auth.load_password(root).salt != record.salt
    assert operator_auth.clear_password(root)
    assert not path.exists() and operator_auth.load_password(root) is None
    assert not operator_auth.clear_password(root)


def test_verify_computes_scrypt_and_compares_both_values_for_wrong_user(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    record = operator_auth.load_password(tmp_path)
    calls: list[object] = []
    scrypt, compare = operator_auth.hashlib.scrypt, operator_auth.hmac.compare_digest

    def derive(*args: object, **kwargs: object) -> bytes:
        calls.append(kwargs)
        return scrypt(*args, **kwargs)

    def digest(left: bytes, right: bytes) -> bool:
        calls.append((left, right))
        return compare(left, right)

    monkeypatch.setattr(operator_auth.hashlib, "scrypt", derive)
    monkeypatch.setattr(operator_auth.hmac, "compare_digest", digest)
    assert not operator_auth.verify(record, "wrong", PASSWORD)
    assert calls[0] == {"salt": record.salt, "n": 32768, "r": 8, "p": 1,
                        "maxmem": 64 * 1024 * 1024, "dklen": 32}
    assert calls[1:] == [(b"wrong", USER.encode()), (record.hash, record.hash)]


@pytest.mark.parametrize("kind", ["permissions", "symlink", "fifo", "directory", "owner", "oversize"])
def test_unsafe_password_file_is_refused(tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    path = tmp_path / operator_auth.PASSWORD_FILE
    if kind == "permissions":
        path.chmod(0o644)
    elif kind == "symlink":
        target = tmp_path / "record"
        path.rename(target)
        path.symlink_to(target)
    elif kind in ("fifo", "directory"):
        path.unlink()
        os.mkfifo(path, 0o600) if kind == "fifo" else path.mkdir()
    elif kind == "oversize":
        path.write_bytes(b"x" * 4097)
    else:
        real = os.fstat

        def fstat(fd: int) -> os.stat_result:
            info = real(fd)
            if stat.S_ISREG(info.st_mode):
                fields = list(info)
                fields[4] += 1
                return os.stat_result(fields)
            return info

        monkeypatch.setattr(operator_auth.os, "fstat", fstat)
    outcomes: list[object] = []

    def load() -> None:
        try:
            outcomes.append(operator_auth.load_password(tmp_path))
        except operator_auth.OperatorTokenError as exc:
            outcomes.append(exc)

    thread = threading.Thread(target=load, daemon=True)
    thread.start()
    thread.join(2 * time_scale())
    if thread.is_alive():
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        thread.join(2 * time_scale())
        pytest.fail("password reader blocked on FIFO")
    assert isinstance(outcomes[0], operator_auth.OperatorTokenError)
    assert str(path) in str(outcomes[0])
    if kind in ("fifo", "directory"):
        assert "not a regular file" in str(outcomes[0])
    assert "chmod 600" in str(outcomes[0]) if kind == "permissions" else "delete it" in str(outcomes[0])


@pytest.mark.parametrize(("field", "value"), [
    ("scheme", "plain"), ("user", "bad user"), ("salt", "*"), ("hash", "*"),
    ("salt", "YQ=="), ("hash", "YQ=="), ("n", 16385), ("n", 8192), ("n", 2**21),
    ("n", True), ("r", 0), ("r", 33), ("p", 0), ("p", 33), ("p", 1.0),
    ("scheme", None), ("user", None), ("n", None), ("r", None), ("p", None), ("salt", None), ("hash", None),
    ("salt", "YWFhYWFhYWFhYWFhYWFhYQ==!"), ("r", True),
])
def test_malformed_password_record_is_refused(tmp_path: Path, field: str, value: object) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    path = tmp_path / operator_auth.PASSWORD_FILE
    data = json.loads(path.read_bytes())
    if value is None:
        del data[field]
    else:
        data[field] = value
    path.write_text(json.dumps(data))
    with pytest.raises(operator_auth.OperatorTokenError, match="not a password record"):
        operator_auth.load_password(tmp_path)


@pytest.mark.parametrize("data", [b"not-json", b"[]", b"null", b"\xff"])
def test_invalid_password_json_is_refused(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / operator_auth.PASSWORD_FILE
    path.write_bytes(data)
    path.chmod(0o600)
    with pytest.raises(operator_auth.OperatorTokenError, match="not a password record"):
        operator_auth.load_password(tmp_path)


@pytest.mark.parametrize("action", ["load", "set", "clear"])
def test_password_operations_refuse_unsafe_root(tmp_path: Path, action: str) -> None:
    tmp_path.chmod(0o775)
    with pytest.raises(operator_auth.OperatorTokenError, match="not writable by group or others"):
        if action == "set":
            operator_auth.set_password(tmp_path, USER, PASSWORD)
        elif action == "load":
            operator_auth.load_password(tmp_path)
        else:
            operator_auth.clear_password(tmp_path)


def test_private_write_cleans_up_after_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    before = (tmp_path / operator_auth.PASSWORD_FILE).read_bytes()

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("cannot replace")

    monkeypatch.setattr(operator_auth.os, "replace", fail)
    with pytest.raises(operator_auth.OperatorTokenError, match="cannot replace"):
        operator_auth.set_password(tmp_path, USER, "different password")
    assert (tmp_path / operator_auth.PASSWORD_FILE).read_bytes() == before
    assert list(tmp_path.iterdir()) == [tmp_path / operator_auth.PASSWORD_FILE]


def test_sessions_expire_invalidate_end_and_keep_only_100() -> None:
    now = [10.0]
    sessions = operator_auth.Sessions(clock=lambda: now[0])
    issued = [sessions.create(b"hash") for _ in range(101)]
    assert len(sessions._memory) == 100
    assert not sessions.valid(issued[0], b"hash")
    assert all(sessions.valid(value, b"hash") for value in issued[1:])
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", issued[-1])
    assert not sessions.valid(issued[-1], b"changed")
    sessions.end(issued[-1], b"hash")
    assert not sessions.valid(issued[-1], b"hash")
    assert sessions.valid(issued[-2], b"hash")
    now[0] += 604800
    assert not sessions.valid(issued[1], b"hash")
    sessions.create(b"hash")
    assert len(sessions._memory) == 1


def test_limiter_doubles_caps_resets_and_slides() -> None:
    now = [1.0]
    limiter = operator_auth.LoginLimiter(clock=lambda: now[0])
    for _ in range(4):
        limiter.failure("peer")
        assert limiter.retry_after("peer") == 0
    for delay in (60, 120, 240, 480, 900, 900):
        limiter.failure("peer")
        assert limiter.retry_after("peer") == delay
        now[0] += delay
        assert limiter.retry_after("peer") == 0
    limiter.success("peer")
    limiter.failure("peer")
    assert limiter.retry_after("peer") == 0
    # Sources do not lock each other: there is no global lock, however many fail.
    limiter = operator_auth.LoginLimiter(clock=lambda: now[0])
    for i in range(40):
        limiter.failure(str(i))
        now[0] += 1
    assert limiter.retry_after("fresh") == 0 and limiter.retry_after("0") == 0
    assert limiter.recent_failures() == 40


def _policies(headers: dict[str, str]) -> None:
    assert headers["cache-control"] == "no-store"
    assert headers["referrer-policy"] == "same-origin"  # no-referrer would send Origin: null
    assert headers["content-security-policy"] == (
        "default-src 'none'; manifest-src 'self'; img-src 'self'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'")


async def _password_login(server: AgentHTTPServer, user: str = USER, password: str = PASSWORD,
                          **headers: str) -> tuple[int, dict[str, str], str]:
    return await _send(server, "POST /login", {
        "Origin": f"http://127.0.0.1:{server._port}", "Content-Type": "application/x-www-form-urlencoded",
        **headers,
    }, urllib.parse.urlencode({"username": user, "password": password}))


@pytest.mark.parametrize("path", ["/", "/index.html", "/tasks/task-1", "/login"])
@pytest.mark.parametrize("password_set", [False, True])
def test_login_page(tmp_path: Path, transport: str, path: str, password_set: bool) -> None:
    if password_set:
        operator_auth.set_password(tmp_path, USER, PASSWORD)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            status, headers, body = await _send(server, f"GET {path}")
            assert status == 200
            _policies(headers)
            assert "<title>Looper</title>" in body and "<script" not in body
            if password_set:
                assert '<form method="post" action="/login">' in body
                assert 'name="username" autocomplete="username" required' in body and 'value="admin"' not in body
                assert 'type="password" autocomplete="current-password"' in body
            else:
                assert "<form" not in body and "No password is set." in body
                assert "looper auth set-password" in body
            status, headers, _ = await _send(server, "GET /assets/app.js")
            assert status == 200 and headers["cache-control"] == "public, max-age=3600"

    asyncio.run(run())


@pytest.mark.parametrize("secure", [False, True])
def test_password_login_session_opens_api_and_spa(tmp_path: Path, transport: str, secure: bool,
                                                  caplog: pytest.LogCaptureFixture) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    caplog.set_level("INFO")

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            if secure:
                server._dashboard_url = "https://dashboard.example/prefix"
            scheme = "https" if secure else "http"
            status, headers, _ = await _password_login(server, Origin=f"{scheme}://127.0.0.1:{server._port}")
            assert status == 303 and headers["location"] == "/"
            _policies(headers)
            cookie, *attributes = headers["set-cookie"].split("; ")
            assert cookie.startswith(f"looper_session_{server._port}=")
            assert cookie.split("=", 1)[1] != TOKEN
            assert set(attributes) == {"Path=/", "HttpOnly", "SameSite=Strict", "Max-Age=604800"} | (
                {"Secure"} if secure else set())
            credential = {"Cookie": cookie}
            assert (await _send(server, "GET /api/nothing-here", credential))[0] == 404
            status, page_headers, body = await _send(server, "GET /", credential)
            assert status == 200 and "dashboard" in body and "<form" not in body
            assert page_headers["cache-control"] == "no-store"
            status, headers, _ = await _send(server, "GET /login", credential)
            assert status == 303 and headers["location"] == "/"
            _policies(headers)
            assert (await _password_login(server, password="wrong",
                                          Origin=f"{scheme}://127.0.0.1:{server._port}"))[0] == 401
    asyncio.run(run())
    assert "sign-in from 127.0.0.1 succeeded" in caplog.text
    assert "sign-in from 127.0.0.1 failed" in caplog.text
    assert PASSWORD not in caplog.text and USER not in caplog.text


@pytest.mark.parametrize("kind", ["wrong_password", "wrong_user", "no_origin", "foreign_origin", "other_scheme", "null_origin_no_host",
                                  "too_large", "no_password", "unsafe", "content_type"])
def test_login_rejections(tmp_path: Path, transport: str, kind: str) -> None:
    if kind != "no_password":
        operator_auth.set_password(tmp_path, USER, PASSWORD)
    if kind == "unsafe":
        (tmp_path / operator_auth.PASSWORD_FILE).chmod(0o644)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            expected = 401
            user, password = USER, PASSWORD
            headers = {"Origin": f"http://127.0.0.1:{server._port}",
                       "Content-Type": "application/x-www-form-urlencoded"}
            if kind == "wrong_user":
                user = "wrong"
            elif kind == "wrong_password":
                password = "wrong"
            elif kind == "no_origin":
                del headers["Origin"]
                expected = 403
            elif kind == "foreign_origin":
                headers["Origin"] = "http://foreign.example"
                expected = 403
            elif kind == "other_scheme":
                headers["Origin"] = f"https://127.0.0.1:{server._port}"
                expected = 403
            elif kind == "null_origin_no_host":
                headers.update(Origin="null", Host="")
                expected = 403
            elif kind == "unsafe":
                expected = 503
            elif kind == "content_type":
                headers["Content-Type"] = "application/json"
                expected = 400
            body = urllib.parse.urlencode({"username": user, "password": password})
            if kind == "too_large":
                body = "x" * 4097
                expected = 413
            status, response, answer = await _send(server, "POST /login", headers, body)
            assert status == expected
            _policies(response)
            assert "set-cookie" not in response
            if kind in ("wrong_user", "wrong_password"):
                assert "wrong user name or password" in answer
            elif kind == "no_password":
                assert "No password is set." in answer and "<form" not in answer
            elif kind == "unsafe":
                assert "the server's password file is unusable; see the server log" in html.unescape(answer)
                assert "<!doctype html>" in answer
    asyncio.run(run())


@pytest.mark.parametrize("change", ["expiry", "set", "clear"])
def test_session_is_revoked_on_api_and_pages(tmp_path: Path, transport: str, change: str) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            now = [1.0]
            server._sessions = operator_auth.Sessions(clock=lambda: now[0])
            _, headers, _ = await _password_login(server)
            credential = {"Cookie": headers["set-cookie"].split(";", 1)[0]}
            assert (await _send(server, "GET /api/nothing-here", credential))[0] == 404
            if change == "expiry":
                now[0] += 604800
            elif change == "set":
                operator_auth.set_password(tmp_path, USER, "new different password")
            else:
                operator_auth.clear_password(tmp_path)
            assert (await _send(server, "GET /api/nothing-here", credential))[0] == 401
            status, _, body = await _send(server, "GET /", credential)
            assert status == 200 and "<html>dashboard</html>" not in body
            assert "No password is set." in body if change == "clear" else "<form" in body
    asyncio.run(run())


def test_logout_ends_session_and_clears_both_cookies(tmp_path: Path, transport: str) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            _, headers, _ = await _password_login(server)
            credential = {"Cookie": headers["set-cookie"].split(";", 1)[0]}
            status, response, _ = await _send(server, "POST /logout", credential)
            assert status == 403
            _policies(response)
            assert (await _send(server, "GET /api/nothing-here", credential))[0] == 404
            status, response, _ = await _send(server, "POST /logout", {
                **credential, "Origin": f"http://127.0.0.1:{server._port}"})
            assert status == 303 and response["location"] == "/login"
            _policies(response)
            assert set(response["set-cookie"].splitlines()) == {
                f"{name}_{server._port}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
                for name in ("looper_session", "looper_operator")}
            assert (await _send(server, "GET /api/nothing-here", credential))[0] == 401
    asyncio.run(run())


def test_status_says_only_a_signed_in_browser_can_sign_out(tmp_path: Path, transport: str) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            server._supervisor = SimpleNamespace(agent_status=lambda: {})
            server._web_adapter = SimpleNamespace(healthcheck=lambda: {
                "channel": "web", "healthy": True, "active_sse_streams": 0})
            _, headers, _ = await _password_login(server)
            session = headers["set-cookie"].split(";", 1)[0]
            token = f"{operator_auth.token_cookie_name(server._port)}={TOKEN}"
            cases = {"password session": ({"Cookie": session}, True),
                     "link session": (await _sign_in(server), True),
                     "token cookie": ({"Cookie": token, "Authorization": f"Bearer {TOKEN}"}, False),
                     "bearer token": ({"Authorization": f"Bearer {TOKEN}"}, False),
                     "both cookies": ({"Cookie": f"{session}; {token}"}, True)}
            for name, (credential, expected) in cases.items():
                status, _, body = await _send(server, "POST /api/v1/system/status", credential, "{}")
                assert status == 200 and json.loads(body)["result"]["can_sign_out"] is expected, name
    asyncio.run(run())


@pytest.mark.parametrize("line", ["OPTIONS /logout", "GET /logout", "OPTIONS /login", "PUT /login"])
def test_sign_in_methods(tmp_path: Path, transport: str, line: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            status, headers, _ = await _send(server, line)
            assert status == 405
            _policies(headers)
    asyncio.run(run())


def test_login_limiter_prevents_scrypt_and_resets(tmp_path: Path, transport: str,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    calls: list[int] = []
    real = operator_auth.hashlib.scrypt

    def scrypt(*args: object, **kwargs: object) -> bytes:
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(operator_auth.hashlib, "scrypt", scrypt)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            now = [1.0]
            server._login_limiter = operator_auth.LoginLimiter(clock=lambda: now[0])
            for _ in range(5):
                assert (await _password_login(server, password="wrong"))[0] == 401
            assert len(calls) == 5
            for _ in range(2):
                status, headers, body = await _password_login(server)
                assert status == 429 and headers["retry-after"] == "60"
                assert "wait" in body and len(calls) == 5
                _policies(headers)
            # A forwarding header from a loopback peer (a proxy on this machine) names the client: its own count.
            assert (await _password_login(server, **{"X-Forwarded-For": "10.0.0.9"}))[0] == 303
            assert server._login_limiter.recent_failures() == 5
            now[0] += 60
            assert (await _password_login(server))[0] == 303
            for _ in range(4):
                assert (await _password_login(server, password="wrong"))[0] == 401
            assert (await _password_login(server))[0] == 303
    asyncio.run(run())


def test_parallel_attempts_cannot_pass_the_limiter_together(tmp_path: Path, transport: str,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    calls: list[int] = []
    real = operator_auth.hashlib.scrypt

    def scrypt(*args: object, **kwargs: object) -> bytes:
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(operator_auth.hashlib, "scrypt", scrypt)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            answers = await asyncio.gather(*(_password_login(server, password="wrong") for _ in range(12)))
            assert sorted(status for status, _, _ in answers) == [401] * 5 + [429] * 7
            assert len(calls) == 5
    asyncio.run(run())


def test_password_cache_reloads_on_change_and_refuses_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    calls: list[Path] = []
    real = operator_auth._parse_password

    def parse(data: bytes | None, path: Path) -> operator_auth.PasswordRecord | None:
        calls.append(path)
        return real(data, path)

    monkeypatch.setattr(operator_auth, "_parse_password", parse)
    server = AgentHTTPServer(runtime_root=tmp_path, web_adapter=SimpleNamespace(),
                             task_router=SimpleNamespace(), supervisor=SimpleNamespace())
    record = server._password_record()
    assert server._password_record() is record and len(calls) == 1
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    assert server._password_record().hash != record.hash and len(calls) == 2
    path = tmp_path / operator_auth.PASSWORD_FILE
    path.chmod(0o644)
    with pytest.raises(operator_auth.OperatorTokenError):
        server._password_record()
    with pytest.raises(operator_auth.OperatorTokenError):
        server._password_record()
    assert len(calls) == 2
    path.chmod(0o600)
    assert server._password_record() and len(calls) == 3
    target = tmp_path / "target"
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises(operator_auth.OperatorTokenError):
        server._password_record()


def test_login_page_escapes_error(tmp_path: Path) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, "memory") as server:
            writer = MemoryWriter()
            await server._login_page(writer, error="<script> & bad")
            assert "&lt;script&gt; &amp; bad" in writer.data.decode()
            assert "<script>" not in writer.data.decode()
            assert "No password is set." in writer.data.decode()
    asyncio.run(run())


def test_many_failed_clients_do_not_lock_a_fresh_one(tmp_path: Path, transport: str) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            server._login_limiter = operator_auth.LoginLimiter(clock=lambda: 1.0)
            for i in range(31):
                server._login_limiter.failure(f"10.0.0.{i}")
            assert (await _password_login(server))[0] == 303
    asyncio.run(run())


@pytest.mark.parametrize("headers", [
    {}, {**NAVIGATE, "Sec-Fetch-Dest": "iframe"}, {**NAVIGATE, "X-Forwarded-For": "10.0.0.8"},
    {**NAVIGATE, "Forwarded": "for=10.0.0.8"}, {**NAVIGATE, "Host": "10.0.0.5:1234"},
])
def test_nonlocal_navigation_requires_password(tmp_path: Path, transport: str, headers: dict[str, str]) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            server._host = "0.0.0.0"
            status, response, body = await _send(server, "GET /", headers)
            assert status == 200 and "<form" in body and "set-cookie" not in response
            _policies(response)
    asyncio.run(run())


@pytest.mark.parametrize("action", ["stop", "turn"])
def test_chat_stop_paths_are_operator(action: str) -> None:
    from looper.agents import api_v1
    assert api_v1.find("POST", "/api/v1/operator_chat/" + action).operator_only


@pytest.mark.parametrize("path", ["/login/", "/logout/", "/login/extra", "/api/login"])
def test_sign_in_paths_are_exact(path: str) -> None:
    assert operator_auth.access(path) is (
        operator_auth.Access.OPERATOR if path.startswith("/api/") else operator_auth.Access.DASHBOARD)
    assert all(operator_auth.access(value) is operator_auth.Access.SIGN_IN for value in ("/login", "/logout"))


def test_password_read_uses_validated_fd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    path = tmp_path / operator_auth.PASSWORD_FILE
    original = operator_auth.load_password(tmp_path)
    target = tmp_path / "target"
    target.write_bytes(b"bad")
    fstat = os.fstat
    swapped = False

    def swap(fd: int) -> os.stat_result:
        nonlocal swapped
        info = fstat(fd)
        if stat.S_ISREG(info.st_mode) and not swapped:
            swapped = True
            path.unlink()
            path.symlink_to(target)
        return info

    monkeypatch.setattr(operator_auth.os, "fstat", swap)
    assert operator_auth.load_password(tmp_path) == original
    assert swapped


def test_password_write_is_atomic_synced_and_handles_partial_writes(tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    write, fsync, replace = os.write, os.fsync, os.replace
    calls: list[str] = []

    def partial(fd: int, data: bytes) -> int:
        calls.append("write")
        return write(fd, data[:10])

    def sync(fd: int) -> None:
        calls.append("fsync")
        fsync(fd)

    def move(src: str, dst: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
        calls.append("replace")
        assert src_dir_fd == dst_dir_fd
        assert stat.S_IMODE(os.stat(src, dir_fd=src_dir_fd).st_mode) == 0o600
        replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(operator_auth.os, "write", partial)
    monkeypatch.setattr(operator_auth.os, "fsync", sync)
    monkeypatch.setattr(operator_auth.os, "replace", move)
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    assert calls[-2:] == ["fsync", "replace"] and calls.count("write") > 1
    assert operator_auth.verify(operator_auth.load_password(tmp_path), USER, PASSWORD)
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.parametrize(("field", "value"), [("n", 2**14), ("n", 2**20), ("r", 1), ("r", 32),
                                               ("p", 1), ("p", 32)])
def test_password_parameter_boundaries_load(tmp_path: Path, field: str, value: int) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    path = tmp_path / operator_auth.PASSWORD_FILE
    data = json.loads(path.read_bytes())
    data[field] = value
    path.write_text(json.dumps(data))
    assert getattr(operator_auth.load_password(tmp_path), field) == value


@pytest.mark.parametrize(("user", "password", "accepted"), [
    ("a", "12345678", True), ("a" * 64, "密码" * 4, True), ("A-_.0", "12345678", True),
    ("", "12345678", False), ("a" * 65, "12345678", False), ("a b", "12345678", False),
    ("é", "12345678", False), ("a", "1234567", False),
])
def test_password_input_bounds(tmp_path: Path, user: str, password: str, accepted: bool) -> None:
    if accepted:
        operator_auth.set_password(tmp_path, user, password)
        assert operator_auth.verify(operator_auth.load_password(tmp_path), user, password)
    else:
        with pytest.raises(ValueError):
            operator_auth.set_password(tmp_path, user, password)
        assert not (tmp_path / operator_auth.PASSWORD_FILE).exists()


@pytest.mark.parametrize("path", ["/login", "/logout"])
def test_sign_in_early_errors_have_security_headers(tmp_path: Path, transport: str, path: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            for fields, expected in [
                ({"Content-Length": "invalid"}, 400), ({"Content-Length": "4097"}, 413),
                ({"Origin": "http://foreign.example"}, 403),
            ]:
                status, headers, _ = await _send(server, f"POST {path}", fields)
                assert status == expected
                _policies(headers)
    asyncio.run(run())


def test_logout_foreign_origin_leaves_session_valid(tmp_path: Path, transport: str) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            _, headers, _ = await _password_login(server)
            credential = {"Cookie": headers["set-cookie"].split(";", 1)[0]}
            status, response, _ = await _send(server, "POST /logout", {
                **credential, "Origin": "http://foreign.example"})
            assert status == 403 and "set-cookie" not in response
            _policies(response)
            assert (await _send(server, "GET /api/nothing-here", credential))[0] == 404
    asyncio.run(run())


async def _both_sessions(server: AgentHTTPServer) -> list[dict[str, str]]:
    """The cookie headers of a sign-in link session and a password session, under this server's cookie name."""
    _, headers, _ = await _password_login(server)
    return [await _sign_in(server), {"Cookie": headers["set-cookie"].split(";", 1)[0]}]


def _on_port(server: AgentHTTPServer, credential: dict[str, str]) -> dict[str, str]:
    """A restarted test server listens on another port, and the cookie's name carries the port."""
    return {"Cookie": f"{server._session_cookie_name()}={credential['Cookie'].split('=', 1)[1]}"}


async def _statuses(server: AgentHTTPServer, sessions: list[dict[str, str]]) -> list[int]:
    """404 for a session the operator gate accepts, 401 for one it refuses."""
    return [(await _send(server, "GET /api/nothing-here", _on_port(server, s)))[0] for s in sessions]


def test_sessions_survive_a_restart(tmp_path: Path, transport: str) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            sessions = await _both_sessions(server)
            assert await _statuses(server, sessions) == [404, 404]
        async with _login_server(tmp_path, transport) as server:
            assert await _statuses(server, sessions) == [404, 404]

    asyncio.run(run())


@pytest.mark.parametrize("change", ["sign-out", "expiry", "api-set", "api-clear", "api-everywhere", "cli-set",
                                    "cli-clear", "cli-everywhere", "session-key", "token"])
def test_an_ended_session_stays_ended_after_a_restart(tmp_path: Path, transport: str, change: str) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)

    async def run() -> None:
        token = TOKEN
        now = [time.time()]
        async with _login_server(tmp_path, transport) as server:
            server._sessions = operator_auth.Sessions(tmp_path, token=TOKEN, clock=lambda: now[0])
            sessions = await _both_sessions(server)
            assert await _statuses(server, sessions) == [404, 404]
            if change == "sign-out":
                for session in sessions:
                    status, _, _ = await _send(server, "POST /logout", {
                        **session, "Origin": f"http://127.0.0.1:{server._port}"})
                    assert status == 303
            elif change == "expiry":
                now[0] += operator_auth.SESSION_TTL_SECONDS
            elif change.startswith("api-"):
                action = {"api-set": "set_password", "api-clear": "clear_password",
                          "api-everywhere": "sign_out_everywhere"}[change]
                unused = await _path(server)
                body = {"password": "replacement-password"} if action == "set_password" else {}
                status, _, answer = await _send(server, f"POST /api/v1/auth/{action}",
                                                {"Authorization": f"Bearer {TOKEN}"}, json.dumps(body))
                assert status == 200, answer
                assert (await _send(server, f"GET {unused}"))[0] == 401
            elif change == "cli-set":
                assert auth_commands.set_password(tmp_path, read_password=lambda _: "replacement-password") == 0
            elif change == "cli-clear":
                assert auth_commands.clear_password(tmp_path) == 0
            elif change == "cli-everywhere":
                assert cli.main(["auth", "sign-out-everywhere", "--runtime-root", str(tmp_path)]) == 0
            elif change == "session-key":
                (tmp_path / operator_auth.SESSION_KEY_FILE).unlink()  # a running server keeps the key it read
            else:
                token = "rotated_" + "c" * 32
            if change not in ("token", "session-key"):
                # The running server sees it at once.
                assert await _statuses(server, sessions) == [401, 401]
        async with _login_server(tmp_path, transport, token) as server:
            if change == "expiry":
                server._sessions = operator_auth.Sessions(tmp_path, token=TOKEN, clock=lambda: now[0])
            # A new operator token does not end browser sessions: they have their own key.
            assert await _statuses(server, sessions) == ([404, 404] if change == "token" else [401, 401])

    asyncio.run(run())


@pytest.mark.parametrize("change", ["set", "clear"])
def test_a_password_change_does_not_bring_an_ended_link_session_back(tmp_path: Path, change: str) -> None:
    sessions = operator_auth.Sessions(tmp_path, token=TOKEN)
    session = sessions.create(operator_auth.LINK_SESSION)
    if change == "set":
        operator_auth.set_password(tmp_path, USER, PASSWORD)
        operator_auth.clear_password(tmp_path)
    else:
        assert not operator_auth.clear_password(tmp_path)  # none was set: the sessions end all the same
    assert not sessions.valid(session, operator_auth.LINK_SESSION)


def test_the_session_store_holds_digests_only(tmp_path: Path) -> None:
    sessions = operator_auth.Sessions(tmp_path, token=TOKEN, clock=lambda: 1000.5)
    link = sessions.create(operator_auth.LINK_SESSION)
    password = sessions.create(b"h" * 32)
    path = tmp_path / operator_auth.SESSIONS_FILE
    text = path.read_text()
    for secret in (link, password, TOKEN, "h" * 32, (b"h" * 32).hex(),
                   hashlib.sha256(TOKEN.encode()).hexdigest(), operator_auth.ensure_session_key(tmp_path).hex()):
        assert secret not in text
    stored = json.loads(text)
    assert stored["version"] == 1
    assert [set(item) for item in stored["sessions"]] == [{"digest", "source", "created", "expires"}] * 2
    assert [item["source"] for item in stored["sessions"]] == ["link", "password"]
    assert all(item["created"] == 1000 and item["expires"] == 1000 + operator_auth.SESSION_TTL_SECONDS
               and re.fullmatch(r"[0-9a-f]{64}", item["digest"]) for item in stored["sessions"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == [operator_auth.SESSIONS_FILE, operator_auth.SESSION_KEY_FILE]


def _break_store(path: Path, damage: str) -> None:
    good = path.read_text()
    if damage in ("mode", "symlink"):
        if damage == "mode":
            path.chmod(0o644)
        else:
            path.rename(path.with_name("elsewhere"))
            path.symlink_to(path.with_name("elsewhere"))
        return
    value = json.loads(good)
    if damage == "version":
        value["version"] = 2
    elif damage == "one-bad-entry":
        value["sessions"].append({**value["sessions"][0], "source": "other"})
    elif damage == "too-long-lived":
        value["sessions"][0]["expires"] += 1
    path.write_text({"empty": "", "truncated": good[:-10], "not-utf8": good, "nested": "[" * 50000,
                     "oversized": good + " " * 70000, "list": "[]"}.get(damage, json.dumps(value)))
    if damage == "not-utf8":
        path.write_bytes(b"\xff\xfe\xff")


@pytest.mark.parametrize("damage", ["empty", "truncated", "not-utf8", "nested", "oversized", "list", "version",
                                    "one-bad-entry", "too-long-lived", "mode", "symlink"])
def test_an_unusable_session_store_accepts_no_session_and_the_server_starts(
        tmp_path: Path, transport: str, damage: str, caplog: pytest.LogCaptureFixture) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            session = await _sign_in(server)
        _break_store(tmp_path / operator_auth.SESSIONS_FILE, damage)
        caplog.clear()
        async with _login_server(tmp_path, "socket") as server:
            assert "no browser session is accepted" in caplog.text  # said at start
            assert await _statuses(server, [session, session]) == [401, 401]
            assert caplog.text.count("no browser session is accepted") == 1
            assert session["Cookie"].split("=", 1)[1] not in caplog.text and TOKEN not in caplog.text
            assert (await _send(server, "GET /api/nothing-here", {"Authorization": f"Bearer {TOKEN}"}))[0] == 404
            # A new sign-in replaces the store; the old session does not come back with it.
            fresh = await _sign_in(server)
            assert await _statuses(server, [session, fresh]) == [401, 404]

    asyncio.run(run())


def test_signing_out_of_an_unusable_store_removes_it(tmp_path: Path) -> None:
    sessions = operator_auth.Sessions(tmp_path, token=TOKEN)
    session = sessions.create(operator_auth.LINK_SESSION)
    path = tmp_path / operator_auth.SESSIONS_FILE
    path.chmod(0o644)
    sessions.end(session)
    assert not path.exists()


def test_a_sign_out_that_cannot_rewrite_the_store_ends_every_session(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = operator_auth.Sessions(tmp_path, token=TOKEN)
    first, second = (sessions.create(operator_auth.LINK_SESSION) for _ in range(2))

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("cannot replace")

    monkeypatch.setattr(operator_auth.os, "replace", fail)
    sessions.end(first)
    assert not sessions.valid(first, operator_auth.LINK_SESSION)
    assert not sessions.valid(second, operator_auth.LINK_SESSION)


def test_a_sign_out_without_the_password_record_ends_the_password_sessions(tmp_path: Path) -> None:
    sessions = operator_auth.Sessions(tmp_path, token=TOKEN)
    link = sessions.create(operator_auth.LINK_SESSION)
    password = sessions.create(b"h" * 32)
    sessions.end(password, None)
    assert not sessions.valid(password, b"h" * 32)
    assert sessions.valid(link, operator_auth.LINK_SESSION)


def test_a_session_that_cannot_be_saved_is_not_signed_in(
        tmp_path: Path, transport: str, monkeypatch: pytest.MonkeyPatch) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            link = await _path(server)

            def fail(*args: object, **kwargs: object) -> None:
                raise OSError("cannot replace")

            monkeypatch.setattr(operator_auth.os, "replace", fail)
            for status, headers, _ in (await _send(server, f"GET {link}"), await _password_login(server)):
                assert status == 503 and "set-cookie" not in headers

    asyncio.run(run())


def test_concurrent_writers_lose_no_session_and_a_clear_ends_the_earlier_ones(tmp_path: Path) -> None:
    path = tmp_path / operator_auth.SESSIONS_FILE
    count = 40

    def run_all(jobs: list) -> list:
        gate = threading.Barrier(len(jobs))
        results: list = [None] * len(jobs)
        errors: list[BaseException] = []

        def worker(index: int) -> None:
            try:
                gate.wait()
                results[index] = jobs[index]()
            except BaseException as exc:  # reported in the test body
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(jobs))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors, errors
        return results

    def create() -> str:
        return operator_auth.Sessions(tmp_path, token=TOKEN).create(operator_auth.LINK_SESSION)

    def valid(session_id: str) -> bool:
        return operator_auth.Sessions(tmp_path, token=TOKEN).valid(session_id, operator_auth.LINK_SESSION)

    def stored_count() -> int:
        # A clear that runs last unlinks the store. No file means no sessions.
        try:
            text = path.read_text()
        except FileNotFoundError:
            return 0
        return len(json.loads(text)["sessions"])

    for _ in range(3):
        before = run_all([create] * count)
        assert stored_count() == count
        assert all(valid(session_id) for session_id in before)
        # A clear racing with more sign-ins: each racer is either wiped or kept, and the store stays whole.
        racers = run_all([operator_auth.Sessions(tmp_path, token=TOKEN).clear, *[create] * count])[1:]
        assert not any(valid(session_id) for session_id in before)
        survivors = [session_id for session_id in racers if valid(session_id)]
        if not survivors:
            assert not path.exists() or stored_count() == 0
        assert stored_count() == len(survivors)
        operator_auth.Sessions(tmp_path, token=TOKEN).clear()
        after = run_all([create] * count)
        assert not any(valid(session_id) for session_id in before + racers)
        assert all(valid(session_id) for session_id in after)
        assert stored_count() == count
        operator_auth.Sessions(tmp_path, token=TOKEN).clear()


@pytest.mark.parametrize("step", ["link", "password", "sign-out"])
def test_signing_in_and_out_does_not_hold_the_event_loop(tmp_path: Path, transport: str, step: str,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    operator_auth.set_password(tmp_path, USER, PASSWORD)
    started = threading.Event()
    release = threading.Event()
    threads: list[int] = []

    def blocked(original):
        def wrapper(*args: object, **kwargs: object) -> object:
            started.set()
            threads.append(threading.get_ident())
            release.wait(10 * time_scale())
            return original(*args, **kwargs)
        return wrapper

    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            cookie: dict[str, str] = {}
            origin = {"Origin": f"http://127.0.0.1:{server._port}"}
            if step == "sign-out":
                cookie = await _sign_in(server)
            link = await _path(server) if step == "link" else ""
            name = "end" if step == "sign-out" else "create"
            monkeypatch.setattr(server._sessions, name, blocked(getattr(server._sessions, name)))
            if step == "link":
                request = _send(server, f"GET {link}")
            elif step == "password":
                request = _password_login(server)
            else:
                request = _send(server, "POST /logout", {**cookie, **origin})
            task = asyncio.ensure_future(request)
            try:
                while not started.is_set():
                    await asyncio.sleep(0.01)
                # The write is parked in a worker thread; the loop answers another request meanwhile.
                status, _, _ = await asyncio.wait_for(_send(server, "GET /login"), timeout=5 * time_scale())
                assert status == 200 and not task.done()
            finally:
                release.set()
            status, _, _ = await asyncio.wait_for(task, timeout=10 * time_scale())
            assert status in (200, 303)
            assert threads and threads[0] != threading.get_ident()
    asyncio.run(run())


def test_expired_sessions_are_pruned_at_start_and_on_sign_in(tmp_path: Path) -> None:
    path = tmp_path / operator_auth.SESSIONS_FILE
    old = operator_auth.Sessions(tmp_path, token=TOKEN, clock=lambda: 1000.0)
    old.create(operator_auth.LINK_SESSION)

    def entries() -> list:
        return json.loads(path.read_text())["sessions"]

    async def run() -> None:
        assert len(entries()) == 1
        async with _login_server(tmp_path, "socket"):
            assert entries() == []

    asyncio.run(run())
    old.create(operator_auth.LINK_SESSION)
    operator_auth.Sessions(tmp_path, token=TOKEN).create(operator_auth.LINK_SESSION)
    assert len(entries()) == 1


DASHBOARD_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data: blob:; "
    "connect-src 'self'; manifest-src 'self'; worker-src 'self'; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'")


@pytest.mark.parametrize("path", ["/", "/index.html", "/tasks/task-1", "/assets/app.js"])
def test_dashboard_responses_restrict_remote_content(tmp_path: Path, transport: str, path: str) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, transport) as server:
            status, headers, _ = await _send(server, f"GET {path}", await _sign_in(server))
            assert status == 200
            assert headers["content-security-policy"] == DASHBOARD_POLICY
            assert headers["referrer-policy"] == "same-origin"

    asyncio.run(run())
