"""The Looper-shipped platform tools plugin of the DSH sdk entry (dsh_plugins/platform) and its composition.

The role's looper_* tools are registered in the sdk process and forward to the serve's agent API with the run's own
token; the serve decides what the token may do. These tests pin: the composition's tool list gains exactly the role's
platform tools (and the guard allows exactly those), the token never reaches the patch file or the model's shell, a
call reaches the agent API with the run's token and DSH's call id, a tool outside the role is refused, a late call
after the token's revocation is answered in words, the 100 KB bound equals the runner path's, and a launch without
platform tools is unchanged.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from looper.agents.runtimes import dsh_sdk_composition as sdk
from looper.agents.runtimes.api.tools import tool_outcome

HARNESS = Path(__file__).with_name("dsh_plugin_harness.mjs")
TOKEN = "synthetic-run-token"
TOOLS = (
    {"name": "looper_room_post", "description": "Post to the room.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "looper_room_inbox", "description": "Read the inbox.", "inputSchema": {"type": "object", "properties": {}}},
)
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _platform(**overrides):
    values = dict(url="http://127.0.0.1:9", token=TOKEN, tools=TOOLS, turn="turn-1")
    values.update(overrides)
    return sdk.PlatformTools(**values)


def _compose(tmp_path, **overrides):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    arguments = dict(root=tmp_path / "process", role="worker", route="deepseek-official", model="deepseek-flash",
                     base_url="http://127.0.0.1:9", workspace=workspace, inherited={"PATH": "/usr/bin", "LANG": "C"},
                     binding={"DEEPSEEK_API_KEY": "synthetic-key"})
    arguments.update(overrides)
    return sdk.compose(**arguments)


def _inserts(patch):
    return {item["id"]: item for row in patch for item in row.get("insert", [])}


# --- composition ---------------------------------------------------------------------------------------------------


def test_the_composition_gains_exactly_the_platform_tools_and_the_guard_allows_exactly_them(tmp_path):
    plain = _compose(tmp_path / "a")
    composition = _compose(tmp_path / "b", platform=_platform())
    assert composition.tools == (*plain.tools, "looper_room_inbox", "looper_room_post")
    inserts = _inserts(composition.patch)
    assert inserts["looper-dsh-guard"]["config"]["allow"] == [*sdk.WORKER_TOOLS, "looper_room_inbox", "looper_room_post"]
    platform = inserts["looper-dsh-platform"]
    assert platform["name"] == (sdk.PLUGIN_DIR / "platform" / "index.js").as_uri()
    assert set(platform["config"]) == {"url", "tools", "turn"} and platform["config"]["turn"] == "turn-1"
    assert [tool["name"] for tool in platform["config"]["tools"]] == ["looper_room_post", "looper_room_inbox"]
    composition.require_active(stderr="", tool_names=list(composition.tools))
    with pytest.raises(sdk.PluginInactive):
        composition.require_active(stderr="", tool_names=list(plain.tools))
    with pytest.raises(sdk.PluginInactive):
        composition.require_active(stderr="LOOPER_PLATFORM_DENY_ALL: no run token in the environment")


def test_without_platform_tools_the_patch_environment_and_tools_are_unchanged(tmp_path):
    plain = _compose(tmp_path / "a")
    for index, platform in enumerate((None, _platform(tools=()))):
        other = _compose(tmp_path / f"b{index}", platform=platform)
        assert other.tools == plain.tools
        assert json.dumps(other.patch, sort_keys=True).replace(str(tmp_path / f"b{index}"), "") == json.dumps(
            plain.patch, sort_keys=True).replace(str(tmp_path / "a"), "")
        assert sdk.PLATFORM_TOKEN_FILE_ENV not in other.env
        assert not other.layout.token_file.exists()
        assert list(_inserts(other.patch)) == ["looper-dsh-guard", "looper-dsh-bash", "looper-dsh-timeouts"]


def test_the_token_waits_in_a_private_file_and_in_no_environment(tmp_path):
    composition = _compose(tmp_path, platform=_platform())
    file = composition.layout.token_file
    assert composition.env[sdk.PLATFORM_TOKEN_FILE_ENV] == str(file)
    assert file.read_text() == TOKEN and (file.stat().st_mode & 0o777) == 0o600
    assert file.parent == composition.layout.control and file.parent.stat().st_mode & 0o077 == 0
    assert TOKEN not in "\0".join(composition.env.values()) and not any("TOKEN" in n and n != sdk.PLATFORM_TOKEN_FILE_ENV
                                                                      for n in composition.env)
    assert TOKEN not in composition.patch_file.read_text() and TOKEN not in json.dumps(composition.patch)
    assert TOKEN not in repr(composition) and TOKEN not in repr(_platform())
    # The model's shell is the bash plugin's allowlist, built from the environment minus DSH_* and the key.
    shell = _inserts(composition.patch)["looper-dsh-bash"]["config"]["envNames"]
    assert sdk.PLATFORM_TOKEN_FILE_ENV not in shell and sdk.KEY_ENV not in shell
    # Neither settings nor the service's own environment can set it.
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path / "s", settings={sdk.PLATFORM_TOKEN_FILE_ENV: "/x"})
    inherited = {"PATH": "/usr/bin", sdk.PLATFORM_TOKEN_FILE_ENV: "/from-service"}
    assert sdk.PLATFORM_TOKEN_FILE_ENV not in _compose(tmp_path / "i", inherited=inherited).env


@pytest.mark.parametrize("bad", [
    {"name": "bash", "description": "x", "inputSchema": {"type": "object"}},
    {"name": "mcp__looper__x", "description": "x", "inputSchema": {"type": "object"}},
    {"name": "looper_x", "description": "x", "inputSchema": {"type": "array"}},
    {"name": "looper_x", "description": 3, "inputSchema": {"type": "object"}},
    {"name": "looper_x", "description": "x", "inputSchema": {"type": "object"}, "extra": 1},
    {"name": "looper_x", "description": "x"},
])
def test_a_malformed_or_foreign_tool_entry_is_refused(bad):
    with pytest.raises(sdk.CompositionRefused):
        _platform(tools=(bad,))


def test_a_repeated_tool_a_bad_address_and_a_missing_token_are_refused():
    with pytest.raises(sdk.CompositionRefused):
        _platform(tools=(TOOLS[0], TOOLS[0]))
    for url in ("", "file:///x", "ftp://h/", "http://user:pw@127.0.0.1:9", "http://"):
        with pytest.raises(sdk.CompositionRefused):
            _platform(url=url)
    for token in ("", "has space", "line\nbreak"):
        with pytest.raises(sdk.CompositionRefused):
            _platform(token=token)


def test_a_user_plugin_cannot_take_a_platform_tool_name_or_the_plugin_id(tmp_path):
    user = [{"id": "ro", "name": "file:///x/index.js", "config": {}}]
    with pytest.raises(sdk.CompositionRefused, match="platform tool"):
        _compose(tmp_path / "a", platform=_platform(), plugins=user, plugin_tools=["looper_room_post"])
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path / "b", plugins=[{**user[0], "id": "looper-dsh-platform"}], plugin_tools=["ro_tool"])
    assert "looper-dsh-platform" in sdk.RESERVED_IDS


def test_a_read_only_composition_has_no_platform_tools(tmp_path):
    # The platform-specific refusal is the one that answers (it is checked before the generic read-only refusal).
    with pytest.raises(sdk.CompositionRefused, match="platform tools"):
        _compose(tmp_path, read_only=True, platform=_platform())
    # Without platform tools a read-only composition exists: the read tools only, no shell plugin.
    plain = _compose(tmp_path / "plain", read_only=True)
    assert plain.tools == sdk.READ_ONLY_TOOLS and "looper-dsh-bash" not in _inserts(plain.patch)


def test_the_platform_plugin_comes_before_user_plugins_and_each_keeps_its_row(tmp_path):
    user = [{"id": "ro", "name": "file:///x/index.js", "config": {"a": 1}}]
    composition = _compose(tmp_path, platform=_platform(), plugins=user, plugin_tools=["ro_tool"])
    assert list(_inserts(composition.patch)) == ["looper-dsh-guard", "looper-dsh-bash", "looper-dsh-timeouts", "looper-dsh-platform", "ro"]
    assert composition.tools[-3:] == ("ro_tool", "looper_room_inbox", "looper_room_post")


# --- the plugin, run in node against a stand-in agent API ----------------------------------------------------------


class _Api:
    """A stand-in for the serve's agent API: records every request, answers from ``replies``."""

    def __init__(self):
        self.requests: list[dict] = []
        self.replies: list[tuple[int, object]] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                api.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                     "body": json.loads(body)})
                status, payload = api.replies.pop(0) if api.replies else (200, {"status": "ok", "result": {}})
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def api():
    stand_in = _Api()
    yield stand_in
    stand_in.close()


