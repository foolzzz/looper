"""The Looper-shipped DSH plugins that change behaviour (guard read-only mode, deadline, steer), run in Node against a
stand-in plugin context. No dsh and no model: the context records what the plugin registers and the test calls it.

The installed-dsh version (the real process, the real events) is in test_dsh_sdk_plugins_installed.py."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from looper.agents.runtimes import dsh_sdk_composition as sdk
from looper.agents.runtimes.dsh_sdk import steer

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is required to run the shipped plugins")

PRELUDE = r"""
import { pathToFileURL } from 'node:url'
const plugin = await import(pathToFileURL(process.env.PLUGIN).href)
const handlers = {}, guards = []
const out = { stderr: [] }
process.stderr.write = chunk => { out.stderr.push(String(chunk)); return true }
const ctx = {
  on: (event, fn) => { (handlers[event] ??= []).push(fn) },
  effect: () => {},
  tools: { guard: fn => guards.push(fn) },
  agents: {},
}
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
"""


def run_node(plugin: str, body: str, tmp_path: Path, *, timeout: int = 30, env: dict | None = None) -> dict:
    script = PRELUDE + body + "\nconsole.log(JSON.stringify(out))\nprocess.exit(0)\n"
    import os

    result = subprocess.run([NODE, "--input-type=module", "-e", script], cwd=tmp_path, capture_output=True, text=True,
                            timeout=timeout, env={**os.environ, "PLUGIN": str(sdk.PLUGIN_DIR / plugin / "index.js"),
                                                  **(env or {})})
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


# --- guard -----------------------------------------------------------------------------------------------------------

GUARD_CALLS = r"""
const workspace = process.env.WORKSPACE
plugin.apply(ctx, JSON.parse(process.env.CONFIG))
const call = (name, args = {}) => guards[0]({ name, arguments: args })
out.verdicts = {}
for (const name of ['read', 'glob', 'grep', 'write', 'edit', 'bash', 'plugin_tool', 'job_start'])
  out.verdicts[name] = call(name, name === 'glob' || name === 'grep' ? { path: '.' } : { file_path: workspace + '/f' }) ?? null
