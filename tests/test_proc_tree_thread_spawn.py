"""Agent processes are forked and exec'd on a worker thread, never on the event-loop thread.

``asyncio.create_subprocess_exec`` ran ``Popen`` on the loop thread; on a busy machine the fork plus the wait for
the child's exec held the loop for over a second per start. ``proc_tree.spawn`` now starts the child through
``thread_spawn.start``. These tests pin what must stay the same (record before the process is handed out, a
cancelled start ends the child and leaves no record, own session, exact env and cwd, stdin handling, ``wait``
semantics) and that the fork really is off the loop (with a positive control: the wrapper sees the call).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from looper.agents import proc_tree, thread_spawn


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proc_tree, "_records", None)
    monkeypatch.setattr(proc_tree, "_server", None)
    monkeypatch.setattr(proc_tree, "_recorded", {})
    monkeypatch.setattr(proc_tree, "_ending", set())
    monkeypatch.setattr(proc_tree, "_spawning", set())
    monkeypatch.setattr(proc_tree, "_owned", set())


async def _reap(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        process.kill()
    await asyncio.wait_for(process.wait(), 10)
    if proc_tree._forgetting:
        await asyncio.gather(*proc_tree._forgetting)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_fork_and_exec_do_not_run_on_the_loop_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[int] = []
    real_popen = subprocess.Popen

    def recording(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(thread_spawn.subprocess, "Popen", recording)

    async def run() -> int:
        process = await proc_tree.spawn("/bin/sleep", "30")
        try:
            return threading.get_ident()
        finally:
            await _reap(process)

    loop_thread = asyncio.run(asyncio.wait_for(run(), 20))
    assert threads, "the wrapper never saw Popen (the check below would prove nothing)"
    assert loop_thread not in threads


def test_a_slow_fork_leaves_the_loop_responsive(monkeypatch: pytest.MonkeyPatch) -> None:
    forking = threading.Event()
    real_popen = subprocess.Popen

    def slow(*args: Any, **kwargs: Any) -> Any:
        forking.set()
        threading.Event().wait(1.0)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(thread_spawn.subprocess, "Popen", slow)

    async def run() -> int:
        ticks = 0
        done = False

        async def tick() -> None:
            nonlocal ticks
            while not done:
                await asyncio.sleep(0.05)
                if forking.is_set() and not done:
                    ticks += 1

        ticker = asyncio.create_task(tick())
        process = await proc_tree.spawn("/bin/sleep", "30")
        done = True
        await ticker
        await _reap(process)
        return ticks

    ticks = asyncio.run(asyncio.wait_for(run(), 30))
    assert ticks >= 10, f"only {ticks} loop ticks during a one-second fork"


def test_the_record_exists_before_spawn_hands_the_process_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proc_tree, "_records", tmp_path)
    monkeypatch.setattr(proc_tree, "_server", (os.getpid(), "server"))
    writing, release = threading.Event(), threading.Event()
    real_write = proc_tree._write_record

    def slow_write(*args: Any, **kwargs: Any) -> Path:
        writing.set()
        release.wait(10)
        return real_write(*args, **kwargs)

    monkeypatch.setattr(proc_tree, "_write_record", slow_write)

    async def run() -> None:
        spawning = asyncio.create_task(proc_tree.spawn("/bin/sleep", "30"))
        try:
            while not writing.is_set():
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)
            assert not spawning.done(), "spawn returned before the record was written"
            assert proc_tree._recorded == {}
            release.set()
            process = await asyncio.wait_for(spawning, 10)
            assert json.loads((tmp_path / f"{process.pid}.json").read_text())["pid"] == process.pid
            assert process.pid in proc_tree._recorded
            await _reap(process)
            assert not (tmp_path / f"{process.pid}.json").exists()
        finally:
            release.set()

    asyncio.run(asyncio.wait_for(run(), 30))


def test_a_spawn_cancelled_during_the_fork_ends_the_child_and_leaves_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(proc_tree, "_records", tmp_path)
    monkeypatch.setattr(proc_tree, "_server", (os.getpid(), "server"))
    forked, release = threading.Event(), threading.Event()
    real_popen = subprocess.Popen
    children: list[Any] = []

    def slow(*args: Any, **kwargs: Any) -> Any:
        child = real_popen(*args, **kwargs)  # the child exists; the starter is still "inside the fork"
        children.append(child)
        forked.set()
        release.wait(10)
        return child

    monkeypatch.setattr(thread_spawn.subprocess, "Popen", slow)

    async def run() -> None:
        spawning = asyncio.create_task(proc_tree.spawn("/bin/sleep", "30"))
        try:
            while not forked.is_set():
                await asyncio.sleep(0.01)
            spawning.cancel()
            await asyncio.sleep(0.05)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await spawning
        finally:
            release.set()
        child = children[0]
        for _ in range(500):  # the thread reaps it once it is killed
            if child.poll() is not None:
                break
            await asyncio.sleep(0.02)
        assert child.poll() is not None, "the child of a cancelled spawn is still running"

    asyncio.run(asyncio.wait_for(run(), 30))
    assert list(tmp_path.glob("*.json")) == []
    assert not proc_tree._spawning


def test_a_spawn_cancelled_during_the_record_write_ends_the_child_and_removes_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(proc_tree, "_records", tmp_path)
    monkeypatch.setattr(proc_tree, "_server", (os.getpid(), "server"))
    writing, release = threading.Event(), threading.Event()
    real_write = proc_tree._write_record
    started: list[asyncio.subprocess.Process] = []
    real_start = proc_tree._start_process

    async def remember(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await real_start(*args, **kwargs)
        started.append(process)
        return process

    def slow_write(*args: Any, **kwargs: Any) -> Path:
        writing.set()
        release.wait(10)
        return real_write(*args, **kwargs)

    monkeypatch.setattr(proc_tree, "_start_process", remember)
    monkeypatch.setattr(proc_tree, "_write_record", slow_write)

    async def run() -> None:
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
        await asyncio.wait_for(started[0].wait(), 10)
        await asyncio.gather(*proc_tree._forgetting)
        assert started[0].returncode is not None

    asyncio.run(asyncio.wait_for(run(), 30))
    assert list(tmp_path.glob("*.json")) == []


def test_the_child_leads_its_own_session_and_ending_it_ends_the_whole_group(tmp_path: Path) -> None:
    async def run() -> tuple[int, int, int]:
        process = await proc_tree.spawn(
            "/bin/sh", "-c", 'sleep 60 & echo $!; wait', stdout=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL)
        assert process.stdout is not None
        grandchild = int((await asyncio.wait_for(process.stdout.readline(), 10)).decode())
        session, group = os.getsid(process.pid), os.getpgid(process.pid)
        assert _alive(grandchild)
        await proc_tree.end(process, label="test agent")
        await asyncio.wait_for(process.wait(), 10)
        await asyncio.gather(*proc_tree._forgetting)
        for _ in range(250):
            if not _alive(grandchild):
                break
            await asyncio.sleep(0.02)
        assert not _alive(grandchild), "the signal did not reach the whole group"
        return process.pid, session, group

    pid, session, group = asyncio.run(asyncio.wait_for(run(), 60))
    assert session == pid == group
    assert session != os.getsid(0)


def test_env_and_cwd_are_passed_exactly(tmp_path: Path) -> None:
    async def run() -> tuple[bytes, bytes]:
        env_run = await proc_tree.spawn(
            "/usr/bin/env", env={"ONLY_THIS": "1"}, cwd=tmp_path, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE)
        env_out, _ = await env_run.communicate()
        cwd_run = await proc_tree.spawn(
            "/bin/pwd", "-P", cwd=tmp_path, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE)
        cwd_out, _ = await cwd_run.communicate()
        await asyncio.gather(*proc_tree._forgetting)
        return env_out, cwd_out

    env_out, cwd_out = asyncio.run(asyncio.wait_for(run(), 30))
    assert env_out.decode().split() == ["ONLY_THIS=1"]
    assert cwd_out.decode().strip() == os.path.realpath(tmp_path)


def test_stdin_devnull_is_closed_and_a_stdin_pipe_is_usable() -> None:
    async def run() -> tuple[object, int, bytes, int | None]:
        closed = await proc_tree.spawn(
            "/bin/cat", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE)
        stdin = closed.stdin
        code = await asyncio.wait_for(closed.wait(), 10)  # EOF at once: cat ends without being fed
        piped = await proc_tree.spawn(
            "/bin/cat", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        assert piped.stdin is not None and piped.stdout is not None
        piped.stdin.write(b"hello\n")
        await piped.stdin.drain()
        first = await asyncio.wait_for(piped.stdout.readline(), 10)  # the child answers while stdin is open
        piped.stdin.close()
        await piped.stdin.wait_closed()
        rest = await asyncio.wait_for(piped.stdout.read(), 10)
        await asyncio.wait_for(piped.wait(), 10)
        await asyncio.gather(*proc_tree._forgetting)
        return stdin, code, first + rest, piped.returncode

    stdin, code, echoed, piped_code = asyncio.run(asyncio.wait_for(run(), 30))
    assert stdin is None and code == 0
    assert echoed == b"hello\n" and piped_code == 0


def test_stderr_can_be_merged_into_stdout_and_the_stream_limit_is_honoured() -> None:
    async def run() -> tuple[bytes, bool]:
        merged = await proc_tree.spawn(
            "/bin/sh", "-c", "echo out; echo err >&2", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        assert merged.stderr is None
        out, _ = await merged.communicate()
        long_line = await proc_tree.spawn(
            sys.executable, "-c", "print('x' * 5000)", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, limit=1000)
        assert long_line.stdout is not None
        with pytest.raises(ValueError):  # readline reports a line over the limit as ValueError
            await asyncio.wait_for(long_line.stdout.readline(), 10)
        await _reap(long_line)
        await asyncio.gather(*proc_tree._forgetting)
        return out, True

    out, _ = asyncio.run(asyncio.wait_for(run(), 30))
    assert sorted(out.decode().split()) == ["err", "out"]


def test_wait_returns_only_after_the_pipes_disconnect_like_asyncio() -> None:
    async def run() -> tuple[int | None, bool, int]:
        process = await proc_tree.spawn(
            "/bin/sh", "-c", "sleep 60 & echo $!", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE)
        assert process.stdout is not None
        helper = int((await asyncio.wait_for(process.stdout.readline(), 10)).decode())
        try:
            for _ in range(250):  # the shell has exited; the helper still holds the pipe
                if process.returncode is not None:
                    break
                await asyncio.sleep(0.02)
            code = process.returncode
            pending = False
            try:
                await asyncio.wait_for(process.wait(), 0.5)
            except asyncio.TimeoutError:
                pending = True
            # Closing our end releases ``wait`` (this is what wait_service._drop_pipes does).
            transport = process.stdout._transport  # type: ignore[attr-defined]
            transport.close()
            await asyncio.wait_for(process.wait(), 10)
            return code, pending, helper
        finally:
            os.kill(helper, 9)
            await asyncio.gather(*proc_tree._forgetting)

    code, pending, _ = asyncio.run(asyncio.wait_for(run(), 60))
    assert code == 0
    assert pending, "wait returned while the helper still held the output pipe"


def test_an_exec_failure_is_an_oserror_and_leaves_nothing_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proc_tree, "_records", tmp_path)
    monkeypatch.setattr(proc_tree, "_server", (os.getpid(), "server"))

    async def run() -> None:
        with pytest.raises(FileNotFoundError):
            await proc_tree.spawn(str(tmp_path / "no-such-program"))
        assert not proc_tree._spawning and not proc_tree._owned

    asyncio.run(asyncio.wait_for(run(), 20))
    assert list(tmp_path.glob("*.json")) == []


def test_signals_after_exit_raise_lookup_error_like_asyncio() -> None:
    async def run() -> None:
        process = await proc_tree.spawn(sys.executable, "-c", "pass", stdin=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(process.wait(), 10)
        assert process.returncode == 0
        for send in (process.kill, process.terminate):
            with pytest.raises(ProcessLookupError):
                send()
        await asyncio.gather(*proc_tree._forgetting)

    asyncio.run(asyncio.wait_for(run(), 20))


def test_the_process_is_an_asyncio_process_for_isinstance_checks() -> None:
    async def run() -> bool:
        process = await proc_tree.spawn(sys.executable, "-c", "pass", stdin=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(process.wait(), 10)
        await asyncio.gather(*proc_tree._forgetting)
        return isinstance(process, asyncio.subprocess.Process)

    assert asyncio.run(asyncio.wait_for(run(), 20))
