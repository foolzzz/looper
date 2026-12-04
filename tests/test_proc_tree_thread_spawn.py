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
import time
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


HELPER = "sleep 60 & echo $!"  # the shell exits at once; the helper keeps the inherited pipes open


async def _helper_pid(process: asyncio.subprocess.Process) -> int:
    assert process.stdout is not None
    return int((await asyncio.wait_for(process.stdout.readline(), 10)).decode())


async def _exited(process: asyncio.subprocess.Process) -> None:
    for _ in range(500):
        if process.returncode is not None:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the child did not exit")


# CPython 3.11-3.14 asyncio.base_subprocess.BaseSubprocessTransport._wait: ``if self._returncode is not None:
# return self._returncode``; otherwise the waiter completes in ``_call_connection_lost`` (exit and every pipe
# disconnected). ``_check_proc`` raises ProcessLookupError only once ``_proc`` was cleared there as well.
def test_wait_begun_before_the_exit_returns_after_the_pipes_disconnect() -> None:
    async def run() -> tuple[bool, int]:
        process = await proc_tree.spawn(
            "/bin/sh", "-c", "sleep 60 & echo $!; sleep 0.3", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE)
        helper = await _helper_pid(process)
        waiter = asyncio.ensure_future(process.wait())
        try:
            await _exited(process)
            done, _ = await asyncio.wait({waiter}, timeout=0.5)
            pending = not done  # the helper still holds the output pipe
            process.stdout._transport.close()  # type: ignore[union-attr, attr-defined]
            assert await asyncio.wait_for(waiter, 10) == 0
            return pending, helper
        finally:
            os.kill(helper, 9)
            await asyncio.gather(*proc_tree._forgetting)

    pending, _ = asyncio.run(asyncio.wait_for(run(), 60))
    assert pending, "wait returned while the helper still held the output pipe"