"""


def _guard(tmp_path, **config):
    workspace = tmp_path / "w"
    workspace.mkdir(exist_ok=True)
    config = {"cwd": str(workspace), "roots": [str(workspace)], **config}
    return run_node("guard", GUARD_CALLS, tmp_path,
                    env={"CONFIG": json.dumps(config), "WORKSPACE": str(workspace)})


READ_DENIAL = "LOOPER_READ_ONLY: tool is not allowed in a read-only run"


def test_a_read_only_guard_allows_the_read_tools_and_refuses_everything_else_with_the_read_only_denial(tmp_path):
    out = _guard(tmp_path, allow=["read", "glob", "grep"], readOnly=True)
    assert {k: v for k, v in out["verdicts"].items() if v is None} == {"read": None, "glob": None, "grep": None}
    for name in ("write", "edit", "bash", "plugin_tool", "job_start"):
        assert out["verdicts"][name] == READ_DENIAL, name
    assert not out["stderr"]


@pytest.mark.parametrize("allow", [["read", "bash"], ["read", "write"], ["edit"], ["read", "glob", "grep", "plugin_tool"]])
def test_a_read_only_guard_whose_list_names_a_writer_or_the_shell_denies_everything(tmp_path, allow):
    out = _guard(tmp_path, allow=allow, readOnly=True)
    assert all(v == READ_DENIAL for v in out["verdicts"].values()), out["verdicts"]  # even read is refused
    assert any("LOOPER_GUARD_DENY_ALL" in line for line in out["stderr"])  # the host's start-up check finds it


def test_a_read_only_flag_that_is_not_a_boolean_denies_everything(tmp_path):
    out = _guard(tmp_path, allow=["read"], readOnly="yes")
    assert all(v is not None for v in out["verdicts"].values())
    assert any("LOOPER_GUARD_DENY_ALL" in line for line in out["stderr"])


def test_the_guard_without_read_only_keeps_its_allowlist_denial(tmp_path):
    out = _guard(tmp_path, allow=["read", "write", "bash"])
    assert out["verdicts"]["write"] is None and out["verdicts"]["bash"] is None
    assert out["verdicts"]["edit"] == "LOOPER_TOOL: edit is not enabled for this session"


# --- deadline --------------------------------------------------------------------------------------------------------

TIMEOUT_CASES = r"""
plugin.apply(ctx, { timeoutS: 1, tools: ['read', 'grep'], graceMs: 150 })
const wrap = handlers['tools/execute'][0]
const exec = name => ({ name, signal: new AbortController().signal })
const honest = e => () => new Promise(resolve => e.signal.addEventListener('abort', () => resolve({ content: [{ type: 'text', text: 'aborted' }], isError: true })))
const started = Date.now()
let e = exec('read'), original = e.signal
out.cooperative = await wrap(e, honest(e))
out.cooperative_ms = Date.now() - started
out.restored = e.signal === original
const hung = Date.now()
e = exec('grep')
out.stubborn = await wrap(e, () => new Promise(() => {}))   // never settles and ignores the signal
out.stubborn_ms = Date.now() - hung
e = exec('bash')
out.shell = await wrap(e, async () => ({ content: [{ type: 'text', text: 'shell ran' }] }))
out.shell_signal_untouched = e.signal === e.signal
e = exec('read')
out.fast = await wrap(e, async () => ({ content: [{ type: 'text', text: 'ok' }] }))
const caller = new AbortController()
e = { name: 'read', signal: caller.signal }
const pending = wrap(e, honest(e))
setTimeout(() => caller.abort(), 100)
out.callerAbort = await pending
"""


def test_the_deadline_plugin_times_out_cooperative_and_stubborn_tools_but_not_the_shell_or_fast_calls(tmp_path):
    out = run_node("timeouts", TIMEOUT_CASES, tmp_path)
    for key in ("cooperative", "stubborn"):
        assert out[key]["isError"] is True and out[key]["error"]["info"]["code"] == "LOOPER_TOOL_TIMEOUT", key
        assert "exceeded 1s" in out[key]["content"][0]["text"]
    assert 900 <= out["cooperative_ms"] < 1500  # the deadline, not the grace
    assert 1100 <= out["stubborn_ms"] < 2500  # deadline plus grace: a tool that ignores the signal is not waited for
    assert out["restored"] is True
    assert out["shell"] == {"content": [{"type": "text", "text": "shell ran"}]}  # the shell has its own deadline
    assert out["fast"] == {"content": [{"type": "text", "text": "ok"}]}
    # The caller's own abort is not a timeout: the tool's abort result passes through.
    assert out["callerAbort"]["content"][0]["text"] == "aborted" and "error" not in out["callerAbort"]


@pytest.mark.parametrize("config", [{}, {"timeoutS": 0, "tools": []}, {"timeoutS": 1.5, "tools": []},
                                    {"timeoutS": 1, "tools": "read"}, {"timeoutS": 1, "tools": [1]},
                                    {"timeoutS": 1, "tools": [], "graceMs": 0}])
def test_the_deadline_plugin_refuses_an_unusable_config(tmp_path, config):
    out = run_node("timeouts", f"""
