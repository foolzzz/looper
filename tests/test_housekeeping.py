"""Filesystem retention protects active output and preserves append writers during rotation."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from looper.agents.housekeeping import prune_logs, prune_runner_files, rotate


NOW = datetime(2030, 1, 15, tzinfo=timezone.utc)


def _file(path: Path, size: int, age: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = (NOW - timedelta(days=age)).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def test_rotation_preserves_inode_and_an_existing_append_writer(tmp_path: Path) -> None:
    path = _file(tmp_path / "serve.log", 25 * 1024**2)
    inode = path.stat().st_ino
    with path.open("ab", buffering=0) as writer:
        assert rotate(path, at_bytes=20 * 1024**2, keep=5)
        assert path.stat().st_ino == inode and path.stat().st_size == 0
        assert (tmp_path / "serve.log.1").read_bytes() == b"x" * (25 * 1024**2)
        writer.write(b"next line\n")
    assert path.read_bytes() == b"next line\n"


def test_rotation_keeps_five_copies_and_leaves_small_or_missing_files(tmp_path: Path) -> None:
    path = _file(tmp_path / "serve.log", 20)
    for i in range(1, 6):
        path.with_name(f"serve.log.{i}").write_text(str(i))
    assert rotate(path, at_bytes=20, keep=5)
    assert (tmp_path / "serve.log.1").read_bytes() == b"x" * 20
    assert [(tmp_path / f"serve.log.{i}").read_text() for i in range(2, 6)] == ["1", "2", "3", "4"]
    assert len(list(tmp_path.iterdir())) == 6
    path.write_bytes(b"small")
    assert not rotate(path, at_bytes=20, keep=5)
    assert path.read_bytes() == b"small"
    assert not rotate(tmp_path / "absent.log", at_bytes=20, keep=5)


def test_logs_expire_by_age_and_remove_empty_schedule_directories(tmp_path: Path) -> None:
    old = _file(tmp_path / "expired" / "old.log", 12, age=40)
    fresh = _file(tmp_path / "recent" / "new.log", 13)
    assert prune_logs(tmp_path, NOW - timedelta(days=30), 100, set()) == (1, 12)
    assert not old.parent.exists() and fresh.exists()


def test_logs_drop_oldest_for_total_limit_and_protect_open_logs(tmp_path: Path) -> None:
    protected = _file(tmp_path / "schedule" / "open.log", 20, age=50)
    oldest = _file(tmp_path / "schedule" / "old.log", 20, age=2)
    newest = _file(tmp_path / "schedule" / "new.log", 20, age=1)
    assert prune_logs(tmp_path, NOW - timedelta(days=30), 40, {protected}) == (1, 20)
    assert protected.exists() and newest.exists() and not oldest.exists()
    assert prune_logs(tmp_path, NOW - timedelta(days=30), 1, {protected}) == (1, 20)
    assert protected.exists()  # Active output alone may exceed the cap.


def test_runner_cleanup_keeps_current_and_recent_source(tmp_path: Path) -> None:
    current = _file(tmp_path / "runner-current.py", 1, age=40)
    old = _file(tmp_path / "runner-old.py", 1, age=32)
    recent = _file(tmp_path / "runner-recent.py", 1, age=31)
    other = _file(tmp_path / "unrelated.py", 1, age=40)
    assert prune_runner_files(tmp_path, current, NOW) == 1
    assert current.exists() and recent.exists() and other.exists() and not old.exists()


@pytest.mark.parametrize("admission_on", [False, True])
def test_hourly_housekeeping_prunes_expired_chat_attachments_and_reports_count(tmp_path, monkeypatch, caplog,
                                                                            admission_on):
    from looper.agents import chat_attachments, housekeeping
    from looper.agents import memory_lessons

    monkeypatch.setattr(housekeeping.admission, "enabled", lambda: admission_on)
    monkeypatch.setattr(memory_lessons, "settings_view", AsyncMock(return_value={"enabled": False}))
    admission_prune = AsyncMock(return_value=3)

    @asynccontextmanager
    async def transaction():
        yield None

    monkeypatch.setattr(housekeeping.db_connection, "transaction", transaction)
    monkeypatch.setattr(housekeeping.scheduler_settings, "run_retention_days", AsyncMock(return_value=30))
    monkeypatch.setattr(housekeeping.db_schedules, "prune_runs", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.db_schedules, "prune_notifications", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.db_schedules, "open_log_paths", AsyncMock(return_value=[]))
    monkeypatch.setattr(housekeeping.manager_events, "prune", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.proactive_deliveries, "purge", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.proactive_deliveries, "clear_bodies", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.idle_checks, "purge", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.attention_acks, "housekeeping", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.decision_snapshots, "enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(housekeeping, "_prune_expired_scheduled_tasks", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping, "_prune_llm_record_events", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping, "_prune_llm_requests", AsyncMock())
    from looper.agents import skill_versions

    tombstones = AsyncMock(return_value=0)
    monkeypatch.setattr(skill_versions, "purge_tombstones", tombstones)
    from looper.agents import skill_proposal_notice, skill_proposals

    expiry = AsyncMock(return_value=0)
    monkeypatch.setattr(skill_proposals, "expire_due", expiry)
    monkeypatch.setattr(skill_proposal_notice, "notify_pending", AsyncMock(return_value=False))
    outbox_purge = AsyncMock(return_value=2)
    monkeypatch.setattr(housekeeping.channel_outbox, "purge", outbox_purge)
    monkeypatch.setattr(housekeeping.provider_admission, "prune", admission_prune)
    old = chat_attachments.message_dir(tmp_path, "web", "expired")
    fresh = chat_attachments.message_dir(tmp_path, "web", "recent")
    (old / "note.txt").write_text("old")
    (fresh / "note.txt").write_text("recent")
    for path, age in ((old, 8), (fresh, 1)):
        stamp = (NOW - timedelta(days=age)).timestamp()
        os.utime(path, (stamp, stamp))
    with caplog.at_level("INFO", logger=housekeeping.__name__):
        report = asyncio.run(housekeeping.run_once(tmp_path, NOW, current_runner=None, commands=None))
    assert report.chat_attachments == 1 and report.skill_tombstones == 0 and report.failed_steps == {}
    assert report.channel_outbox == 2
    assert report.provider_admission_events == (3 if admission_on else 0)
    assert admission_prune.await_count == int(admission_on)
    outbox_purge.assert_awaited_once_with(NOW)
    tombstones.assert_awaited_once()
    expiry.assert_awaited_once_with(None, NOW)
    assert tombstones.await_args.kwargs["now"] == NOW
    assert not old.exists() and (fresh / "note.txt").read_text() == "recent"
    assert "chat_attachments=1" in caplog.text
