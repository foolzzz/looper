"""Ended tasks' kept run sessions are deleted after HTTP is listening."""

import asyncio
import shutil
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from looper import db, ops_config
from looper.agents import profile_registry, room, serve
from tests.db_support import DSN, run_db


def _task_dir(root: Path, task: str, runtime: str = "codex") -> Path:
    directory = room.run_session_dir(root, runtime, task, "run")
    assert directory is not None
    directory.mkdir(parents=True)
    (directory / "a").write_text("a")
    (directory / "b").write_text("b")
    return directory.parent


def _stop_sweep() -> None:
    room.stop_run_session_sweep()
    thread = room._sweep_thread
    if thread is not None:
        thread.join(5)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_http_listens_before_a_slow_session_sweep_finishes(monkeypatch, tmp_path, caplog):
    """The server accepts a connection while a slow sweep is still running."""

    class Observed(Exception):
        pass

    async def run(pool):
        _task_dir(tmp_path, "ended")
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        observed: dict = {}
        real_sweep = room.sweep_run_sessions
        start_http = serve.AgentHTTPServer.start

        def slow_sweep(*args, **kwargs):
            started.set()
            release.wait(8)
            finished.set()
            return real_sweep(*args, **kwargs)

        async def http_started(server):
            await start_http(server)
            observed["steps"] = dict(server._startup_steps)
            observed["listener"] = server._server
            observed["port"] = server._port

        async def scheduler_reached(scheduler):
            assert started.wait(5), "the sweep did not start"
            assert observed["listener"].is_serving()
            assert observed["port"] not in (0, 8767)
            assert not finished.is_set(), "the sweep finished before the server was listening"
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", observed["port"]), timeout=2)
            writer.close()
            await writer.wait_closed()
            assert observed["steps"]["run_sessions"] < 1.0, observed["steps"]
            assert any(message.startswith("startup steps:") for message in caplog.messages)
            assert not any("run-session directories" in message for message in caplog.messages)
            observed["accepted"] = True
            release.set()
            raise Observed

        await pool.execute("INSERT INTO system_settings (key, value) VALUES ('llmrec.enabled', 'false') "
                           "ON CONFLICT (key) DO UPDATE SET value = 'false'")
        monkeypatch.setattr(room, "sweep_run_sessions", slow_sweep)
        monkeypatch.setattr(db, "init_pool", AsyncMock(return_value=pool))
        monkeypatch.setattr(db, "close_pool", AsyncMock())
        monkeypatch.setattr(profile_registry, "register_found_runtimes", AsyncMock(return_value=[]))
        monkeypatch.setattr(serve, "_enabled_bot_rows", AsyncMock(return_value=[]))
        monkeypatch.setattr(serve, "_advisory_startup_checks", AsyncMock())
        monkeypatch.setattr(serve.AgentSupervisor, "start_all", AsyncMock())
        monkeypatch.setenv("TZ", "UTC")
        monkeypatch.setattr(serve.self_check, "check_database", AsyncMock(return_value=
                            serve.self_check.Check("database", "Database", "ok", "ready")))
        monkeypatch.setattr(serve.AgentHTTPServer, "start", http_started)
        monkeypatch.setattr(serve.Scheduler, "start", scheduler_reached)
        ops = ops_config.OpsConfig(
            runtime_root=tmp_path, path=tmp_path / "ops.toml", database_url=DSN, port=0,
            operator_notes_root=str(tmp_path), pi_runtime="cli", dsh_runtime="cli")
        try:
            with pytest.raises(Observed):
                await serve._run_agent_system(ops=ops, runtime_root=tmp_path, work_dir=tmp_path,
                                               skip_backup=True)
            assert observed["accepted"] is True
        finally:
            release.set()
            thread = getattr(room, "_sweep_thread", None)
            if thread is not None:
                thread.join(5)

    with caplog.at_level("INFO", logger=serve.__name__), caplog.at_level("INFO", logger=room.__name__):
        run_db(run, monkeypatch, timeout=45)


def test_background_sweep_deletes_ended_and_keeps_recent(tmp_path, caplog):
    ended = _task_dir(tmp_path, "ended")
    recent = _task_dir(tmp_path, "recent")
    active = _task_dir(tmp_path, "active")
    try:
        with caplog.at_level("INFO", logger=room.__name__):
            room.stage_expired_run_sessions(tmp_path, ["active", "recent"])
            assert room.start_run_session_sweep(tmp_path) is True
            assert room._sweep_thread is not None
            room._sweep_thread.join(5)
        assert not ended.exists()
        assert not (ended.parent / room.RUN_SESSION_PENDING_DELETE / "ended").exists()
        assert recent.is_dir() and active.is_dir()
        assert (recent / "run" / "a").read_text() == "a"
        assert any(message == "removed 1 run-session directories (2 files) in 0.0 s"
                   or message.startswith("removed 1 run-session directories (2 files) in ")
                   for message in caplog.messages)
    finally:
        _stop_sweep()


