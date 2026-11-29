"""Keeper state reads on the server loop must not stall that loop.

A callback is armed before the caller runs, so a synchronous block before the
coroutine's first await still shows up as a late loop turn. Slowing ``read_json``
by half a second must leave every gap under 200 ms, and the read must actually
happen.

The static check looks only at the listed async functions. It does not follow
helpers, so ``KeeperRecord.read`` and ``_check_owner`` are not named ``read_json``
there; the stall tests cover those calls. ``asyncio.to_thread(read_json, path)``
is not a direct call. The status orphan scan already runs off the loop, and the
drain snapshot does not read the keeper state file; those paths are not listed.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import signal
import textwrap
import time
from collections.abc import Awaitable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import keeper, kept_dirs, proc_tree
from looper.agents.agent_settings import AgentType
from looper.agents.kept_run import (
    AdoptFailure,
    AdoptOutcome,
    AttachError,
    KeeperSettings,
    KeptRun,
    RunHold,
)
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.runtimes.channel import RunStartError
from looper.agents.subagents import SpawnService
from looper.agents.tiers.worker import WorkerConfig, WorkerPool
from tests.runtime_model_helpers import builtin_launch

_POLL_S = 0.02
_BOUND_S = 0.2
_SLOW_S = 0.5
_FORBIDDEN = frozenset({"read_json"})


async def _loop_stall_s(awaitable: Awaitable[Any]) -> float:
    """Largest gap between loop turns while ``awaitable`` runs."""
    loop = asyncio.get_running_loop()
    gaps: list[float] = []
    last = time.monotonic()
    armed = True
    pending: asyncio.Handle | None = None

    def stamp() -> None:
        nonlocal last, pending
        now = time.monotonic()
        gaps.append(now - last)
        last = now
        if armed:
            pending = loop.call_later(_POLL_S, stamp)

    loop.call_soon(stamp)
    await asyncio.sleep(0)
    try:
        await awaitable
    finally:
        # Sample before yielding. A coroutine that blocks and then returns
        # without awaiting cancels an overdue timer on the next turn, so the
        # timer never records that stall.
        armed = False
        now = time.monotonic()
        gaps.append(now - last)
        if pending is not None:
            pending.cancel()
        await asyncio.sleep(0)
    return max(gaps, default=0.0)


def _install_slow_read(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    calls = {"n": 0}
    original = keeper.read_json

    def slow(path: object) -> dict | None:
        calls["n"] += 1
        time.sleep(_SLOW_S)
        return original(path)

    monkeypatch.setattr(keeper, "read_json", slow)
    monkeypatch.setattr(kept_dirs, "read_json", slow)
    return calls


def _assert_off_loop(gap: float, calls: dict[str, int], minimum: int) -> None:
    assert calls["n"] >= minimum
    assert gap < _BOUND_S, f"loop stalled {gap:.3f}s during a keeper state read"


def _starting_state(**overrides: object) -> dict[str, object]:
    data: dict[str, object] = {
        "format": 1,
        "keeper_pid": 424242,
        "keeper_started": "start",
        "child_pid": None,
        "child_started": None,
        "state": "starting",
        "end_reason": None,
        "controller_epoch": 0,
        "socket": None,
    }
    data.update(overrides)
    return data


def _record(**overrides: object) -> kept_dirs.KeeperRecord:
    values = _starting_state(**overrides)
    return kept_dirs.KeeperRecord(
        int(values["keeper_pid"]),
        str(values["keeper_started"]),
        values["child_pid"] if values["child_pid"] is None else int(values["child_pid"]),
        None if values["child_started"] is None else str(values["child_started"]),
        keeper.KeeperState(str(values["state"])),
        None,
        int(values["controller_epoch"]) if values["controller_epoch"] is not None else None,
        None,
    )


def _direct_calls(func: Any) -> list[str]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func_node = node.func
        if isinstance(func_node, ast.Attribute):
            name = func_node.attr
        elif isinstance(func_node, ast.Name):
            name = func_node.id
        else:
            continue
        if name in _FORBIDDEN:
            found.append(name)
    return found


def _run(run_dir: Path) -> KeptRun:
    return KeptRun(
        CLAUDE_CODE, ["unused"], launch=builtin_launch(), cwd=run_dir, session_dir=None,
        label="keeper state", run_dir=run_dir, runtime_root=run_dir.parents[2], epoch=1,
        on_stale=lambda _reason: None,
    )


def test_startup_adoption_scan_keeps_the_loop_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = tmp_path / ".local" / "runs" / "worker-1"
    run.mkdir(parents=True)
    keeper.write_json(run / keeper.STATE, _starting_state())
    keeper.write_json(run / keeper.MANIFEST, {"manifest_version": 1})
    calls = _install_slow_read(monkeypatch)

    async def holds(_names: object, pool: object = None) -> dict[str, object]:
        return {}

    monkeypatch.setattr(kept_dirs, "live", lambda records: {name: False for name in records})
    monkeypatch.setattr(kept_dirs.plans, "run_holds", holds)
    monkeypatch.setattr(kept_dirs, "end_keeper", AsyncMock())
    monkeypatch.setattr(kept_dirs.os, "kill", lambda *_args, **_kwargs: None)

    async def body() -> None:
        await kept_dirs.scan_at_start(tmp_path, epoch=1)

    _assert_off_loop(asyncio.run(_loop_stall_s(body())), calls, 4)


def test_attach_keeps_keeper_file_reads_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_slow_read(monkeypatch)

    async def body() -> None:
        with pytest.raises(AttachError):
            await KeptRun.attach(
                tmp_path / "missing", runtime=None, launch=None, epoch=0,
                on_stale=lambda _reason: None, label="attach",
            )

    _assert_off_loop(asyncio.run(_loop_stall_s(body())), calls, 3)


def test_launch_keeps_keeper_state_read_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_slow_read(monkeypatch)
    run = tmp_path / ".local" / "runs" / "launch"
    handle = _run(run)

    class _Exited:
        returncode = 1

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            return None

        async def wait(self) -> int:
            return 1

    async def spawn(*_args: object, **_kwargs: object) -> _Exited:
        return _Exited()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def body() -> None:
        with pytest.raises(RunStartError):
            await handle.launch()

    _assert_off_loop(asyncio.run(_loop_stall_s(body())), calls, 1)


def test_orphan_cleanup_keeps_keeper_state_read_off_the_loop(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_slow_read(monkeypatch)
    run = tmp_path / ".local" / "runs" / "orphan"
    run.mkdir(parents=True)
    handle = _run(run)
    keeper.write_json(run / keeper.STATE, {"child_pid": 424242, "child_started": "not-live"})

    async def ended(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(proc_tree, "end_orphan", ended)

    async def body() -> None:
        await handle._end_orphan()

    _assert_off_loop(asyncio.run(_loop_stall_s(body())), calls, 2)


def test_signal_keeper_keeps_owner_read_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_slow_read(monkeypatch)
    run = tmp_path / "run"
    run.mkdir()
    killed: list[tuple[int, int]] = []

    async def running(_pid: int, _started: str) -> bool:
        return True

    monkeypatch.setattr(kept_dirs, "_running", running)
    monkeypatch.setattr(kept_dirs.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    async def body() -> None:
        await kept_dirs._signal_keeper(_record(), signal.SIGTERM, run)

    _assert_off_loop(asyncio.run(_loop_stall_s(body())), calls, 1)
    assert killed == [(424242, signal.SIGTERM)]


def test_end_child_keeps_owner_read_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_slow_read(monkeypatch)
    run = tmp_path / "run"
    run.mkdir()

    async def running(_pid: int, _started: str) -> bool:
        return True

    async def ended(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(kept_dirs, "_running", running)
    monkeypatch.setattr(proc_tree, "end_orphan", ended)

    async def body() -> None:
        await kept_dirs._end_child(
            _record(child_pid=424243, child_started="child", state="running"), run)

    _assert_off_loop(asyncio.run(_loop_stall_s(body())), calls, 1)


def test_end_candidate_keeps_keeper_record_read_off_the_loop(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_slow_read(monkeypatch)
    pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
    run = tmp_path / ".local" / "runs" / "candidate"
    run.mkdir(parents=True)
    candidate = kept_dirs.Candidate(run, run.name, RunHold("task", "step", AgentType.WORKER), 1, None)
    monkeypatch.setattr(proc_tree, "spawns_fenced", lambda: False)

    async def body() -> None:
        with pytest.raises(OSError, match="cannot identify the candidate keeper"):
            await pool._end_candidate(candidate, "not_adopted")

    _assert_off_loop(asyncio.run(_loop_stall_s(body())), calls, 1)


def test_discard_adoption_keeps_keeper_record_reads_off_the_loop(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_slow_read(monkeypatch)
    pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
    pool._keeper = KeeperSettings(epoch=1)
    run = tmp_path / ".local" / "runs" / "discard"
    run.mkdir(parents=True)
    keeper.write_json(run / keeper.STATE, _starting_state())
    monkeypatch.setattr(proc_tree, "spawns_fenced", lambda: False)
    monkeypatch.setattr(kept_dirs, "end_keeper", AsyncMock())

    async def body() -> None:
        assert await pool._discard_adoption(run, None, None, AdoptFailure.FILES) is True

    _assert_off_loop(asyncio.run(_loop_stall_s(body())), calls, 2)


def test_adopt_dir_keeps_manifest_read_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_slow_read(monkeypatch)
    pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
    pool._keeper = KeeperSettings(epoch=1)
    run = tmp_path / ".local" / "runs" / "adopt-me"
    monkeypatch.setattr(proc_tree, "spawns_fenced", lambda: False)
    monkeypatch.setattr(kept_dirs, "end_keeper", AsyncMock())

    async def body() -> None:
        result = await pool.adopt_dir(run, expect=RunHold("task", "step", AgentType.WORKER))
        assert result.outcome is AdoptOutcome.FAILED
        assert result.failure is AdoptFailure.FILES

    _assert_off_loop(asyncio.run(_loop_stall_s(body())), calls, 2)


def test_resume_kept_keeps_manifest_read_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_slow_read(monkeypatch)
    directory = tmp_path / ".local" / "runs" / "explorer"
    directory.mkdir(parents=True)
    service = SpawnService(tmp_path, pool=object(), keeper=KeeperSettings(epoch=1))
    row = {
        "id": 1,
        "child_process": {"kept": True, "run_dir": str(directory)},
        "child_record_id": 3,
        "task_id": "task",
    }

    async def body() -> None:
        assert await service._resume_kept(row) is False

    _assert_off_loop(asyncio.run(_loop_stall_s(body())), calls, 1)


def test_async_keeper_callers_do_not_call_read_json_directly() -> None:
    found = {
        "kept_dirs.scan_at_start": _direct_calls(kept_dirs.scan_at_start),
        "kept_dirs._signal_keeper": _direct_calls(kept_dirs._signal_keeper),
        "kept_dirs._end_child": _direct_calls(kept_dirs._end_child),
        "kept_dirs.end_keeper": _direct_calls(kept_dirs.end_keeper),
        "KeptRun.attach": _direct_calls(KeptRun.attach),
        "KeptRun.launch": _direct_calls(KeptRun.launch),
        "KeptRun._end_orphan": _direct_calls(KeptRun._end_orphan),
        "KeptRun._closed": _direct_calls(KeptRun._closed),
        "KeptRun.end": _direct_calls(KeptRun.end),
        "WorkerPool._end_candidate": _direct_calls(WorkerPool._end_candidate),
        "WorkerPool.adopt_dir": _direct_calls(WorkerPool.adopt_dir),
        "WorkerPool._discard_adoption": _direct_calls(WorkerPool._discard_adoption),
        "SpawnService._resume_kept": _direct_calls(SpawnService._resume_kept),
    }
    assert {name: calls for name, calls in found.items() if calls} == {}
