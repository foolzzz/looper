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


def _task_dir(root: Path, task: str) -> Path:
    directory = room.run_session_dir(root, "codex", task, "run")
    assert directory is not None
    directory.mkdir(parents=True)
    (directory / "a").write_text("a")
    (directory / "b").write_text("b")
    return directory.parent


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
            assert room.start_run_session_sweep(tmp_path, ["active", "recent"]) is True
            assert room._sweep_thread is not None
            room._sweep_thread.join(5)
        assert not ended.exists()
        assert recent.is_dir() and active.is_dir()
        assert (recent / "run" / "a").read_text() == "a"
        assert any(message == "removed 1 run-session directories (2 files) in 0.0 s"
                   or message.startswith("removed 1 run-session directories (2 files) in ")
                   for message in caplog.messages)
    finally:
        room.stop_run_session_sweep()
        if room._sweep_thread is not None:
            room._sweep_thread.join(5)


def _texts(directory: Path) -> dict[str, str]:
    return {path.relative_to(directory).as_posix(): path.read_text()
            for path in directory.rglob("*") if path.is_file()}


def test_shutdown_during_sweep_stays_in_bound_and_leaves_kept_directories_whole(tmp_path, monkeypatch):
    kept = _task_dir(tmp_path, "kept")
    expired = _task_dir(tmp_path, "expired")
    later = _task_dir(tmp_path, "later")
    whole = {name: _texts(path) for name, path in (("kept", kept), ("expired", expired), ("later", later))}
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
        assert room.start_run_session_sweep(tmp_path, ["kept"]) is True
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
        room.stop_run_session_sweep()
        if room._sweep_thread is not None:
            room._sweep_thread.join(5)


def test_a_second_sweep_does_not_start_while_one_is_running(tmp_path, monkeypatch):
    _task_dir(tmp_path, "ended")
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
        assert room.start_run_session_sweep(tmp_path, []) is True
        assert entered.wait(2)
        assert room.start_run_session_sweep(tmp_path, []) is False
        assert len(calls) == 1
    finally:
        release.set()
        room.stop_run_session_sweep()
        if room._sweep_thread is not None:
            room._sweep_thread.join(5)


def test_a_sweep_error_is_logged_and_not_fatal(tmp_path, monkeypatch, caplog):
    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(room, "sweep_run_sessions", boom)
    try:
        with caplog.at_level("WARNING", logger=room.__name__):
            assert room.start_run_session_sweep(tmp_path, []) is True
            assert room._sweep_thread is not None
            room._sweep_thread.join(5)
        assert room._sweep_thread is not None and not room._sweep_thread.is_alive()
        assert "could not remove the kept sessions of ended tasks" in caplog.text
    finally:
        room.stop_run_session_sweep()
        if room._sweep_thread is not None:
            room._sweep_thread.join(5)