def _run(tmp_path, plugin, scenario, *, token=TOKEN, token_file=None):
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario))
    env = {"PATH": "/usr/bin:/bin"}
    if token_file is not None:
        env[sdk.PLATFORM_TOKEN_FILE_ENV] = str(token_file)
    elif token:
        file = tmp_path / "token-file"
        fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(token)
        env[sdk.PLATFORM_TOKEN_FILE_ENV] = str(file)
    node = shutil.which("node")
    done = subprocess.run([node, str(HARNESS), str(sdk.PLUGIN_DIR / plugin / "index.js"), str(path)], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout), done.stderr


def _config(api, **overrides):
    return {"url": api.url, "tools": list(TOOLS), "turn": "turn-1", **overrides}


@needs_node
def test_the_plugin_registers_exactly_the_configured_tools_with_their_schemas(tmp_path, api):
    out, _ = _run(tmp_path, "platform", {"config": _config(api)})
    assert out["registered"] == ["looper_room_post", "looper_room_inbox"]
    assert out["schemas"]["looper_room_post"] == {**TOOLS[0]["inputSchema"], "type": "object"}


@needs_node
def test_a_call_reaches_the_agent_api_with_the_runs_token_and_the_call_and_turn_ids(tmp_path, api):
    api.replies = [(200, {"status": "ok", "result": {"posted": True}})]
    out, _ = _run(tmp_path, "platform", {"config": _config(api), "calls": [
        {"tool": "looper_room_post", "args": {"text": "héllo"}, "callId": "call-7"}]})
    assert out["calls"] == [{"ok": True, "value": '{"status": "ok", "result": {"posted": true}}'}]
    [request] = api.requests
    assert request["path"] == "/api/agent/v1/ops/looper_room_post" and request["body"] == {"text": "héllo"}
    assert request["headers"]["authorization"] == f"Bearer {TOKEN}"
    assert request["headers"]["x-looper-call"] == "call-7" and request["headers"]["x-looper-turn"] == "turn-1"


