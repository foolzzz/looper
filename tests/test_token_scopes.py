"""The operator token and the agents' tokens are taken from this machine only; browser sessions have their own key."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

import pytest

from looper.agents import operator_auth
from tests.test_operator_auth import AGENT, TOKEN, MemoryWriter, _login_server, _request

OWN = "10.0.0.5"
LAN = "10.0.0.9"


async def _send(server, line: str, headers: dict[str, str] | None = None, body: str = "", *,
                peer: str = "127.0.0.1", sock: str = "127.0.0.1", host: str | None = None):
    fields = dict(headers or {})
    if host is not None:
        fields["Host"] = host
    reader = asyncio.StreamReader()
    reader.feed_data(_request(server._port, line, fields, body).encode())
    reader.feed_eof()
    writer = MemoryWriter()
    writer.peer, writer.sock = peer, sock
    await server._handle_connection(reader, writer)
    head, _, payload = writer.data.decode().partition("\r\n\r\n")
    lines = head.split("\r\n")
    return int(lines[0].split()[1]), {k.lower(): v for k, v in (f.split(": ", 1) for f in lines[1:])}, payload


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- direct_local ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("peer", "host", "extra", "listen", "bind", "expected"), [
    ("127.0.0.1", "127.0.0.1:8767", {}, "127.0.0.1", "127.0.0.1", True),
    ("::1", "[::1]:8767", {}, "::1", "::1", True),
    ("::ffff:127.0.0.1", "localhost:8767", {}, "::ffff:127.0.0.1", "::", True),   # a dual-stack socket's loopback
    ("127.0.0.1", "localhost", {}, "10.0.0.5", "0.0.0.0", True),
    (OWN, f"{OWN}:8767", {}, OWN, OWN, True),                                     # bound to one address: its own
    (OWN, "127.0.0.1:8767", {}, OWN, OWN, True),
    (OWN, "mac.local:8767", {}, OWN, "mac.local", True),                          # bound by name
    (LAN, f"{OWN}:8767", {}, OWN, OWN, False),                                    # another machine
    (LAN, "127.0.0.1:8767", {}, OWN, OWN, False),
    (LAN, "127.0.0.1:8767", {}, OWN, "0.0.0.0", False),
    ("127.0.0.1", f"{OWN}:8767", {}, OWN, "0.0.0.0", True),                       # this machine, by its own address
    ("127.0.0.1", f"{LAN}:8767", {}, OWN, "0.0.0.0", False),                      # a Host that is not this machine's
    ("127.0.0.1", "dash.example", {}, "127.0.0.1", "127.0.0.1", False),
    ("127.0.0.1", "127.0.0.1", {"x-forwarded-for": "10.0.0.8"}, "127.0.0.1", "127.0.0.1", False),
    ("127.0.0.1", "127.0.0.1", {"forwarded": "for=10.0.0.8"}, "127.0.0.1", "127.0.0.1", False),
    (OWN, f"{OWN}", {"x-forwarded-for": "10.0.0.8"}, OWN, OWN, False),
    *[("127.0.0.1", "127.0.0.1", {name: "x"}, "127.0.0.1", "127.0.0.1", False)  # any other sign of a proxy
      for name in ("x-real-ip", "x-forwarded-host", "x-forwarded-proto", "via")],
    (None, "127.0.0.1", {}, "127.0.0.1", "127.0.0.1", False),
    ("127.0.0.1", "", {}, "127.0.0.1", "127.0.0.1", False),                       # no Host is not a local client
])
def test_direct_local(peer, host, extra, listen, bind, expected) -> None:
    headers = {"host": host, **extra}
    assert operator_auth.direct_local(headers, peer_host=peer, listen_host=listen, bind_host=bind) is expected


def test_a_wildcard_listener_has_no_address_of_its_own() -> None:
    for wildcard in ("0.0.0.0", "::", "", None):
        assert not operator_auth.direct_local({"host": "0.0.0.0"}, peer_host="0.0.0.0", listen_host=wildcard,
                                              bind_host=wildcard)


# --- the operator token ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("peer", "host", "extra", "status"), [
    ("127.0.0.1", None, {}, 404),                                  # this machine: accepted (the path is unknown)
    (LAN, f"{OWN}:1", {}, 401),                                    # another machine
    (LAN, None, {}, 401),
    ("127.0.0.1", f"{OWN}:1", {}, 401),                            # a wildcard bind reached through a LAN name
    ("127.0.0.1", None, {"X-Forwarded-For": "10.0.0.8"}, 401),     # a same-machine reverse proxy
    ("127.0.0.1", None, {"Forwarded": "for=10.0.0.8"}, 401),
    ("127.0.0.1", None, {"X-Real-IP": "10.0.0.8"}, 401),
    ("127.0.0.1", None, {"X-Forwarded-Proto": "https"}, 401),
])
def test_the_operator_token_is_taken_from_this_machine_only(tmp_path: Path, peer: str, host: str | None,
                                                            extra: dict[str, str], status: int) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, "memory") as server:
            server._host = "0.0.0.0"
            got, headers, body = await _send(server, "GET /api/nothing-here", {**_bearer(TOKEN), **extra},
                                             peer=peer, host=host)
            assert got == status
            if status == 401:
                assert TOKEN not in body and json.loads(body)["error"] == operator_auth.NOT_LOCAL
                assert headers["www-authenticate"] == 'Bearer realm="looper"'

    asyncio.run(run())


def test_a_session_works_from_anywhere_and_a_token_does_not(tmp_path: Path) -> None:
    operator_auth.set_password(tmp_path, "owner", "correct horse battery")

    async def run() -> None:
        async with _login_server(tmp_path, "memory") as server:
            server._host = "0.0.0.0"
            session_id = await asyncio.to_thread(server._sessions.create, operator_auth.LINK_SESSION)
            cookie = {"Cookie": f"{operator_auth.session_cookie_name(server._port)}={session_id}"}
            # A session made by a link: valid, from a LAN peer too (a browser signed in elsewhere is the point).
            assert (await _send(server, "GET /api/nothing-here", cookie, peer=LAN, host=f"{OWN}:1"))[0] == 404
            assert (await _send(server, "GET /api/nothing-here", _bearer(TOKEN), peer=LAN, host=f"{OWN}:1"))[0] == 401

    asyncio.run(run())


def test_a_server_bound_to_one_address_serves_its_own_connection(tmp_path: Path) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, "memory") as server:
            server._host = OWN
            own = {"peer": OWN, "sock": OWN, "host": f"{OWN}:1"}
            assert (await _send(server, "GET /api/nothing-here", _bearer(TOKEN), **own))[0] == 404
            assert (await _send(server, "GET /api/agent/v1/tools", _bearer(AGENT), **own))[0] == 200
            # Another machine reaching the same address is not "itself".
            other = {"peer": LAN, "sock": OWN, "host": f"{OWN}:1"}
            assert (await _send(server, "GET /api/nothing-here", _bearer(TOKEN), **other))[0] == 401
            assert (await _send(server, "GET /api/agent/v1/tools", _bearer(AGENT), **other))[0] == 401

    asyncio.run(run())


def test_the_memory_credential_is_taken_from_this_machine_only(tmp_path: Path) -> None:
    retrieval = operator_auth.retrieval_token(TOKEN)
    headers = {"host": "127.0.0.1:1", "authorization": f"Bearer {retrieval}"}
    assert operator_auth.is_retrieval(headers, token=TOKEN, peer_host="127.0.0.1", listen_host="127.0.0.1")
    assert operator_auth.is_retrieval({**headers, "host": f"{OWN}:1"}, token=TOKEN, peer_host=OWN, listen_host=OWN)
    assert not operator_auth.is_retrieval(headers, token=TOKEN, peer_host=LAN, listen_host=OWN)
    assert not operator_auth.is_retrieval({**headers, "x-forwarded-for": "10.0.0.8"}, token=TOKEN,
                                          peer_host="127.0.0.1", listen_host="127.0.0.1")


# --- agent tokens ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("peer", "host", "extra", "status"), [
    ("127.0.0.1", None, {}, 200),
    (LAN, f"{OWN}:1", {}, 401),
    (LAN, None, {}, 401),
    ("127.0.0.1", None, {"X-Forwarded-For": "10.0.0.8"}, 401),
    ("127.0.0.1", f"{OWN}:1", {}, 401),
])
def test_agent_tokens_are_taken_from_this_machine_only(tmp_path: Path, peer: str, host: str | None,
                                                       extra: dict[str, str], status: int) -> None:
    async def run() -> None:
        async with _login_server(tmp_path, "memory") as server:
            server._host = "0.0.0.0"
            got, _, body = await _send(server, "GET /api/agent/v1/tools", {**_bearer(AGENT), **extra},
                                       peer=peer, host=host)
            assert got == status and AGENT not in body

    asyncio.run(run())


# --- the session key -------------------------------------------------------------------------------------------


def test_the_session_key_is_its_own_private_file(tmp_path: Path) -> None:
    key = operator_auth.ensure_session_key(tmp_path)
    path = tmp_path / operator_auth.SESSION_KEY_FILE
    assert len(key) == 32 and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert operator_auth.ensure_session_key(tmp_path) == key


def test_a_new_operator_token_keeps_sessions_and_a_new_key_ends_them(tmp_path: Path) -> None:
    sessions = operator_auth.Sessions(tmp_path, token="operator_" + "a" * 32)
    session_id = sessions.create(operator_auth.LINK_SESSION)
    # Another token (the file was replaced and the server restarted): same root, same key.
    assert operator_auth.Sessions(tmp_path, token="operator_" + "z" * 32).valid(session_id, operator_auth.LINK_SESSION)
    (tmp_path / operator_auth.SESSION_KEY_FILE).unlink()
    assert not operator_auth.Sessions(tmp_path, token="operator_" + "a" * 32).valid(
        session_id, operator_auth.LINK_SESSION)


def test_the_token_cannot_make_a_session_digest(tmp_path: Path) -> None:
    session_id = operator_auth.Sessions(tmp_path, token=TOKEN).create(operator_auth.LINK_SESSION)
    forged = operator_auth.Sessions(tmp_path, token=TOKEN)
    forged._key = TOKEN.encode()  # what the digests were keyed with before the session key existed
    assert not forged.valid(session_id, operator_auth.LINK_SESSION)


def test_an_unusable_session_key_means_no_session(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    sessions = operator_auth.Sessions(tmp_path, token=TOKEN)
    session_id = sessions.create(operator_auth.LINK_SESSION)
    path = tmp_path / operator_auth.SESSION_KEY_FILE
    path.chmod(0o644)
    fresh = operator_auth.Sessions(tmp_path, token=TOKEN)
    assert not fresh.valid(session_id, operator_auth.LINK_SESSION)
    with pytest.raises(operator_auth.OperatorTokenError):
        fresh.create(operator_auth.LINK_SESSION)
    assert session_id not in caplog.text


# --- on real sockets ---------------------------------------------------------------------------------------------


def _own_address() -> str | None:
    """This machine's address on its default route (no packet is sent), or None when it has none besides loopback."""
    import ipaddress
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
    except OSError:
        return None
    return None if ipaddress.ip_address(address).is_loopback else address


