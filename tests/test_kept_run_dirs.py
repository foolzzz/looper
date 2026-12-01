"""Startup owns leftover run directories; other retention passes leave them alone."""

import asyncio
import json
import signal
import stat
import sys
import tempfile
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import housekeeping, keeper, kept_dirs, proc_tree
from tests.leak_guard import PollingProcess, reap_group


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def tmp_path():
    # Pytest's per-test paths exceed the Unix socket path limit, even on Linux.
    with tempfile.TemporaryDirectory(prefix="looper-kept-", dir="/tmp") as directory:
        yield Path(directory)


@asynccontextmanager
async def running_keeper(runtime_root):
    directory = runtime_root / keeper.RUNS_DIR / "worker-leftover"
    directory.mkdir(parents=True, mode=0o700)
    process = PollingProcess(keeper.boot_argv(sys.executable, ROOT, directory, runtime_root, str(runtime_root),
                                              [sys.executable, "-c", "import time; time.sleep(60)"]))
    state = {}
    try:
        async with asyncio.timeout(10):
            # RUNNING is published before controller_detached finishes writing the startup state.
            while ((state := keeper.read_json(directory / keeper.STATE) or {}).get("state") != "running"
                   or state.get("controller_disconnected_at") is None):
                assert process.returncode is None, state
                await asyncio.sleep(0.03)
        yield directory, process, state
    finally:
        # Whatever happened to the test, SIGKILL the keeper's whole process group (SIGTERM is ignored by design).
        reap_group(process.pid)
        await asyncio.wait_for(process.wait(), 5)
        # Also find a child if the test failed during startup, before reading keeper.json.
        records = [keeper.read_json(path) or {} for path in
                   (runtime_root / proc_tree.RECORDS_DIR).glob("*.json")]
        records.append({"pid": state.get("child_pid"), "started": state.get("child_started")})
        for record in records:
            pid, started = record.get("pid"), record.get("started")
            if pid and started and proc_tree._start_time(pid) == started:
                await proc_tree._end(proc_tree._Orphan(pid, started), label="test cleanup", known={})
        assert not ({record.get("pid") for record in records} & set(proc_tree._snapshot()))


def test_a_live_leftover_keeper_is_ended_before_the_scan_returns(tmp_path, monkeypatch, caplog):
    async def run():
        async with running_keeper(tmp_path) as (directory, process, state):
            ended_states = []
            rmtree = kept_dirs.shutil.rmtree

            def remove(path):
                ended_states.append(keeper.read_json(path / keeper.STATE))
                rmtree(path)

            with monkeypatch.context() as patch, caplog.at_level("INFO", logger=kept_dirs.__name__):
                patch.setattr(kept_dirs.shutil, "rmtree", remove)
                scan = await kept_dirs.scan_at_start(tmp_path)
            assert scan.ended == {kept_dirs.Reason.NOT_ADOPTABLE: 1}
            assert scan.released == 0
            assert ended_states[0]["state"] == "exited"
            assert ended_states[0]["end_reason"] == "ended"
            assert await asyncio.wait_for(process.wait(), 5) == 0
            assert state["child_pid"] not in proc_tree._snapshot()
            assert not directory.exists()
            assert "kept runs at start ended=" in caplog.text

    asyncio.run(run())


@pytest.mark.parametrize("leftover", ["dead", "exited"])
def test_dead_keepers_directories_are_released(tmp_path, monkeypatch, caplog, leftover):
    async def run():
        async with running_keeper(tmp_path) as (directory, process, state):
            if leftover == "dead":
                process.kill()
                await process.wait()
                monkeypatch.setattr(proc_tree, "_records", None)
                monkeypatch.setattr(proc_tree, "_server", None)
                await proc_tree.sweep(tmp_path)
            else:
                process.send_signal(signal.SIGTERM)
                await asyncio.wait_for(process.wait(), 10)
            scan = await kept_dirs.scan_at_start(tmp_path)
            assert not scan.ended and scan.released == 1
            assert not directory.exists()
            assert state["child_pid"] not in proc_tree._snapshot()

    asyncio.run(run())