@needs_node
def test_no_turn_header_without_a_configured_turn(tmp_path, api):
    config = _config(api)
    del config["turn"]
    _run(tmp_path, "platform", {"config": config, "calls": [{"tool": "looper_room_inbox", "callId": "c"}]})
    assert "x-looper-turn" not in api.requests[0]["headers"]


@needs_node
def test_an_error_answer_is_an_error_result_and_a_refused_tool_says_so(tmp_path, api):
    refused = {"status": "error", "error": {"code": "forbidden", "message": "looper_x is not one of your tools"}}
    api.replies = [(200, refused), (200, {"status": "needs_confirmation", "id": "c1"})]
    out, _ = _run(tmp_path, "platform", {"config": _config(api), "calls": [
        {"tool": "looper_room_post", "args": {"text": "a"}, "callId": "c1"},
        {"tool": "looper_room_post", "args": {"text": "b"}, "callId": "c2"}]})
    assert out["calls"][0] == {"ok": False, "error": json.dumps(refused)}
    assert out["calls"][1]["ok"] is True and "needs_confirmation" in out["calls"][1]["value"]


@needs_node
def test_a_call_after_the_tokens_revocation_is_answered_in_words(tmp_path, api):
    api.replies = [(401, {"error": "this run's token no longer works: its run ended"}), (503, b"not json")]
    out, _ = _run(tmp_path, "platform", {"config": _config(api), "calls": [
        {"tool": "looper_room_post", "args": {"text": "late"}, "callId": "c1"},
        {"tool": "looper_room_inbox", "callId": "c2"}]})
    assert out["calls"][0] == {"ok": False, "error": "Looper did not run the tool looper_room_post: HTTP 401: "
                                                     "this run's token no longer works: its run ended"}
    assert out["calls"][1] == {"ok": False, "error": "Looper did not run the tool looper_room_inbox: HTTP 503"}


