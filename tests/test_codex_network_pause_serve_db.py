"""Codex transport errors open a network pause through a real isolated server and a Codex CLI stand-in."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
import time
import tomllib
from urllib.parse import unquote, urlsplit

import pytest

from tests.db_support import DSN, fresh_database_without_recording

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL")
ROOT = Path(__file__).resolve().parents[1]

# A Planner stand-in that always answers: it never fails, so only the Codex Worker can drive a pause.
_CLAUDE = r'''
import json, sys
args = sys.argv[1:]
if '--version' in args:
    print('2.1.285 (stand-in)'); sys.exit(0)
if args[:1] == ['auth']:
    print('{"loggedIn":true}'); sys.exit(0)
flag = next(flag for flag in ('--append-system-prompt-file', '--system-prompt-file') if flag in args)
prompt = open(args[args.index(flag) + 1]).read()

def answer(value):
    text = 'Done.\n```json\n' + json.dumps(value) + '\n```'
    for event in (
        {'type': 'system', 'subtype': 'init', 'session_id': 'planner-session', 'model': 'stand-in'},
        {'type': 'assistant', 'session_id': 'planner-session',
         'message': {'role': 'assistant', 'content': [{'type': 'text', 'text': text}]}},
        {'type': 'result', 'subtype': 'success', 'is_error': False, 'result': text,
         'session_id': 'planner-session', 'total_cost_usd': 0.001,
         'usage': {'input_tokens': 10, 'output_tokens': 10}},
    ):
        print(json.dumps(event), flush=True)

for line in sys.stdin:
    item = json.loads(line)['message']['content']
    text = item if isinstance(item, str) else ''.join(part.get('text', '') for part in item)
    if '[PLAN]' in text or 'Your last reply broke the reply contract' in text:
        answer({'steps': [{'id': 'work', 'instruction': 'Complete the synthetic work.',
                           'acceptance_criteria': ['A result is available.'], 'depends_on': [], 'review': False}]})
    elif text.startswith('[DECISION]'):
        if 'status: failed' in text:
            # A worker run that failed without a network pause reaches one decision; fail the task deterministically
            # instead of retrying, so the negative cases end on the single failed dispatch.
            answer({'decision': 'fail', 'reason': 'The Worker run failed and the failure was not a network pause.'})
        else:
            answer({'decision': 'accept', 'reason': 'Synthetic work succeeded.', 'summary': 'Completed.',
                    'final': {'delivered': 'Synthetic result.', 'how_to_use': 'Read the result.',
                              'verification': 'Fixture checks passed.', 'open_issues': 'None.'}})
    else:
        answer({'action': 'none', 'reply': 'Fixture reply.'})
'''

# A Codex exec stand-in. The positive variants put the transport text in Codex's error envelope (an error event
# plus turn.failed) on the first attempt; the negative variants put the same words in tool output or the model's
# reply and fail with a generic envelope message, which must not open a pause. The task marker lives in the run
# home's AGENTS.md (the worker's system prompt), not in the stdin turn, exactly as on the real path.
_CODEX = r'''
import json, os, re, sys
from pathlib import Path
state = Path(sys.argv[1]); args = sys.argv[2:]
if '--version' in args:
    print('codex-cli 0.160.0'); sys.exit(0)
if 'login' in args:
    print('Logged in using ChatGPT'); sys.exit(0)
if 'app-server' in args:
    sys.exit(0)
assert 'exec' in args, args
home = Path(os.environ.get('CODEX_HOME', ''))
instructions = (home / 'AGENTS.md').read_text(encoding='utf-8') if home else ''
prompt = instructions + '\n' + sys.stdin.read()
match = re.search(r'codex_net_variant=(\w+)', prompt)
variant = match.group(1) if match else 'unknown'
assert 'Your step:' in instructions, 'the stand-in only runs as a worker'
TRANSPORT = {
    'stream': 'stream disconnected before completion: error sending request',
    'routing': 'workspace routing discovery timed out',
    'sending': 'error sending request',
}

def emit(event):
    print(json.dumps(event), flush=True)

def fail(message, *, generic=False, tool=False, reply=False):
    emit({'type': 'thread.started', 'thread_id': 'codex-net-thread'})
    if tool:
        emit({'type': 'item.completed', 'item': {'id': 'call-1', 'type': 'command_execution',
              'command': 'echo probe', 'aggregated_output': message, 'exit_code': 0, 'status': 'completed'}})
    if reply:
        emit({'type': 'item.completed', 'item': {'id': 'answer-1', 'type': 'agent_message', 'text': message}})
    if generic:
        emit({'type': 'turn.failed', 'error': {'message': 'the turn failed'}})
    else:
        emit({'type': 'error', 'message': message})
        emit({'type': 'turn.failed', 'error': {'message': message}})
    sys.exit(1)

def succeed():
    text = json.dumps({'status': 'completed', 'changed_files': {}, 'deleted_files': [],
                       'summary': 'Synthetic work completed.'})
    emit({'type': 'thread.started', 'thread_id': 'codex-net-thread'})
    emit({'type': 'item.completed', 'item': {'id': 'answer', 'type': 'agent_message', 'text': text}})
    emit({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 10}})
    sys.exit(0)

count = state / (variant + '.count')
previous = int(count.read_text()) if count.exists() else 0
count.write_text(str(previous + 1))
if variant in TRANSPORT:
    if previous == 0:
        fail(TRANSPORT[variant])
    succeed()
if variant == 'tool_text':
    fail(TRANSPORT['routing'], generic=True, tool=True)
if variant == 'reply_text':
    fail(TRANSPORT['routing'], generic=True, reply=True)
fail('the turn failed', generic=True)
'''


def _query(url, sql, *args):
    import asyncpg

    async def run():
        conn = await asyncpg.connect(url, timeout=10)
        try:
            return [dict(row) for row in await conn.fetch(sql, *args)]
        finally:
            await conn.close()
    return asyncio.run(run())


def _until(check, label, timeout=60):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        assert time.monotonic() < deadline, f"timed out waiting for {label}"
        time.sleep(.1)


@contextmanager
def _serve(root, url):
    from evals.prompt_regression.runner import Api, free_port
    from looper import ops_config
    from looper.agents import operator_auth

    runtime, home, binary, state = (root / name for name in ("runtime", "home", "bin", "state"))
    for directory in (runtime, home, binary, state, home / ".codex"):
        directory.mkdir(parents=True, exist_ok=True)
    (home / ".codex" / "auth.json").write_text("{}")
    (binary / "claude").write_text(f"#!{sys.executable}\n" + _CLAUDE)
    codex_script = root / "fixture_codex.py"
    codex_script.write_text(_CODEX)
    (binary / "codex").write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(codex_script))} "
        f"{shlex.quote(str(state))} \"$@\"\n")
    for name in ("grok", "omp", "pi", "dsh", "coco", "cursor-agent", "agent", "ttadk", "lark-cli"):
        (binary / name).write_text('#!%s\nimport sys; sys.exit(76)\n' % sys.executable)
    for path in binary.iterdir():
        path.chmod(0o755)
    port = free_port()
    assert port != 8767
    config = ops_config.OpsConfig(runtime_root=runtime, path=runtime / ops_config.FILE, database_url=url,
        host="127.0.0.1", port=port, operator_notes_root=str(home / "notes"), pi_runtime="cli", dsh_runtime="cli")
    ops_config.write_private(config.path, ops_config.render(config))
    saved = tomllib.loads(config.path.read_text())
    assert saved["server"]["port"] == port != 8767 and saved["database"]["url"] == url
    env = {key: value for key, value in os.environ.items() if key not in ops_config.VARIABLES
           and not key.endswith("_API_KEY") and not key.startswith(("LOOPER_", "LOOPX_", "TELEGRAM_", "LARK_",
               "FEISHU_", "CLAUDE_", "ANTHROPIC_", "OPENAI_", "GROK_", "CODEX_"))}
    env.update(HOME=str(home), PATH=str(binary) + os.pathsep + os.environ["PATH"], PYTHONPATH=str(ROOT),
        CLAUDE_CONFIG_DIR=str(home / ".claude"), CODEX_HOME=str(home / ".codex"), GROK_HOME=str(home / ".grok"),
        LOOPER_DEFAULT_COORDINATOR_MODE="planner")
    log = (root / "serve.log").open("w")
    bootstrap = f"""
