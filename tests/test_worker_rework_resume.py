"""Tests for Worker rework warm session continuation and automatic cold-launch fallback."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
from looper.agents.runtimes import RuntimeUnsupported
from looper.agents.runtimes.acp import AcpRuntime
from looper.agents.runtimes.agy import AgyRuntime
from looper.agents.runtimes.claude_code import ClaudeCodeRuntime
from looper.agents.runtimes.codex import CodexRuntime
from looper.agents.tiers import worker
from looper.db import step_attempts
from tests.runtime_model_helpers import builtin_launch


# --- Unit tests for resolve_rework_resume_session ---


def _attempt(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "attempt": 1,
        "session_id": "sess-prev-1",
        "workspace_dir": "/tmp/ws-alpha",
        "runtime_type": "claude-code",
        "profile_id": "prof-worker",
        "status": "completed",
        "error": None,
        "metadata": {},
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("runtime_cls,runtime_type", [
    (ClaudeCodeRuntime, "claude-code"),
    (CodexRuntime, "codex"),
    (AgyRuntime, "agy"),
])
def test_resolve_rework_resume_session_matches_supported_runtimes(runtime_cls, runtime_type) -> None:
    rt = runtime_cls()
    prev = _attempt(runtime_type=runtime_type, workspace_dir="/tmp/ws-alpha/")
    found = worker.resolve_rework_resume_session(
        [prev],
        runtime_type=runtime_type,
        profile_id="prof-worker",
        workspace_dir="/tmp/ws-alpha",
        resume_args_fn=rt.resume_args,
    )
    assert found == "sess-prev-1"


def test_resolve_rework_resume_session_reads_nested_llm_record_metadata() -> None:
    rt = ClaudeCodeRuntime()
    prev = {
        "attempt": 1,
        "session_id": "sess-from-db",
        "profile_id": "prof-db",
        "status": "completed",
        "error": None,
        "metadata": {
            "cwd": "/tmp/ws-db",
            "profile": {"id": "prof-db", "runtime": {"id": "rt-1", "type": "claude-code"}},
        },
    }
    assert worker.resolve_rework_resume_session(
        [prev],
        runtime_type="claude-code",
        profile_id="prof-db",
        workspace_dir="/tmp/ws-db",
        resume_args_fn=rt.resume_args,
    ) == "sess-from-db"


def test_resolve_rework_resume_session_picks_immediately_preceding_attempt() -> None:
    rt = ClaudeCodeRuntime()
    attempts = [
        _attempt(attempt=1, session_id="sess-1"),
        _attempt(attempt=2, session_id="sess-2"),
    ]
    assert worker.resolve_rework_resume_session(
        attempts,
        runtime_type="claude-code",
        profile_id="prof-worker",
        workspace_dir="/tmp/ws-alpha",
        resume_args_fn=rt.resume_args,
    ) == "sess-2"

    # If the immediately preceding attempt switched profiles, do NOT skip back to attempt 1.
    attempts_switched = [
        _attempt(attempt=1, session_id="sess-1", profile_id="prof-worker"),
        _attempt(attempt=2, session_id="sess-2", profile_id="prof-other"),
    ]
    assert worker.resolve_rework_resume_session(
        attempts_switched,
        runtime_type="claude-code",
        profile_id="prof-worker",
        workspace_dir="/tmp/ws-alpha",
        resume_args_fn=rt.resume_args,
    ) is None


@pytest.mark.parametrize("reason,mutated", [
    ("different_workspace", _attempt(workspace_dir="/tmp/ws-beta")),
    ("different_runtime", _attempt(runtime_type="codex")),
    ("different_profile", _attempt(profile_id="prof-other")),
    ("empty_session_id", _attempt(session_id="   ")),
    ("missing_session_id", _attempt(session_id=None)),
    ("account_rotated_flag", _attempt(account_rotated=True)),
    ("account_rotated_metadata", _attempt(metadata={"account_rotated": True})),
    ("pool_failover_metadata", _attempt(metadata={"provider_pool_failover": True})),
    ("session_corrupt_flag", _attempt(session_corrupt=True)),
    ("session_corrupt_metadata", _attempt(metadata={"session_corrupt": True})),
    ("login_failure_cause", _attempt(failure_cause="login")),
    ("rate_limit_failure_cause", _attempt(metadata={"failure": {"cause": "rate_limit"}})),
    ("resume_error_text", _attempt(error="Error: session not found for id sess-prev-1")),
])
def test_resolve_rework_resume_session_rejects_ineligible_attempts(reason: str, mutated: dict[str, Any]) -> None:
    rt = ClaudeCodeRuntime()
    assert worker.resolve_rework_resume_session(
        [mutated],
        runtime_type="claude-code",
        profile_id="prof-worker",
        workspace_dir="/tmp/ws-alpha",
        resume_args_fn=rt.resume_args,
    ) is None, f"expected None for {reason}"


def test_resolve_rework_resume_session_rejects_unsupported_resume_fn() -> None:
    acp = AcpRuntime()
    assert worker.resolve_rework_resume_session(
        [_attempt(runtime_type="acp")],
        runtime_type="acp",
        profile_id="prof-worker",
        workspace_dir="/tmp/ws-alpha",
        resume_args_fn=acp.resume_args,
    ) is None

    assert worker.resolve_rework_resume_session(
        [_attempt()],
        runtime_type="claude-code",
        profile_id="prof-worker",
        workspace_dir="/tmp/ws-alpha",
        resume_args_fn=lambda _sid: [],
    ) is None

    def broken(_sid: str) -> list[str]:
        raise RuntimeUnsupported("no resume")

    assert worker.resolve_rework_resume_session(
        [_attempt()],
        runtime_type="claude-code",
        profile_id="prof-worker",
        workspace_dir="/tmp/ws-alpha",
        resume_args_fn=broken,
    ) is None


def test_apply_resume_args_handles_codex_and_flag_runtimes() -> None:
    assert worker._apply_resume_args(
        ["claude", "--print", "--model", "m"], ["--resume", "s1"], runtime_type="claude-code"
    ) == ["claude", "--print", "--model", "m", "--resume", "s1"]

    assert worker._apply_resume_args(
        ["codex", "exec", "--ephemeral", "-"], ["resume", "t1"], runtime_type="codex"
    ) == ["codex", "exec", "resume", "t1", "-"]


# --- End-to-end WorkerPool rework resume & automatic cold fallback tests ---


def _write_fake_claude(path: Path, calls_log: Path, mode: str) -> Path:
    script = f"""#!{sys.executable}
