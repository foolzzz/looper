"""Ending an agent ends every process it started (``looper.agents.proc_tree``).

A stand-in agent starts what a real one leaves behind: a shell command in a
session and process group of its own, as Codex runs each one, with a
grandchild under it, and an ordinary child in the agent's own group. Each
path that stops an agent must leave none of them running.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fake_claude import fake_claude
from looper.agents import claude_cli, proc_tree
from looper.agents.bus import MessageBus
from looper.agents.claude_cli import ResidentClaude
from looper.agents.tiers.worker import WorkerConfig, WorkerPool
from tests.test_agent_planner_worker import _fake_claude, _start_warm, _work_item, _worker_row
from tests.test_codex_runtime import CODEX, _launch, _resident_command

# What the stand-in runs to start its tree; tree.json names each process once all of them run. With TRAP_TERM
# set, the ordinary child ignores SIGTERM. Like an agent's commands, none of them holds the agent's own output.
_SPAWN_TREE = """\
import json, os, subprocess, sys, time
def _wait_for(name):
    while not (os.path.exists(name) and open(name).read().strip()):
        time.sleep(0.01)
    return open(name).read().strip()
quiet = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}
command = subprocess.Popen(['/bin/sh', '-c', 'sleep 60 & echo $! > grandchild.pid; wait'], start_new_session=True,
                           **quiet)
if os.environ.get('TRAP_TERM'):
    child = subprocess.Popen(['/bin/sh', '-c', 'trap "" TERM; echo ready > trap.ready; exec sleep 60'], **quiet)
    _wait_for('trap.ready')
else:
    child = subprocess.Popen(['/bin/sleep', '60'], **quiet)
tree = {'agent': os.getpid(), 'command': command.pid, 'grandchild': int(_wait_for('grandchild.pid')),
        'child': child.pid}
with open('tree.tmp', 'w') as output:
    json.dump(tree, output)
os.replace('tree.tmp', 'tree.json')
"""


def _running(pids: list[int], *, settle: float = 2.0) -> list[int]:
    """Those of ``pids`` still running (a zombie has exited), after up to ``settle`` s for the rest to go."""
    deadline = time.monotonic() + settle
    while True:
        listed = subprocess.run(["ps", "-A", "-o", "pid=,stat="], capture_output=True, text=True, check=True)
        live = {int(pid) for pid, stat in (line.split()[:2] for line in listed.stdout.splitlines()) if stat[0] != "Z"}
        running = [pid for pid in pids if pid in live]
        if not running or time.monotonic() >= deadline:
            return running
        time.sleep(0.05)


@pytest.fixture
def trees() -> Iterator[list[dict[str, int]]]:
    """The trees the stand-ins started; whatever a failing test leaves of them is killed afterwards."""
    started: list[dict[str, int]] = []
    yield started
    pids = [pid for tree in started for pid in tree.values()]
    for pid in _running(pids, settle=0):
        os.kill(pid, signal.SIGKILL)
    assert _running(pids) == []


@pytest.fixture(autouse=True)
def _short_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.5)
    monkeypatch.setattr(claude_cli, "STOP_GRACE_SEC", 0.5)
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(proc_tree, "_spawning", set())
    monkeypatch.setattr(proc_tree, "_owned", set())


async def _started(root: Path, trees: list[dict[str, int]]) -> dict[str, int]:
    """The stand-in's tree once it all runs, checked to be running."""
    for _ in range(500):
        if (root / "tree.json").exists():
            try:
                tree = json.loads((root / "tree.json").read_text())
            except json.JSONDecodeError:
                pass  # The stand-in has not finished publishing its tree yet.
            else:
                trees.append(tree)
                assert _running(list(tree.values()), settle=0) == list(tree.values())
                return tree
        await asyncio.sleep(0.01)
    raise AssertionError("the stand-in agent did not start its tree")


async def _agent(root: Path, *, trap_term: bool = False) -> asyncio.subprocess.Process:
    """The stand-in started as Looper starts an agent; it starts its tree and waits on stdin."""
    script = root / "agent.py"
    script.write_text(_SPAWN_TREE + "sys.stdin.read()\n", encoding="utf-8")
    return await asyncio.create_subprocess_exec(
        sys.executable, str(script), cwd=root, stdin=asyncio.subprocess.PIPE, start_new_session=True,
        env={**os.environ, **({"TRAP_TERM": "1"} if trap_term else {})})


def _ended_line(caplog: pytest.LogCaptureFixture) -> str:
    (line,) = [r.getMessage() for r in caplog.records if r.name == proc_tree.__name__ and "ended" in r.getMessage()]
    return line


@pytest.mark.parametrize("operation", ["spawn", "begin_end"])
def test_slow_process_table_reads_leave_the_loop_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    reading = threading.Event()

    def slow_read(*args: Any) -> Any:
        reading.set()
        time.sleep(1)
        return "started" if operation == "spawn" else {}

    monkeypatch.setattr(proc_tree, "_records", tmp_path)
    monkeypatch.setattr(proc_tree, "_server", (os.getpid(), "server"))
    monkeypatch.setattr(proc_tree, "_start_time" if operation == "spawn" else "_snapshot", slow_read)

    async def _run() -> None:
        ticks = 0
        done = False

        async def tick() -> None:
            nonlocal ticks
            while not done:
                await asyncio.sleep(0.05)
                if reading.is_set() and not done:
                    ticks += 1

        ticker = asyncio.create_task(tick())
        process = None
        try:
            if operation == "spawn":
                process = await proc_tree.spawn("/bin/sleep", "30")
            else:
                process = await asyncio.create_subprocess_exec("/bin/sleep", "30", start_new_session=True)
                await proc_tree.begin_end(process)
            assert reading.is_set()
            assert ticks >= 10, f"only {ticks} loop ticks during a one-second process-table read"
        finally:
            done = True
            await ticker
            if process is not None:
                process.kill()
                await process.wait()
            if proc_tree._forgetting:
                await asyncio.gather(*proc_tree._forgetting)

    asyncio.run(_run())


def test_cancelling_the_spawn_start_time_read_reaps_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(proc_tree, "_records", tmp_path)
    monkeypatch.setattr(proc_tree, "_server", (os.getpid(), "server"))
    release = threading.Event()

    async def run() -> None:
        loop = asyncio.get_running_loop()
        reading = asyncio.Event()
        processes = []
        create = proc_tree._start_process

        async def remember(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await create(*args, **kwargs)
            processes.append(process)
            return process

        def start_time(pid: int) -> str:
            loop.call_soon_threadsafe(reading.set)
            release.wait()
            return "started"

        monkeypatch.setattr(proc_tree, "_start_process", remember)
        monkeypatch.setattr(proc_tree, "_start_time", start_time)
        spawning = asyncio.create_task(proc_tree.spawn("/bin/sleep", "30"))
        try:
            await asyncio.wait_for(reading.wait(), 10)
            spawning.cancel()
            with pytest.raises(asyncio.CancelledError):
                await spawning
            assert processes[0].returncode is not None
            assert not proc_tree._spawning
        finally:
            release.set()
            await asyncio.gather(spawning, return_exceptions=True)
            for process in processes:
                if process.returncode is None:
                    process.kill()
                await process.wait()
            await asyncio.gather(*proc_tree._forgetting)

    asyncio.run(run())


def test_begin_end_keeps_the_record_when_the_agent_exits_during_the_snapshot(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()

    async def run() -> None:
        await proc_tree.sweep(runtime_root)
        process = await proc_tree.spawn("/bin/cat", stdin=asyncio.subprocess.PIPE,
                                        stdout=asyncio.subprocess.DEVNULL)
        record = runtime_root / proc_tree.RECORDS_DIR / f"{process.pid}.json"
        loop = asyncio.get_running_loop()
        reading = asyncio.Event()

        def snapshot() -> proc_tree.Table:
            loop.call_soon_threadsafe(reading.set)
            release.wait()
            return {}

        with monkeypatch.context() as patch:
            patch.setattr(proc_tree, "_snapshot", snapshot)
            preparing = asyncio.create_task(proc_tree.begin_end(process))
            try:
                await asyncio.wait_for(reading.wait(), 10)
                process.stdin.close()
                await process.wait()
                await asyncio.gather(*proc_tree._forgetting)
                assert record.exists()
            finally:
                release.set()
                await preparing
        await proc_tree.end(process, label="snapshot test cleanup")
        assert not record.exists()

    asyncio.run(run())


def test_end_reaches_every_process_the_agent_started(
    tmp_path: Path, trees: list[dict[str, int]], caplog: pytest.LogCaptureFixture,
) -> None:
    async def _run() -> tuple[dict[str, int], int | None]:
        process = await _agent(tmp_path)
        tree = await _started(tmp_path, trees)
        await proc_tree.end(process, label="agent")
        return tree, process.returncode

    caplog.set_level(logging.INFO, logger=proc_tree.__name__)
    tree, returncode = asyncio.run(_run())
    assert _running(list(tree.values())) == []
    assert returncode == -signal.SIGTERM  # ended and reaped
    assert _ended_line(caplog).endswith(": 4 found, 4 exited on SIGTERM, 0 killed")


def test_what_ignores_sigterm_is_killed_after_the_grace_period(
    tmp_path: Path, trees: list[dict[str, int]], caplog: pytest.LogCaptureFixture,
) -> None:
    async def _run() -> tuple[dict[str, int], float]:
        process = await _agent(tmp_path, trap_term=True)
        tree = await _started(tmp_path, trees)
        began = time.monotonic()
        await proc_tree.end(process, label="agent")
        return tree, time.monotonic() - began

    caplog.set_level(logging.INFO, logger=proc_tree.__name__)
    tree, took = asyncio.run(_run())
    assert _running(list(tree.values())) == []
    assert took >= proc_tree.TERM_GRACE_SEC
    assert _ended_line(caplog).endswith(": 4 found, 3 exited on SIGTERM, 1 killed")


@pytest.mark.parametrize("leftover", [False, True])
def test_end_leaves_a_reaped_agents_reused_pid_and_new_tree_alone(monkeypatch, leftover):
    class Agent:
        pid = 101
        returncode = 0

        async def wait(self):
            return self.returncode

    table = {101: (1, 101), 102: (101, 102), 103: (1, 101), 104: (1, 101), 105: (1, 105)}
    known = {101: 101, 104: 101, 105: 101} if leftover else {}
    signals = []

    def kill(pid, sig):
        signals.append((pid, sig))
        if sig == signal.SIGKILL:
            table.pop(pid, None)

    monkeypatch.setattr(proc_tree, "_snapshot", lambda: dict(table))
    monkeypatch.setattr(proc_tree, "_start_time", lambda pid: "replacement")
    monkeypatch.setattr(proc_tree.os, "kill", kill)
    monkeypatch.setattr(proc_tree.os, "killpg", lambda pgid, sig: signals.append(("group", pgid, sig)))
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0)
    monkeypatch.setattr(proc_tree, "REAP_SEC", 0.01)

    asyncio.run(proc_tree.end(Agent(), label="reaped agent", known=known))
    assert signals == ([(104, signal.SIGTERM), (104, signal.SIGKILL)] if leftover else [])


@pytest.mark.parametrize("moved", [False, True], ids=["leftover", "changed_group"])
def test_end_confirms_a_reaped_agents_leftover_group_member_before_signalling(monkeypatch, moved):
    class Agent:
        pid = 101
        returncode = 0

        async def wait(self):
            return self.returncode

    snapshots = 0
    table = {102: (1, 101)}
    signals = []

    def snapshot():
        nonlocal snapshots
        snapshots += 1
        if moved and snapshots > 1:
            table[102] = (1, 102)
        return dict(table)

    def kill(pid, sig):
        signals.append((pid, sig))
        table.pop(pid, None)

    monkeypatch.setattr(proc_tree, "_snapshot", snapshot)
    monkeypatch.setattr(proc_tree.os, "kill", kill)
    monkeypatch.setattr(proc_tree.os, "killpg", lambda *args: pytest.fail("never signal a reaped agent's group"))
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0)
    monkeypatch.setattr(proc_tree, "REAP_SEC", 0.01)

    asyncio.run(proc_tree.end(Agent(), label="reaped agent"))
    assert signals == ([] if moved else [(102, signal.SIGTERM)])


