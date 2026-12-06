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
import secrets
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from looper import child_env
from looper.agents import proc_tree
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
    """The preload reads and closes the inherited descriptor before the next module loads. No key file is created."""
    node = shutil.which("node")
    assert node, "node is required to prove the descriptor is read before the next module"
    key = "DUMMY-DSH-KEY-" + secrets.token_hex(8)
    launch = _with_key(_tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR), key)
    marker = tmp_path / "probe-result.json"
    env = {**launch.environment(), "LOOPER_DSH_PROBE_RESULT": str(marker)}
    assert dsh.KEY_ENV not in env and key not in json.dumps(env)
    probe = tmp_path / "probe.cjs"
    probe.write_text(
        "const fs = require('node:fs');\n"
        "const crypto = require('node:crypto');\n"
        "const fd = globalThis[Symbol.for('looper.dsh.providerKeyFd')];\n"
        "const value = globalThis[Symbol.for('looper.dsh.providerKey')];\n"
        "let code = '';\n"
        "try { fs.readFileSync(fd); } catch (error) { code = error && error.code || ''; }\n"
        "const names = ['DEEPSEEK_API_KEY', 'LOOPER_DSH_KEY_FD', 'LOOPER_DSH_KEY_HANDOFF', 'LOOPER_DSH_KEY_FILE'];\n"
        "fs.writeFileSync(process.env.LOOPER_DSH_PROBE_RESULT, JSON.stringify({\n"
        "  hash: typeof value === 'string' ? crypto.createHash('sha256').update(value).digest('hex') : '',\n"
        "  closed: code === 'EBADF',\n"
        "  leakedName: names.some(name => Object.prototype.hasOwnProperty.call(process.env, name)),\n"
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
    assert report["closed"] is True
    assert report["leakedName"] is False
    assert key not in marker.read_text(encoding="utf-8") and key not in output
    assert list(tmp_path.rglob("provider-key")) == []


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


def _state_bytes(root: Path) -> tuple[list[Path], bytes]:
    files = [path for path in root.rglob("*") if path.is_file()]
    chunks = []
    for path in files:
        data = path.read_bytes()
        if data.startswith(b"\x28\xb5\x2f\xfd") or path.name.endswith(".zstd"):
            zstd = shutil.which("zstd")
            if zstd is None:
                raise AssertionError(
                    "runner state is zstd-compressed and zstd is not on PATH"
                )
            data = subprocess.run(
                [zstd, "-dc"], input=data, capture_output=True, timeout=10, check=True
            ).stdout
        chunks.append(data)
    return files, b"\n".join(chunks)


@pytest.mark.installed
def test_first_upstream_error_is_scrubbed_before_it_is_stored(tmp_path):
    """A 401 on the first attempt echoes the key; runner state and host events must not."""
    from dsh_installed_stand_in import MessagesServer, Reply
    from dsh_runner_support import guard_env, raw_runner, require_dsh
    from test_dsh_runner_turns import Client, params_for, run

    key = "DUMMY-DSH-KEY-" + secrets.token_hex(8)
    echoed = f"rejected {key}"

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
                wire = json.dumps(client.frames)
                if echoed in wire or key in wire:
                    raise AssertionError(
                        "provider key was in an event sent to the host"
                    )
        roots = list(tmp_path.glob("dsh-runner-*"))
        assert roots, "the runner left no state directory"
        files, blob = _state_bytes(roots[0])
        assert files, "the runner state directory was empty"
        if echoed.encode() in blob or key.encode() in blob:
            raise AssertionError("provider key was stored under the runner state root")
        if b"[redacted]" not in blob and b"[redacted]" not in wire.encode():
            raise AssertionError("the upstream error was not stored in scrubbed form")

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


def test_runner_strips_provider_key_names():
    """The session composition and the bash dispatch each apply the name filter, and the first runner error is scrubbed."""
    root = Path(__file__).resolve().parents[1]
    done = subprocess.run(
        ["node", "--experimental-strip-types", "--test",
         str(root / "runners" / "dsh" / "key-env.test.ts"),
         str(root / "runners" / "dsh" / "failure.test.ts")],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