def _texts(directory: Path) -> dict[str, str]:
    return {path.relative_to(directory).as_posix(): path.read_text()
            for path in directory.rglob("*") if path.is_file()}


def test_shutdown_during_sweep_stays_in_bound_and_leaves_kept_directories_whole(tmp_path, monkeypatch):
    kept = _task_dir(tmp_path, "kept")
    expired = _task_dir(tmp_path, "expired")
    later = _task_dir(tmp_path, "later")
    whole = {name: _texts(path) for name, path in (("kept", kept), ("expired", expired), ("later", later))}
    room.stage_expired_run_sessions(tmp_path, ["kept"])
    pending = expired.parent / room.RUN_SESSION_PENDING_DELETE
    expired, later = pending / "expired", pending / "later"
    assert _texts(expired) == whole["expired"] and _texts(later) == whole["later"]
    assert _texts(kept) == whole["kept"]
    release, entered = threading.Event(), threading.Event()
    original = shutil.rmtree

    def slow_remove(path, *args, **kwargs):
        victim = Path(path)
        first = next(path for path in victim.rglob("*") if path.is_file())
        first.unlink()
        entered.set()
        assert release.wait(5)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", slow_remove)
    try:
        assert room.start_run_session_sweep(tmp_path) is True
        assert entered.wait(2)
        assert room.RUN_SESSION_SWEEP_SHUTDOWN_JOIN_SEC == 0
        started = time.monotonic()
        room.stop_run_session_sweep()
        elapsed = time.monotonic() - started
        assert elapsed < 0.5, elapsed
        assert room._sweep_thread is not None and room._sweep_thread.is_alive()
        assert _texts(kept) == whole["kept"]
        assert _texts(later) == whole["later"]
        assert expired.is_dir() and len(_texts(expired)) == len(whole["expired"]) - 1
        release.set()
        room._sweep_thread.join(5)
        assert not room._sweep_thread.is_alive()
        assert not expired.exists()
        assert _texts(kept) == whole["kept"]
        assert _texts(later) == whole["later"]
    finally:
        release.set()
        _stop_sweep()


def test_a_second_sweep_does_not_start_while_one_is_running(tmp_path, monkeypatch):
    _task_dir(tmp_path, "ended")
    room.stage_expired_run_sessions(tmp_path, [])
    release, entered = threading.Event(), threading.Event()
    calls: list[Path] = []
    original = shutil.rmtree

    def slow_remove(path, *args, **kwargs):
        calls.append(Path(path))
        entered.set()
        assert release.wait(5)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", slow_remove)
    try:
        assert room.start_run_session_sweep(tmp_path) is True
        assert entered.wait(2)
        assert room.start_run_session_sweep(tmp_path) is False
        assert len(calls) == 1
    finally:
        release.set()
        _stop_sweep()


def test_a_sweep_error_is_logged_and_not_fatal(tmp_path, monkeypatch, caplog):
    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(room, "sweep_run_sessions", boom)
    try:
        with caplog.at_level("WARNING", logger=room.__name__):
            assert room.start_run_session_sweep(tmp_path) is True
            assert room._sweep_thread is not None
            room._sweep_thread.join(5)
        assert room._sweep_thread is not None and not room._sweep_thread.is_alive()
        assert "could not remove the kept sessions of ended tasks" in caplog.text
    finally:
        _stop_sweep()