@pytest.mark.parametrize("result", ["empty", "exit_error", "os_error", "timeout"])
def test_snapshot_distinguishes_ps_failure_from_an_empty_listing(monkeypatch, result):
    def run(*args, **kwargs):
        if result == "os_error":
            raise OSError("ps unavailable")
        if result == "timeout":
            raise subprocess.TimeoutExpired("ps", 5)
        return subprocess.CompletedProcess(args, int(result == "exit_error"), stdout="")

    monkeypatch.setattr(proc_tree.subprocess, "run", run)
    assert proc_tree._snapshot() == ({} if result == "empty" else None)


@pytest.mark.parametrize(("returncode", "output", "stderr", "expected"), [
    (0, "123 Sat Oct 31 12:00:00 2026\n", "", {123: "Sat Oct 31 12:00:00 2026"}),
    (0, "", "", {}),
    (1, "", "", {}),
    (1, "123 Sat Oct 31 12:00:00 2026\n", "", None),
    (1, "", "ps: failed", None),
    (2, "", "", None),
])
def test_start_times_distinguishes_missing_pids_from_a_failed_ps(monkeypatch, returncode, output, stderr, expected):
    monkeypatch.setattr(proc_tree, "_native_start_times", lambda pids: None)
    monkeypatch.setattr(proc_tree.subprocess, "run", lambda *args, **kwargs:
                        subprocess.CompletedProcess(args, returncode, stdout=output, stderr=stderr))
    assert proc_tree._start_times([123]) == expected


def test_start_times_returns_unknown_when_ps_times_out(monkeypatch):
    monkeypatch.setattr(proc_tree, "_native_start_times", lambda pids: None)
    def run(*args, **kwargs):
        raise subprocess.TimeoutExpired("ps", 5)

    monkeypatch.setattr(proc_tree.subprocess, "run", run)
    assert proc_tree._start_times([123]) is None


@pytest.mark.parametrize("failure_at", ["confirmation", "initial", "no_tree"])
def test_reaped_tree_ps_failure_signals_known_members_before_unlinking_record(tmp_path, monkeypatch, failure_at):
    class Agent:
        pid = 101
        returncode = 0

        async def wait(self):
            return self.returncode

    path = proc_tree._write_record(tmp_path, 101, "agent", (100, "server"), tree={102: "child"})
    original_record = path.read_bytes()
    monkeypatch.setattr(proc_tree, "_recorded", {101: (path, "agent")})
    monkeypatch.setattr(proc_tree, "_server", (100, "server"))
    monkeypatch.setattr(proc_tree, "_ending", set())
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {pid: "child" for pid in pids})
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0)
    monkeypatch.setattr(proc_tree, "REAP_SEC", 0)
    calls, signals = 0, []

    def snapshot():
        nonlocal calls
        calls += 1
        return {102: (1, 101)} if failure_at == "confirmation" and calls == 1 else None

    def kill(pid, sig):
        assert path.exists(), "the durable record must survive until the signals are sent"
        assert 101 in proc_tree._recorded
        signals.append((pid, sig))

    monkeypatch.setattr(proc_tree, "_snapshot", snapshot)
    monkeypatch.setattr(proc_tree.os, "kill", kill)
    monkeypatch.setattr(proc_tree.os, "killpg", lambda *_: pytest.fail("never signal the reaped leader's group"))
    known = {101: 101, 102: 101} if failure_at == "initial" else {}
    asyncio.run(proc_tree.end(Agent(), label="reaped agent", known=known))
    if failure_at == "no_tree":
        assert not signals
        assert path.read_bytes() == original_record and 101 in proc_tree._recorded
    else:
        assert signals == [(102, signal.SIGTERM), (102, signal.SIGKILL)]
        assert not path.exists() and 101 not in proc_tree._recorded


def test_end_never_signals_the_agent_group_after_the_agent_is_reaped(monkeypatch):
    class Agent:
        pid = 101
        returncode = None

        async def wait(self):
            return self.returncode

    agent = Agent()
    table = {101: (1, 101), 102: (101, 101)}
    signals = []

    def killpg(pgid, sig):
        signals.append(("group", pgid, sig))
        agent.returncode = 0
        table.update({101: (1, 101), 102: (1, 101), 103: (1, 101), 104: (101, 104)})

    def kill(pid, sig):
        signals.append((pid, sig))
        table.pop(pid, None)

    monkeypatch.setattr(proc_tree, "_snapshot", lambda: dict(table))
    monkeypatch.setattr(proc_tree, "_start_time", lambda pid: "replacement")
    monkeypatch.setattr(proc_tree.os, "kill", kill)
    monkeypatch.setattr(proc_tree.os, "killpg", killpg)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.01)

    asyncio.run(proc_tree.end(agent, label="exiting agent"))
    assert signals == [("group", 101, signal.SIGTERM), (102, signal.SIGKILL)]


@pytest.mark.parametrize("cancelled", [False, True])
def test_stop_keeps_server_responsive_while_process_listing_is_slow(monkeypatch, cancelled):
    class Agent:
        pid = 101
        returncode = None

        async def wait(self):
            return self.returncode

    agent = Agent()
    table = {101: (1, 101), 102: (101, 102)}
    release = threading.Event()
    signalled = set()

    def snapshot():
        if not release.wait(1):
            raise RuntimeError("process listing blocked the server's event loop")
        return dict(table)

    def signal_tree(process, tree, sig):
        signalled.update(tree)
        table.clear()
        agent.returncode = -sig

    monkeypatch.setattr(proc_tree, "_snapshot", snapshot)
    monkeypatch.setattr(proc_tree, "_signal", signal_tree)

    async def run():
        ending = asyncio.create_task(proc_tree.end(agent, label="agent"))
        await asyncio.sleep(0)
        if cancelled:
            ending.cancel()  # Shutdown can interrupt the very first process listing too.
        release.set()  # The server must still handle work while ps has not returned.
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await ending
        else:
            await ending

    asyncio.run(run())
    assert signalled == {101, 102}
    assert agent.returncode == -(signal.SIGKILL if cancelled else signal.SIGTERM)


@pytest.mark.parametrize("exits", [True, False], ids=["exits", "deadline"])
@pytest.mark.parametrize("cancelled", [False, True], ids=["grace_elapsed", "cancelled"])
def test_end_waits_for_killed_descendants_after_the_agent_is_reaped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, exits: bool, cancelled: bool,
) -> None:
    class Agent:
        pid = 101
        returncode: int | None = None

        async def wait(self) -> int | None:
            return self.returncode

    agent = Agent()
    table = {101: (1, 101), 102: (101, 102), 103: (102, 102)}
    killed = False
    observations = 0
    term_sent = asyncio.Event()

    def signal_tree(process: Any, tree: Any, sig: int) -> None:
        nonlocal killed
        if sig == signal.SIGTERM:
            term_sent.set()
        if sig == signal.SIGKILL:
            killed = True
            agent.returncode = -sig
            table.pop(agent.pid)  # the agent exits before the children the kernel is still terminating

    def snapshot() -> proc_tree.Table:
        nonlocal observations
        if killed:
            observations += 1
            if exits and observations == 3:
                table.clear()
        return dict(table)

    monkeypatch.setattr(proc_tree, "_snapshot", snapshot)
    monkeypatch.setattr(proc_tree, "_signal", signal_tree)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 10 if cancelled else 0)
    monkeypatch.setattr(proc_tree, "REAP_SEC", 1)

    async def _run() -> None:
        ending = asyncio.create_task(proc_tree.end(agent, label="agent"))
        if cancelled:
            await asyncio.wait_for(term_sent.wait(), 3)
            ending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(ending, 5)
        else:
            await asyncio.wait_for(ending, 5)

    asyncio.run(_run())
    assert agent.returncode == -signal.SIGKILL
    assert observations >= 3
    if exits:
        assert table == {}
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    else:
        assert "still running" in caplog.text


# What a Worker's Claude does here: starts its tree, reads the first turn, starts its session and waits.
_LISTENING_AGENT = (
    "if os.environ.get('WARM_UP'):\n    sys.exit()\n"
    + _SPAWN_TREE
    + "sys.stdin.readline()\n"
    "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's'}), flush=True)\n"
    "time.sleep(60)\n"
)


def test_killing_a_worker_ends_its_tree(tmp_path: Path, agent_db: Any, trees: list[dict[str, int]]) -> None:
    async def _run() -> tuple[dict[str, int], bool]:
        bus = MessageBus(runtime_root=tmp_path)
        pool = WorkerPool(config=WorkerConfig(claude_bin=_fake_claude(tmp_path, _LISTENING_AGENT)),
                          runtime_root=tmp_path)
        await pool.start(bus)
        await asyncio.sleep(0)  # the pool subscribes
        await bus.publish(_work_item(tmp_path))
        tree = await _started(tmp_path, trees)
        killed = await pool.kill("w1")
        await pool.stop()
        await bus.shutdown()
        return tree, killed

    tree, killed = asyncio.run(_run())
    assert killed
    assert _running(list(tree.values())) == []


def test_a_worker_over_its_time_limit_ends_its_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent_db: Any, trees: list[dict[str, int]],
) -> None:
    _worker_row(monkeypatch, {"timeout_seconds": 1, "max_turns": 0})
    claude = _fake_claude(tmp_path, _LISTENING_AGENT)
    _start_warm(monkeypatch, claude)

    async def _run() -> tuple[dict[str, int], dict[str, Any]]:
        bus = MessageBus(runtime_root=tmp_path)
        pool = WorkerPool(config=WorkerConfig(claude_bin=claude), runtime_root=tmp_path)
        pool._bus = bus
        run = asyncio.create_task(pool._run_worker(_work_item(tmp_path)))
        tree = await _started(tmp_path, trees)
        await run
        return tree, bus.get_queue("planner-t1").get_nowait().payload

    tree, reply = asyncio.run(_run())
    assert reply["error"] == "Claude ran longer than the 1 s limit (timeout_seconds)"
    assert _running(list(tree.values())) == []


# A resident Claude: answers its first turn once its tree runs, and exits when stdin closes, leaving the tree.
_RESIDENT_AGENT = (
    "import json, sys\n"
    "sys.stdin.readline()\n"
    + _SPAWN_TREE
    + "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's'}), flush=True)\n"
    "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok'}), flush=True)\n"
    "sys.stdin.read()\n"
)


@pytest.mark.parametrize("kill", [False, True])
def test_stopping_a_resident_claude_ends_its_tree(tmp_path: Path, trees: list[dict[str, int]], kill: bool) -> None:
    claude = fake_claude(tmp_path / "claude", _RESIDENT_AGENT)

    async def _run() -> tuple[dict[str, int], Any]:
        session = ResidentClaude(label="manager")
        await session.start([claude], cwd=str(tmp_path), signature=None)

        async def on_event(event: dict[str, Any]) -> None:
            pass

        turn = await session.run_turn("hello", on_event)
        tree = await _started(tmp_path, trees)
        await session.stop(kill=kill)  # without kill, Claude exits on its own when its stdin closes
        return tree, turn

    tree, turn = asyncio.run(_run())
    assert turn.result_event["result"] == "ok"
    assert _running(list(tree.values())) == []


