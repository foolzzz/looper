"""Provider keys stay out of DSH child environments, and the first upstream error is scrubbed.

A tool-less role under the default runner still launches the DSH CLI. The key must not be readable from that
child the way another same-user process reads an environment (``ps -E`` on macOS, ``/proc/<pid>/environ`` on
Linux). A provider 401 that echoes the key on the first attempt must not land in runner state or in an event.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from looper import child_env
from looper.agents import dsh_key_handoff, proc_tree
from looper.agents.agent_settings import Access, AgentType
from looper.agents.runtimes import dsh, dsh_runner
from tests.test_dsh_no_tools import _command, _run_launch, _tool_less

_PROBE = "LOOPER_DSH_ENV_PROBE"


def _with_key(launch, key: str):
    settings = launch.settings
    resolved = settings.profile.resolved_model
    provider = replace(resolved.provider, api_key=key)
    profile = replace(
        settings.profile, resolved_model=replace(resolved, provider=provider)
    )
    return replace(launch, settings=replace(settings, profile=profile))


def _pids(root: int) -> list[int]:
    try:
        listed = subprocess.run(
            ["ps", "-ax", "-o", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        # Some hosts forbid ps. The child's own env dump is still the sample.
        return []
    children: dict[int, list[int]] = {}
    for line in listed.stdout.splitlines():
        pid_s, ppid_s = line.split()
        children.setdefault(int(ppid_s), []).append(int(pid_s))
    found, stack = [], [root]
    while stack:
        pid = stack.pop()
        if pid in found:
            continue
        found.append(pid)
        stack.extend(children.get(pid, ()))
    grouped = subprocess.run(
        ["ps", "-g", str(root), "-o", "pid="], capture_output=True, text=True, timeout=3
    )
    if grouped.returncode == 0:
        for line in grouped.stdout.splitlines():
            pid = int(line.strip())
            if pid not in found:
                found.append(pid)
    return found


def _listed_environment(pid: int) -> str:
    """``/proc/<pid>/environ`` when it exists, plus ``ps -E`` for that pid."""
    parts = []
    proc = Path(f"/proc/{pid}/environ")
    if proc.is_file():
        parts.append(proc.read_bytes().replace(b"\0", b"\n").decode("utf-8", "replace"))
    try:
        result = subprocess.run(
            ["ps", "-E", "-ww", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is not None:
        parts.append(result.stdout)
    return "\n".join(parts)


def test_runner_no_tools_child_environment_has_no_provider_key(tmp_path):
    """The real no-tools launch argv and environment, sampled from the live child.

    The stand-in records the environment block ``env`` would show (the bytes ``/proc/<pid>/environ`` carries on
    Linux). ``ps -E`` is included too. On macOS it often prints only the command, so the recorded block is what
    proves the key is present or absent; a missing probe fails the test instead of passing on an empty sample.
    """
    key = "DUMMY-DSH-KEY-" + secrets.token_hex(8)
    probe = "probe-visible-" + secrets.token_hex(4)
    launch = _with_key(_tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR), key)
    runner = dsh_runner.DshRunnerRuntime(None, dsh=None)
    cwd = tmp_path / "cwd"
    command = _command(tmp_path, launch, cwd=cwd, runtime=runner)
    index = 1
    while index < len(command) and "=" in command[index]:
        index += 1
    executable = Path(command[index])
    dump = tmp_path / "child-environ.txt"
    executable.write_text('#!/bin/sh\nenv > "$LOOPER_DSH_ENV_DUMP"\nexec sleep 30\n')
    executable.chmod(0o755)
    env = {
        **runner.environment(launch),
        child_env.AGENT_RUN_ENV: launch.role.value,
        _PROBE: probe,
        "LOOPER_DSH_ENV_DUMP": str(dump),
    }

    async def launch_once():
        process = await proc_tree.spawn(*command, env=env)
        try:
            deadline = time.monotonic() + 3
            recorded = ""
            while time.monotonic() < deadline:
                if dump.is_file():
                    recorded = dump.read_text(encoding="utf-8", errors="replace")
                    if probe in recorded:
                        break
                await asyncio.sleep(0.05)
            visible = "\n".join(_listed_environment(pid) for pid in _pids(process.pid))
            assert probe in recorded, (
                "the child did not record its environment; the sample proves nothing"
            )
            if key in recorded or key in visible:
                raise AssertionError("provider key was in a no-tools child environment")
            if "DEEPSEEK_API_KEY=" in recorded:
                raise AssertionError("provider key variable was in a no-tools child environment")
            if key in "\n".join(command):
                raise AssertionError("provider key was in the no-tools command")
            home = next(part.split("=", 1)[1] for part in command if part.startswith("DSH_HOME="))
            if (Path(home) / "provider-key").exists():
                raise AssertionError("a tool-less run left a provider key file")
        finally:
            await proc_tree.end(process, label="dsh key env probe")

    asyncio.run(launch_once())


def _child_environment(tmp_path, launch, command) -> str:
    """Run the launch command as a shell that records ``env``, and return that record."""
    index = 1
    while index < len(command) and "=" in command[index]:
        index += 1
    executable = Path(command[index])
    dump = tmp_path / "cli-environ.txt"
    probe = "probe-visible-" + secrets.token_hex(4)
    executable.write_text('#!/bin/sh\nenv > "$LOOPER_DSH_ENV_DUMP"\nexec sleep 30\n')
    executable.chmod(0o755)
    env = {**launch.environment(), _PROBE: probe, "LOOPER_DSH_ENV_DUMP": str(dump)}

    async def launch_once() -> str:
        process = await proc_tree.spawn(*command, env=env)
        try:
            deadline = time.monotonic() + 3
            recorded = ""
            while time.monotonic() < deadline:
                if dump.is_file():
                    recorded = dump.read_text(encoding="utf-8", errors="replace")
                    if probe in recorded:
                        break
                await asyncio.sleep(0.05)
            visible = "\n".join(_listed_environment(pid) for pid in _pids(process.pid))
            assert probe in recorded, "the child did not record its environment; the sample proves nothing"
            return recorded + "\n" + visible
        finally:
            await proc_tree.end(process, label="dsh cli key env probe")

    return asyncio.run(launch_once())


def test_explicit_cli_no_tools_child_environment_has_no_provider_key(tmp_path):
    """``[runtimes] dsh = "cli"`` is the same boundary: the key is not in the child environment or argv."""
    key = "DUMMY-DSH-KEY-" + secrets.token_hex(8)
    launch = _with_key(_tool_less(tmp_path, AgentType.PROCESSOR, None), key)
    cwd = tmp_path / "cwd"
    command = _command(tmp_path, launch, cwd=cwd, runtime=dsh.DshRuntime())
    recorded = _child_environment(tmp_path, launch, command)
    assert key not in recorded
    assert "DEEPSEEK_API_KEY=" not in recorded
    assert "LOOPER_DSH_KEY_HANDOFF=" not in recorded
    assert "LOOPER_DSH_KEY_FILE=" not in recorded
    assert key not in "\n".join(command)
    home = Path(next(part.split("=", 1)[1] for part in command if part.startswith("DSH_HOME=")))
    assert not (home / "provider-key").exists()


def test_provider_key_is_read_from_an_fd_before_the_next_module(tmp_path):
    """The preload reads and closes the inherited descriptor before the next module loads. No key file is created.

    The grandchild's stdout is the read result. The pipe is identified by device and inode, so a reused
    descriptor number cannot look like the original pipe, and no shell redirection selects a number.
    """
    node = shutil.which("node")
    assert node, "node is required to prove the descriptor is read before the next module"
    key = "DUMMY-DSH-KEY-" + secrets.token_hex(8)
    launch = _with_key(_tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR), key)
    marker = tmp_path / "probe-result.json"
    grandchild = tmp_path / "grandchild.cjs"
    env = {**launch.environment(), "LOOPER_DSH_PROBE_RESULT": str(marker),
           "LOOPER_DSH_GRANDCHILD": str(grandchild)}
    assert dsh.KEY_ENV not in env and key not in json.dumps(env)
    grandchild.write_text(
        "const fs = require('node:fs');\n"
        "const expectDev = process.argv[2];\n"
        "const expectIno = process.argv[3];\n"
        "const fd = Number(process.argv[4]);\n"
        "let read = '';\n"
        "try {\n"
        "  const st = fs.fstatSync(fd, { bigint: true });\n"
        "  if (st.dev.toString() === expectDev && st.ino.toString() === expectIno) read = 'PIPE';\n"
        "  else if (st.isFIFO() || st.isSocket()) read = 'OPEN';\n"
        "  else read = fs.readFileSync(fd).toString('utf8');\n"
        "} catch (error) { read = 'ERR:' + ((error && error.code) || ''); }\n"
        "process.stdout.write(JSON.stringify({ read }));\n"
    )
    probe = tmp_path / "probe.cjs"
    probe.write_text(
        "const fs = require('node:fs');\n"
        "const crypto = require('node:crypto');\n"
        "const { spawnSync } = require('node:child_process');\n"
        "const fd = globalThis[Symbol.for('looper.dsh.providerKeyFd')];\n"
        "const value = globalThis[Symbol.for('looper.dsh.providerKey')];\n"
        "const pipe = globalThis[Symbol.for('looper.dsh.providerKeyPipe')];\n"
        "function sawPipe() {\n"
        "  if (!pipe) return false;\n"
        "  for (let n = 0; n < 256; n++) {\n"
        "    try {\n"
        "      const st = fs.fstatSync(n, { bigint: true });\n"
        "      if (st.dev.toString() === pipe.dev && st.ino.toString() === pipe.ino) return true;\n"
        "    } catch { /* closed or not a descriptor */ }\n"
        "  }\n"
        "  return false;\n"
        "}\n"
        "let code = '';\n"
        "let same = false;\n"
        "try {\n"
        "  const st = fs.fstatSync(fd, { bigint: true });\n"
        "  same = !!pipe && st.dev.toString() === pipe.dev && st.ino.toString() === pipe.ino;\n"
        "} catch (error) { code = (error && error.code) || ''; }\n"
        "const entrySawPipe = sawPipe();\n"
        "const childEnv = { ...process.env };\n"
        "delete childEnv.NODE_OPTIONS;\n"
        "delete childEnv.LOOPER_DSH_KEY_FD;\n"
        "const result = spawnSync(process.execPath, [process.env.LOOPER_DSH_GRANDCHILD, pipe && pipe.dev || '', pipe && pipe.ino || '', String(fd)], {\n"
        "  encoding: 'utf8', env: childEnv, stdio: ['ignore', 'pipe', 'pipe'], timeout: 15000,\n"
        "});\n"
        "const names = ['DEEPSEEK_API_KEY', 'LOOPER_DSH_KEY_FD', 'LOOPER_DSH_KEY_HANDOFF', 'LOOPER_DSH_KEY_FILE'];\n"
        "fs.writeFileSync(process.env.LOOPER_DSH_PROBE_RESULT, JSON.stringify({\n"
        "  hash: typeof value === 'string' ? crypto.createHash('sha256').update(value).digest('hex') : '',\n"
        "  hasPipe: !!pipe && typeof pipe.dev === 'string' && pipe.dev !== '' && typeof pipe.ino === 'string' && pipe.ino !== '',\n"
        "  closed: code === 'EBADF' || (!!pipe && !same),\n"
        "  entrySawPipe,\n"
        "  leakedName: names.some(name => Object.prototype.hasOwnProperty.call(process.env, name)),\n"
        "  grandchild: result.stdout || '',\n"
        "  grandchildError: result.error ? String(result.error.code || result.error.message || '') : '',\n"
        "}));\n"
    )

    async def launch_once() -> tuple[int, str]:
        process = await proc_tree.spawn(
            node, "--require", str(probe), "-e", "process.exit(0)",
            env=env, cwd=tmp_path, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(process.communicate(), 20)
        return process.returncode, (out + err).decode("utf-8", "replace")

    code, output = asyncio.run(launch_once())
    assert code == 0, output
    report = json.loads(marker.read_text(encoding="utf-8"))
    assert report["hash"] == hashlib.sha256(key.encode()).hexdigest()
    assert report["hasPipe"] is True
    assert report["closed"] is True
    assert report["entrySawPipe"] is False
    assert report["leakedName"] is False
    assert report["grandchildError"] == ""
    grandchild_report = json.loads(report["grandchild"])
    assert grandchild_report["read"] != "PIPE"
    assert key not in grandchild_report["read"]
    assert grandchild_report["read"].startswith("ERR:") or grandchild_report["read"] == "OPEN"
    assert key not in marker.read_text(encoding="utf-8") and key not in output
    assert list(tmp_path.rglob("provider-key")) == []
    assert dsh_key_handoff._keys == {}


def _strings(value) -> list[str]:
    """Every string in a JSON-like value, including strings nested inside a stored preview."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for entry in value for item in _strings(entry)]
    if isinstance(value, dict):
        return [item for entry in value.values() for item in _strings(entry)]
    return []


