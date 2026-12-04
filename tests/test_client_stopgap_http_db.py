"""A client's HTTP request for these changes, in the real nested request shape, is refused and changes nothing; the
operator's identical request is applied. One row per field-based entry point. Mutation: no ``client_stopgap.refusal``
check in ``ClientOps.call`` (every client row turns red)."""

import pytest

from looper.db import projects, tasks
from tests.db_support import DSN, run_db
from tests.test_api_v1_project_role_templates_db import _api
from tests.test_client_stopgap import MESSAGE
from tests.test_ops_tasks_db import _task
from tests.test_task_agents_db import _profiles

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


async def _state(pool, project_id):
    return {
        "background": (await projects.get_project(project_id, pool=pool))["background"],
        "custom_prompt": await pool.fetchval("SELECT custom_prompt FROM agent_profiles WHERE id = 'agent-sonnet'"),
        "role_prompt": await pool.fetchval("SELECT system_prompt FROM role_configs WHERE role = 'planner'"),
        "requirement": (await tasks.get_task("task-a", pool=pool))["requirement"],
        "projects": await pool.fetchval("SELECT count(*) FROM projects"),
    }


@pytest.mark.parametrize("operation", ["project_admin.update", "profiles.update", "tasks.configure", "tasks.create",
                                       "roles.update"])
def test_client_http_request_is_refused_and_the_operators_is_applied(tmp_path, monkeypatch, operation):
    async def run(pool):
        project = await projects.create_project(name="Example", pool=pool)
        await _profiles(pool)
        await _task(pool, "task-a", "init", project)
        bodies = {
            "project_admin.update": {"project_id": project["id"], "fields": {"background": "Changed background"}},
            "profiles.update": {"profile_id": "agent-sonnet", "fields": {"custom_prompt": "Changed prompt"}},
            "tasks.configure": {"task_id": "task-a", "requirement": "Changed requirement"},
            "roles.update": {"role": "planner", "fields": {"system_prompt": "Changed role prompt"}},
            "tasks.create": {"requirement": "Build", "project": {
                "name": "Another", "work_dir": str(tmp_path / "another"), "background": "Changed background"}},
        }
        before = await _state(pool, project["id"])
        async with _api(tmp_path, pool) as call:
            status, answer = await call(operation, bodies[operation], client=True)
            assert (status, answer["error"]["code"], answer["error"]["message"]) == (403, "forbidden", MESSAGE), answer
            assert await _state(pool, project["id"]) == before  # nothing applied
            assert "confirmation_id" not in answer
            status, answer = await call(operation, bodies[operation])  # the operator
            assert status in (200, 202), answer
            assert await _state(pool, project["id"]) != before

    run_db(run, monkeypatch, timeout=60)