@pytest.mark.parametrize("how", ["cancel", "kill"])
def test_hurrying_a_resident_stop_waits_for_its_tree(
    tmp_path: Path, trees: list[dict[str, int]], monkeypatch: pytest.MonkeyPatch, how: str,
) -> None:
    monkeypatch.setattr(claude_cli, "STOP_GRACE_SEC", 30)
    claude = fake_claude(tmp_path / "claude", _RESIDENT_AGENT + "time.sleep(60)\n")

    async def _run() -> None:
        session = ResidentClaude(label="planner")
        await session.start([claude], cwd=str(tmp_path), signature=None)

        async def on_event(event: dict[str, Any]) -> None:
            pass

        await session.run_turn("hello", on_event)
        tree = await _started(tmp_path, trees)
        assert session._tree is not None
        begin_end = session._tree.begin_end
        grace = asyncio.Event()

        async def observed_begin_end() -> None:
            await begin_end()
            grace.set()

        monkeypatch.setattr(session._tree, "begin_end", observed_begin_end)
        stopping = asyncio.create_task(session.stop())
        await asyncio.wait_for(grace.wait(), 3)
        if how == "cancel":
            stopping.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(stopping, 3)
        else:
            await asyncio.wait_for(session.stop(kill=True), 3)
            await asyncio.wait_for(stopping, 3)
        assert not session._ending
        assert _running(list(tree.values()), settle=0) == []

    asyncio.run(_run())


# A Codex turn that starts its tree and runs on until it is stopped.
_PER_TURN_AGENT = _SPAWN_TREE + "sys.stdin.read()\ntime.sleep(60)\n"


@pytest.fixture
def _patient_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """A turn waits only ``TERM_GRACE_SEC + REAP_SEC + 1`` s for its tree's end; on a loaded machine the ``ps`` calls
    before the first SIGTERM can use that up, and the loop closing then cancels the end unsent. The test is about
    the tree being ended, not how fast, so it gives the end room (it returns as soon as the tree is gone)."""
    monkeypatch.setattr(proc_tree, "REAP_SEC", 30.0)


@pytest.mark.usefixtures("_patient_end")
@pytest.mark.parametrize("how", ["cancel", "stop"])
def test_stopping_a_per_turn_session_ends_the_running_turns_tree(
    tmp_path: Path, trees: list[dict[str, int]], how: str,
) -> None:
    codex = fake_claude(tmp_path / "codex", _PER_TURN_AGENT)

    async def _run() -> dict[str, int]:
        session = CODEX.resident_session("planner-task-1")
        command = _resident_command(tmp_path / "runtime", codex, "prompt")
        await session.start(command, cwd=str(tmp_path), signature="s", env=_launch().environment())

        async def on_event(event: dict[str, Any]) -> None:
            pass

        turn = asyncio.create_task(session.run_turn("hello", on_event))
        tree = await _started(tmp_path, trees)
        if how == "cancel":  # as a Planner stops a turn
            turn.cancel()
        else:
            await session.stop()
        await asyncio.gather(turn, return_exceptions=True)
        return tree

    tree = asyncio.run(_run())
    assert _running(list(tree.values()), settle=0) == []


# --- The sweep at the next start ---


