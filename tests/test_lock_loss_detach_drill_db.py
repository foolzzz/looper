"""Real-path drills: kept runs across a control plane exit that gave up its lock without proof of loss.

Each drill runs ``looper serve`` subprocesses with real keepers for a few minutes, so none runs unless it is selected
with ``-k lock_loss_drill`` (the review pool does that). The server code is unchanged; a child-only preamble makes
the lock connection's health query hang (a starved or partitioned connection), the fresh-connection holder check
not answer, and shortens the degraded window so a drill takes minutes, not tens of minutes. A holder check without
an answer keeps the server up; it exits only when a fresh connection reads that the lock is not its own.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import json
import os
import signal
import time
from unittest.mock import patch

import pytest

from evals.prompt_regression import runner
from looper.agents import keeper
from tests.db_support import DSN
from tests.test_drain_serve_db import _completed, _events, _query, _until
from tests.test_kept_adopt_serve_db import _adopted, _step
from tests.test_kept_detach_serve_db import STREAMING_CLI, _serve_pid, _start_held
from tests.test_kept_run_serve_db import _live, _records, _running, fixture

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

# The held Worker keeps printing events for as long as a drill needs.
DRILL_CLI = STREAMING_CLI.replace('(180 if variant == "restart" else 90)', '600')

# Flags are per server process (``<flag>-<pid>`` in the runtime root): two servers share that root in the split brain.
_PREAMBLE = '''
import asyncio, os, sys
from pathlib import Path
from looper.agents import control_plane, overload_recovery
_root = Path(sys.argv[2])
def _flag(name):
    return (_root / f"{name}-{os.getpid()}").exists()
control_plane.RECHECK_WINDOW_SECONDS = 10.0
control_plane.HOLDER_CHECK_TIMEOUT_SECONDS = 5.0
_fetchval = control_plane.asyncpg.Connection.fetchval
async def _health(self, query, *args, **kwargs):
    if query == control_plane._HEALTH and (_flag("slow-health") or _flag("partition")):
        await asyncio.sleep(3600)
    return await _fetchval(self, query, *args, **kwargs)
control_plane.asyncpg.Connection.fetchval = _health
# A partitioned lock connection: its end never reaches this server, which only sees queries go unanswered.
_is_closed = control_plane.asyncpg.Connection.is_closed
control_plane.asyncpg.Connection.is_closed = lambda self: False if _flag("partition") else _is_closed(self)
_listen = control_plane.asyncpg.Connection.add_termination_listener
control_plane.asyncpg.Connection.add_termination_listener = (
    lambda self, callback: _listen(self, lambda c: None if _flag("partition") else callback(c)))
_holder = control_plane._fresh_holder_pid
async def _fresh_holder_pid(dsn):
    if _flag("holder-timeout"):
        await asyncio.sleep(3600)
    return await _holder(dsn)
control_plane._fresh_holder_pid = _fresh_holder_pid
# The pool host's load is not this drill's subject: the delayed resume does not wait for it.
_wait = overload_recovery.wait_for_recovery
overload_recovery.wait_for_recovery = lambda **kwargs: _wait(load=lambda: 0.0, **kwargs)
# Evidence for a failed drill: a ``dump-<pid>`` flag prints every asyncio task's stack to the server's log.
import threading, time
_loops = []
_run_forever = asyncio.BaseEventLoop.run_forever
def _capture(self):
    _loops.append(self)
    return _run_forever(self)
asyncio.BaseEventLoop.run_forever = _capture
def _frames(coro):
    while coro is not None:
        frame = getattr(coro, "cr_frame", None) or getattr(coro, "gi_frame", None)
        if frame is not None:
            yield f"{frame.f_code.co_filename.rsplit('/', 1)[-1]}:{frame.f_lineno} {frame.f_code.co_name}"
        coro = getattr(coro, "cr_await", None) or getattr(coro, "gi_yieldfrom", None)
def _dump():
    for task in asyncio.all_tasks():
        print("TASKDUMP", task.get_name(), " -> ".join(_frames(task.get_coro())), flush=True)
def _dumper():
    while True:
        time.sleep(1)
        if _loops and _flag("dump"):
            (_root / f"dump-{os.getpid()}").unlink()
            _loops[-1].call_soon_threadsafe(_dump)
threading.Thread(target=_dumper, daemon=True).start()
'''


@pytest.fixture(autouse=True)
def _only_when_selected(request):
    if "lock_loss_drill" not in (request.config.getoption("keyword") or ""):
        pytest.skip("lock loss drills run only when selected with -k lock_loss_drill")


@contextmanager
def _drill(monkeypatch, *, same_port: bool):
    monkeypatch.setattr(runner, "_SERVE", _PREAMBLE + runner._SERVE)
    # A restart keeps its port (the adopted run's tokens name it); the split brain's two servers need two.
    pinned = patch("evals.prompt_regression.runner.free_port", return_value=runner.free_port())
    with fixture() as values, (pinned if same_port else nullcontext()):
        root, _, _, server = values
        (root / "fake.py").write_text(DRILL_CLI)
        try:
            yield values
        except AssertionError as exc:
            # The pool runs pytest with workers, which drop printed output: the failure carries the evidence.
            raise AssertionError(f"{exc}\n{_evidence(root)}") from exc


_EVIDENCE = ("kept runs at start", "adopt", "candidate", "resum", "delayed", "detach", "handed", "lock lost",
             "exiting with", "epoch", "Traceback", "Error", "error", "previous server exited", "interrupted")


def _evidence(root) -> str:
    parts = []
    for log in sorted(root.glob("*.log")):
        text = log.read_text(errors="replace").splitlines()
        lines = [line[:400] for line in text
                 if any(word in line for word in _EVIDENCE) and "/api/v1/system/status" not in line]
        parts.append(f"--- {log.name} ({len(lines)} matching lines, last 80)\n" + "\n".join(lines[-80:]))
        dumps = [line[:3000] for line in text if line.startswith("TASKDUMP")]
        parts.append(f"--- {log.name} task stacks ({len(dumps)})\n" + "\n".join(dumps[-60:]))
        tail = [line[:300] for line in text if "/api/v1/system/status" not in line]
        parts.append(f"--- {log.name} last 30 lines\n" + "\n".join(tail[-30:]))
    return "\n".join(parts)


def _dump_tasks(server, url):
    """Have the running server print its asyncio tasks' stacks into its log (see the preamble)."""
    _flag(server, "dump", _serve_pid(url)).touch()
    time.sleep(4)