def _forms(key: str) -> list[str]:
    raw = key.encode()
    standard = base64.b64encode(raw).decode("ascii")
    url = base64.urlsafe_b64encode(raw).decode("ascii")
    forms = [key, standard, standard.rstrip("="), url, url.rstrip("="), quote(key, safe=""),
             quote(key, safe="-_.!~*'()"), json.dumps(key)[1:-1]]
    echoed = []
    for form in forms:
        echoed.extend((form, f"Bearer {form}", f"bearer {form}", f"Authorization: Bearer {form}",
                       f"x-api-key: {form}", f"x-api-key:{form}"))
    return echoed


def test_cli_first_upstream_error_scrubs_every_echoed_form_before_it_is_returned(tmp_path):
    """The first CLI error, including encoded forms and other fields, is clean in the events the recorder stores."""
    key = 'DUMMY-DSH-KEY-a+b/c="'
    launch = _with_key(_tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR), key)
    forms = _forms(key)
    standard = base64.b64encode(key.encode()).decode("ascii")
    event = {"type": "error", "message": f"auth failed {key}", "detail": standard,
             "authorization": f"Bearer {key}", "url": quote(key, safe=""),
             "escaped": json.dumps(key)[1:-1]}
    reason = {"kind": "error", "error": {"message": key, "code": "AUTH", "status": 401,
                                          "providerRetryAfterMs": 0, "leak": quote(key, safe="-_.!~*'()")}}
    rows = [event, {"type": "status", "phase": "turn_end", "reason": reason}]

    async def read() -> list[dict]:
        reader = asyncio.StreamReader()
        reader.feed_data(("".join(json.dumps(row) + "\n" for row in rows)).encode())
        reader.feed_eof()

        async def wait() -> int:
            return 1

        process = SimpleNamespace(stdout=reader, wait=wait)
        return [item async for item in launch.runtime.parse_process(process, model=launch.model, launch=launch)]

    events = asyncio.run(read())
    blob = "\n".join(_strings(events))
    assert "[redacted]" in blob
    for form in forms:
        assert form not in blob, form
    worker = _with_key(_run_launch(tmp_path), key)
    assert not worker.no_tools

    async def unchanged() -> list[dict]:
        reader = asyncio.StreamReader()
        reader.feed_data((json.dumps(event) + "\n").encode())
        reader.feed_eof()

        async def wait() -> int:
            return 0

        process = SimpleNamespace(stdout=reader, wait=wait)
        return [item async for item in worker.runtime.parse_process(process, model=worker.model, launch=worker)]

    preserved = "\n".join(_strings(asyncio.run(unchanged())))
    assert key in preserved and standard in preserved