@pytest.fixture
def runtime_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A runtime root to sweep; recording, which a sweep turns on, is off again afterwards."""
    monkeypatch.setattr(proc_tree, "_records", None)
    monkeypatch.setattr(proc_tree, "_server", None)
    monkeypatch.setattr(proc_tree, "_recorded", {})
    monkeypatch.setattr(proc_tree, "_ending", set())
    return tmp_path / "runtime"


def _exited() -> tuple[int, str]:
    """The pid and start time of a process that has exited since."""
    process = subprocess.Popen(["/bin/sleep", "0.2"])
    started = proc_tree._start_time(process.pid)
    process.wait()
    assert started is not None
    return process.pid, started


def _record(root: Path, pid: int, started: str, server: tuple[int, str]) -> Path:
    directory = root / proc_tree.RECORDS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    return proc_tree._write_record(directory, pid, started, server)



def test_end_owned_ends_every_recorded_agents_tree(
    tmp_path: Path, runtime_root: Path, trees: list[dict[str, int]],
) -> None:
    async def _run() -> None:
        await proc_tree.sweep(runtime_root)
        processes = []
        for number in range(2):
            root = tmp_path / str(number)
            root.mkdir()
            script = root / "agent.py"
            script.write_text(_SPAWN_TREE + "sys.stdin.read()\n", encoding="utf-8")
            process = await proc_tree.spawn(sys.executable, str(script), cwd=root, stdin=asyncio.subprocess.PIPE)
            processes.append(process)
            await _started(root, trees)
        await proc_tree.end_owned(deadline=5)
        await asyncio.wait_for(asyncio.gather(*(process.wait() for process in processes)), 2)
        assert _running([pid for tree in trees for pid in tree.values()]) == []

    asyncio.run(_run())


@pytest.mark.parametrize("attempt", range(20))
def test_fenced_end_waits_for_inflight_spawns(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch, attempt: int,
) -> None:
    async def run() -> None:
        await proc_tree.sweep(runtime_root)
        created, release = asyncio.Event(), asyncio.Event()
        processes = []
        real_create = proc_tree._start_process

        async def create(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await real_create(*args, **kwargs)
            processes.append(process)
            if len(processes) == 4:
                created.set()
            await release.wait()  # A real process exists, but spawn has not recorded it yet.
            return process

        monkeypatch.setattr(proc_tree, "_start_process", create)
        spawns = [asyncio.create_task(proc_tree.spawn("/bin/sleep", "60")) for _ in range(4)]
        ending = None
        try:
            await asyncio.wait_for(created.wait(), 5)
            assert _running([p.pid for p in processes], settle=0) == [p.pid for p in processes]
            assert not proc_tree._recorded
            proc_tree.fence_spawns()
            ending = asyncio.create_task(proc_tree.end_owned(deadline=5))
            await asyncio.sleep(0)
            assert not ending.done(), "cleanup must wait for the unrecorded spawns"
            release.set()
            assert set(await asyncio.gather(*spawns)) == set(processes)
            await ending
            await asyncio.wait_for(asyncio.gather(*(p.wait() for p in processes)), 2)
            assert _running([p.pid for p in processes], settle=0) == []
            await asyncio.gather(*proc_tree._forgetting)
            assert not proc_tree._owned
            assert not proc_tree._spawning
        finally:
            release.set()
            await asyncio.gather(*spawns, return_exceptions=True)
            if ending is not None:
                await ending
            for process in processes:
                if process.returncode is None:
                    process.kill()
                await process.wait()

    asyncio.run(asyncio.wait_for(run(), 12))


def test_fenced_spawn_starts_no_process(monkeypatch: pytest.MonkeyPatch) -> None:
    async def create(*args: Any, **kwargs: Any) -> None:
        pytest.fail("fenced spawn reached process creation")

    monkeypatch.setattr(proc_tree, "_start_process", create)

    async def run() -> None:
        proc_tree.fence_spawns()
        with pytest.raises(RuntimeError, match="^the control plane lost its lock; no new agents$"):
            await proc_tree.spawn("/bin/sleep", "60")

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["start_time", "record_write", "no_sweep"])
def test_fenced_end_reaches_agents_without_records(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    async def run() -> None:
        if failure != "no_sweep":
            await proc_tree.sweep(runtime_root)
        if failure == "start_time":
            monkeypatch.setattr(proc_tree, "_start_time", lambda _: None)
        elif failure == "record_write":
            def write(*args: Any, **kwargs: Any) -> Path:
                raise OSError("record storage is unavailable")
            monkeypatch.setattr(proc_tree, "_write_record", write)
        process = await proc_tree.spawn("/bin/sleep", "60")
        try:
            assert process.pid not in proc_tree._recorded
            assert _running([process.pid], settle=0) == [process.pid]
            proc_tree.fence_spawns()
            await proc_tree.end_owned(deadline=5)
            assert process.returncode == -signal.SIGTERM
            assert _running([process.pid], settle=0) == []
            await asyncio.gather(*proc_tree._forgetting)
            assert not proc_tree._owned
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_failed_spawn_does_not_hold_up_fenced_end(runtime_root: Path) -> None:
    async def run() -> None:
        with pytest.raises(FileNotFoundError):
            await proc_tree.spawn(str(runtime_root / "missing-agent"))
        proc_tree.fence_spawns()
        await proc_tree.end_owned(deadline=1)
        assert not proc_tree._spawning

    asyncio.run(asyncio.wait_for(run(), 2))


def test_cancelled_spawn_does_not_hold_up_fenced_end(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        creating = asyncio.Event()

        async def create(*args: Any, **kwargs: Any) -> None:
            creating.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(proc_tree, "_start_process", create)
        spawning = asyncio.create_task(proc_tree.spawn("/bin/sleep", "60"))
        await creating.wait()
        proc_tree.fence_spawns()
        ending = asyncio.create_task(proc_tree.end_owned(deadline=1))
        spawning.cancel()
        with pytest.raises(asyncio.CancelledError):
            await spawning
        await ending
        assert not proc_tree._spawning

    asyncio.run(asyncio.wait_for(run(), 2))


def test_end_owned_shares_its_deadline_between_spawning_and_ending(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        await proc_tree.sweep(runtime_root)
        created, release = asyncio.Event(), asyncio.Event()
        processes = []
        real_create = proc_tree._start_process
        real_wait = asyncio.wait
        real_end = proc_tree._end
        real_loop = asyncio.get_running_loop()
        # Charged to the spawn wait on the loop clock end_owned reads. Both are
        # binary-exact, so the armed timeouts equal the deadline and its remainder
        # with ==. The old wall-clock window (0.25 s .. 0.55 s, then a 2 s reap)
        # moved under load; this does not.
        deadline = 4.0
        consumed = 1.0
        clock = {"now": 1000.0}
        wait_timeouts: list[float] = []
        end_tasks: list[asyncio.Task[Any]] = []

        class _SharedDeadline:
            """The loop end_owned asked for. Only its clock is scripted."""

            def time(self) -> float:
                return clock["now"]

            def __getattr__(self, name: str) -> Any:
                return getattr(real_loop, name)

        shared_deadline = _SharedDeadline()

        async def create(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await real_create(*args, **kwargs)
            processes.append(process)
            assert await process.stdout.readline() == b"ready\n"
            created.set()
            await release.wait()  # A real process exists, but spawn has not recorded it yet.
            return process

        async def record_wait(waited: Any, *args: Any, **kwargs: Any) -> Any:
            # Recorded before the jump, so the spawn wait is the full deadline and
            # the end wait, armed after the jump, is the remainder of that same one.
            wait_timeouts.append(float(kwargs["timeout"]))
            if len(wait_timeouts) == 1:
                clock["now"] += consumed
                release.set()
            return await real_wait(waited, *args, **kwargs)

        async def record_end(process: Any, *args: Any, **kwargs: Any) -> Any:
            assert release.is_set(), "end_owned must await the in-flight spawn before ending its process"
            end_tasks.append(asyncio.current_task())  # type: ignore[arg-type]
            return await real_end(process, *args, **kwargs)

        def get_running_loop() -> _SharedDeadline:
            return shared_deadline

        monkeypatch.setattr(proc_tree, "_start_process", create)
        monkeypatch.setattr(proc_tree, "_end", record_end)
        spawning = asyncio.create_task(proc_tree.spawn(
            sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); time.sleep(60)", stdout=asyncio.subprocess.PIPE))
        try:
            await asyncio.wait_for(created.wait(), 5)
            proc_tree.fence_spawns()
            # Patched once the spawn is held, so the spawn itself still uses the real loop.
            monkeypatch.setattr(asyncio, "get_running_loop", get_running_loop)
            monkeypatch.setattr(asyncio, "wait", record_wait)
            await proc_tree.end_owned(deadline=deadline)
            # A fresh deadline on the end wait would arm 4.0 again, not the 3.0 remainder.
            assert wait_timeouts == [deadline, deadline - consumed]
            assert len(end_tasks) == 1
            process = await spawning
            # end_owned does not await an end task that is still running when the shared deadline
            # expires. Waiting for it here, instead of a fixed 2 s reap, lets the SIGKILL land
            # before the assertion; the outer guard below is the backstop.
            await asyncio.gather(*end_tasks, return_exceptions=True)
            await process.wait()
            assert process.returncode == -signal.SIGKILL
            assert _running([process.pid], settle=0) == []
        finally:
            release.set()
            await asyncio.gather(spawning, return_exceptions=True)
            for process in processes:
                if process.returncode is None:
                    process.kill()
                await process.wait()

    asyncio.run(asyncio.wait_for(run(), 10))


def test_end_owned_leaves_a_reused_pid_alone(runtime_root: Path) -> None:
    process = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    try:
        async def _run() -> None:
            await proc_tree.sweep(runtime_root)
            started = "Thu Jan 1 00:00:00 1970"
            record = _record(runtime_root, process.pid, started, proc_tree._server)
            proc_tree._recorded[process.pid] = (record, started)
            await proc_tree.end_owned(deadline=5)
            assert _running([process.pid], settle=0) == [process.pid]

        asyncio.run(_run())
    finally:
        process.kill()
        process.wait()


@pytest.mark.parametrize("entry", ["owned", "sweep"])
def test_orphan_end_kills_a_slow_child_after_its_parent_exits_on_sigterm(
    tmp_path: Path, runtime_root: Path, trees: list[dict[str, int]], monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 3)
    child = ("import os, signal, sys, time\n"
             "def stop(*_):\n    time.sleep(5)\n    sys.exit(0)\n"
             "signal.signal(signal.SIGTERM, stop)\n"
             "open('child.ready', 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    script = tmp_path / "agent.py"
    script.write_text(
        "import json, os, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', {child!r}])\n"
        "while not os.path.exists('child.ready'):\n    time.sleep(0.01)\n"
        "with open('tree.tmp', 'w') as output:\n"
        "    json.dump({'agent': os.getpid(), 'child': child.pid}, output)\n"
        "os.replace('tree.tmp', 'tree.json')\n"
        "time.sleep(60)\n", encoding="utf-8")

    async def _run() -> None:
        await proc_tree.sweep(runtime_root)
        process = await proc_tree.spawn(sys.executable, str(script), cwd=tmp_path)
        try:
            tree = await _started(tmp_path, trees)
            if entry == "owned":
                await proc_tree.end_owned(deadline=8)
            else:
                path, started = proc_tree._recorded[process.pid]
                _record(runtime_root, process.pid, started, _exited())
                monkeypatch.setattr(proc_tree, "_recorded", {})
                await proc_tree.sweep(runtime_root)
                assert not path.exists()
            await asyncio.wait_for(process.wait(), 1)
            assert process.returncode == -signal.SIGTERM
            assert _running([tree["child"]], settle=0) == []
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

    asyncio.run(asyncio.wait_for(_run(), 12))


@pytest.mark.parametrize("root_identity", [None, "replacement", "agent"], ids=["gone", "reused", "same"])
def test_orphan_end_rechecks_each_survivor_before_sigkill(
    monkeypatch: pytest.MonkeyPatch, root_identity: str | None,
) -> None:
    table = {101: (1, 101), 102: (101, 101), 103: (101, 103), 104: (101, 104)}
    starts = {101: "agent", 102: "child", 103: "reused child", 104: "moved child"}
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(proc_tree, "_snapshot", lambda: dict(table))
    monkeypatch.setattr(proc_tree, "_start_time", lambda pid: starts.get(pid))
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {pid: starts[pid] for pid in pids if pid in starts})
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0)

    original_signal = proc_tree._signal

    def signal_tree(process: Any, tree: proc_tree.Tree, sig: int) -> None:
        if sig == signal.SIGTERM:
            # Only the snapshotted child still has its original identity and group.
            if root_identity is None:
                table.pop(101)
                starts.pop(101)
            else:
                starts[101] = root_identity
            starts[103] = "replacement child"
            table[104] = (1, 105)
            table[106] = (1, 101)  # an unrelated newcomer in the old agent's group
            starts[106] = "newcomer"
        else:
            original_signal(process, tree, sig)

    def kill(pid: int, sig: int) -> None:
        signalled.append((pid, sig))
        table.pop(pid, None)

    monkeypatch.setattr(proc_tree, "_signal", signal_tree)
    monkeypatch.setattr(proc_tree.os, "kill", kill)
    monkeypatch.setattr(proc_tree.os, "killpg", lambda *_: pytest.fail("SIGKILL must recheck individual identities"))
    asyncio.run(asyncio.wait_for(proc_tree._end(proc_tree._Orphan(101, "agent"), label="agent", known={}), 3))
    assert set(signalled) == {(pid, signal.SIGKILL) for pid in ([101, 102] if root_identity == "agent" else [102])}


def test_end_owned_starts_all_agents_concurrently_and_keeps_unfinished_records(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: dict[int, str] = {}
    cancelled: set[int] = set()
    # Assigned on the loop end_owned runs on. A cancelled end that is still reaping waits here,
    # so it stays pending until this test releases it. Awaiting those tasks would not return.
    reap: asyncio.Event | None = None
    still_reaping: set[asyncio.Task[Any]] = set()

    async def slow_end(process: proc_tree._Orphan, **kwargs: Any) -> None:
        started[process.pid] = process.started
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.add(process.pid)
            task = asyncio.current_task()
            assert task is not None and reap is not None
            still_reaping.add(task)
            await reap.wait()  # A reap still running after cancellation must not hold end_owned.
            still_reaping.discard(task)

    monkeypatch.setattr(proc_tree, "_end", slow_end)

    async def _run() -> None:
        nonlocal reap
        reap = asyncio.Event()
        for pid in (101, 102):
            record = _record(runtime_root, pid, "original", (1, "server"))
            proc_tree._recorded[pid] = (record, "original")
        # 5 s only turns a hang into a failure. The pass condition is that end_owned has
        # returned while both end tasks are still waiting on reap, not an elapsed bound.
        async def end_then_snapshot() -> set[int]:
            await proc_tree.end_owned(deadline=0.05)
            return set(cancelled)  # no loop turn since end_owned returned

        assert await asyncio.wait_for(end_then_snapshot(), 5) == set()
        try:
            assert started == {101: "original", 102: "original"}
            assert all(path.exists() for path, _ in proc_tree._recorded.values())
            await asyncio.sleep(0)  # cancellation is delivered on the next loop turn
            assert cancelled == {101, 102}
            assert len(still_reaping) == 2
            assert all(not task.done() for task in still_reaping)
        finally:
            reap.set()  # also on failure, so asyncio.run can finish
        await asyncio.sleep(0)
        assert not still_reaping

    asyncio.run(_run())


def test_the_next_start_ends_the_tree_of_an_agent_whose_server_is_gone(
    tmp_path: Path, runtime_root: Path, trees: list[dict[str, int]], caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = tmp_path / "agent.py"
    script.write_text(_SPAWN_TREE + "sys.stdin.read()\n", encoding="utf-8")

    async def _run() -> tuple[dict[str, int], Path]:
        await proc_tree.sweep(runtime_root)  # this server records its agents from here on
        process = await proc_tree.spawn(sys.executable, str(script), cwd=tmp_path, stdin=asyncio.subprocess.PIPE)
        tree = await _started(tmp_path, trees)
        record = runtime_root / proc_tree.RECORDS_DIR / f"{process.pid}.json"
        # The server that started it crashed: the next one finds the agent still running.
        saved = json.loads(record.read_text())
        assert (saved["pid"], saved["started"]) == (process.pid, proc_tree._start_time(process.pid))
        _record(runtime_root, process.pid, saved["started"], _exited())
        monkeypatch.setattr(proc_tree, "_recorded", {})  # a new server has no in-memory records of the old one's agents
        await proc_tree.sweep(runtime_root)
        await asyncio.wait_for(process.wait(), 10)
        return tree, record

    caplog.set_level(logging.INFO, logger=proc_tree.__name__)
    tree, record = asyncio.run(_run())
    assert _running(list(tree.values())) == []
    assert not record.exists()
    assert _ended_line(caplog).endswith(": 4 found, 4 exited on SIGTERM, 0 killed")


@pytest.mark.parametrize("server", ["gone", "running"])
def test_the_sweep_leaves_a_reused_pid_and_another_running_servers_agent_alone(
    runtime_root: Path, server: str,
) -> None:
    # A live process recorded with another start time is not the agent the record names: its pid was reused.
    reused = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    other_server = subprocess.Popen(["/bin/sleep", "30"])
    agent = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    try:
        owner = _exited() if server == "gone" else (other_server.pid, proc_tree._start_time(other_server.pid))
        records = [_record(runtime_root, reused.pid, "Thu Jan 1 00:00:00 1970", owner),
                   _record(runtime_root, agent.pid, str(proc_tree._start_time(agent.pid)), owner)]
        asyncio.run(proc_tree.sweep(runtime_root))
        assert _running([reused.pid], settle=0) == [reused.pid]
        if server == "running":  # a server still running on this runtime root keeps its agents and records
            assert _running([agent.pid], settle=0) == [agent.pid]
            assert all(record.exists() for record in records)
        else:
            assert _running([agent.pid]) == []
            assert not any(record.exists() for record in records)
    finally:
        for process in (reused, other_server, agent):
            process.kill()
            process.wait()


def test_the_sweep_drops_records_of_agents_that_exited(runtime_root: Path) -> None:
    pid, started = _exited()
    record = _record(runtime_root, pid, started, _exited())
    asyncio.run(proc_tree.sweep(runtime_root))
    assert not record.exists()


def test_the_sweep_leaves_a_reused_pid_in_a_recorded_tree_alone(runtime_root: Path) -> None:
    reused = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    try:
        pid, started = _exited()
        record = _record(runtime_root, pid, started, _exited())
        saved = json.loads(record.read_text())
        saved["tree"] = [{"pid": reused.pid, "started": "Thu Jan 1 00:00:00 1970"}]
        record.write_text(json.dumps(saved))
        asyncio.run(proc_tree.sweep(runtime_root))
        assert _running([reused.pid], settle=0) == [reused.pid]
        assert not record.exists()
    finally:
        reused.kill()
        reused.wait()


def test_an_end_cut_short_leaves_the_rest_of_the_tree_for_the_next_start(
    tmp_path: Path, runtime_root: Path, trees: list[dict[str, int]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = tmp_path / "agent.py"
    script.write_text(_SPAWN_TREE + "sys.stdin.read()\n", encoding="utf-8")

    async def _run() -> None:
        await proc_tree.sweep(runtime_root)
        process = await proc_tree.spawn(
            sys.executable, str(script), cwd=tmp_path, stdin=asyncio.subprocess.PIPE,
            env={**os.environ, "TRAP_TERM": "1"})
        tree = await _started(tmp_path, trees)
        record = runtime_root / proc_tree.RECORDS_DIR / f"{process.pid}.json"
        monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 10)
        ending = asyncio.create_task(proc_tree.end(process, label="agent"))
        try:
            await asyncio.wait_for(process.wait(), 3)
            await asyncio.sleep(0.05)  # the reaper has had time to forget the agent
            assert record.exists()
            saved = json.loads(record.read_text())
            assert tree["child"] in {entry["pid"] for entry in saved["tree"]}
            saved["server_pid"], saved["server_started"] = _exited()
            record.write_text(json.dumps(saved))
            monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.5)
            await proc_tree.sweep(runtime_root)
            assert _running([tree["child"]], settle=3) == []
            assert not record.exists()
        finally:
            ending.cancel()
            await asyncio.gather(ending, return_exceptions=True)

    asyncio.run(_run())


def test_a_graceful_stop_records_the_tree_before_the_agent_exits(
    tmp_path: Path, runtime_root: Path, trees: list[dict[str, int]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = fake_claude(tmp_path / "claude", _RESIDENT_AGENT)

    async def _run() -> None:
        await proc_tree.sweep(runtime_root)
        session = ResidentClaude(label="manager")
        await session.start([claude], cwd=str(tmp_path), signature=None, env={**os.environ, "TRAP_TERM": "1"})

        async def on_event(event: dict[str, Any]) -> None:
            pass

        await session.run_turn("hello", on_event)
        tree = await _started(tmp_path, trees)
        record = runtime_root / proc_tree.RECORDS_DIR / f"{tree['agent']}.json"
        monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 10)
        stopping = asyncio.create_task(session.stop())
        try:
            for _ in range(300):
                if not _running([tree["agent"]], settle=0):
                    break
                await asyncio.sleep(0.01)
            assert _running([tree["agent"]], settle=0) == []
            await asyncio.sleep(0.05)  # the reaper has had time to forget the agent
            assert record.exists()
            saved = json.loads(record.read_text())
            assert tree["child"] in {entry["pid"] for entry in saved["tree"]}
            saved["server_pid"], saved["server_started"] = _exited()
            record.write_text(json.dumps(saved))
            monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.5)
            await proc_tree.sweep(runtime_root)
            assert _running([tree["child"]], settle=3) == []
            assert not record.exists()
        finally:
            stopping.cancel()
            await asyncio.gather(stopping, return_exceptions=True)

    asyncio.run(_run())


def test_the_sweep_keeps_the_record_until_its_process_has_ended(runtime_root: Path) -> None:
    process = subprocess.Popen(["/bin/sh", "-c", 'trap "" TERM; exec sleep 30'], start_new_session=True)
    try:
        time.sleep(0.1)  # the shell has installed its trap
        started = proc_tree._start_time(process.pid)
        assert started is not None
        record = _record(runtime_root, process.pid, started, _exited())

        async def _run() -> None:
            sweeping = asyncio.create_task(proc_tree.sweep(runtime_root))
            try:
                await asyncio.sleep(0.2)
                assert not sweeping.done()
                assert record.exists()
                await sweeping
                assert not record.exists()
                assert _running([process.pid]) == []
            finally:
                sweeping.cancel()
                await asyncio.gather(sweeping, return_exceptions=True)

        asyncio.run(_run())
    finally:
        process.kill()
        process.wait()


def test_the_sweep_keeps_a_tree_when_its_start_times_cannot_be_read(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    try:
        started = proc_tree._start_time(process.pid)
        assert started is not None
        pid, agent_started = _exited()
        record = _record(runtime_root, pid, agent_started, _exited())
        saved = json.loads(record.read_text())
        saved["tree"] = [{"pid": process.pid, "started": started}]
        record.write_text(json.dumps(saved))
        monkeypatch.setattr(proc_tree, "_start_times", lambda pids: None)
        asyncio.run(proc_tree.sweep(runtime_root))
        assert record.exists()
        assert json.loads(record.read_text()) == saved
        assert _running([process.pid], settle=0) == [process.pid]
    finally:
        process.kill()
        process.wait()


def test_ending_an_orphan_rechecks_its_start_time() -> None:
    process = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    try:
        asyncio.run(proc_tree._end(
            proc_tree._Orphan(process.pid, started="Thu Jan 1 00:00:00 1970"), label="x", known={}))
        assert _running([process.pid], settle=0) == [process.pid]
    finally:
        process.kill()
        process.wait()


def test_a_record_lists_the_tree_only_while_an_end_is_ending_it(
    tmp_path: Path, runtime_root: Path, trees: list[dict[str, int]],
) -> None:
    script = tmp_path / "agent.py"
    script.write_text(_SPAWN_TREE + "sys.stdin.read()\n", encoding="utf-8")

    async def _run() -> None:
        await proc_tree.sweep(runtime_root)
        process = await proc_tree.spawn(sys.executable, str(script), cwd=tmp_path, stdin=asyncio.subprocess.PIPE)
        await _started(tmp_path, trees)
        record = runtime_root / proc_tree.RECORDS_DIR / f"{process.pid}.json"
        assert "tree" not in json.loads(record.read_text())
        await proc_tree.end(process, label="agent")
        assert not record.exists()

    asyncio.run(_run())


@pytest.mark.parametrize("recordable", [True, False], ids=["recorded", "identity_unavailable"])
def test_a_reaped_agents_record_is_removed(
    tmp_path: Path, runtime_root: Path, monkeypatch: pytest.MonkeyPatch, recordable: bool,
) -> None:
    async def _run() -> tuple[bool, bool]:
        await proc_tree.sweep(runtime_root)
        if not recordable:
            # A process can exit before its start time is read. Its handle must still be returned and reaped.
            monkeypatch.setattr(proc_tree, "_start_time", lambda pid: None)
        process = await proc_tree.spawn("/bin/sleep", "0.2")
        record = runtime_root / proc_tree.RECORDS_DIR / f"{process.pid}.json"
        recorded = record.exists()
        await process.wait()
        assert process.returncode == 0
        await asyncio.gather(*proc_tree._forgetting)  # the record is removed once the process is reaped
        return recorded, record.exists()

    assert asyncio.run(_run()) == (recordable, False)


@pytest.mark.parametrize("tracked", [False, True], ids=["process", "turn_tree"])
def test_a_cancelled_end_reaps_the_agent_and_removes_its_record(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch, tracked: bool,
) -> None:
    async def _run() -> None:
        await proc_tree.sweep(runtime_root)
        process = await proc_tree.spawn(
            "/bin/sh", "-c", 'trap "" TERM; echo ready; exec sleep 60',
            stdout=asyncio.subprocess.PIPE)
        assert process.stdout is not None
        assert await asyncio.wait_for(process.stdout.readline(), 3) == b"ready\n"
        record = runtime_root / proc_tree.RECORDS_DIR / f"{process.pid}.json"
        assert record.exists()
        tree = proc_tree.track(process) if tracked else None
        signalled = asyncio.Event()
        original_signal = proc_tree._signal

        def signal_tree(agent: Any, members: Any, sig: int) -> None:
            original_signal(agent, members, sig)
            if sig == signal.SIGTERM:
                signalled.set()

        monkeypatch.setattr(proc_tree, "_signal", signal_tree)
        ending = asyncio.create_task(tree.end() if tree else proc_tree.end(process, label="agent"))
        try:
            await asyncio.wait_for(signalled.wait(), 3)
            ending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await ending
            assert process.returncode == -signal.SIGKILL
            assert not record.exists()
        finally:
            if not ending.done():
                ending.cancel()
            await asyncio.gather(ending, return_exceptions=True)
            if process.returncode is None:
                process.kill()
            await process.wait()

    asyncio.run(_run())


@pytest.mark.parametrize("preparation", ["_reused", "refresh"])
def test_cancelling_tree_preparation_removes_a_gracefully_exited_agents_record(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch, preparation: str,
) -> None:
    async def _run() -> None:
        await proc_tree.sweep(runtime_root)
        process = await proc_tree.spawn("/bin/cat", stdin=asyncio.subprocess.PIPE,
                                        stdout=asyncio.subprocess.DEVNULL)
        tree = proc_tree.track(process)
        record = runtime_root / proc_tree.RECORDS_DIR / f"{process.pid}.json"
        reached, release = asyncio.Event(), asyncio.Event()
        original = getattr(tree, preparation)

        async def paused(*args: Any, **kwargs: Any) -> Any:
            reached.set()
            await release.wait()
            return await original(*args, **kwargs)

        ending = None
        try:
            await tree.begin_end()
            assert process.stdin is not None
            process.stdin.close()
            await process.wait()
            await asyncio.gather(*proc_tree._forgetting)
            assert record.exists()  # the tree's end owns cleanup after begin_end
            monkeypatch.setattr(tree, preparation, paused)
            ending = asyncio.create_task(tree.end())
            await asyncio.wait_for(reached.wait(), 5)
            ending.cancel()
            release.set()  # a cleanup retry can finish; the first await is already cancelled
            with pytest.raises(asyncio.CancelledError):
                await ending
            assert process.returncode == 0
            assert not record.exists()
            assert process.pid not in proc_tree._ending
            assert process.pid not in proc_tree._recorded
        finally:
            release.set()
            if ending is not None:
                await asyncio.gather(ending, return_exceptions=True)
            await proc_tree.end(process, label="agent")

    asyncio.run(_run())


# --- TurnTree: a turn's tree snapshotted at spawn, refreshed, ended from the snapshot ---

_DETACHED_CHILD = (
    "import os, subprocess, sys\n"
    "g = subprocess.Popen(['/bin/sleep', '60'], start_new_session=True)\n"
    "open('grandchild.pid', 'w').write(str(g.pid))\n"
    "import time\nwhile not os.path.exists('release'):\n    time.sleep(0.01)\n"
)


async def _spawn_python(root: Path, code: str) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, cwd=root, stdin=asyncio.subprocess.PIPE, start_new_session=True)


async def _wait_file(path: Path) -> str:
    for _ in range(500):
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        await asyncio.sleep(0.01)
    raise AssertionError(f"{path} was not written")


def test_turn_tree_follows_the_original_group_after_the_agent_exits(
    tmp_path: Path, trees: list[dict[str, int]],
) -> None:
    code = ("import subprocess, sys\n"
            "sys.stdin.read()\n"
            "child = subprocess.Popen(['/bin/sleep', '60'], stdin=subprocess.DEVNULL,\n"
            "                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "open('child.pid', 'w').write(str(child.pid))\n")

    async def _run() -> None:
        process = await _spawn_python(tmp_path, code)
        pids = {"agent": process.pid}
        trees.append(pids)
        try:
            tree = proc_tree.track(process)
            assert tree.seen[process.pid] is not None
            assert process.stdin is not None
            process.stdin.close()
            await asyncio.wait_for(process.wait(), 5)
            assert process.returncode == 0
            child = pids["child"] = int(await _wait_file(tmp_path / "child.pid"))
            assert child not in tree.seen
            assert _running([child], settle=0) == [child]
            await tree.refresh(force=True)
            assert child in tree.seen
            await tree.end()
            assert _running([child]) == []
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

    asyncio.run(_run())


def test_turn_tree_ends_a_detached_grandchild_whose_parent_is_gone(tmp_path: Path) -> None:
    code = ("import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', " + repr(_DETACHED_CHILD) + "])\n"
            "child.wait()\nsys.stdin.read()\n")

    async def _run() -> tuple[int, bool, list[int]]:
        process = await _spawn_python(tmp_path, code)
        tree = proc_tree.TurnTree.track(process, label="turn")
        grandchild = int(await _wait_file(tmp_path / "grandchild.pid"))
        await tree.refresh(force=True)  # the middle child still runs
        seen = grandchild in tree.seen
        (tmp_path / "release").write_text("go")
        await asyncio.sleep(0.3)  # the middle child has exited; the grandchild is re-parented
        try:
            await tree.end()
        finally:
            for pid in _running([grandchild], settle=0):
                os.kill(pid, signal.SIGKILL)
        return grandchild, seen, _running([grandchild])

    grandchild, seen, left = asyncio.run(_run())
    assert seen
    assert left == []


def test_turn_tree_leaves_a_reused_pid_alone(tmp_path: Path) -> None:
    async def _run() -> list[int]:
        process = await _spawn_python(tmp_path, "import subprocess, time\n"
                                      "subprocess.Popen(['/bin/sleep', '60'], start_new_session=True)\nimport sys; sys.stdin.read()\n")
        tree = proc_tree.TurnTree.track(process, label="turn")
        for _ in range(100):
            await tree.refresh(force=True)
            if len(tree.seen) > 1:
                break
            await asyncio.sleep(0.05)
        (child,) = [pid for pid in tree.seen if pid != process.pid]
        tree.seen[child] = "Thu Jan 1 00:00:00 1970"
        try:
            await tree.end()
            return _running([child], settle=0)
        finally:
            for pid in _running([child], settle=0):
                os.kill(pid, signal.SIGKILL)

    assert len(asyncio.run(_run())) == 1


@pytest.mark.parametrize("root_reused", [False, True], ids=["seen_leader", "root"])
@pytest.mark.parametrize("entry", ["refresh", "ticker", "begin_end", "end"])
def test_turn_tree_leaves_a_reused_leaders_new_tree_alone(
    monkeypatch: pytest.MonkeyPatch, root_reused: bool, entry: str,
) -> None:
    class Agent:
        pid = 101
        returncode = 0

        async def wait(self) -> int:
            return 0

    reused = 101 if root_reused else 102
    table = {101: (1, 101), 102: (101, 102), 105: (102, 105), 106: (102, reused)}
    starts = {101: "agent", 102: "child", 105: "survivor", 106: "owned member"}
    signalled: set[int] = set()
    monkeypatch.setattr(proc_tree, "_snapshot", lambda: dict(table))
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {pid: starts[pid] for pid in pids if pid in starts})
    monkeypatch.setattr(proc_tree, "_start_time", lambda pid: starts.get(pid))
    monkeypatch.setattr(proc_tree.os, "kill", lambda pid, sig: signalled.add(pid))
    monkeypatch.setattr(proc_tree.os, "killpg", lambda pgid, sig: signalled.update(
        pid for pid, (_, group) in table.items() if group == pgid))
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0)

    async def _run() -> proc_tree.TurnTree:
        tree = proc_tree.TurnTree.track(Agent(), label="turn")
        await tree.refresh(force=True)
        # The old leader exited; an unrelated leader now owns its pid and has a new child and group member.
        table.clear()
        table.update({reused: (1, reused), 103: (reused, 103), 104: (1, reused),
                      105: (1, 105), 106: (1, reused)})
        starts.update({reused: "replacement", 103: "new child", 104: "new member"})
        if entry == "ticker":
            refreshed = asyncio.Event()
            original = tree.refresh

            async def refresh(**kwargs: Any) -> None:
                await original(force=True)
                refreshed.set()

            monkeypatch.setattr(tree, "refresh", refresh)
            tree.start_ticker()
            try:
                await asyncio.wait_for(refreshed.wait(), 1)
            finally:
                async with asyncio.timeout(1):
                    await tree.stop_ticker()
        elif entry == "refresh":
            await tree.refresh(force=True)
        elif entry == "begin_end":
            await tree.begin_end()
        if entry != "end":
            # A later missing identity must not undo a previous rejection.
            monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {
                pid: starts[pid] for pid in pids if pid in starts and pid != reused})
            await tree.refresh(force=True)
            # Even if a later reading resembles the original identity, a confirmed reuse stays rejected.
            starts[reused] = "agent" if root_reused else "child"
            monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {
                pid: starts[pid] for pid in pids if pid in starts})
        await tree.end()
        return tree

    tree = asyncio.run(_run())
    assert signalled == {105, 106}  # end owned survivors individually without signalling the reused group
    assert not {103, 104} & tree.seen.keys()


@pytest.mark.parametrize("lookup", ["failed", "missing", "stable"])
def test_turn_tree_checks_identity_before_expanding_an_observed_tree(
    monkeypatch: pytest.MonkeyPatch, lookup: str,
) -> None:
    class Agent:
        pid = 101
        returncode = None if lookup == "stable" else 0

        async def wait(self) -> int:
            return 0

    table = {101: (1, 101), 102: (101, 101)}
    starts = {101: "agent", 102: "detached"}
    signalled: set[int] = set()
    monkeypatch.setattr(proc_tree, "_snapshot", lambda: dict(table))
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {pid: starts[pid] for pid in pids if pid in starts})
    monkeypatch.setattr(proc_tree, "_start_time", lambda pid: starts.get(pid))

    def kill(pid: int, sig: int) -> None:
        signalled.add(pid)
        if sig == signal.SIGKILL:
            table.pop(pid, None)

    def killpg(group: int, sig: int) -> None:
        for pid, (_, pgid) in list(table.items()):
            if pgid == group:
                kill(pid, sig)

    monkeypatch.setattr(proc_tree.os, "kill", kill)
    monkeypatch.setattr(proc_tree.os, "killpg", killpg)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0)

    async def _run() -> None:
        tree = proc_tree.track(Agent())
        await tree.refresh(force=True)
        # The observed child leaves its group; a new child and group member appear at the root.
        table.update({102: (1, 102), 103: (101, 103), 104: (1, 101)})
        starts.update({103: "new child", 104: "new member"})
        if lookup == "failed":
            monkeypatch.setattr(proc_tree, "_start_times", lambda pids: None)
        elif lookup == "missing":
            starts.pop(101)
        await tree.refresh(force=True)
        assert ({103, 104} <= tree.seen.keys()) == (lookup == "stable")
        assert tree.seen[102] == "detached"
        # Restore lookup for the detached child only. An unknown root must not be expanded by end.
        if lookup == "failed":
            starts.pop(101)
            monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {
                pid: starts[pid] for pid in pids if pid in starts})
        await asyncio.wait_for(tree.end(), 1)

    asyncio.run(_run())
    assert signalled == ({101, 102, 103, 104} if lookup == "stable" else {102})


def test_turn_tree_follows_an_observed_member_after_its_group_leader_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Agent:
        pid = 101
        returncode = None

        async def wait(self) -> int:
            return 0

    table = {101: (1, 101), 102: (101, 102), 103: (102, 102)}
    starts = {101: "agent", 102: "leader", 103: "member"}
    signalled: set[int] = set()
    monkeypatch.setattr(proc_tree, "_snapshot", lambda: dict(table))
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {pid: starts[pid] for pid in pids if pid in starts})
    monkeypatch.setattr(proc_tree, "_start_time", lambda pid: starts.get(pid))
    monkeypatch.setattr(proc_tree.os, "kill", lambda pid, sig: signalled.add(pid))
    monkeypatch.setattr(proc_tree.os, "killpg", lambda group, sig: signalled.update(
        pid for pid, (_, pgid) in table.items() if pgid == group))
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0)

    async def _run() -> None:
        tree = proc_tree.track(Agent())
        # The non-root leader exits; its observed member survives with the same identity and group.
        table.pop(102)
        starts.pop(102)
        table[103] = (1, 102)
        await tree.refresh(force=True)
        # A later child in its own group must still be discovered through that member.
        table[104] = (103, 104)
        starts[104] = "new child"
        await tree.refresh(force=True)
        assert tree.seen.get(104) == "new child"
        await tree.end()

    asyncio.run(_run())
    assert signalled == {101, 103, 104}


def test_turn_tree_forgets_groups_missing_from_a_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    process = proc_tree._Orphan(101)
    table = {101: (1, 101), 102: (101, 102)}
    monkeypatch.setattr(proc_tree, "_snapshot", lambda: dict(table))
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {pid: "started" for pid in pids})

    async def _run() -> None:
        tree = proc_tree.TurnTree.track(process, label="turn")
        table.pop(102)
        await tree.refresh(force=True)
        table.update({102: (1, 102), 103: (102, 102)})
        await tree.refresh(force=True)
        assert 103 not in tree.seen

    asyncio.run(_run())


@pytest.mark.parametrize("lookup", [None, {}], ids=["failed", "missing"])
def test_turn_tree_never_recovers_ownership_from_an_unread_initial_identity(
    monkeypatch: pytest.MonkeyPatch, lookup: dict[int, str] | None,
) -> None:
    class Agent:
        pid = 101
        returncode = 0

        async def wait(self) -> int:
            return 0

    table = {101: (1, 101)}
    signalled: list[int] = []
    monkeypatch.setattr(proc_tree, "_snapshot", lambda: dict(table))
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: lookup)
    monkeypatch.setattr(proc_tree.os, "kill", lambda pid, sig: signalled.append(pid))
    monkeypatch.setattr(proc_tree.os, "killpg", lambda pgid, sig: signalled.append(pgid))
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0)

    async def _run() -> None:
        tree = proc_tree.track(Agent())
        # The first identity was never established. A later readable pid cannot prove ownership.
        table.update({102: (101, 102), 103: (1, 101)})
        monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {pid: "replacement" for pid in pids})
        await tree.refresh(force=True)
        await tree.begin_end()
        await tree.end()
        assert tree.seen == {101: None}

    asyncio.run(_run())
    assert signalled == []


@pytest.mark.parametrize("stubborn", [False, True], ids=["term", "kill"])
def test_turn_tree_with_unavailable_identity_ends_only_its_live_handle(
    monkeypatch: pytest.MonkeyPatch, stubborn: bool,
) -> None:
    signals: list[int] = []
    table = {101: (1, 101), 102: (101, 102)}

    class Agent:
        pid = 101
        returncode: int | None = None

        def send_signal(self, sig: int) -> None:
            signals.append(sig)
            if sig == signal.SIGKILL or not stubborn:
                self.returncode = -sig

        async def wait(self) -> int:
            if self.returncode is None:
                await asyncio.Event().wait()
            assert self.returncode is not None
            return self.returncode

    monkeypatch.setattr(proc_tree, "_snapshot", lambda: dict(table))
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: None)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.01)

    def unexpected_signal(target: int, sig: int) -> None:
        pytest.fail(f"unknown ownership must not signal pid/group {target}")

    monkeypatch.setattr(proc_tree.os, "kill", unexpected_signal)
    monkeypatch.setattr(proc_tree.os, "killpg", unexpected_signal)

    async def _run() -> None:
        agent = Agent()
        tree = proc_tree.track(agent)
        await asyncio.wait_for(tree.end(), 1)
        assert agent.returncode is not None

    asyncio.run(_run())
    assert signals == [signal.SIGTERM, *([signal.SIGKILL] if stubborn else [])]


def test_turn_tree_ticker_picks_up_a_child_started_between_events(tmp_path: Path) -> None:
    code = ("import subprocess, sys\nsys.stdin.readline()\n"
            "c = subprocess.Popen(['/bin/sleep', '60'])\nopen('c.pid', 'w').write(str(c.pid))\nsys.stdin.read()\n")

    async def _run() -> bool:
        process = await _spawn_python(tmp_path, code)
        tree = proc_tree.TurnTree.track(process, label="turn")
        tree.start_ticker(interval=0.05)
        process.stdin.write(b"\n")  # type: ignore[union-attr]
        child = int(await _wait_file(tmp_path / "c.pid"))
        try:
            for _ in range(100):
                if child in tree.seen:
                    return True
                await asyncio.sleep(0.05)
            return False
        finally:
            await tree.stop_ticker()
            await tree.end()
            for pid in _running([child], settle=0):
                os.kill(pid, signal.SIGKILL)

    assert asyncio.run(_run())


def test_stop_ticker_cancels_again_and_keeps_a_ticker_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ticker that drops the first cancel still ends, and its own error is not raised."""
    monkeypatch.setattr(proc_tree, "_TICKER_STOP_AGAIN_SEC", 0.05)

    async def run() -> None:
        started = asyncio.Event()

        async def loses_the_first_cancel() -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.Event().wait()

        tree = SimpleNamespace(_ticker=asyncio.create_task(loses_the_first_cancel()))
        await started.wait()
        await asyncio.wait_for(proc_tree.TurnTree.stop_ticker(tree), 1)
        assert tree._ticker is None

        async def broken() -> None:
            raise RuntimeError("ticker broke")

        failed = asyncio.create_task(broken())
        await asyncio.wait({failed})
        tree._ticker = failed
        await proc_tree.TurnTree.stop_ticker(tree)
        error = failed.exception()
        assert isinstance(error, RuntimeError)

    asyncio.run(asyncio.wait_for(run(), 2))


