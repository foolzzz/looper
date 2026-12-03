"""Starting and ending an agent writes, reads and removes its record file; none of that may run on the event loop.

A slow filesystem held the loop for over a second per record write while other processes started. Each test
wraps the real record functions, notes the thread each call runs on, and checks that the loop thread made none
while the same calls did happen (so the wrapper is proven to see them).
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from looper.agents import proc_tree


class _Calls:
    """The thread of every record file touch ``proc_tree`` makes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.loop_thread: int | None = None
        self.on_loop: list[str] = []
        self.seen: set[str] = set()
        for name in ("_write_record", "_drop_record"):
            monkeypatch.setattr(proc_tree, name, self._wrap(name, getattr(proc_tree, name)))

    def _wrap(self, name: str, real: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            self.seen.add(name)
            if threading.get_ident() == self.loop_thread:
                self.on_loop.append(name)
            return real(*args, **kwargs)

        return call


@pytest.fixture
def runtime_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(proc_tree, "_records", None)
    monkeypatch.setattr(proc_tree, "_server", None)
    monkeypatch.setattr(proc_tree, "_recorded", {})
    monkeypatch.setattr(proc_tree, "_ending", set())
    monkeypatch.setattr(proc_tree, "_spawning", set())
    monkeypatch.setattr(proc_tree, "_owned", set())
    return tmp_path / "runtime"


def test_spawn_records_the_agent_off_the_loop(runtime_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _Calls(monkeypatch)

    async def run() -> None:
        calls.loop_thread = threading.get_ident()
        await proc_tree.sweep(runtime_root)
        process = await proc_tree.spawn("/bin/sleep", "30")
        try:
            record = runtime_root / proc_tree.RECORDS_DIR / f"{process.pid}.json"
            # The record is on disk when spawn returns: a server that dies now can still find the agent.
            assert json.loads(record.read_text())["pid"] == process.pid
            assert process.pid in proc_tree._recorded
        finally:
            process.kill()
            await process.wait()
            await asyncio.gather(*proc_tree._forgetting)

    asyncio.run(asyncio.wait_for(run(), 20))
    assert "_write_record" in calls.seen
    assert calls.on_loop == []


def test_a_reaped_agent_drops_its_record_off_the_loop(runtime_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _Calls(monkeypatch)

    async def run() -> Path:
        calls.loop_thread = threading.get_ident()
        await proc_tree.sweep(runtime_root)
        # A process that exits at once can be gone before its start time is read, and is then never recorded.
        process = await proc_tree.spawn("/bin/sleep", "30")
        record = runtime_root / proc_tree.RECORDS_DIR / f"{process.pid}.json"
        assert record.exists()
        process.kill()
        await process.wait()
        await asyncio.gather(*proc_tree._forgetting)
        assert process.pid not in proc_tree._recorded
        return record

    record = asyncio.run(asyncio.wait_for(run(), 20))
    assert not record.exists()
    assert "_drop_record" in calls.seen
    assert calls.on_loop == []


def test_ending_an_agent_records_its_tree_and_drops_its_record_off_the_loop(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _Calls(monkeypatch)
    writes: list[str] = []

    async def run() -> Path:
        calls.loop_thread = threading.get_ident()
        await proc_tree.sweep(runtime_root)
        process = await proc_tree.spawn("/bin/sleep", "30")
        record = runtime_root / proc_tree.RECORDS_DIR / f"{process.pid}.json"
        real_write = proc_tree._write_record

        def note(*args: Any, **kwargs: Any) -> Path:
            writes.append("tree" if kwargs.get("tree") is not None else "plain")
            return real_write(*args, **kwargs)

        monkeypatch.setattr(proc_tree, "_write_record", note)
        tree = await proc_tree.begin_end(process)
        saved = json.loads(record.read_text())
        assert process.pid in {entry["pid"] for entry in saved["tree"]}
        await proc_tree.end(process, label="test agent", known=tree)
        await asyncio.gather(*proc_tree._forgetting)
        return record

    record = asyncio.run(asyncio.wait_for(run(), 30))
    assert "tree" in writes
    assert not record.exists()
    assert "_drop_record" in calls.seen
    assert calls.on_loop == []


def test_a_record_that_names_another_agent_is_left_alone(tmp_path: Path) -> None:
    record = tmp_path / f"{os.getpid()}.json"
    record.write_text(json.dumps({"pid": os.getpid(), "started": "later agent"}) + "\n")
    proc_tree._drop_record(record, "earlier agent")
    assert record.exists()
    proc_tree._drop_record(record, "later agent")
    assert not record.exists()
    proc_tree._drop_record(record, "later agent")  # already gone: nothing to do


def test_cancelling_a_spawn_during_the_record_write_leaves_no_record(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    writing, release = threading.Event(), threading.Event()
    real_write = proc_tree._write_record

    def slow_write(*args: Any, **kwargs: Any) -> Path:
        writing.set()
        release.wait(10)
        return real_write(*args, **kwargs)

    async def run() -> tuple[asyncio.subprocess.Process | None, Path]:
        await proc_tree.sweep(runtime_root)
        monkeypatch.setattr(proc_tree, "_write_record", slow_write)
        spawned: list[asyncio.subprocess.Process] = []
        create = asyncio.create_subprocess_exec

        async def remember(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await create(*args, **kwargs)
            spawned.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", remember)
        spawning = asyncio.create_task(proc_tree.spawn("/bin/sleep", "30"))
        try:
            while not writing.is_set():
                await asyncio.sleep(0.01)
            spawning.cancel()
            await asyncio.sleep(0.05)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await spawning
        finally:
            release.set()
            for process in spawned:
                if process.returncode is None:
                    process.kill()
                await process.wait()
            await asyncio.gather(*proc_tree._forgetting)
        return spawned[0], runtime_root / proc_tree.RECORDS_DIR

    process, directory = asyncio.run(asyncio.wait_for(run(), 30))
    assert process is not None and process.returncode is not None
    assert list(directory.glob("*.json")) == []
