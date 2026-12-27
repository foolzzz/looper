"""Wave 2 acceptance tests: 4-Dimension Collaboration Metrics, Global & Project Resident Specialists,
real project knowledge & frozen memory_version_used, async SpecialistMemoryDistillService wiring,
cross-task global owned_paths worktree isolation, Direct Workbench Worker Chat, and durable coarse events."""

from __future__ import annotations

import asyncio
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import (
    api_v1,
    knowledge as project_knowledge,
    specialist_memory_distill as distill_mod,
)
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.live_workers import LiveWorkerPool, WorkerSessionSpec, compute_prompt_signature
from looper.agents.ops import Call, ErrorCode, OpError, Turn
from looper.agents.ops import live_workers as ops_live_workers
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.runtimes.live_session import LiveTurnResult, _extract_usage_metrics
from looper.agents.v1_domains import (
    metrics as metrics_domain,
    operator_chat_history,
    operator_chat_streams,
    specialists as specialists_domain,
)
from looper.db import (
    chat as db_chat,
    collaboration_metrics as db_collab_metrics,
    live_workers as db_live_workers,
    llm_records as db_llm_records,
    managers as db_managers,
    projects as db_projects,
    room as db_room,
    specialists as db_specialists,
    tasks as db_tasks,
)
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


class _TelemetryFakeSession:
    """In-memory duplex session double returning configurable token/cost/duration/cold_start telemetry."""

    transport_mode = "duplex_chat"
    runtime_type = "claude-code"

    def __init__(
        self,
        spec: WorkerSessionSpec,
        *,
        can_steer: bool = True,
        gate: asyncio.Event | None = None,
        input_tokens: int = 100,
        output_tokens: int = 50,
        cache_read_tokens: int = 400,
        cache_creation_tokens: int = 20,
        cost_usd: float = 0.012,
        duration_ms: int = 1200,
        cold_start_ms: int = 150,
        reply_text: str = "done cleanly",
        files_modified: list[str] | None = None,
    ) -> None:
        self.spec = spec
        self._can_steer = can_steer
        self._session_id = spec.resume_session_id or f"prov-{spec.dispatch_id[-6:]}"
        self.prompts: list[str] = []
        self.steers: list[str] = []
        self.gate = gate
        self.turn_started = asyncio.Event()
        self.turn_finished = asyncio.Event()
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read_tokens = cache_read_tokens
        self.cache_creation_tokens = cache_creation_tokens
        self.cost_usd = cost_usd
        self.duration_ms = duration_ms
        self.cold_start_ms = cold_start_ms
        self.reply_text = reply_text
        self.files_modified = list(files_modified or ["src/app.py"])
        self._first_turn = True

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def can_steer(self) -> bool:
        return self._can_steer

    async def start(self) -> None:
        return None

    async def run_turn(self, prompt: str, on_event) -> LiveTurnResult:
        self.prompts.append(prompt)
        self.turn_started.set()
        await on_event({
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": self.reply_text}},
        })
        await on_event({"type": "tool_use", "id": "tu-1", "name": "Read"})
        if self.gate is not None:
            await self.gate.wait()
        cold = self.cold_start_ms if self._first_turn else 0
        self._first_turn = False
        self.turn_finished.set()
        return LiveTurnResult(
            outcome="succeeded",
            summary=self.reply_text,
            session_id=self._session_id,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cache_read_tokens=self.cache_read_tokens,
            cache_creation_tokens=self.cache_creation_tokens,
            cost_usd=self.cost_usd,
            duration_ms=self.duration_ms,
            cold_start_ms=cold,
            model="claude-sonnet-4-5",
            files_modified=self.files_modified,
        )

    async def steer(self, text: str) -> DeliveryResult:
        self.steers.append(text)
        return DeliveryResult.ACCEPTED

    async def interrupt(self) -> bool:
        return True

    async def stop(self) -> None:
        return None


def test_extract_usage_metrics_and_live_turn_result_sync() -> None:
    metrics = _extract_usage_metrics({
        "type": "result",
        "model": "claude-sonnet-4-5",
        "duration_ms": 2345,
        "total_cost_usd": 0.042,
        "usage": {
            "input_tokens": 200,
            "output_tokens": 120,
            "cache_read_input_tokens": 800,
            "cache_creation_input_tokens": 50,
        },
    })
    assert metrics["input_tokens"] == 200
    assert metrics["output_tokens"] == 120
    assert metrics["cached_input_tokens"] == 800
    assert metrics["cache_creation_tokens"] == 50
    assert metrics["total_input_tokens"] == 1050
    assert metrics["cost_usd"] == pytest.approx(0.042)
    assert metrics["duration_ms"] == 2345
    assert metrics["model"] == "claude-sonnet-4-5"

    tr = LiveTurnResult(input_tokens=100, output_tokens=40, cache_read_tokens=300, cache_creation_tokens=20)
    assert tr.cached_input_tokens == 300
    assert tr.cache_read_tokens == 300
    assert tr.total_input_tokens == 420