@needs_node
def test_an_unreachable_serve_and_a_non_object_answer_are_error_results(tmp_path, api):
    api.replies = [(200, b"[1]")]
    out, _ = _run(tmp_path, "platform", {"config": _config(api), "calls": [
        {"tool": "looper_room_inbox", "callId": "c1"}]})
    assert out["calls"][0]["error"] == "Looper did not run the tool looper_room_inbox: its answer is not a JSON object"
    api.close()
    out, _ = _run(tmp_path, "platform", {"config": _config(api), "calls": [{"tool": "looper_room_inbox", "callId": "c"}]})
    assert out["calls"][0] == {"ok": False, "error": "Looper did not run the tool looper_room_inbox: no answer from Looper"}


@needs_node
def test_a_stopped_turn_aborts_the_call(tmp_path, api):
    # A server that never answers: the call ends when the turn is aborted, and says it may still have run.
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    try:
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        out, _ = _run(tmp_path, "platform", {"config": _config(api, url=url), "calls": [
            {"tool": "looper_room_inbox", "callId": "c", "abortAfterMs": 300}]})
    finally:
        sock.close()
    assert out["calls"][0] == {"ok": False, "error": "Stopped before Looper answered the call to looper_room_inbox; "
                                                     "it may still have run."}


@needs_node
def test_the_answer_is_bounded_exactly_like_the_runner_paths(tmp_path, api):
    big = {"status": "ok", "result": {"rows": ["é" * 40 + str(i) for i in range(4000)], "n": 3, "f": None, "t": True}}
    small = {"status": "ok", "result": {"a": [1, 2.5, "x\ny\"z"], "b": {"c": None}, "u": "日本語"}}
    api.replies = [(200, big), (200, small)]
    out, _ = _run(tmp_path, "platform", {"config": _config(api), "calls": [
        {"tool": "looper_room_inbox", "callId": "1"}, {"tool": "looper_room_inbox", "callId": "2"}]})
    expected_big, expected_small = tool_outcome(big).text, tool_outcome(small).text
    assert len(expected_big.encode()) <= 102_400 and "cut from" in expected_big
    assert out["calls"][0]["value"] == expected_big
    assert out["calls"][1]["value"] == expected_small


@needs_node
def test_a_waiting_tool_gets_more_time_and_other_tools_the_default(tmp_path, api):
    source = (sdk.PLUGIN_DIR / "platform" / "index.js").read_text()
    # Same constants as the stdio forwarder (mcp_server.py): 120 s, +20 s margin, the three waiting tools.
    from looper.agents import mcp_server
    assert f"REQUEST_TIMEOUT_S = {int(mcp_server.REQUEST_TIMEOUT_SECONDS)}" in source
    assert f"WAIT_MARGIN_S = {int(mcp_server.WAIT_MARGIN_SECONDS)}" in source
    for name in mcp_server.WAITING_TOOLS:
        assert f"'{name}'" in source


@needs_node
def test_an_unusable_config_registers_nothing_and_says_so_on_stderr(tmp_path, api):
    cases = [(_config(api), None), (_config(api, url="file:///x"), TOKEN), (_config(api, tools=[]), TOKEN),
             (_config(api, tools=[{**TOOLS[0], "name": "bash"}]), TOKEN),
             (_config(api, tools=[TOOLS[0], TOOLS[0]]), TOKEN), (_config(api, turn=""), TOKEN)]
    for config, token in cases:
        out, stderr = _run(tmp_path, "platform", {"config": config}, token=token)
        assert out["registered"] == [] and "LOOPER_PLATFORM_DENY_ALL" in stderr


