"""TaskManager refusal resident/dir_lock cleanup and prepare/verify cancel responsiveness."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    git_confinement,
    task_budget,
    task_conversations_settings,
    task_manager_dirs,
    task_manager_network,
    task_manager_readback,
    task_manager_refs,
    task_manager_sandbox,
    task_manager_settings,
    task_manager_tmpdir,
    task_workspaces,
)
from looper.agents.agent_settings import AgentSettings
from looper.agents.profile_registry import builtin_resolved_profile
from looper.agents.tiers import task_manager as tm
from looper.db import agent_sessions, projects, tasks
from tests.task_manager_support import Sink


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True, capture_output=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "commit", "-q", "--no-gpg-sign", "-m", "initial"],
        check=True, capture_output=True,
    )
    return path


class _FakeResident:
    def __init__(self, owner: tm.TaskManagerAgent) -> None:
        self.owner = owner
        self.started = False
        self.command: list[str] = []
        self.pid: int | None = None
        self.totals = tm.Usage()
        self.start_calls = 0
        self.stop_calls = 0
        self.run_turn_calls = 0

    def stale(self, signature: Any) -> bool:
        return not self.started

    async def start(self, command: list[str], **kwargs: Any) -> None:
        self.start_calls += 1
        self.started = True
        self.command = list(command)

    async def stop(self, *, kill: bool = False) -> None:
        self.stop_calls += 1
        self.started = False
        lock, self.owner.dir_lock = self.owner.dir_lock, None
        if lock is not None:
            lock.release()
        tmp, self.owner.tmpdir = self.owner.tmpdir, None
        if tmp is not None:
            tmp.remove()

    async def try_stop_if_idle(self) -> bool:
        if self.started:
            await self.stop()
            return True
        return False

    async def run_turn(self, *args: Any, **kwargs: Any) -> Any:
        self.run_turn_calls += 1
        raise AssertionError("run_turn must not be called on a refused or pre-stopped turn")


def _enable_conversations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_conversations_settings, "enabled", lambda: True)
    monkeypatch.setattr(task_conversations_settings, "manager_answers", lambda: True)
    monkeypatch.setattr(task_conversations_settings, "manager_mcp", lambda: ())


def test_refused_turn_stops_idle_resident_and_releases_dir_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_conversations(monkeypatch)
    repo = _init_repo(tmp_path / "repo")
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    async def scenario() -> None:
        pool = tm.TaskManagerPool(runtime, "claude", max_resident=lambda: 2)
        try:
            agent = pool.agent("task-1")
            agent.resident = _FakeResident(agent)  # type: ignore[assignment]
            agent.resident.started = True
            agent.dir_lock = task_manager_dirs.DirectoryLock.acquire(runtime, str(repo), "task-1")
            with pytest.raises(task_manager_dirs.LockHeld):
                task_manager_dirs.DirectoryLock.acquire(runtime, str(repo), "other-task")

            monkeypatch.setattr(agent, "turn", AsyncMock(side_effect=tm.Refused(tm.RefuseReason.HEAD_MOVED, "HEAD moved")))
            sink = Sink()
            result = await pool.submit("task-1", "hi", message_id="m1", sink=sink)
            await sink.done()
            assert result.state == "refused" and result.reason is tm.RefuseReason.HEAD_MOVED
            assert not agent.resident.started
            assert agent.dir_lock is None
            # Lock must be released immediately, not held for the 30-minute idle reclaim window.
            probe = task_manager_dirs.DirectoryLock.acquire(runtime, str(repo), "other-task")
            probe.release()
        finally:
            await pool.shutdown()

    asyncio.run(scenario())


def test_refused_in_prepare_stops_already_started_resident_and_releases_dir_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setattr(task_conversations_settings, "enabled", lambda: False)

    async def scenario() -> None:
        pool = tm.TaskManagerPool(runtime, "claude", max_resident=lambda: 2)
        try:
            agent = pool.agent("task-2")
            agent.resident = _FakeResident(agent)  # type: ignore[assignment]
            agent.resident.started = True
            agent.dir_lock = task_manager_dirs.DirectoryLock.acquire(runtime, str(repo), "task-2")
            with pytest.raises(tm.Refused) as caught:
                await agent.prepare()
            assert caught.value.reason is tm.RefuseReason.WORK_MODE_OFF
            assert not agent.resident.started
            assert agent.dir_lock is None
            probe = task_manager_dirs.DirectoryLock.acquire(runtime, str(repo), "other-task")
            probe.release()
        finally:
            await pool.shutdown()

    asyncio.run(scenario())


def test_stop_turn_during_prepare_aborts_before_starting_resident(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_conversations(monkeypatch)
    repo = _init_repo(tmp_path / "repo")
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    entered_reopen = asyncio.Event()
    release_reopen = asyncio.Event()

    async def paused_reopen(*args: Any, **kwargs: Any) -> Any:
        entered_reopen.set()
        await release_reopen.wait()
        return SimpleNamespace(work_dir=str(repo), mode=task_workspaces.ReopenMode.READ_ONLY, reason="")

    monkeypatch.setattr(task_budget, "gate", AsyncMock(return_value=SimpleNamespace(allowed=True, unknown_models=())))
    monkeypatch.setattr(agent_sessions, "get_session", AsyncMock(return_value=None))
    monkeypatch.setattr(tasks, "get_task", AsyncMock(return_value={"id": "task-3", "status": "running", "requirement": "r"}))
    monkeypatch.setattr(projects, "get_task_project", AsyncMock(return_value={"id": "p", "name": "P"}))
    monkeypatch.setattr(task_manager_settings, "load_task_manager_settings",
                        AsyncMock(return_value=AgentSettings(profile=builtin_resolved_profile())))
    monkeypatch.setattr(task_workspaces, "reopen", paused_reopen)

    async def scenario() -> None:
        pool = tm.TaskManagerPool(runtime, "claude", max_resident=lambda: 2)
        try:
            agent = pool.agent("task-3")
            fake_resident = _FakeResident(agent)
            agent.resident = fake_resident  # type: ignore[assignment]
            sink = Sink()
            submit_task = asyncio.create_task(pool.submit("task-3", "hello", message_id="m-prep", sink=sink))
            await asyncio.wait_for(entered_reopen.wait(), 5)
            assert await pool.stop_turn("task-3", "m-prep") is True
            release_reopen.set()
            submitted = await asyncio.wait_for(submit_task, 5)
            await asyncio.wait_for(sink.done(), 5)
            assert submitted.state == "started"
            assert ("stopped", {"method": "kill"}) in sink.events
            assert sink.finals == [("", "stopped")]
            assert fake_resident.start_calls == 0
            assert fake_resident.run_turn_calls == 0
        finally:
            release_reopen.set()
            await pool.shutdown()

    asyncio.run(scenario())


def test_stop_turn_while_waiting_in_prepare_slot_wakes_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_conversations(monkeypatch)
    repo = _init_repo(tmp_path / "repo")
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    monkeypatch.setattr(task_budget, "gate", AsyncMock(return_value=SimpleNamespace(allowed=True, unknown_models=())))
    monkeypatch.setattr(agent_sessions, "get_session", AsyncMock(return_value=None))
    monkeypatch.setattr(tasks, "get_task", AsyncMock(return_value={"id": "task-4", "status": "running", "requirement": "r"}))
    monkeypatch.setattr(projects, "get_task_project", AsyncMock(return_value={"id": "p", "name": "P"}))
    monkeypatch.setattr(task_manager_settings, "load_task_manager_settings",
                        AsyncMock(return_value=AgentSettings(profile=builtin_resolved_profile())))
    monkeypatch.setattr(task_workspaces, "reopen", AsyncMock(
        return_value=SimpleNamespace(work_dir=str(repo), mode=task_workspaces.ReopenMode.READ_ONLY, reason="")))
    monkeypatch.setattr(tm, "brief_activity", AsyncMock(return_value=[]))

    async def scenario() -> None:
        pool = tm.TaskManagerPool(runtime, "claude", max_resident=lambda: 1)
        try:
            agent = pool.agent("task-4")
            fake_resident = _FakeResident(agent)
            agent.resident = fake_resident  # type: ignore[assignment]
            slot_entered = asyncio.Event()
            call_count = 0

            async def slot_for_prepare(a: tm.TaskManagerAgent) -> bool:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return True  # let _dispatch start the turn
                slot_entered.set()
                return False  # make _prepare wait on self.pool._available

            monkeypatch.setattr(pool, "_slot", slot_for_prepare)
            sink = Sink()
            submit_task = asyncio.create_task(pool.submit("task-4", "hello", message_id="m-slot", sink=sink))
            await asyncio.wait_for(slot_entered.wait(), 5)
            assert await pool.stop_turn("task-4", "m-slot") is True
            submitted = await asyncio.wait_for(submit_task, 2)
            await asyncio.wait_for(sink.done(), 2)
            assert submitted.state == "started"
            assert ("stopped", {"method": "kill"}) in sink.events
            assert sink.finals == [("", "stopped")]
            assert fake_resident.start_calls == 0
        finally:
            await pool.shutdown()

    asyncio.run(scenario())


def test_stop_turn_during_verify_readback_cancels_readback_and_releases_dir_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_conversations(monkeypatch)
    repo = _init_repo(tmp_path / "repo")
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    readback_entered = asyncio.Event()
    readback_cancelled = asyncio.Event()

    async def hanging_readback(*args: Any, **kwargs: Any) -> Any:
        readback_entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            readback_cancelled.set()
            raise

    monkeypatch.setattr(task_budget, "gate", AsyncMock(return_value=SimpleNamespace(allowed=True, unknown_models=())))
    monkeypatch.setattr(task_manager_readback, "read", hanging_readback)
    monkeypatch.setattr(task_manager_sandbox, "shared_write_roots", lambda env: ())
    monkeypatch.setattr(task_manager_sandbox, "pins", lambda *args, **kwargs: None)
    monkeypatch.setattr(task_manager_readback, "expected_mcp", lambda *args, **kwargs: None)
    monkeypatch.setattr(task_manager_refs, "begin_turn", AsyncMock(side_effect=AssertionError("must not reach begin_turn")))
    monkeypatch.setattr(task_manager_network, "allowed_domains", AsyncMock(return_value=()))
    monkeypatch.setattr(git_confinement, "record_direct", AsyncMock())

    async def scenario() -> None:
        pool = tm.TaskManagerPool(runtime, "claude", max_resident=lambda: 2)
        try:
            agent = pool.agent("task-5")
            fake_resident = _FakeResident(agent)
            agent.resident = fake_resident  # type: ignore[assignment]
            settings = AgentSettings(profile=builtin_resolved_profile())
            launch = tm.Launch(settings, role=tm.AgentType.TASK_MANAGER, use_id="task_manager")
            reopened = SimpleNamespace(work_dir=str(repo), mode=task_workspaces.ReopenMode.WRITE, reason="")

            async def fake_prepare_turn(*, cancel: Any = None) -> Any:
                agent.mode = "direct"
                agent.started_for_turn = "launch"
                agent.dir_lock = task_manager_dirs.DirectoryLock.acquire(runtime, str(repo), "task-5")
                agent.tmpdir = task_manager_tmpdir.create()
                await fake_resident.start(["claude"])
                return {"id": "task-5", "status": "draft", "workspace_mode": "in_place"}, reopened, launch, tm.SystemPrompt("p")

            monkeypatch.setattr(agent, "_prepare_turn", fake_prepare_turn)
            sink = Sink()
            submit_task = asyncio.create_task(pool.submit("task-5", "hello", message_id="m-verify", sink=sink))
            await asyncio.wait_for(readback_entered.wait(), 5)
            assert await pool.stop_turn("task-5", "m-verify") is True
            await asyncio.wait_for(readback_cancelled.wait(), 2)
            submitted = await asyncio.wait_for(submit_task, 2)
            await asyncio.wait_for(sink.done(), 2)
            assert submitted.state == "started"
            assert ("stopped", {"method": "kill"}) in sink.events
            assert sink.finals == [("", "stopped")]
            assert not fake_resident.started
            assert agent.dir_lock is None
            assert agent.tmpdir is None
            assert fake_resident.run_turn_calls == 0
            probe = task_manager_dirs.DirectoryLock.acquire(runtime, str(repo), "other-task")
            probe.release()
        finally:
            await pool.shutdown()

    asyncio.run(scenario())