def test_wave2_metrics_telemetry_llm_records_and_overview(monkeypatch, tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")

    async def check(pool) -> None:
        proj = await db_projects.create_project(name="metrics-proj", work_dir=str(repo))
        sessions: dict[str, _TelemetryFakeSession] = {}

        def factory(spec: WorkerSessionSpec) -> _TelemetryFakeSession:
            sess = _TelemetryFakeSession(spec, duration_ms=1500, cold_start_ms=200, cost_usd=0.02)
            sessions[spec.seat_key] = sess
            return sess

        lw = LiveWorkerPool(runtime_root=tmp_path / "rt", session_factory=factory)
        try:
            started = await lw.start_workers(
                title="Metrics task",
                project=proj["id"],
                work_dir=str(repo),
                review_enabled=True,
                workers=[
                    {"seat_key": "backend", "spec": "Build API", "owned_paths": ["src/api"]},
                    {"seat_key": "web", "spec": "Build UI", "owned_paths": ["src/ui"]},
                ],
            )
            task_id = started["task_id"]
            await asyncio.wait_for(sessions["backend"].turn_finished.wait(), timeout=5.0)
            await asyncio.wait_for(sessions["web"].turn_finished.wait(), timeout=5.0)
            await asyncio.sleep(0.05)

            # Verify explicit run_kind='worker' in llm_records with task_id & usage.
            llm_rows = await pool.fetch(
                "SELECT agent_id, task_id, run_kind, status, input_tokens, output_tokens, cache_read_tokens, duration_ms "
                "FROM llm_records WHERE task_id = $1 ORDER BY id ASC",
                task_id,
            )
            assert any(r["run_kind"] == "worker" and r["status"] == "completed" and r["output_tokens"] == 50 for r in llm_rows)

            # Simulate reviewer rejection followed by approval: total_fast_fix_rounds MUST NOT reset on approval!
            await lw.record_worker_done(
                task_id=task_id,
                seat_key="reviewer@review",
                outcome="succeeded",
                verdict="changes_requested",
                target_seat="backend",
                summary="Fix edge case",
            )
            rev_after_rej = await db_live_workers.get_dispatch_by_seat(task_id, "reviewer@review")
            assert rev_after_rej is not None
            assert rev_after_rej["fast_fix_rounds"] == 1
            assert rev_after_rej["total_fast_fix_rounds"] == 1
            assert rev_after_rej["review_rejections"] == 1
            assert rev_after_rej["first_pass_approved"] is False

            await lw.record_worker_done(
                task_id=task_id,
                seat_key="reviewer@review",
                outcome="succeeded",
                verdict="approved",
                target_seat="backend",
                summary="LGTM now",
            )
            rev_after_ok = await db_live_workers.get_dispatch_by_seat(task_id, "reviewer@review")
            assert rev_after_ok is not None
            assert rev_after_ok["fast_fix_rounds"] == 0
            assert rev_after_ok["total_fast_fix_rounds"] == 1  # monotonic, NEVER reset!
            assert rev_after_ok["review_rejections"] == 1

            # Add coordinator llm_record + peer room thread + ignored mention + human_interventions.
            coord_rec = await db_llm_records.start_record(
                agent_id="manager", task_id=task_id, input_text="plan", run_kind="manager",
            )
            await db_llm_records.finish_record(coord_rec, status="completed", output_text="ok", duration_ms=400, cost_usd=0.005)

            q = await db_room.add(
                task_id,
                sender_seat="web",
                sender_kind="work",
                kind="question",
                audience=["backend"],
                body="@backend field name?",
                delivery_state="steered",
                first_action_at=datetime.now(timezone.utc) + timedelta(milliseconds=350),
                assign_self_thread=True,
            )
            await db_room.add(
                task_id,
                sender_seat="backend",
                sender_kind="work",
                kind="answer",
                audience=["web"],
                reply_to=q["id"],
                thread_id=q["id"],
                round_no=2,
                body="@web use total_fast_fix_rounds",
                delivery_state="woken",
                resolved_by="peer",
                resolved_at=datetime.now(timezone.utc),
            )
            await db_live_workers.increment_human_interventions(task_id, 2)

            # Query /api/v1/metrics/task_collaboration via v1_domains handler
            op_task = api_v1.find("POST", "/api/v1/metrics/task_collaboration")
            assert op_task is not None
            card = await metrics_domain.run(None, op_task, {"task_id": task_id}, None, None)
            assert card["task_id"] == task_id
            assert card["coordinator_mode"] == "employee"
            assert card["delivery_speed"]["active_wall_clock_ms"] >= 0
            assert card["delivery_speed"]["worker_active_ms"] > 0
            assert card["delivery_speed"]["effective_concurrency_ratio"] >= 0.0
            assert card["collaboration_autonomy"]["peer_message_count"] == 2
            assert card["collaboration_autonomy"]["peer_resolution_rate"] == pytest.approx(1.0)
            assert card["collaboration_autonomy"]["human_interventions"] == 2
            assert card["quality"]["total_fast_fix_rounds"] == 1
            assert card["quality"]["review_rejections"] == 1
            assert card["quality"]["has_alerts"] is True
            tax = card["cost_efficiency"]["coordination_tax_pct"]
            assert 0.0 <= tax <= 100.0
            assert 0.0 < card["cost_efficiency"]["prompt_cache_hit_rate"] <= 1.0

            # Also create a planner-mode task to check employee vs planner overview comparison.
            await db_tasks.create_task(
                task_id="task-planner-cmp",
                project_id=proj["id"],
                requirement="Legacy planner task",
                work_dir=str(repo),
                status="completed",
                title="Legacy",
            )
            op_over = api_v1.find("POST", "/api/v1/metrics/collaboration_overview")
            assert op_over is not None
            ov = await metrics_domain.run(None, op_over, {"days": 7, "project_id": proj["id"]}, None, None)
            assert ov["sample_size"] == 2
            assert ov["low_sample"] is True
            assert ov["by_mode"]["employee"]["sample_size"] == 1
            assert ov["by_mode"]["planner"]["sample_size"] == 1
        finally:
            await lw.stop_all()

    run_db(check, monkeypatch)


def test_wave2_specialists_crud_promote_memory_cas_scope_and_worktree_isolation(monkeypatch, tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")

    async def check(pool) -> None:
        proj_a = await db_projects.create_project(name="proj-alpha", work_dir=str(repo))
        proj_b = await db_projects.create_project(name="proj-beta", work_dir=str(repo))
        await pool.execute(
            "INSERT INTO managers (id, name, system_prompt, task_scope, scope_project_ids) "
            "VALUES ($1, $2, $3, $4, $5)",
            "manager-scoped",
            "Scoped DE",
            "scoped",
            "projects",
            [proj_a["id"]],
        )

        enqueued_jobs: list[Any] = []

        class _FakeDistill:
            def enqueue(self, job: Any) -> bool:
                enqueued_jobs.append(job)
                return True

        sessions: list[_TelemetryFakeSession] = []

        def factory(spec: WorkerSessionSpec) -> _TelemetryFakeSession:
            sess = _TelemetryFakeSession(spec, reply_text="specialist work done")
            sessions.append(sess)
            return sess

        lw = LiveWorkerPool(runtime_root=tmp_path / "rt", session_factory=factory, memory_distill=_FakeDistill())
        server = SimpleNamespace(_live_workers=lw)
        try:
            op_create = api_v1.find("POST", "/api/v1/specialists/create")
            op_list = api_v1.find("POST", "/api/v1/specialists/list")
            op_get = api_v1.find("POST", "/api/v1/specialists/get")
            op_update = api_v1.find("POST", "/api/v1/specialists/update")
            op_archive = api_v1.find("POST", "/api/v1/specialists/archive")
            op_mem_update = api_v1.find("POST", "/api/v1/specialists/memory/update")
            op_mem_approve = api_v1.find("POST", "/api/v1/specialists/memory/approve_draft")
            op_mem_rollback = api_v1.find("POST", "/api/v1/specialists/memory/rollback")
            op_promote = api_v1.find("POST", "/api/v1/specialists/promote_from_dispatch")

            # 1. Create global + two project specialists
            g_res = await specialists_domain.run(server, op_create, {
                "scope": "global", "slug": "sec-auditor", "display_name": "Security Auditor",
                "role_kind": "review", "role_key": "security", "charter": "Audit auth boundaries",
            }, None, None)
            pa_res = await specialists_domain.run(server, op_create, {
                "scope": "project", "project_id": proj_a["id"], "slug": "api-owner", "display_name": "API Owner",
                "charter": "Owns API routes", "owned_paths": ["src/api"], "worktree_mode": "shared",
            }, None, None)
            pb_res = await specialists_domain.run(server, op_create, {
                "scope": "project", "project_id": proj_b["id"], "slug": "beta-owner", "display_name": "Beta Owner",
            }, None, None)
            spec_a = pa_res["specialist"]
            assert g_res["specialist"]["scope"] == "global"
            assert pb_res["specialist"]["project_id"] == proj_b["id"]

            # 2. Scope filtering via API and MCP looper_specialist_list
            scoped_api = await specialists_domain.run(server, op_list, {"manager_id": "manager-scoped"}, None, None)
            scoped_slugs = {s["slug"] for s in scoped_api["specialists"]}
            assert scoped_slugs == {"sec-auditor", "api-owner"}

            mcp_tool = next(t for t in ops_live_workers.TOOLS if t.name == "looper_specialist_list")
            mcp_res = await mcp_tool.run(
                Call(
                    arguments={},
                    platform=SimpleNamespace(live_workers=lw),
                    turn=Turn(channel="web", chat="main"),
                    scope=SimpleNamespace(manager_id="manager-scoped"),
                )
            )
            assert {s["slug"] for s in mcp_res["specialists"]} == {"sec-auditor", "api-owner"}

            # 3. Update & Archive/Restore
            upd = await specialists_domain.run(server, op_update, {
                "specialist_id": spec_a["id"], "display_name": "API Backend Owner",
            }, None, None)
            assert upd["specialist"]["display_name"] == "API Backend Owner"

            arch = await specialists_domain.run(server, op_archive, {"specialist_id": pb_res["specialist"]["id"]}, None, None)
            assert arch["specialist"]["archived_at"] is not None
            rest = await specialists_domain.run(server, op_archive, {"specialist_id": pb_res["specialist"]["id"], "restore": True}, None, None)
            assert rest["specialist"]["archived_at"] is None

            # 4. Bounded memory manual edit, draft CAS conflict, force approve, rollback
            m1 = await specialists_domain.run(server, op_mem_update, {
                "specialist_id": spec_a["id"],
                "sections": {"architecture_map": "README.md", "known_pitfalls": "Never drop lock"},
                "diff_summary": "Initial architecture map",
            }, None, None)
            assert m1["version"] == 1 and m1["applied"] is True

            # Insert a stale draft based on v0 -> approve(force=False) raises CONFLICT with current_version=1
            stale_draft = await distill_mod.commit_distilled_memory(
                spec_a["id"],
                {"architecture_map": "README.md", "known_pitfalls": "Stale draft pitfall"},
                base_version=0,
                mode="draft",
                diff_summary="Stale draft",
            )
            assert stale_draft.state == "draft"
            with pytest.raises(OpError) as exc_info:
                await specialists_domain.run(server, op_mem_approve, {
                    "specialist_id": spec_a["id"], "version": stale_draft.version, "force": False,
                }, None, None)
            assert exc_info.value.code is ErrorCode.CONFLICT
            assert exc_info.value.details.get("current_version") == 1

            m_forced = await specialists_domain.run(server, op_mem_approve, {
                "specialist_id": spec_a["id"], "version": stale_draft.version, "force": True,
            }, None, None)
            assert m_forced["applied"] is True and m_forced["active_version"] == stale_draft.version

            m_rb = await specialists_domain.run(server, op_mem_rollback, {
                "specialist_id": spec_a["id"], "target_version": 1,
            }, None, None)
            assert m_rb["applied"] is True and m_rb["active_version"] > stale_draft.version
            assert m_rb["memory"]["sections"]["known_pitfalls"] == "Never drop lock"

            # 5. Real project knowledge + frozen memory_version_used across concurrent distillation!
            await project_knowledge.add_document(
                proj_a["id"],
                {"source_kind": "text", "title": "API Guide", "summary": "API contracts", "content": "# API Guide\n"},
                tmp_path / "rt",
            )
            loaded_k = await project_knowledge.for_project(proj_a["id"], tmp_path / "rt", work_dir=str(repo))
            assert loaded_k.documents == 1 and loaded_k.add_dirs and loaded_k.sha256

            t1 = await lw.start_workers(
                title="Task 1 with specialist",
                project=proj_a["id"],
                work_dir=str(repo),
                workers=[{"specialist_id": spec_a["id"], "spec": "Implement endpoint"}],
            )
            w1 = t1["workers"][0]
            assert w1["specialist_id"] == spec_a["id"]
            assert w1["memory_version_used"] == m_rb["active_version"]
            h1 = lw._handles[w1["dispatch_id"]]
            assert h1.turn_task is not None
            await h1.turn_task

            # Verify post-turn distillation was automatically enqueued!
            assert any(j.specialist_id == spec_a["id"] for j in enqueued_jobs)

            # Bump active memory version concurrently while dispatch is released, then resume same dispatch:
            # frozen memory_version_used MUST stay at m_rb['active_version'] so provider_session_id resumes!
            await lw._release_handle(w1["dispatch_id"], persist=True, cleanup_worktree=False)
            await specialists_domain.run(server, op_mem_update, {
                "specialist_id": spec_a["id"],
                "sections": {"architecture_map": "README.md", "known_pitfalls": "Updated v+1 pitfall"},
            }, None, None)
            resumed_res = await lw.start_workers(
                task_id=t1["task_id"],
                workers=[{"seat_key": w1["seat_key"], "specialist_id": spec_a["id"], "spec": "Follow-up turn"}],
            )
            w1_resumed = resumed_res["workers"][0]
            assert w1_resumed["reused"] is True
            assert w1_resumed["memory_version_used"] == m_rb["active_version"]

            # 6. Cross-task global owned_paths exclusion: second task claiming overlapping src/api in same repo
            # auto-isolates into a dedicated git worktree instead of sharing the dirty working directory!
            t2 = await lw.start_workers(
                title="Task 2 overlapping",
                project=proj_a["id"],
                work_dir=str(repo),
                workers=[{"seat_key": "other-backend", "spec": "Edit api too", "owned_paths": ["src/api/v2"], "worktree_mode": "shared"}],
            )
            w2 = t2["workers"][0]
            assert w2["worktree_mode"] == "worktree"
            assert Path(w2["work_dir"]).resolve() != repo.resolve()

            # 7. 1-click promote_from_dispatch from ephemeral w2
            if (h_res := lw._handles.get(w1_resumed["dispatch_id"])) is not None and h_res.turn_task is not None:
                await h_res.turn_task
            enqueued_jobs.clear()
            promoted = await specialists_domain.run(server, op_promote, {
                "dispatch_id": w2["dispatch_id"],
                "slug": "promoted-v2-owner",
                "trigger_distill": True,
            }, None, None)
            assert promoted["specialist"]["promoted_from_dispatch_id"] == w2["dispatch_id"]
            assert promoted["distill_enqueued"] is True
            assert len(enqueued_jobs) == 1

            # 8. specialists.get returns specialist + memory + revisions + active_dispatches
            got = await specialists_domain.run(server, op_get, {"specialist_id": spec_a["id"]}, None, None)
            assert got["specialist"]["id"] == spec_a["id"]
            assert got["memory"] is not None
            assert len(got["revisions"]) >= 3
            assert len(got["active_dispatches"]) >= 1
        finally:
            await lw.stop_all()

    run_db(check, monkeypatch)


def test_wave2_direct_workbench_chat_audit_mirror_dirty_close_and_durable_events(monkeypatch, tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")

    async def check(pool) -> None:
        proj = await db_projects.create_project(name="chat-proj", work_dir=str(repo))
        spec = await db_specialists.create_specialist(
            scope="project",
            project_id=proj["id"],
            slug="frontend-res",
            display_name="Frontend Resident",
            worktree_mode="worktree",
            direct_chat_enabled=True,
        )

        gates: dict[str, asyncio.Event] = {}
        sessions: dict[str, _TelemetryFakeSession] = {}

        def factory(wspec: WorkerSessionSpec) -> _TelemetryFakeSession:
            gate = gates.get(wspec.seat_key)
            sess = _TelemetryFakeSession(wspec, gate=gate, reply_text=f"reply from {wspec.seat_key}")
            sessions[wspec.dispatch_id] = sess
            return sess

        web_adapter = WebChannelAdapter()
        lw = LiveWorkerPool(runtime_root=tmp_path / "rt", session_factory=factory)

        async def _fail_foreign(*args, **kwargs):
            raise AssertionError("worker-chat: thread must be exempted from _thread_owner_elsewhere")

        server = SimpleNamespace(
            _live_workers=lw,
            _web_adapter=web_adapter,
            _thread_owner_elsewhere=_fail_foreign,
            _foreign_thread_error=_fail_foreign,
            _managers=None,
            _task_router=None,
            _operator_token="test-token",
        )
        try:
            op_send = api_v1.find("POST", "/api/v1/operator_chat/send")
            op_msgs = api_v1.find("POST", "/api/v1/operator_chat/messages")
            op_close = api_v1.find("POST", "/api/v1/specialists/direct_chat/close")

            # 1. Direct chat to resident specialist -> creates task_id IS NULL dispatch + streams SSE + persists chat
            sent = await operator_chat_streams.run(server, op_send, {
                "text": "Inspect bundle size",
                "target": {"kind": "specialist", "specialist_id": spec["id"]},
                "message_id": "msg-spec-1",
            }, None, None)
            corr_id = sent["correlation_id"]
            assert corr_id

            sse_events: list[dict[str, Any]] = []
            async for ev in web_adapter.iter_sse_events(corr_id, timeout=5.0):
                sse_events.append(ev)
                if ev["kind"] == "answer.final":
                    break
            kinds = [e["kind"] for e in sse_events]
            assert "answer.delta" in kinds and "answer.final" in kinds

            dc_dispatch = await db_specialists.get_active_direct_chat_dispatch(spec["id"], proj["id"])
            assert dc_dispatch is not None
            assert dc_dispatch["task_id"] is None
            assert dc_dispatch["dispatch_kind"] == "direct_chat"
            dc_id = dc_dispatch["id"]
            dc_thread = db_chat.worker_chat_thread(dc_id)

            # worker-chat: excluded from Manager session listings, readable via operator_chat.messages without foreign error!
            mgr_sessions = await db_chat.list_sessions()
            assert not any(s["session_id"].startswith("worker-chat:") for s in mgr_sessions)
            mgr_recent = await db_chat.recent_conversations(sessions=20, messages=5)
            assert not any(c["session_id"].startswith("worker-chat:") for c in mgr_recent)

            hist = await operator_chat_history.run(server, op_msgs, {"session_id": dc_thread}, None, None)
            roles = [m["role"] for m in hist["messages"]]
            assert "user" in roles and "assistant" in roles

            # 2. Coarse live_worker_events persisted + recovered after simulated restart (cleared memory cache + MAX(seq))
            await asyncio.sleep(0.05)
            persisted_events = await db_live_workers.list_events(dc_id)
            assert len(persisted_events) >= 2
            max_seq_before = await db_live_workers.max_event_seq(dc_id)
            assert max_seq_before >= 2

            # Clear in-memory handle & archived ring buffer to simulate server restart
            await lw._release_handle(dc_id, persist=True, cleanup_worktree=False)
            lw._archived_events.clear()
            read_after_restart = await lw.read_worker(dc_id)
            assert read_after_restart["worker"]["task_id"] is None
            assert len(read_after_restart["events"]) >= 2

            # Send another direct message -> resumes with event_seq initialized from MAX(seq) (zero PK collision!)
            sent2 = await operator_chat_streams.run(server, op_send, {
                "text": "Follow up after restart",
                "target": {"kind": "live_worker", "dispatch_id": dc_id},
                "message_id": "msg-spec-2",
            }, None, None)
            async for ev in web_adapter.iter_sse_events(sent2["correlation_id"], timeout=5.0):
                if ev["kind"] == "answer.final":
                    break
            await asyncio.sleep(0.05)
            assert await db_live_workers.max_event_seq(dc_id) > max_seq_before

            # 3. Direct-chat dirty worktree close guard (Decision 2-A): 409 when dirty & force=False; succeeds when force=True
            wt_dir = Path(dc_dispatch["work_dir"])
            (wt_dir / "uncommitted.txt").write_text("wip\n", encoding="utf-8")
            with pytest.raises(OpError) as dirty_exc:
                await specialists_domain.run(server, op_close, {"dispatch_id": dc_id, "force": False}, None, None)
            assert dirty_exc.value.code is ErrorCode.CONFLICT
            assert "uncommitted.txt" in str(dirty_exc.value)
            assert dirty_exc.value.details.get("reason") == "worktree_dirty"
            assert any("uncommitted.txt" in f for f in dirty_exc.value.details.get("dirty_files") or ())
            assert dirty_exc.value.details.get("worktree_path") == str(wt_dir)

            closed = await specialists_domain.run(server, op_close, {"dispatch_id": dc_id, "force": True}, None, None)
            assert closed["worktree_removed"] is True
            assert not wt_dir.exists()

            # 4. Direct steer into active task worker -> mirrors Room audit entry + increments human_interventions!
            gate = asyncio.Event()
            gates["worker-live"] = gate
            started = await lw.start_workers(
                title="Active Task Steer",
                project=proj["id"],
                work_dir=str(repo),
                workers=[{"seat_key": "worker-live", "spec": "Long task"}],
            )
            tid = started["task_id"]
            did = started["workers"][0]["dispatch_id"]
            await asyncio.wait_for(sessions[did].turn_started.wait(), timeout=5.0)

            steer_res = await operator_chat_streams.run(server, op_send, {
                "text": "Also add unit tests please",
                "target": {"kind": "live_worker", "dispatch_id": did},
                "delivery": "steer",
                "message_id": "msg-steer-1",
            }, None, None)
            assert steer_res["correlation_id"]
            assert sessions[did].steers == ["Also add unit tests please"]

            room_msgs = await db_room.messages(tid)
            assert any(m["sender_kind"] == "operator" and m["via"] == "operator_direct" for m in room_msgs)
            interventions = await pool.fetchval("SELECT human_interventions FROM tasks WHERE id = $1", tid)
            assert int(interventions) == 1

            gate.set()
            await asyncio.wait_for(sessions[did].turn_finished.wait(), timeout=5.0)
        finally:
            await lw.stop_all()

    run_db(check, monkeypatch)


def test_compute_prompt_signature_v3_includes_frozen_memory_and_knowledge() -> None:
    sig1 = compute_prompt_signature(
        role_kind="work",
        role_key="backend",
        specialist_id="spec-1",
        memory_version_used=1,
        knowledge_sha256="abc123",
    )
    sig2 = compute_prompt_signature(
        role_kind="work",
        role_key="backend",
        specialist_id="spec-1",
        memory_version_used=2,
        knowledge_sha256="abc123",
    )
    sig3 = compute_prompt_signature(
        role_kind="work",
        role_key="backend",
        specialist_id="spec-1",
        memory_version_used=1,
        knowledge_sha256="def456",
    )
    assert sig1 != sig2
    assert sig1 != sig3


def test_inspect_worktree_dirty_fails_closed_on_git_error(tmp_path: Path) -> None:
    from looper.agents.live_workers import inspect_worktree_dirty

    not_a_repo = tmp_path / "broken-wt"
    not_a_repo.mkdir()
    (not_a_repo / "work.txt").write_text("uncommitted", encoding="utf-8")
    info = inspect_worktree_dirty(str(not_a_repo))
    assert info["dirty"] is True
    assert info["error"] is not None
    assert any("[git_error]" in f for f in info["dirty_files"])


def test_distill_service_persists_true_source_dispatch_id_not_dedupe_key() -> None:
    from looper.agents import model_call

    captured: dict[str, Any] = {}

    async def fake_distill(payload: distill_mod.DistillInput):
        return model_call.CallOk(
            execution=model_call.Execution(output="{}", record_id=77),
            value=distill_mod.DistillReply(
                sections={
                    "architecture_map": "",
                    "build_test_commands": "pytest -q",
                    "known_pitfalls": "",
                    "recent_decisions": "Use batched SQL",
                },
                diff_summary="Added test cmd",
            ),
        )

    async def fake_commit(specialist_id, candidate, **kwargs):
        captured["source_dispatch_id"] = kwargs["source_dispatch_id"]
        return distill_mod.CommitResult(
            revision_id=1,
            specialist_id=specialist_id,
            version=1,
            base_version=0,
            active_version=1,
            state="applied",
            applied=True,
        )

    async def _run() -> None:
        svc = distill_mod.SpecialistMemoryDistillService(
            distill_fn=fake_distill, commit_fn=fake_commit, allow_legacy_write=True,
        )
        job = distill_mod.DistillJob(
            specialist_id="spec-1",
            mode="auto",
            base_version=0,
            dispatch_id="lw-real1234:t2",
            input_payload=distill_mod.DistillInput(
                specialist_id="spec-1",
                previous_sections={},
                source_dispatch_id="lw-real1234",
            ),
        )
        outcome = await svc.process_job(job)
        assert outcome.status == "committed"
        assert captured["source_dispatch_id"] == "lw-real1234"

    asyncio.run(_run())


def test_wave2_audit_regressions_concurrency_ordering_consensus_and_batched_metrics(
    monkeypatch, tmp_path: Path,
) -> None:
    repo = _init_git_repo(tmp_path / "repo")

    async def check(pool) -> None:
        proj = await db_projects.create_project(name="audit-proj", work_dir=str(repo))
        spec = await db_specialists.create_specialist(
            scope="project",
            project_id=proj["id"],
            slug="audit-worker",
            display_name="Audit Worker",
            worktree_mode="worktree",
            direct_chat_enabled=True,
        )

        sessions: list[_TelemetryFakeSession] = []

        def factory(wspec: WorkerSessionSpec) -> _TelemetryFakeSession:
            sess = _TelemetryFakeSession(wspec, reply_text=f"ok:{len(sessions) + 1}")
            sessions.append(sess)
            return sess

        web_adapter = WebChannelAdapter()
        lw = LiveWorkerPool(runtime_root=tmp_path / "rt", session_factory=factory)
        server = SimpleNamespace(
            _live_workers=lw,
            _web_adapter=web_adapter,
            _managers=None,
            _task_router=None,
            _operator_token="tok",
        )
        op_send = api_v1.find("POST", "/api/v1/operator_chat/send")
        op_close = api_v1.find("POST", "/api/v1/specialists/direct_chat/close")

        try:
            # 1. Concurrent first-chat requests serialize under _direct_chat_lock (no UniqueViolationError, 1 dispatch)
            r1, r2 = await asyncio.gather(
                operator_chat_streams.run(server, op_send, {
                    "text": "First concurrent prompt",
                    "target": {"kind": "specialist", "specialist_id": spec["id"]},
                    "message_id": "conc-1",
                }, None, None),
                operator_chat_streams.run(server, op_send, {
                    "text": "Second concurrent prompt",
                    "target": {"kind": "specialist", "specialist_id": spec["id"]},
                    "message_id": "conc-2",
                }, None, None),
            )
            for corr in (r1["correlation_id"], r2["correlation_id"]):
                async for ev in web_adapter.iter_sse_events(corr, timeout=5.0):
                    if ev["kind"] == "answer.final":
                        break

            active_dc = await db_live_workers.list_dispatches(
                specialist_id=spec["id"], dispatch_kind="direct_chat",
            )
            assert len(active_dc) == 1
            live_did = active_dc[0]["id"]
            live_thread = db_chat.worker_chat_thread(live_did)

            # Verify user-before-assistant persistence ordering on the thread!
            rows = await pool.fetch(
                "SELECT id, message_id, role FROM chat_messages WHERE session_id = $1 ORDER BY id ASC",
                live_thread,
            )
            by_mid = {r["message_id"]: (r["id"], r["role"]) for r in rows}
            assert by_mid["conc-1"][1] == "user"
            assert by_mid["conc-1:reply"][1] == "assistant"
            assert by_mid["conc-1"][0] < by_mid["conc-1:reply"][0]

            # 2. Failed operator_send closes SSE stream cleanly (no leaked queue)
            before_queues = len(web_adapter._sse_queues)
            with pytest.raises(OpError) as not_found_exc:
                await operator_chat_streams.run(server, op_send, {
                    "text": "No such dispatch",
                    "target": {"kind": "live_worker", "dispatch_id": "lw-does-not-exist"},
                    "message_id": "bad-1",
                }, None, None)
            assert not_found_exc.value.code is ErrorCode.NOT_FOUND
            assert len(web_adapter._sse_queues) == before_queues

            # 3. Cold target_kind='live_worker' pointing to an older released direct_chat row while a newer
            # live direct_chat handle exists MUST deliver the prompt to the live handle AND write both
            # user & assistant messages to the SAME resolved thread!
            old_did = "lw-oldreleased1"
            await db_live_workers.upsert_direct_chat_dispatch({
                "id": old_did,
                "manager_id": "manager",
                "seat_key": spec["slug"],
                "role_kind": "work",
                "role_key": "worker",
                "work_dir": str(repo),
                "state": "released",
                "specialist_id": spec["id"],
                "project_id": proj["id"],
                "chat_session_id": db_chat.worker_chat_thread(old_did),
            })
            prompts_before = len(sessions[0].prompts)
            res_cold = await operator_chat_streams.run(server, op_send, {
                "text": "Delivered via old dispatch_id",
                "target": {"kind": "live_worker", "dispatch_id": old_did},
                "message_id": "cold-reuse-1",
            }, None, None)
            async for ev in web_adapter.iter_sse_events(res_cold["correlation_id"], timeout=5.0):
                if ev["kind"] == "answer.final":
                    break
            assert len(sessions[0].prompts) == prompts_before + 1
            assert "Delivered via old dispatch_id" in sessions[0].prompts[-1]
            # Both user & assistant messages must live on live_thread (no split thread!)
            m_user = await pool.fetchval(
                "SELECT session_id FROM chat_messages WHERE message_id = 'cold-reuse-1'"
            )
            m_asst = await pool.fetchval(
                "SELECT session_id FROM chat_messages WHERE message_id = 'cold-reuse-1:reply'"
            )
            assert m_user == live_thread and m_asst == live_thread

            # 4. Orphan active DB row (state='idle' with no in-memory handle) recovers cleanly without UniqueViolationError
            lw._handles.pop(live_did, None)
            res_orphan = await operator_chat_streams.run(server, op_send, {
                "text": "Recover orphan active row",
                "target": {"kind": "specialist", "specialist_id": spec["id"]},
                "message_id": "orphan-1",
            }, None, None)
            async for ev in web_adapter.iter_sse_events(res_orphan["correlation_id"], timeout=5.0):
                if ev["kind"] == "answer.final":
                    break
            assert live_did in lw._handles

            # 5. close_direct_chat_dispatch rejects dispatch_kind='task'
            started = await lw.start_workers(
                title="Task for close & consensus check",
                project=proj["id"],
                work_dir=str(repo),
                workers=[{"seat_key": "backend", "spec": "Do work"}],
            )
            task_id = started["task_id"]
            task_did = started["workers"][0]["dispatch_id"]
            await lw._handles[task_did].turn_task
            with pytest.raises(OpError) as wrong_kind_exc:
                await specialists_domain.run(server, op_close, {"dispatch_id": task_did, "force": True}, None, None)
            assert wrong_kind_exc.value.code is ErrorCode.INVALID

            # 6. Consensus: follow-up unresolved question in a previously peer-resolved thread MUST still block finish_task!
            q1 = await db_room.add(
                task_id,
                sender_seat="reviewer@review",
                sender_kind="review",
                kind="question",
                audience=["backend"],
                body="@backend initial concern?",
                delivery_state="woken",
                resolved_by="peer",
                resolved_at=datetime.now(timezone.utc),
                assign_self_thread=True,
            )
            await db_room.add(
                task_id,
                sender_seat="backend",
                sender_kind="work",
                kind="answer",
                audience=["reviewer@review"],
                reply_to=q1["id"],
                thread_id=q1["id"],
                body="@reviewer@review fixed",
                delivery_state="woken",
                resolved_by="peer",
                resolved_at=datetime.now(timezone.utc),
            )
            # Follow-up question on SAME thread_id with resolved_by IS NULL!
            q2 = await db_room.add(
                task_id,
                sender_seat="reviewer@review",
                sender_kind="review",
                kind="question",
                audience=["backend"],
                thread_id=q1["id"],
                round_no=3,
                body="@backend wait, follow-up race condition!",
                delivery_state="woken",
            )
            cons = await lw.consensus_status(task_id)
            assert cons["ready"] is False
            assert len(cons["open_concerns"]) == 1
            assert cons["open_concerns"][0]["message_id"] == q2["id"]
            fin_blocked = await lw.finish_task(task_id=task_id, status="completed", summary="try finish")
            assert fin_blocked["status"] == "consensus_pending"
            assert fin_blocked["finish_blocked_by_consensus"] is True

            # 7. Metrics accuracy: wasted_work_pct == 100.0, single circuit_break not double-counted,
            # weighted ignored_mention_rate, and O(1) batched queries in collaboration_overview!
            await db_live_workers.update_dispatch(task_did, {"active_ms": 1000, "wasted_active_ms": 1000})
            await db_room.add(
                task_id,
                sender_seat="backend",
                sender_kind="work",
                kind="question",
                audience=["reviewer@review"],
                thread_id=q1["id"],
                round_no=4,
                body="@reviewer@review looping",
                delivery_state="circuit_broken",
            )
            await db_room.add(
                task_id,
                sender_seat="looper",
                sender_kind="looper",
                kind="notice",
                audience_all=True,
                reason="ping_pong_circuit_break",
                thread_id=q1["id"],
                body="Circuit breaker triggered",
                delivery_state="pending",
            )
            card = await db_collab_metrics.task_collaboration(task_id, pool=pool)
            assert card is not None
            assert card["cost_efficiency"]["wasted_work_pct"] == pytest.approx(100.0)
            assert card["collaboration_autonomy"]["circuit_break_count"] == 1
            assert card["collaboration_autonomy"]["consensus_status"]["open_concerns_count"] == 1

            # Create 4 more tasks: 1 with 1 ignored / 1 attempted, 3 with 0 attempted mentions -> weighted rate must NOT dilute!
            for idx in range(4):
                tid_extra = f"task-batch-{idx}"
                await db_tasks.create_task(
                    task_id=tid_extra,
                    project_id=proj["id"],
                    requirement=f"Batch {idx}",
                    work_dir=str(repo),
                    status="completed",
                    title=f"Batch {idx}",
                )
                if idx == 0:
                    await db_room.add(
                        tid_extra,
                        sender_seat="a",
                        sender_kind="work",
                        kind="question",
                        audience=["b"],
                        body="ignored mention",
                        delivery_state="ignored",
                        assign_self_thread=True,
                    )

            class _CountingConn:
                def __init__(self, inner):
                    self._inner = inner
                    self.queries = 0

                async def fetch(self, *args, **kwargs):
                    self.queries += 1
                    return await self._inner.fetch(*args, **kwargs)

                async def fetchrow(self, *args, **kwargs):
                    self.queries += 1
                    return await self._inner.fetchrow(*args, **kwargs)

            counter = _CountingConn(pool)
            ov = await db_collab_metrics.collaboration_overview(days=7, project_id=proj["id"], pool=counter)
            # Constant 5 batched queries (tasks + dispatches + llm_records + room_messages + active_wall_clock),
            # NOT 5 * N serial queries!
            assert counter.queries == 5
            assert ov["sample_size"] == 5
            # task_id had 4 attempted mentions (3 woken + 1 circuit_broken, 0 ignored) + task-batch-0 had 1 ignored/1 attempted = 1/5 = 0.2!
            assert ov["overall"]["attempted_mention_count"] == 5
            assert ov["overall"]["ignored_mention_count"] == 1
            assert ov["overall"]["ignored_mention_rate"] == pytest.approx(0.2)
        finally:
            await lw.stop_all()

    run_db(check, monkeypatch)

