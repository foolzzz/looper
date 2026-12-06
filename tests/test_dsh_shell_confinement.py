"""DSH shell confinement is fail-closed and stays off the launch command line until enabled.

The runner refuses a bash session that does not name a confinement, never runs
``/bin/bash`` when the launcher itself fails, and the file guard refuses a
sensitive path even when the task directory contains it. With the switch off,
the session names mode ``off`` and the shell is still ``/bin/bash``.
"""
import asyncio
import json
import shutil
import stat
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from dsh_runner_support import require_node
from looper.agents import proc_tree
from looper.agents.runtimes import ApiProtocol
from looper.agents.runtimes.api.adapter import KEY_ENV
from looper.agents.runtimes.dsh_confinement import confined_argv, shell_wire
from looper.agents.runtimes.dsh_runner import DshRunnerRuntime
from looper.agents.runtimes.dsh_sdk.errors import ProcessFailed
from looper.agents.runtimes.dsh_sdk.manager import SessionManager
from looper.agents.runtimes.dsh_sdk.process import SdkProcess
from looper.agents.runtimes.runner import protocol as runner_protocol
from looper.agents.runtimes.runner.session import Descriptor, RunnerSession
from runner_pipe_support import connection, send

EXEC = Path(__file__).resolve().parents[1] / "runners/dsh/src/exec.ts"
SESSION = Path(__file__).resolve().parents[1] / "runners/dsh/src/session.ts"