def _secret_forms(key: str) -> list[str]:
    """The forms the DSH scrubber registers, including encodings an error can echo."""
    if not key:
        return []
    raw = key.encode()
    standard = base64.b64encode(raw).decode("ascii")
    url = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    forms = {key, standard, standard.rstrip("="), url, json.dumps(key)[1:-1]}
    forms.add(url + ("=" * ((4 - len(url) % 4) % 4)))
    uri = quote(key, safe="-_.!~*'()")
    forms.add(uri)
    forms.add("".join(f"%{ord(char):02X}" if char in "!'()*" else char for char in uri))
    echoed = set()
    for form in forms:
        if not form or (form != key and len(form) < 8):
            continue
        echoed.add(form)
        for wrapped in (f"Bearer {form}", f"bearer {form}", f"Authorization: Bearer {form}",
                        f"x-api-key: {form}", f"x-api-key:{form}"):
            if len(wrapped) >= 8:
                echoed.add(wrapped)
    return sorted(echoed, key=len, reverse=True)


def _echoed_upstream(key: str) -> str:
    """A local 401 body that repeats the key in each encoding the scrubber handles."""
    raw = key.encode()
    standard = base64.b64encode(raw).decode("ascii")
    url = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    parts = [key, standard, standard.rstrip("="), url, url + ("=" * ((4 - len(url) % 4) % 4)),
             quote(key, safe="-_.!~*'()"), json.dumps(key)[1:-1]]
    unique = []
    for part in parts:
        if part and part not in unique:
            unique.append(part)
    return "rejected " + " ".join(unique)