@pytest.mark.parametrize("bind", ["127.0.0.1", "own"])
def test_tokens_work_from_the_machine_itself_on_a_real_socket(tmp_path: Path, bind: str) -> None:
    from types import SimpleNamespace

    from looper.agents.http_server import AgentHTTPServer
    from tests.test_operator_auth import ManagerOps

    host = _own_address() if bind == "own" else bind
    if host is None:
        pytest.skip("this machine has no address besides loopback")

    async def run() -> None:
        (tmp_path / "index.html").write_text("<html>dashboard</html>")
        server = AgentHTTPServer(host=host, port=0, operator_token=TOKEN, static_dir=tmp_path, runtime_root=tmp_path,
                                 web_adapter=SimpleNamespace(), task_router=SimpleNamespace(),
                                 supervisor=SimpleNamespace(), manager_ops=ManagerOps())
        await server.start()
        try:
            port = server._server.sockets[0].getsockname()[1]

            async def get(path: str, token: str) -> int:
                # What Looper's own callers send: the address the server was told to use, as Host.
                reader, writer = await asyncio.open_connection(host, port)
                authority = f"{host}:{port}"
                writer.write(f"GET {path} HTTP/1.1\r\nHost: {authority}\r\nAuthorization: Bearer {token}\r\nConnection: close\r\n\r\n"
                             .encode())
                await writer.drain()
                raw = await asyncio.wait_for(reader.read(), timeout=5)
                writer.close()
                return int(raw.split()[1])

            assert await get("/api/agent/v1/tools", AGENT) == 200
            assert await get("/api/nothing-here", TOKEN) == 404  # the operator token is taken: the path is unknown
            assert await get("/api/agent/v1/tools", "wrong") == 401
        finally:
            await server.stop()

    asyncio.run(run())
