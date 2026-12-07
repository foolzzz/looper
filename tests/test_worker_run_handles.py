"""Hosted Worker runs keep the pool's lifecycle, accounting and room contracts."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import proc_tree
from looper.agents.bus import MessageBus
from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
from looper.agents.ops.room import RoomOps
from looper.agents.room import RoomInput
from looper.agents.run_usage import Usage
from looper.agents.runtimes import ADAPTERS, CostSource, RoomPush
from looper.agents.runtimes.api.loop import ToolCall
from looper.agents.runtimes.channel import RunStartError
from looper.agents.runtimes.claude_code import ClaudeCodeRuntime
from looper.agents.runtimes.pricing import usage_event
from looper.agents.tiers import worker
from looper.agents.tiers.planner import PlanStep, PlannerAgent, TaskPlan
from looper.agents.tiers.worker import WorkerConfig, WorkerPool
from tests.run_handle_support import ScriptedRun
from tests.runtime_model_helpers import builtin_launch


def _events() -> list[dict[str, Any]]:
    return [{"type": "system", "subtype": "init", "session_id": "hosted-session"},
            {"type": "result", "subtype": "success", "is_error": False,
             "result": json.dumps({"status": "completed", "summary": "done", "changed_files": {}})}]


def _item(root: Path, worker_id: str = "w1") -> MessageEnvelope:
    return MessageEnvelope.create(
        source=planner_address("t1"), target=worker_address(worker_id), message_type=MessageType.WORK_ITEM,
        payload={"task_id": "s1", "parent_task_id": "t1", "instruction": "do it",
                 "context": {"work_dir": str(root)}},
    )


@asynccontextmanager
async def _pool(root: Path, monkeypatch: pytest.MonkeyPatch, *runs: ScriptedRun,
                timeout: int = 0, cap: float | None = None, drain=None):
    calls: list[dict[str, Any]] = []
    remaining = iter(runs)

    class Runtime(ClaudeCodeRuntime):
        hosts_runs = True

        def hosted_run(self, executable: str, **kwargs: Any) -> ScriptedRun:
            calls.append(kwargs)
            return next(remaining)

        def cost_source(self, provider: Any) -> CostSource:
            return CostSource.PROVIDER_PRICE if cap is not None else super().cost_source(provider)

    monkeypatch.setitem(ADAPTERS, "claude-code", Runtime())
    settings = replace(builtin_launch().settings, max_budget_usd=cap)
    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=settings))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(timeout, 0, "work")))
    monkeypatch.setattr(worker, "load_task_limit", AsyncMock(return_value=1))
    monkeypatch.setattr(proc_tree, "spawn", Mock(side_effect=AssertionError("a hosted run spawned a process")))
    bus = MessageBus(runtime_root=root)
    results: list[MessageEnvelope] = []
    bus.subscribe_topic(MessageType.WORK_RESULT, results.append)
    pool = WorkerPool(config=WorkerConfig(), runtime_root=root, drain=drain)
    await pool.start(bus)
    try:
        yield pool, calls, results
    finally:
        await pool.stop()
        await bus.shutdown()


async def _finish(pool: WorkerPool, root: Path, worker_id: str = "w1", *, attempt_id: int | None = None) -> None:
    item = _item(root, worker_id)
    item.payload["attempt_id"] = attempt_id
    await pool._dispatch(item)
    await pool._tasks[worker_id]
    await asyncio.sleep(0)  # the done callback releases the slot
    assert worker_id not in pool._slots and worker_id not in pool._active


def test_account_wait_precedes_record_and_process_start(tmp_path, monkeypatch, agent_db):
    from looper.agents import admission
    from datetime import datetime, timezone

    waiting, granted = asyncio.Event(), asyncio.Event()
    grant_time = None

    @asynccontextmanager
    async def slot(provider_id, lane, *, owner, **kwargs):
        assert provider_id == "prov-claude-subscription" and owner == "w1"
        waiting.set()
        await granted.wait()
        yield

    monkeypatch.setattr(admission, "slot", slot)
    monkeypatch.setattr(admission, "enabled", lambda: True)
    monkeypatch.setattr(admission, "recorded", AsyncMock())
    run = ScriptedRun(_events())

    async def scenario():
        nonlocal grant_time
        async with _pool(tmp_path, monkeypatch, run) as (pool, _, results):
            execute_once = pool._execute_once

            async def execute(ctx, fallbacks):
                assert ctx.started_at >= grant_time  # queued time is not a kept run's execution time
                return await execute_once(ctx, fallbacks)

            monkeypatch.setattr(pool, "_execute_once", execute)
            await pool._dispatch(_item(tmp_path))
            await waiting.wait()
            assert "w1" in pool._slots  # task limit is acquired before account admission
            agent_db.start_record.assert_not_awaited()
            assert run.launch_calls == 0
            grant_time = datetime.now(timezone.utc)
            granted.set()
            await pool._tasks["w1"]
            assert run.launch_calls == 1 and results[0].payload["status"] == "completed"

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("scope", ["turns", "runs"])
def test_frozen_account_waiter_does_not_block_drain(tmp_path, monkeypatch, agent_db, scope):
    from datetime import datetime, timedelta, timezone
    from looper.agents import admission
    from looper.agents.drain import DrainState, DrainScope
    from looper.db import profile_registry, provider_limits

    async def scenario():
        c = admission.Controller()
        c.active = True
        provider = "prov-claude-subscription"
        c.states[provider] = admission.Account(
            state=admission.AdmissionState.FROZEN,
            until=datetime.now(timezone.utc) + timedelta(hours=2),
        )
        monkeypatch.setattr(admission, "_controller", c)
        monkeypatch.setattr(admission, "slot", c.slot)
        monkeypatch.setattr(admission, "RECHECK_SECONDS", .01)
        monkeypatch.setattr(profile_registry, "get_provider", AsyncMock(
            return_value={"id": provider, "name": "Synthetic account", "max_concurrency": 1,
                          "vendor_type": "anthropic"}))
        monkeypatch.setattr(provider_limits, "windows", AsyncMock(return_value=[]))
        monkeypatch.setattr(admission, "worker_lane", AsyncMock(return_value=admission.Lane.USER_TASK))
        monkeypatch.setattr(admission, "recorded", AsyncMock())
        waiting = asyncio.Event()
        drain = DrainState()
        run = ScriptedRun(_events(), hold=True)
        async with _pool(tmp_path, monkeypatch, run, drain=drain) as (pool, _, results):
            async def activity(*args, **kwargs):
                if c.waiters:
                    waiting.set()

            monkeypatch.setattr(pool, "_activity", activity)
            await pool._dispatch(_item(tmp_path))
            task = pool._tasks["w1"]
            await waiting.wait()
            assert "w1" in pool._slots and len(c.waiters) == 1
            agent_db.start_record.assert_not_awaited()
            status = drain.begin(DrainScope(scope))
            assert status["phase"] == "drained"
            assert status["waiting"]["runs"] == []

            # Even a recovered account cannot start this queued run during the drain.
            c.states[provider] = admission.Account()
            await c.wake()
            await asyncio.sleep(.03)
            assert run.launch_calls == 0 and not results
            drain.cancel()
            await c.wake()
            await run.started.wait()
            assert len(pool.drain_waiting()["runs"]) == 1
            run.release.set()
            await task
            assert results[0].payload["status"] == "completed"
            assert not c.running and not c.waiters

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_hosted_run_completes_without_a_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              agent_db: Any) -> None:
    run = ScriptedRun(_events())

    async def scenario() -> None:
        async with _pool(tmp_path, monkeypatch, run) as (pool, calls, results):
            await _finish(pool, tmp_path)
            assert results[0].payload["status"] == "completed"
            assert agent_db.start_record.await_args.kwargs["metadata"]["command"] == run.command
            assert "process_confinement" not in agent_db.start_record.await_args.kwargs["metadata"]
            assert all("process_confinement" not in call.args[1] for call in agent_db.add_metadata.await_args_list)
            assert agent_db.finish_record.await_args.kwargs["status"] == "completed"
            assert calls[0]["tools"] is None
            assert run.launch_calls == run.wait_calls == 1 and run.end_calls == 0

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize(("setting_error", "reason"), [
    (None, "sandbox_unavailable"),
    (RuntimeError("policy lookup failed"), "policy_unreadable"),
])
def test_confinement_refuses_hosted_run_before_factory(tmp_path, monkeypatch, agent_db, setting_error, reason):
    from looper.agents import process_confinement

    monkeypatch.setattr(worker.worker_confinement.system_settings, "get_settings", AsyncMock(
        return_value={process_confinement.MODE_KEY: "enforced"}, side_effect=setting_error))
    fallback = AsyncMock()
    monkeypatch.setattr(WorkerPool, "_fallback_profile", fallback)
    run = ScriptedRun(_events())

    async def scenario():
        async with _pool(tmp_path, monkeypatch, run) as (pool, calls, results):
            await _finish(pool, tmp_path)
            assert results[0].payload["status"] == "failed"
            assert results[0].payload["process_confinement"]["reason"] == reason
            assert not calls
            assert run.launch_calls == 0
            fallback.assert_not_awaited()

    asyncio.run(scenario())


def test_exempt_hosted_project_can_run(tmp_path, monkeypatch, agent_db):
    from looper.agents import process_confinement

    monkeypatch.setattr(worker.worker_confinement.system_settings, "get_settings", AsyncMock(
        return_value={process_confinement.MODE_KEY: "enforced"}))
    monkeypatch.setattr(WorkerPool, "_task_project", AsyncMock(return_value={
        "id": "project", "name": "Project", "work_dir": str(tmp_path)}))
    lookup = AsyncMock(return_value={"sandbox_exemption": "exempt", "sandbox_exemption_reason": "External runner"})
    monkeypatch.setattr(worker.worker_confinement.projects, "get_project", lookup)
    run = ScriptedRun(_events())
    launch_run = run.launch
    decision = {"mode": "exempt", "reason": "exempt", "detail": "External runner"}

    async def launch():
        agent_db.add_metadata.assert_any_await(1, {"process_confinement": decision})
        await launch_run()

    monkeypatch.setattr(run, "launch", launch)

    async def scenario():
        async with _pool(tmp_path, monkeypatch, run) as (pool, calls, results):
            await _finish(pool, tmp_path)
            assert results[0].payload["status"] == "completed"
            lookup.assert_awaited_once_with("project")
            assert len(calls) == run.launch_calls == 1
            assert any(call.kwargs["metadata"].get("process_confinement", {}).get("mode") == "exempt"
                       for call in agent_db.insert_activity.await_args_list if call.kwargs.get("metadata"))

    asyncio.run(scenario())


def test_hosted_exemption_is_scoped_to_the_task_project(tmp_path, monkeypatch, agent_db):
    from looper.agents import process_confinement

    monkeypatch.setattr(worker.worker_confinement.system_settings, "get_settings", AsyncMock(
        return_value={process_confinement.MODE_KEY: "enforced"}))
    projects = {
        "project-a": {"id": "project-a", "name": "Exempt", "work_dir": str(tmp_path),
                      "sandbox_exemption": "exempt", "sandbox_exemption_reason": "External runner"},
        "project-b": {"id": "project-b", "name": "Enforced", "work_dir": str(tmp_path),
                      "sandbox_exemption": None, "sandbox_exemption_reason": None},
    }
    monkeypatch.setattr(worker.worker_confinement.projects, "get_project", AsyncMock(side_effect=projects.get))
    monkeypatch.setattr(WorkerPool, "_task_project", AsyncMock(
        side_effect=lambda task_id, worker_id: projects[task_id]))
    run = ScriptedRun(_events())

    async def scenario():
        async with _pool(tmp_path, monkeypatch, run, ScriptedRun(_events())) as (pool, calls, _):
            exempt = _item(tmp_path)
            exempt.payload["parent_task_id"] = "project-a"
            enforced = _item(tmp_path, "w2")
            enforced.payload["parent_task_id"] = "project-b"
            assert (await pool._execute(exempt))["status"] == "completed"
            result = await pool._execute(enforced)
            assert result["status"] == "failed"
            assert result["process_confinement"]["reason"] == "sandbox_unavailable"
            assert len(calls) == run.launch_calls == 1

    asyncio.run(scenario())


def test_enforced_confinement_refuses_pi_runner(tmp_path, monkeypatch, agent_db):
    from looper.agents import process_confinement
    from looper.agents.agent_settings import AgentSettings
    from looper.agents.profile_registry import LegacyProviderSpec, RuntimeSpec
    from looper.agents.runtimes import ApiProtocol, AuthKind
    from looper.agents.runtimes.pi_runner import PiRunnerRuntime
    from tests.runtime_model_helpers import resolved_profile

    runtime = PiRunnerRuntime(None, pi=None)
    monkeypatch.setitem(ADAPTERS, "pi", runtime)
    factory = Mock(side_effect=AssertionError("required confinement must prevent a hosted Pi launch"))
    monkeypatch.setattr(runtime, "hosted_run", factory)
    provider = LegacyProviderSpec("prov-test", "Test endpoint", AuthKind.API_KEY,
                                  frozenset({ApiProtocol.OPENAI_RESPONSES}), api_key="synthetic")
    spec = RuntimeSpec("rt-pi", "Pi runner", "pi", "", runtime.capabilities)
    profile = resolved_profile("profile-pi", "Pi runner", spec, provider, "synthetic-model")
    monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=AgentSettings(profile=profile)))
    monkeypatch.setattr(worker, "_load_settings", AsyncMock(return_value=worker.WorkerSettings(0, 0, "work")))
    monkeypatch.setattr(worker.worker_confinement.system_settings, "get_settings", AsyncMock(
        return_value={process_confinement.MODE_KEY: "enforced"}))
    pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)

    result = asyncio.run(pool._execute(_item(tmp_path)))

    assert result["status"] == "failed"
    assert result["process_confinement"]["reason"] == "sandbox_unavailable"
    factory.assert_not_called()


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("task_id", ["t1", ""])
def test_run_lifecycle_logs_name_the_task_and_step(tmp_path, monkeypatch, agent_db, caplog, review, task_id):
    caplog.set_level("INFO", logger=worker.__name__)
    events = _events()
    if review:
        events[-1]["result"] = json.dumps({"passed": True, "summary": "checked", "findings": []})
    run = ScriptedRun(events)

    async def scenario():
        async with _pool(tmp_path, monkeypatch, run) as (pool, _, _):
            limit = AsyncMock(return_value=0)
            monkeypatch.setattr(worker, "load_task_limit", limit)
            item = _item(tmp_path)
            item.payload["parent_task_id"] = task_id
            item.payload["step_key"] = "human-label"
            if review:
                item = replace(item, message_type=MessageType.VERIFY_REQUEST)
            await pool._dispatch(item)
            await asyncio.sleep(0)  # the run reaches its slot wait
            assert not run.launch_calls
            limit.return_value = 1
            await pool.recheck()
            await pool._tasks["w1"]
        assert run.launch_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 5))
    for fragment in ("dispatching", "waits:", "starting run:", "run started"):
        lines = [record.message for record in caplog.records if fragment in record.message]
        assert len(lines) == 1
        assert f'{"reviewer" if review else "worker"} w1' in lines[0]
        if task_id:
            assert "task=t1 step=s1" in lines[0]
        else:
            assert "task=" not in lines[0] and "step=" not in lines[0]


@pytest.mark.parametrize("reason", ["kill", "timeout", "cap"])
def test_hosted_run_is_ended_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                agent_db: Any, reason: str) -> None:
    from looper.agents import attempts

    finished = AsyncMock()
    monkeypatch.setattr(attempts, "worker_started", AsyncMock())
    monkeypatch.setattr(attempts, "worker_finished", finished)
    events = _events()
    if reason == "cap":
        events.insert(1, usage_event(None, Usage(input_tokens=1_000_000, output_tokens=0,
                                               cache_read_tokens=0, cache_creation_tokens=0)))
    run = ScriptedRun(events, hold=reason != "cap")

    async def scenario() -> None:
        async with _pool(tmp_path, monkeypatch, run, timeout=1 if reason == "timeout" else 0,
                         cap=.01 if reason == "cap" else None) as (pool, _, results):
            if reason == "kill":
                await pool._dispatch(_item(tmp_path))
                await run.started.wait()
                assert await pool.kill("w1")
                assert results == []
            else:
                await _finish(pool, tmp_path, attempt_id=41)
                assert results[0].payload["status"] == "failed"
                assert ("timeout_seconds" if reason == "timeout" else "per-run spend cap") in results[0].payload["error"]
                finished.assert_awaited_once_with(
                    41, worker.RunOutcome.RUN_FAILED,
                    attempts.RunFailure.TIMEOUT if reason == "timeout" else attempts.RunFailure.RUN_CAP)
            assert run.end_calls == 1 and not pool._slots
        assert run.end_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("error", ["the pi runner has no free session (CAPACITY)", "session handshake failed"])
def test_hosted_start_failure_fails_like_a_missing_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                           agent_db: Any, error: str) -> None:
    failed = ScriptedRun([], launch_error=RunStartError(error))
    next_run = ScriptedRun(_events())

    async def scenario() -> None:
        async with _pool(tmp_path, monkeypatch, failed, next_run) as (pool, _, results):
            await _finish(pool, tmp_path)
            assert results[0].payload["status"] == "failed"
            assert results[0].payload["error"] == f"Cannot start Claude Code: {error}"
            assert agent_db.finish_record.await_args.kwargs["status"] == "failed"
            assert failed.end_calls == 1 and failed.release.is_set()
            await _finish(pool, tmp_path, "w2")
            assert results[1].payload["status"] == "completed" and next_run.launch_calls == 1
        assert failed.end_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("push", [RoomPush.NONE, RoomPush.USER_TURN])
def test_hosted_run_gets_room_tools_in_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                             agent_db: Any, push: RoomPush) -> None:
    run = ScriptedRun(_events(), hold=True)

    async def scenario() -> None:
        async with _pool(tmp_path, monkeypatch, run) as (pool, calls, results):
            monkeypatch.setattr(ADAPTERS["claude-code"], "room_push", push)
            room = Mock(presence_changed=AsyncMock(), first_turn=AsyncMock(return_value="room"),
                        roster=AsyncMock(return_value={"members": []}))
            ops = RoomOps(room, url="http://127.0.0.1:1")
            issue = Mock(wraps=ops.issue)
            monkeypatch.setattr(ops, "issue", issue)
            monkeypatch.setattr(ops, "library_with_server", AsyncMock(side_effect=AssertionError("MCP file written")))
            pool.room_ops = ops
            await pool._dispatch(_item(tmp_path))
            task = pool._tasks["w1"]
            await run.started.wait()
            tools = calls[0]["tools"]
            token = tools._token
            listing = ops.listing("Bearer " + token)
            assert listing
            assert [(spec.name, spec.description, spec.schema) for spec in await tools.specs()] == [
                (tool["name"], tool["description"], tool["inputSchema"]) for tool in listing]
            assert ops.authorized("Bearer " + token) and issue.call_count == 1
            mode = RoomInput.PULL if push is RoomPush.NONE else RoomInput.PUSHED_WAITS
            assert issue.call_args.kwargs["mode"] is mode
            room.first_turn.assert_awaited_once_with("t1", issue.call_args.args[1], mode=mode)
            inbox = next(tool for tool in listing if tool["name"] == "looper_room_inbox")
            assert ("waiting report" in inbox["description"]) is (mode is RoomInput.PUSHED_WAITS)
            invalid = await tools.call(ToolCall("bad-call", "looper_room_roster", "[]"))
            assert invalid.is_error and not invalid.ran
            live = await tools.call(ToolCall("live-call", "looper_room_roster", "{}"))
            assert not live.is_error and live.ran
            assert json.loads(live.text) == {"status": "ok", "result": {"members": []}}
            run.release.set()
            await task
            assert results[0].payload["status"] == "completed"
            answer = await tools.call(ToolCall("call", "looper_room_roster", "{}"))
            assert answer.is_error and "this run's token no longer works" in answer.text
            assert not ops._files

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_dropped_input_reaches_the_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any) -> None:
    async def scenario() -> None:
        events = [*_events()[:1],
                  {"type": "system", "subtype": "steer_applied", "runner": {"after_request_id": "request-1"}},
                  {"type": "system", "subtype": "steer_dropped", "runner": {"reason": "turn_ended"}},
                  *_events()[1:]]
        async with _pool(tmp_path, monkeypatch, ScriptedRun(events, dropped_input=["late steer"])) as (
                pool, _, results):
            await _finish(pool, tmp_path)
            assert results[0].payload["missed_input"] == ["late steer"]
            phases = [call.kwargs["summary"] for call in agent_db.insert_activity.await_args_list
                      if call.kwargs["kind"] == "phase"]
            assert phases.count("Planner message reached the model in the run's turn (after request request-1)") == 1
            assert phases.count("Planner message dropped (turn_ended); kept for the Planner's decision") == 1

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_pool_stop_ends_hosted_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any) -> None:
    run = ScriptedRun(_events(), hold=True)

    async def scenario() -> None:
        async with _pool(tmp_path, monkeypatch, run) as (pool, _, results):
            await pool._dispatch(_item(tmp_path))
            await run.started.wait()
            await pool.stop()
            assert run.end_calls == 1 and not pool._slots and not pool._active and results == []
        assert run.end_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("stop", ["kill", "pool_stop"])
def test_stopped_hosted_run_keeps_dropped_steers_for_the_next_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any, stop: str,
) -> None:
    class DroppingRun(ScriptedRun):
        async def end(self) -> None:
            # The runner reports accepted steers as dropped while releasing the session.
            self._dropped.extend(self.inputs)
            await super().end()

    run = DroppingRun(_events(), hold=True)

    async def scenario() -> None:
        async with _pool(tmp_path, monkeypatch, run) as (pool, _, results):
            planner = PlannerAgent(task_id="t1", runtime_root=tmp_path)
            step = PlanStep(step_id="s1", index=0, instruction="do it", status="dispatched", worker_id="w1")
            plan = TaskPlan(plan_id="p1", goal_id="g1", requirement="build it", work_dir=str(tmp_path),
                            steps=[step], status="executing")
            planner._bus, planner._plan = pool._bus, plan
            turn = AsyncMock(return_value='```json\n{"decision": "fail", "reason": "stopped"}\n```')
            monkeypatch.setattr(planner, "_turn", turn)
            monkeypatch.setattr(planner, "_apply_decision", AsyncMock())
            kills: list[MessageEnvelope] = []
            pool._bus.subscribe_topic(MessageType.KILL_WORK_RESULT, kills.append)
            await asyncio.sleep(0)  # register the pool's real bus consumers
            await pool._dispatch(_item(tmp_path))
            await run.started.wait()
            await planner._nudge_worker(plan, step, "use the public API")
            assert len(run.inputs) == 1 and step.missed_messages == []
            if stop == "kill":
                await planner._kill_and_decide(plan, step, "wrong direction")
                assert kills[0].payload == {"killed": True, "missed_input": run.inputs}
                assert results == []
            else:
                await pool.stop()
                assert len(results) == 1
                assert results[0].payload["status"] == "stopped"
                assert results[0].payload["missed_input"] == run.inputs
                await planner._handle_work_result(results[0])
            turn.assert_awaited_once()
            message = turn.await_args.args[0]
            assert message.startswith("[DECISION]") and "use the public API" in message
            assert agent_db.store.steps["t1"]["s1"]["missed_messages"] == run.inputs
            assert agent_db.finish_record.await_args.kwargs["status"] == "interrupted"
            assert run.end_calls == 1 and not pool._active and not pool._slots

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_process_start_failure_keeps_its_result_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_db: Any,
) -> None:
    monkeypatch.setattr(proc_tree, "spawn", AsyncMock(side_effect=FileNotFoundError("missing executable")))
    end = AsyncMock()
    monkeypatch.setattr(worker.ProcessRun, "end", end)

    async def scenario() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        results: list[MessageEnvelope] = []
        bus.subscribe_topic(MessageType.WORK_RESULT, results.append)
        await pool.start(bus)
        try:
            await _finish(pool, tmp_path)
            assert results[0].payload["status"] == "failed"
            assert results[0].payload["error"] == "Cannot start Claude Code: missing executable"
            assert "missed_input" not in results[0].payload
            assert agent_db.finish_record.await_args.kwargs["status"] == "failed"
        finally:
            await pool.stop()
            await bus.shutdown()
        end.assert_not_awaited()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_channel_start_exception_ends_the_hosted_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                   agent_db: Any) -> None:
    run = ScriptedRun([], start_error=RuntimeError("session refused the turn"))

    async def scenario() -> None:
        async with _pool(tmp_path, monkeypatch, run) as (pool, _, results):
            await _finish(pool, tmp_path)
            assert run.end_calls == 1 and run.wait_calls == 0
            assert results[0].payload["status"] == "failed"
            assert results[0].payload["error"] == "session refused the turn"
            assert agent_db.finish_record.await_args.kwargs["status"] != "running"

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("task_id, task_cap, spent", [("t1", 8, "3.5"), ("t1", 8, None),
                                                      ("t1", None, 0), ("", 8, 0)])
def test_run_limits_read_task_costs_only_when_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  agent_db: Any, task_id: str, task_cap: float | None,
                                                  spent: str | float | None) -> None:
    costs = AsyncMock(return_value={"t1": {"cost_usd": spent}})
    monkeypatch.setattr(worker.db_llm_records, "task_costs", costs)
    launch = builtin_launch()
    launch = replace(launch, settings=replace(launch.settings, max_budget_usd=2))
    limits = WorkerPool._run_limits(launch, {"task_budget_usd": task_cap}, task_id)
    cap = task_cap if task_id else None
    assert asyncio.run(limits()) == {"run_cap": 2, "task_cap": cap,
                                     "task_spent": (float(spent) if spent is not None else None) if cap else 0}
    if cap is not None:
        costs.assert_awaited_once_with([task_id])
    else:
        costs.assert_not_awaited()


def test_kept_handle_is_fenced_before_the_activity_write_returns(tmp_path, monkeypatch, agent_db):
    from looper.agents.kept_run import KeptRun, KeptRunState, KeeperSettings

    async def scenario():
        monkeypatch.setattr(proc_tree, '_spawns_fenced', False)
        spawn = AsyncMock(side_effect=AssertionError('a fenced keeper started'))
        monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
        bus = MessageBus(runtime_root=tmp_path)
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path, keeper=KeeperSettings(1))
        seen = []

        async def lose_lock(**values):
            if values.get('kind') == 'tool_use' and values.get('metadata', {}).get('cwd'):
                handle = pool._active['w1'].handle
                assert isinstance(handle, KeptRun)
                proc_tree.fence_spawns()
                pool.fence_kept()
                seen.append(handle)
                await asyncio.sleep(0)
                raise RuntimeError('database fenced while writing activity')

        monkeypatch.setattr(worker.db_activity, 'insert_activity', AsyncMock(side_effect=lose_lock))
        await pool.start(bus)
        try:
            await _finish(pool, tmp_path)
            assert len(seen) == 1 and seen[0].state is KeptRunState.FENCED
            assert not seen[0].run_dir.exists()
            spawn.assert_not_awaited()
            assert not pool._recorders
        finally:
            await pool.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("review", [False, True])
def test_profile_error_uses_fallback_without_an_extra_dispatch(tmp_path, monkeypatch, agent_db, review):
    async def scenario():
        events = _events()
        if review:
            events[-1]["result"] = json.dumps({"passed": True, "summary": "checked", "findings": []})
        run = ScriptedRun(events)
        async with _pool(tmp_path, monkeypatch, run) as (pool, _, results):
            good = builtin_launch().settings
            bad = replace(good, profile=replace(good.profile, id="dev", fallback_profile_id=good.profile.id),
                          profile_error="profile unavailable")
            monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=bad))
            monkeypatch.setattr(worker, "fallback_settings", AsyncMock(return_value=good), raising=False)
            item = _item(tmp_path)
            if review:
                item = replace(item, message_type=MessageType.VERIFY_REQUEST)
                pool._bus.subscribe_topic(MessageType.VERIFY_RESULT, results.append)
            await pool._dispatch(item)
            await pool._tasks["w1"]
            assert len(results) == 1
            assert results[0].payload["passed"] if review else results[0].payload["status"] == "completed"
            assert results[0].payload["fallback"] == [{"from": "dev", "to": good.profile.id,
                                                        "reason": "profile_error"}]
            assert agent_db.add_metadata.await_args.args[1]["fallback_from"] == "dev"
            assert agent_db.start_record.await_count == 1

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("trigger", ["exit", "init_model", "start"])
def test_failed_run_before_first_model_event_repeats_the_same_attempt(tmp_path, monkeypatch, agent_db, trigger):
    class FailedRun(ScriptedRun):
        async def wait(self):
            self.wait_calls += 1
            return 2

    events = [{"type": "system", "subtype": "init", "model": "example-model"}] \
        if trigger == "init_model" else []
    first = FailedRun(events,
                      launch_error=RunStartError("unavailable") if trigger == "start" else None)
    second = ScriptedRun(_events())

    async def scenario():
        async with _pool(tmp_path, monkeypatch, first, second) as (pool, calls, results):
            monkeypatch.setattr(ADAPTERS["claude-code"], "first_event_known", True, raising=False)
            good = builtin_launch().settings
            bad = replace(good, profile=replace(good.profile, id="dev", fallback_profile_id=good.profile.id))
            monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=bad))
            monkeypatch.setattr(worker, "fallback_settings", AsyncMock(return_value=good), raising=False)
            await _finish(pool, tmp_path)
            assert len(results) == 1 and results[0].payload["status"] == "completed"
            assert len(calls) == 2 and second.launch_calls == 1
            records = agent_db.start_record.await_args_list
            assert len(records) == 2 and {c.kwargs["agent_id"] for c in records} == {"w1"}
            assert {c.kwargs["metadata"]["step_id"] for c in records} == {"s1"}
            assert first.prompt == second.prompt if trigger != "start" else second.prompt
            assert agent_db.add_metadata.await_args.args[1]["fallback_from"] == "dev"
            if trigger == "start":
                assert first.end_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("boundary", ["unknown", "model_event", "zero_exit", "no_fallback", "timeout"])
def test_runs_outside_the_fallback_boundary_are_not_repeated(tmp_path, monkeypatch, agent_db, boundary):
    class FailedRun(ScriptedRun):
        async def wait(self):
            self.wait_calls += 1
            return 0 if boundary == "zero_exit" else 2

    events = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}}] \
        if boundary == "model_event" else []
    first, second = FailedRun(events, hold=boundary == "timeout"), ScriptedRun(_events())

    async def scenario():
        async with _pool(tmp_path, monkeypatch, first, second,
                         timeout=1 if boundary == "timeout" else 0) as (pool, calls, results):
            monkeypatch.setattr(ADAPTERS["claude-code"], "first_event_known", boundary != "unknown", raising=False)
            good = builtin_launch().settings
            bad = replace(good, profile=replace(good.profile, id="dev",
                          fallback_profile_id=None if boundary == "no_fallback" else good.profile.id))
            monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=bad))
            monkeypatch.setattr(worker, "fallback_settings", AsyncMock(
                return_value=None if boundary == "no_fallback" else good), raising=False)
            await _finish(pool, tmp_path)
            assert len(calls) == 1 and second.launch_calls == 0
            assert results[0].payload["status"] == "failed" and "fallback" not in results[0].payload
            assert agent_db.start_record.await_count == 1
            if boundary == "timeout":
                assert "timeout_seconds" in results[0].payload["error"]
                assert first.end_calls == 1
                assert agent_db.finish_record.await_count == 1
                assert agent_db.finish_record.await_args.kwargs["status"] == "failed"

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_two_fallback_switches_are_recorded_in_order(tmp_path, monkeypatch, agent_db):
    async def scenario():
        first = ScriptedRun([], launch_error=RunStartError("first unavailable"))
        second = ScriptedRun([], launch_error=RunStartError("second unavailable"))
        third = ScriptedRun(_events())
        async with _pool(tmp_path, monkeypatch, first, second, third) as (pool, _, results):
            final = builtin_launch().settings
            middle = replace(final, profile=replace(final.profile, id="middle", fallback_profile_id=final.profile.id))
            initial = replace(final, profile=replace(final.profile, id="initial", fallback_profile_id="middle"))
            monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=initial))
            monkeypatch.setattr(worker, "fallback_settings", AsyncMock(side_effect=[middle, final]))
            await _finish(pool, tmp_path)
            history = [{"from": "initial", "to": "middle", "reason": "start_error"},
                       {"from": "middle", "to": final.profile.id, "reason": "start_error"}]
            assert results[0].payload["fallback"] == history
            notes = [call.args[1] for call in agent_db.add_metadata.await_args_list if "fallback" in call.args[1]]
            assert [note["fallback"] for note in notes] == [history[:1], history]

    asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("last_failure", ["timeout", "after_model_event"])
def test_fallback_history_survives_final_timeout(tmp_path, monkeypatch, agent_db, last_failure):
    async def scenario():
        first = ScriptedRun([], launch_error=RunStartError("unavailable"), dropped_input=["keep this"])
        events = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}}] \
            if last_failure == "after_model_event" else []
        second = ScriptedRun(events, hold=True, dropped_input=["and this"])
        async with _pool(tmp_path, monkeypatch, first, second, timeout=1) as (pool, _, results):
            monkeypatch.setattr(ADAPTERS["claude-code"], "first_event_known", True)
            good = builtin_launch().settings
            bad = replace(good, profile=replace(good.profile, id="dev", fallback_profile_id=good.profile.id))
            monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=bad))
            monkeypatch.setattr(worker, "fallback_settings", AsyncMock(return_value=good))
            await _finish(pool, tmp_path)
            assert results[0].payload["status"] == "failed"
            assert results[0].payload["fallback"] == [{"from": "dev", "to": good.profile.id,
                                                        "reason": "start_error"}]
            assert results[0].payload["missed_input"] == ["keep this", "and this"]
            assert second.end_calls == 1

    asyncio.run(asyncio.wait_for(scenario(), 5))