def _read_session_log(path: Path) -> str:
    """The JSONL text a session-recorder file stores, including a zstd generation."""
    data = path.read_bytes()
    if path.name.endswith(".zstd") or data.startswith(b"\x28\xb5\x2f\xfd"):
        done = subprocess.run(
            ["node", "-e",
             "const {zstdDecompressSync}=require('node:zlib');"
             "process.stdout.write(zstdDecompressSync(require('node:fs').readFileSync(0)))"],
            input=data, capture_output=True, timeout=20, check=False,
        )
        if done.returncode != 0:
            raise AssertionError("session recorder JSONL could not be decoded")
        data = done.stdout
    return data.decode("utf-8")


def _assert_no_key_forms(text: str, forms: list[str], where: str) -> None:
    for form in forms:
        if form in text:
            raise AssertionError(f"{where} stored a raw key form")


@pytest.mark.installed
def test_first_upstream_error_is_scrubbed_before_it_is_stored(tmp_path):
    """A local 401 is scrubbed in the installed session log and in the host update, separately.

    (a) Every JSONL file the session recorder writes under the state root contains the redaction
    marker and none of the key's raw or encoded forms. (b) The settled ``session/update`` does too.
    The marker in only one of those places is not enough.
    """
    from dsh_installed_stand_in import MessagesServer, Reply
    from dsh_runner_support import guard_env, raw_runner, require_dsh
    from looper.agents.runtimes.runner import dsh_command
    from test_dsh_runner_turns import Client, params_for, run

    key = "DUMMY-DSH-KEY-" + secrets.token_hex(8) + "a+b/c="
    forms = _secret_forms(key)
    echoed = _echoed_upstream(key)

    async def exercise():
        _, installed = require_dsh()
        with MessagesServer([Reply(status=401, error_message=echoed)]) as server:
            async with raw_runner(
                tmp_path, installed, env=guard_env(tmp_path, server.port)
            ) as (_, send, receive):
                client = Client(send, receive)
                await client.start()
                params = params_for(tmp_path, server, api_key=key)
                sid = (await client.call("session/new", params))["session_id"]
                await client.prompt(sid)
                await client.settled(sid)
                # Flush runs before the settled frame, so the recorder's files are durable here.
                roots = sorted(path for path in tmp_path.glob("dsh-runner-*") if path.is_dir())
                if len(roots) != 1:
                    raise AssertionError("the runner left no single state directory")
                state = dsh_command.state_root(roots[0])
                logs = sorted(path for path in state.rglob("*")
                              if path.is_file() and path.name.startswith("session") and ".jsonl" in path.name)
                if not logs:
                    raise AssertionError("the session recorder wrote no JSONL file under the state root")
                for path in logs:
                    text = _read_session_log(path)
                    if "[redacted]" not in text:
                        raise AssertionError("session recorder JSONL is missing the redaction marker")
                    _assert_no_key_forms(text, forms, "session recorder JSONL")
                updates = [frame for frame in client.frames if frame.get("method") == "session/update"]
                settled_frames = [frame for frame in updates if frame.get("params", {}).get("kind") == "settled"]
                if len(settled_frames) != 1:
                    raise AssertionError("host session/update settlement was not one settled frame")
                if settled_frames[0]["params"].get("error", {}).get("kind") != "PROVIDER_AUTH":
                    raise AssertionError("host session/update was not the upstream authentication failure")
                host = json.dumps(settled_frames[0], ensure_ascii=False)
                if "[redacted]" not in host:
                    raise AssertionError("host session/update is missing the redaction marker")
                for frame in updates:
                    _assert_no_key_forms(json.dumps(frame, ensure_ascii=False), forms, "host session/update")

    run(exercise())