def test_cancelling_a_refresh_does_not_lose_new_descendants(monkeypatch: pytest.MonkeyPatch) -> None:
    class Agent:
        pid = 101
        returncode = None

        def send_signal(self, sig: int) -> None:
            # Once the table no longer has the agent, its group is unknown and it is signalled directly.
            signalled.add(self.pid)

        async def wait(self) -> int:
            return 0

    agent = Agent()
    table = {101: (1, 101)}
    starts = {101: "agent", 102: "command", 103: "grandchild"}
    signalled: set[int] = set()
    monkeypatch.setattr(proc_tree, "_snapshot", lambda: dict(table))
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {pid: starts[pid] for pid in pids if pid in table})
    monkeypatch.setattr(proc_tree, "_start_time", lambda pid: starts.get(pid) if pid in table else None)
    # A real process may have the same pid as this synthetic agent, especially on Linux.
    monkeypatch.setattr(proc_tree.os, "getpgid", lambda pid: pytest.fail("must not probe a synthetic pid"))

    async def _run() -> None:
        exited = asyncio.Event()

        def killpg(group: int, sig: int) -> None:
            for pid, (_, pgid) in list(table.items()):
                if pgid == group:
                    signalled.add(pid)
                    table.pop(pid)
                    if pid == agent.pid:
                        agent.returncode = -sig
            if not table:
                exited.set()

        monkeypatch.setattr(proc_tree.os, "killpg", killpg)
        tree = proc_tree.track(agent)
        strays = tree._strays

        async def after_exit(exclude: frozenset[int]) -> list[Any]:
            # Exercise discovery after group cleanup: identity lookups must no longer list the dead children.
            await exited.wait()
            return await strays(exclude)

        monkeypatch.setattr(tree, "_strays", after_exit)
        table.update({102: (101, 102), 103: (102, 102)})
        reached = asyncio.Event()
        to_thread = asyncio.to_thread

        async def paused(func: Any, *args: Any, **kwargs: Any) -> Any:
            if func is proc_tree._start_times and 102 in args[0]:
                reached.set()
                await asyncio.Event().wait()
            return await to_thread(func, *args, **kwargs)

        monkeypatch.setattr(asyncio, "to_thread", paused)
        refreshing = asyncio.create_task(tree.refresh(force=True))
        try:
            await asyncio.wait_for(reached.wait(), 3)
        finally:
            refreshing.cancel()
            await asyncio.gather(refreshing, return_exceptions=True)
            monkeypatch.setattr(asyncio, "to_thread", to_thread)
        await asyncio.wait_for(tree.end(), 3)

    asyncio.run(_run())
    assert signalled == {101, 102, 103}
    assert table == {}