try {{ plugin.apply(ctx, {json.dumps(config)}); out.threw = false }} catch (error) {{ out.threw = String(error.message) }}
""", tmp_path)
    assert out["threw"] and "looper timeouts" in out["threw"]


# --- steer -----------------------------------------------------------------------------------------------------------


class Endpoint:
    """The real steer service behind a real loopback HTTP server, as the API server routes to it."""

    def __init__(self, *, delay_s: float = 0.0) -> None:
        self.service = steer.SteerService()
        self.requests: list[tuple[str, str]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self):
                body = self.rfile.read(int(self.headers.get("content-length", 0)))
                owner.requests.append((self.command, self.path))
                if delay_s and self.command == "GET":
                    threading.Event().wait(delay_s)
                status, answer = owner.service.handle(self.command, self.path, self.headers.get("authorization"), body)
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = _serve

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.service.listen(self.url)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def endpoint():
    made = []

    def build(**kwargs):
        made.append(Endpoint(**kwargs))
        return made[-1]

    yield build
    for item in made:
        item.close()


STEER_CASES = r"""
const config = JSON.parse(process.env.CONFIG)
const steered = []
const agent = { steer: message => steered.push(message) }
plugin.apply(ctx, config)
const status = value => (handlers['agent/status'] ?? []).forEach(fn => fn({ agent, status: value }))
const script = JSON.parse(process.env.SCRIPT)
for (const [at, value] of script) { await sleep(at); status(value) }
await sleep(Number(process.env.SETTLE_MS))
out.steered = steered
"""


def _steer(tmp_path, endpoint, script, *, settle_ms=500, **config):
    config = {"url": endpoint.url, "pollMs": 20, **config}
    return run_node("steer", STEER_CASES, tmp_path, env={"CONFIG": json.dumps(config), "SCRIPT": json.dumps(script),
                                                         "SETTLE_MS": str(settle_ms)})


def test_a_message_queued_while_the_turn_runs_is_steered_into_it_once_with_the_looper_source(tmp_path, endpoint):
    ep = endpoint()
    box = ep.service.open("s1", resend_after_s=0.05)  # resends every 50 ms: the plugin must still apply it once
    box.offer("m1", "change course")
    out = _steer(tmp_path, ep, [[0, "running"]], token=box.token)
    assert out["steered"] == [{"id": "m1", "role": "user", "content": [{"type": "text", "text": "change course"}],
                               "source": {"kind": "looper-steer"}}]
    assert box.state("m1") is steer.State.PULLED  # applied by the plugin, but only Looper's own confirm delivers it


def test_steer_while_idle_is_not_applied_and_no_turn_is_opened(tmp_path, endpoint):
    ep = endpoint()
    box = ep.service.open("s1")
    box.offer("m1", "hello?")
    out = _steer(tmp_path, ep, [], token=box.token)  # the agent never runs
    assert out["steered"] == []  # agent.steer would open a turn of its own on an idle agent: never called
    assert ep.requests == []  # and the plugin does not even poll while there is no turn
    assert box.state("m1") is steer.State.QUEUED


def test_a_message_fetched_as_the_turn_ends_is_handed_back_not_steered(tmp_path, endpoint):
    ep = endpoint(delay_s=0.3)  # the answer arrives after the agent went idle
    box = ep.service.open("s1")
    returned = []
    box.on_returned = lambda message_id, text: returned.append((message_id, text))
    box.offer("m1", "too late")
    out = _steer(tmp_path, ep, [[0, "running"], [100, "idle"]], token=box.token, settle_ms=900)
    assert out["steered"] == []  # idle when the answer came: steer() would have opened a turn
    assert returned == [("m1", "too late")] and box.state("m1") is steer.State.RETURNED
    assert ("POST", steer.RETURN_PATH) in ep.requests


def test_polling_stops_when_the_turn_ends(tmp_path, endpoint):
    ep = endpoint()
    box = ep.service.open("s1")
    out = _steer(tmp_path, ep, [[0, "running"], [150, "idle"]], token=box.token, settle_ms=600)
    after_idle = len(ep.requests)
    assert out["steered"] == [] and 1 <= after_idle <= 15  # polled while running, then stopped (not 600/20 = 30)


def test_a_wrong_token_steers_nothing(tmp_path, endpoint):
    ep = endpoint()
    box = ep.service.open("s1")
    box.offer("m1", "x")
    out = _steer(tmp_path, ep, [[0, "running"]], token=steer.TOKEN_PREFIX + "forged")
    assert out["steered"] == [] and box.state("m1") is steer.State.QUEUED


@pytest.mark.parametrize("url", ["http://10.1.2.3:9", "https://127.0.0.1:9", "ftp://127.0.0.1", "nonsense", ""])
def test_a_steer_plugin_with_an_unusable_address_stays_inert_and_says_so(tmp_path, endpoint, url):
    ep = endpoint()
    box = ep.service.open("s1")
    box.offer("m1", "x")
    out = run_node("steer", f"""
plugin.apply(ctx, {{ url: {json.dumps(url)}, token: {json.dumps(box.token)}, pollMs: 20 }})
;(handlers['agent/status'] ?? []).forEach(fn => fn({{ agent: {{ steer: () => out.steered = true }}, status: 'running' }}))
await sleep(200)
""", tmp_path)
    assert "steered" not in out and ep.requests == []
    assert any("LOOPER_STEER_INERT" in line for line in out["stderr"])