import json, sys
from pathlib import Path

args = sys.argv[1:]
line = sys.stdin.readline()
prompt = ""
if line:
    try:
        msg = json.loads(line)
        prompt = msg.get("message", {{}}).get("content", "")
    except Exception:
        prompt = line

record = {{"args": args, "prompt": prompt}}
with Path({str(calls_log)!r}).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(record) + "\\n")

resumed = "--resume" in args
mode = {mode!r}

if resumed and mode == "fail_zero_progress":
    sys.stderr.write("fatal startup failure\\n")
    sys.stderr.flush()
    sys.exit(1)

if resumed and mode == "session_not_found":
    print(json.dumps({{
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "num_turns": 0,
        "result": "No conversation found with session ID sess-prev",
    }}), flush=True)
    sys.exit(1)

print(json.dumps({{"type": "system", "subtype": "init", "session_id": "sess-new"}}), flush=True)
print(json.dumps({{
    "type": "assistant",
    "message": {{"content": [{{"type": "text", "text": "Addressing feedback"}}]}},
}}), flush=True)
print(json.dumps({{
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "session_id": "sess-new",
    "result": json.dumps({{"status": "completed", "summary": "rework done", "changed_files": {{}}}}),
}}), flush=True)
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _rework_envelope(work_dir: Path, *, attempt: int = 2, feedback: list[str] | None = None) -> MessageEnvelope:
    return MessageEnvelope.create(
        source=planner_address("t-rework"),
        target=worker_address("w-rework"),
        message_type=MessageType.WORK_ITEM,
        payload={
            "task_id": "step-1",
            "parent_task_id": "t-rework",
            "plan_id": "plan-1",
            "instruction": "Implement feature X",
            "attempt": attempt,
            "attempt_id": 20,
            "feedback": feedback if feedback is not None else ["Fix edge case in parser"],
            "context": {"work_dir": str(work_dir)},
        },
    )


