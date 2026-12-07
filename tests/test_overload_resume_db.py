"""The resume after an exit without proof of a lost lock names the interrupted steps from the stored plan."""

from __future__ import annotations

from typing import Any

import pytest

from looper.agents import serve
from tests.db_support import DSN, run_db
from tests.test_ops_tasks_db import _project, _task

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


def test_the_interrupted_steps_are_read_from_the_stored_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        project = await _project(pool)
        await _task(pool, "task-a", "running", project)
        await pool.execute("INSERT INTO task_plans (task_id, plan_id, status) VALUES ('task-a', 'plan-a', 'executing')")
        await pool.execute(
            "INSERT INTO task_steps (id, task_id, step_index, step_key, instruction, status) VALUES "
            "('s0', 'task-a', 0, 'build', 'run', 'dispatched'), ('s1', 'task-a', 1, '', 'run', 'dispatched'), "
            "('s2', 'task-a', 2, 'docs', 'run', 'pending')")
        # A step without a key is named by its index; only dispatched steps were interrupted.
        assert await serve._interrupted_steps(serve.LeftRunning(["task-a"], [])) == {"task-a": ["build", "1"]}

    run_db(test, monkeypatch)
