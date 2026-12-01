"""Keeper state reads on the server loop must run on another thread.

The static check looks only at the listed functions. It does not follow
helpers, so ``KeeperRecord.read`` is not named ``read_json`` there; the thread
checks cover those calls. ``asyncio.to_thread(read_json, path)`` is not a
direct call. ``KeptRun._take_exit`` is listed because ``_closed`` and ``end``
reach the state file only through it. The status orphan scan already runs off
the loop, and the drain snapshot does not read the keeper state file; those
paths are not listed.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import signal
import textwrap
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import keeper, kept_dirs, proc_tree
from looper.agents.agent_settings import AgentType
from looper.agents.keeper.client import KeeperGone
from looper.agents.kept_run import (
    AdoptFailure,
    AdoptOutcome,
    AttachError,
    KeeperSettings,
    KeptRun,
    KeptRunState,
    RunHold,
)
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.runtimes.channel import RunStartError
from looper.agents.subagents import SpawnService
from looper.agents.tiers.worker import WorkerConfig, WorkerPool
from tests.runtime_model_helpers import builtin_launch

_FORBIDDEN = frozenset({"read_json"})
_Reads = dict[str, Any]


def _install_thread_read(monkeypatch: pytest.MonkeyPatch) -> _Reads:
    calls: _Reads = {"n": 0, "idents": [], "loop_id": None}
    original = keeper.read_json

    def probed(path: object) -> dict | None:
        calls["n"] += 1
        calls["idents"].append(threading.get_ident())
        return original(path)

    monkeypatch.setattr(keeper, "read_json", probed)
    monkeypatch.setattr(kept_dirs, "read_json", probed)
    return calls


def _assert_off_loop(body: Callable[[], Any], calls: _Reads, minimum: int) -> None:
    async def wrapped() -> None:
        calls["loop_id"] = threading.get_ident()
        await body()

    asyncio.run(wrapped())
    assert calls["n"] >= minimum
    assert calls["idents"], "keeper state was not read"
    assert all(ident != calls["loop_id"] for ident in calls["idents"])


def _install_during_read(monkeypatch: pytest.MonkeyPatch, loop: asyncio.AbstractEventLoop,
                         action: Callable[[], None]) -> _Reads:
    """The first patched read runs ``action`` on the loop and waits until it returns."""
    original = keeper.read_json
    seen: _Reads = {"idents": [], "during": False, "armed": False}

    def read(path: object) -> dict | None:
        seen["idents"].append(threading.get_ident())
        if not seen["armed"]:
            seen["armed"] = True
            done = threading.Event()

            def act() -> None:
                try:
                    action()
                finally:
                    # Set this before returning. A cancel wakes the task after this callback,
                    # and the worker may still be blocked in wait when the test asserts.
                    seen["during"] = True
                    done.set()

            loop.call_soon_threadsafe(act)
            if not done.wait(2):
                raise AssertionError("the loop did not run during the keeper state read")
        return original(path)

    monkeypatch.setattr(keeper, "read_json", read)
    monkeypatch.setattr(kept_dirs, "read_json", read)
    return seen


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
    calls = _install_thread_read(monkeypatch)

    async def holds(_names: object, pool: object = None) -> dict[str, object]:
        return {}

    monkeypatch.setattr(kept_dirs, "live", lambda records: {name: False for name in records})
    monkeypatch.setattr(kept_dirs.plans, "run_holds", holds)
    monkeypatch.setattr(kept_dirs, "end_keeper", AsyncMock())
    monkeypatch.setattr(kept_dirs.os, "kill", lambda *_args, **_kwargs: None)

    async def body() -> None:
        await kept_dirs.scan_at_start(tmp_path, epoch=1)

    _assert_off_loop(body, calls, 4)


def test_attach_keeps_keeper_file_reads_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_thread_read(monkeypatch)

    async def body() -> None:
        with pytest.raises(AttachError):
            await KeptRun.attach(
                tmp_path / "missing", runtime=None, launch=None, epoch=0,
                on_stale=lambda _reason: None, label="attach",
            )

    _assert_off_loop(body, calls, 3)


def test_launch_keeps_keeper_state_read_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_thread_read(monkeypatch)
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

    _assert_off_loop(body, calls, 1)


def test_orphan_cleanup_keeps_keeper_state_read_off_the_loop(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_thread_read(monkeypatch)
    run = tmp_path / ".local" / "runs" / "orphan"
    run.mkdir(parents=True)
    handle = _run(run)
    keeper.write_json(run / keeper.STATE, {"child_pid": 424242, "child_started": "not-live"})

    async def ended(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(proc_tree, "end_orphan", ended)

    async def body() -> None:
        await handle._end_orphan()

    _assert_off_loop(body, calls, 2)


def test_signal_keeper_keeps_owner_read_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_thread_read(monkeypatch)
    run = tmp_path / "run"
    run.mkdir()
    killed: list[tuple[int, int]] = []

    async def running(_pid: int, _started: str) -> bool:
        return True

    monkeypatch.setattr(kept_dirs, "_running", running)
    monkeypatch.setattr(kept_dirs.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    async def body() -> None:
        await kept_dirs._signal_keeper(_record(), signal.SIGTERM, run)

    _assert_off_loop(body, calls, 1)
    assert killed == [(424242, signal.SIGTERM)]


def test_end_child_keeps_owner_read_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_thread_read(monkeypatch)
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

    _assert_off_loop(body, calls, 1)


def test_end_candidate_keeps_keeper_record_read_off_the_loop(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_thread_read(monkeypatch)
    pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
    run = tmp_path / ".local" / "runs" / "candidate"
    run.mkdir(parents=True)
    candidate = kept_dirs.Candidate(run, run.name, RunHold("task", "step", AgentType.WORKER), 1, None)
    monkeypatch.setattr(proc_tree, "spawns_fenced", lambda: False)

    async def body() -> None:
        with pytest.raises(OSError, match="cannot identify the candidate keeper"):
            await pool._end_candidate(candidate, "not_adopted")

    _assert_off_loop(body, calls, 1)


def test_discard_adoption_keeps_keeper_record_reads_off_the_loop(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_thread_read(monkeypatch)
    pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
    pool._keeper = KeeperSettings(epoch=1)
    run = tmp_path / ".local" / "runs" / "discard"
    run.mkdir(parents=True)
    keeper.write_json(run / keeper.STATE, _starting_state())
    monkeypatch.setattr(proc_tree, "spawns_fenced", lambda: False)
    monkeypatch.setattr(kept_dirs, "end_keeper", AsyncMock())

    async def body() -> None:
        assert await pool._discard_adoption(run, None, None, AdoptFailure.FILES) is True

    _assert_off_loop(body, calls, 2)


def test_adopt_dir_keeps_manifest_read_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_thread_read(monkeypatch)
    pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
    pool._keeper = KeeperSettings(epoch=1)
    run = tmp_path / ".local" / "runs" / "adopt-me"
    monkeypatch.setattr(proc_tree, "spawns_fenced", lambda: False)
    monkeypatch.setattr(kept_dirs, "end_keeper", AsyncMock())

    async def body() -> None:
        result = await pool.adopt_dir(run, expect=RunHold("task", "step", AgentType.WORKER))
        assert result.outcome is AdoptOutcome.FAILED
        assert result.failure is AdoptFailure.FILES

    _assert_off_loop(body, calls, 2)


def test_resume_kept_keeps_manifest_read_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_thread_read(monkeypatch)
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

    _assert_off_loop(body, calls, 1)


def _exited_run(tmp_path: Path) -> KeptRun:
    run = tmp_path / ".local" / "runs" / "closed"
    run.mkdir(parents=True)
    (run / keeper.STDOUT).write_bytes(b"")
    keeper.write_json(run / keeper.STATE, {"state": "exited", "exit_code": 0, "signal": None})
    handle = _run(run)
    handle.state = KeptRunState.ATTACHED
    return handle


def test_closed_reads_the_recorded_exit_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handle = _exited_run(tmp_path)
    calls = _install_thread_read(monkeypatch)

    async def body() -> None:
        await handle._closed()
        assert handle.state is not KeptRunState.LOST
        assert handle._process.returncode == 0

    _assert_off_loop(body, calls, 1)


def test_a_fence_during_the_recorded_exit_read_does_not_settle_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handle = _exited_run(tmp_path)

    async def body() -> None:
        loop = asyncio.get_running_loop()
        seen = _install_during_read(monkeypatch, loop, handle.fence)
        await handle._closed()
        assert seen["during"] is True
        assert handle.state is KeptRunState.FENCED
        assert handle._process.returncode is None
        assert all(ident != threading.get_ident() for ident in seen["idents"])

    asyncio.run(body())


def test_a_cancel_during_the_recorded_exit_read_leaves_the_run_unchanged(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    handle = _exited_run(tmp_path)
    holder: dict[str, asyncio.Task[None]] = {}

    async def body() -> None:
        loop = asyncio.get_running_loop()
        seen = _install_during_read(monkeypatch, loop, lambda: holder["task"].cancel())
        holder["task"] = asyncio.create_task(handle._closed())
        with pytest.raises(asyncio.CancelledError):
            await holder["task"]
        assert seen["during"] is True
        assert handle.state is KeptRunState.ATTACHED
        assert handle._process.returncode is None

    asyncio.run(body())


def test_a_fence_during_the_owner_read_sends_no_signal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = tmp_path / "run"
    run.mkdir()
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)

    async def running(_pid: int, _started: str) -> bool:
        return True

    monkeypatch.setattr(kept_dirs, "_running", running)
    monkeypatch.setattr(kept_dirs.os, "kill", lambda pid, sig: killed.append((pid, sig)))

    async def body() -> None:
        loop = asyncio.get_running_loop()
        seen = _install_during_read(monkeypatch, loop, proc_tree.fence_spawns)
        with pytest.raises(OSError, match="fenced"):
            await kept_dirs._signal_keeper(_record(), signal.SIGTERM, run)
        assert seen["during"] is True
        assert all(ident != threading.get_ident() for ident in seen["idents"])

    asyncio.run(body())
    assert killed == []


def test_a_fence_during_the_owner_read_does_not_end_the_child(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = tmp_path / "run"
    run.mkdir()
    ended: list[int] = []
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)

    async def running(_pid: int, _started: str) -> bool:
        return True

    async def end_orphan(pid: int, _started: str, *, label: str) -> None:
        ended.append(pid)

    monkeypatch.setattr(kept_dirs, "_running", running)
    monkeypatch.setattr(proc_tree, "end_orphan", end_orphan)

    async def body() -> None:
        loop = asyncio.get_running_loop()
        seen = _install_during_read(monkeypatch, loop, proc_tree.fence_spawns)
        with pytest.raises(OSError, match="fenced"):
            await kept_dirs._end_child(_record(child_pid=424243, child_started="child", state="running"), run)
        assert seen["during"] is True

    asyncio.run(body())
    assert ended == []


@pytest.mark.parametrize("kind", ["run", "control"])
def test_orphan_cleanup_stops_when_fenced_during_the_state_read(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    run = tmp_path / ".local" / "runs" / "orphan"
    run.mkdir(parents=True)
    keeper.write_json(run / keeper.STATE, {"child_pid": 424243, "child_started": "child"})
    handle = _run(run)
    handle.state = KeptRunState.LOST
    ended: list[str] = []
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)

    async def end_orphan(_pid: int, _started: str, *, label: str) -> None:
        ended.append(handle.state.value)

    monkeypatch.setattr(proc_tree, "end_orphan", end_orphan)

    def fence() -> None:
        if kind == "run":
            handle.fence()
        else:
            proc_tree.fence_spawns()

    async def body() -> None:
        loop = asyncio.get_running_loop()
        seen = _install_during_read(monkeypatch, loop, fence)
        await handle._end_orphan()
        assert seen["during"] is True
        assert all(ident != threading.get_ident() for ident in seen["idents"])

    asyncio.run(body())
    assert ended == []
    if kind == "run":
        assert handle.state is KeptRunState.FENCED


def test_a_cancel_during_the_launch_failure_read_still_releases_the_directory(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = tmp_path / ".local" / "runs" / "launch"
    handle = _run(run)
    holder: dict[str, asyncio.Task[None]] = {}

    class _Process:
        returncode = None

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = 0

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    async def spawn(*_args: object, **_kwargs: object) -> _Process:
        return _Process()

    async def connect(*_args: object, **_kwargs: object) -> None:
        return None

    async def initialize(**_kwargs: object) -> None:
        raise KeeperGone("spawn failed")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(handle._client, "connect", connect)
    monkeypatch.setattr(handle._client, "initialize", initialize)

    async def body() -> None:
        loop = asyncio.get_running_loop()
        seen = _install_during_read(monkeypatch, loop, lambda: holder["task"].cancel())
        holder["task"] = asyncio.create_task(handle.launch())
        with pytest.raises(asyncio.CancelledError):
            await holder["task"]
        assert seen["during"] is True
        assert not run.exists()

    asyncio.run(body())


def test_async_keeper_callers_do_not_call_read_json_directly() -> None:
    found = {
        "kept_dirs.scan_at_start": _direct_calls(kept_dirs.scan_at_start),
        "kept_dirs._signal_keeper": _direct_calls(kept_dirs._signal_keeper),
        "kept_dirs._end_child": _direct_calls(kept_dirs._end_child),
        "kept_dirs.end_keeper": _direct_calls(kept_dirs.end_keeper),
        "KeptRun.attach": _direct_calls(KeptRun.attach),
        "KeptRun.launch": _direct_calls(KeptRun.launch),
        "KeptRun._end_orphan": _direct_calls(KeptRun._end_orphan),
        "KeptRun._take_exit": _direct_calls(KeptRun._take_exit),
        "KeptRun._closed": _direct_calls(KeptRun._closed),
        "KeptRun.end": _direct_calls(KeptRun.end),
        "WorkerPool._end_candidate": _direct_calls(WorkerPool._end_candidate),
        "WorkerPool.adopt_dir": _direct_calls(WorkerPool.adopt_dir),
        "WorkerPool._discard_adoption": _direct_calls(WorkerPool._discard_adoption),
        "SpawnService._resume_kept": _direct_calls(SpawnService._resume_kept),
    }
    assert {name: calls for name, calls in found.items() if calls} == {}