def test_turn_tree_end_returns_within_a_bound_when_the_agent_is_never_reaped() -> None:
    sleeper = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)

    class _Stuck:
        pid = sleeper.pid
        returncode = None

        def send_signal(self, sig: int) -> None:
            sleeper.send_signal(sig)

        async def wait(self) -> int:
            await asyncio.Event().wait()
            return 0

    async def _run() -> float:
        tree = proc_tree.TurnTree.track(_Stuck(), label="turn")
        began = time.monotonic()
        await tree.end()
        return time.monotonic() - began

    try:
        took = asyncio.run(_run())
    finally:
        sleeper.kill()
        sleeper.wait()
    assert took < proc_tree.REAP_SEC + proc_tree.TERM_GRACE_SEC + 1


# A child of the agent's group, seen by a refresh, that then leaves the group (setsid) while its parent exits:
# nothing but the snapshot (its pid and start time) links it to the turn any more.
_LEAVES_THE_GROUP = (
    "import os, time\n"
    "open('child.pid', 'w').write(str(os.getpid()))\n"
    "while not os.path.exists('setsid'):\n    time.sleep(0.01)\n"
    "os.setsid()\nopen('moved', 'w').write('1')\ntime.sleep(60)\n"
)
_MIDDLE = (
    "import os, subprocess, sys, time\n"
    "subprocess.Popen([sys.executable, '-c', " + repr(_LEAVES_THE_GROUP) + "])\n"
    "while not os.path.exists('moved'):\n    time.sleep(0.01)\n"
)


