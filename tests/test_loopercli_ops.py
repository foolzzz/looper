"""Operator credentials are transient; portable configuration travels through OpenAPI."""

import errno
import io
import json
import sys

import pytest

from looper import loopercli
from looper.agents import api_v1
from tests.test_loopercli import FakeLooper, Server, _send, write_client_file


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LOOPER_OPERATOR_TOKEN_FILE", raising=False)
    monkeypatch.delenv("LOOPER_RUNTIME_ROOT", raising=False)


@pytest.mark.parametrize("source", ["file", "stdin"])
def test_operator_confirm_keeps_the_request_principal_and_session(tmp_path, monkeypatch, capsys, source):
    token = "transient-chat-policy-operator"
    token_file = tmp_path / "operator-token"
    token_file.write_text(token + "\n")
    token_file.chmod(0o600)
    pending = {}

    def respond(handler, request):
        _, path, headers, body = request
        identity = (headers.get("authorization"), headers.get("x-looper-session"))
        assert identity == (f"Bearer {token}", "chat-policy")
        if path.endswith("openapi.json"):
            _send(handler, 200, api_v1.document())
        elif path.endswith("manager_chat_bindings/put"):
            assert body["sender_policy"] == "chat"
            pending[identity] = body
            _send(handler, 202, {"status": "needs_confirmation", "confirmation_id": "cnf-chat-policy",
                                 "impact": "Open this chat to everyone?", "expires_in_seconds": 300})
        else:
            assert path == "/api/v1/confirm" and body == {"confirmation_id": "cnf-chat-policy"}
            _send(handler, 200, {"status": "ok", "result": {"binding": pending.pop(identity)}})

    server = Server(respond)
    try:
        client_file = tmp_path / "client.json"
        credentials = ["--url", server.url, "--operator-token-file", str(token_file) if source == "file" else "-"]
        base = ["--client-file", str(client_file), "--session", "chat-policy", "--json"]
        monkeypatch.setattr(sys, "stdin", io.StringIO(token + "\n"))
        assert loopercli.main([*base, "manager-chat-bindings", "put", "--channel-id", "channel-lark",
                               "--chat-id", "oc_example", "--manager-id", "manager", "--sender-policy", "chat",
                               *credentials]) == 3
        assert json.loads(capsys.readouterr().out)["status"] == "needs_confirmation"
        monkeypatch.setattr(sys, "stdin", io.StringIO(token + "\n"))
        before_confirm = len(server.requests)
        assert loopercli.main([*base, "confirm", "cnf-chat-policy", *credentials]) == 0
        answer = json.loads(capsys.readouterr().out)
        assert answer["result"]["binding"]["sender_policy"] == "chat" and not pending
        assert len(server.requests) == before_confirm + 1  # Confirmation stays usable without API discovery.
        assert not client_file.exists()
    finally:
        server.close()


@pytest.mark.parametrize("source", ["stdin", "file", "unsafe", "symlink"])
@pytest.mark.parametrize("action", ["set-password", "clear-password"])
def test_auth_operator_token_sources(tmp_path, monkeypatch, capsys, source, action):
    token = "operator-secret-without-client-prefix"
    path = tmp_path / "operator-token"
    path.write_text(token + "\n")
    path.chmod(0o644 if source == "unsafe" else 0o600)
    if source == "symlink":
        link = tmp_path / "link"
        link.symlink_to(path)
        path = link
    monkeypatch.setattr(sys, "stdin", io.StringIO(token + "\n"))
    passwords = iter(["new-password", "new-password"])
    monkeypatch.setattr(loopercli.getpass, "getpass", lambda prompt: next(passwords))
    def respond(handler, request):
        assert request[2]["authorization"] == f"Bearer {token}"
        _send(handler, 200, api_v1.document() if request[1].endswith("openapi.json")
              else {"status": "ok", "result": {"password_set": True, "user": "admin"}})
    server = Server(respond)
    try:
        client_file = tmp_path / "client.json"
        argv = ["--client-file", str(client_file), "auth", action, "--url", server.url]
        if source != "stdin":
            argv += ["--operator-token-file", str(path)]
        assert loopercli.main(argv) == (4 if source in ("unsafe", "symlink") else 0)
        output = capsys.readouterr()
        assert token not in output.out + output.err and "new-password" not in output.out + output.err
        assert token not in argv and not client_file.exists()
        if source in ("unsafe", "symlink"):
            assert "0600" in output.err and not server.requests
        else:
            assert server.requests[-1][1:] == ("/api/v1/auth/" + action.replace("-", "_"),
                server.requests[-1][2], {"user": "admin", "password": "new-password"} if action == "set-password" else {})
    finally:
        server.close()


