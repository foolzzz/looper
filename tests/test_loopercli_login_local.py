"""``loopercli login --local``: a client token made on this machine's own server, with no operator token on disk."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from looper import loopercli
from looper.agents import operator_auth, server_address
from tests.test_loopercli import Server, _send


class _Looper(Server):
    def __init__(self, operator: str, *, conflicts: int = 0) -> None:
        self.operator = operator
        self.conflicts = conflicts
        self.names: list[str] = []
        super().__init__(self._respond)

    def _respond(self, handler, request) -> None:
        method, path, headers, body = request
        auth = headers.get("authorization")
        if path == "/api/v1/clients/create" and auth == f"Bearer {self.operator}":
            self.names.append(body["name"])
            if self.conflicts:
                self.conflicts -= 1
                _send(handler, 409, {"status": "error", "error": {"code": "conflict", "message": "taken"}})
            else:
                _send(handler, 200, {"status": "ok", "result": {"client": {"name": body["name"]}, "token": "lpc_made"}})
        elif path == "/api/v1/whoami" and auth == "Bearer lpc_made":
            _send(handler, 200, {"status": "ok", "result": {"principal": "client", "client": {"name": "x"}}})
        else:
            _send(handler, 401, {"status": "error", "error": {"code": "unauthorized", "message": "no"}})


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "root"
    path.mkdir(mode=0o700)
    return path


def _publish(root: Path, server: Server, host: str = "127.0.0.1") -> server_address.Publication:
    return server_address.Publication(root, host, server.httpd.server_address[1])


def test_login_local_writes_a_client_token_and_never_the_operator_token(root: Path, tmp_path: Path) -> None:
    operator = operator_auth.ensure_token(root)
    server = _Looper(operator)
    publication = _publish(root, server)
    client = tmp_path / "config" / "client.json"
    try:
        message = loopercli.login_local(root, client)
    finally:
        publication.close()
        server.close()
    assert message.startswith('signed in as API client "loopercli local"')
    assert stat.S_IMODE(client.stat().st_mode) == 0o600
    data = json.loads(client.read_text())
    assert data == {"url": server.url, "token": "lpc_made"}
    assert operator not in client.read_text()
    # The operator token went only to the server of this runtime root, over loopback.
    assert all(request[2]["authorization"] in (f"Bearer {operator}", "Bearer lpc_made") for request in server.requests)
    assert [request[1] for request in server.requests] == ["/api/v1/clients/create", "/api/v1/whoami"]


def test_an_existing_client_file_is_kept_unless_forced(root: Path, tmp_path: Path) -> None:
    operator = operator_auth.ensure_token(root)
    server = _Looper(operator)
    publication = _publish(root, server)
    client = tmp_path / "client.json"
    loopercli.write_client(client, server.url, "lpc_old")
    try:
        assert "kept" in loopercli.login_local(root, client)
        assert server.requests == []
        assert json.loads(client.read_text())["token"] == "lpc_old"
        loopercli.login_local(root, client, force=True)
    finally:
        publication.close()
        server.close()
    assert json.loads(client.read_text())["token"] == "lpc_made"


def test_a_taken_name_gets_a_suffix(root: Path, tmp_path: Path) -> None:
    operator = operator_auth.ensure_token(root)
    server = _Looper(operator, conflicts=1)
    publication = _publish(root, server)
    try:
        loopercli.login_local(root, tmp_path / "client.json")
    finally:
        publication.close()
        server.close()
    assert server.names[0] == "loopercli local" and server.names[1].startswith("loopercli local ")
    from looper.db import api_clients

    assert all(api_clients.NAME_PATTERN.fullmatch(name) for name in server.names)  # the real server's rule


def test_a_server_that_is_not_on_this_machine_is_refused_and_gets_no_token(root: Path, tmp_path: Path) -> None:
    operator = operator_auth.ensure_token(root)
    server = _Looper(operator)
    publication = _publish(root, server, host="192.0.2.5")
    client = tmp_path / "client.json"
    try:
        with pytest.raises(loopercli.ClientError, match="loopback"):
            loopercli.login_local(root, client)
    finally:
        publication.close()
        server.close()
    assert server.requests == [] and not client.exists()


def test_without_a_running_server_nothing_is_written(root: Path, tmp_path: Path) -> None:
    operator_auth.ensure_token(root)
    client = tmp_path / "client.json"
    with pytest.raises(loopercli.ClientError, match="not running"):
        loopercli.login_local(root, client)
    assert not client.exists()


def test_the_command_line_reaches_the_same_function(root: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    operator = operator_auth.ensure_token(root)
    server = _Looper(operator)
    publication = _publish(root, server)
    client = tmp_path / "client.json"
    try:
        code = loopercli.main(["--client-file", str(client), "login", "--local", "--runtime-root", str(root)])
    finally:
        publication.close()
        server.close()
    assert code == 0 and json.loads(client.read_text())["token"] == "lpc_made"
    assert "lpc_made" not in capsys.readouterr().out