def test_tool_less_bootstrap_takes_the_key_before_it_loads_packages(tmp_path):
    """A missing handoff fails before the executable is opened. A handed key is not left in the environment."""
    key = "DUMMY-DSH-KEY-" + secrets.token_hex(8)
    module = Path(dsh.__file__).with_name("dsh_bootstrap.mjs").resolve().as_uri()
    code = (
        "import assert from 'node:assert/strict';\n"
        f"const {{ createBootstrap, takeProviderKey }} = await import({json.dumps(module)});\n"
        "await assert.rejects(createBootstrap({executable: '/no/such/dsh', text: 'x', noTools: true, mcp: []}),"
        " /handed off/);\n"
        "globalThis[Symbol.for('looper.dsh.providerKey')] = process.argv[1];\n"
        "const env = {DEEPSEEK_API_KEY: 'present', LOOPER_DSH_KEY_FD: '4', LOOPER_DSH_KEY_FILE: 'provider-key'};\n"
        "assert.equal(takeProviderKey(env), process.argv[1]);\n"
        "assert.deepEqual(env, {});\n"
        "assert.equal(globalThis[Symbol.for('looper.dsh.providerKey')], undefined);\n"
    )
    done = subprocess.run(
        ["node", "--input-type=module", "-e", code, key],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert done.returncode == 0, done.stderr
    assert key not in done.stdout and key not in done.stderr


def _node(args: list[str], *, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def test_runner_first_upstream_401_is_scrubbed_in_the_record_and_the_host_update():
    """A stand-in HTTP 401 goes through the runner. The flushed session record and the settled host frame are scrubbed.

    The pinned DSH package writes its own session log; ``test_first_upstream_error_is_scrubbed_before_it_is_stored``
    still checks that log when the package is installed. This test runs without it: the runner flushes the record
    and sends the settlement itself.
    """
    root = Path(__file__).resolve().parents[1]
    done = _node(
        ["node", "--experimental-strip-types", "--test",
         str(root / "runners" / "dsh" / "first-error-http.test.ts")],
        timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_runner_strips_provider_key_names():
    """The session composition and the bash dispatch each apply the name filter, and the first runner error is scrubbed."""
    root = Path(__file__).resolve().parents[1]
    done = _node(
        ["node", "--experimental-strip-types", "--test",
         str(root / "runners" / "dsh" / "key-env.test.ts"),
         str(root / "runners" / "dsh" / "failure.test.ts"),
         str(root / "runners" / "dsh" / "provider-failure.test.ts")],
        timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    # Its own process: an earlier DSH registration must not change what a raw registration scrubs.
    scope = _node(
        ["node", "--experimental-strip-types", "--test",
         str(root / "runners" / "common" / "secret-scope.test.ts")],
    )
    assert scope.returncode == 0, scope.stdout + scope.stderr
    boundary = root / "runners" / "dsh" / "key-env-boundary.ts"
    for mode in ("session", "bash"):
        ran = _node(["node", "--experimental-strip-types", str(boundary), mode], timeout=30)
        assert ran.returncode == 0, mode + "\n" + ran.stdout + ran.stderr


def _blob(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _assert_clean(blob: str, key: str) -> None:
    prefix = key[:64]
    assert prefix not in blob
    assert key not in blob
    assert json.dumps(key)[1:-1] not in blob
    for form in _forms(key):
        if form == key or len(form) >= 8:
            assert form not in blob, form


def test_cli_first_error_is_projected_before_the_recorder_stores_it(tmp_path, agent_db):
    """The recorder stores the projected event, and the returned result is that same projection."""
    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.agents.single_run import run_once

    key = "DUMMY-DSH-KEY-" + ("Abcdefghij" * 8) + 'a+b/c="'
    assert len(key) > 64
    launch = _with_key(_tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR), key)
    cwd = tmp_path / "cwd"
    command = _command(tmp_path, launch, cwd=cwd, runtime=dsh.DshRuntime())
    index = 1
    while index < len(command) and "=" in command[index]:
        index += 1
    payload = tmp_path / "upstream.jsonl"
    rows = [
        {"type": key, key: "nested", "message": f"auth failed {key}",
         "detail": base64.b64encode(key.encode()).decode("ascii"),
         "authorization": f"Bearer {key}", "url": quote(key, safe=""),
         "escaped": json.dumps(key)[1:-1]},
        {"type": "status", "phase": "turn_end", "reason": {
            "kind": "error", key: "cause",
            "error": {"message": key, "code": "AUTH", "status": 401,
                      "leak": quote(key, safe="-_.!~*'()")},
        }},
    ]
    payload.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    executable = Path(command[index])
    executable.write_text("#!/bin/sh\ncat >/dev/null\ncat " + shlex.quote(str(payload)) + "\n")
    executable.chmod(0o755)

    async def exercise():
        recorder = ClaudeRunRecorder(
            agent_id="advisor", task_id=None, command=command, cwd=str(cwd),
            input_text="probe", launch=launch,
        )
        async with recorder:
            async with asyncio.timeout(20):
                return await run_once(
                    recorder, command, cwd=str(cwd), prompt="probe", launch=launch,
                    timeout=15, what="the advisor", label="advisor",
                )

    finished = asyncio.run(exercise())
    stored = [event for call in agent_db.append_events.await_args_list for _seq, event in call.args[1]]
    assert stored, "the recorder stored no event"
    stored_blob = _blob(stored)
    assert "[redacted]" in stored_blob
    _assert_clean(stored_blob, key)
    assert any(event.get("event_type") == "[redacted]" for event in stored if isinstance(event, dict))
    returned = _blob({"result": finished.result, "error": agent_db.finish_record.call_args.kwargs.get("error")})
    _assert_clean(returned, key)
    assert "[redacted]" in returned


def test_runner_fallback_delivers_the_key_only_through_the_descriptor(tmp_path):
    """The default runner's tool-less command is armed by Launch.environment and read from the descriptor."""
    key = "DUMMY-DSH-KEY-" + secrets.token_hex(8)
    probe = "probe-visible-" + secrets.token_hex(4)
    launch = _with_key(_tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR), key)
    runner = dsh_runner.DshRunnerRuntime(None, dsh=None)
    cwd = tmp_path / "cwd"
    command = _command(tmp_path, launch, cwd=cwd, runtime=runner)
    index = 1
    while index < len(command) and "=" in command[index]:
        index += 1
    executable = Path(command[index])
    dump = tmp_path / "child-environ.txt"
    received = tmp_path / "child-key.txt"
    reader = tmp_path / "read_descriptor.py"
    reader.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "dump = Path(os.environ['LOOPER_DSH_ENV_DUMP'])\n"
        "dump.write_text(''.join(f'{name}={value}\\n' for name, value in os.environ.items()), encoding='utf-8')\n"
        "out = Path(os.environ['LOOPER_DSH_KEY_OUT'])\n"
        "fd_text = os.environ.get('LOOPER_DSH_KEY_FD', '')\n"
        "try:\n"
        "    data = os.read(int(fd_text), 4096)\n"
        "except OSError as exc:\n"
        "    data = f'ERR:{exc.errno}'.encode()\n"
        "out.write_bytes(data)\n"
        "import time\n"
        "time.sleep(30)\n"
    )
    # The shell only execs the reader. It does not redirect a descriptor number; dash cannot.
    executable.write_text("#!/bin/sh\nexec \"$LOOPER_DSH_PYTHON\" \"$LOOPER_DSH_READER\"\n")
    executable.chmod(0o755)
    env = {**launch.environment(), _PROBE: probe, "LOOPER_DSH_ENV_DUMP": str(dump),
           "LOOPER_DSH_KEY_OUT": str(received), "LOOPER_DSH_PYTHON": sys.executable,
           "LOOPER_DSH_READER": str(reader)}
    assert dsh_key_handoff.HANDOFF in env
    assert key not in _blob(env)
    assert dsh.KEY_ENV not in env

    async def launch_once():
        process = await proc_tree.spawn(*command, env=env)
        try:
            deadline = time.monotonic() + 3
            recorded = ""
            while time.monotonic() < deadline:
                if dump.is_file() and received.is_file():
                    recorded = dump.read_text(encoding="utf-8", errors="replace")
                    if probe in recorded and received.stat().st_size:
                        break
                await asyncio.sleep(0.05)
            visible = "\n".join(_listed_environment(pid) for pid in _pids(process.pid))
            assert probe in recorded, "the child did not record its environment"
            assert received.read_text(encoding="utf-8") == key
            if key in recorded or key in visible:
                raise AssertionError("provider key was in a no-tools child environment")
            if "DEEPSEEK_API_KEY=" in recorded:
                raise AssertionError("provider key variable was in a no-tools child environment")
            assert "LOOPER_DSH_KEY_HANDOFF=" not in recorded
            assert key not in "\n".join(command)
        finally:
            await proc_tree.end(process, label="dsh descriptor probe")

    asyncio.run(launch_once())
    assert dsh_key_handoff._keys == {}


def test_handoff_descriptor_is_not_inheritable_for_any_other_spawn():
    """A concurrent spawn that does not pass the descriptor cannot read the key."""
    key = "DUMMY-DSH-KEY-inherit"
    env = dsh_key_handoff.arm({}, key)
    child, fd = dsh_key_handoff.take(env)
    assert fd is not None
    try:
        assert os.get_inheritable(fd) is False
        probe = subprocess.run(
            [sys.executable, "-c",
             "import os,sys\n"
             "fd=int(os.environ['FD'])\n"
             "try:\n"
             "    sys.stdout.buffer.write(os.read(fd, 4096))\n"
             "except OSError:\n"
             "    sys.stdout.buffer.write(b'ERR')\n"],
            env={"FD": str(fd), "PATH": os.environ.get("PATH", "")},
            close_fds=False, capture_output=True, timeout=5, check=False,
        )
        assert key.encode() not in probe.stdout
        assert b"ERR" in probe.stdout
    finally:
        os.close(fd)
    assert dsh_key_handoff._keys == {}


def test_handoff_write_rejects_an_oversized_key_without_blocking():
    """An oversized key is refused before a write can block the caller."""
    token = "oversized-handoff"
    dsh_key_handoff._keys[token] = (b"x" * (dsh_key_handoff.MAX_BYTES + 80_000), time.monotonic())

    def _alarm(_signum, _frame):
        raise TimeoutError("handoff write blocked")

    previous = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(2)
    try:
        with pytest.raises(RuntimeError):
            dsh_key_handoff.take({dsh_key_handoff.HANDOFF: token})
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
        dsh_key_handoff._keys.pop(token, None)
    assert token not in dsh_key_handoff._keys
    with pytest.raises(ValueError):
        dsh_key_handoff.arm({}, "y" * (dsh_key_handoff.MAX_BYTES + 1))


def test_handoff_key_lives_only_for_that_launch():
    """Taking one launch drops its key. A second armed launch stays until it is taken. A stale one is forgotten."""
    first = dsh_key_handoff.arm({}, "DUMMY-DSH-KEY-first")
    second = dsh_key_handoff.arm(first, "DUMMY-DSH-KEY-second")
    assert first[dsh_key_handoff.HANDOFF] not in dsh_key_handoff._keys
    stale = dsh_key_handoff.arm({}, "DUMMY-DSH-KEY-stale")
    stale_token = stale[dsh_key_handoff.HANDOFF]
    raw, _armed = dsh_key_handoff._keys[stale_token]
    dsh_key_handoff._keys[stale_token] = (raw, time.monotonic() - 31)
    fresh = dsh_key_handoff.arm({}, "DUMMY-DSH-KEY-fresh")
    assert stale_token not in dsh_key_handoff._keys
    _child, fd = dsh_key_handoff.take(second)
    assert fd is not None
    os.close(fd)
    assert second[dsh_key_handoff.HANDOFF] not in dsh_key_handoff._keys
    assert fresh[dsh_key_handoff.HANDOFF] in dsh_key_handoff._keys
    _child, fd = dsh_key_handoff.take(fresh)
    assert fd is not None
    os.close(fd)
    assert dsh_key_handoff._keys == {}


def test_abandoned_handoff_is_cleared_without_another_launch():
    """A handoff whose launch never happens is dropped by its own timer, not by a later arm or take."""
    armed = dsh_key_handoff.arm({}, "DUMMY-DSH-KEY-abandoned")
    token = armed[dsh_key_handoff.HANDOFF]
    started = time.monotonic()
    assert token in dsh_key_handoff._keys
    time.sleep(1)
    assert token in dsh_key_handoff._keys
    deadline = started + dsh_key_handoff._TTL_SEC + 2
    while token in dsh_key_handoff._keys and time.monotonic() < deadline:
        time.sleep(0.05)
    elapsed = time.monotonic() - started
    assert token not in dsh_key_handoff._keys
    assert dsh_key_handoff._TTL_SEC - 1 <= elapsed <= dsh_key_handoff._TTL_SEC + 2


def _fail(ok: bool, message: str) -> None:
    if not ok:
        raise AssertionError(message)


def _refuse_launches(monkeypatch: pytest.MonkeyPatch, reason: str) -> str:
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
    if reason == "lost":
        proc_tree.fence_spawns()
        return "lost its lock"
    proc_tree.set_lease_uncertain(True)
    return "lock is uncertain"


def _advisor(tmp_path: Path):
    key = "DUMMY-DSH-KEY-" + secrets.token_hex(8)
    return _with_key(_tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR), key)


def _drop_taken(env: dict) -> None:
    try:
        _child, fd = dsh_key_handoff.take(env)
    except RuntimeError:
        return
    if fd is not None:
        os.close(fd)


def test_dsh_key_handoff_left_behind_is_cleared_between_tests(tmp_path, request):
    """A tool-less environment or an armed handoff must not reach the next test.

    This test does not clear the handoff. The autouse fixture's teardown does, and the check runs on that
    teardown boundary. Removing the fixture's autouse leaves the handoff armed and fails the test.
    """
    launch_env = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR).environment()
    direct_env = dsh_key_handoff.arm({}, "DUMMY-DSH-KEY-leftover")
    tokens = (launch_env[dsh_key_handoff.HANDOFF], direct_env[dsh_key_handoff.HANDOFF])
    timers = [dsh_key_handoff._timers[token] for token in tokens]
    _fail(len(dsh_key_handoff._keys) == 2 and len(dsh_key_handoff._timers) == 2, "the handoff was not armed")
    _fail(all(not timer.finished.is_set() for timer in timers), "the handoff timer was already finished")
    request.node._dsh_handoff_leftover = {"envs": (launch_env, direct_env), "timers": timers}


