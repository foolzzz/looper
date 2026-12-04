"""What a run does with files before its process starts runs on the file-IO pool, never on the event loop.

A slow filesystem (antivirus and indexer scans) held the loop for 0.2-0.5 s per ``open()`` while an agent run
started. Each test wraps the filesystem primitives of one site (``tests/off_loop_support.py``), checks that the
loop thread made none while the same calls did happen, and that the files are complete before the run's process
or channel is started and are the ones the synchronous code writes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from looper.agents.runtimes import ADAPTERS
from looper.agents.system_prompt import SystemPrompt
from tests.off_loop_support import LoopThreadIO
from tests.run_handle_support import ScriptedRun
from tests.test_worker_run_handles import _events, _item, _pool


def _tree(root: Path) -> dict[str, str]:
    """Every file under ``root`` and the sha256 of its bytes."""
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def test_system_prompt_file_is_written_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = SystemPrompt("You are a worker.\né中文")
    expected_root = tmp_path / "sync"
    expected = prompt.write_file(expected_root)
    root = tmp_path / "async"
    io = LoopThreadIO(monkeypatch, root)

    async def scenario() -> None:
        io.bind_loop()
        path = await prompt.write_file_off_loop(root)
        assert await asyncio.to_thread(path.read_bytes) == prompt.text.encode("utf-8")  # complete when the call returns
        again = await prompt.write_file_off_loop(root)  # reuses the file: a read, no write
        assert again == path
        await asyncio.to_thread(path.write_bytes, b"damaged by hand")
        assert await prompt.write_file_off_loop(root) == path  # replaced
        assert await asyncio.to_thread(path.read_bytes) == prompt.text.encode("utf-8")

    asyncio.run(scenario())
    assert {"os.replace", "Path.mkdir", "Path.open"} <= io.seen
    assert io.on_loop == []
    assert _tree(root) == _tree(expected_root)  # byte-identical to the synchronous write
    assert expected.name == f"{prompt.sha256}.md"


def test_concurrent_writes_of_one_prompt_leave_one_complete_file(tmp_path: Path) -> None:
    prompt = SystemPrompt("same prompt")

    async def scenario() -> None:
        paths = await asyncio.gather(*(prompt.write_file_off_loop(tmp_path) for _ in range(6)))
        assert len(set(paths)) == 1

    asyncio.run(scenario())
    directory = tmp_path / ".local" / "prompts"
    assert [p.name for p in directory.iterdir()] == [f"{prompt.sha256}.md"]
    assert (directory / f"{prompt.sha256}.md").read_bytes() == b"same prompt"


def test_a_worker_run_starts_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any) -> None:
    work = tmp_path / "work" / "nested"
    runtime = tmp_path / "runtime"
    run = ScriptedRun(_events())
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with _pool(runtime, monkeypatch, run) as (pool, calls, results):
            io = LoopThreadIO(monkeypatch, work, runtime / ".local" / "prompts")
            io.bind_loop()
            seen["io"] = io
            real = ADAPTERS["claude-code"].hosted_run

            def hosted_run(executable: str, **kwargs: Any) -> Any:
                # The run's process is about to start: its prompt file must be complete, on a pool thread.
                seen["thread"] = threading.get_ident()
                seen["prompt"] = Path(kwargs["prompt_file"]).read_bytes()
                return real(executable, **kwargs)

            monkeypatch.setattr(ADAPTERS["claude-code"], "hosted_run", hosted_run)
            item = _item(work)
            item.payload["context"]["work_dir"] = str(work)
            await pool._dispatch(item)
            await pool._tasks["w1"]
            assert results[0].payload["status"] == "completed"
            seen["prompt_file"] = Path(calls[0]["prompt_file"])
            io.loop_thread = None  # the checks below read the files themselves

    asyncio.run(asyncio.wait_for(scenario(), 10))
    io = seen["io"]
    assert seen["thread"] != io.loop_thread
    assert seen["prompt"] == seen["prompt_file"].read_bytes() and seen["prompt"]
    assert work.is_dir()
    assert {"Path.mkdir", "os.replace"} <= io.seen
    assert io.on_loop == []


def test_unrestored_verification_markers_are_handled_off_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                  agent_db: Any) -> None:
    from looper.agents.tiers import worker

    work = tmp_path / "work"
    work.mkdir()
    runtime = tmp_path / "runtime"
    run = ScriptedRun(_events())
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with _pool(runtime, monkeypatch, run) as (pool, calls, results):
            pending = pool._verification_pending("t1", str(work))
            pending.mkdir(parents=True)
            (pending / "a.json").write_text(json.dumps({"work_dir": str(tmp_path / "gone"),
                                                        "backup": str(tmp_path / "backup")}))
            monkeypatch.setattr(worker, "_restore_verification", lambda *args: False)
            monkeypatch.setattr(pool, "_discard_verification_checkout", lambda *args: False)
            io = LoopThreadIO(monkeypatch, pending, also=("exists", "resolve"))
            io.bind_loop()
            seen["io"] = io
            item = _item(work)
            item.payload["verification"] = True
            await pool._dispatch(item)
            await pool._tasks["w1"]
            seen["status"] = results[0].payload

    asyncio.run(asyncio.wait_for(scenario(), 10))
    io = seen["io"]
    assert seen["status"]["status"] == "failed" and seen["status"]["failure"] == "verification_changed_code"
    assert "Path.glob" in io.seen
    assert io.on_loop == []


def test_a_worker_cancelled_while_its_hosted_run_is_prepared_ends_the_handle(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any) -> None:
    work = tmp_path / "work"
    work.mkdir()
    runtime = tmp_path / "runtime"
    run = ScriptedRun(_events())
    entered, proceed = threading.Event(), threading.Event()

    async def scenario() -> None:
        async with _pool(runtime, monkeypatch, run) as (pool, calls, results):
            real = ADAPTERS["claude-code"].hosted_run

            def hosted_run(executable: str, **kwargs: Any) -> Any:
                entered.set()
                assert proceed.wait(10)
                return real(executable, **kwargs)

            monkeypatch.setattr(ADAPTERS["claude-code"], "hosted_run", hosted_run)
            await pool._dispatch(_item(work))
            task = pool._tasks["w1"]
            assert await asyncio.to_thread(entered.wait, 10)
            task.cancel()
            await asyncio.sleep(0.1)
            assert not task.done()  # held until the pool thread ends
            proceed.set()
            await asyncio.wait({task}, timeout=10)
            assert task.done()

    asyncio.run(asyncio.wait_for(scenario(), 30))
    assert run.end_calls >= 1 and run.launch_calls == 0