@pytest.mark.parametrize("argv", [["/usr/bin/true"], ["/nonexistent-keeper-child"]], ids=["exited", "start_failed"])
def test_exited_keeper_is_released(tmp_path, argv):
    async def run():
        directory = tmp_path / keeper.RUNS_DIR / "worker-short-lived"
        directory.mkdir(parents=True, mode=0o700)
        process = PollingProcess(keeper.boot_argv(sys.executable, ROOT, directory, tmp_path, str(tmp_path), argv))
        try:
            assert await asyncio.wait_for(process.wait(), 10) == (0 if argv == ["/usr/bin/true"] else 3)
            state = keeper.read_json(directory / keeper.STATE)
            assert state["state"] == "exited"
            if argv == ["/nonexistent-keeper-child"]:
                assert state["child_started"] is None
            assert kept_dirs.KeeperRecord.read(directory / keeper.STATE) is not None
            scan = await kept_dirs.scan_at_start(tmp_path)
            assert scan.released == 1 and not scan.ended and scan.unidentified == 0
            assert not directory.exists()
        finally:
            reap_group(process.pid)
            await asyncio.wait_for(process.wait(), 5)

    asyncio.run(run())


@pytest.mark.parametrize("missing_state", [False, True], ids=["corrupt", "missing"])
def test_unreadable_state_ends_the_keeper_and_child_from_the_spawn_record(tmp_path, missing_state):
    async def run():
        async with running_keeper(tmp_path) as (directory, process, state):
            if missing_state:
                (directory / keeper.STATE).unlink()
            else:
                (directory / keeper.STATE).write_text("invalid json")
            scan = await kept_dirs.scan_at_start(tmp_path)
            assert scan.ended == {kept_dirs.Reason.BAD_FILES: 1}
            assert scan.released == 0 and scan.unidentified == 0
            assert await asyncio.wait_for(process.wait(), 5) == 0
            assert state["child_pid"] not in proc_tree._snapshot()
            assert not directory.exists()

    asyncio.run(run())


@pytest.mark.parametrize("spawn_record", ["missing", "unbound", "other_run", "invalid_identity"])
def test_unidentifiable_keeper_is_left_for_the_next_scan(tmp_path, monkeypatch, caplog, spawn_record):
    async def run():
        async with running_keeper(tmp_path) as (directory, process, state):
            (directory / keeper.STATE).write_text("invalid json")
            path = tmp_path / proc_tree.RECORDS_DIR / f"{state['child_pid']}.json"
            record = keeper.read_json(path)
            assert record is not None
            if spawn_record == "missing":
                path.unlink()
            else:
                record.pop("run_dir", None)
                if spawn_record == "other_run":
                    record["run_dir"] = str(directory.with_name("another-run").resolve())
                elif spawn_record == "invalid_identity":
                    record["run_dir"] = str(directory.resolve())
                    record["server_pid"] = True
                keeper.write_json(path, record)

            def unexpected_signal(*args):
                pytest.fail("an unidentified keeper or child must not be signalled")

            with monkeypatch.context() as patch:
                patch.setattr(kept_dirs.os, "kill", unexpected_signal)
                patch.setattr(proc_tree.os, "killpg", unexpected_signal)
                with caplog.at_level("ERROR", logger=kept_dirs.__name__):
                    for _ in range(2):
                        scan = await kept_dirs.scan_at_start(tmp_path)
                        assert scan.unidentified == 1
                        assert not scan.ended and scan.released == 0
            assert directory.exists() and process.returncode is None
            assert state["child_pid"] in proc_tree._snapshot()
            assert (f"cannot identify the keeper of {directory}; directory left in place and will be scanned again "
                    "at the next start") in caplog.text

    asyncio.run(run())


def test_scan_ends_a_child_whose_keeper_died_after_sweep(tmp_path, monkeypatch):
    async def run():
        async with running_keeper(tmp_path) as (directory, process, state):
            monkeypatch.setattr(proc_tree, "_records", None)
            monkeypatch.setattr(proc_tree, "_server", None)
            await proc_tree.sweep(tmp_path)
            assert state["child_pid"] in proc_tree._snapshot()
            assert (tmp_path / proc_tree.RECORDS_DIR / f"{state['child_pid']}.json").exists()
            process.kill()
            await asyncio.wait_for(process.wait(), 5)
            assert state["child_pid"] in proc_tree._snapshot()
            scan = await kept_dirs.scan_at_start(tmp_path)
            assert not scan.ended and scan.released == 1 and scan.unidentified == 0
            assert state["child_pid"] not in proc_tree._snapshot()
            assert not directory.exists()

    asyncio.run(run())