def test_auth_sign_out_everywhere_sends_the_operator_token_only(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("operator-token\n"))
    def respond(handler, request):
        _send(handler, 200, api_v1.document() if request[1].endswith("openapi.json")
              else {"status": "ok", "result": {"signed_out": True}})
    server = Server(respond)
    try:
        assert loopercli.main(["auth", "sign-out-everywhere", "--url", server.url]) == 0
        assert server.requests[-1][1] == "/api/v1/auth/sign_out_everywhere" and server.requests[-1][3] == {}
        assert server.requests[-1][2]["authorization"] == "Bearer operator-token"
        assert "operator-token" not in "".join(capsys.readouterr())
    finally:
        server.close()


def test_auth_mismatch_does_not_send_password(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("operator-token\n"))
    passwords = iter(["first-password", "second-password"])
    monkeypatch.setattr(loopercli.getpass, "getpass", lambda prompt: next(passwords))
    server = Server(lambda handler, request: _send(handler, 200, api_v1.document()))
    try:
        assert loopercli.main(["auth", "set-password", "--url", server.url]) == 2
        assert not any(request[0] == "POST" for request in server.requests)
        output = capsys.readouterr()
        assert "passwords differ" in output.err and "first-password" not in output.err
    finally:
        server.close()


def test_auth_refuses_token_arguments_without_echoing_them(capsys):
    assert loopercli.main(["auth", "clear-password", "--token", "operator-secret"]) == 2
    captured = capsys.readouterr()
    assert "operator-secret" not in captured.out + captured.err


def test_auth_does_not_fall_back_to_echoed_password_input(monkeypatch, capsys):
    import warnings
    monkeypatch.setattr(sys, "stdin", io.StringIO("operator-token\n"))
    def unavailable(prompt):
        warnings.warn("cannot control terminal echo", loopercli.getpass.GetPassWarning)
        raise AssertionError("must stop before reading echoed input")
    monkeypatch.setattr(loopercli.getpass, "getpass", unavailable)
    assert loopercli.main(["auth", "set-password"]) == 2
    assert "echo disabled" in capsys.readouterr().err


def test_doctor_and_config_commands_use_openapi(tmp_path, monkeypatch, capsys):
    document = {"format": "looper-config/v4", "projects": []}
    def respond(handler, request):
        path = request[1]
        result = ({"document": document} if path.endswith("config/export") else
                  {"import_id": "cfgimp-test", "plan": {}} if path.endswith("import_preview") else
                  {"checks": [{"id": "pg_dump", "status": "warn"}]})
        _send(handler, 200, api_v1.document() if path.endswith("openapi.json") else {"status": "ok", "result": result})
    server = Server(respond)
    client = tmp_path / "client.json"
    client.write_text(json.dumps({"url": server.url, "token": "lpc_test"}))
    client.chmod(0o600)
    token_file = tmp_path / "operator-token"
    token_file.write_text("doctor-test-operator\n")
    token_file.chmod(0o600)
    base = ["--client-file", str(client)]
    op = ["--url", server.url, "--operator-token-file", str(token_file)]
    exported = tmp_path / "portable.json"
    try:
        # The self checks and the configuration carry the server's settings: the operator's, not an API client's.
        assert loopercli.main([*base, "doctor", *op]) == 0
        assert all(request[2].get("authorization") == "Bearer doctor-test-operator" for request in server.requests)
        assert loopercli.main([*base, "config", "export", str(exported), "--include-secrets", *op]) == 0
        assert json.loads(exported.read_text()) == document
        assert exported.stat().st_mode & 0o777 == 0o600
        assert loopercli.main([*base, "config", "import", str(exported), *op]) == 0
        assert server.requests[-1][3] == {"document": document}
        assert loopercli.main([*base, "config", "import", "--apply", "cfgimp-test", *op]) == 0
        assert server.requests[-1][3] == {"import_id": "cfgimp-test"}
        assert loopercli.main([*base, "config", "import", "--cancel", "cfgimp-test", *op]) == 0
        assert server.requests[-1][1] == "/api/v1/config/import_cancel"
        assert server.requests[-1][3] == {"import_id": "cfgimp-test"}
    finally:
        server.close()


