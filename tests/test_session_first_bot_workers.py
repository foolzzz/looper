"""Tests for Session-First Bot sessions, mutable ``session.project_id``, and recursive Worker trees."""

from __future__ import annotations

import asyncio
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper.agents import api_v1, session_routing
from looper.agents.live_workers import LiveWorkerPool
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import sessions as sessions_domain
from looper.db import bot_sessions as db_bot_sessions
from looper.db import live_workers as db_live_workers
from looper.db import projects as db_projects
from looper.db import tasks as db_tasks
from looper.db.connection import ensure_schema
from looper.db.migrations import session_first_bot_workers as mig_2780
from tests.db_support import run_db


def test_workspace_session_key_routing_rules():
    sid = session_routing.new_workspace_thread_id()
    assert session_routing.WORKSPACE_THREAD.fullmatch(sid) is not None
    key = session_routing.workspace_key(sid)
    assert key.kind is session_routing.SessionKind.WORKSPACE
    assert key.text == f"workspace:web:{sid}"
    assert session_routing.full_capability(key) is True
    assert session_routing.always_routed(key) is True
    with pytest.raises(ValueError, match="never parsed from text"):
        session_routing.parse_key_text(key.text)
    with pytest.raises(ValueError, match="workspace session key"):
        session_routing.workspace_key("bad-id")


def test_match_project_id_in_rows_longest_prefix_and_boundary(tmp_path: Path):
    parent_dir = tmp_path / "workspace"
    nested_dir = parent_dir / "service-a"
    sibling_dir = tmp_path / "workspace-other"
    for d in (parent_dir, nested_dir, sibling_dir):
        d.mkdir(parents=True, exist_ok=True)
    sub_dir = nested_dir / "src" / "api"
    sub_dir.mkdir(parents=True, exist_ok=True)

    rows = [
        {"id": "proj-parent", "work_dir": str(parent_dir)},
        {"id": "proj-nested", "work_dir": str(nested_dir)},
    ]
    assert db_bot_sessions.match_project_id_in_rows(str(sub_dir), rows) == "proj-nested"
    assert db_bot_sessions.match_project_id_in_rows(str(parent_dir), rows) == "proj-parent"
    assert db_bot_sessions.match_project_id_in_rows(str(sibling_dir), rows) is None
    assert db_bot_sessions.match_project_id_in_rows("", rows) is None


def test_build_recursive_worker_tree_depth_cycle_and_orphan_guards():
    rows = [
        {"id": "w1", "parent_dispatch_id": None, "seat_key": "root-1", "tree_depth": 1, "state": "working"},
        {"id": "w2", "parent_dispatch_id": "w1", "seat_key": "child-2", "tree_depth": 2, "state": "working"},
        {"id": "w3", "parent_dispatch_id": "w2", "seat_key": "child-3", "tree_depth": 3, "state": "idle"},
        {"id": "w4", "parent_dispatch_id": "w3", "seat_key": "child-4", "tree_depth": 4, "state": "idle"},
        # Depth 5 is clipped by MAX_WORKER_TREE_DEPTH=4.
        {"id": "w5", "parent_dispatch_id": "w4", "seat_key": "child-5", "tree_depth": 5, "state": "idle"},
        # Orphan whose parent is missing gets promoted to root (depth 1).
        {"id": "w-orphan", "parent_dispatch_id": "missing-id", "seat_key": "orphan", "tree_depth": 2, "state": "idle"},
        # Self-cycle gets safely promoted and never infinite-loops.
        {"id": "w-self", "parent_dispatch_id": "w-self", "seat_key": "self-loop", "tree_depth": 1, "state": "idle"},
    ]
    roots, max_depth = db_bot_sessions.build_recursive_worker_tree(rows)
    assert max_depth == 4
    by_id = {n["dispatch_id"]: n for n in roots}
    assert set(by_id) == {"w1", "w-orphan", "w-self"}
    w2 = by_id["w1"]["children"][0]
    w3 = w2["children"][0]
    w4 = w3["children"][0]
    assert w4["dispatch_id"] == "w4"
    assert w4["tree_depth"] == 4
    assert w4["children"] == []