@pytest.mark.parametrize("reason", ["lost", "uncertain"])
def test_refused_spawn_drops_the_provider_key_before_the_timer(tmp_path, monkeypatch, reason):
    """Lost lock and an uncertain lease refuse the launch before take, and the handoff is already gone."""
    launch = _advisor(tmp_path)
    other = dsh_key_handoff.arm({}, "DUMMY-DSH-KEY-other")
    env = launch.environment()
    token = env[dsh_key_handoff.HANDOFF]
    timer = dsh_key_handoff._timers[token]
    match = _refuse_launches(monkeypatch, reason)

    async def refused():
        with pytest.raises(RuntimeError, match=match):
            await proc_tree.spawn(sys.executable, "-c", "pass", env=env)

    asyncio.run(refused())
    _fail(token not in dsh_key_handoff._keys, "the refused launch left its handoff armed")
    _fail(token not in dsh_key_handoff._timers, "the refused launch left its handoff timer")
    _fail(timer.finished.is_set(), "the refused launch did not cancel its handoff timer")
    _fail(len(dsh_key_handoff._keys) == 1, "the refused launch dropped another handoff")
    dsh_key_handoff._expire(token)
    _fail(len(dsh_key_handoff._keys) == 1, "a later timer callback changed another handoff")
    _fail(other[dsh_key_handoff.HANDOFF] in dsh_key_handoff._keys, "the other handoff was not kept")
    _drop_taken(other)
    _fail(not dsh_key_handoff._keys and not dsh_key_handoff._timers, "the handoff table was not empty")
    with pytest.raises(RuntimeError, match="not registered"):
        dsh_key_handoff.take(env)