def _hold_first_removal(monkeypatch):
    release, entered = threading.Event(), threading.Event()
    original = shutil.rmtree

    def slow(path, *args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", slow)
    return release, entered


def test_a_task_directory_created_after_the_keep_set_survives(tmp_path, monkeypatch):
    """A directory created after the keep set is applied is not deleted."""
    expired = _task_dir(tmp_path, "expired")
    _task_dir(tmp_path, "old-expired", "omp")
    release, entered = _hold_first_removal(monkeypatch)
    try:
        moved = room.stage_expired_run_sessions(tmp_path, ["active"])
        assert room.start_run_session_sweep(tmp_path) is True
        assert entered.wait(2)
        created = _task_dir(tmp_path, "new-task", "omp")
        fresh = _task_dir(tmp_path, "after-snapshot", "pi")
        release.set()
        assert room._sweep_thread is not None
        room._sweep_thread.join(5)
        assert (created / "run" / "a").read_text() == "a"
        assert (fresh / "run" / "a").read_text() == "a"
        assert not expired.exists()
        assert moved and all(not path.exists() for path in moved)
    finally:
        release.set()
        _stop_sweep()


def test_a_reopened_task_keeps_the_directory_created_during_deletion(tmp_path, monkeypatch):
    """A run started again while the sweep deletes stays; the expired copy does not."""
    reopened = _task_dir(tmp_path, "reopened")
    release, entered = _hold_first_removal(monkeypatch)
    try:
        room.stage_expired_run_sessions(tmp_path, [])
        assert not reopened.exists()
        assert room.start_run_session_sweep(tmp_path) is True
        assert entered.wait(2)
        live = reopened / "new-run"
        live.mkdir(parents=True)
        (live / "s").write_text("s")
        release.set()
        assert room._sweep_thread is not None
        room._sweep_thread.join(5)
        assert (live / "s").read_text() == "s"
        assert [path.name for path in reopened.iterdir()] == ["new-run"]
        pending = reopened.parent / room.RUN_SESSION_PENDING_DELETE / "reopened"
        assert not pending.exists()
    finally:
        release.set()
        _stop_sweep()


def test_pending_leftovers_are_removed_without_touching_live_directories(tmp_path):
    kept = _task_dir(tmp_path, "kept")
    expired = _task_dir(tmp_path, "expired")
    pending = expired.parent / room.RUN_SESSION_PENDING_DELETE
    (pending / "old" / "run").mkdir(parents=True)
    (pending / "old" / "run" / "a").write_text("old")
    (pending / "expired" / "run").mkdir(parents=True)
    (pending / "expired" / "run" / "a").write_text("old-copy")
    moved = room.stage_expired_run_sessions(tmp_path, ["kept"])
    assert not expired.exists()
    assert len(moved) == 1 and moved[0].name.startswith("expired.")
    created = _task_dir(tmp_path, "created-after")
    removed = room.sweep_run_sessions(tmp_path)
    assert {path.name for path in removed} == {"old", "expired", moved[0].name}
    assert not (pending / "old").exists() and not (pending / "expired").exists()
    assert not moved[0].exists()
    assert (kept / "run" / "a").read_text() == "a"
    assert (created / "run" / "a").read_text() == "a"


def test_rename_and_deletion_refuse_symlinked_parents_and_entries(tmp_path):
    outside = tmp_path / "outside"
    (outside / "expired").mkdir(parents=True)
    (outside / "expired" / "history").write_bytes(b"untouched")
    victim = outside / room.RUN_SESSION_PENDING_DELETE / "victim"
    victim.mkdir(parents=True)
    (victim / "secret").write_text("secret")
    linked_parent = tmp_path / ".local" / "dsh"
    linked_parent.mkdir(parents=True)
    (linked_parent / "run-sessions").symlink_to(outside, target_is_directory=True)

    root = tmp_path / "entries"
    sessions = root / ".local" / "codex" / "run-sessions"
    sessions.mkdir(parents=True)
    linked_target = tmp_path / "linked-target"
    linked_target.mkdir()
    (linked_target / "secret").write_text("secret")
    (sessions / "linked").symlink_to(linked_target, target_is_directory=True)
    real = sessions / "expired" / "run"
    real.mkdir(parents=True)
    (real / "a").write_text("a")

    pending_root = tmp_path / "pending-link"
    pending_sessions = pending_root / ".local" / "omp" / "run-sessions"
    pending_sessions.mkdir(parents=True)
    outside_pending = tmp_path / "outside-pending"
    (outside_pending / "victim").mkdir(parents=True)
    (outside_pending / "victim" / "keep").write_text("keep")
    (pending_sessions / room.RUN_SESSION_PENDING_DELETE).symlink_to(
        outside_pending, target_is_directory=True)
    live = pending_sessions / "expired" / "run"
    live.mkdir(parents=True)
    (live / "a").write_text("a")

    assert room.stage_expired_run_sessions(tmp_path, []) == []
    assert room.sweep_run_sessions(tmp_path) == []
    assert (outside / "expired" / "history").read_bytes() == b"untouched"
    assert (victim / "secret").read_text() == "secret"

    moved = room.stage_expired_run_sessions(root, [])
    assert [path.name for path in moved] == ["expired"]
    assert (sessions / "linked").is_symlink()
    assert (linked_target / "secret").read_text() == "secret"
    pending = sessions / room.RUN_SESSION_PENDING_DELETE
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "keep").write_text("keep")
    (pending / "trap").symlink_to(planted, target_is_directory=True)
    removed = room.sweep_run_sessions(root)
    assert [path.name for path in removed] == ["expired"]
    assert (planted / "keep").read_text() == "keep"
    assert (pending / "trap").is_symlink()

    assert room.stage_expired_run_sessions(pending_root, []) == []
    assert (live / "a").read_text() == "a"
    assert room.sweep_run_sessions(pending_root) == []
    assert (outside_pending / "victim" / "keep").read_text() == "keep"
    assert (live / "a").read_text() == "a"