@pytest.mark.parametrize("bad_state", [False, True], ids=["keeper_dead", "bad_files"])
def test_scan_does_not_signal_a_reused_child_pid(tmp_path, monkeypatch, bad_state):
    async def run():
        async with running_keeper(tmp_path) as (directory, process, state):
            process.kill()
            await asyncio.wait_for(process.wait(), 5)
            if bad_state:
                (directory / keeper.STATE).write_text("invalid json")
                path = tmp_path / proc_tree.RECORDS_DIR / f"{state['child_pid']}.json"
                record = keeper.read_json(path)
                record["started"] = "a previous process's start time"
                keeper.write_json(path, record)
            else:
                keeper.write_json(directory / keeper.STATE,
                                  {**state, "child_started": "a previous process's start time"})

            def unexpected_signal(*args):
                pytest.fail("a reused pid must not be signalled")

            with monkeypatch.context() as patch:
                patch.setattr(kept_dirs.os, "kill", unexpected_signal)
                patch.setattr(proc_tree.os, "killpg", unexpected_signal)
                scan = await kept_dirs.scan_at_start(tmp_path)
            assert scan.unidentified == 0
            assert state["child_pid"] in proc_tree._snapshot()
            assert not directory.exists()

    asyncio.run(run())


@pytest.mark.parametrize("failure_at", [1, 2])
def test_unknown_liveness_refuses_to_start(tmp_path, monkeypatch, failure_at):
    async def run():
        async with running_keeper(tmp_path) as (directory, process, _state):
            bad = directory.with_name("unreadable")
            bad.mkdir()
            starts, calls = proc_tree._start_times, 0

            def unavailable(pids):
                nonlocal calls
                calls += 1
                return None if calls >= failure_at else starts(pids)

            with monkeypatch.context() as patch:
                patch.setattr(proc_tree, "_start_times", unavailable)
                patch.setattr(kept_dirs, "asyncio", Mock(wraps=asyncio, sleep=AsyncMock()))
                with pytest.raises(OSError):
                    await kept_dirs.scan_at_start(tmp_path)
            assert directory.exists() and bad.exists()
            assert process.returncode is None

    asyncio.run(run())


@pytest.mark.parametrize("started", ["original", "reused", None])
@pytest.mark.parametrize("failures", [0, 2])
def test_startup_retries_keeper_start_times_before_deciding_liveness(tmp_path, monkeypatch, caplog,
                                                                  started, failures):
    directory = tmp_path / keeper.RUNS_DIR / "worker-leftover"
    directory.mkdir(parents=True)
    keeper.write_json(directory / keeper.STATE, dict(
        format=1, keeper_pid=123, keeper_started="original", child_pid=None, child_started=None,
        state="starting", end_reason=None, controller_epoch=None, socket=None,
    ))
    calls = []
    loop_thread = threading.get_ident()

    def starts(pids):
        assert threading.get_ident() != loop_thread
        calls.append(list(pids))
        return None if len(calls) <= failures else ({} if started is None else {123: started})

    sleep, end = AsyncMock(), AsyncMock()
    monkeypatch.setattr(proc_tree, "_start_times", starts)
    monkeypatch.setattr(kept_dirs, "asyncio", Mock(wraps=asyncio, sleep=sleep))
    monkeypatch.setattr(kept_dirs, "end_keeper", end)
    with caplog.at_level("WARNING", logger=kept_dirs.__name__):
        scan = asyncio.run(kept_dirs.scan_at_start(tmp_path))
    assert calls == [[123]] * (failures + 1)
    assert [call.args[0] for call in sleep.await_args_list] == [1, 2][:failures]
    assert [record.getMessage() for record in caplog.records if record.name == kept_dirs.__name__] == [
        f"cannot read keeper start times (attempt {attempt}/6)" for attempt in range(1, failures + 1)
    ]
    assert all(record.levelname == "WARNING" for record in caplog.records)
    if started == "original":
        assert scan.ended == {kept_dirs.Reason.NOT_ADOPTABLE: 1} and scan.released == 0
        end.assert_awaited_once()
    else:
        assert not scan.ended and scan.released == 1
        end.assert_not_awaited()
    assert not directory.exists()