def test_migration_2780_ddl_and_idempotency(monkeypatch):
    async def check(pool: asyncpg.Pool):
        async with pool.acquire() as conn:
            assert await mig_2780.pending(conn) is False
            ran = await mig_2780.apply(conn, sql="", state="")
            assert ran is False
            await ensure_schema(conn)
            # Verify workspace kind and tree_depth constraints exist and are validated.
            validated = await conn.fetchval(
                """
                SELECT bool_and(convalidated)
                FROM pg_constraint
                WHERE conname IN (
                    'manager_sessions_kind_check',
                    'manager_sessions_lifecycle_state_check',
                    'manager_sessions_auto_archive_check',
                    'live_worker_dispatches_dispatch_kind_check',
                    'live_worker_dispatches_kind_task_check',
                    'live_worker_dispatches_tree_depth_check'
                )
                """
            )
            assert validated is True

    run_db(check, monkeypatch)


def test_sessions_crud_mutable_project_id_and_null_only_autopopulate(monkeypatch, tmp_path: Path):
    async def check(pool: asyncpg.Pool):
        d1 = tmp_path / "repo-alpha"
        d2 = tmp_path / "repo-beta"
        d1.mkdir()
        d2.mkdir()
        p1 = await db_projects.create_project(name="Alpha", work_dir=str(d1), pool=pool)
        p2 = await db_projects.create_project(name="Beta", work_dir=str(d2), pool=pool)

        op_create = api_v1.find("POST", "/api/v1/sessions/create")
        op_update = api_v1.find("POST", "/api/v1/sessions/update")
        op_list = api_v1.find("POST", "/api/v1/sessions/list")
        op_get = api_v1.find("POST", "/api/v1/sessions/get")

        # Create session with project_id=None.
        created = await sessions_domain.run(None, op_create, {"bot_id": "manager", "title": "Cross-repo chat"}, api_v1.OPERATOR, {})
        sess = created["session"]
        assert sess["project_id"] is None
        assert sess["kind"] == "workspace"
        assert sess["lifecycle_state"] == "active"
        skey = sess["session_key"]

        # Auto-populate only when project_id IS NULL.
        auto_pid = await db_bot_sessions.maybe_populate_session_project("manager", skey, str(d1), pool=pool)
        assert auto_pid == p1["id"]
        # Subsequent auto-populate with another directory must NOT overwrite existing project_id.
        second_auto = await db_bot_sessions.maybe_populate_session_project("manager", skey, str(d2), pool=pool)
        assert second_auto is None

        # Explicit sessions.update can rebind P1 -> P2 and clear P2 -> None.
        rebound = await sessions_domain.run(
            None,
            op_update,
            {"bot_id": "manager", "session_key": skey, "project_id": p2["id"], "title": "Renamed"},
            api_v1.OPERATOR,
            {},
        )
        assert rebound["session"]["project_id"] == p2["id"]
        assert rebound["session"]["title"] == "Renamed"

        cleared = await sessions_domain.run(
            None,
            op_update,
            {"bot_id": "manager", "session_key": skey, "project_id": None},
            api_v1.OPERATOR,
            {},
        )
        assert cleared["session"]["project_id"] is None

        fetched = await sessions_domain.run(
            None, op_get, {"bot_id": "manager", "session_key": skey}, api_v1.OPERATOR, {}
        )
        assert fetched["session"]["project_id"] is None

        listed = await sessions_domain.run(None, op_list, {"bot_id": "manager"}, api_v1.OPERATOR, {})
        assert any(item["session_key"] == skey for item in listed["items"])

    run_db(check, monkeypatch)