def _boot_until_scheduler(monkeypatch, tmp_path, keeping, check):
    """Run startup until the scheduler, with ``keeping`` answering the keep-set query."""
    from looper.db import room as db_room

    class Observed(Exception):
        pass

    async def run(pool):
        observed: dict = {}
        start_http = serve.AgentHTTPServer.start

        async def http_started(server):
            await start_http(server)
            observed["listener"] = server._server
            observed["port"] = server._port
            observed["steps"] = dict(server._startup_steps)

        async def scheduler_reached(_scheduler):
            await check(observed)
            raise Observed

        await pool.execute("INSERT INTO system_settings (key, value) VALUES ('llmrec.enabled', 'false') "
                           "ON CONFLICT (key) DO UPDATE SET value = 'false'")
        monkeypatch.setattr(db_room, "tasks_keeping_sessions", keeping)
        monkeypatch.setattr(db, "init_pool", AsyncMock(return_value=pool))
        monkeypatch.setattr(db, "close_pool", AsyncMock())
        monkeypatch.setattr(profile_registry, "register_found_runtimes", AsyncMock(return_value=[]))
        monkeypatch.setattr(serve, "_enabled_bot_rows", AsyncMock(return_value=[]))
        monkeypatch.setattr(serve, "_advisory_startup_checks", AsyncMock())
        monkeypatch.setattr(serve.AgentSupervisor, "start_all", AsyncMock())
        monkeypatch.setenv("TZ", "UTC")
        monkeypatch.setattr(serve.self_check, "check_database", AsyncMock(return_value=
                            serve.self_check.Check("database", "Database", "ok", "ready")))
        monkeypatch.setattr(serve.AgentHTTPServer, "start", http_started)
        monkeypatch.setattr(serve.Scheduler, "start", scheduler_reached)
        ops = ops_config.OpsConfig(
            runtime_root=tmp_path, path=tmp_path / "ops.toml", database_url=DSN, port=0,
            operator_notes_root=str(tmp_path), pi_runtime="cli", dsh_runtime="cli",
            keeper_mode=ops_config.KeeperMode.OFF)
        try:
            with pytest.raises(Observed):
                await serve._run_agent_system(ops=ops, runtime_root=tmp_path, work_dir=tmp_path,
                                               skip_backup=True)
        finally:
            _stop_sweep()

    run_db(run, monkeypatch, timeout=45)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_the_next_startup_deletes_pending_leftovers(monkeypatch, tmp_path):
    kept = _task_dir(tmp_path, "kept")
    expired = _task_dir(tmp_path, "expired")
    leftover = expired.parent / room.RUN_SESSION_PENDING_DELETE / "leftover" / "run"
    leftover.mkdir(parents=True)
    (leftover / "a").write_text("old")

    async def keeping(**_kwargs):
        return ["kept"]

    async def check(observed):
        pending_expired = expired.parent / room.RUN_SESSION_PENDING_DELETE / "expired"
        deadline = time.monotonic() + 5
        while (leftover.exists() or pending_expired.exists()) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not leftover.exists()
        assert not pending_expired.exists()
        assert not expired.exists()
        assert (kept / "run" / "a").read_text() == "a"
        assert observed["listener"].is_serving()
        assert observed["port"] not in (0, 8767)
        assert observed["steps"]["run_sessions"] < 1.0

    _boot_until_scheduler(monkeypatch, tmp_path, keeping, check)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_a_keep_set_failure_moves_nothing_and_deletes_nothing(monkeypatch, tmp_path, caplog):
    expired = _task_dir(tmp_path, "expired")
    leftover = expired.parent / room.RUN_SESSION_PENDING_DELETE / "leftover" / "run"
    leftover.mkdir(parents=True)
    (leftover / "a").write_text("old")

    async def keeping(**_kwargs):
        raise RuntimeError("keep set unavailable")

    async def check(_observed):
        await asyncio.sleep(0.3)
        assert (expired / "run" / "a").read_text() == "a"
        assert (leftover / "a").read_text() == "old"
        thread = room._sweep_thread
        assert thread is None or not thread.is_alive()

    with caplog.at_level("WARNING", logger=serve.__name__):
        _boot_until_scheduler(monkeypatch, tmp_path, keeping, check)
    assert "could not remove the kept sessions of ended tasks" in caplog.text
