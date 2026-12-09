"""Bounded pipe drain in ``single_run.run_once``: inherited pipes never drop a received result."""

from __future__ import annotations

import asyncio
import os
import signal
import time
from pathlib import Path
from typing import Any

import pytest

from looper.agents import proc_tree, single_run
from looper.agents.agent_settings import Access, AgentSettings, AgentType, Launch
from looper.agents.profile_registry import builtin_resolved_profile
from tests.fake_claude import fake_claude


class _FakeRecorder:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.pid_getter: Any = None
        self.cap_stop = None
        self.output_text: str | None = None
        self.result_event: dict[str, Any] | None = None
        self.error: str | None = None
        self.failure: Any = None

    def track_pid(self, getter: Any) -> None:
        self.pid_getter = getter

    async def record(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    async def finish(
        self,
        *,
        output_text: str | None,
        result_event: dict[str, Any] | None,
        error: str | None,
        failure: Any = None,
    ) -> None:
        self.output_text = output_text
        self.result_event = result_event
        self.error = error
        self.failure = failure


def _alive(pid: int) -> bool:
    table = proc_tree._snapshot()
    return table is not None and pid in table


def _kill_if_alive(pid: int) -> None:
    if _alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _launch() -> Launch:
    settings = AgentSettings(profile=builtin_resolved_profile(), max_budget_usd=1.0)
    return Launch(settings, role=AgentType.EXPLORER, access=Access.EXPLORE, use_id="explorer")


def _command(executable: str, tmp_path: Path, launch: Launch) -> list[str]:
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("system", encoding="utf-8")
    return launch.runtime.run_command(executable, cwd=tmp_path, prompt_file=prompt_file, launch=launch, max_turns=4)


def test_single_run_preserves_result_when_grandchild_holds_stdout_and_stderr_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(single_run, "PIPE_DRAIN_SEC", 0.3)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.2)
    pid_file = tmp_path / "grandchild.pid"
    script = f"""\
import json, subprocess, sys
sys.stdin.readline()
grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
open({str(pid_file)!r}, 'w').write(str(grandchild.pid))
print(json.dumps({{'type': 'system', 'subtype': 'init', 'session_id': 's1'}}), flush=True)
print(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'answer preserved'}}), flush=True)
"""
    launch = _launch()
    command = _command(fake_claude(tmp_path / "claude-pipe-hold", script), tmp_path, launch)
    recorder = _FakeRecorder()
    started = time.monotonic()
    finished = asyncio.run(
        single_run.run_once(
            recorder, command, cwd=str(tmp_path), prompt="hello", launch=launch,
            timeout=15, what="the test run", label="test-single-run",
        )
    )
    elapsed = time.monotonic() - started
    grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert elapsed < 8
        assert finished.timed_out is False
        assert finished.started is True
        assert finished.result is not None
        assert finished.result["result"] == "answer preserved"
        assert recorder.output_text == "answer preserved"
        assert recorder.error is None
        assert not _alive(grandchild_pid)
    finally:
        _kill_if_alive(grandchild_pid)


def test_single_run_preserves_result_when_setsid_grandchild_holds_pipes_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(single_run, "PIPE_DRAIN_SEC", 0.3)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.2)
    pid_file = tmp_path / "setsid.pid"
    script = f"""\
import json, subprocess, sys
sys.stdin.readline()
grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
open({str(pid_file)!r}, 'w').write(str(grandchild.pid))
print(json.dumps({{'type': 'system', 'subtype': 'init', 'session_id': 's2'}}), flush=True)
print(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'setsid preserved'}}), flush=True)
"""
    launch = _launch()
    command = _command(fake_claude(tmp_path / "claude-setsid-hold", script), tmp_path, launch)
    recorder = _FakeRecorder()
    started = time.monotonic()
    finished = asyncio.run(
        single_run.run_once(
            recorder, command, cwd=str(tmp_path), prompt="hello", launch=launch,
            timeout=15, what="the test run", label="test-single-run-setsid",
        )
    )
    elapsed = time.monotonic() - started
    grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert elapsed < 8
        assert finished.timed_out is False
        assert finished.result is not None
        assert finished.result["result"] == "setsid preserved"
        assert recorder.output_text == "setsid preserved"
        assert recorder.error is None
    finally:
        _kill_if_alive(grandchild_pid)