def _flag(server, name: str, pid: int):
    return server["runtime_root"] / f"{name}-{pid}"


def _epoch(url) -> int:
    return int(_query(url, "SELECT value FROM system_settings WHERE key='control_plane_epoch'")[0]["value"])


def _stdout_events(path):
    lines = [json.loads(line) for line in path.read_bytes().splitlines()]
    return [event for event in lines if event["type"] not in ("usage", "stream_event")]


def _stored_events(url, record_id):
    rows = _query(url, "SELECT event FROM llm_record_events WHERE record_id=$1 ORDER BY seq", record_id)
    return [json.loads(row["event"]) for row in rows]


def test_lock_loss_drill_an_unconfirmed_exit_hands_the_run_to_the_next_start(monkeypatch):
    with _drill(monkeypatch, same_port=True) as (root, url, state, server):
        with runner.running_server(**server, log_path=root / "before.log") as api:
            task = _start_held(api, root, state)
            directory, before = next(iter(_running(server["runtime_root"]).values()))
            worker = _step(url, task)["worker_id"]
            record = _records(url, task)[0]["id"]
            _until(lambda: len((directory / keeper.STDOUT).read_bytes().splitlines()) >= 3, "stream events")
            epoch, pid = _epoch(url), _serve_pid(url)
            backend = _query(url, "SELECT pid FROM pg_stat_activity WHERE datname=current_database() "
                                  "AND application_name LIKE 'looper serve %@%'")[0]["pid"]
            # Neither the lock connection nor a fresh connection answers: ownership is unknown, so the server stays
            # up, degraded (run output paused).
            for name in ("partition", "holder-timeout"):
                _flag(server, name, pid).touch()
            _until(lambda: "ownership unknown" in (root / "before.log").read_text(), "an unanswered holder check", 90)
            time.sleep(5)
            assert _live(pid) and "lock lost" not in (root / "before.log").read_text()
            # The database ends the lock session (the partitioned lock connection never hears of it) and a fresh
            # connection answers again: no backend holds the lock, a positive read that it is not this server's.
            _flag(server, "holder-timeout", pid).unlink()
            assert _query(url, "SELECT pg_terminate_backend($1) AS ok", backend)[0]["ok"]
            _until(lambda: not _live(pid), "the unconfirmed exit", 180)
        log = (root / "before.log").read_text()
        assert "kind=unconfirmed" in log and "exiting with 75" in log
        assert "no backend holds it" in log
        assert "handed 1 kept run(s) to the next server" in log
        detached = keeper.read_json(directory / keeper.DETACH)
        assert detached["epoch"] == epoch
        assert keeper.read_json(directory / keeper.STATE)["controller_epoch"] == epoch
        assert _live(before["keeper_pid"]) and _live(before["child_pid"])
        # Everything persisted before the exit is exactly the recorded prefix: nothing past it, nothing missing.
        prefix = (directory / keeper.STDOUT).read_bytes()[:detached["consumed"]["stdout"]]
        assert prefix.endswith(b"\n")
        expected = [event for event in map(json.loads, prefix.splitlines())
                    if event["type"] not in ("usage", "stream_event")]
        assert _stored_events(url, record) == expected
        assert json.loads((server["runtime_root"] / "control-plane-exit.json").read_text())["kind"] == "unconfirmed"

        with runner.running_server(**server, log_path=root / "after.log") as api:
            try:
                status = _adopted(api)
            except AssertionError as exc:
                _dump_tasks(server, url)
                keepers = api.post("/api/v1/system/status", {})["result"].get("keepers")
                raise AssertionError(f"{exc}\nkeepers={keepers}\nstep={_step(url, task)}") from exc
            assert status["ended_at_start"] == {} and status["candidates_at_start"] == 1
            assert _step(url, task)["worker_id"] == worker
            assert keeper.read_json(directory / keeper.STATE)["child_pid"] == before["child_pid"]
            _until(lambda: len(_stdout_events(directory / keeper.STDOUT)) > len(expected) + 2,
                   "output after the adoption")
            # The run's directory goes with the finished run: a second link keeps its output file to compare.
            output = root / "stdout.kept"
            os.link(directory / keeper.STDOUT, output)
            (state / "release-s1").touch()
            _completed(api, task)
            records = _records(url, task)
            assert len(records) == 1 and records[0]["status"] == "completed", records
            # Every line the child wrote was persisted once: none missing, none duplicated.
            assert _stored_events(url, record) == _stdout_events(output)
            assert len(_events(state, "worker")) == 1
            print("system.status.keepers:", json.dumps(status, sort_keys=True))
            print("detach.json:", json.dumps(detached, sort_keys=True))