class _Base(list):
    """The global options, and ``op``: the operator credentials that configuration commands now need."""

    op: list[str]


@pytest.fixture
def config_cli(tmp_path):
    server = FakeLooper()
    client = write_client_file(tmp_path / "client.json", server.url)
    token_file = tmp_path / "operator-token"
    server.token = "operator-config-test"  # the fake accepts the one token it is given
    token_file.write_text(server.token + "\n")
    token_file.chmod(0o600)
    base = _Base(["--client-file", str(client)])
    base.op = ["--url", server.url, "--operator-token-file", str(token_file)]
    try:
        yield server, base
    finally:
        server.close()


@pytest.mark.parametrize("arguments", [
    ["config.json", "--apply", "cfgimp-test"],
    ["config.json", "--cancel", "cfgimp-test"],
    ["--apply", "cfgimp-test", "--cancel", "cfgimp-test"],
])
def test_config_import_actions_are_exclusive(config_cli, arguments):
    server, base = config_cli
    assert loopercli.main([*base, "config", "import", *arguments, *base.op]) == 2
    assert not server.requests


@pytest.mark.parametrize("command,flags,body", [
    ("get", [], {}), ("update", ["--enabled", "true"], {"enabled": True}),
    ("update", ["--enabled", "false"], {"enabled": False}),
    ("update", ["--enabled", "null"], {"enabled": None}),
])
def test_generated_card_actions_commands_use_operator_credentials(tmp_path, capsys, command, flags, body):
    token_file = tmp_path / "operator-token"
    token_file.write_text("card-actions-test-operator\n")
    token_file.chmod(0o600)

    def respond(handler, request):
        assert request[2]["authorization"] == "Bearer card-actions-test-operator"
        _send(handler, 200, api_v1.document() if request[1].endswith("openapi.json") else
              {"status": "ok", "result": {"enabled": body.get("enabled") is True}})

    server = Server(respond)
    try:
        assert loopercli.main(["--client-file", str(tmp_path / "unused.json"), "--json", "card-actions", command,
            "--url", server.url, "--operator-token-file", str(token_file), *flags]) == 0
        assert server.requests[-1][0:2] == ("POST", "/api/v1/card_actions/" + command)
        assert server.requests[-1][3] == body
    finally:
        server.close()


@pytest.mark.parametrize("group, action, flags, expected", [
    ("manager-sessions", "list", [], {}),
    ("manager-sessions", "create", ["--name", "Release notes"], {"name": "Release notes"}),
    ("operator-chat", "messages", ["--session-id", "named-thread"], {"session_id": "named-thread"}),
    ("operator-chat", "send", ["--session-id", "named-thread", "--text", "Hello"],
     {"session_id": "named-thread", "text": "Hello"}),
])
def test_generated_named_session_commands(tmp_path, group, action, flags, expected):
    token_file = tmp_path / "operator-token"
    token_file.write_text("operator-test-token\n")
    token_file.chmod(0o600)

    def respond(handler, request):
        assert request[2]["authorization"] == "Bearer operator-test-token"
        _send(handler, 200, api_v1.document() if request[1].endswith("openapi.json") else
              {"status": "ok", "result": {}})

    server = Server(respond)
    try:
        assert loopercli.main(["--client-file", str(tmp_path / "unused.json"), "--json", group, action,
            "--url", server.url, "--operator-token-file", str(token_file), *flags]) == 0
        assert server.requests[-1][0:2] == ("POST", f"/api/v1/{group.replace('-', '_')}/{action}")
        assert server.requests[-1][3] == expected
    finally:
        server.close()


@pytest.mark.parametrize("action", ["preview", "apply", "confirm"])
@pytest.mark.parametrize("as_json", [False, True])
def test_config_import_prints_the_complete_plan(config_cli, tmp_path, capsys, action, as_json):
    server, base = config_cli
    plan = {"applied": action != "preview", "counts": {"projects": {"added": 8}},
            "changes": [{"section": "projects", "key": f"project-{index}", "action": "added"}
                        for index in range(8)],
            "need_secret": [{"section": "accounts", "key": "provider", "names": ["provider-token"]}],
            "notes": ["legacy configuration migrated"]}
    answer = {"status": "ok", "result": {"import_id": "cfgimp-test", "plan": plan}}
    server.answers.append((200, answer))
    source = tmp_path / "config.json"
    source.write_text("{}")
    arguments = [str(source)] if action == "preview" else ["--apply", "cfgimp-test"]
    command = (["confirm", "cnf-test"] if action == "confirm" else ["config", "import", *arguments]) + base.op
    assert loopercli.main([*base, *(["--json"] if as_json else []), *command]) == 0
    output = capsys.readouterr().out
    if as_json:
        assert json.loads(output) == answer
    else:
        assert "import_id: cfgimp-test" in output
        assert json.loads(output.split("plan: ", 1)[1]) == plan