def _run_node(tmp_path: Path, script: str, *, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    node = require_node()
    path = tmp_path / "probe.mts"
    path.write_text(script)
    return subprocess.run([node, str(path)], cwd=tmp_path, capture_output=True, text=True, timeout=timeout)


def _dirs(tmp_path: Path) -> dict[str, str]:
    cwd, home, state = tmp_path / "work", tmp_path / "home", tmp_path / "state"
    for path in (cwd, home, state):
        path.mkdir()
    return {"cwd": str(cwd), "home": str(home), "state": str(state)}


def test_dsh_runner_refuses_bash_session_without_confinement(tmp_path):
    paths = _dirs(tmp_path)
    script = f"""
import {{ newSession }} from {json.dumps(SESSION.as_uri())};
const base = {{
  session_key: 'key', role: 'worker', cwd: {json.dumps(paths['cwd'])}, home: {json.dumps(paths['home'])},
  state_dir: {json.dumps(paths['state'])}, add_dirs: [], env: {{}},
  provider: {{protocol: 'anthropic-messages', base_url: 'http://127.0.0.1:9', model: 'm', api_key: 'k',
    account_id: 'a', effort: null, context_window: null}},
  system_prompt: {{mode: 'append', text: 'x'}},
  tools: {{builtin: ['read', 'glob', 'grep', 'write', 'edit', 'bash'], platform: [], read_only: false}},
  limits: {{tool_timeout_s: 30, max_requests_per_turn: 1}},
}};
const seen = [];
for (const params of [base, {{...base, shell_confinement: {{mode: 'enforced', mechanism: 'macos-seatbelt', prefix: ['relative'], deny_paths: []}}}}]) {{
  try {{ await newSession(params); seen.push({{accepted: true}}); }}
  catch (error) {{ seen.push({{code: error.code, message: error.message}}); }}
}}
const outside = {json.dumps(str(tmp_path / 'outside'))};
const allowed = {{...base, shell_confinement: {{mode: 'off'}}}};
const sibling = {{...base, shell_confinement: {{mode: 'enforced', mechanism: 'macos-seatbelt', prefix: ['/bin/true'], deny_paths: [outside]}}}};
const bwrapfs = {{...base, shell_confinement: {{mode: 'enforced', mechanism: 'linux-bwrap-fs', prefix: ['/usr/bin/bwrap'], deny_paths: [outside]}}}};
const overlap = {{...base, shell_confinement: {{mode: 'enforced', mechanism: 'macos-seatbelt', prefix: ['/bin/true'], deny_paths: [{json.dumps(str(Path(paths['cwd']) / 'ops'))}]}}}};
for (const params of [allowed, sibling, bwrapfs, overlap]) {{
  try {{ await newSession(params); seen.push({{accepted: true}}); }}
  catch (error) {{ seen.push({{code: error.code, message: error.message}}); }}
}}
console.log(JSON.stringify(seen));
"""
    (tmp_path / "outside").mkdir()
    (Path(paths["cwd"]) / "ops").mkdir()
    result = _run_node(tmp_path, script)
    assert result.returncode == 0, result.stderr
    missing, relative, off, sibling, bwrapfs, overlap = json.loads(result.stdout)
    assert missing == {"code": -32602, "message": "invalid shell confinement"}
    assert relative == {"code": -32602, "message": "invalid shell confinement"}
    assert off.get("message") != "invalid shell confinement"
    assert sibling.get("message") != "invalid shell confinement"
    assert bwrapfs.get("message") != "invalid shell confinement"
    assert overlap == {"code": -32602, "message": "invalid shell confinement"}


def test_dsh_executor_never_falls_back_on_launcher_failure(tmp_path):
    marker = tmp_path / "bash-ran"
    launcher = tmp_path / "launcher.sh"
    launcher.write_text("#!/bin/sh\necho 'sandbox-exec: sandbox_apply: Operation not permitted' >&2\nexit 71\n")
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    command = f"touch {marker}"
    script = f"""
import {{ fork }} from 'node:child_process';
const child = fork({json.dumps(str(EXEC))}, ['--looper-bash-executor'], {{
  env: {{}}, detached: true, stdio: ['ignore', 'pipe', 'pipe', 'ipc'] }});
const messages = [];
child.on('message', message => messages.push(message));
child.send({{
  cwd: {json.dumps(str(tmp_path))}, env: {{PATH: '/usr/bin:/bin'}}, command: {json.dumps(command)},
  confinement: {{mode: 'enforced', mechanism: 'macos-seatbelt', prefix: [{json.dumps(str(launcher))}], deny_paths: []}},
}});
const deadline = Date.now() + 8000;
while (!messages.some(message => message.error || (message.phase === undefined && message.code !== undefined)) && Date.now() < deadline) {{
  await new Promise(resolve => setTimeout(resolve, 20));
}}
if (child.connected) child.disconnect();
console.log(JSON.stringify(messages));
"""
    result = _run_node(tmp_path, script)
    assert result.returncode == 0, result.stderr
    messages = json.loads(result.stdout)
    assert not marker.exists()
    assert any(message.get("error", "").startswith("LOOPER_CONFINEMENT_LAUNCH") for message in messages)
    missing = tmp_path / "missing.mts"
    missing.write_text(textwrap.dedent(f"""
    import {{ fork }} from 'node:child_process';
    const child = fork({json.dumps(str(EXEC))}, ['--looper-bash-executor'], {{
      env: {{}}, detached: true, stdio: ['ignore', 'pipe', 'pipe', 'ipc'] }});
    const messages = [];
    child.on('message', message => messages.push(message));
    child.send({{cwd: {json.dumps(str(tmp_path))}, env: {{PATH: '/usr/bin:/bin'}}, command: {json.dumps(command)}}});
    const deadline = Date.now() + 8000;
    while (!messages.some(message => message.error || (message.phase === undefined && message.code !== undefined)) && Date.now() < deadline) {{
      await new Promise(resolve => setTimeout(resolve, 20));
    }}
    if (child.connected) child.disconnect();
    console.log(JSON.stringify(messages));
    """))
    second = subprocess.run([require_node(), str(missing)], cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert second.returncode == 0, second.stderr
    refused = json.loads(second.stdout)
    assert any(message.get("error") == "LOOPER_CONFINEMENT_MISSING: refusing unsandboxed bash" for message in refused)
    assert not marker.exists()


def test_dsh_path_guard_blocks_ops_when_cwd_overlaps(tmp_path):
    home = tmp_path / "home"
    ops = home / "ops"
    ops.mkdir(parents=True)
    secret = ops / "server.toml"
    secret.write_text("secret-value")
    (home / "note.txt").write_text("visible")
    link = home / "linked.toml"
    link.symlink_to(secret)
    script = f"""
import {{ pathGuard }} from {json.dumps(EXEC.as_uri())};
import {{ realpathSync }} from 'node:fs';
const home = realpathSync({json.dumps(str(home))});
const ops = realpathSync(home + '/ops');
const record = {{cwd: home, roots: [home], denyPaths: [ops]}};
const verdict = (file) => pathGuard(record, {{name: 'read', arguments: {{file_path: file}}}}) ?? null;
const open = pathGuard({{cwd: home, roots: [home]}}, {{name: 'read', arguments: {{file_path: home + '/note.txt'}}}}) ?? null;
console.log(JSON.stringify({{
  secret: verdict(home + '/ops/server.toml'),
  link: verdict(home + '/linked.toml'),
  note: verdict(home + '/note.txt'),
  open,
}}));
"""
    result = _run_node(tmp_path, script)
    assert result.returncode == 0, result.stderr
    body = json.loads(result.stdout)
    assert body["secret"] and "LOOPER_PATH" in body["secret"]
    assert body["link"] and "LOOPER_PATH" in body["link"]
    assert body["note"] is None
    assert body["open"] is None


def _session_params(**extra):
    params = {
        "session_key": "key", "role": "worker", "cwd": "/work", "add_dirs": [], "env": {},
        "home": "/home", "state_dir": "/state",
        "provider": {"account_id": "account", "reasoning": False, "protocol": "anthropic-messages",
                     "base_url": "http://127.0.0.1:9", "model": "m", "api_key": "k",
                     "effort": None, "context_window": None},
        "system_prompt": {"mode": "append", "text": "x"},
        "tools": {"builtin": ["read", "bash"], "read_only": False, "platform": []},
        "limits": {"max_requests_per_turn": 1, "tool_timeout_s": 30, "tool_output_bytes": 102400},
    }
    params.update(extra)
    return params


def test_protocol_keeps_shell_confinement_and_its_echo():
    off = {"mode": "off"}
    decoded = runner_protocol.decode_params("session/new", _session_params(shell_confinement=off))
    assert decoded["shell_confinement"] == off
    assert "shell_confinement" not in runner_protocol.decode_params("session/new", _session_params())
    enforced = {"mode": "enforced", "mechanism": "linux-bwrap", "prefix": ["/usr/bin/bwrap"], "deny_paths": ["/ops"]}
    assert runner_protocol.decode_params(
        "session/new", _session_params(shell_confinement=enforced))["shell_confinement"] == enforced
    filesystem = {**enforced, "mechanism": "linux-bwrap-fs"}
    assert runner_protocol.decode_params(
        "session/new", _session_params(shell_confinement=filesystem))["shell_confinement"] == filesystem
    with pytest.raises(runner_protocol.ProtocolError):
        runner_protocol.decode_params("session/new", _session_params(shell_confinement={"mode": "maybe"}))
    report = {"tools": ["bash", "read"], "roots": ["/work"], "confinement": {"mode": "off", "mechanism": None}}
    result = runner_protocol.decode_result("session/new", {"session_id": "s", "report": report}, {})
    assert result["report"]["confinement"] == {"mode": "off", "mechanism": None}


def test_default_confinement_leaves_the_launch_command_unchanged(tmp_path):
    wire = shell_wire(cwd="/work", home="/home", runtime_root="/runtime", role="worker")
    assert wire == {"mode": "off"}
    argv = ["/usr/local/bin/node", "--max-old-space-size=256", "/usr/local/bin/dsh"]
    assert confined_argv(argv, wire) == argv
    assert confined_argv(argv, {"mode": "exempt", "deny_paths": []}) == argv
    assert DshRunnerRuntime.shell_sandbox is False
    prompt = tmp_path / "prompt.md"
    prompt.write_text("unchanged prompt")
    descriptor = Descriptor(
        "dsh", "worker", "account", ApiProtocol.ANTHROPIC_MESSAGES, "http://127.0.0.1:9", "m", None, None,
        str(prompt), builtin=("read", "bash"))
    assert "sandbox-exec" not in descriptor.to_argv()
    assert "bwrap" not in descriptor.to_argv()


def test_an_enforced_engine_plan_wraps_and_a_refused_plan_does_not_start(tmp_path, monkeypatch):
    from looper.agents import process_confinement

    monkeypatch.setattr(process_confinement, "DEFAULT_MODE", process_confinement.ConfinementMode.ENFORCED)
    with pytest.raises(ProcessFailed):
        shell_wire(cwd=str(tmp_path), home=str(tmp_path / "home"), runtime_root=str(tmp_path / "runtime"))

    def plan_for(request):
        assert request.mode is process_confinement.ConfinementMode.ENFORCED
        assert request.runtime_type == "dsh"
        return process_confinement.ConfinementPlan(
            process_confinement.ConfinementReason.OK, True, "linux-bwrap-fs", bwrap_args=("--dev-bind", "/", "/"))

    def wrap(command, plan):
        return ["bwrap", *plan.bwrap_args, "--", *command]

    def rules(request):
        return process_confinement._Rules(
            process_confinement.ConfinementReason.OK, runtime_root=str(tmp_path / "runtime"),
            read_denies=(str(tmp_path / "ops"),), unix_sockets=(str(tmp_path / "docker.sock"),))

    monkeypatch.setattr(process_confinement, "plan_for", plan_for)
    monkeypatch.setattr(process_confinement, "wrap", wrap)
    monkeypatch.setattr(process_confinement, "_rules", rules)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    wire = shell_wire(cwd=str(tmp_path / "work"), home=str(tmp_path / "home"), runtime_root=str(tmp_path / "runtime"),
                      role="worker")
    assert wire["mode"] == "enforced" and wire["mechanism"] == "linux-bwrap-fs"
    assert wire["prefix"] == ["/usr/bin/bwrap", "--dev-bind", "/", "/", "--"]
    assert wire["deny_paths"] == [str(tmp_path / "runtime"), str(tmp_path / "ops"), str(tmp_path / "docker.sock")]
    assert confined_argv(["/bin/true"], wire) == [*wire["prefix"], "/bin/true"]


def test_enforced_prefix_wraps_the_sdk_process_and_a_relative_prefix_does_not_spawn(tmp_path, monkeypatch):
    monkeypatch.setattr(proc_tree, "spawns_fenced", lambda: False)
    seen = []

    def capture(self, **kwargs):
        seen.append(list(kwargs["argv"]))
        raise ProcessFailed("captured")

    monkeypatch.setattr(SdkProcess, "__init__", capture)
    manager = SessionManager(tmp_path / "runtime", ceiling=1)

    def start(wire, session_id):
        monkeypatch.setattr("looper.agents.runtimes.dsh_sdk.manager.shell_wire", lambda **_kwargs: wire)
        try:
            manager.start(session_id, cwd=tmp_path, provider="p", model="m", command=["/bin/true"])
        except ProcessFailed as exc:
            return str(exc)
        raise AssertionError("the sdk process started")

    assert start({"mode": "off"}, "off") == "captured"
    assert seen == [["/bin/true"]]
    prefix = ["/usr/bin/sandbox-exec", "-p", "(version 1)"]
    enforced = {"mode": "enforced", "mechanism": "macos-seatbelt", "prefix": prefix, "deny_paths": []}
    assert start(enforced, "on") == "captured"
    assert seen[-1] == [*prefix, "/bin/true"]
    before = len(seen)
    assert "prefix" in start(
        {"mode": "enforced", "mechanism": "macos-seatbelt", "prefix": ["relative"], "deny_paths": []}, "bad")
    assert len(seen) == before


def test_runner_handshake_requires_the_echo_and_releases_the_lease(tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("unchanged prompt")
    descriptor = Descriptor(
        "dsh", "worker", "account", ApiProtocol.ANTHROPIC_MESSAGES, "http://127.0.0.1:9", "m", None, None,
        str(prompt), builtin=("read", "bash"), system_prompt_mode="append")

    async def _finish(starting):
        try:
            await starting
        except Exception as exc:
            return exc
        return None

    async def start_with(report_confinement):
        released = []
        async with connection() as (bridge, reader, writer, _):
            lease = SimpleNamespace(
                bridge=bridge, runner_id="dsh-1", valid=True, session_id=None, home=tmp_path / "home",
                wake_tree=lambda: None)

            async def open_session(params):
                lease.session_id = await bridge.open_session({
                    **params, "session_key": "private", "home": str(tmp_path), "state_dir": str(tmp_path)})
                return lease.session_id

            async def release():
                released.append(lease.session_id)
                lease.valid = False

            lease.open_session, lease.load_session, lease.release = open_session, open_session, release

            async def acquire(kind, *, owner=None, state_dir=None):
                assert kind == "dsh" and owner is None
                return lease

            supervisor = SimpleNamespace(acquire=acquire, root=tmp_path / "runners")
            session = RunnerSession("worker-run", supervisor, "dsh", owned=False, state_dir=tmp_path)
            starting = asyncio.create_task(session.start(
                descriptor.to_argv(), cwd=str(tmp_path), signature=1, env={KEY_ENV: "synthetic-key"}))
            request = await runner_protocol.read_frame(reader)
            echoed = request.params.get("shell_confinement")
            await send(writer, runner_protocol.Response(request.id, result={
                "session_id": "s",
                "report": {"tools": ["bash", "read"], "roots": [str(tmp_path)], "confinement": report_confinement},
            }))
            return session, await _finish(starting), echoed, released

    async def exercise():
        async with asyncio.timeout(10):
            session, error, echoed, released = await start_with({"mode": "off", "mechanism": None})
            assert error is None and echoed == {"mode": "off"}
            assert session._lease is not None and not released
            assert "sandbox-exec" not in session.command
            failed, failed_error, failed_echo, failed_released = await start_with(
                {"mode": "enforced", "mechanism": "macos-seatbelt"})
            assert isinstance(failed_error, ValueError)
            assert "runner confinement handshake did not match" in str(failed_error)
            assert failed_echo == {"mode": "off"}
            assert failed._lease is None and failed_released

    asyncio.run(exercise())


def test_a_fake_runner_session_does_not_send_shell_confinement(tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("unchanged prompt")
    descriptor = Descriptor(
        "fake", "worker", "account", ApiProtocol.OPENAI_RESPONSES, "https://example.invalid", "m", None, None,
        str(prompt), builtin=("read", "bash"))

    async def exercise():
        async with connection() as (bridge, reader, writer, _):
            lease = SimpleNamespace(bridge=bridge, runner_id="fake-1", valid=True, session_id=None, wake_tree=lambda: None)

            async def open_session(params):
                lease.session_id = await bridge.open_session({
                    **params, "session_key": "private", "home": str(tmp_path), "state_dir": str(tmp_path)})
                return lease.session_id

            async def release():
                lease.valid = False

            lease.open_session, lease.release = open_session, release

            async def acquire(kind, *, owner=None, state_dir=None):
                assert kind == "fake"
                return lease

            session = RunnerSession("worker-run", SimpleNamespace(acquire=acquire), "fake", owned=False)
            starting = asyncio.create_task(session.start(
                descriptor.to_argv(), cwd=str(tmp_path), signature=1, env={KEY_ENV: "synthetic-key"}))
            async with asyncio.timeout(10):
                request = await runner_protocol.read_frame(reader)
                assert "shell_confinement" not in request.params
                await send(writer, runner_protocol.Response(request.id, result={"session_id": "s"}))
                await starting
            assert session.started

    asyncio.run(exercise())
