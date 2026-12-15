"""Tests for proc_tree descendant counting, ProcessStormGuard, and WorkerPool storm termination."""

from __future__ import annotations

import asyncio
import json
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import proc_tree
from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
from looper.agents.tiers import worker
from tests.runtime_model_helpers import builtin_launch


# --- Unit tests for count_descendants & ProcessStormGuard ---


def test_count_descendants_from_synthetic_process_table() -> None:
    # Root pid 100 leads pgid 100 with 2 direct children, 1 grandchild, and 1 reparented group member.
    # Unrelated pid 500 must not be counted.
    table = {
        100: (1, 100),
        101: (100, 100),
        102: (100, 102),
        103: (102, 102),  # grandchild
        104: (1, 100),    # reparented process still in root's process group
        500: (1, 500),    # unrelated
    }
    assert proc_tree.count_descendants(100, table=table) == 4
    assert proc_tree.count_descendants(500, table=table) == 0
    assert proc_tree.count_descendants(999, table=table) == 0
    assert proc_tree.count_descendants(0, table=table) == 0
    assert proc_tree.count_descendants(-1, table=table) == 0


def test_count_descendants_real_child_processes() -> None:
    script = (
        "import subprocess, sys, time\n"
        "kids = [subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']) for _ in range(3)]\n"
        "print('READY', flush=True)\n"
        "time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "READY"
        # Wait briefly for ps table visibility.
        deadline = time.monotonic() + 5.0
        count = 0
        while time.monotonic() < deadline:
            count = proc_tree.count_descendants(proc.pid)
            if count >= 3:
                break
            time.sleep(0.05)
        assert count == 3
    finally:
        async def _kill() -> None:
            class _Adapter:
                pid = proc.pid

                @property
                def returncode(self):
                    return proc.poll()

                def send_signal(self, sig: int) -> None:
                    proc.send_signal(sig)

            await proc_tree._end(_Adapter(), label="test storm real children", known={})

        asyncio.run(_kill())
        proc.wait(timeout=5)


def test_process_storm_guard_boundary_and_validation() -> None:
    assert proc_tree.ProcessStormGuard().max_descendants == 256

    guard_eq = proc_tree.ProcessStormGuard(max_descendants=10, counter=lambda _pid: 10)
    assert guard_eq.check(1234) == (False, 10)

    guard_over = proc_tree.ProcessStormGuard(max_descendants=10, counter=lambda _pid: 11)
    assert guard_over.check(1234) == (True, 11)

    assert guard_over.check(0) == (False, 0)
    assert guard_over.check(-5) == (False, 0)

    with pytest.raises(ValueError):
        proc_tree.ProcessStormGuard(max_descendants=0)
    with pytest.raises(ValueError):
        proc_tree.ProcessStormGuard(max_descendants=-1)
    with pytest.raises(ValueError):
        proc_tree.ProcessStormGuard(max_descendants=True)  # type: ignore[arg-type]


# --- End-to-end WorkerPool storm circuit breaker test ---


def test_worker_terminates_process_storm_via_proc_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    fake_bin = tmp_path / "fake-storm-claude"
    fake_bin.write_text(
        f"""#!{sys.executable}
import json, sys, time
sys.stdin.readline()
print(json.dumps({{"type": "system", "subtype": "init", "session_id": "sess-storm"}}), flush=True)
time.sleep(30)
""",
        encoding="utf-8",
    )
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    launch = builtin_launch()
    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=launch.settings))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(30, 0, "work")))
    # Simulate runaway 300 descendants (> limit 256) without spawning 300 OS processes.
    monkeypatch.setattr(proc_tree, "count_descendants", lambda pid: 300)

    ended_pids: list[int] = []
    orig_end = proc_tree.end

    async def spy_end(process, *, label: str, known=None):
        ended_pids.append(process.pid)
        return await orig_end(process, label=label, known=known)

    monkeypatch.setattr(proc_tree, "end", spy_end)

    annotations: list[dict[str, Any]] = []
    orig_annotate = worker.ClaudeRunRecorder.annotate

    async def capture_annotate(self, metadata: dict[str, Any]) -> None:
        annotations.append(dict(metadata))
        await orig_annotate(self, metadata)

    monkeypatch.setattr(worker.ClaudeRunRecorder, "annotate", capture_annotate)

    envelope = MessageEnvelope.create(
        source=planner_address("t-storm"),
        target=worker_address("w-storm"),
        message_type=MessageType.WORK_ITEM,
        payload={
            "task_id": "step-storm",
            "parent_task_id": "t-storm",
            "plan_id": "plan-storm",
            "instruction": "run build",
            "context": {"work_dir": str(work)},
        },
    )

    async def scenario() -> dict[str, Any]:
        pool = worker.WorkerPool(
            config=worker.WorkerConfig(
                claude_bin=str(fake_bin),
                max_descendants=256,
                storm_check_interval=0.05,
            ),
            runtime_root=tmp_path / "rt",
        )
        return await pool._execute(envelope)

    result = asyncio.run(scenario())
    assert result["status"] == "failed"
    assert result["failure"] == "process_storm"
    assert "process_storm" in result["error"]
    assert result["process_storm"]["descendants"] == 300
    assert result["process_storm"]["limit"] == 256
    assert ended_pids, "expected proc_tree.end to be called to kill the storming tree"
    assert any(
        meta.get("process_storm", {}).get("reason") == "process_storm"
        for meta in annotations
    )
