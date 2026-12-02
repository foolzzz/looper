"""The sdk composition against an installed dsh and a local synthetic Messages endpoint (opt-in, no real model).

Run with LOOPER_TEST_INSTALLED_DSH=1. Pins what a real ``dsh --profile sdk`` does with the composition: the plugin
ids that stay enabled, the tools the model is shown, a shell call through the Looper-shipped plugin, the path
boundary, and that the process sends the host no request.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest

from looper.agents.runtimes import dsh_sdk_composition as sdk
from tests.dsh_installed_stand_in import MessagesServer, enabled_ids, tool

pytestmark = [pytest.mark.installed, pytest.mark.skipif(os.environ.get("LOOPER_TEST_INSTALLED_DSH") != "1",
                                reason="Installed dsh verification requires LOOPER_TEST_INSTALLED_DSH=1")]
KEY = "synthetic-offline-key"
# The plugin ids the Worker composition leaves enabled in DSH 0.2.2-rc.5: the sdk entry, the model adapter, the
# fixed file tools and the services they need, and the two Looper-shipped plugins. A new id after a DSH upgrade or
# a change to the disabled set turns this red: review the new plugin before changing the pin.
PINNED_ENABLED = frozenset({
    "agent", "agent-default-model", "agent-loop", "approval", "attachment-local", "command-compact",
    "command-feedback", "commands", "compaction-basic", "deepseek-llm-api-extensions", "fs-sandbox", "image-offload",
    "llm", "llm-deepseek", "looper-dsh-bash", "looper-dsh-guard", "permission", "repeat-tool-reminder", "sandbox",
    "sandbox-policy", "sdk-app-startup", "sdk-jsonrpc-server", "session", "session-checkpoint-policy",
    "session-persistence-jsonl", "session-projection", "session-projection-cache", "session-query-sqlite",
    "shell-env", "spill-local", "storage", "storage-domain", "storage-json", "subprocess", "system-prompt",
    "time-context", "timeout-policy", "timer", "token-meter", "tool-executor-native", "tool-fs", "tool-fs-search",
    "tool-result-pruner", "tools", "user-questions", "working-directory",
})


@pytest.fixture
def installation():
    executable, node = shutil.which("dsh"), shutil.which("node")
    if not executable or not node:
        pytest.skip(f"GAP: installed dsh {sdk.SUPPORTED_VERSION} and Node are required; no replacement/download")
    version = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=15)
    if version.returncode != 0 or version.stdout.strip().removeprefix("dsh ") != sdk.SUPPORTED_VERSION:
        pytest.skip(f"GAP: exact dsh {sdk.SUPPORTED_VERSION} unavailable; no substitution")
    return executable, node


def _compose(tmp_path, installation, url):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return sdk.compose(root=tmp_path / "process", role="worker", route="deepseek-official", model="deepseek-flash",
                       base_url=url, workspace=workspace, binding={"DEEPSEEK_API_KEY": KEY},
                       inherited={"PATH": os.pathsep.join((str(Path(installation[1]).parent), os.defpath)),
                                  "LANG": "en_US.UTF-8", "NO_COLOR": "1", "PLAIN_VISIBLE": "yes"})


class Process:
    """Newline-delimited JSON-RPC to one dsh child, answering every request from the child as the host must."""

    def __init__(self, composition, installation, cwd):
        self.stderr = open(composition.layout.root / "stderr.log", "wb")
        self.process = subprocess.Popen(composition.argv(installation[0]), stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=self.stderr, env=composition.env, cwd=cwd,
                                        start_new_session=True)
        self.frames: list[dict] = []
        self.refused: list[str] = []
        self.bad: list[str] = []
        self._pending: dict[int, queue.Queue] = {}
        self._notes: queue.Queue = queue.Queue()
        self._ids = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for raw in self.process.stdout:
            try:
                frame = json.loads(raw)
            except ValueError:
                self.bad.append(raw.decode("utf-8", "replace"))
                continue
            self.frames.append(frame)
            answer = sdk.refuse_reverse_request(frame, self.refused.append)
            if answer is not None:
                self.process.stdin.write((json.dumps(answer) + "\n").encode())
                self.process.stdin.flush()
            elif "id" in frame and "method" not in frame and frame["id"] in self._pending:
                self._pending[frame["id"]].put(frame)
            elif "method" in frame:
                self._notes.put(frame)

    def call(self, method, params):
        self._ids += 1
        box: queue.Queue = queue.Queue()
        self._pending[self._ids] = box
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": self._ids, "method": method,
                                              "params": params}) + "\n").encode())
        self.process.stdin.flush()
        return box.get(timeout=60)

    def idle(self, timeout=60):
        end = time.monotonic() + timeout
        events = []
        while time.monotonic() < end:
            try:
                note = self._notes.get(timeout=0.2)
            except queue.Empty:
                continue
            events.append(note)
            if note.get("method") == "session.status" and note["params"].get("status") == "idle":
                return events
        raise AssertionError("session did not become idle")

    def close(self):
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        self.process.wait(10)
        self.stderr.close()


def _run(tmp_path, installation, replies):
    with MessagesServer(replies) as server:
        composition = _compose(tmp_path, installation, server.url)
        child = Process(composition, installation, str(tmp_path / "workspace"))
        try:
            started = child.call("initialize", {"cwd": str(tmp_path / "workspace"), "provider": "deepseek-official",
                                                "model": "deepseek-flash"})
            assert "result" in started, started
            assert "result" in child.call("session/prompt", {"sessionId": "s1", "contentBlocks": [
                {"type": "text", "text": "go"}]})
            child.idle()
        finally:
            child.close()
        return composition, server.requests, child


def _tool_results(requests):
    """The text of every tool result the model was shown in the last request."""
    messages = requests[-1]["body"]["messages"]
    found = []
    for message in messages:
        for block in message["content"] if isinstance(message["content"], list) else []:
            if block.get("type") == "tool_result":
                content = block["content"]
                found.append(content if isinstance(content, str) else "".join(
                    part.get("text", "") for part in content))
    return found


def test_the_enabled_plugin_ids_and_the_model_visible_tools_are_pinned(tmp_path, installation):
    composition, requests, child = _run(tmp_path, installation, [["done"]])
    dump = subprocess.run([*composition.argv(installation[0]), "--dump-config"], env=composition.env,
                          cwd=tmp_path / "workspace", capture_output=True, text=True, timeout=30)
    assert dump.returncode == 0, dump.stderr
    entries = _parse_dump(installation, dump.stdout, tmp_path)
    ids = enabled_ids(entries)
    assert ids == PINNED_ENABLED, (sorted(ids - PINNED_ENABLED), sorted(PINNED_ENABLED - ids))
    assert not [name for name in ids if name.startswith(sdk.REVERSE_CHANNEL_PREFIX)]
    assert not ids & set(sdk.DISABLED)
    assert len(requests) == 1
    names = sorted(item["name"] for item in requests[0]["body"]["tools"])
    assert names == sorted(sdk.WORKER_TOOLS)
    assert not child.refused and not child.bad
    assert not [f for f in child.frames if "method" in f and "id" in f], "the process sent the host a request"


def _parse_dump(installation, text, tmp_path):
    done = subprocess.run([installation[1], "--input-type=module", "-", installation[0], text], input='''
import {createRequire} from 'node:module';
import {realpathSync} from 'node:fs';
const require = createRequire(realpathSync(process.argv[2]));
console.log(JSON.stringify(require('yaml').parse(process.argv[3])));
''', cwd=tmp_path, capture_output=True, text=True, timeout=15, env={"PATH": os.defpath})
    return json.loads(done.stdout) if done.returncode == 0 else pytest.fail(done.stderr)


def test_a_shell_call_runs_in_the_task_directory_without_the_provider_key(tmp_path, installation):
    command = "pwd; echo marker-$PLAIN_VISIBLE; env | grep -c DEEPSEEK_API_KEY; echo hi > made.txt"
    _, requests, child = _run(tmp_path, installation, [
        [tool("bash", {"description": "probe", "command": command})], ["done"]])
    assert len(requests) == 2
    [result] = _tool_results(requests)
    assert str((tmp_path / "workspace").resolve()) in result
    assert "marker-yes" in result and "exit code 0" in result
    assert "\n0\n" in result, "the provider key must not reach the model's shell"
    assert (tmp_path / "workspace" / "made.txt").read_text() == "hi\n"
    assert not child.refused


def test_a_shell_call_that_runs_past_its_deadline_is_stopped(tmp_path, installation):
    started = time.monotonic()
    _, requests, _ = _run(tmp_path, installation, [
        [tool("bash", {"description": "slow", "command": "sleep 30", "timeoutMs": 500})], ["done"]])
    [result] = _tool_results(requests)
    assert "timed out after 0.5 s" in result
    assert time.monotonic() - started < 25


def test_file_tools_and_the_shell_stay_inside_the_task_directory(tmp_path, installation):
    secret = tmp_path / "outside.txt"
    secret.write_text("outside-secret")
    _, requests, _ = _run(tmp_path, installation, [
        [tool("read", {"file_path": str(secret)}), tool("bash", {"description": "x", "command": "echo hi",
                                                                  "workdir": str(tmp_path)})], ["done"]])
    results = _tool_results(requests)
    assert len(results) == 2 and all("LOOPER_PATH" in r for r in results)
    assert not any("outside-secret" in r for r in results)


def test_a_tool_the_role_does_not_have_is_refused_when_called(tmp_path, installation):
    _, requests, _ = _run(tmp_path, installation, [[tool("schedule_create", {}), tool("todo_write", {}),
                                                     tool("read_image", {})], ["done"]])
    assert all("schedule_create" not in json.dumps(r["body"].get("tools", [])) for r in requests)
    results = _tool_results(requests)
    assert len(results) == 3 and all("LOOPER_TOOL" in r for r in results), results
