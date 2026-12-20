"""Digital Employee coordinator & Live Worker progress, activity, cost, and trace visibility tests."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import api_v1, run_tree
from looper.agents.agent_settings import AgentSettings, Layer
from looper.agents.live_workers import LiveWorkerPool, WorkerSessionSpec
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address
from looper.agents.profile_registry import builtin_resolved_profile
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.runtimes.live_session import LiveTurnResult
from looper.agents.tiers.journal import progress_notes
from looper.agents.v1_domains.costs import TASK_COST
from looper.db import (
    activity as db_activity,
    journal as db_journal,
    live_workers as db_live_workers,
    llm_records as db_llm_records,
    projects as db_projects,
    tasks as db_tasks,
)
from tests.db_support import DSN, run_db


# --- Pure unit tests (run without PostgreSQL) ---


def test_live_worker_role_filters_and_run_kind_sql_invariants() -> None:
    assert db_llm_records.run_kind_of("live-lw-abc123") == "worker"
    assert db_llm_records.run_kind_of("worker-1") == "worker"
    assert db_llm_records.run_kind_of("reviewer-1") == "reviewer"

    case_sql = db_llm_records.run_kind_case("r.agent_id")
    assert "r.agent_id LIKE 'live-lw-%'" in case_sql
    assert "r.metadata->>'role_kind'" in case_sql
    assert "r.metadata" in db_llm_records._RUN_SPEND_ROLE
    assert "live-lw-%" in db_llm_records._ROLE_FILTERS["worker"]
    assert "live-lw-%" in db_llm_records._ROLE_FILTERS["reviewer"]


def test_live_worker_record_metadata_extracts_profile_and_seat() -> None:
    settings = AgentSettings(profile=builtin_resolved_profile(), profile_source=Layer.ROLE)
    handle = SimpleNamespace(
        seat_key="backend@work",
        dispatch_id="lw-1234567890ab",
        role_kind="work",
        role_key="backend",
        dispatch_kind="task",
        work_dir="/tmp/repo",
        specialist_id=None,
        launch_settings=settings,
        session=SimpleNamespace(runtime_type="claude-code"),
    )
    meta = LiveWorkerPool._build_record_metadata(handle)
    assert meta["seat"] == "backend@work"
    assert meta["seat_key"] == "backend@work"
    assert meta["role_kind"] == "work"
    assert meta["profile"]["name"] == settings.profile.name
    assert meta["profile"]["source"] == "role"
    assert meta["profile"]["runtime"]["type"] == "claude-code"
    assert meta["model_choice"]["model"] == settings.profile.model

    normalized = db_llm_records.normalize_record_metadata(meta)
    assert "presentation" in normalized


# --- Full PostgreSQL integration tests ---


class _TraceLiveSession:
    """Fake LiveChatSession emitting realistic Claude-style or delta-only stream events."""

    def __init__(
        self,
        spec: WorkerSessionSpec,
        *,
        delta_only: bool = False,
        summary: str = "Implemented endpoint and verified tests",
        cost_usd: float = 0.08,
    ) -> None:
        self.spec = spec
        self.runtime_type = "claude-code"
        self.transport_mode = "duplex_chat"
        self._session_id = f"prov-{spec.seat_key}"
        self._delta_only = delta_only
        self._summary = summary
        self._cost_usd = cost_usd
        self._looper_launch_settings = AgentSettings(profile=builtin_resolved_profile(), profile_source=Layer.ROLE)

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def can_steer(self) -> bool:
        return True

    async def start(self) -> None:
        return None

    async def run_turn(self, prompt: str, on_event) -> LiveTurnResult:
        del prompt
        if self._delta_only:
            await on_event({"type": "stream_event", "event": {"delta": {"type": "thinking_delta", "thinking": "Inspecting module..."}}})
            await on_event({"type": "tool_call_start", "tool_use_id": "tc-1", "name": "Read", "label": "Reading app.py"})
            await on_event({"type": "tool_call_start", "tool_use_id": "tc-2", "name": "Read", "label": "Reading app.py again"})
            await on_event({"type": "tool_call_start", "tool_use_id": "tc-3", "name": "Bash", "label": "Running pytest"})
            await on_event({"type": "tool_result", "tool_use_id": "tc-1", "content": "file contents", "is_error": False})
            await on_event({"type": "stream_event", "event": {"delta": {"type": "text_delta", "text": "Delta final answer"}}})
        else:
            await on_event({
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "thinking", "thinking": "Checking the codebase structure."},
                        {"type": "tool_use", "id": "tu-1", "name": "Read", "input": {"path": "looper/db/llm_records.py"}},
                        {"type": "tool_use", "id": "tu-2", "name": "Read", "input": {"path": "looper/agents/run_tree.py"}},
                        {"type": "tool_use", "id": "tu-3", "name": "Bash", "input": {"command": "pytest -q"}},
                    ],
                },
            })
            await on_event({
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu-1", "content": "ok", "is_error": False},
                    ],
                },
            })
            await on_event({
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": self._summary}]},
            })
            await on_event({
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "num_turns": 2,
                "result": self._summary,
                "total_cost_usd": self._cost_usd,
            })
        return LiveTurnResult(
            outcome="succeeded",
            summary=self._summary,
            session_id=self._session_id,
            input_tokens=120,
            output_tokens=45,
            cache_read_tokens=300,
            cache_creation_tokens=20,
            total_input_tokens=440,
            cost_usd=self._cost_usd,
            model="claude-sonnet-4-5",
            files_modified=["looper/db/llm_records.py"],
        )

    async def steer(self, text: str) -> DeliveryResult:
        del text
        return DeliveryResult.ACCEPTED

    async def interrupt(self) -> bool:
        return True

    async def stop(self) -> None:
        return None


class _RecordingBroadcaster:
    def __init__(self) -> None:
        self.activities: list[tuple[str, dict[str, Any]]] = []
        self.topics: list[tuple[str, dict[str, Any]]] = []

    def publish(self, task_id: str, event: dict[str, Any], *, activity_row: dict[str, Any] | None = None) -> None:
        self.activities.append((task_id, activity_row or event))

    def publish_topic(self, topic: str, payload: dict[str, Any], *, task_id: str | None = None) -> None:
        del task_id
        self.topics.append((topic, payload))


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_employee_runs_costs_and_run_tree_include_coordinator_and_live_workers(tmp_path: Path) -> None:
    async def check(pool) -> None:
        proj = await db_projects.create_project(name="emp-trace", work_dir=str(tmp_path), pool=pool)
        emp_tid = "task-emp-trace-1"
        plan_tid = "task-plan-trace-1"
        for tid in (emp_tid, plan_tid):
            await db_tasks.create_task(
                task_id=tid,
                project_id=proj["id"],
                requirement="Verify visibility",
                work_dir=str(tmp_path),
                title=f"Title {tid}",
                pool=pool,
            )
        await db_live_workers.set_task_coordinator(
            emp_tid,
            coordinator_mode="employee",
            coordinator_session_key=f"task:web:{emp_tid}",
            pool=pool,
        )

        # Seed coordinator + live worker + live reviewer (one with NULL run_kind to test SQL fallback) on employee task.
        coord_id = await db_llm_records.start_record(
            agent_id="manager",
            task_id=emp_tid,
            metadata={"coordinator_mode": "employee"},
            pool=pool,
        )
        await db_llm_records.finish_record(
            coord_id, status="completed", cost_usd=0.12, model="claude-opus-4-1", output_text="Coordinated", pool=pool,
        )
        lw_work_id = await db_llm_records.start_record(
            agent_id="live-lw-aaa111222333",
            task_id=emp_tid,
            run_kind="worker",
            metadata={"seat_key": "backend@work", "role_kind": "work", "profile": {"name": "WorkerProf", "runtime": {"type": "claude-code", "name": "claude-code"}}},
            pool=pool,
        )
        await db_llm_records.finish_record(
            lw_work_id, status="completed", cost_usd=0.25, model="claude-sonnet-4-5", output_text="Built API", pool=pool,
        )
        lw_rev_id = await db_llm_records.start_record(
            agent_id="live-lw-bbb111222333",
            task_id=emp_tid,
            metadata={"seat_key": "reviewer@review", "role_kind": "review"},
            pool=pool,
        )
        # Clear run_kind to verify SQL fallback maps live-lw-% with role_kind='review' -> 'reviewer'.
        await pool.execute("UPDATE llm_records SET run_kind = NULL WHERE id = $1", lw_rev_id)
        await db_llm_records.finish_record(
            lw_rev_id, status="completed", cost_usd=0.05, model="claude-haiku-4-5", output_text="Approved", pool=pool,
        )
        # Validate TASK_COST schema before adding optional explorer child (TASK_COST schema covers planner/worker/reviewer/consult).
        base_costs = await db_llm_records.task_costs([emp_tid], pool=pool)
        api_v1.validate_arguments(TASK_COST, base_costs[emp_tid])

        # Child explorer spawned by live worker verifies parent seat_key propagation.
        child_id = await db_llm_records.start_record(
            agent_id="explorer-child-1",
            task_id=emp_tid,
            run_kind="explorer",
            parent_record_id=lw_work_id,
            pool=pool,
        )
        await db_llm_records.finish_record(
            child_id, status="completed", cost_usd=0.03, model="claude-haiku-4-5", output_text="Found files", pool=pool,
        )

        # Seed planner task with an operator Manager chat record -> MUST stay excluded!
        plan_mgr_id = await db_llm_records.start_record(agent_id="manager", task_id=plan_tid, pool=pool)
        await db_llm_records.finish_record(plan_mgr_id, status="completed", cost_usd=4.0, model="claude-opus-4-1", pool=pool)
        plan_wrk_id = await db_llm_records.start_record(agent_id="worker-legacy", task_id=plan_tid, pool=pool)
        await db_llm_records.finish_record(plan_wrk_id, status="completed", cost_usd=0.30, model="claude-sonnet-4-5", pool=pool)

        # 1. task_run_rows & process_record_runs on employee task
        emp_runs = await db_llm_records.task_run_rows(emp_tid, pool=pool)
        assert [r["id"] for r in emp_runs] == [coord_id, lw_work_id, lw_rev_id, child_id]
        by_id = {r["id"]: r for r in emp_runs}
        assert by_id[coord_id]["role"] == "planner"
        assert by_id[coord_id]["kind"] == "coordinator"
        assert by_id[lw_work_id]["role"] == "worker"
        assert by_id[lw_work_id]["kind"] == "worker"
        assert by_id[lw_work_id]["profile"]["name"] == "WorkerProf"
        assert by_id[lw_rev_id]["role"] == "reviewer"
        assert by_id[lw_rev_id]["kind"] == "reviewer"
        api_v1.validate_arguments(api_v1.find("POST", "/api/v1/runs/for_task").result, {"runs": emp_runs})

        emp_proc = await db_llm_records.process_record_runs(emp_tid, pool=pool)
        assert [r["id"] for r in emp_proc] == [coord_id, lw_work_id, lw_rev_id, child_id]
        assert emp_proc[0]["role"] == "planner"

        # 2. task_run_rows on planner task still excludes manager
        plan_runs = await db_llm_records.task_run_rows(plan_tid, pool=pool)
        assert [r["id"] for r in plan_runs] == [plan_wrk_id]

        # 3. list_records(role=...) classifies live workers & reviewers
        workers_listed = {r["id"] for r in await db_llm_records.list_records(role="worker", task_id=emp_tid, pool=pool)}
        reviewers_listed = {r["id"] for r in await db_llm_records.list_records(role="reviewer", task_id=emp_tid, pool=pool)}
        assert workers_listed == {lw_work_id}
        assert reviewers_listed == {lw_rev_id}

        # 4. task_costs includes coordinator + live workers + live reviewers on employee task,
        #    and keeps manager out of planner task cost_usd.
        costs = await db_llm_records.task_costs([emp_tid, plan_tid], pool=pool)
        emp_cost = costs[emp_tid]
        assert emp_cost["cost_usd"] == pytest.approx(0.45)
        assert emp_cost["runs"] == 4
        assert emp_cost["by_role"]["planner"] == {"cost_usd": 0.12, "runs": 1}
        assert emp_cost["by_role"]["worker"] == {"cost_usd": 0.25, "runs": 1}
        assert emp_cost["by_role"]["reviewer"] == {"cost_usd": 0.05, "runs": 1}
        assert emp_cost["by_role"]["explorer"] == {"cost_usd": 0.03, "runs": 1}
        assert emp_cost["manager_by_model"] == []

        plan_cost = costs[plan_tid]
        assert plan_cost["cost_usd"] == pytest.approx(0.30)
        assert plan_cost["runs"] == 1
        assert plan_cost["manager_by_model"][0]["cost_usd"] == pytest.approx(4.0)

        # 5. spend_since / task_spend / spend_analytics handle r.metadata without SQL ambiguity
        proj_spend = await db_llm_records.spend_since(None, project_id=proj["id"], pool=pool)
        assert float(proj_spend["provider_priced_usd"]) == pytest.approx(0.63)
        analytics = await db_llm_records.spend_analytics(None, project_id=proj["id"], pool=pool)
        assert analytics["total_tasks"] == 2

        # 6. run_tree.read includes employee coordinator + live workers + seat_key and matches task_costs
        tree = await run_tree.read(emp_tid, pool=pool)
        api_v1.validate_arguments(api_v1.find("POST", "/api/v1/runs/tree").result, tree)
        nodes = {n["id"]: n for n in tree["nodes"]}
        assert set(nodes) == {coord_id, lw_work_id, lw_rev_id, child_id}
        assert nodes[coord_id]["kind"] == "coordinator"
        assert nodes[lw_work_id]["kind"] == "worker"
        assert nodes[lw_work_id]["reason"] == "backend@work"
        assert nodes[lw_work_id]["seat"] == "backend@work"
        assert nodes[lw_work_id]["agent_id"] == "live-lw-aaa111222333"
        assert nodes[lw_rev_id]["kind"] == "reviewer"
        assert nodes[lw_rev_id]["reason"] == "reviewer@review"
        assert nodes[lw_rev_id]["seat"] == "reviewer@review"
        assert nodes[lw_rev_id]["agent_id"] == "live-lw-bbb111222333"
        assert nodes[child_id]["spawner"] == {"role": "worker", "seat": "backend@work"}
        tree_total = sum(
            Decimal(str(v))
            for n in tree["nodes"]
            if n["parent_record_id"] is None
            for v in n["subtree_cost"].values()
        )
        assert tree_total == Decimal(str(emp_cost["cost_usd"]))

        # Planner run_tree still excludes manager
        plan_tree = await run_tree.read(plan_tid, pool=pool)
        assert [n["id"] for n in plan_tree["nodes"]] == [plan_wrk_id]

    run_db(check)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_live_worker_lifecycle_writes_activity_phase_progress_and_record_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check(pool) -> None:
        proj = await db_projects.create_project(name="lw-life", work_dir=str(tmp_path), pool=pool)
        tid = "task-lw-lifecycle-1"
        await db_tasks.create_task(
            task_id=tid,
            project_id=proj["id"],
            requirement="Implement feature",
            work_dir=str(tmp_path),
            title="Implement feature",
            status="executing",
            pool=pool,
        )
        await db_live_workers.set_task_coordinator(
            tid,
            coordinator_mode="employee",
            coordinator_session_key=f"task:web:{tid}",
            pool=pool,
        )
        await db_live_workers.set_task_review_enabled(tid, False, pool=pool)
        broadcaster = _RecordingBroadcaster()
        sessions: dict[str, _TraceLiveSession] = {}

        def _factory(spec: WorkerSessionSpec) -> _TraceLiveSession:
            sess = _TraceLiveSession(spec, delta_only=(spec.seat_key == "delta@work"))
            sessions[spec.seat_key] = sess
            return sess

        pool_mgr = LiveWorkerPool(
            runtime_root=tmp_path / "runtime",
            broadcaster=broadcaster,
            session_factory=_factory,
            idle_ttl_seconds=60,
        )
        try:
            started = await pool_mgr.start_workers(
                task_id=tid,
                manager_id="manager",
                workers=[
                    {"seat_key": "backend@work", "title": "Backend API", "spec": "Build backend", "owned_paths": ["backend/"]},
                    {"seat_key": "delta@work", "title": "Delta Worker", "spec": "Run checks", "owned_paths": ["checks/"]},
                ],
                review_enabled=False,
            )
            assert len(started["workers"]) == 2

            # Phase should advance from pending -> working immediately on dispatch.
            task_row = await db_tasks.get_task(tid, pool=pool)
            assert task_row is not None and task_row["phase"] == "working"

            # Wait for both worker turns to finish and reach idle.
            for w in started["workers"]:
                did = w["dispatch_id"]
                deadline = asyncio.get_running_loop().time() + 5.0
                while asyncio.get_running_loop().time() < deadline:
                    row = await db_live_workers.get_dispatch(did, pool=pool)
                    if row is not None and row["state"] == "idle":
                        break
                    await asyncio.sleep(0.02)
                assert row is not None and row["state"] == "idle"

            # Verify llm_records + llm_record_events for BOTH Claude-style and delta-only workers.
            runs = await db_llm_records.task_run_rows(tid, pool=pool)
            assert len(runs) == 2
            for run in runs:
                assert run["role"] == "worker"
                assert run["profile"]["name"] is not None
                events = await db_llm_records.list_events(run["id"], pool=pool)
                types = [e["event"].get("type") for e in events]
                assert "system" in types
                assert "assistant" in types
                assert "user" in types
                assert "result" in types
                assert len(events) >= 4

            # Verify task_activity includes dispatch phase, throttled tool calls, and turn completion.
            acts = await db_activity.list_activity(tid, limit=100, pool=pool)
            act_kinds = [a["kind"] for a in acts]
            assert "phase" in act_kinds
            assert "tool" in act_kinds
            # For backend@work: 2 back-to-back Read calls at same instant throttle to 1, plus Bash -> 2 tool rows.
            backend_tools = [a for a in acts if a["worker"] == "@backend@work" and a["kind"] == "tool"]
            assert len(backend_tools) == 2
            assert {
                (json.loads(a["metadata"]) if isinstance(a["metadata"], str) else a["metadata"])["tool"]
                for a in backend_tools
            } == {"Read", "Bash"}
            # Broadcaster received live SSE pushes too.
            assert any(t == tid and row.get("kind") == "tool" for t, row in broadcaster.activities)

            # Verify record_worker_done emits activity & progress.
            await pool_mgr.record_worker_done(
                task_id=tid,
                seat_key="backend@work",
                outcome="succeeded",
                summary="API and tests green",
            )

            # Verify finish_task updates tasks.phase -> completed, writes activity & final progress.
            finished = await pool_mgr.finish_task(
                task_id=tid,
                status="completed",
                summary="All deliverables verified",
                skip_pending_review=True,
            )
            assert finished["status"] == "completed"
            final_task = await db_tasks.get_task_with_steps(tid, pool=pool)
            assert final_task is not None
            assert final_task["phase"] == "completed"
            notes = progress_notes(final_task["journal"])
            assert len(notes) >= 4
            assert notes[0]["now"] == "Completed"
            assert "All deliverables verified" in notes[0]["done"]
        finally:
            await pool_mgr.stop_all()

    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_manager_employee_coordinator_turn_updates_phase_activity_progress_and_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_api_v1_chat_session_controls_db import _manager

    async def check(pool) -> None:
        proj = await db_projects.create_project(name="mgr-coord", work_dir=str(tmp_path), pool=pool)
        tid = "task-mgr-coord-1"
        await db_tasks.create_task(
            task_id=tid,
            project_id=proj["id"],
            requirement="Coordinate workers",
            work_dir=str(tmp_path),
            title="Coordinate workers",
            status="executing",
            pool=pool,
        )
        await db_live_workers.set_task_coordinator(
            tid,
            coordinator_mode="employee",
            coordinator_session_key=f"task:web:{tid}",
            pool=pool,
        )

        broadcaster = _RecordingBroadcaster()
        mgr = _manager(tmp_path, monkeypatch)
        mgr._broadcaster = broadcaster

        # Verify helper methods directly + real _converse execution with a fake runtime.
        assert await mgr._is_employee_coordinator_task(tid) is True
        await mgr._advance_employee_task_phase(tid, "coordinating", only_from=("pending",))
        row = await db_tasks.get_task(tid, pool=pool)
        assert row is not None and row["phase"] == "coordinating"

        # Exercise _converse on an employee coordinator session with tool calls and final reply.
        from looper.agents.claude_cli import ClaudeRunRecorder, ResidentTurn
        from looper.agents.tiers.manager import AgentType, Launch, Prepared, RunState, TurnToken, TurnPhase

        class _FakeClaude:
            started = True
            shares_bridge = False
            pid = None
            totals = SimpleNamespace()
            command = ["claude"]

            async def run_turn(self, turn_text: str, on_event, **kwargs: Any) -> ResidentTurn:
                del turn_text, kwargs
                await on_event({"type": "tool_call_start", "tool_use_id": "c1", "name": "looper_worker_start", "label": "Dispatching workers"})
                await on_event({"type": "tool_call_start", "tool_use_id": "c2", "name": "looper_worker_start", "label": "Dispatching workers"})
                await on_event({"type": "tool_call_start", "tool_use_id": "c3", "name": "looper_task_status", "label": "Checking task status"})
                await on_event({
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "Dispatched backend worker and monitoring progress."}]},
                })
                res = {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "Dispatched backend worker and monitoring progress.",
                    "total_cost_usd": 0.04,
                }
                await on_event(res)
                return ResidentTurn(result_event=res, exit_code=0, session_started=True)

            async def stop(self, kill: bool = False) -> None:
                del kill

        env = MessageEnvelope.create(
            source=channel_address("web", f"task:web:{tid}"),
            target=manager_address("manager"),
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "Start coordinating", "channel_context": {"session_id": f"task:web:{tid}", "task_id": tid}},
            metadata={"task_id": tid, "target_session_key": f"task:web:{tid}"},
        )
        session = mgr._sessions["main"]
        session_proxy = SimpleNamespace(
            key=f"task:web:{tid}",
            route=session.route,
            claude=_FakeClaude(),
            session_id="coord-sess-1",
            session_runtime="claude-code",
            budget=None,
            account_rotation_pending=False,
            activity_cursor=None,
        )
        settings = AgentSettings(profile=builtin_resolved_profile(), profile_source=Layer.BUILTIN)
        launch = Launch(settings, role=AgentType.MANAGER, use_id="manager")
        recorder = ClaudeRunRecorder(
            agent_id="manager",
            task_id=tid,
            command=["claude"],
            cwd=str(tmp_path),
            input_text="Start coordinating",
            session_id="coord-sess-1",
            launch=launch,
        )
        await recorder.start()
        await recorder.annotate({"coordinator_mode": "employee"})
        run = RunState(recorder=recorder, command=["claude"], brief="", resuming=None)
        prepared = Prepared(
            session=session_proxy,
            message="Start coordinating",
            turn_text="Start coordinating",
            envelope=env,
            turn=None,
            note="",
            retried=False,
            launch=launch,
            run=run,
            prompt_file=tmp_path / "prompt.md",
            system_prompt=None,
            state=None,
            switch=None,
            quoted=None,
            delivery_followup=False,
            turn_started_sent=True,
        )
        tok = TurnToken(
            message_id=env.message_id,
            client_message_id=None,
            channel="web",
            chat=f"task:web:{tid}",
            received_at=datetime.now(timezone.utc),
            envelope=env,
        )
        tok.phase = TurnPhase.RUNNING
        mgr._bus = SimpleNamespace(publish=lambda *a, **kw: asyncio.sleep(0))
        ctx_tok = mgr._current.set(session_proxy)
        try:
            reply = await mgr._converse(tok, prepared)
        finally:
            mgr._current.reset(ctx_tok)

        assert "Dispatched backend worker" in reply
        rec = await db_llm_records.get_record(recorder.record_id, pool=pool)
        assert rec is not None and rec["metadata"]["coordinator_mode"] == "employee"

        acts = await db_activity.list_activity(tid, limit=50, pool=pool)
        tool_acts = [a for a in acts if a["kind"] == "tool"]
        phase_acts = [a for a in acts if a["kind"] == "phase"]
        assert len(tool_acts) == 2  # 2nd duplicate looper_worker_start throttled; looper_task_status kept
        assert {
            (json.loads(a["metadata"]) if isinstance(a["metadata"], str) else a["metadata"])["tool"]
            for a in tool_acts
        } == {"looper_worker_start", "looper_task_status"}
        assert len(phase_acts) >= 2
        assert any(t == tid and a.get("kind") == "tool" for t, a in broadcaster.activities)

        journal_rows = await db_journal.list_entries(tid, pool=pool)
        notes = progress_notes(journal_rows)
        assert len(notes) == 1
        assert "Dispatched backend worker" in notes[0]["now"]

        # Verify task_run_rows and run_tree see this coordinator record immediately!
        task_runs = await db_llm_records.task_run_rows(tid, pool=pool)
        assert [r["id"] for r in task_runs] == [recorder.record_id]
        assert task_runs[0]["kind"] == "coordinator"
        tree = await run_tree.read(tid, pool=pool)
        assert [n["id"] for n in tree["nodes"]] == [recorder.record_id]
        assert tree["nodes"][0]["kind"] == "coordinator"

    run_db(check, monkeypatch)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_live_workers_do_not_trigger_missing_attempts_alerts(tmp_path: Path) -> None:
    from datetime import timedelta
    from looper.db import metrics as db_metrics, task_outcomes as db_task_outcomes

    async def check(pool) -> None:
        proj = await db_projects.create_project(name="lw-metrics", work_dir=str(tmp_path), pool=pool)
        emp_tid = "task-lw-metrics-emp"
        plan_tid = "task-lw-metrics-plan"
        for tid in (emp_tid, plan_tid):
            await db_tasks.create_task(
                task_id=tid,
                project_id=proj["id"],
                requirement="Metrics regression check",
                work_dir=str(tmp_path),
                title=f"Title {tid}",
                pool=pool,
            )
        await db_live_workers.set_task_coordinator(
            emp_tid,
            coordinator_mode="employee",
            coordinator_session_key=f"task:web:{emp_tid}",
            pool=pool,
        )

        # Establish coverage floor via a Planner step_attempt on a separate task so coverage_since() is non-null.
        floor_before = datetime.now(timezone.utc) - timedelta(minutes=5)
        await pool.execute(
            "INSERT INTO step_attempts (task_id, step_key, task_run_no, attempt, trigger, started_at) "
            "VALUES ($1, 'step-init', 1, 1, 'first', $2)",
            plan_tid, floor_before,
        )

        # Record Live Worker & Live Reviewer runs (no step_attempts / attempt_id IS NULL).
        lw_work = await db_llm_records.start_record(
            agent_id="live-lw-metrics0001",
            task_id=emp_tid,
            run_kind="worker",
            metadata={"seat_key": "backend@work", "role_kind": "work"},
            pool=pool,
        )
        await db_llm_records.finish_record(lw_work, status="completed", cost_usd=0.05, pool=pool)
        lw_rev = await db_llm_records.start_record(
            agent_id="live-lw-metrics0002",
            task_id=emp_tid,
            run_kind="reviewer",
            metadata={"seat_key": "reviewer@review", "role_kind": "review"},
            pool=pool,
        )
        await db_llm_records.finish_record(lw_rev, status="completed", cost_usd=0.02, pool=pool)
        await db_task_outcomes.record_outcomes([emp_tid], "completed", "employee_end", pool=pool)

        since = floor_before - timedelta(minutes=5)
        until = datetime.now(timezone.utc) + timedelta(minutes=5)
        assert await db_metrics.task_missing_attempts(emp_tid, floor_before, pool=pool) == 0
        assert await db_metrics.missing_attempts(pool=pool) == 0
        counts = await db_metrics.contract_counts(
            since=since, until=until, project=proj["id"], profile=None, difficulty=None, floor=floor_before, pool=pool,
        )
        assert counts["missing_attempts"] == 0

        # Positive control: a legacy Planner worker-% run without attempt_id IS still detected!
        legacy_missing = await db_llm_records.start_record(
            agent_id="worker-missing-1",
            task_id=plan_tid,
            run_kind="worker",
            pool=pool,
        )
        await db_llm_records.finish_record(legacy_missing, status="completed", cost_usd=0.03, pool=pool)
        await db_task_outcomes.record_outcomes([plan_tid], "completed", "planner_end", pool=pool)
        assert await db_metrics.task_missing_attempts(plan_tid, floor_before, pool=pool) == 1
        assert await db_metrics.missing_attempts(pool=pool) == 1
        counts_after = await db_metrics.contract_counts(
            since=since, until=until, project=proj["id"], profile=None, difficulty=None, floor=floor_before, pool=pool,
        )
        assert counts_after["missing_attempts"] == 1

    run_db(check)


def test_record_employee_task_activity_broadcasts_utc_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: _record_employee_task_activity must not raise NameError on timezone.utc when broadcasting."""
    from looper.agents import projects as agents_projects

    published: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    class FakeBroadcaster:
        def publish(self, task_id: str, event: dict[str, Any], *, activity_row: dict[str, Any]) -> None:
            published.append((task_id, event, activity_row))

    async def fake_insert_activity(**_kwargs: Any) -> int:
        return 42

    monkeypatch.setattr(db_activity, "insert_activity", fake_insert_activity)
    fake_lw = SimpleNamespace(broadcaster=FakeBroadcaster())

    asyncio.run(
        agents_projects._record_employee_task_activity(
            "task-tz-regression",
            "Task started (employee mode)",
            live_workers=fake_lw,
        )
    )

    assert len(published) == 1
    tid, event, row = published[0]
    assert tid == "task-tz-regression"
    assert event["summary"] == "Task started (employee mode)"
    assert row["seq"] == 42
    parsed_dt = datetime.fromisoformat(row["created_at"])
    assert parsed_dt.tzinfo is not None