@pytest.mark.parametrize("reason", ["lost", "uncertain"])
def test_refused_advisor_run_drops_the_provider_key_before_the_timer(tmp_path, monkeypatch, reason):
    """The advisor run registers the handoff and the real refusal drops it before the timer."""
    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.agents.single_run import run_once

    launch = _advisor(tmp_path)
    other = dsh_key_handoff.arm({}, "DUMMY-DSH-KEY-other")
    captured: dict[str, dict] = {}
    real = type(launch).environment

    def capture(self):
        env = real(self)
        captured["env"] = env
        return env

    # Launch is frozen, so the wrapper lives on the class for this test only.
    monkeypatch.setattr(type(launch), "environment", capture)
    match = _refuse_launches(monkeypatch, reason)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    command = [sys.executable, "-c", "pass"]

    async def refused():
        recorder = ClaudeRunRecorder(
            agent_id="advisor", task_id=None, command=command, cwd=str(cwd),
            input_text="probe", launch=launch,
        )
        with pytest.raises(RuntimeError, match=match):
            await run_once(recorder, command, cwd=str(cwd), prompt="probe", launch=launch,
                           timeout=5, what="the advisor", label="advisor")

    asyncio.run(refused())
    env = captured["env"]
    token = env[dsh_key_handoff.HANDOFF]
    _fail(token not in dsh_key_handoff._keys, "the refused advisor run left its handoff armed")
    _fail(len(dsh_key_handoff._keys) == 1, "the refused advisor run dropped another handoff")
    dsh_key_handoff._expire(token)
    _fail(other[dsh_key_handoff.HANDOFF] in dsh_key_handoff._keys, "a later timer callback changed another handoff")
    _drop_taken(other)
    with pytest.raises(RuntimeError, match="not registered"):
        dsh_key_handoff.take(env)