def test_serve_refuses_unknown_liveness_before_interrupting_records(tmp_path, monkeypatch, caplog):
    from looper import db
    from looper.agents import (
        acceptance_runner, chat_settings, lanes_settings, persona, profile_registry, scheduler_settings, serve,
        session_tools_settings, task_conversations_settings, waits,
    )
    from looper.agents import git_confinement
    from looper.agents.channels import down_alert_settings
    from looper.db import llm_records
    from looper.ops_config import OpsConfig

    for name in ("init_pool", "ensure_schema"):
        monkeypatch.setattr(db, name, AsyncMock())
    for name in ("_back_up_before_schema_change", "seed_role_configs", "seed_channel_configs", "tasks_left_running"):
        monkeypatch.setattr(serve, name, AsyncMock())
    monkeypatch.setattr(acceptance_runner, "recover", AsyncMock())
    for settings in (scheduler_settings, waits, chat_settings, lanes_settings, session_tools_settings,
                     down_alert_settings, persona, task_conversations_settings):
        monkeypatch.setattr(settings, "load", AsyncMock())
    for name in ("load", "load_profile_denies"):
        monkeypatch.setattr(git_confinement, name, AsyncMock())
    monkeypatch.setattr(profile_registry, "register_found_runtimes", AsyncMock(return_value=[]))
    monkeypatch.setattr(serve.self_check, "check_database",
                        AsyncMock(return_value=SimpleNamespace(status=serve.self_check.OK)))
    monkeypatch.setattr(proc_tree, "sweep", AsyncMock())
    interrupted = AsyncMock()
    monkeypatch.setattr(llm_records, "end_unfinished_records", interrupted)
    ops = OpsConfig(runtime_root=tmp_path, path=tmp_path / "ops.toml", port=18767,
                    operator_notes_root=str(tmp_path), database_url="unused", keeper_mode=serve.KeeperMode.OFF)

    async def run():
        async with running_keeper(tmp_path) as (directory, process, _state):
            calls = []
            loop_thread = threading.get_ident()

            def unavailable(pids):
                assert threading.get_ident() != loop_thread
                calls.append(list(pids))
                return None

            elapsed = 0.0

            async def pause(delay):
                nonlocal elapsed
                elapsed += delay

            sleep = AsyncMock(side_effect=pause)
            with monkeypatch.context() as patch:
                patch.setattr(proc_tree, "_start_times", unavailable)
                patch.setattr(kept_dirs, "asyncio", Mock(wraps=asyncio, sleep=sleep))
                patch.setattr(serve, "time", SimpleNamespace(monotonic=lambda: elapsed))
                startup = serve._StartupSteps(0.0)
                patch.setattr(serve, "_StartupSteps", lambda _: startup)
                with pytest.raises(serve.StartupCheckFailed, match=(
                        "cannot tell whether kept runs are still running: "
                        "cannot read keeper start times after 6 tries")):
                    await serve._run_agent_system_owned(ops=ops, runtime_root=tmp_path, work_dir=tmp_path)
            assert len(calls) == 6
            assert [call.args[0] for call in sleep.await_args_list] == [1, 2, 4, 8, 16]
            assert startup.steps["kept_scan"] == 31
            assert [record.getMessage() for record in caplog.records
                    if record.name == kept_dirs.__name__] == [
                f"cannot read keeper start times (attempt {attempt}/6)" for attempt in range(1, 7)
            ]
            assert directory.exists() and process.returncode is None
            interrupted.assert_not_awaited()

    asyncio.run(run())


def test_an_unresponsive_keeper_and_its_child_are_ended(tmp_path):
    async def run():
        async with running_keeper(tmp_path) as (directory, process, state):
            process.send_signal(signal.SIGSTOP)
            scan = await kept_dirs.scan_at_start(tmp_path)
            assert await asyncio.wait_for(process.wait(), 5) == -signal.SIGKILL
            assert state["child_pid"] not in proc_tree._snapshot()
            assert scan.ended == {kept_dirs.Reason.NOT_ADOPTABLE: 1}
            assert not directory.exists()

    asyncio.run(run())


