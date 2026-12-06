"""PostgreSQL tests for ``gate`` side-run persistence, staleness, and profile-deletion races."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import model_use_override, model_use_settings, profile_registry
from looper.agents.agent_settings import AgentSettings, AgentType
from looper.agents.claude_cli import ResidentTurn
from looper.agents.profile_registry import (
    Endpoint,
    ModelSpec,
    ProviderSpec,
    ResolvedAgentProfile,
    ResolvedModel,
    RuntimeSpec,
)
from looper.agents.run_usage import Usage
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, ResidentSession, VendorType
from looper.agents.tiers import planner as planner_mod
from looper.agents.tiers.planner import PlannerAgent, PlannerTurnError, PlanStep, TaskPlan
from looper.agents.user_gates import AgendaItem, AgendaStatus, Gate, GateState, GateSummary
from looper.db import model_use_profiles, plans as db_plans, projects, tasks, user_gates as db_user_gates
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


class _OneTurnSideSession(ResidentSession):
    def __init__(self, label: str, reply_text: str, on_turn: Any = None) -> None:
        self._label = label
        self._reply_text = reply_text
        self._on_turn = on_turn
        self._started = False
        self._command: list[str] = []

    @property
    def label(self) -> str:
        return self._label

    @property
    def started(self) -> bool:
        return self._started

    @property
    def pid(self) -> int | None:
        return 9101 if self._started else None

    @property
    def command(self) -> list[str]:
        return list(self._command)

    @property
    def totals(self) -> Usage:
        return Usage()

    def stale(self, signature: Any) -> bool:
        return False

    async def start(self, command: list[str], *, cwd: str, signature: Any, env: Any = None,
                    totals: Any = None, autonomous: Any = None, price: Any = None, **kwargs: Any) -> None:
        self._started = True
        self._command = list(command)

    async def run_turn(self, text: str, on_event: Any, **kwargs: Any) -> ResidentTurn:
        if self._on_turn is not None:
            await self._on_turn()
        event = {
            "type": "result", "subtype": "success", "is_error": False,
            "session_id": f"side-{self._label}", "result": self._reply_text, "total_cost_usd": 0.01,
        }
        await on_event(event)
        return ResidentTurn(result_event=event, usage=Usage(input_tokens=20, output_tokens=10, cost_usd=0.01))

    async def stop(self, *, kill: bool = False) -> None:
        self._started = False


async def _seed_task_with_open_gate(pool: Any, root: Path, task_id: str) -> tuple[TaskPlan, PlanStep, dict[str, Any]]:
    project = await projects.create_project(name=f"proj-{task_id}", work_dir=str(root), pool=pool)
    await tasks.create_task(
        task_id=task_id, requirement="ship storage", project_id=project["id"],
        title="Storage task", status="running", work_dir=str(root), pool=pool,
    )
    opened_at = datetime.now(timezone.utc)
    initial_agenda = (
        AgendaItem("q1", "Which database?", ("PostgreSQL", "SQLite"), AgendaStatus.OPEN, ""),
    )
    gate = Gate(topic="storage", agenda=initial_agenda, state=GateState.OPEN, opened_at=opened_at)
    step = PlanStep(
        step_id=f"{task_id}-g1", index=0, key="g1", instruction="Discuss storage",
        status="waiting_user", gate=gate,
    )
    plan = TaskPlan(
        plan_id=f"plan-{task_id}", goal_id=f"goal-{task_id}", requirement="ship storage",
        work_dir=str(root), project_id=project["id"], status="executing", steps=[step],
    )
    await db_plans.save(
        task_id, plan=plan.row(), steps=[planner_mod._step_row(step)],
        gates=[gate.row(step.step_id)], pool=pool,
    )
    _gate_row, added = await db_user_gates.add_user_message(
        task_id, "g1", {"kind": "message", "text": "Use PostgreSQL", "via": "dashboard"}, pool=pool,
    )
    assert added is not None
    return plan, step, added


def test_gate_side_run_stale_failure_preserves_newer_agenda_in_postgres(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """When a newer gate turn commits to PostgreSQL while a side run is in flight, the stale failure keeps
    the newer agenda, cursor and round count while still counting the failure and posting an error notice."""
    from tests.test_planner_agent import reply

    async def check(pool: Any) -> None:
        plan, step, user_msg = await _seed_task_with_open_gate(pool, tmp_path, "t-gate-stale-pg")
        newer_agenda = (
            AgendaItem("q1", "Which database?", ("PostgreSQL", "SQLite"), AgendaStatus.RESOLVED, "PostgreSQL 16"),
            AgendaItem("q2", "Which pool size?", (), AgendaStatus.OPEN, ""),
        )

        async def write_newer_gate_to_postgres() -> None:
            newer_gate = Gate(
                topic="storage", agenda=newer_agenda, state=GateState.DISCUSSING,
                delivered_through=int(user_msg["id"]), turns=1, opened_at=step.gate.opened_at,
            )
            await db_plans.save(
                "t-gate-stale-pg", gates=[newer_gate.row(step.step_id)], pool=pool,
            )

        real_adapter = ADAPTERS["claude-code"]
        provider = ProviderSpec("prov-stale-pg", "stale-pg", VendorType.CUSTOM, AuthKind.API_KEY, api_key="k")
        model = ModelSpec("m-stale-pg", provider.id, "claude-sonnet-5-5", ApiProtocol.ANTHROPIC_MESSAGES)
        resolved = ResolvedModel(model, provider, Endpoint(provider.id, ApiProtocol.ANTHROPIC_MESSAGES, "https://example.invalid/v1"))
        override_profile = ResolvedAgentProfile(
            "prof-stale-pg", "claude-code/sonnet-5-5",
            RuntimeSpec("rt-stale-pg", "claude-code", "claude-code", capabilities=real_adapter.capabilities),
            model.id, resolved_model=resolved,
        )
        override_settings = AgentSettings(profile=override_profile)

        monkeypatch.setattr(
            planner_mod, "load_override_settings",
            AsyncMock(return_value=override_settings),
        )
        real_resident = real_adapter.resident_session
        stale_reply = reply({
            "reply": "Stale reply", "gate": "continue",
            "agenda": [{"id": "q1", "question": "Which database?", "status": "open"}],
            "action": "none",
        })

        def make_resident(label: str):
            if ".gate." in label:
                return _OneTurnSideSession(label, stale_reply, on_turn=write_newer_gate_to_postgres)
            return real_resident(label)

        monkeypatch.setattr(real_adapter, "resident_session", make_resident)

        planner = PlannerAgent(task_id="t-gate-stale-pg", runtime_root=tmp_path)
        planner._plan = plan
        await planner._gate_turn(plan, step, [user_msg])

        persisted = await db_user_gates.get("t-gate-stale-pg", "g1", pool=pool)
        assert persisted is not None
        # Newer agenda, cursor and round count survived in PostgreSQL.
        assert persisted["agenda"] == [item.view() for item in newer_agenda]
        assert persisted["delivered_through"] == int(user_msg["id"])
        assert persisted["turns"] == 1
        # Failure was still counted and noticed.
        assert persisted["failures"] == 1
        assert persisted["failed_through"] == int(user_msg["id"])
        assert persisted["failed_at"] is not None
        messages = await db_user_gates.thread(step.step_id, pool=pool)
        assert any(
            m["role"] == "looper" and m["kind"] == "error" and "persisted_cursor_advanced" in m["text"]
            for m in messages
        )

    run_db(check, monkeypatch, timeout=45)


def test_gate_override_profile_deleted_after_pin_read_counts_failure_and_notices(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Deleting a pinned gate profile right after reading the pin returns typed OverrideUnavailable:
    no SettingsError escapes, the gate counts the failure and posts an error notice, and main Planner never runs."""

    async def check(pool: Any) -> None:
        monkeypatch.setattr(profile_registry, "_login_modules", lambda: {})
        plan, step, user_msg = await _seed_task_with_open_gate(pool, tmp_path, "t-gate-deleted-pin")
        prof_id = "prof-ephemeral-gate-race"
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "SELECT $1, $1, runtime_id, model_id FROM agent_profiles WHERE id = 'agent-claude-code-sonnet-5-5'",
            prof_id,
        )
        await model_use_settings.set_use("gate", prof_id, operator=True)

        real_selected = model_use_profiles.selected
        raced = False

        async def select_then_delete(use_id: str, **kwargs: Any) -> str | None:
            nonlocal raced
            selected_id = await real_selected(use_id, **kwargs)
            if use_id == "gate" and selected_id == prof_id and not raced:
                raced = True
                await model_use_settings.clear_use("gate", operator=True)
                await profile_registry.delete_profile(prof_id)
            return selected_id

        monkeypatch.setattr(model_use_profiles, "selected", select_then_delete)

        planner = PlannerAgent(task_id="t-gate-deleted-pin", runtime_root=tmp_path)
        planner._plan = plan
        ask_spy = AsyncMock(side_effect=AssertionError("main Planner must never run when gate override vanishes"))
        monkeypatch.setattr(planner, "_ask", ask_spy)

        # Must NOT raise SettingsError or leak a traceback!
        await planner._gate_turn(plan, step, [user_msg])

        assert raced is True
        assert ask_spy.await_count == 0
        persisted = await db_user_gates.get("t-gate-deleted-pin", "g1", pool=pool)
        assert persisted is not None
        assert persisted["delivered_through"] == 0
        assert persisted["failures"] == 1
        assert persisted["failed_through"] == int(user_msg["id"])
        assert persisted["failed_at"] is not None
        messages = await db_user_gates.thread(step.step_id, pool=pool)
        assert any(
            m["role"] == "looper" and m["kind"] == "error" and "gate override unavailable" in m["text"]
            for m in messages
        )

    run_db(check, monkeypatch, timeout=45)


