"""Explorer slot pre-check, event-driven wake, and kept checkout cleanup (no PostgreSQL required)."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import explorer_checkout, knowledge, subagents
from looper.agents.agent_settings import AgentSettings
from looper.agents.kept_run import KeptRunState
from looper.agents.profile_registry import builtin_resolved_profile
from looper.agents.runtimes import ReadOnly
from looper.agents.spawn import ChildResult
from looper.db import agent_spawns, llm_records, role_configs


class _FakePool:
    def __init__(self, work_dir: Path, *, max_concurrency: int = 1) -> None:
        self.work_dir = work_dir
        self.max_concurrency = max_concurrency
        self.task_status = "running"
        self.subagents_on = "on"
        self.spawns: dict[int, dict[str, Any]] = {}
        self.records: dict[int, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    def add_spawn(self, spawn_id: int, *, state: str = "queued", child_record_id: int | None = None) -> dict[str, Any]:
        row = {
            "id": spawn_id,
            "kind": "explorer",
            "task_id": "t",
            "step_id": None,
            "parent_record_id": 1,
            "brief": {"goal": f"Inspect {spawn_id}", "deliverable": "Summary", "scope": ["."]},
            "inputs": {"work_dir": str(self.work_dir), "parent_budget_usd": None},
            "budget_usd": 0.5,
            "spent_usd": 0.0,
            "state": state,
            "spawner": "worker",
            "profile_id": "agent-claude-code-opus",
            "delivery": "tool",
            "child_record_id": child_record_id,
            "child_process": None,
            "result": {},
            "failure_class": None,
            "failure_cause": None,
            "detail": None,
            "cancel_reason": None,
            "finished_at": None,
        }
        self.spawns[spawn_id] = row
        return row

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        if "FROM tasks" in sql:
            return {"id": "t", "project_id": "p", "requirement": "Inspect", "status": self.task_status}
        if "FROM projects" in sql:
            return {"id": "p", "name": "Test", "subagents": self.subagents_on}
        if "FROM task_steps" in sql:
            return None
        if "FROM llm_records" in sql:
            return self.records.get(args[0])
        return None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "task_concurrency_limits" in sql:
            return self.max_concurrency
        if "count(*) FROM agent_spawns" in sql:
            return sum(
                1 for row in self.spawns.values()
                if row["task_id"] == args[0] and row["kind"] == "explorer" and row["state"] in ("asking", "cancelling")
            )
        if "SELECT status FROM tasks" in sql:
            return self.task_status
        if "SELECT subagents FROM projects" in sql:
            return self.subagents_on
        return None


def _patch_fake_db(monkeypatch: pytest.MonkeyPatch, pool: _FakePool) -> None:
    async def get_spawn(spawn_id: int, *, pool: Any = None) -> dict[str, Any] | None:
        row = pool.spawns.get(spawn_id)
        return dict(row) if row is not None else None

    async def move_spawn(
        spawn_id: int, new_state: Any, *, expect: Any = None, pool: Any = None, **fields: Any,
    ) -> dict[str, Any] | None:
        row = pool.spawns.get(spawn_id)
        if row is None:
            return None
        if expect is not None and row["state"] != (expect.value if hasattr(expect, "value") else expect):
            return None
        row["state"] = new_state.value if hasattr(new_state, "value") else new_state
        for key, value in fields.items():
            if value is not None:
                row[key] = value
        return dict(row)

    @asynccontextmanager
    async def task_lock(task_id: str, *, pool: Any = None):
        async with pool._lock:
            yield pool

    async def get_record(record_id: int, *, pool: Any = None) -> dict[str, Any] | None:
        return pool.records.get(record_id)

    monkeypatch.setattr(agent_spawns, "get", get_spawn)
    monkeypatch.setattr(agent_spawns, "move", move_spawn)
    monkeypatch.setattr(agent_spawns, "task_lock", task_lock)
    monkeypatch.setattr(llm_records, "get_record", get_record)
    monkeypatch.setattr(role_configs, "get_config", AsyncMock(return_value={"enabled": True}))
    monkeypatch.setattr(knowledge, "load_knowledge", AsyncMock(return_value=""))
    settings = AgentSettings(profile=builtin_resolved_profile(), max_budget_usd=0.5)
    monkeypatch.setattr(subagents, "load_agent_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(subagents.Launch, "read_only_mode", property(lambda self: ReadOnly.TOOLS))


def test_queued_explorer_skips_checkout_while_full_and_wakes_immediately_on_slot_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _FakePool(tmp_path / "repo", max_concurrency=1)
    (tmp_path / "repo").mkdir()
    pool.add_spawn(1)
    pool.add_spawn(2)
    _patch_fake_db(monkeypatch, pool)
    monkeypatch.setattr(subagents, "SLOT_WAIT_FALLBACK_SEC", 10.0)

    prepare_calls: list[Path] = []
    remove_calls: list[Path] = []

    def fake_prepare(work_dir: Path, target: Path) -> explorer_checkout.Checkout:
        prepare_calls.append(target)
        target.mkdir(parents=True, exist_ok=True)
        return explorer_checkout.Checkout(work_dir, target, target)

    def fake_remove(checkout: explorer_checkout.Checkout) -> None:
        remove_calls.append(checkout.root)
        if checkout.root.exists():
            checkout.root.rmdir()

    monkeypatch.setattr(explorer_checkout, "prepare", fake_prepare)
    monkeypatch.setattr(explorer_checkout, "remove", fake_remove)

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()
    record_seq = 100

    async def fake_run_child(child: Any, *, on_record: Any, cwd: Path, **kwargs: Any) -> ChildResult:
        nonlocal record_seq
        record_seq += 1
        rec_id = record_seq
        await on_record(rec_id)
        if cwd.name == "1":
            first_started.set()
            await release_first.wait()
        else:
            second_started.set()
        output = json.dumps({"summary": f"done {cwd.name}", "findings": [], "open_questions": [], "confidence": "high"})
        pool.records[rec_id] = {"id": rec_id, "status": "completed", "cost_usd": 0.02, "output_text": output}
        return ChildResult(output=output, record_id=rec_id, cost_usd=0.02)

    monkeypatch.setattr(subagents.spawn, "run_child", fake_run_child)

    async def scenario() -> None:
        service = subagents.SpawnService(tmp_path / "runtime", pool=pool)
        first_task = asyncio.create_task(service.run(1))
        await asyncio.wait_for(first_started.wait(), 5)
        assert len(prepare_calls) == 1

        second_task = asyncio.create_task(service.run(2))
        await asyncio.sleep(0.15)
        # Queued explorer must wait on the slot event without calling explorer_checkout.prepare.
        assert len(prepare_calls) == 1
        assert not second_started.is_set()
        assert "t" in service._slot_events

        released_at = time.monotonic()
        release_first.set()
        await asyncio.wait_for(second_started.wait(), 2)
        wake_latency = time.monotonic() - released_at
        # Woken by slot release event, far below SLOT_WAIT_FALLBACK_SEC (10s).
        assert wake_latency < 1.5
        res1, res2 = await asyncio.wait_for(asyncio.gather(first_task, second_task), 5)
        assert res1["state"] == "answered"
        assert res2["state"] == "answered"
        assert len(prepare_calls) == 2
        assert len(remove_calls) == 2

    asyncio.run(scenario())


def test_full_external_slot_skips_explorer_checkout_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _FakePool(tmp_path / "repo", max_concurrency=1)
    (tmp_path / "repo").mkdir()
    pool.add_spawn(1, state="asking")
    pool.add_spawn(2, state="queued")
    _patch_fake_db(monkeypatch, pool)

    prepare_calls: list[Path] = []
    monkeypatch.setattr(explorer_checkout, "prepare", lambda work_dir, target: prepare_calls.append(target))

    async def scenario() -> None:
        service = subagents.SpawnService(tmp_path / "runtime", pool=pool)
        result = await service.run(2)
        assert result["state"] == "queued"
        assert prepare_calls == []

    asyncio.run(scenario())


@pytest.mark.parametrize("detached", [False, True])
def test_collect_kept_cleans_up_checkout_unless_redetached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detached: bool,
) -> None:
    pool = _FakePool(tmp_path / "repo", max_concurrency=1)
    row = pool.add_spawn(42, state="asking", child_record_id=7)
    output = json.dumps({"summary": "kept", "findings": [], "open_questions": [], "confidence": "high"})
    pool.records[7] = {
        "id": 7,
        "status": "completed",
        "cost_usd": 0.01,
        "output_text": output,
        "created_at": datetime.now(timezone.utc),
    }
    _patch_fake_db(monkeypatch, pool)

    runtime_root = tmp_path / "runtime"
    home_dir = runtime_root / ".local" / "explorer-homes" / "explorer-kept-42"
    checkout_dir = runtime_root / ".local" / "explorers" / "42"
    for directory in (home_dir, checkout_dir):
        directory.mkdir(parents=True)
        (directory / "artifact.txt").write_text("data", encoding="utf-8")

    handle = SimpleNamespace(state=KeptRunState.DETACHED if detached else KeptRunState.ENDED)

    async def fake_run_kept_child(*args: Any, **kwargs: Any) -> Any:
        if detached:
            raise subagents.spawn.ChildDetached()
        return SimpleNamespace(timed_out=False)

    monkeypatch.setattr(subagents.spawn, "run_kept_child", fake_run_kept_child)

    async def scenario() -> None:
        service = subagents.SpawnService(runtime_root, pool=pool)
        service._handles[42] = handle
        manifest = {"run_id": "explorer-kept-42", "timeout_s": 30}
        result = await service._collect_kept(row, handle, SimpleNamespace(), SimpleNamespace(), manifest)
        if detached:
            assert result["state"] == "asking"
            assert home_dir.exists()
            assert checkout_dir.exists()
        else:
            assert result["state"] == "answered"
            assert not home_dir.exists()
            assert not checkout_dir.exists()

    asyncio.run(scenario())


def test_cancelling_race_with_completion_wakes_queued_explorer_promptly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _FakePool(tmp_path / "repo", max_concurrency=1)
    (tmp_path / "repo").mkdir()
    pool.add_spawn(1)
    pool.add_spawn(2)
    _patch_fake_db(monkeypatch, pool)
    monkeypatch.setattr(subagents, "SLOT_WAIT_FALLBACK_SEC", 10.0)

    def fake_prepare(work_dir: Path, target: Path) -> explorer_checkout.Checkout:
        target.mkdir(parents=True, exist_ok=True)
        return explorer_checkout.Checkout(work_dir, target, target)

    def fake_remove(checkout: explorer_checkout.Checkout) -> None:
        if checkout.root.exists():
            checkout.root.rmdir()

    monkeypatch.setattr(explorer_checkout, "prepare", fake_prepare)
    monkeypatch.setattr(explorer_checkout, "remove", fake_remove)

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    cancel_paused = asyncio.Event()
    release_cancel = asyncio.Event()
    second_started = asyncio.Event()
    record_seq = 200

    async def fake_run_child(child: Any, *, on_record: Any, cwd: Path, **kwargs: Any) -> ChildResult:
        nonlocal record_seq
        record_seq += 1
        rec_id = record_seq
        pool.records[rec_id] = {"id": rec_id, "status": "running", "cost_usd": 0.01, "output_text": ""}
        await on_record(rec_id)
        if cwd.name == "1":
            first_started.set()
            await release_first.wait()
        else:
            second_started.set()
        output = json.dumps({"summary": f"done {cwd.name}", "findings": [], "open_questions": [], "confidence": "high"})
        pool.records[rec_id] = {"id": rec_id, "status": "completed", "cost_usd": 0.02, "output_text": output}
        return ChildResult(output=output, record_id=rec_id, cost_usd=0.02)

    async def pause_end_record(record_id: int, reason: str, *, pool: Any = None) -> None:
        cancel_paused.set()
        await release_cancel.wait()

    monkeypatch.setattr(subagents.spawn, "run_child", fake_run_child)
    monkeypatch.setattr(llm_records, "end_record_interrupted", pause_end_record)

    async def scenario() -> None:
        service = subagents.SpawnService(tmp_path / "runtime", pool=pool)

        async def noop_end_process(row: Any) -> None:
            # Let the running child return normally concurrently with CANCELLING rather than via CancelledError.
            release_first.set()

        monkeypatch.setattr(service, "_end_process", noop_end_process)

        first_task = asyncio.create_task(service.run(1))
        await asyncio.wait_for(first_started.wait(), 5)

        second_task = asyncio.create_task(service.run(2))
        await asyncio.sleep(0.05)
        assert not second_started.is_set()

        # Start cancellation: moves spawn 1 to CANCELLING and lets _run(1) finish and run _clear_active concurrently.
        cancel_task = asyncio.create_task(service.cancel(1))
        await asyncio.wait_for(cancel_paused.wait(), 5)
        first_res = await asyncio.wait_for(first_task, 5)
        assert first_res["state"] == "cancelling"
        await asyncio.sleep(0.05)
        # Spawn 2 must stay waiting for the CANCELLING slot instead of exiting early as queued.
        assert not second_task.done()
        assert not second_started.is_set()

        released_at = time.monotonic()
        release_cancel.set()
        await asyncio.wait_for(second_started.wait(), 2)
        assert time.monotonic() - released_at < 1.5
        cancel_res, res2 = await asyncio.wait_for(asyncio.gather(cancel_task, second_task), 5)
        assert cancel_res["state"] == "cancelled"
        assert res2["state"] == "answered"
        assert not service._active_spawns
        assert not service._cancelling_spawns

    asyncio.run(scenario())


def test_cancel_preserves_active_tracking_when_asking_to_cancelling_fails_or_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _FakePool(tmp_path / "repo", max_concurrency=1)
    _patch_fake_db(monkeypatch, pool)

    async def scenario() -> None:
        service = subagents.SpawnService(tmp_path / "runtime", pool=pool)

        # 1. DB error during ASKING -> CANCELLING leaves _active_spawns intact.
        pool.add_spawn(10, state="asking")
        service._mark_active("t", 10)
        original_move = agent_spawns.move

        async def failing_move(*args: Any, **kwargs: Any) -> Any:
            raise TimeoutError("db timeout")

        monkeypatch.setattr(agent_spawns, "move", failing_move)
        with pytest.raises(TimeoutError, match="db timeout"):
            await service.cancel(10)
        assert 10 in service._active_spawns.get("t", set())
        assert not service._cancelling_spawns

        # 2. Concurrent transition to FINISHING (move returns None) leaves _active_spawns intact.
        async def race_to_finishing(spawn_id: int, new_state: Any, *, expect: Any = None, pool: Any = None, **kw: Any) -> Any:
            pool.spawns[spawn_id]["state"] = "finishing"
            return None

        monkeypatch.setattr(agent_spawns, "move", race_to_finishing)
        res = await service.cancel(10)
        assert res["state"] == "finishing"
        assert 10 in service._active_spawns.get("t", set())
        assert not service._cancelling_spawns

        # 3. Concurrent transition to CANCELLING (owned by another cancel) also leaves _active_spawns intact.
        pool.spawns[10]["state"] = "asking"

        async def race_to_cancelling(spawn_id: int, new_state: Any, *, expect: Any = None, pool: Any = None, **kw: Any) -> Any:
            pool.spawns[spawn_id]["state"] = "cancelling"
            return None

        monkeypatch.setattr(agent_spawns, "move", race_to_cancelling)
        res = await service.cancel(10)
        assert res["state"] == "cancelling"
        assert 10 in service._active_spawns.get("t", set())

        # 4. Concurrent transition to terminal FINISHED states (cancelled, answered) clears _active_spawns cleanly.
        for terminal in ("cancelled", "answered"):
            pool.spawns[10]["state"] = "asking"
            service._mark_active("t", 10)

            async def race_to_terminal(
                spawn_id: int, new_state: Any, *, expect: Any = None, pool: Any = None, _t: str = terminal, **kw: Any
            ) -> Any:
                pool.spawns[spawn_id]["state"] = _t
                return None

            monkeypatch.setattr(agent_spawns, "move", race_to_terminal)
            res = await service.cancel(10)
            assert res["state"] == terminal
            assert 10 not in service._active_spawns.get("t", set())
        monkeypatch.setattr(agent_spawns, "move", original_move)

    asyncio.run(scenario())
