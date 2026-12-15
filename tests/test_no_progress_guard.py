"""Tests for Worker no-progress loop circuit breaker (NoProgressDetector & WorkerPool)."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import no_progress
from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
from looper.agents.tiers import worker
from tests.runtime_model_helpers import builtin_launch


# --- Unit tests for NoProgressDetector ---


def test_detector_validation_and_defaults() -> None:
    det = no_progress.NoProgressDetector()
    assert det.max_identical_calls == 8
    assert det.max_identical_errors == 10

    for bad in (0, -1, True):
        with pytest.raises(ValueError):
            no_progress.NoProgressDetector(max_identical_calls=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            no_progress.NoProgressDetector(max_identical_errors=bad)  # type: ignore[arg-type]


def test_detector_trips_on_consecutive_identical_tool_calls_with_canonical_json() -> None:
    det = no_progress.NoProgressDetector(max_identical_calls=8, max_identical_errors=10)
    for i in range(7):
        # Alternate key order to verify canonical JSON hashing treats them as identical.
        payload = {"a": 1, "b": "x"} if i % 2 == 0 else {"b": "x", "a": 1}
        assert det.observe_tool_call("Read", payload) is None
        assert det.identical_call_streak == i + 1

    tripped = det.observe_tool_call("Read", {"a": 1, "b": "x"})
    assert tripped is not None
    assert tripped.reason == "identical_tool_calls"
    assert tripped.count == 8
    assert tripped.signature.startswith("Read:")
    assert "Read" in tripped.summary


def test_detector_trips_on_consecutive_identical_errors_across_different_calls() -> None:
    det = no_progress.NoProgressDetector(max_identical_calls=8, max_identical_errors=10)
    for i in range(9):
        # Different command each time so identical_call_streak stays at 1.
        assert det.observe_tool_call("Bash", {"command": f"pytest test_{i}.py"}) is None
        assert det.identical_call_streak == 1
        # Interleave a non-error read-only tool: must NOT reset error streak.
        assert det.observe_tool_call("Read", {"file_path": f"file_{i}.py"}) is None
        assert det.observe_tool_result("Read", False, "file contents") is None
        # Varying whitespace still normalizes to the same error hash.
        err_text = f"  ModuleNotFoundError:   No module named 'missing_dep'\n" if i % 2 == 0 else (
            "ModuleNotFoundError: No module named 'missing_dep'"
        )
        assert det.observe_tool_result("Bash", True, err_text) is None
        assert det.identical_error_streak == i + 1

    tripped = det.observe_tool_result("Bash", True, "ModuleNotFoundError: No module named 'missing_dep'")
    assert tripped is not None
    assert tripped.reason == "identical_tool_errors"
    assert tripped.count == 10
    assert tripped.signature.startswith("error:")
    assert "ModuleNotFoundError" in tripped.summary


@pytest.mark.parametrize("mutation_tool", ["Edit", "Write", "NotebookEdit", "apply_patch"])
def test_successful_file_mutation_resets_all_stall_counters(mutation_tool: str) -> None:
    det = no_progress.NoProgressDetector(max_identical_calls=4, max_identical_errors=4)
    for _ in range(3):
        assert det.observe_tool_call("Bash", {"command": "pytest"}) is None
        assert det.observe_tool_result("Bash", True, "AssertionError: boom") is None
    assert det.identical_call_streak == 3
    assert det.identical_error_streak == 3

    # Failing mutation must NOT reset error streak.
    assert det.observe_tool_call(mutation_tool, {"path": "a.py"}) is None
    assert det.observe_tool_result(mutation_tool, True, "AssertionError: boom") is not None

    # Fresh detector: successful mutation resets both call and error streaks.
    det2 = no_progress.NoProgressDetector(max_identical_calls=4, max_identical_errors=4)
    for _ in range(3):
        assert det2.observe_tool_call("Read", {"path": "a.py"}) is None
        assert det2.observe_tool_result("Bash", True, "AssertionError: boom") is None
    assert det2.observe_tool_result(mutation_tool, False, "applied") is None
    assert det2.identical_call_streak == 0
    assert det2.identical_error_streak == 0
    assert det2.observe_tool_call("Read", {"path": "a.py"}) is None
    assert det2.identical_call_streak == 1
    assert det2.observe_tool_result("Bash", True, "AssertionError: boom") is None
    assert det2.identical_error_streak == 1


def test_non_error_shell_command_that_changes_signature_resets_error_streak_only() -> None:
    det = no_progress.NoProgressDetector(max_identical_calls=4, max_identical_errors=4)
    for i in range(3):
        assert det.observe_tool_call("Bash", {"command": f"pytest -{i}"}) is None
        assert det.observe_tool_result("Bash", True, "ImportError: bad") is None
    assert det.identical_error_streak == 3

    # A new shell command succeeds -> resets error streak.
    assert det.observe_tool_call("Bash", {"command": "python -m pip list"}) is None
    assert det.observe_tool_result("Bash", False, "pytest 8.0") is None
    assert det.identical_error_streak == 0
    assert det.identical_call_streak == 1

    # Repeating that exact same non-error shell command 3 more times (total 4) still trips identical_tool_calls.
    for _ in range(2):
        assert det.observe_tool_call("Bash", {"command": "python -m pip list"}) is None
        assert det.observe_tool_result("Bash", False, "pytest 8.0") is None
    tripped = det.observe_tool_call("Bash", {"command": "python -m pip list"})
    assert tripped is not None
    assert tripped.reason == "identical_tool_calls"
    assert tripped.count == 4


def test_extract_tool_result_text_variants() -> None:
    assert no_progress.extract_tool_result_text(None) == ""
    assert no_progress.extract_tool_result_text("plain error") == "plain error"
    assert no_progress.extract_tool_result_text([{"type": "text", "text": "line 1"}, "line 2"]) == "line 1\nline 2"


# --- End-to-end WorkerPool integration tests ---


def _make_fake_claude(tmp_path: Path, name: str, events: list[dict[str, Any]], *, hang_after: bool = False) -> Path:
    script = tmp_path / name
    events_json = json.dumps(events)
    tail = "time.sleep(30)\n" if hang_after else ""
    script.write_text(
        f"""#!{sys.executable}