def test_worker_rework_resumes_previous_session_and_records_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    calls_log = tmp_path / "calls.jsonl"
    fake_bin = _write_fake_claude(tmp_path / "fake-claude", calls_log, mode="succeed")
    launch = builtin_launch()

    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=launch.settings))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(30, 0, "work")))
    monkeypatch.setattr(
        step_attempts,
        "previous_worker_attempts",
        AsyncMock(return_value=[{
            "attempt_id": 19,
            "attempt": 1,
            "profile_id": launch.profile.id,
            "session_id": "sess-prev",
            "status": "completed",
            "error": None,
            "metadata": {
                "cwd": str(work),
                "profile": {"id": launch.profile.id, "runtime": {"type": launch.runtime.type}},
            },
        }]),
    )

    annotations: list[dict[str, Any]] = []
    orig_annotate = worker.ClaudeRunRecorder.annotate

    async def capture_annotate(self, metadata: dict[str, Any]) -> None:
        annotations.append(dict(metadata))
        await orig_annotate(self, metadata)

    monkeypatch.setattr(worker.ClaudeRunRecorder, "annotate", capture_annotate)

    async def scenario() -> dict[str, Any]:
        pool = worker.WorkerPool(config=worker.WorkerConfig(claude_bin=str(fake_bin)), runtime_root=tmp_path / "rt")
        return await pool._execute(_rework_envelope(work, attempt=2))

    result = asyncio.run(scenario())
    assert result["status"] == "completed"
    calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 1
    assert "--resume" in calls[0]["args"]
    idx = calls[0]["args"].index("--resume")
    assert calls[0]["args"][idx + 1] == "sess-prev"
    assert "[Looper rework resume — attempt 2]" in calls[0]["prompt"]
    assert "Fix edge case in parser" in calls[0]["prompt"]
    assert any(meta.get("rework_resume") == "resumed" for meta in annotations)


@pytest.mark.parametrize("failure_mode", ["fail_zero_progress", "session_not_found"])
def test_worker_rework_resume_falls_back_to_fresh_cold_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any, failure_mode: str
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    calls_log = tmp_path / "calls.jsonl"
    fake_bin = _write_fake_claude(tmp_path / "fake-claude", calls_log, mode=failure_mode)
    launch = builtin_launch()

    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=launch.settings))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(30, 0, "work")))
    monkeypatch.setattr(
        step_attempts,
        "previous_worker_attempts",
        AsyncMock(return_value=[{
            "attempt_id": 19,
            "attempt": 1,
            "profile_id": launch.profile.id,
            "session_id": "sess-prev",
            "status": "completed",
            "error": None,
            "metadata": {
                "cwd": str(work),
                "profile": {"id": launch.profile.id, "runtime": {"type": launch.runtime.type}},
            },
        }]),
    )

    annotations: list[dict[str, Any]] = []
    orig_annotate = worker.ClaudeRunRecorder.annotate

    async def capture_annotate(self, metadata: dict[str, Any]) -> None:
        annotations.append(dict(metadata))
        await orig_annotate(self, metadata)

    monkeypatch.setattr(worker.ClaudeRunRecorder, "annotate", capture_annotate)

    async def scenario() -> dict[str, Any]:
        pool = worker.WorkerPool(config=worker.WorkerConfig(claude_bin=str(fake_bin)), runtime_root=tmp_path / "rt")
        return await pool._execute(_rework_envelope(work, attempt=2))

    result = asyncio.run(scenario())
    assert result["status"] == "completed"
    calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 2

    # First launch attempted warm resume with --resume and delta preface.
    assert "--resume" in calls[0]["args"]
    assert "[Looper rework resume — attempt 2]" in calls[0]["prompt"]

    # Second launch fell back cleanly to a fresh cold launch without --resume or delta preface.
    assert "--resume" not in calls[1]["args"]
    assert "[Looper rework resume" not in calls[1]["prompt"]
    assert "Start your step" in calls[1]["prompt"]

    rework_modes = [meta["rework_resume"] for meta in annotations if "rework_resume" in meta]
    assert rework_modes == ["resumed", "fallback_fresh"]


def test_worker_first_attempt_does_not_query_rework_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    calls_log = tmp_path / "calls.jsonl"
    fake_bin = _write_fake_claude(tmp_path / "fake-claude", calls_log, mode="succeed")
    launch = builtin_launch()
    lookup = AsyncMock(return_value=[])

    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=launch.settings))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(30, 0, "work")))
    monkeypatch.setattr(step_attempts, "previous_worker_attempts", lookup)

    async def scenario() -> dict[str, Any]:
        pool = worker.WorkerPool(config=worker.WorkerConfig(claude_bin=str(fake_bin)), runtime_root=tmp_path / "rt")
        return await pool._execute(_rework_envelope(work, attempt=1))

    result = asyncio.run(scenario())
    assert result["status"] == "completed"
    lookup.assert_not_awaited()
    calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 1
    assert "--resume" not in calls[0]["args"]