def test_single_run_exits_promptly_when_main_exits_without_result_and_grandchild_holds_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(single_run, "PIPE_DRAIN_SEC", 0.3)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.2)
    pid_file = tmp_path / "crash.pid"
    script = f"""\
import subprocess, sys
sys.stdin.readline()
grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
open({str(pid_file)!r}, 'w').write(str(grandchild.pid))
sys.stderr.write('boom\\n')
sys.stderr.flush()
sys.exit(1)
"""
    launch = _launch()
    command = _command(fake_claude(tmp_path / "claude-crash-hold", script), tmp_path, launch)
    recorder = _FakeRecorder()
    started = time.monotonic()
    finished = asyncio.run(
        single_run.run_once(
            recorder, command, cwd=str(tmp_path), prompt="hello", launch=launch,
            timeout=15, what="the test run", label="test-single-run-crash",
        )
    )
    elapsed = time.monotonic() - started
    grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert elapsed < 8
        assert finished.timed_out is False
        assert finished.result is None
        assert recorder.error is not None and "gave no result" in recorder.error
        assert not _alive(grandchild_pid)
    finally:
        _kill_if_alive(grandchild_pid)


def test_single_run_preserves_result_if_overall_timeout_expires_during_post_exit_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(single_run, "PIPE_DRAIN_SEC", 5.0)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.2)
    pid_file = tmp_path / "late-drain.pid"
    script = f"""\
import json, subprocess, sys
sys.stdin.readline()
grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
open({str(pid_file)!r}, 'w').write(str(grandchild.pid))
print(json.dumps({{'type': 'system', 'subtype': 'init', 'session_id': 's3'}}), flush=True)
print(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'kept on late drain'}}), flush=True)
"""
    launch = _launch()
    command = _command(fake_claude(tmp_path / "claude-late-drain", script), tmp_path, launch)
    recorder = _FakeRecorder()
    started = time.monotonic()
    finished = asyncio.run(
        single_run.run_once(
            recorder, command, cwd=str(tmp_path), prompt="hello", launch=launch,
            timeout=0.8, what="the test run", label="test-single-run-late-drain",
        )
    )
    elapsed = time.monotonic() - started
    grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert elapsed < 6
        assert finished.timed_out is False
        assert finished.result is not None
        assert finished.result["result"] == "kept on late drain"
        assert recorder.output_text == "kept on late drain"
        assert recorder.error is None
        assert not _alive(grandchild_pid)
    finally:
        _kill_if_alive(grandchild_pid)


def test_single_run_times_out_when_main_process_closes_pipes_and_hangs_without_exiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(single_run, "PIPE_DRAIN_SEC", 0.2)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.2)
    script = """\
import json, os, sys, time
sys.stdin.readline()
print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's4'}), flush=True)
print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'main still hung'}), flush=True)
os.close(1)
os.close(2)
time.sleep(60)
"""
    launch = _launch()
    command = _command(fake_claude(tmp_path / "claude-wait-exit", script), tmp_path, launch)
    recorder = _FakeRecorder()
    started = time.monotonic()
    finished = asyncio.run(
        single_run.run_once(
            recorder, command, cwd=str(tmp_path), prompt="hello", launch=launch,
            timeout=0.8, what="the test run", label="test-single-run-wait-exit",
        )
    )
    elapsed = time.monotonic() - started
    assert 0.7 <= elapsed < 6
    assert finished.timed_out is True
    assert finished.result is None
    assert recorder.error is not None and "ran over" in recorder.error