async def _child_that_leaves_its_group(tmp_path: Path, tree: proc_tree.TurnTree) -> int:
    child = int(await _wait_file(tmp_path / "child.pid"))
    await tree.refresh(force=True)  # seen while still in the agent's group
    assert child in tree.seen and tree.seen[child] is not None
    (tmp_path / "setsid").write_text("go")
    await _wait_file(tmp_path / "moved")
    await asyncio.sleep(0.3)  # the middle process has exited: the child is re-parented, in a group of its own
    return child


def test_turn_tree_end_ends_a_seen_child_that_left_the_group(tmp_path: Path) -> None:
    code = ("import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', " + repr(_MIDDLE) + "]).wait()\nsys.stdin.read()\n")

    async def _run() -> list[int]:
        process = await _spawn_python(tmp_path, code)
        tree = proc_tree.TurnTree.track(process, label="turn")
        child = await _child_that_leaves_its_group(tmp_path, tree)
        try:
            await tree.end()
            return _running([child])
        finally:
            for pid in _running([child], settle=0):
                os.kill(pid, signal.SIGKILL)

    assert asyncio.run(_run()) == []


def test_sweep_leaves_unrecorded_process_in_its_own_session(tmp_path: Path) -> None:
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        assert process.pid == os.getpgid(process.pid)
        assert proc_tree._start_time(process.pid) is not None
        asyncio.run(proc_tree.sweep(tmp_path))
        assert process.poll() is None
        assert not list((tmp_path / proc_tree.RECORDS_DIR).glob("*.json"))
    finally:
        process.kill()
        process.wait(timeout=2)


# --- Records are replaced atomically ---


def test_a_record_is_never_seen_empty_or_partial_while_it_is_rewritten(tmp_path: Path) -> None:
    directory = tmp_path / "records"
    directory.mkdir()
    tree = {1000 + i: f"started {i}" for i in range(200)}  # big enough that a plain write is not one chunk
    stop = threading.Event()
    failures: list[str] = []

    def _writer() -> None:
        while not stop.is_set():
            proc_tree._write_record(directory, 4242, "s", (1, "x"), tree=tree)

    def _reader(path: Path) -> None:
        while not stop.is_set():
            try:
                text = path.read_text()
            except FileNotFoundError:
                continue
            try:
                assert len(json.loads(text)["tree"]) == len(tree)
            except Exception as error:  # noqa: BLE001 - collected, asserted in the test body
                failures.append(f"{type(error).__name__}: {text[:40]!r}")
                return

    path = proc_tree._write_record(directory, 4242, "s", (1, "x"), tree=tree)
    threads = [threading.Thread(target=_writer), threading.Thread(target=_reader, args=(path,))]
    for thread in threads:
        thread.start()
    time.sleep(1.0)
    stop.set()
    for thread in threads:
        thread.join()
    assert failures == []
    assert [p.name for p in directory.iterdir()] == ["4242.json"]  # no temp file is left


def test_a_failed_record_write_leaves_no_temp_file_and_keeps_the_old_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = proc_tree._write_record(tmp_path, 7, "s", (1, "x"))
    before = path.read_text()

    def _boom(src: Any, dst: Any) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(proc_tree.os, "replace", _boom)
    with pytest.raises(OSError):
        proc_tree._write_record(tmp_path, 7, "s2", (1, "x"))
    assert path.read_text() == before
    assert [p.name for p in tmp_path.iterdir()] == ["7.json"]