def test_exited_child_state_allows_the_keeper_to_finish_shutdown(tmp_path, monkeypatch):
    record = kept_dirs.KeeperRecord(123, "start", None, None, keeper.KeeperState.EXITED,
                                    keeper.EndReason.ENDED, None, None)
    keeper.write_json(tmp_path / keeper.STATE, {"format": 1, **vars(record)})
    # The child has exited, but the keeper still has sockets and files to close.
    starts = iter([{123: "start"}, {123: "start"}, {}])
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: next(starts, {}))
    signals = []
    monkeypatch.setattr(kept_dirs.os, "kill", lambda pid, sig: signals.append((pid, sig)))

    asyncio.run(kept_dirs.end_keeper(record, tmp_path))

    assert signals == [(123, signal.SIGTERM)]


def test_reused_keeper_pid_is_not_signalled(tmp_path, monkeypatch):
    record = kept_dirs.KeeperRecord(123, "old", None, None, keeper.KeeperState.STARTING, None, None, None)
    monkeypatch.setattr(proc_tree, "_start_times", lambda pids: {123: "new"})

    def unexpected_signal(*args):
        pytest.fail("a reused pid must not be signalled")

    monkeypatch.setattr(kept_dirs.os, "kill", unexpected_signal)
    asyncio.run(kept_dirs.end_keeper(record, tmp_path))


def test_no_runs_directory_means_nothing_happens(tmp_path):
    scan = asyncio.run(kept_dirs.scan_at_start(tmp_path))
    assert not scan.ended and scan.released == 0
    assert list(tmp_path.iterdir()) == []


def test_non_directory_entries_are_ignored(tmp_path):
    runs = tmp_path / keeper.RUNS_DIR
    runs.mkdir(parents=True)
    entry = runs / "not-a-directory"
    entry.write_text("keep")
    scan = asyncio.run(kept_dirs.scan_at_start(tmp_path))
    assert not scan.ended and scan.released == 0
    assert entry.read_text() == "keep"


def test_housekeeping_leaves_kept_runs_alone(tmp_path):
    def snapshot(directory):
        # Preserve the entry set and file bytes; sockets have metadata, not readable contents.
        return {path.name: path.read_bytes() if path.is_file() else path.lstat()
                for path in directory.iterdir()}

    async def run():
        async with running_keeper(tmp_path) as (directory, process, state):
            assert stat.S_ISSOCK((directory / keeper.SOCKET).lstat().st_mode)
            before = snapshot(directory)
            report = await housekeeping.run_once(tmp_path, datetime.now(timezone.utc),
                                                 current_runner=None, commands=None)
            assert "retention" in report.failed_steps  # No database pool in this suite.
            assert process.returncode is None
            assert state["child_pid"] in proc_tree._snapshot()
            assert snapshot(directory) == before

    asyncio.run(run())


@pytest.mark.parametrize(("field", "value"), [
    ("format", 2), ("keeper_pid", True), ("keeper_pid", -1), ("keeper_started", ""),
    ("child_pid", "123"), ("child_started", []), ("state", "unknown"),
    ("end_reason", "unknown"), ("controller_epoch", True), ("socket", 1),
])
def test_invalid_record_fields_are_bad_files(tmp_path, field, value):
    data = dict(format=1, keeper_pid=123, keeper_started="start", child_pid=124,
                child_started="start", state="running", end_reason=None,
                controller_epoch=None, socket=None)
    data[field] = value
    directory = tmp_path / keeper.RUNS_DIR / "invalid"
    directory.mkdir(parents=True)
    (directory / keeper.STATE).write_text(json.dumps(data))
    scan = asyncio.run(kept_dirs.scan_at_start(tmp_path))
    assert scan.unidentified == 1 and not scan.ended and scan.released == 0
    assert directory.exists()


def test_live_checks_all_identities_in_one_snapshot(monkeypatch):
    data = dict(keeper_pid=123, keeper_started="original", child_pid=124,
                child_started="start", state=keeper.KeeperState.RUNNING,
                end_reason=None, controller_epoch=None, socket=None)
    records = {"same": kept_dirs.KeeperRecord(**data),
               "reused": kept_dirs.KeeperRecord(**{**data, "keeper_pid": 125})}
    calls = []

    def starts(pids):
        calls.append(list(pids))
        return {123: "original", 125: "different"}

    monkeypatch.setattr(proc_tree, "_start_times", starts)
    assert kept_dirs.live(records) == {"same": True, "reused": False}
    assert calls == [[123, 125]]