def test_gate_concurrent_failures_preserve_count_monotonic_timestamps_and_matching_notices(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Two overlapping gate failures in real PostgreSQL (A computes first with earlier timestamp/cursor,
    B commits first with later timestamp/cursor, then A commits) must end with failures=2, two notices
    matching counts 1 and 2, and monotonic failed_at/failed_through."""

    async def check(pool: Any) -> None:
        task_id = "t-gate-concurrent-fail"
        plan_a, step_a, msg1 = await _seed_task_with_open_gate(pool, tmp_path, task_id)
        _gate_row, msg2 = await db_user_gates.add_user_message(
            task_id, "g1", {"kind": "message", "text": "And enable SSL", "via": "dashboard"}, pool=pool,
        )
        assert msg2 is not None
        assert int(msg2["id"]) > int(msg1["id"])

        row_for_b = await db_user_gates.get(task_id, "g1", pool=pool)
        assert row_for_b is not None
        step_b = PlanStep(
            step_id=step_a.step_id, index=0, key="g1", instruction="Discuss storage",
            status="waiting_user", gate=Gate.from_row(row_for_b),
        )
        plan_b = TaskPlan(
            plan_id=plan_a.plan_id, goal_id=plan_a.goal_id, requirement=plan_a.requirement,
            work_dir=plan_a.work_dir, project_id=plan_a.project_id, status="executing", steps=[step_b],
        )

        t1 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 6, 10, 5, 0, tzinfo=timezone.utc)
        times = iter([t1, t2])

        class _Clock(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return next(times, t2)

        monkeypatch.setattr(planner_mod, "datetime", _Clock)
        monkeypatch.setattr(planner_mod, "load_override_settings", AsyncMock(return_value=None))

        real_record_failure = db_user_gates.record_failure
        a_reached_write = asyncio.Event()
        b_finished_write = asyncio.Event()
        call_order: list[str] = []

        async def interleaved_record_failure(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
            if not call_order:
                call_order.append("A_enter")
                a_reached_write.set()
                await b_finished_write.wait()
                # Run A's write while another connection is checked out so two PostgreSQL connections participate.
                async with pool.acquire():
                    result = await real_record_failure(*args, **kwargs)
                call_order.append("A_commit")
                return result
            call_order.append("B_enter")
            result = await real_record_failure(*args, **kwargs)
            call_order.append("B_commit")
            b_finished_write.set()
            return result

        monkeypatch.setattr(db_user_gates, "record_failure", interleaved_record_failure)

        planner_a = PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        planner_a._plan = plan_a
        monkeypatch.setattr(planner_a, "_ask", AsyncMock(side_effect=PlannerTurnError("failure-a")))

        planner_b = PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        planner_b._plan = plan_b
        monkeypatch.setattr(planner_b, "_ask", AsyncMock(side_effect=PlannerTurnError("failure-b")))

        async def run_b() -> None:
            await a_reached_write.wait()
            await planner_b._gate_turn(plan_b, step_b, [msg1, msg2])

        await asyncio.gather(
            planner_a._gate_turn(plan_a, step_a, [msg1]),
            run_b(),
        )

        assert call_order == ["A_enter", "B_enter", "B_commit", "A_commit"]
        persisted = await db_user_gates.get(task_id, "g1", pool=pool)
        assert persisted is not None
        assert persisted["failures"] == 2
        assert persisted["failed_through"] == int(msg2["id"])
        assert persisted["failed_at"] == t2
        assert step_a.gate is not None and step_a.gate.failures == 2 and step_a.gate.failed_at == t2

        thread = await db_user_gates.thread(step_a.step_id, pool=pool)
        errors = [m for m in thread if m["role"] == "looper" and m["kind"] == "error"]
        assert len(errors) == 2
        # Notice 1 (B, committed first as failure 1) schedules retry 1 (1 min);
        # Notice 2 (A, committed second as failure 2) schedules retry 2 (5 min).
        assert "failure-b" in errors[0]["text"] and "it tries again in 1 min" in errors[0]["text"]
        assert "failure-a" in errors[1]["text"] and "it tries again in 5 min" in errors[1]["text"]

        activities = await pool.fetch(
            "SELECT summary FROM activity WHERE task_id = $1 AND kind = 'error'",
            task_id,
        )
        summaries = [row["summary"] for row in activities]
        assert any("(failure 1)" in s and "failure-b" in s for s in summaries)
        assert any("(failure 2)" in s and "failure-a" in s for s in summaries)

    run_db(check, monkeypatch, timeout=45)


@pytest.mark.parametrize("closed_state", ["passed", "cancelled"])
def test_gate_failure_on_already_closed_gate_makes_no_update_and_no_notice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, closed_state: str,
) -> None:
    """When a gate row is already closed before a failed turn writes back, zero gate columns change
    and zero error notices or error activities are inserted."""

    async def check(pool: Any) -> None:
        task_id = f"t-gate-closed-fail-{closed_state}"
        plan, step, msg1 = await _seed_task_with_open_gate(pool, tmp_path, task_id)
        monkeypatch.setattr(planner_mod, "load_override_settings", AsyncMock(return_value=None))

        closed_snapshot: dict[str, Any] = {}

        async def close_then_fail(*_args: Any, **_kwargs: Any) -> Any:
            closed_at = datetime(2026, 12, 6, 11, 0, 0, tzinfo=timezone.utc)
            if closed_state == "passed":
                closed_gate = Gate(
                    topic="storage",
                    agenda=(AgendaItem("q1", "Which database?", ("PostgreSQL", "SQLite"), AgendaStatus.RESOLVED, "PostgreSQL"),),
                    state=GateState.PASSED,
                    summary=GateSummary(decisions=("PostgreSQL",)),
                    delivered_through=int(msg1["id"]),
                    turns=1,
                    opened_at=step.gate.opened_at,
                    closed_at=closed_at,
                )
            else:
                closed_gate = Gate(
                    topic="storage",
                    agenda=step.gate.agenda,
                    state=GateState.CANCELLED,
                    resolution="resolved elsewhere",
                    delivered_through=int(msg1["id"]),
                    turns=0,
                    opened_at=step.gate.opened_at,
                    closed_at=closed_at,
                )
            await db_plans.save(task_id, gates=[closed_gate.row(step.step_id)], pool=pool)
            row = await pool.fetchrow("SELECT * FROM task_user_gates WHERE step_id = $1", step.step_id)
            assert row is not None
            closed_snapshot["row"] = dict(row)
            closed_snapshot["messages"] = await db_user_gates.thread(step.step_id, pool=pool)
            raise PlannerTurnError("late turn failed after gate closed")

        planner = PlannerAgent(task_id=task_id, runtime_root=tmp_path)
        planner._plan = plan
        monkeypatch.setattr(planner, "_ask", close_then_fail)

        await planner._gate_turn(plan, step, [msg1])

        after_row = await pool.fetchrow("SELECT * FROM task_user_gates WHERE step_id = $1", step.step_id)
        assert after_row is not None
        assert dict(after_row) == closed_snapshot["row"]
        assert after_row["state"] == closed_state
        assert after_row["failures"] == 0
        assert after_row["failed_through"] == 0
        assert after_row["failed_at"] is None

        after_messages = await db_user_gates.thread(step.step_id, pool=pool)
        assert after_messages == closed_snapshot["messages"]
        assert not any(m["role"] == "looper" and m["kind"] == "error" for m in after_messages)

        activities = await pool.fetch(
            "SELECT summary FROM activity WHERE task_id = $1 AND kind = 'error'",
            task_id,
        )
        assert activities == []

    run_db(check, monkeypatch, timeout=45)


def test_record_failure_row_lock_serializes_concurrent_postgres_connections(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Two simultaneous db.user_gates.record_failure transactions on separate PostgreSQL connections
    serialize on the gate row lock: connection B blocks until connection A commits, then computes
    count=2 and preserves monotonic failed_at/failed_through."""

    async def check(pool: Any) -> None:
        task_id = "t-gate-row-lock-pg"
        _plan, step, msg1 = await _seed_task_with_open_gate(pool, tmp_path, task_id)
        _gate_row, msg2 = await db_user_gates.add_user_message(
            task_id, "g1", {"kind": "message", "text": "Second message", "via": "dashboard"}, pool=pool,
        )
        assert msg2 is not None

        t_later = datetime(2026, 12, 6, 12, 5, 0, tzinfo=timezone.utc)
        t_earlier = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
        conn1_locked = asyncio.Event()
        release_conn1 = asyncio.Event()
        conn2_built = asyncio.Event()

        def build_conn1(updated: dict[str, Any]) -> dict[str, Any]:
            conn1_locked.set()
            return {
                "step_id": step.step_id, "role": "looper", "kind": "error",
                "text": f"conn1 failure={updated['failures']}",
            }

        def build_conn2(updated: dict[str, Any]) -> dict[str, Any]:
            conn2_built.set()
            return {
                "step_id": step.step_id, "role": "looper", "kind": "error",
                "text": f"conn2 failure={updated['failures']}",
            }

        # Wrap pool.acquire so we can hold conn1's transaction open after its UPDATE acquires the row lock,
        # while conn2 starts its own transaction on a second PostgreSQL connection and blocks on the lock.
        real_acquire = pool.acquire
        original_execute = db_user_gates._ADD_MESSAGE

        async def run_conn1() -> dict[str, Any] | None:
            # Hold a live row-locking transaction on conn1 while conn2 calls db_user_gates.record_failure.
            async with real_acquire() as conn1, conn1.transaction():
                row1 = await conn1.fetchrow(
                    "UPDATE task_user_gates "
                    "SET state = CASE WHEN state = 'open' THEN 'discussing' ELSE state END, "
                    "    failures = CASE WHEN $2 <= failed_through THEN failures + 1 ELSE 1 END, "
                    "    failed_through = GREATEST(failed_through, $2), "
                    "    failed_at = GREATEST(COALESCE(failed_at, $3), $3), "
                    "    updated_at = now() "
                    "WHERE step_id = $1 AND state IN ('open', 'discussing') "
                    "RETURNING *",
                    step.step_id, int(msg2["id"]), t_later,
                )
                assert row1 is not None and row1["failures"] == 1
                await conn1.execute(
                    original_execute.replace("RETURNING *", ""),
                    *db_user_gates._message_args(task_id, build_conn1(dict(row1))),
                )
                await release_conn1.wait()
                return dict(row1)

        async def run_conn2() -> dict[str, Any] | None:
            await conn1_locked.wait()
            task = asyncio.create_task(
                db_user_gates.record_failure(
                    step.step_id, task_id,
                    failed_through=int(msg1["id"]),
                    failed_at=t_earlier,
                    build_message=build_conn2,
                    pool=pool,
                )
            )
            # While conn1 still holds the row lock, conn2 must NOT have completed its UPDATE or built its notice.
            await asyncio.sleep(0.15)
            assert not conn2_built.is_set() and not task.done()
            release_conn1.set()
            return await task

        res1, res2 = await asyncio.gather(run_conn1(), run_conn2())
        assert res1 is not None and res1["failures"] == 1
        assert res2 is not None and res2["failures"] == 2
        assert res2["failed_through"] == int(msg2["id"])
        assert res2["failed_at"] == t_later

        persisted = await db_user_gates.get(task_id, "g1", pool=pool)
        assert persisted is not None
        assert persisted["failures"] == 2
        assert persisted["failed_through"] == int(msg2["id"])
        assert persisted["failed_at"] == t_later
        errors = [m["text"] for m in await db_user_gates.thread(step.step_id, pool=pool) if m["kind"] == "error"]
        assert errors == ["conn1 failure=1", "conn2 failure=2"]

    run_db(check, monkeypatch, timeout=45)
