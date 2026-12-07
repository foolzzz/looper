"""The cross-runtime fallback switch and the profile save notice, against a real database."""

import pytest

from looper.agents import fallback_policy, profile_registry
from looper.agents.v1_domains import cross_runtime_fallback as switch_api
from looper.agents.model_uses import list_uses
from looper.db import system_settings
from tests.db_support import DSN, run_db, run_with_models
from tests.test_api_v1_profiles_db import _api

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


async def _create(call, runtime_id, protocol, **fields):
    model = (await profile_registry.create_model({
        "provider_id": "prov-test", "name": fields["name"].lower().replace(" ", "-"), "protocol": protocol}))["model"]
    status, result = await call("profiles.create", {"runtime_id": runtime_id, "model_id": model["model_id"], **fields})
    assert status == 200, result
    return result["result"]


async def _runtimes(pool):
    await pool.execute("INSERT INTO agent_runtimes (id, name, type, executable, capabilities, builtin) "
                       "VALUES ('rt-pi-x', 'pi-x', 'pi', '/x/pi', ARRAY['run'], false)")


def test_the_switch_round_trips_and_a_null_restores_the_default(monkeypatch):
    async def run(pool):
        get, update = switch_api.OPERATIONS
        assert await switch_api.run(None, get, {}, None, {}) == {"mode": "allow"}  # no row
        assert await system_settings.get_settings([fallback_policy.KEY], pool=pool) == {}
        assert await switch_api.run(None, update, {"mode": "refuse"}, None, {}) == {"mode": "refuse"}
        assert await system_settings.get_settings([fallback_policy.KEY], pool=pool) == {fallback_policy.KEY: "refuse"}
        assert (await list_uses())["cross_runtime_fallback"] == "refuse"
        assert await switch_api.run(None, update, {"mode": None}, None, {}) == {"mode": "allow"}
        assert await system_settings.get_settings([fallback_policy.KEY], pool=pool) == {}
        with pytest.raises(Exception):
            await switch_api.run(None, update, {"mode": "deny"}, None, {})
    run_with_models(run, monkeypatch)


def test_a_save_notes_a_crossing_chain_only_while_the_switch_is_refuse(tmp_path, monkeypatch):
    async def run(pool):
        await _runtimes(pool)
        async with _api(tmp_path, pool) as call:
            target = (await _create(call, "rt-claude-code", "anthropic-messages", name="Target"))["profile"]
            created = await _create(call, "rt-pi-x", "openai-chat", name="Source",
                                    fallback_profile_id=target["profile_id"])
            assert "fallback_notices" not in created  # no row: allow, nothing to say
            source_id = created["profile"]["profile_id"]
            await system_settings.put_settings({fallback_policy.KEY: "refuse"}, pool=pool)
            status, answer = await call("profiles.update", {"profile_id": source_id, "fields": {"name": "Source 2"}})
            assert status == 200, answer
            (notice,) = answer["result"]["fallback_notices"]
            assert notice["kind"] == "cross_runtime_fallback"
            assert [step["runtime"] for step in notice["chain"]] == ["pi", "claude-code"]
            status, answer = await call("profiles.update", {"profile_id": source_id,
                                                            "fields": {"fallback_profile_id": None}})
            assert status == 200 and "fallback_notices" not in answer["result"]
    run_with_models(run, monkeypatch)


def test_a_chain_on_one_runtime_and_provider_gets_no_notice_under_refuse(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            target = (await _create(call, "rt-claude-code", "anthropic-messages", name="Target"))["profile"]
            await system_settings.put_settings({fallback_policy.KEY: "refuse"}, pool=pool)
            created = await _create(call, "rt-claude-code", "anthropic-messages", name="Source",
                                    fallback_profile_id=target["profile_id"])
            assert "fallback_notices" not in created
            assert await fallback_policy.save_notices(created["profile"]["profile_id"]) == []
    run_with_models(run, monkeypatch)


def test_with_the_switch_at_allow_every_model_visible_view_is_byte_identical_to_before(tmp_path, monkeypatch):
    """The records a fallback or unreadable settings now write (planner and worker alike) reach none of the three
    model-visible readers: the task Manager's brief, its ``task_status`` tool and the Planner's per-worker view."""
    from types import SimpleNamespace

    from looper.agents.ops import task_manager as ops_task_manager
    from looper.agents.task_manager_brief import brief
    from looper.agents.task_workspaces import Reopened, ReopenMode
    from looper.agents.tiers import task_manager as tier
    from looper.db import activity, projects as db_projects, tasks

    async def run(pool):
        project = await db_projects.create_project(name="Example", pool=pool)
        await tasks.create_task(task_id="task-b", requirement="Build", project_id=project["id"],
                                work_dir=str(tmp_path), status="stopped", manager_id="manager", pool=pool)
        category = activity.ActivityCategory.PROGRESS
        for i in range(3):
            await activity.insert_activity(task_id="task-b", worker="w", kind="text", category=category,
                                           summary=f"work {i}", pool=pool)
        task = dict(await tasks.get_task("task-b", pool=pool))
        opened = Reopened(ReopenMode.READ_ONLY, "synthetic/work", "branch_gone")

        async def rendered():
            rows = await tier.brief_activity("task-b", pool=pool)
            return brief(task, recent_activity=list(reversed(rows)), reopened=opened)

        async def status():
            return (await ops_task_manager._status(SimpleNamespace(task_id="task-b")))["activity"]

        async def worker_view():
            return await activity.list_worker_activity("task-b", "w", pool=pool)

        before, before_status, before_worker = await rendered(), await status(), await worker_view()
        event = {"event": fallback_policy.EVENT_KIND, "use": "planner", "reason": "profile_error"}
        for worker, summary in (("planner-task-b", "Agent Profile fallback: A \u2192 B (profile_error)"),
                                ("w", "Agent settings unreadable; starting the built-in default")):
            await activity.insert_activity(task_id="task-b", worker=worker, kind=fallback_policy.EVENT_KIND,
                                           category=category, summary=summary, metadata=event, pool=pool)
        assert await rendered() == before
        assert await status() == before_status
        assert await worker_view() == before_worker
        # the operator still sees them
        assert len([r for r in await activity.list_activity("task-b", pool=pool)
                    if r["kind"] == fallback_policy.EVENT_KIND]) == 2
    run_db(run, monkeypatch, timeout=30)