def test_exception_before_take_drops_the_provider_key(tmp_path, monkeypatch):
    """An exception inside the launch, before take consumes the key, drops that handoff."""
    def fail_take(_env):
        raise RuntimeError("before take")

    monkeypatch.setattr(dsh_key_handoff, "take", fail_take)
    launch = _advisor(tmp_path)
    env = launch.environment()
    token = env[dsh_key_handoff.HANDOFF]

    async def refused():
        with pytest.raises(RuntimeError, match="before take"):
            await proc_tree.spawn(sys.executable, "-c", "pass", env=env)

    asyncio.run(refused())
    _fail(token not in dsh_key_handoff._keys, "the failed launch left its handoff armed")
    _fail(token not in dsh_key_handoff._timers, "the failed launch left its handoff timer")
    dsh_key_handoff._expire(token)
    _fail(not dsh_key_handoff._keys, "a later timer callback restored the handoff")


def test_exception_after_registration_drops_the_provider_key(tmp_path, monkeypatch):
    """An exception after the advisor run registers the key, and before spawn takes it, drops that handoff."""
    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.agents.single_run import run_once

    async def fail_spawn(*_args, **_kwargs):
        raise RuntimeError("before the process")

    monkeypatch.setattr(proc_tree, "spawn", fail_spawn)
    launch = _advisor(tmp_path)
    captured: dict[str, dict] = {}
    real = type(launch).environment

    def capture(self):
        env = real(self)
        captured["env"] = env
        return env

    # Launch is frozen, so the wrapper lives on the class for this test only.
    monkeypatch.setattr(type(launch), "environment", capture)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    command = [sys.executable, "-c", "pass"]

    async def refused():
        recorder = ClaudeRunRecorder(
            agent_id="advisor", task_id=None, command=command, cwd=str(cwd),
            input_text="probe", launch=launch,
        )
        with pytest.raises(RuntimeError, match="before the process"):
            await run_once(recorder, command, cwd=str(cwd), prompt="probe", launch=launch,
                           timeout=5, what="the advisor", label="advisor")

    asyncio.run(refused())
    token = captured["env"][dsh_key_handoff.HANDOFF]
    _fail(token not in dsh_key_handoff._keys, "the failed advisor run left its handoff armed")
    dsh_key_handoff._expire(token)
    _fail(not dsh_key_handoff._keys, "a later timer callback restored the handoff")


def test_timer_start_failure_drops_the_provider_key(monkeypatch):
    """A timer that does not start leaves neither the key nor the timer, and the error propagates."""
    import threading

    other = dsh_key_handoff.arm({}, "DUMMY-DSH-KEY-other")

    def fail_start(self):
        raise RuntimeError("timer did not start")

    monkeypatch.setattr(threading.Timer, "start", fail_start)
    with pytest.raises(RuntimeError, match="timer did not start"):
        dsh_key_handoff.arm({}, "DUMMY-DSH-KEY-timer")
    other_token = other[dsh_key_handoff.HANDOFF]
    _fail(set(dsh_key_handoff._keys) == {other_token}, "a timer that did not start left its key registered")
    _fail(set(dsh_key_handoff._timers) == {other_token}, "a timer that did not start left its timer registered")
    _drop_taken(other)


def test_oserror_while_preparing_the_environment_is_a_recorded_start_failure(tmp_path, monkeypatch):
    """An OSError while preparing the launch environment is a recorded StartFailed and leaves no key."""
    import threading

    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.agents.single_run import StartFailed, run_once

    other = dsh_key_handoff.arm({}, "DUMMY-DSH-KEY-other")
    launch = _advisor(tmp_path)

    def fail_start(self):
        raise OSError("environment preparation failed")

    monkeypatch.setattr(threading.Timer, "start", fail_start)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    command = [sys.executable, "-c", "pass"]
    recorder = ClaudeRunRecorder(
        agent_id="advisor", task_id=None, command=command, cwd=str(cwd),
        input_text="probe", launch=launch,
    )

    async def prepare():
        await run_once(recorder, command, cwd=str(cwd), prompt="probe", launch=launch,
                       timeout=5, what="the advisor", label="advisor")

    raised: BaseException | None = None
    try:
        asyncio.run(prepare())
    except BaseException as exc:
        raised = exc
    problems: list[str] = []
    if not isinstance(raised, StartFailed):
        problems.append("an OSError while preparing the environment was not a StartFailed")
    elif "environment preparation failed" not in str(raised):
        problems.append("StartFailed lost the environment preparation error")
    if recorder._finished_status != "failed":
        problems.append("the start failure was not recorded")
    other_token = other[dsh_key_handoff.HANDOFF]
    if set(dsh_key_handoff._keys) != {other_token}:
        problems.append("environment preparation left a key registered")
    if set(dsh_key_handoff._timers) != {other_token}:
        problems.append("environment preparation left a timer registered")
    _fail(not problems, "; ".join(problems))
    _drop_taken(other)