def test_config_export_uses_utf8_under_a_non_utf8_default(config_cli, tmp_path, monkeypatch):
    server, base = config_cli
    document = {"format": "looper-config/v4", "projects": [{"name": "配置项目"}]}
    server.answers.append((200, {"status": "ok", "result": {"document": document}}))
    fdopen = loopercli.os.fdopen
    def non_utf8_default(fd, mode, **kwargs):
        kwargs.setdefault("encoding", "ascii")
        return fdopen(fd, mode, **kwargs)
    monkeypatch.setattr(loopercli.os, "fdopen", non_utf8_default)
    destination = tmp_path / "export.json"
    assert loopercli.main([*base, "config", "export", str(destination), *base.op]) == 0
    assert json.loads(destination.read_text(encoding="utf-8")) == document
    assert destination.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("failure", ["open", "write", "close", "encoding"])
def test_config_export_removes_a_partial_file_on_failure(config_cli, tmp_path, monkeypatch, capsys, failure):
    server, base = config_cli
    server.answers.append((200, {"status": "ok", "result": {"document": {"format": "looper-config/v4"}}}))
    fdopen = loopercli.os.fdopen
    descriptors = []
    class FailingWriter:
        def __init__(self, handle):
            self.handle = handle
        def __enter__(self):
            return self
        def write(self, raw):
            self.handle.write(raw[:5])
            if failure == "encoding":
                "配置".encode("ascii")
            if failure == "write":
                raise OSError(errno.ENOSPC, "disk full")
        def __exit__(self, *args):
            self.handle.close()
            if failure == "close":
                raise OSError(errno.ENOSPC, "flush failed")
    def failing_fdopen(fd, *args, **kwargs):
        if failure == "open":
            descriptors.append(fd)
            raise OSError(errno.EIO, "cannot initialize writer")
        return FailingWriter(fdopen(fd, *args, **kwargs))
    monkeypatch.setattr(loopercli.os, "fdopen", failing_fdopen)
    destination = tmp_path / "export.json"
    assert loopercli.main([*base, "config", "export", str(destination), *base.op]) == 2
    assert "cannot write the export file" in capsys.readouterr().err
    assert not destination.exists()
    for fd in descriptors:
        with pytest.raises(OSError) as error:
            loopercli.os.fstat(fd)
        assert error.value.errno == errno.EBADF


@pytest.mark.parametrize("symlink", [False, True])
def test_config_export_preserves_an_existing_destination(config_cli, tmp_path, capsys, symlink):
    server, base = config_cli
    server.answers.append((200, {"status": "ok", "result": {"document": {}}}))
    original = tmp_path / "original.json"
    original.write_bytes(b"keep this file")
    destination = tmp_path / "export.json" if symlink else original
    if symlink:
        destination.symlink_to(original)
    assert loopercli.main([*base, "config", "export", str(destination), *base.op]) == 2
    assert "cannot write the export file" in capsys.readouterr().err
    assert original.read_bytes() == b"keep this file"
    assert destination.exists() and destination.is_symlink() == symlink