@pytest.mark.parametrize(("filename", "field", "value"), [
    (keeper.STATE, "child_started", None),
    (keeper.MANIFEST, "manifest_version", 2),
    (keeper.DETACH, "stdin_offset", -1),
    (keeper.GRANT, "format", "invalid"),
    (keeper.STATE, "quarantine_unwritable", None),
    (keeper.STATE, "quarantine_symlink", None),
])
def test_rejected_files_are_diagnosed_and_preserved_before_cleanup(tmp_path, monkeypatch, caplog,
                                                                filename, field, value):
    from looper import components

    copy_failure = field.startswith("quarantine_")
    symlink = field == "quarantine_symlink"
    if copy_failure:
        field = "child_started"
    monkeypatch.setattr(kept_dirs, "_QUARANTINE_KEEP", 1, raising=False)
    monkeypatch.setattr(kept_dirs, "_QUARANTINE_FILE_BYTES", 512, raising=False)
    old_copy = tmp_path / ".local" / "kept-run-quarantine" / "old"
    if copy_failure and not symlink:
        old_copy.parent.parent.mkdir(parents=True)
        old_copy.parent.write_text("cannot create quarantine here")
    else:
        old_copy.mkdir(parents=True)
        (old_copy / keeper.STATE).write_text("previous evidence")
    directory = tmp_path / keeper.RUNS_DIR / "worker-rejected"
    directory.mkdir(parents=True)
    data = {
        keeper.STATE: dict(format=1, keeper_pid=123, keeper_started="start", child_pid=124,
                           child_started="start", state="running", end_reason=None,
                           controller_epoch=1, socket=None),
        keeper.MANIFEST: dict(manifest_version=1, record_id=1, adoption=components.loaded_manifest().adoption),
        keeper.DETACH: dict(format=1, epoch=1, consumed={"stdout": 0}, stdin_offset=0, at="now"),
        keeper.GRANT: {"format": "invalid"},
    }
    if filename != keeper.GRANT:
        data.pop(keeper.GRANT)
    data[keeper.MANIFEST]["padding"] = "x" * 1024
    data[filename][field] = value
    for name, content in data.items():
        keeper.write_json(directory / name, content)
    original = (directory / filename).read_bytes()
    if symlink:
        source = tmp_path / "rejected-state.json"
        (directory / filename).rename(source)
        (directory / filename).symlink_to(source)
    (directory / keeper.STDOUT).write_bytes(b"")
    records = tmp_path / proc_tree.RECORDS_DIR
    records.mkdir(parents=True)
    keeper.write_json(records / "124.json", dict(pid=124, started="start", server_pid=123,
                      server_started="start", run_dir=str(directory.resolve())))
    monkeypatch.setattr(kept_dirs, "live", lambda records: {name: True for name in records})
    monkeypatch.setattr(kept_dirs.plans, "run_holds", AsyncMock(return_value={
        directory.name: {"task_id": "task", "id": "step", "status": "dispatched"}}))

    async def end(*args):
        # Shutdown can rewrite the rejected state; preserve the original evidence first.
        keeper.write_json(directory / keeper.STATE, {"state": "exited"})

    monkeypatch.setattr(kept_dirs, "end_keeper", end)
    scan = asyncio.run(kept_dirs.scan_at_start(tmp_path, epoch=2, resumable={"task"},
                       pool=SimpleNamespace(fetch=AsyncMock(return_value=[{"id": 1}]))))
    assert scan.ended == {kept_dirs.Reason.BAD_FILES: 1}
    warnings = [entry.message for entry in caplog.records if entry.levelname == "WARNING"]
    assert len(warnings) == (2 if copy_failure else 1)
    assert all(part in warnings[0] for part in (directory.name, filename, field))
    if copy_failure:
        assert "could not preserve" in warnings[1]
        assert keeper.read_json(directory / keeper.STATE) == {"state": "exited"}
        assert (directory / keeper.MANIFEST).exists()
        if symlink:
            assert list(old_copy.parent.iterdir()) == [old_copy]
        return
    assert not directory.exists()
    copies = list((tmp_path / ".local" / "kept-run-quarantine").glob(f"*/{filename}"))
    assert len(copies) == 1 and copies[0].read_bytes() == original[:512]
    assert stat.S_IMODE(copies[0].stat().st_mode) == 0o600
    assert not old_copy.exists()
    assert all(path.name in data and path.stat().st_size <= 512 for path in copies[0].parent.iterdir())
