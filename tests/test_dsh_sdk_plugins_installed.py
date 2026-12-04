"""The read-only guard, the deadline and the steer plugin against an installed dsh and a local synthetic Messages
endpoint (opt-in, no real model). Run with LOOPER_TEST_INSTALLED_DSH=1.

Pins what the real process does with each: that a read-only session is shown and may call only the read tools, that a
steer message offered mid-turn reaches the model's next request and shows up in the session events the way Looper
confirms it, and that a message offered with no turn running opens no turn."""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

from looper.agents.runtimes import dsh_sdk_composition as sdk
from looper.agents.runtimes.dsh_sdk import steer
from tests.dsh_installed_stand_in import MessagesServer, tool
from tests.test_dsh_sdk_composition_installed import (
    KEY,
    Process,
    _compose,
    _stderr,
    _tool_results,
    installation,  # noqa: F401  (the fixture)
)
from tests.test_dsh_sdk_plugins_node import Endpoint

pytestmark = [pytest.mark.installed, pytest.mark.skipif(os.environ.get("LOOPER_TEST_INSTALLED_DSH") != "1",
                                reason="Installed dsh verification requires LOOPER_TEST_INSTALLED_DSH=1")]


def _start(composition, installation, tmp_path):
    child = Process(composition, installation, str(tmp_path / "workspace"))
    started = child.call("initialize", {"cwd": str(tmp_path / "workspace"), "provider": "deepseek-official",
                                        "model": "deepseek-flash"})
    assert "result" in started, started
    composition.require_active(stderr=_stderr(composition))
    return child


def test_a_read_only_session_is_shown_the_read_tools_and_every_other_call_is_refused(tmp_path, installation):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "note.txt").write_text("readable-text")
    replies = [[tool("read", {"file_path": str(workspace / "note.txt")}),
                tool("write", {"file_path": str(workspace / "made.txt"), "content": "x"}),
                tool("edit", {"file_path": str(workspace / "note.txt"), "old_string": "readable", "new_string": "X"}),
                tool("bash", {"description": "x", "command": "echo hi > shell.txt"})], ["done"]]
    with MessagesServer(replies) as server:
        composition = _compose(tmp_path, installation, server.url, read_only=True)
        child = _start(composition, installation, tmp_path)
        try:
            child.call("session/prompt", {"sessionId": "s1", "contentBlocks": [{"type": "text", "text": "go"}]})
            child.idle()
        finally:
            child.close()
        shown = sorted(item["name"] for item in server.requests[0]["body"]["tools"])
        results = _tool_results(server.requests)
    assert shown == sorted(sdk.READ_ONLY_TOOLS)
    composition.require_active(stderr=_stderr(composition), tool_names=shown)
    assert len(results) == 4 and "readable-text" in results[0]
    assert all("LOOPER_READ_ONLY" in r for r in results[1:]), results
    assert (workspace / "note.txt").read_text() == "readable-text"
    assert not (workspace / "made.txt").exists() and not (workspace / "shell.txt").exists()


def test_a_read_only_guard_that_is_given_a_writer_fails_closed_in_the_real_process(tmp_path, installation):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with MessagesServer([[tool("read", {"file_path": str(workspace / "x")})], ["done"]]) as server:
        composition = _compose(tmp_path, installation, server.url, read_only=True)
        rows = json.loads(composition.patch_file.read_text())
        guard = next(i for row in rows for i in row.get("insert", []) if i["id"] == "looper-dsh-guard")
        guard["config"]["allow"] = ["read", "bash"]
        composition.patch_file.write_text(json.dumps(rows))
        child = Process(composition, installation, str(workspace))
        try:
            assert "result" in child.call("initialize", {"cwd": str(workspace), "provider": "deepseek-official",
                                                         "model": "deepseek-flash"})
            with pytest.raises(sdk.PluginInactive):
                composition.require_active(stderr=_stderr(composition))
            child.call("session/prompt", {"sessionId": "s1", "contentBlocks": [{"type": "text", "text": "go"}]})
            child.idle()
        finally:
            child.close()
        results = _tool_results(server.requests)
    assert results and all("LOOPER_READ_ONLY" in r for r in results), results