@needs_node
def test_the_guard_allows_the_platform_tools_of_the_role_and_refuses_any_other(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    allow = [*sdk.WORKER_TOOLS, "looper_room_post"]
    out, _ = _run(tmp_path, "guard", {"config": {"allow": allow, "roots": [str(workspace)], "cwd": str(workspace)},
                                      "guard": [{"name": "looper_room_post", "arguments": {}},
                                                {"name": "looper_room_inbox", "arguments": {}},
                                                {"name": "looper_tasks", "arguments": {}}]})
    assert out["guard"][0] is None
    assert out["guard"][1] == "LOOPER_TOOL: looper_room_inbox is not enabled for this session"
    assert out["guard"][2].startswith("LOOPER_TOOL: looper_tasks is not enabled")


# --- the token is gone from the disk and from every process the model's shell can inspect --------------------------


@needs_node
def test_the_plugin_takes_the_token_file_and_removes_it_before_any_tool_runs(tmp_path, api):
    file = tmp_path / "token-file"
    fd = os.open(file, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(TOKEN)
    out, _ = _run(tmp_path, "platform", {"config": _config(api), "calls": [{"tool": "looper_room_inbox", "callId": "c"}]},
                  token_file=file)
    assert out["registered"] == ["looper_room_post", "looper_room_inbox"] and not file.exists()
    assert api.requests[0]["headers"]["authorization"] == f"Bearer {TOKEN}"  # it is kept in memory after the removal


@needs_node
@pytest.mark.parametrize("kind", ["group", "other", "symlink", "empty", "wide", "missing", "directory", "not_a_token"])
def test_a_token_file_that_is_not_private_and_plain_is_refused_unread(tmp_path, api, kind):
    file = tmp_path / "token-file"
    real = tmp_path / "real"
    if kind == "symlink":
        real.write_text(TOKEN)
        real.chmod(0o600)
        file.symlink_to(real)
    elif kind == "directory":
        file.mkdir()
    elif kind != "missing":
        body = {"empty": "", "wide": "x" * 5000, "not_a_token": "two words"}.get(kind, TOKEN)
        fd = os.open(file, os.O_WRONLY | os.O_CREAT, {"group": 0o640, "other": 0o604}.get(kind, 0o600))
        with os.fdopen(fd, "w") as handle:
            handle.write(body)
        if kind in ("group", "other"):
            file.chmod({"group": 0o640, "other": 0o604}[kind])
    out, stderr = _run(tmp_path, "platform", {"config": _config(api)}, token_file=file)
    assert out["registered"] == [] and "LOOPER_PLATFORM_DENY_ALL" in stderr and TOKEN not in stderr
    if kind == "symlink":
        assert real.exists()  # a link is never followed, so the target is neither read nor removed


def _ancestor_probe(tmp_path, api, token_env: dict[str, str]):
    """Load the platform plugin and the shipped shell plugin in one node process, as DSH does, and run a command in
    the shell that walks its own ancestors' environments (``/proc/<pid>/environ`` on Linux, ``ps -E`` on macOS).
    Returns the names found per ancestor and the whole text, so a test can look for values."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    walker = (
        'p=$$; found=""; while [ "$p" -gt 1 ]; do '
        'if [ -r /proc/$p/environ ]; then tr "\\0" "\\n" < /proc/$p/environ; '
        'else ps -E -ww -o command= -p $p | tr " " "\\n"; fi; '
        'p=$(ps -o ppid= -p $p | tr -d " "); [ -n "$p" ] || break; done'
    )
    scenario = {"config": {"cwd": str(workspace), "roots": [str(workspace)], "envNames": ["PATH"],
                           "defaultTimeoutS": 30, "maxTimeoutS": 60},
                "also": [{"plugin": str(sdk.PLUGIN_DIR / "platform" / "index.js"), "config": _config(api)}],
                "calls": [{"tool": "bash", "callId": "p", "args": {"description": "probe", "command": walker}}]}
    path = tmp_path / "probe.json"
    path.write_text(json.dumps(scenario))
    file = tmp_path / "token-file"
    fd = os.open(file, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(TOKEN)
    env = {"PATH": "/usr/bin:/bin", sdk.PLATFORM_TOKEN_FILE_ENV: str(file), **token_env}
    done = subprocess.run([shutil.which("node"), str(HARNESS), str(sdk.PLUGIN_DIR / "bash" / "index.js"), str(path)],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)["calls"][0]
    assert result["ok"], result
    return result["value"]


@needs_node
def test_the_models_shell_cannot_read_the_platform_token_from_any_ancestor(tmp_path, api):
    # Positive control: a value that IS in the plugin host's environment is found by the same walk, so an empty
    # finding for the token means the token is absent, not that the walk cannot see environments.
    control = "probe-control-4c19"
    seen = _ancestor_probe(tmp_path, api, {"DSH_PROBE_CONTROL": control})
    assert f"DSH_PROBE_CONTROL={control}" in seen, "the ancestor walk cannot read environments on this machine"
    assert TOKEN not in seen
    assert sdk.PLATFORM_TOKEN_FILE_ENV in seen  # only the path of the (already removed) file is visible
    assert not (tmp_path / "token-file").exists()


# --- with the admission gateway ------------------------------------------------------------------------------------


def _gateway_launch(tmp_path):
    """A launch with platform tools through the gateway path: no provider key, a platform token file."""
    return _compose(tmp_path, platform=_platform(), binding={}, gateway=True)


def _post_tools(grant, *names):
    import httpx
    body = {"model": "deepseek-flash", "messages": [], "tools": [{"name": name} for name in names]}
    with httpx.Client(timeout=10, trust_env=False) as client:
        return client.post(grant.base_url + "/v1/messages", content=json.dumps(body),
                           headers={"x-api-key": grant.token})


def test_a_gateway_launch_carries_the_platform_tools_in_its_declared_tool_list(tmp_path):
    composition = _gateway_launch(tmp_path)
    assert composition.gateway is True
    assert composition.tools == (*sdk.MODEL_VISIBLE_TOOLS["worker"], "looper_room_inbox", "looper_room_post")
    inserts = _inserts(composition.patch)
    assert {"looper-dsh-gateway", "looper-dsh-platform", "looper-dsh-guard"} <= set(inserts)
    guard = inserts["looper-dsh-guard"]["config"]["allow"]
    assert {"looper_room_post", "looper_room_inbox"} <= set(guard)
    # Two different secrets: the gateway token is not in the environment (its pipe is the manager's), the platform
    # token waits in the private file; the provider key is in neither.
    assert TOKEN not in "\0".join(composition.env.values()) and sdk.KEY_ENV not in composition.env
    assert composition.layout.token_file.read_text() == TOKEN


def test_the_gateway_grant_built_from_the_composition_admits_a_platform_call_and_refuses_an_undeclared_name(tmp_path):
    from looper.agents.runtimes.dsh_sdk.gateway import SdkGateway
    from tests.dsh_installed_stand_in import MessagesServer
    composition = _gateway_launch(tmp_path)
    gateway = SdkGateway()
    try:
        with MessagesServer([["a"], ["b"]]) as upstream:
            grant = gateway.register("s1", upstream=upstream.url, api_key="synthetic-provider-key",
                                     model="deepseek-flash", tools=sdk.MODEL_VISIBLE_TOOLS["worker"],
                                     turn_open=lambda: True)
            # As the Worker adapter does once the launch is composed.
            grant.tools = frozenset(composition.tools)
            admitted = _post_tools(grant, "read", "looper_room_post")
            refused = _post_tools(grant, "looper_schedule_create")
    finally:
        gateway.close()
    assert admitted.status_code == 200
    assert refused.status_code == 403 and refused.json()["error"]["reason"] == "tool"
    assert len(upstream.requests) == 1


def test_without_the_composition_tools_the_gateway_refuses_a_platform_call(tmp_path):
    # The grant a launch gets before its composition is applied admits only the fixed tools: the integration point is
    # exactly the assignment of the composition's tool list.
    from looper.agents.runtimes.dsh_sdk.gateway import SdkGateway
    from tests.dsh_installed_stand_in import MessagesServer
    gateway = SdkGateway()
    try:
        with MessagesServer([["a"]]) as upstream:
            grant = gateway.register("s1", upstream=upstream.url, api_key="synthetic-provider-key",
                                     model="deepseek-flash", tools=sdk.MODEL_VISIBLE_TOOLS["worker"],
                                     turn_open=lambda: True)
            refused = _post_tools(grant, "looper_room_post")
    finally:
        gateway.close()
    assert refused.status_code == 403 and refused.json()["error"]["reason"] == "tool"