import json, sys, time
sys.stdin.readline()
for ev in json.loads({events_json!r}):
    print(json.dumps(ev), flush=True)
{tail}""",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _envelope(work: Path, worker_id: str) -> MessageEnvelope:
    return MessageEnvelope.create(
        source=planner_address("t-noprogress"),
        target=worker_address(worker_id),
        message_type=MessageType.WORK_ITEM,
        payload={
            "task_id": "step-np",
            "parent_task_id": "t-noprogress",
            "plan_id": "plan-np",
            "instruction": "fix failing test",
            "context": {"work_dir": str(work)},
        },
    )


def test_worker_terminates_on_identical_tool_call_loop_without_profile_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    events: list[dict[str, Any]] = [
        {"type": "system", "subtype": "init", "session_id": "sess-loop-calls"},
    ]
    for i in range(10):
        events.append({
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": f"tu-{i}", "name": "Bash", "input": {"command": "pytest -q"}},
                ],
            },
        })
    fake_bin = _make_fake_claude(tmp_path, "fake-loop-calls", events, hang_after=True)

    launch = builtin_launch()
    # Configure a fallback profile to verify no_progress_loop never wastes fallback retries.
    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=launch.settings))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(30, 0, "work")))

    fallback_spy = AsyncMock(return_value=None)
    monkeypatch.setattr(worker.WorkerPool, "_fallback_profile", fallback_spy)

    end_calls = 0
    orig_end = worker.ProcessRun.end

    async def spy_end(self) -> None:
        nonlocal end_calls
        end_calls += 1
        await orig_end(self)

    monkeypatch.setattr(worker.ProcessRun, "end", spy_end)

    annotations: list[dict[str, Any]] = []
    orig_annotate = worker.ClaudeRunRecorder.annotate

    async def capture_annotate(self, metadata: dict[str, Any]) -> None:
        annotations.append(dict(metadata))
        await orig_annotate(self, metadata)

    monkeypatch.setattr(worker.ClaudeRunRecorder, "annotate", capture_annotate)

    async def scenario() -> dict[str, Any]:
        pool = worker.WorkerPool(
            config=worker.WorkerConfig(
                claude_bin=str(fake_bin),
                no_progress_max_identical_calls=8,
                no_progress_max_identical_errors=10,
            ),
            runtime_root=tmp_path / "rt",
        )
        return await pool._execute(_envelope(work, "w-loop-calls"))

    result = asyncio.run(scenario())
    assert result["status"] == "failed"
    assert result["failure"] == "no_progress_loop"
    assert "no_progress_loop" in result["error"]
    assert result["no_progress"]["reason"] == "identical_tool_calls"
    assert result["no_progress"]["count"] == 8
    assert "Bash" in result["no_progress"]["summary"]
    assert end_calls >= 1
    fallback_spy.assert_not_awaited()
    assert any(
        meta.get("no_progress", {}).get("reason") == "identical_tool_calls"
        and meta.get("no_progress", {}).get("count") == 8
        and bool(meta.get("no_progress", {}).get("summary"))
        for meta in annotations
    )


def test_worker_terminates_on_identical_tool_error_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    events: list[dict[str, Any]] = [
        {"type": "system", "subtype": "init", "session_id": "sess-loop-errs"},
    ]
    for i in range(12):
        events.append({
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": f"tu-{i}", "name": "Bash", "input": {"command": f"pytest test_{i}.py"}},
                ],
            },
        })
        events.append({
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": f"tu-{i}",
                        "is_error": True,
                        "content": "PermissionError: [Errno 13] Permission denied: '/restricted'",
                    }
                ],
            },
        })
    fake_bin = _make_fake_claude(tmp_path, "fake-loop-errs", events, hang_after=True)

    launch = builtin_launch()
    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=launch.settings))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(30, 0, "work")))
    fallback_spy = AsyncMock(return_value=None)
    monkeypatch.setattr(worker.WorkerPool, "_fallback_profile", fallback_spy)

    annotations: list[dict[str, Any]] = []
    orig_annotate = worker.ClaudeRunRecorder.annotate

    async def capture_annotate(self, metadata: dict[str, Any]) -> None:
        annotations.append(dict(metadata))
        await orig_annotate(self, metadata)

    monkeypatch.setattr(worker.ClaudeRunRecorder, "annotate", capture_annotate)

    async def scenario() -> dict[str, Any]:
        pool = worker.WorkerPool(
            config=worker.WorkerConfig(
                claude_bin=str(fake_bin),
                no_progress_max_identical_calls=8,
                no_progress_max_identical_errors=10,
            ),
            runtime_root=tmp_path / "rt",
        )
        return await pool._execute(_envelope(work, "w-loop-errs"))

    result = asyncio.run(scenario())
    assert result["status"] == "failed"
    assert result["failure"] == "no_progress_loop"
    assert result["no_progress"]["reason"] == "identical_tool_errors"
    assert result["no_progress"]["count"] == 10
    assert "PermissionError" in result["no_progress"]["summary"]
    fallback_spy.assert_not_awaited()
    assert any(
        meta.get("no_progress", {}).get("reason") == "identical_tool_errors"
        and meta.get("no_progress", {}).get("count") == 10
        for meta in annotations
    )


def test_worker_making_edit_progress_between_errors_completes_normally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "demo.txt").write_text("ok\n", encoding="utf-8")

    events: list[dict[str, Any]] = [
        {"type": "system", "subtype": "init", "session_id": "sess-progress"},
    ]
    # 2 identical errors, then a successful Edit, then 2 identical errors (with limit=3, must NOT trip).
    for cycle in range(2):
        for j in range(2):
            uid = f"bash-{cycle}-{j}"
            events.append({
                "type": "assistant",
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": uid, "name": "Bash", "input": {"command": f"pytest c{cycle}_{j}"}},
                ]},
            })
            events.append({
                "type": "user",
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": uid, "is_error": True, "content": "AssertionError: fail"},
                ]},
            })
        if cycle == 0:
            events.append({
                "type": "assistant",
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "edit-1", "name": "Edit", "input": {"file_path": "demo.txt"}},
                ]},
            })
            events.append({
                "type": "user",
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "edit-1", "is_error": False, "content": "edited"},
                ]},
            })
    events.append({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": json.dumps({"status": "completed", "changed_files": {"demo.txt": "updated"}, "deleted_files": [], "summary": "done"}),
    })
    fake_bin = _make_fake_claude(tmp_path, "fake-progress", events)

    launch = builtin_launch()
    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=launch.settings))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(30, 0, "work")))

    async def scenario() -> dict[str, Any]:
        pool = worker.WorkerPool(
            config=worker.WorkerConfig(
                claude_bin=str(fake_bin),
                no_progress_max_identical_calls=3,
                no_progress_max_identical_errors=3,
            ),
            runtime_root=tmp_path / "rt",
        )
        return await pool._execute(_envelope(work, "w-progress"))

    result = asyncio.run(scenario())
    assert result["status"] == "completed"
    assert result.get("failure") != "no_progress_loop"
