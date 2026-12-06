"""PostgreSQL tests for ``gate`` side-run persistence, staleness, and profile-deletion races."""

from __future__ import annotations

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
from looper.agents.tiers.planner import PlannerAgent, PlanStep, TaskPlan
from looper.agents.user_gates import AgendaItem, AgendaStatus, Gate, GateState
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
