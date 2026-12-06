"""Provider keys stay out of DSH child environments, and the first upstream error is scrubbed.

A tool-less role under the default runner still launches the DSH CLI. The key must not be readable from that
child the way another same-user process reads an environment (``ps -E`` on macOS, ``/proc/<pid>/environ`` on
Linux). A provider 401 that echoes the key on the first attempt must not land in runner state or in an event.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest

from looper import child_env
from looper.agents import proc_tree
from looper.agents.agent_settings import Access, AgentType
from looper.agents.runtimes import dsh, dsh_runner
from tests.test_dsh_no_tools import _command, _tool_less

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
    listed = subprocess.run(
        ["ps", "-ax", "-o", "pid=,ppid="],
        capture_output=True,
        text=True,
        timeout=3,
        check=True,
    )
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
    result = subprocess.run(
        ["ps", "-E", "-ww", "-p", str(pid), "-o", "command="],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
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
            if key in "\n".join(command):
                raise AssertionError("provider key was in the no-tools command")
        finally:
            await proc_tree.end(process, label="dsh key env probe")

    asyncio.run(launch_once())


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


def test_provider_key_file_is_read_once_and_removed(tmp_path):
    """The bootstrap helper deletes the file and the path variable, and leaves a CLI environment alone."""
    key = "DUMMY-DSH-KEY-" + secrets.token_hex(8)
    path = tmp_path / "provider-key"
    path.write_text(key, encoding="utf-8")
    path.chmod(0o600)
    module = Path(dsh.__file__).with_name("dsh_bootstrap.mjs").resolve().as_uri()
    code = (
        "import { takeProviderKeyFile } from " + json.dumps(module) + ";\n"
        "const env = { LOOPER_DSH_KEY_FILE: process.argv[1], DEEPSEEK_API_KEY: 'present' };\n"
        "const value = takeProviderKeyFile(env);\n"
        "if (value !== process.argv[2]) process.exit(2);\n"
        "if ('LOOPER_DSH_KEY_FILE' in env || 'DEEPSEEK_API_KEY' in env) process.exit(3);\n"
        "const cli = { DEEPSEEK_API_KEY: 'stay' };\n"
        "if (takeProviderKeyFile(cli) !== undefined || cli.DEEPSEEK_API_KEY !== 'stay') process.exit(4);\n"
    )
    done = subprocess.run(
        ["node", "--input-type=module", "-e", code, str(path), key],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert not path.exists()


def test_runner_strips_provider_key_names():
    """Dropping the TypeScript strip turns this node test red. It does not need an installed dsh."""
    script = Path(__file__).resolve().parents[1] / "runners" / "dsh" / "key-env.test.ts"
    done = subprocess.run(
        ["node", "--experimental-strip-types", "--test", str(script)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