@pytest.mark.parametrize("command", ["export", "import", "apply", "cancel", "import-preview", "import-upload"])
def test_config_transient_operator_aliases_and_generated_children(tmp_path, monkeypatch, capsys, command):
    token = "transient-operator-config-token"
    portable = {"format": "looper-config/v4", "managers": [{"id": "manager", "name": "Portable"}]}
    token_file = tmp_path / "operator-token"
    token_file.write_text(token + "\n")
    token_file.chmod(0o600)
    source = tmp_path / "portable.json"
    source.write_text(json.dumps(portable))
    client_file = tmp_path / "client.json"
    client_file.write_text('{"url":"http://127.0.0.1:1","token":"lpc_existing"}')
    original = client_file.read_bytes()
    client_file.chmod(0o600)

    def respond(handler, request):
        assert request[2]["authorization"] == f"Bearer {token}"
        result = {"document": portable} if request[1].endswith("config/export") else {"import_id": "cfgimp-example"}
        _send(handler, 200, api_v1.document() if request[1].endswith("openapi.json")
              else {"status": "ok", "result": result})

    server = Server(respond)
    try:
        aliases = {
            "export": ["export", "-"], "import": ["import", str(source)],
            "apply": ["import", "--apply", "cfgimp-example"],
            "cancel": ["import", "--cancel", "cfgimp-example"],
            "import-preview": ["import-preview", "--document", json.dumps(portable)],
            "import-upload": ["import-upload", "--format", "looper-config/v4", "--managers", json.dumps(portable["managers"])],
        }
        args = ["--client-file", str(client_file), "--json", "config", *aliases[command],
                "--url", server.url, "--operator-token-file", str(token_file)]
        assert loopercli.main(args) == 0
        operation = {"import": "import_preview", "apply": "import_apply", "cancel": "import_cancel"}.get(
            command, command.replace("-", "_"))
        assert server.requests[-1][1] == "/api/v1/config/" + operation
        if command in ("import", "import-preview"):
            assert server.requests[-1][3] == {"document": portable}
        elif command == "import-upload":
            assert server.requests[-1][3] == portable
        assert client_file.read_bytes() == original
        output = capsys.readouterr()
        assert token not in output.out + output.err
    finally:
        server.close()


def test_config_operator_stdin_is_consumed_once_before_alias_file_stdin(tmp_path, monkeypatch, capsys):
    token = "stdin-transient-config-token"
    portable = {"format": "looper-config/v4"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(token + "\n" + json.dumps(portable)))
    def respond(handler, request):
        assert request[2]["authorization"] == f"Bearer {token}"
        _send(handler, 200, api_v1.document() if request[1].endswith("openapi.json")
              else {"status": "ok", "result": {"import_id": "cfgimp-example"}})
    server = Server(respond)
    try:
        client_file = tmp_path / "never-created.json"
        assert loopercli.main(["--client-file", str(client_file), "config", "import", "-",
                               "--url", server.url, "--operator-token-file", "-"]) == 0
        assert server.requests[-1][3] == {"document": portable}
        assert not client_file.exists()
    finally:
        server.close()


@pytest.mark.parametrize("command,fields", [
    ("list", {"manager_id": "manager-example"}),
    ("put", {"manager_id": "manager-example", "item_id": "lib-example", "enabled": False}),
    ("delete", {"manager_id": "manager-example", "item_id": "lib-example"}),
])
def test_generated_manager_installs_commands_use_transient_operator_credentials(tmp_path, capsys, command, fields):
    token = "transient-manager-install-operator"
    token_file = tmp_path / "operator-token"
    token_file.write_text(token + "\n")
    token_file.chmod(0o600)
    client_file = tmp_path / "client.json"
    client_file.write_text('{"url":"http://127.0.0.1:1","token":"lpc_existing"}')
    client_file.chmod(0o600)
    original = client_file.read_bytes()

    def respond(handler, request):
        assert request[2]["authorization"] == f"Bearer {token}"
        _send(handler, 200, api_v1.document() if request[1].endswith("openapi.json") else
              {"status": "ok", "result": {"manager_id": fields["manager_id"], "installs": []}})

    server = Server(respond)
    try:
        arguments = ["--client-file", str(client_file), "--json", "manager-installs", command,
                     "--url", server.url, "--operator-token-file", str(token_file)]
        for key, value in fields.items():
            arguments += (["--enabled" if value else "--no-enabled"] if isinstance(value, bool) else
                          ["--" + key.replace("_", "-"), value])
        assert loopercli.main(arguments) == 0
        assert server.requests[-1][0:2] == ("POST", "/api/v1/manager_installs/" + command)
        assert server.requests[-1][3] == fields
        assert client_file.read_bytes() == original
        output = capsys.readouterr()
        assert token not in output.out + output.err
    finally:
        server.close()