def test_lock_loss_drill_split_brain_nothing_written_late_is_believed(monkeypatch):
    with _drill(monkeypatch, same_port=False) as (root, url, state, server):
        with runner.running_server(**server, log_path=root / "a.log") as api_a:
            task = _start_held(api_a, root, state)
            directory_a, before = next(iter(_running(server["runtime_root"]).values()))
            worker_a = _step(url, task)["worker_id"]
            _until(lambda: len((directory_a / keeper.STDOUT).read_bytes().splitlines()) >= 3, "stream events")
            epoch_a, pid_a = _epoch(url), _serve_pid(url)
            backend_a = _query(url, "SELECT pid FROM pg_stat_activity WHERE datname=current_database() "
                                    "AND application_name LIKE 'looper serve %'")[0]["pid"]
            # A's lock connection is partitioned first: A degrades (writes refused, output paused) and a fresh
            # connection still shows it as the holder, so it stays up. Then it stalls and loses the lock for real.
            _flag(server, "partition", pid_a).touch()
            _until(lambda: "shows this server as the holder" in (root / "a.log").read_text(), "A degraded", 90)
            os.kill(pid_a, signal.SIGSTOP)
            try:
                assert _query(url, "SELECT pg_terminate_backend($1) AS ok", backend_a)[0]["ok"]
                with runner.running_server(**server, log_path=root / "b.log") as api_b:
                    assert _epoch(url) == epoch_a + 1
                    # B ended A's run (it had no detach record) and runs the step again with its own keeper.
                    _until(lambda: _step(url, task)["worker_id"] not in (None, worker_a), "B dispatching the step")
                    worker_b = _step(url, task)["worker_id"]
                    directory_b = server["runtime_root"] / keeper.RUNS_DIR / worker_b
                    _until(lambda: (keeper.read_json(directory_b / keeper.STATE) or {}).get("state") == "running",
                           "B's run")
                    assert not _live(before["child_pid"])
                    os.kill(pid_a, signal.SIGCONT)
                    _until(lambda: not _live(pid_a), "A's late exit", 120)
                    log_a = (root / "a.log").read_text()
                    assert "kind=unconfirmed" in log_a and "exiting with 75" in log_a
                    assert "handed 0 kept run(s) to the next server" in log_a
                    assert "superseded" in log_a  # the guard refused: the keeper is no longer A's
                    # Nothing A wrote late names a run: no detach record anywhere, B's keeper still names B.
                    assert not list((server["runtime_root"] / keeper.RUNS_DIR).glob(f"*/{keeper.DETACH}"))
                    assert keeper.read_json(directory_b / keeper.STATE)["controller_epoch"] == epoch_a + 1
                    # B's run is not lost: it keeps going under B and finishes once.
                    status = api_b.post("/api/v1/system/status", {})["result"]["keepers"]
                    assert status["attached"] == 1
                    assert _step(url, task)["worker_id"] == worker_b
                    (state / "release-s1").touch()
                    _completed(api_b, task)
                    records = _records(url, task)
                    assert [row["status"] for row in records].count("completed") == 1, records
                    print("A:", "\n".join(line for line in log_a.splitlines()
                                          if "handed" in line or "lock lost" in line))
            finally:
                if _live(pid_a):
                    os.kill(pid_a, signal.SIGCONT)