def test_the_sweep_keeps_a_record_that_is_being_rewritten(
    runtime_root: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(proc_tree, "_REREAD_DELAY_SEC", 0.01)
    other_server = subprocess.Popen(["/bin/sleep", "30"])  # another server on this runtime root, still running
    try:
        started = proc_tree._start_time(other_server.pid)
        assert started is not None
        pid, agent_started = _exited()
        path = _record(runtime_root, pid, agent_started, (other_server.pid, started))
        complete = path.read_text()
        real_parse = proc_tree._parse_record
        reads: list[Path] = []

        def _first_read_sees_a_truncated_file(target: Path) -> dict[str, Any] | None:
            reads.append(target)
            return None if len(reads) == 1 else real_parse(target)  # a writer had truncated it; it is whole again

        monkeypatch.setattr(proc_tree, "_parse_record", _first_read_sees_a_truncated_file)
        asyncio.run(proc_tree.sweep(runtime_root))
        assert len(reads) == 2
        assert path.read_text() == complete  # its server runs, so the record is left alone, not deleted
    finally:
        other_server.kill()
        other_server.wait()


def test_the_sweep_still_removes_a_record_that_stays_corrupt(runtime_root: Path) -> None:
    directory = runtime_root / proc_tree.RECORDS_DIR
    directory.mkdir(parents=True)
    corrupt = directory / "99.json"
    corrupt.write_text("{not json")
    asyncio.run(proc_tree.sweep(runtime_root))
    assert not corrupt.exists()


def test_a_rewrite_keeps_the_mode_of_the_existing_record(tmp_path: Path) -> None:
    path = proc_tree._write_record(tmp_path, 7, "s", (1, "x"))
    os.chmod(path, 0o600)
    proc_tree._write_record(tmp_path, 7, "s2", (1, "x"))
    assert json.loads(path.read_text())["started"] == "s2"
    assert path.stat().st_mode & 0o7777 == 0o600


def test_a_rewrite_keeps_the_owner_and_group_of_the_existing_record(tmp_path: Path) -> None:
    path = proc_tree._write_record(tmp_path, 7, "s", (1, "x"))
    before = path.stat()
    proc_tree._write_record(tmp_path, 7, "s2", (1, "x"))
    after = path.stat()
    assert json.loads(path.read_text())["started"] == "s2"
    assert (after.st_uid, after.st_gid) == (before.st_uid, before.st_gid)


def test_a_rewrite_sets_the_original_owner_when_the_temp_file_has_another_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = proc_tree._write_record(tmp_path, 7, "s", (1, "x"))
    real_stat = os.stat
    original = real_stat(path)
    fake_original = SimpleNamespace(st_mode=original.st_mode, st_uid=original.st_uid + 1000, st_gid=original.st_gid + 1000)
    chowned: list[tuple[int, int]] = []
    monkeypatch.setattr(proc_tree.os, "stat", lambda p, *a, **k: fake_original if Path(p) == path else real_stat(p, *a, **k))
    monkeypatch.setattr(proc_tree.os, "fchown", lambda fd, uid, gid: chowned.append((uid, gid)))
    proc_tree._write_record(tmp_path, 7, "s2", (1, "x"))
    assert chowned == [(fake_original.st_uid, fake_original.st_gid)]
    assert json.loads(path.read_text())["started"] == "s2"


def test_a_record_is_rewritten_in_place_when_its_owner_cannot_be_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    path = proc_tree._write_record(tmp_path, 7, "s", (1, "x"))
    real_stat = os.stat
    inode = real_stat(path).st_ino
    original = real_stat(path)
    fake_original = SimpleNamespace(st_mode=original.st_mode, st_uid=original.st_uid + 1000, st_gid=original.st_gid)

    def _refuse(fd: int, uid: int, gid: int) -> None:
        raise PermissionError("not permitted")

    monkeypatch.setattr(proc_tree.os, "stat", lambda p, *a, **k: fake_original if Path(p) == path else real_stat(p, *a, **k))
    monkeypatch.setattr(proc_tree.os, "fchown", _refuse)
    with caplog.at_level(logging.WARNING, logger=proc_tree.logger.name):
        proc_tree._write_record(tmp_path, 7, "s2", (1, "x"))
    assert real_stat(path).st_ino == inode  # same inode: written in place, the owner stays
    assert json.loads(path.read_text())["started"] == "s2"
    assert [p.name for p in tmp_path.iterdir()] == ["7.json"]
    assert [r for r in caplog.records if str(path) in r.getMessage()]


def test_a_new_record_gets_the_mode_a_plain_write_would(tmp_path: Path) -> None:
    old_umask = os.umask(0o022)
    try:
        path = proc_tree._write_record(tmp_path, 8, "s", (1, "x"))
    finally:
        os.umask(old_umask)
    assert path.stat().st_mode & 0o7777 == 0o644


def test_the_sweep_removes_only_stale_temp_files(runtime_root: Path) -> None:
    directory = runtime_root / proc_tree.RECORDS_DIR
    directory.mkdir(parents=True)
    stale = directory / ".5.json.1.2.abc.tmp"
    fresh = directory / ".6.json.1.2.def.tmp"
    stale.write_text("{")
    fresh.write_text("{")
    old = time.time() - proc_tree._STALE_TMP_SEC - 60
    os.utime(stale, (old, old))
    asyncio.run(proc_tree.sweep(runtime_root))
    assert not stale.exists()
    assert fresh.exists()  # a live writer's temp file


def test_offloaded_track_runs_off_loop_and_preserves_return_and_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents import acceptance_sandbox

    real_track = proc_tree.track

    async def run_probe_offload() -> None:
        loop_thread = threading.get_ident()
        track_threads: list[int] = []

        def tracked(process: Any, *, label: str = "agent") -> proc_tree.TurnTree:
            track_threads.append(threading.get_ident())
            return real_track(process, label=label)

        monkeypatch.setattr(proc_tree, "track", tracked)
        result = await acceptance_sandbox._run_probe(
            (sys.executable, "-c", "print('probe-ok')"), tmp_path, os.environ,
        )
        assert result == (0, b"probe-ok\n")
        assert len(track_threads) == 1
        assert track_threads[0] != loop_thread

    async def run_cancel_during_track() -> None:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        spawned: list[asyncio.subprocess.Process] = []
        real_spawn = proc_tree.spawn

        async def remember_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await real_spawn(*args, **kwargs)
            spawned.append(process)
            return process

        def blocking_track(process: Any, *, label: str = "agent") -> proc_tree.TurnTree:
            loop.call_soon_threadsafe(entered.set)
            release.wait(timeout=5.0)
            return real_track(process, label=label)

        monkeypatch.setattr(proc_tree, "spawn", remember_spawn)
        monkeypatch.setattr(proc_tree, "track", blocking_track)
        resident = ResidentClaude(label="cancel-track-test")
        task = asyncio.create_task(
            resident.start(["/bin/sleep", "30"], cwd=str(tmp_path), signature=("sig",)),
        )
        try:
            async with asyncio.timeout(5.0):
                await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert len(spawned) == 1
            assert spawned[0].returncode is not None
            assert resident._process is None
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            for process in spawned:
                if process.returncode is None:
                    process.kill()
                await process.wait()

    asyncio.run(run_probe_offload())
    asyncio.run(run_cancel_during_track())


def _tick_tasks() -> list[asyncio.Task[Any]]:
    return [
        task for task in asyncio.all_tasks()
        if not task.done() and task.get_coro().cr_code.co_name == "_tick"
    ]


def test_concurrent_stop_during_offloaded_track_does_not_leak_ticker_for_resident_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_track = proc_tree.track
    real_spawn = proc_tree.spawn

    async def run() -> None:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        spawned: list[asyncio.subprocess.Process] = []
        created_trees: list[proc_tree.TurnTree] = []

        async def remember_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await real_spawn(*args, **kwargs)
            spawned.append(process)
            return process

        def blocking_track(process: Any, *, label: str = "agent") -> proc_tree.TurnTree:
            loop.call_soon_threadsafe(entered.set)
            release.wait(timeout=5.0)
            tree = real_track(process, label=label)
            created_trees.append(tree)
            return tree

        monkeypatch.setattr(proc_tree, "spawn", remember_spawn)
        monkeypatch.setattr(proc_tree, "track", blocking_track)
        resident = ResidentClaude(label="concurrent-stop-claude")
        start_task = asyncio.create_task(
            resident.start(["/bin/sleep", "30"], cwd=str(tmp_path), signature=("sig",)),
        )
        try:
            async with asyncio.timeout(5.0):
                await entered.wait()
            await resident.stop(kill=True)
            release.set()
            with pytest.raises(RuntimeError, match="stopped while starting"):
                await start_task
            assert resident._process is None
            assert resident._tree is None
            assert len(spawned) == 1 and spawned[0].returncode is not None
            assert len(created_trees) == 1 and created_trees[0]._ticker is None
            assert _tick_tasks() == []

            # Also verify stop() stops an orphaned tree ticker even when _process is already None.
            orphan_proc = await real_spawn("/bin/sleep", "30")
            spawned.append(orphan_proc)
            orphan_tree = real_track(orphan_proc, label="orphan-tree")
            orphan_tree.start_ticker()
            resident._tree = orphan_tree
            resident._process = None
            await resident.stop(kill=True)
            assert resident._tree is None
            assert orphan_tree._ticker is None
            assert orphan_proc.returncode is not None
            assert _tick_tasks() == []
        finally:
            release.set()
            await asyncio.gather(start_task, return_exceptions=True)
            for process in spawned:
                if process.returncode is None:
                    process.kill()
                await process.wait()

    asyncio.run(run())


def test_concurrent_stop_during_offloaded_track_does_not_leak_ticker_for_grok_acp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents.runtimes import grok_acp

    real_track = proc_tree.track
    real_spawn = proc_tree.spawn

    async def run() -> None:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        spawned: list[asyncio.subprocess.Process] = []
        created_trees: list[proc_tree.TurnTree] = []

        async def remember_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await real_spawn(*args, **kwargs)
            spawned.append(process)
            return process

        def blocking_track(process: Any, *, label: str = "agent") -> proc_tree.TurnTree:
            loop.call_soon_threadsafe(entered.set)
            release.wait(timeout=5.0)
            tree = real_track(process, label=label)
            created_trees.append(tree)
            return tree

        monkeypatch.setattr(proc_tree, "spawn", remember_spawn)
        monkeypatch.setattr(proc_tree, "track", blocking_track)
        monkeypatch.setattr(grok_acp, "acp_argv", lambda launch, home, profile: ["/bin/sleep", "30"])
        session = grok_acp.AcpGrok(label="concurrent-stop-grok")
        session._launch = SimpleNamespace(tools=(), agent=None)  # type: ignore[assignment]
        session._cwd = str(tmp_path)
        monkeypatch.setattr(session, "_home", lambda: tmp_path)
        monkeypatch.setattr(session, "_prepare_home", lambda home: None)

        spawn_task = asyncio.create_task(session._spawn())
        try:
            async with asyncio.timeout(5.0):
                await entered.wait()
            await session.stop()
            release.set()
            with pytest.raises(ConnectionError, match="ended while starting"):
                await spawn_task
            assert session._process is None
            assert session._tree is None
            assert len(spawned) == 1 and spawned[0].returncode is not None
            assert len(created_trees) == 1 and created_trees[0]._ticker is None
            assert _tick_tasks() == []

            # Also verify _end_process() stops an orphaned tree ticker even when _process is already None.
            orphan_proc = await real_spawn("/bin/sleep", "30")
            spawned.append(orphan_proc)
            orphan_tree = real_track(orphan_proc, label="orphan-grok-tree")
            orphan_tree.start_ticker()
            session._tree = orphan_tree
            session._process = None
            await session._end_process()
            assert session._tree is None
            assert orphan_tree._ticker is None
            assert orphan_proc.returncode is not None
            assert _tick_tasks() == []
        finally:
            release.set()
            await asyncio.gather(spawn_task, return_exceptions=True)
            for process in spawned:
                if process.returncode is None:
                    process.kill()
                await process.wait()

    asyncio.run(run())


def test_concurrent_stop_during_offloaded_track_does_not_leak_ticker_for_per_turn_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents.claude_cli import Usage
    from looper.agents.runtimes import StopMethod
    from looper.agents.runtimes.per_turn import PerTurnSession

    class _StubPerTurnSession(PerTurnSession):
        runtime_label = "Stub"

        def _split(self, command: list[str]) -> tuple[list[str], str | None, str]:
            return list(command), None, "/bin/sleep"

        def _turn_argv(self) -> list[str]:
            return ["/bin/sleep", "30"]

        def _stream(self) -> Any:
            return SimpleNamespace(translate=lambda _line: [])

        def turn_usage(self, result_event: dict[str, Any] | None) -> Usage:
            return Usage()

    real_track = proc_tree.track
    real_spawn = proc_tree.spawn

    async def run() -> None:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()
        spawned: list[asyncio.subprocess.Process] = []
        created_trees: list[proc_tree.TurnTree] = []

        async def remember_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await real_spawn(*args, **kwargs)
            spawned.append(process)
            return process

        def blocking_track(process: Any, *, label: str = "agent") -> proc_tree.TurnTree:
            loop.call_soon_threadsafe(entered.set)
            release.wait(timeout=5.0)
            tree = real_track(process, label=label)
            created_trees.append(tree)
            return tree

        monkeypatch.setattr(proc_tree, "spawn", remember_spawn)
        monkeypatch.setattr(proc_tree, "track", blocking_track)
        session = _StubPerTurnSession(label="concurrent-stop-per-turn")
        await session.start(["/bin/sleep", "30"], cwd=str(tmp_path), signature=("sig",))

        async def on_event(_event: dict[str, Any]) -> None:
            pass

        turn_task = asyncio.create_task(session.run_turn("hello", on_event))
        try:
            async with asyncio.timeout(5.0):
                await entered.wait()
            await session.stop()
            release.set()
            turn = await turn_task
            assert turn.stopped is StopMethod.KILL
            assert turn.prompt_sent is False
            assert session._process is None
            assert session._tree is None
            assert len(spawned) == 1 and spawned[0].returncode is not None
            assert len(created_trees) == 1 and created_trees[0]._ticker is None
            assert _tick_tasks() == []
        finally:
            release.set()
            await asyncio.gather(turn_task, return_exceptions=True)
            for process in spawned:
                if process.returncode is None:
                    process.kill()
                await process.wait()

    asyncio.run(run())