def test_the_deadline_plugin_is_active_and_a_normal_file_call_still_works(tmp_path, installation):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("alpha-text")
    with MessagesServer([[tool("read", {"file_path": str(workspace / "a.txt")}),
                          tool("grep", {"pattern": "alpha", "path": "."})], ["done"]]) as server:
        composition = _compose(tmp_path, installation, server.url)
        child = _start(composition, installation, tmp_path)
        try:
            child.call("session/prompt", {"sessionId": "s1", "contentBlocks": [{"type": "text", "text": "go"}]})
            child.idle()
        finally:
            child.close()
        results = _tool_results(server.requests)
    assert len(results) == 2 and "alpha-text" in results[0] and "a.txt" in results[1], results
    assert "LOOPER_TOOL_TIMEOUT" not in "".join(results) and "inert" not in _stderr(composition).lower()


@pytest.fixture
def endpoint():
    made = Endpoint()
    yield made
    made.close()


def _steer_composition(tmp_path, installation, url, endpoint, box):
    return _compose(tmp_path, installation, url, steer={"url": endpoint.url, "token": box.token})


def test_a_message_offered_mid_turn_reaches_the_next_request_and_shows_up_as_the_looper_confirmation(
        tmp_path, installation, endpoint):
    box = endpoint.service.open("s1")
    replies = [[tool("bash", {"description": "wait", "command": "sleep 3; echo slept"})], ["after the steer"]]
    with MessagesServer(replies) as server:
        composition = _steer_composition(tmp_path, installation, server.url, endpoint, box)
        child = _start(composition, installation, tmp_path)
        try:
            child.call("session/prompt", {"sessionId": "s1", "contentBlocks": [{"type": "text", "text": "go"}]})
            time.sleep(1.2)  # the shell call is running: a turn is in progress
            assert box.offer("steer-1", "STEER-MARKER: say banana")
            events = child.idle(timeout=60)
        finally:
            child.close()
        last = json.dumps(server.requests[-1]["body"]["messages"])
    assert len(server.requests) == 2 and "STEER-MARKER: say banana" in last
    seen = [n["params"]["event"]["data"] for n in events
            if n.get("method") == "session.event" and n["params"]["event"]["type"] == "user/message"]
    marked = [d for d in seen if d.get("id") == "steer-1"]
    assert len(marked) == 1 and marked[0]["source"] == {"kind": steer.SOURCE_KIND}, seen
    assert box.state("steer-1") is steer.State.PULLED  # the plugin applied it; Looper confirms from the event above
    assert [m for m in server.requests[-1]["body"]["messages"]
            if "STEER-MARKER" in json.dumps(m)] and last.count("STEER-MARKER") == 1  # applied exactly once


def test_a_message_offered_with_no_turn_running_opens_no_turn(tmp_path, installation, endpoint):
    box = endpoint.service.open("s1")
    with MessagesServer([["done"], ["must not be asked for"]]) as server:
        composition = _steer_composition(tmp_path, installation, server.url, endpoint, box)
        child = _start(composition, installation, tmp_path)
        try:
            child.call("session/prompt", {"sessionId": "s1", "contentBlocks": [{"type": "text", "text": "go"}]})
            child.idle()
            box.offer("steer-idle", "STEER-IDLE: wake up")
            threading.Event().wait(2.0)
            late = []
            while not child._notes.empty():
                late.append(child._notes.get())
        finally:
            child.close()
    assert len(server.requests) == 1, "steering an idle agent opened a turn of its own"
    assert not [n for n in late if n.get("method") == "session.event"]
    assert box.state("steer-idle") is steer.State.QUEUED
    assert KEY not in json.dumps(late)
