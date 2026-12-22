"""Tests for Route Correction Rule-of-Three synthesis, archived-Bot orphan re-homing, and startup log hygiene."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper.agents import api_v1, managers_api, workspace_cleanup
from looper.agents.bus import MessageBus
from looper.agents.message import MANAGER_ADDRESS, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType
from looper.agents.tiers.task import Task, TaskRouter
from looper.agents.v1_domains import session_routing_ops
from looper.db import bot_sessions as db_bot_sessions
from looper.db import inbound_bus_and_learning as db_inbound
from looper.db import live_workers as db_live_workers
from looper.db import managers as db_managers
from looper.db import projects as db_projects
from looper.db import session_routing_events as db_session_routing
from looper.db import tasks as db_tasks
from tests.db_support import run_db


async def _seed_bot(pool: asyncpg.Pool, bot_id: str, name: str, *, enabled: bool = True) -> None:
    async with pool.acquire() as conn:
        await db_managers.insert_manager(
            {"id": bot_id, "name": name, "system_prompt": f"prompt for {bot_id}", "enabled": enabled},
            conn=conn,
        )


def test_routing_correction_tag_format() -> None:
    assert db_session_routing.routing_correction_tag("bot-a", "bot-b") == "routing_correction:bot-a->bot-b"
    assert (
        db_session_routing.routing_correction_tag("bot-a", "bot-b", "proj-1")
        == "routing_correction:bot-a->bot-b:project:proj-1"
    )
    assert db_session_routing.routing_correction_tag("bot-a", "bot-b", "  ") == "routing_correction:bot-a->bot-b"


def test_routing_correction_rule_of_three_deduplicates_and_scopes_by_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def check(pool: asyncpg.Pool) -> None:
        monkeypatch.setattr(
            "looper.agents.v1_domains.session_routing_ops.list_archived_manager_ids",
            AsyncMock(return_value=frozenset()),
        )
        proj_a = await db_projects.create_project(name="Payments", work_dir=str(tmp_path), pool=pool)
        proj_b = await db_projects.create_project(name="Search", work_dir=str(tmp_path), pool=pool)
        await _seed_bot(pool, "manager-alpha", "Alpha Bot", enabled=True)
        await _seed_bot(pool, "manager-beta", "Beta Bot", enabled=True)

        class _FakeServer:
            def __init__(self) -> None:
                self._managers = SimpleNamespace(get=lambda _mid: None)

            async def _deliver_chat(self, **_kwargs):
                return {"correlation_id": "corr-fake"}

        server = _FakeServer()
        reroute_op = api_v1.find("POST", "/api/v1/session_routing/reroute")
        assert reroute_op is not None

        subjects = ["Checkout retry bug", "Refund webhook timeout", "Card decline telemetry"]
        for idx, subj in enumerate(subjects, start=1):
            alpha_sess = await db_bot_sessions.create_session(
                bot_id="manager-alpha", title=subj, project_id=proj_a["id"], pool=pool,
            )
            ev = await db_session_routing.create_route_event(
                source_bot_id="manager",
                source_session_key="main",
                from_bot_id="manager",
                to_bot_id="manager-alpha",
                target_session_key=alpha_sess["session_key"],
                target_mode="new_session",
                route_kind="auto_route",
                confidence=0.8,
                hop_depth=1,
                project_id=proj_a["id"],
                subject=subj,
                brief=f"Details for {subj}",
                state="routed",
                pool=pool,
            )
            await session_routing_ops.run(
                server,
                reroute_op,
                {
                    "event_id": ev["id"],
                    "to_bot_id": "manager-beta",
                    "target_session_key": "new",
                    "handoff_summary": f"Payments belongs to Beta ({idx})",
                },
                api_v1.OPERATOR,
                {},
            )

            expected_tag = f"routing_correction:manager-alpha->manager-beta:project:{proj_a['id']}"
            proposals = await db_inbound.list_learning_proposals(
                "manager", target_kind="routing_rule", status="pending", pool=pool,
            )
            matching = [p for p in proposals if p["target_ref"] == expected_tag]
            # Deduplicated in place: always exactly 1 pending row for the pattern tag.
            assert len(matching) == 1
            payload = json.loads(matching[0]["proposed_content"])
            assert payload["tag"] == expected_tag
            assert payload["project_id"] == proj_a["id"]
            assert payload["occurrence_count"] == idx
            assert payload["rule_of_three_ready"] is (idx >= 3)
            assert subj in payload["sample_subjects"]
            assert "manager-beta" in payload["suggested_routing_hint"]
            if idx < 3:
                assert "[Rule of 3" not in matching[0]["title"]
            else:
                assert matching[0]["title"].startswith("[Rule of 3 · 3x]")
                assert set(subjects) <= set(payload["sample_subjects"])

        # A correction in a different project gets its own separate pending proposal.
        other_prop = await db_session_routing.record_routing_correction_learning(
            from_bot_id="manager-alpha",
            to_bot_id="manager-beta",
            subject="Query ranking drift",
            reason="Belongs to Beta for Search",
            session_key="workspace:web:ws-search",
            project_id=proj_b["id"],
            pool=pool,
        )
        assert other_prop is not None
        assert other_prop["target_ref"] == f"routing_correction:manager-alpha->manager-beta:project:{proj_b['id']}"
        other_payload = json.loads(other_prop["proposed_content"])
        assert other_payload["occurrence_count"] == 1
        assert other_payload["rule_of_three_ready"] is False

        # Reassigning a session with project_id propagates project scoping into learning synthesis.
        t_id = "task-reassign-rule3"
        await db_tasks.create_task(
            task_id=t_id,
            project_id=proj_a["id"],
            requirement="Reassign test",
            work_dir=str(tmp_path),
            title="Settlement reconciliation",
            manager_id="manager-alpha",
            pool=pool,
        )
        skey = f"task:web:{t_id}"
        await db_live_workers.set_task_coordinator(
            t_id, coordinator_mode="employee", coordinator_session_key=skey, pool=pool,
        )
        await db_bot_sessions.sync_task_to_session(await db_tasks.get_task(t_id, pool=pool), pool=pool)
        reassigned = await db_session_routing.reassign_session_owner(
            from_bot_id="manager-alpha",
            session_key=skey,
            to_bot_id="manager-beta",
            handoff_summary="Settlement belongs to Beta",
            pool=pool,
        )
        assert reassigned["learning_proposal_id"] is not None
        updated_prop = await db_inbound.get_learning_proposal(reassigned["learning_proposal_id"], pool=pool)
        assert updated_prop is not None
        assert updated_prop["title"].startswith("[Rule of 3 · 4x]")
        updated_payload = json.loads(updated_prop["proposed_content"])
        assert updated_payload["occurrence_count"] == 4
        assert updated_payload["rule_of_three_ready"] is True
        assert "Settlement reconciliation" in updated_payload["sample_subjects"]

    run_db(check, monkeypatch)


def test_workspace_cleanup_rehomes_orphaned_tasks_and_non_colliding_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def check(pool: asyncpg.Pool) -> None:
        proj = await db_projects.create_project(name="OrphanProj", work_dir=str(tmp_path), pool=pool)
        await _seed_bot(pool, "manager-active", "Active Bot", enabled=True)
        await _seed_bot(pool, "manager-retired", "Retired Bot", enabled=False)

        # 1. Active bot task -> must NOT be matched or touched.
        await db_tasks.create_task(
            task_id="task-active-bot",
            project_id=proj["id"],
            requirement="Stay with active bot",
            work_dir=str(tmp_path),
            title="Active bot task",
            manager_id="manager-active",
            status="completed",
            pool=pool,
        )

        # 2. Retired bot task with non-colliding manager_sessions + live_worker_dispatches -> re-homed cleanly.
        t_clean = "task-retired-clean"
        await db_tasks.create_task(
            task_id=t_clean,
            project_id=proj["id"],
            requirement="Clean rehome",
            work_dir=str(tmp_path),
            title="Retired task clean",
            manager_id="manager-retired",
            status="completed",
            pool=pool,
        )
        skey_clean = f"task:web:{t_clean}"
        await db_live_workers.set_task_coordinator(
            t_clean, coordinator_mode="employee", coordinator_session_key=skey_clean, pool=pool,
        )
        await db_bot_sessions.sync_task_to_session(await db_tasks.get_task(t_clean, pool=pool), pool=pool)
        await pool.execute(
            """
            UPDATE manager_sessions
            SET session_id = 'stale-provider-sess',
                runtime_type = 'claude-code',
                profile_id = 'prof-old',
                provider_id = 'prov-old'
            WHERE manager_id = 'manager-retired' AND session_key = $1
            """,
            skey_clean,
        )
        await db_live_workers.upsert_dispatch(
            {
                "id": "lw-retired-1",
                "task_id": t_clean,
                "manager_id": "manager-retired",
                "coordinator_session_key": skey_clean,
                "seat_key": "worker-1",
                "role_kind": "work",
                "role_key": "worker",
                "role_charter": "Audit",
                "title": "Worker 1",
                "spec": "Audit",
                "worktree_mode": "shared",
                "work_dir": str(tmp_path),
                "state": "released",
                "keep_open": False,
                "transport_mode": "duplex_chat",
                "project_id": proj["id"],
            },
            pool=pool,
        )

        # 3. Retired bot task with a COLLIDING session_key already owned by default manager -> no PK violation!
        t_collide = "task-retired-collide"
        await db_tasks.create_task(
            task_id=t_collide,
            project_id=proj["id"],
            requirement="Colliding session rehome",
            work_dir=str(tmp_path),
            title="Retired task colliding",
            manager_id="manager-retired",
            status="stopped",
            pool=pool,
        )
        skey_collide = f"task:web:{t_collide}"
        await db_live_workers.set_task_coordinator(
            t_collide, coordinator_mode="employee", coordinator_session_key=skey_collide, pool=pool,
        )
        await db_bot_sessions.sync_task_to_session(await db_tasks.get_task(t_collide, pool=pool), pool=pool)
        # Seed a colliding row on default manager with the exact same session_key.
        await pool.execute(
            """
            INSERT INTO manager_sessions (manager_id, session_key, kind, channel_id, chat, lifecycle_state)
            VALUES ('manager', $1, 'task', 'web', $2, 'active')
            """,
            skey_collide,
            t_collide,
        )

        preview = await workspace_cleanup.cleanup_workspaces(
            runtime_root=tmp_path, older_than_days=7, dry_run=True, pool=pool,
        )
        assert preview["orphaned_manager_tasks_matched"] == 2
        assert preview["tasks_reattributed"] == 0

        ran = await workspace_cleanup.cleanup_workspaces(
            runtime_root=tmp_path, older_than_days=7, dry_run=False, pool=pool,
        )
        assert ran["orphaned_manager_tasks_matched"] == 2
        assert ran["tasks_reattributed"] == 2

        # Active bot task untouched.
        t_active_row = await db_tasks.get_task("task-active-bot", pool=pool)
        assert t_active_row is not None and t_active_row["manager_id"] == "manager-active"

        # Both retired tasks re-attributed to default manager.
        for tid in (t_clean, t_collide):
            row = await db_tasks.get_task(tid, pool=pool)
            assert row is not None and row["manager_id"] == managers_api.DEFAULT_MANAGER_ID

        # Non-colliding manager_session moved to 'manager' with provider runtime fields cleared.
        moved_ms = await pool.fetchrow(
            "SELECT manager_id, session_id, runtime_type, profile_id, provider_id "
            "FROM manager_sessions WHERE session_key = $1",
            skey_clean,
        )
        assert moved_ms is not None
        assert moved_ms["manager_id"] == managers_api.DEFAULT_MANAGER_ID
        assert moved_ms["session_id"] is None
        assert moved_ms["runtime_type"] is None
        assert moved_ms["profile_id"] is None
        assert moved_ms["provider_id"] is None

        # Live worker dispatch re-attributed to default manager.
        lw_row = await db_live_workers.get_dispatch("lw-retired-1", pool=pool)
        assert lw_row is not None and lw_row["manager_id"] == managers_api.DEFAULT_MANAGER_ID

        # Colliding default manager session still intact.
        default_colliding = await pool.fetchval(
            "SELECT count(*) FROM manager_sessions WHERE manager_id = 'manager' AND session_key = $1",
            skey_collide,
        )
        assert default_colliding == 1

    run_db(check, monkeypatch)


@pytest.mark.parametrize("status", ["completed", "failed", "stopped", "cancelled"])
def test_task_router_manager_for_logs_info_for_terminal_and_warning_for_active(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, status: str,
) -> None:
    router = TaskRouter(runtime_root=tmp_path)
    router.manager_running = lambda mid: mid == "manager"

    terminal_task = Task(
        task_id=f"task-{status}",
        requirement="r",
        goal_id="g1",
        work_dir="/tmp",
        project_id="p1",
        status=status,
        manager_id="manager-archived",
    )
    active_task = Task(
        task_id="task-active",
        requirement="r",
        goal_id="g1",
        work_dir="/tmp",
        project_id="p1",
        status="executing",
        manager_id="manager-archived",
    )

    with caplog.at_level(logging.INFO, logger="looper.agents.tiers.task"):
        assert router._manager_for(terminal_task) == MANAGER_ADDRESS
        assert router._manager_for(terminal_task) == MANAGER_ADDRESS  # deduplicated
        assert router._manager_for(active_task) == MANAGER_ADDRESS
        assert router._manager_for(active_task) == MANAGER_ADDRESS  # deduplicated

    term_records = [r for r in caplog.records if terminal_task.task_id in r.getMessage()]
    active_records = [r for r in caplog.records if active_task.task_id in r.getMessage()]
    assert len(term_records) == 1 and term_records[0].levelno == logging.INFO
    assert len(active_records) == 1 and active_records[0].levelno == logging.WARNING


def test_workspaces_cleanup_run_domain_tool_skips_task_id_impact(tmp_path: Path, monkeypatch) -> None:
    """``workspaces.cleanup_run`` has no ``task_id`` argument and must not crash in ``workspaces.impact``."""
    import asyncio
    from looper.agents import api_v1, workspace_cleanup
    from looper.agents.http_server import AgentHTTPServer
    from looper.agents.ops import Call, Turn

    called: list[dict[str, object]] = []

    async def fake_cleanup(**kwargs):
        called.append(kwargs)
        return {
            "dry_run": False,
            "older_than_days": kwargs["older_than_days"],
            "worktrees_matched": 0,
            "orphan_dirs_matched": 0,
            "stale_tasks_matched": 0,
            "orphaned_manager_tasks_matched": 0,
            "worktrees_cleaned": 0,
            "orphan_dirs_cleaned": 0,
            "tasks_archived": 0,
            "tasks_reattributed": 0,
            "skipped": [],
            "items": [],
        }

    monkeypatch.setattr(workspace_cleanup, "cleanup_workspaces", fake_cleanup)

    server = AgentHTTPServer.__new__(AgentHTTPServer)
    server._runtime_root = tmp_path
    server._task_router = None

    op = next(o for o in api_v1.operations() if o.operation_id == "workspaces.cleanup_run")
    principal = api_v1.Principal(kind="operator")
    tool = server._domain_tool(op, {}, principal)

    async def check() -> None:
        call = Call(arguments={"older_than_days": 7}, turn=Turn(channel="http", chat="operator"), platform=None)
        assert tool.escalate is not None
        assert await tool.escalate(call) is None
        result = await tool.run(call)
        assert result["dry_run"] is False
        assert len(called) == 1 and called[0]["dry_run"] is False

    asyncio.run(check())