def test_backfill_legacy_tasks_and_idempotency(monkeypatch, tmp_path: Path):
    async def check(pool: asyncpg.Pool):
        p = await db_projects.create_project(name="Legacy", work_dir=str(tmp_path), pool=pool)
        # Insert two tasks directly without triggering dual-write to test backfill from scratch.
        old_time = datetime.now(timezone.utc) - timedelta(days=10)
        recent_time = datetime.now(timezone.utc)
        await pool.execute(
            """
            INSERT INTO tasks (id, requirement, project_id, status, work_dir, manager_id, created_at, updated_at, completed_at)
            VALUES
                ('task-old-completed', 'Old job', $1, 'completed', $2, 'manager', $3, $3, $3),
                ('task-live-running', 'Live job', $1, 'running', $2, 'manager', $4, $4, NULL)
            """,
            p["id"],
            str(tmp_path),
            old_time,
            recent_time,
        )
        first = await db_bot_sessions.backfill_legacy_tasks(batch_size=1, pool=pool)
        assert first["backfilled_tasks"] == 2
        second = await db_bot_sessions.backfill_legacy_tasks(batch_size=1, pool=pool)
        assert second["backfilled_tasks"] == 0

        old_sess = await db_bot_sessions.get_session(legacy_task_id="task-old-completed", pool=pool)
        live_sess = await db_bot_sessions.get_session(legacy_task_id="task-live-running", pool=pool)
        assert old_sess is not None and old_sess["lifecycle_state"] == "archived"
        assert live_sess is not None and live_sess["lifecycle_state"] == "active"

    run_db(check, monkeypatch)


def test_recursive_worker_depth_limit_bottom_up_stop_and_project_work_summary(monkeypatch, tmp_path: Path):
    async def check(pool: asyncpg.Pool):
        d1 = tmp_path / "repo-1"
        d2 = tmp_path / "repo-2"
        d1.mkdir()
        d2.mkdir()
        p1 = await db_projects.create_project(name="RepoOne", work_dir=str(d1), pool=pool)
        p2 = await db_projects.create_project(name="RepoTwo", work_dir=str(d2), pool=pool)

        sess = await db_bot_sessions.create_session(
            bot_id="manager", title="Multi-repo work", project_id=p1["id"], work_dir=str(d1), pool=pool
        )
        skey = sess["session_key"]

        # Insert a 4-level worker hierarchy where Depth 2 works in cross-repo Project p2.
        for depth, (did, parent_id, pid, wdir) in enumerate(
            [
                ("lw-d1", None, p1["id"], str(d1)),
                ("lw-d2", "lw-d1", p2["id"], str(d2)),
                ("lw-d3", "lw-d2", p2["id"], str(d2)),
                ("lw-d4", "lw-d3", p2["id"], str(d2)),
            ],
            start=1,
        ):
            await db_live_workers.upsert_session_dispatch(
                {
                    "id": did,
                    "task_id": None,
                    "manager_id": "manager",
                    "coordinator_session_key": skey,
                    "seat_key": f"seat-{depth}",
                    "role_kind": "work",
                    "role_key": "worker",
                    "title": f"Depth {depth}",
                    "spec": f"Do depth {depth}",
                    "worktree_mode": "shared",
                    "work_dir": wdir,
                    "state": "working",
                    "project_id": pid,
                    "parent_dispatch_id": parent_id,
                    "tree_depth": depth,
                },
                pool=pool,
            )

        # sessions.tree returns the nested 4-level tree.
        op_tree = api_v1.find("POST", "/api/v1/sessions/tree")
        tree = await sessions_domain.run(
            None, op_tree, {"bot_id": "manager", "session_key": skey}, api_v1.OPERATOR, {}
        )
        assert tree["total_workers"] == 4
        assert tree["max_depth_reached"] == 4
        assert tree["root"]["children"][0]["children"][0]["children"][0]["children"][0]["dispatch_id"] == "lw-d4"

        # Depth 5 spawn attempt is rejected with INVALID + worker_depth_limit_exceeded.
        live_pool = LiveWorkerPool(runtime_root=tmp_path)
        with pytest.raises(OpError) as exc_info:
            await live_pool.start_session_workers(
                manager_id="manager",
                session_key=skey,
                parent_dispatch_id="lw-d4",
                workers=[{"seat_key": "seat-5", "spec": "Too deep"}],
            )
        assert exc_info.value.code is ErrorCode.INVALID
        assert exc_info.value.details.get("reason") == "worker_depth_limit_exceeded"

        # projects.work_summary for p2 surfaces the session via its cross-repo child worker!
        op_summary = api_v1.find("POST", "/api/v1/projects/work_summary")
        summary = await sessions_domain.run(
            None, op_summary, {"project_id": p2["id"]}, api_v1.OPERATOR, {}
        )
        assert len(summary["sessions"]) == 1
        assert summary["sessions"][0]["session_key"] == skey
        assert summary["sessions"][0]["match_kind"] == "worker"

        # list_descendant_dispatches returns bottom-up order (Depth 4 -> 3 -> 2).
        descendants = await db_bot_sessions.list_descendant_dispatches(
            parent_dispatch_id="lw-d1", active_only=True, pool=pool
        )
        assert [d["id"] for d in descendants] == ["lw-d4", "lw-d3", "lw-d2"]

        # stop_session_tree cascades bottom-up (4 -> 3 -> 2 -> 1).
        stopped = await live_pool.stop_session_tree(
            bot_id="manager", session_key=skey, parent_dispatch_id="lw-d1", cleanup_worktrees=False
        )
        assert [s["dispatch_id"] for s in stopped] == ["lw-d4", "lw-d3", "lw-d2", "lw-d1"]

    run_db(check, monkeypatch)


