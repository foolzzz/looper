"""The research marker on PostgreSQL: its migration, that it is written with the task and never changes, and that the
launch decision reads it. The immutability check is the trigger of ``migrations/task_research.py``: dropping it turns
``test_nothing_changes_the_marker`` red."""
from __future__ import annotations

import asyncpg
import pytest

from looper.agents import research
from looper.agents.agent_settings import Access, AgentType
from looper.db import connection, migrations, projects, tasks
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")

MARKER = research.marker(source_kind="intent", source_id="I-0001", budget_usd=3, created_via="test")


async def _task(pool, task_id="r1", **fields):
    project = await projects.create_project(name=f"P-{task_id}", pool=pool)
    await tasks.create_task(task_id=task_id, requirement="Look", project_id=project["id"], pool=pool, **fields)
    return project


def test_the_marker_and_its_cap_are_written_with_the_task(monkeypatch):
    async def run(pool):
        await _task(pool, research=MARKER, budget_usd=99, workspace_mode="worktree")
        task = await tasks.get_task("r1", pool=pool)
        assert task["workspace_mode"] == "in_place"
        assert task["research"] == MARKER
        assert task["budget_usd"] == 3.0  # the marker's cap, whatever the caller passed
        await _task(pool, "o1")
        assert (await tasks.get_task("o1", pool=pool))["research"] is None
    run_db(run, monkeypatch)


def test_nothing_changes_the_marker(monkeypatch):
    async def run(pool):
        project = await _task(pool, research=MARKER)
        await _task(pool, "o1")
        other = {**MARKER, "budget_usd": 20.0}
        for statement, args in (("UPDATE tasks SET research = NULL WHERE id = 'r1'", ()),
                                ("UPDATE tasks SET research = $1::jsonb WHERE id = 'r1'", ('{"source": {}}',)),
                                ("UPDATE tasks SET research = $1::jsonb WHERE id = 'o1'", ('{"budget_usd": 1}',))):
            with pytest.raises(asyncpg.PostgresError, match="cannot change"):
                await pool.execute(statement, *args)
        # The ordinary operations leave it as it was.
        await tasks.update_task_status("r1", "running", pool=pool)
        await tasks.set_task_budget("r1", 5.0, pool=pool)
        await tasks.set_task_project("r1", project["id"], pool=pool)
        await tasks.reset_task_for_restart("r1", pool=pool)
        task = await tasks.get_task("r1", pool=pool)
        assert task["research"] == MARKER and other != task["research"]
        assert (await tasks.get_task("o1", pool=pool))["research"] is None
        await pool.execute("UPDATE tasks SET research = research WHERE id = 'r1'")  # no change is not a change
    run_db(run, monkeypatch)


def test_the_launch_decision_reads_the_stored_marker(monkeypatch):
    async def run(pool):
        await _task(pool, research=MARKER)
        await _task(pool, "o1")
        assert await research.access_for("r1", AgentType.PLANNER) is Access.RESEARCH
        assert await research.access_for("r1", AgentType.WORKER) is Access.EXPLORE
        assert await research.access_for("o1", AgentType.WORKER) is None
        assert await research.access_for("gone", AgentType.WORKER) is None
        assert await research.access_for(None, AgentType.WORKER) is None
        from looper.db import projects as db_projects
        assert (await db_projects.get_task_project("r1", pool=pool))["task_research"] == MARKER
        assert (await db_projects.get_task_project("o1", pool=pool))["task_research"] is None
    run_db(run, monkeypatch)


def test_a_database_without_the_column_gets_it_and_reopens_idempotently(monkeypatch):
    async def run(pool):
        await _task(pool, research=MARKER)
        await pool.execute("DROP TRIGGER tasks_research_immutable ON tasks")
        await pool.execute("ALTER TABLE tasks DROP COLUMN research")
        await pool.execute("DELETE FROM schema_migrations WHERE name = 'task_research'")
        async with pool.acquire() as conn:
            assert await connection.schema_change_pending(conn)
            await connection.ensure_schema(conn)
            assert not await connection.schema_change_pending(conn)
        assert (await tasks.get_task("r1", pool=pool))["research"] is None
        async with pool.acquire() as conn:
            await connection.ensure_schema(conn)
        assert "task_research" in {m.name for m in migrations.discover()}
        assert await pool.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name = 'task_research')")
        # The trigger came back with the column: an ordinary task cannot become a research task either.
        with pytest.raises(asyncpg.PostgresError, match="cannot change"):
            await pool.execute("UPDATE tasks SET research = $1::jsonb WHERE id = 'r1'", '{"budget_usd": 1}')
    run_db(run, monkeypatch)


def test_the_room_and_the_planner_operations_read_a_research_task_without_a_room(monkeypatch):
    """A project with the room on still gives a research task none: the room's three readers and the Planner
    operations' settings all decide from the task."""
    from looper.agents.ops import planner as ops_planner
    from looper.agents.room import RoomService
    from looper.agents.ops import ErrorCode, OpError

    async def run(pool):
        await _task(pool, research=MARKER)
        await _task(pool, "o1")
        room = RoomService(batch_seconds=0)
        assert await room.enabled("o1") is True  # positive control: the project's room is on
        assert await room.enabled("r1") is False
        with pytest.raises(OpError) as refused:
            await room._context("r1")
        assert refused.value.code == ErrorCode.FORBIDDEN
        assert (await room._context("o1")) is not None
        assert (await ops_planner._execution(await tasks.get_task("o1", pool=pool))).room_on is True
        assert (await ops_planner._execution(await tasks.get_task("r1", pool=pool))).room_on is False
    run_db(run, monkeypatch)