from pathlib import Path
from looper.agents import network_pause
network_pause.PROBE_INITIAL_SECONDS = .1
network_pause.PROBE_MAX_SECONDS = .2
original_probe = network_pause.probe
async def observed_probe(target):
    connected = await original_probe(target)
    with Path({str(state / 'probes.jsonl')!r}).open('a') as output:
        output.write(str(connected) + '\\n')
    return connected
network_pause.probe = observed_probe
from looper.cli import main
import sys
sys.exit(main(sys.argv[1:]))
"""
    process = subprocess.Popen([sys.executable, "-c", bootstrap,
        "serve", "--config", str(config.path),
        "--runtime-root", str(runtime)], cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)

    class IsolatedApi(Api):
        def request(self, method, path, body=None, **query):
            assert urlsplit(self.base_url).port == port != 8767
            return super().request(method, path, body, **query)

    api = IsolatedApi(f"http://127.0.0.1:{port}", timeout=10)
    try:
        def ready():
            assert process.poll() is None, "isolated server exited before readiness"
            api.token = operator_auth.read_token(runtime)
            if api.token is None:
                return False
            try:
                return api.post("/api/v1/system/status", {})
            except Exception:
                return False
        _until(ready, "isolated server startup", timeout=45)
        yield api, state
    except BaseException:
        print((root / "serve.log").read_text(errors="replace")[-14000:])
        raise
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        log.close()


@pytest.mark.parametrize("variant,message", [
    ("stream", "stream disconnected before completion"),
    ("routing", "workspace routing discovery timed out"),
    ("sending", "error sending request"),
])
def test_a_codex_transport_envelope_pauses_and_the_step_resumes(tmp_path, variant, message):
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
        "-c", "user.name=Example", "-c", "user.email=dev@example.org", "commit", "--allow-empty", "-qm", "Initial"],
        cwd=work, check=True, capture_output=True)
    with socket.socket() as endpoint, fresh_database_without_recording(str(DSN)) as (url, _):
        endpoint.bind(("127.0.0.1", 0))  # Bound but not listening: the model endpoint is unavailable.
        endpoint_url = f"http://127.0.0.1:{endpoint.getsockname()[1]}"
        _query(url, "INSERT INTO agent_setting_layers(scope,env) VALUES('system',$1::jsonb) RETURNING scope",
               json.dumps([{"key": "OPENAI_BASE_URL", "value": endpoint_url}]))
        with _serve(tmp_path, url) as (api, state):
            def call(operation, body=None):
                return api.post("/api/v1/" + operation.replace(".", "/"), body or {})
            def confirmed(operation, body):
                answer = call(operation, body)
                if answer["status"] == "needs_confirmation":
                    answer = call("confirm", {"confirmation_id": answer["confirmation_id"]})
                return answer
            def detail():
                return call("tasks.detail", {"task_id": task_id})["result"]

            confirmed("network_pause.update", {"enabled": True, "max_pause_seconds": 60})
            models = call("ops.models.list")["result"]["models"]
            model = next(row for row in models if row["provider_id"] == "prov-codex-login")
            profile = call("profiles.create", {"name": "Codex network worker", "runtime_id": "rt-codex",
                                               "model_id": model["model_id"]})["result"]["profile"]
            confirmed("agent_settings.update_role", {"role": "worker",
                                                      "values": {"profile_id": profile["profile_id"]}})
            project = call("project_admin.create", {"name": "Codex network recovery", "work_dir": str(work),
                "task_workspaces": "in_place", "step_workspaces": "shared", "operator_notes": "off",
                "vault": "off", "distill_lessons": "off"})["result"]["project"]["project_id"]
            task_id = call("tasks.create", {"project_id": project,
                "requirement": f"Synthetic codex_net_variant={variant}"})["result"]["task_id"]
            confirmed("ops.task_control.start", {"task_id": task_id})

            paused = _until(lambda: (row if (row := detail()).get("network_pause") else None), "network pause")
            assert paused["network_pause"]["state"] == "paused"
            assert paused["phase"] == "waiting"
            probe_log = state / "probes.jsonl"
            _until(lambda: probe_log.exists() and "False" in probe_log.read_text(), "failed real TCP probe")
            pauses = _query(url, "SELECT id, reason, state, end_reason, continuation FROM task_network_pauses")
            assert len(pauses) == 1 and pauses[0]["state"] == "paused" and pauses[0]["end_reason"] is None
            continuation = pauses[0]["continuation"]
            if isinstance(continuation, str):  # jsonb comes back as text on some drivers
                continuation = json.loads(continuation)
            assert continuation["kind"] == "step"
            assert int((state / f"{variant}.count").read_text()) == 1  # no redispatch while the probe fails

            endpoint.listen()
            completed = _until(lambda: (row if (row := detail())["status"] == "completed" else None),
                               "probe recovery")
            assert completed.get("network_pause") is None
            assert int((state / f"{variant}.count").read_text()) >= 2
            assert "True" in probe_log.read_text().splitlines()
            resumed = _query(url, "SELECT state, end_reason, ended_at IS NOT NULL AS ended FROM task_network_pauses")[0]
            assert resumed == {"state": "paused", "end_reason": "resumed", "ended": True}
            stats = call("metrics.task_outcomes")["result"]["network_pause"]
            assert stats["pause_count"] == stats["resume_count"] == 1 and stats["duration_seconds"] > 0


@pytest.mark.parametrize("variant", ["tool_text", "reply_text"])
def test_the_same_words_outside_codex_s_envelope_do_not_pause(tmp_path, variant):
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
        "-c", "user.name=Example", "-c", "user.email=dev@example.org", "commit", "--allow-empty", "-qm", "Initial"],
        cwd=work, check=True, capture_output=True)
    with socket.socket() as endpoint, fresh_database_without_recording(str(DSN)) as (url, _):
        endpoint.bind(("127.0.0.1", 0))
        _query(url, "INSERT INTO agent_setting_layers(scope,env) VALUES('system',$1::jsonb) RETURNING scope",
               json.dumps([{"key": "OPENAI_BASE_URL", "value":
                            f"http://127.0.0.1:{endpoint.getsockname()[1]}"}]))
        with _serve(tmp_path, url) as (api, state):
            def call(operation, body=None):
                return api.post("/api/v1/" + operation.replace(".", "/"), body or {})
            def confirmed(operation, body):
                answer = call(operation, body)
                if answer["status"] == "needs_confirmation":
                    answer = call("confirm", {"confirmation_id": answer["confirmation_id"]})
                return answer
            def detail():
                return call("tasks.detail", {"task_id": task_id})["result"]

            confirmed("network_pause.update", {"enabled": True, "max_pause_seconds": 60})
            models = call("ops.models.list")["result"]["models"]
            model = next(row for row in models if row["provider_id"] == "prov-codex-login")
            profile = call("profiles.create", {"name": "Codex negative worker", "runtime_id": "rt-codex",
                                               "model_id": model["model_id"]})["result"]["profile"]
            confirmed("agent_settings.update_role", {"role": "worker",
                                                      "values": {"profile_id": profile["profile_id"]}})
            project = call("project_admin.create", {"name": "Codex no false pause", "work_dir": str(work),
                "task_workspaces": "in_place", "step_workspaces": "shared", "operator_notes": "off",
                "vault": "off", "distill_lessons": "off"})["result"]["project"]["project_id"]
            task_id = call("tasks.create", {"project_id": project,
                "requirement": f"Synthetic codex_net_variant={variant}"})["result"]["task_id"]
            confirmed("ops.task_control.start", {"task_id": task_id})

            failed = _until(lambda: (row if (row := detail())["status"] == "failed" else None),
                            "failure without a pause")
            assert failed.get("network_pause") is None
            assert _query(url, "SELECT count(*) AS total FROM task_network_pauses")[0]["total"] == 0
            assert int((state / f"{variant}.count").read_text()) == 1
            assert not (state / "probes.jsonl").exists()