def test_always_resumable_send_auto_restore_and_planner_handoff(monkeypatch, tmp_path: Path):
    async def check(pool: asyncpg.Pool):
        p = await db_projects.create_project(name="Handoff", work_dir=str(tmp_path), pool=pool)
        await db_tasks.create_task(
            task_id="task-legacy-done",
            requirement="Implement feature X",
            project_id=p["id"],
            status="completed",
            work_dir=str(tmp_path),
            manager_id="manager",
            pool=pool,
        )
        await pool.execute(
            "UPDATE tasks SET coordinator_mode = 'planner', result_summary = 'Done v1' WHERE id = 'task-legacy-done'"
        )
        sess = await db_bot_sessions.get_session(legacy_task_id="task-legacy-done", pool=pool)
        assert sess is not None
        # Archive it first with auto_archive_idle_seconds set.
        await db_bot_sessions.update_session("manager", sess["session_key"], auto_archive_idle_seconds=3600, pool=pool)
        await db_bot_sessions.set_lifecycle_state("manager", sess["session_key"], state="archived", pool=pool)

        deliver_mock = AsyncMock(return_value={"correlation_id": "corr-123"})
        fake_server = SimpleNamespace(_deliver_chat=deliver_mock)
        op_send = api_v1.find("POST", "/api/v1/sessions/send")

        res = await sessions_domain.run(
            fake_server,
            op_send,
            {"bot_id": "manager", "session_key": sess["session_key"], "text": "Please add edge-case tests"},
            api_v1.OPERATOR,
            {},
        )
        assert res["auto_restored"] is True
        assert res["handed_off"] is True
        assert res["correlation_id"] == "corr-123"

        # Verify session is active, auto_archive cleared, and task upgraded to employee mode.
        refreshed = await db_bot_sessions.get_session(bot_id="manager", session_key=sess["session_key"], pool=pool)
        assert refreshed is not None
        assert refreshed["lifecycle_state"] == "active"
        assert refreshed["auto_archive_idle_seconds"] is None
        task_after = await db_tasks.get_task("task-legacy-done", pool=pool)
        assert task_after is not None and task_after["coordinator_mode"] == "employee"

        delivered_text = deliver_mock.call_args.kwargs["text"]
        assert "[LEGACY PLANNER HANDOFF]" in delivered_text
        assert "Implement feature X" in delivered_text
        assert "Done v1" in delivered_text
        assert "Please add edge-case tests" in delivered_text

    run_db(check, monkeypatch)