def test_wait_after_the_exit_returns_at_once_even_when_a_descendant_holds_a_pipe() -> None:
    async def run() -> tuple[int, int]:
        process = await proc_tree.spawn(
            "/bin/sh", "-c", HELPER, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        helper = await _helper_pid(process)
        try:
            await _exited(process)
            return await asyncio.wait_for(process.wait(), 1), helper
        finally:
            os.kill(helper, 9)
            await asyncio.gather(*proc_tree._forgetting)

    code, _ = asyncio.run(asyncio.wait_for(run(), 60))
    assert code == 0


def test_communicate_and_reading_still_drain_the_output_of_a_finished_child() -> None:
    async def run() -> tuple[bytes, bytes]:
        process = await proc_tree.spawn(
            "/bin/sh", "-c", "printf out; printf err >&2", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        await _exited(process)
        out, err = await asyncio.wait_for(process.communicate(b"ignored"), 10)
        await asyncio.gather(*proc_tree._forgetting)
        return out, err

    assert asyncio.run(asyncio.wait_for(run(), 30)) == (b"out", b"err")


def test_signals_after_the_exit_follow_asyncio() -> None:
    """No-op between the exit and the pipes disconnecting; ProcessLookupError once ``wait`` could complete."""
    async def run() -> tuple[bool, bool]:
        process = await proc_tree.spawn(
            "/bin/sh", "-c", HELPER, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE)
        helper = await _helper_pid(process)
        try:
            await _exited(process)
            process.kill()  # exited, pipe still open: asyncio does nothing
            quiet = True
            process.stdout._transport.close()  # type: ignore[union-attr, attr-defined]
            await asyncio.wait_for(process.wait(), 10)
            await asyncio.sleep(0)
            try:
                process.terminate()
                raised = False
            except ProcessLookupError:
                raised = True
            return quiet, raised
        finally:
            os.kill(helper, 9)
            await asyncio.gather(*proc_tree._forgetting)

    assert asyncio.run(asyncio.wait_for(run(), 60)) == (True, True)


def test_cancelling_while_the_pipes_are_wrapped_closes_the_transports(monkeypatch: pytest.MonkeyPatch) -> None:
    """A start cancelled after Popen returned, between wrapping stdout and stderr: the wrapped pipe is closed through
    its transport, the other as a raw file, and the child is ended."""
    closed: list[str] = []
    started: list[subprocess.Popen[bytes]] = []
    real_start = thread_spawn.ThreadedProcess._attach

    async def attach(self: Any, limit: int) -> None:
        started.append(self._popen)
        loop = self._loop
        transport, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(asyncio.StreamReader(loop=loop), loop=loop), self._popen.stdout)
        real_close = transport.close
        transport.close = lambda: (closed.append("stdout transport"), real_close())[1]  # type: ignore[method-assign]
        self._transport.pipes[1] = transport
        raise asyncio.CancelledError  # the starter is cancelled before stderr is wrapped

    monkeypatch.setattr(thread_spawn.ThreadedProcess, "_attach", attach)

    async def run() -> None:
        with pytest.raises(asyncio.CancelledError):
            await thread_spawn.start(
                "/bin/sleep", "60", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
        popen = started[0]
        for _ in range(500):
            if popen.poll() is not None:
                break
            await asyncio.sleep(0.02)
        assert popen.poll() is not None
        assert popen.stderr is not None and popen.stderr.closed  # the unwrapped pipe: raw close
        await asyncio.sleep(0)

    asyncio.run(asyncio.wait_for(run(), 30))
    assert real_start is not None
    assert closed == ["stdout transport"]


def test_threads_return_to_the_baseline_after_many_short_spawns() -> None:
    def spawners() -> int:
        return sum(thread.name == "proc-spawn" for thread in threading.enumerate())

    async def run() -> int:
        for _ in range(25):
            process = await thread_spawn.start(
                "/bin/sh", "-c", "exit 0", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(process.wait(), 10)
        for _ in range(250):
            if spawners() == 0:
                break
            await asyncio.sleep(0.02)
        return spawners()

    assert spawners() == 0
    assert asyncio.run(asyncio.wait_for(run(), 60)) == 0


def test_concurrent_spawns_each_get_their_own_child_and_output() -> None:
    async def one(index: int) -> tuple[int, bytes, int]:
        process = await thread_spawn.start(
            sys.executable, "-c", f"import os; print({index}); print(os.getpid())", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE)
        out, _ = await process.communicate()
        return process.pid, out, process.returncode or 0

    async def run() -> list[tuple[int, bytes, int]]:
        return await asyncio.gather(*(one(index) for index in range(16)))

    results = asyncio.run(asyncio.wait_for(run(), 60))
    assert len({pid for pid, _, _ in results}) == 16
    for index, (pid, out, code) in enumerate(results):
        assert out.decode().split() == [str(index), str(pid)] and code == 0


def test_process_exited_fires_at_the_reap_while_a_descendant_still_holds_a_pipe() -> None:
    """keeper and runner_supervisor wrap ``get_protocol().process_exited``: it must run once at the exit, before the
    pipes disconnect, with ``returncode`` already set."""
    async def one() -> list[int | None]:
        # The shell stays alive on ``read`` until the wrapper below is installed, so the thread cannot reap it (and
        # run ``_on_exit``) before the wrap: the test is deterministic, not a race against a fast exit.
        process = await thread_spawn.start(
            "/bin/sh", "-c", "sleep 60 & echo $!; read _", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE)
        seen: list[int | None] = []
        protocol = process._transport.get_protocol()  # type: ignore[attr-defined]
        original = protocol.process_exited
        protocol.process_exited = lambda: (seen.append(process.returncode), original())[1]  # type: ignore[method-assign]
        helper = await _helper_pid(process)
        assert process.stdin is not None
        process.stdin.write(b"\n")  # release the shell only now that the wrapper is in place
        await process.stdin.drain()
        process.stdin.close()
        try:
            await _exited(process)
            return seen
        finally:
            os.kill(helper, 9)
            process.stdout._transport.close()  # type: ignore[union-attr, attr-defined]
            await asyncio.wait_for(process.wait(), 10)

    async def run() -> list[list[int | None]]:
        return [await one() for _ in range(30)]  # the old race showed up about once in a few runs

    assert asyncio.run(asyncio.wait_for(run(), 120)) == [[0]] * 30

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


def _reaped_within(child: subprocess.Popen[bytes], seconds: float) -> bool:
    """Whether the spawn thread has reaped ``child`` (it holds the waitpid lock until then, so poll stays None)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if child.poll() is not None:
            return True
        time.sleep(0.02)
    return False


def _held_fork(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event, list[Any], list[str]]:
    """A Popen that has forked the child but returns only once released, as a slow fork/exec does."""
    forked, release = threading.Event(), threading.Event()
    children: list[Any] = []
    order: list[str] = []
    real_popen = subprocess.Popen

    def held(*args: Any, **kwargs: Any) -> Any:
        child = real_popen(*args, **kwargs)
        children.append(child)
        forked.set()
        release.wait(10)
        order.append("popen returned")
        return child

    monkeypatch.setattr(thread_spawn.subprocess, "Popen", held)
    return forked, release, children, order


def _end_leftovers(children: list[Any]) -> None:
    for child in children:
        if child.poll() is None:
            child.kill()
        _reaped_within(child, 10)


def test_a_cancel_during_the_fork_takes_effect_after_popen_returned_and_the_child_is_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fork used to run on the loop thread, so a cancel could only land after it. It still must: a caller's
    cleanup (the keeper launch closes the descriptor it passed as the child's stderr) never overlaps the fork."""
    forked, release, children, order = _held_fork(monkeypatch)

    async def caller() -> None:
        try:
            await thread_spawn.start(
                "/bin/sleep", "30", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL)
        finally:
            order.append("caller cleanup")

    async def run() -> bool:
        starting = asyncio.create_task(caller())
        try:
            while not forked.is_set():
                await asyncio.sleep(0.01)
            starting.cancel()
            await asyncio.sleep(0.2)
            starting.cancel()  # a second cancel meanwhile is absorbed as well
            await asyncio.sleep(0.2)
            waited = not starting.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await starting
            return waited
        finally:
            release.set()

    try:
        waited = asyncio.run(asyncio.wait_for(run(), 30))
        assert waited, "the cancelled start finished while Popen was still running"
        assert order == ["popen returned", "caller cleanup"]
        assert _reaped_within(children[0], 10), "the child of a cancelled start is still running"
    finally:
        _end_leftovers(children)


def test_a_loop_that_ends_right_after_the_cancel_does_not_leave_the_child_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``asyncio.run`` cancels what is left and closes the loop (serve and keeper exit this way). A start cancelled
    during the fork has no record yet, so if the loop closed first nobody would ever end its child."""
    forked, release, children, _ = _held_fork(monkeypatch)

    async def main() -> None:
        starting = asyncio.create_task(thread_spawn.start(
            "/bin/sleep", "30", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL))
        while not forked.is_set():
            await asyncio.sleep(0.01)
        starting.cancel()
        threading.Timer(0.5, release.set).start()  # Popen returns while asyncio.run is shutting the loop down

    try:
        asyncio.run(main())
        assert children, "the stand-in never forked (the check below would prove nothing)"
        assert _reaped_within(children[0], 10), "the child of a start cancelled at loop shutdown is still running"
    finally:
        release.set()
        _end_leftovers(children)


def test_an_exec_error_after_a_cancel_gives_way_to_the_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = threading.Event(), threading.Event()

    def failing(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        release.wait(10)
        raise FileNotFoundError("no such program")

    monkeypatch.setattr(thread_spawn.subprocess, "Popen", failing)

    async def run() -> None:
        starting = asyncio.create_task(thread_spawn.start("/no/such/program", stdin=asyncio.subprocess.DEVNULL))
        try:
            while not entered.is_set():
                await asyncio.sleep(0.01)
            starting.cancel()
            await asyncio.sleep(0.1)
            assert not starting.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await starting
        finally:
            release.set()

    asyncio.run(asyncio.wait_for(run(), 30))


def test_a_fence_set_while_a_spawn_is_on_its_way_to_the_fork_refuses_it_without_forking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fence check at ``spawn``'s entry and the fork are separated by the hop to the spawn thread; the lock can
    be lost in between. The spawn thread checks again right before Popen, so no agent is forked after the fence,
    and ``end_owned`` (what the lock loss runs next) finds nothing in flight or left over."""
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
    monkeypatch.setattr(proc_tree, "_records", tmp_path)
    monkeypatch.setattr(proc_tree, "_server", (os.getpid(), "server"))
    landed = threading.Event()
    loop_thread: list[int] = []
    checked_on: list[str] = []
    real_check = proc_tree._refuse_if_fenced
    forks: list[Any] = []
    real_popen = subprocess.Popen

    def check() -> None:
        on_loop = threading.get_ident() in loop_thread
        checked_on.append("loop" if on_loop else "spawn thread")
        if not on_loop:
            landed.wait(10)  # the lock is lost after spawn's own check, before the fork
        real_check()

    def popen(*args: Any, **kwargs: Any) -> Any:
        forks.append(real_popen(*args, **kwargs))
        return forks[-1]

    monkeypatch.setattr(proc_tree, "_refuse_if_fenced", check)
    monkeypatch.setattr(thread_spawn.subprocess, "Popen", popen)

    async def run() -> None:
        loop_thread.append(threading.get_ident())
        spawning = asyncio.create_task(proc_tree.spawn("/bin/sleep", "30"))
        try:
            for _ in range(500):
                if "spawn thread" in checked_on or spawning.done():
                    break
                await asyncio.sleep(0.01)
            proc_tree.fence_spawns()  # what Fence.lost does first
            landed.set()
            await proc_tree.end_owned(deadline=5)
            assert spawning.done(), "end_owned returned with the spawn still in flight"
            with pytest.raises(RuntimeError, match="lost its lock"):
                await spawning
        finally:
            landed.set()
            if spawning.done() and not spawning.cancelled() and spawning.exception() is None:
                await _reap(spawning.result())

    try:
        asyncio.run(asyncio.wait_for(run(), 30))
        assert checked_on == ["loop", "spawn thread"]
        assert forks == [], "an agent was forked after the control plane lost its lock"
        assert not proc_tree._spawning and not proc_tree._owned
        assert list(tmp_path.glob("*.json")) == []
    finally:
        _end_leftovers(forks)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "known gap, also on the old path: end_owned stops waiting for in-flight spawns at its deadline, and the lock "
    "loss then exits at once; a child whose fork/exec is still running at that moment has no record yet and "
    "outlives the server. Follow-up: end_owned keeps part of its deadline for starts that are still forking."))
def test_end_owned_does_not_return_while_an_owned_child_is_still_being_forked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
    forked, release, children, _ = _held_fork(monkeypatch)

    async def run() -> bool:
        spawning = asyncio.create_task(proc_tree.spawn("/bin/sleep", "30"))
        try:
            while not forked.is_set():
                await asyncio.sleep(0.01)
            proc_tree.fence_spawns()
            await proc_tree.end_owned(deadline=0.3)  # the fork takes longer than the whole exit deadline
            return children[0].poll() is None
        finally:
            release.set()
            process = await spawning
            await _reap(process)

    try:
        left_running = asyncio.run(asyncio.wait_for(run(), 30))
        assert not left_running, "end_owned returned while a child it owns was alive and unrecorded"
    finally:
        _end_leftovers(children)


@pytest.mark.parametrize(("name", "value", "message"), [
    ("universal_newlines", True, "universal_newlines must be False"),
    ("shell", True, "shell must be False"),
    ("bufsize", 1, "bufsize must be 0"),
    ("bufsize", -1, "bufsize must be 0"),
    ("text", True, "text must be False"),
    ("encoding", "utf-8", "encoding must be None"),
    ("errors", "strict", "errors must be None"),
])
def test_what_asyncio_refuses_is_refused_before_anything_is_started(
    monkeypatch: pytest.MonkeyPatch, name: str, value: Any, message: str,
) -> None:
    """asyncio's ``subprocess_exec`` refuses text mode, a buffer and a shell; the pipes here are wrapped as raw byte
    streams just the same, so the same arguments get the same ``ValueError`` and no thread or child is started."""
    forks: list[Any] = []
    monkeypatch.setattr(thread_spawn.subprocess, "Popen", lambda *args, **kwargs: forks.append(args))

    async def run() -> str:
        with pytest.raises(ValueError) as refused:
            await thread_spawn.start(
                "/bin/sleep", "0", stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, **{name: value})
        return str(refused.value)

    assert asyncio.run(asyncio.wait_for(run(), 10)) == message
    assert forks == []