@pytest.mark.parametrize("as_json", [False, True])
def test_schedule_runs_output_preserves_absolute_log_path(tmp_path, capsys, as_json):
    log = {"path": str(tmp_path / "logs/schedules/sched-example/srun-example.log"),
           "bytes": 17, "truncated": False}
    result = {"runs": [{"run_id": "srun-example", "schedule_id": "sched-example", "status": "succeeded",
                        "duration_seconds": 1.5, "log": log}]}

    def respond(handler, request):
        _send(handler, 200, api_v1.document() if request[1].endswith("openapi.json")
              else {"status": "ok", "result": result})

    server = Server(respond)
    try:
        client = tmp_path / "client.json"
        write_client_file(client, server.url)
        args = ["--client-file", str(client), *(["--json"] if as_json else []),
                "schedule-admin", "runs", "--schedule-id", "sched-example"]
        assert loopercli.main(args) == 0
        output = capsys.readouterr().out
        if as_json:
            assert json.loads(output)["result"]["runs"][0]["log"] == log
        else:
            assert '"path": ' + json.dumps(log["path"]) in output
            assert '"bytes": 17' in output and '"truncated": false' in output
    finally:
        server.close()


def test_operator_token_auto_discovers_local_file_and_checks_0600(tmp_path, monkeypatch, capsys):
    home = tmp_path / "auto-home"
    token_dir = home / ".looper"
    token_dir.mkdir(parents=True)
    token_path = token_dir / "operator-token"
    token = "auto-discovered-local-operator-token"
    token_path.write_text(token + "\n")
    token_path.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))

    def respond(handler, request):
        if request[1].endswith("openapi.json"):
            _send(handler, 200, api_v1.document())
        else:
            assert request[2]["authorization"] == f"Bearer {token}"
            _send(handler, 200, {"status": "ok", "result": {"signed_out": True}})

    server = Server(respond)
    try:
        # 1. Works without --operator-token-file when ~/.looper/operator-token is 0600.
        assert loopercli.main(["auth", "sign-out-everywhere", "--url", server.url]) == 0
        assert server.requests[-1][1] == "/api/v1/auth/sign_out_everywhere"

        # 2. Works for generated operator_only commands without explicit token flag when no client file exists.
        client = tmp_path / "client.json"
        assert loopercli.main(["--client-file", str(client), "morning-brief", "get", "--url", server.url]) == 0
        assert server.requests[-1][1] == "/api/v1/morning_brief/get"

        # 2b. Never silently escalates an existing API client file session to ~/.looper/operator-token.
        existing_client = tmp_path / "existing-client.json"
        write_client_file(existing_client, server.url)
        client_calls_before = len(server.requests)
        assert loopercli.main(["--client-file", str(existing_client), "morning-brief", "get", "--url", server.url]) == loopercli.EXIT_USAGE
        assert "operator token is required" in capsys.readouterr().err
        assert not any(r[0] == "POST" for r in server.requests[client_calls_before:])

        # 3. Loose mode (0644) is rejected safely.
        token_path.chmod(0o644)
        assert loopercli.main(["auth", "sign-out-everywhere", "--url", server.url]) == 4
        assert "0600" in capsys.readouterr().err

        # 4. Symlink is rejected safely.
        real = tmp_path / "real-token"
        real.write_text(token + "\n")
        real.chmod(0o600)
        token_path.unlink()
        token_path.symlink_to(real)
        assert loopercli.main(["auth", "sign-out-everywhere", "--url", server.url]) == 4
        assert "0600" in capsys.readouterr().err
    finally:
        server.close()


def test_operator_token_stdin_conflicts_with_body_stdin_and_help_matches(tmp_path, monkeypatch, capsys):
    token = "stdin-token"
    monkeypatch.setattr(sys, "stdin", io.StringIO(token + "\n{}\n"))

    def respond(handler, request):
        _send(handler, 200, api_v1.document())

    server = Server(respond)
    try:
        client = tmp_path / "client.json"
        write_client_file(client, server.url)
        rc = loopercli.main([
            "--client-file", str(client),
            "morning-brief", "update", "--url", server.url,
            "--operator-token-file", "-", "--body", "-",
        ])
        assert rc == loopercli.EXIT_USAGE
        assert "stdin" in capsys.readouterr().err

        # Verify --help text aligns with auto-discovery behavior.
        assert loopercli.main(["auth", "sign-out-everywhere", "--help"]) == 0
        help_out = capsys.readouterr().out
        assert "LOOPER_OPERATOR_TOKEN_FILE" in help_out
        assert "~/.looper/operator-token" in help_out
    finally:
        server.close()