def test_sessions_archive_dirty_worktree_guard(monkeypatch, tmp_path: Path):
    repo = tmp_path / "dirty-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    # Create an uncommitted dirty file.
    (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")

    async def check(pool: asyncpg.Pool):
        sess = await db_bot_sessions.create_session(bot_id="manager", title="Dirty WT", pool=pool)
        skey = sess["session_key"]
        await db_live_workers.upsert_session_dispatch(
            {
                "id": "lw-dirty",
                "task_id": None,
                "manager_id": "manager",
                "coordinator_session_key": skey,
                "seat_key": "dirty-seat",
                "role_kind": "work",
                "role_key": "worker",
                "title": "Dirty worker",
                "spec": "Edit files",
                "worktree_mode": "worktree",
                "work_dir": str(repo),
                "state": "idle",
            },
            pool=pool,
        )
        op_archive = api_v1.find("POST", "/api/v1/sessions/archive")
        with pytest.raises(OpError) as exc_info:
            await sessions_domain.run(
                None, op_archive, {"bot_id": "manager", "session_key": skey}, api_v1.OPERATOR, {}
            )
        assert exc_info.value.code is ErrorCode.CONFLICT
        assert exc_info.value.details.get("reason") == "dirty_worktree"

        # With force=True, archiving succeeds cleanly.
        archived = await sessions_domain.run(
            None, op_archive, {"bot_id": "manager", "session_key": skey, "force": True}, api_v1.OPERATOR, {}
        )
        assert archived["session"]["lifecycle_state"] == "archived"

    run_db(check, monkeypatch)


def test_sessions_request_schemas_allow_optional_fields():
    """Minimal/partial payloads for sessions.* and projects.work_summary must pass HTTP v1 schema validation."""
    cases = [
        ("/api/v1/sessions/list", {}),
        ("/api/v1/sessions/list", {"limit": 10, "lifecycle_state": "active"}),
        ("/api/v1/sessions/list", {"project_id": "proj-1", "include_worker_projects": True}),
        ("/api/v1/sessions/get", {"legacy_task_id": "task-1"}),
        ("/api/v1/sessions/get", {"bot_id": "manager", "session_key": "workspace:web:ws-1"}),
        ("/api/v1/sessions/create", {}),
        ("/api/v1/sessions/create", {"bot_id": "manager", "project_id": "proj-1"}),
        ("/api/v1/sessions/update", {"bot_id": "manager", "session_key": "workspace:web:ws-1", "project_id": None}),
        ("/api/v1/sessions/tree", {"bot_id": "manager", "session_key": "workspace:web:ws-1"}),
        ("/api/v1/sessions/send", {"bot_id": "manager", "session_key": "workspace:web:ws-1", "text": "hello"}),
        ("/api/v1/sessions/archive", {"bot_id": "manager", "session_key": "workspace:web:ws-1"}),
        ("/api/v1/sessions/restore", {"bot_id": "manager", "session_key": "workspace:web:ws-1"}),
        (
            "/api/v1/sessions/spawn_workers",
            {"bot_id": "manager", "session_key": "workspace:web:ws-1", "workers": [{"spec": "run tests"}]},
        ),
        ("/api/v1/projects/work_summary", {"project_id": "proj-1"}),
    ]
    for path, payload in cases:
        op = api_v1.find("POST", path)
        assert op is not None, f"missing operation {path}"
        assert api_v1.validate_arguments(op.request, payload) == payload, f"{path} rejected valid payload {payload}"
