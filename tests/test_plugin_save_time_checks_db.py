"""Refusals at save for an Agent Profile that loads DSH plugins, and what the Manager sees of such a profile.

The launch repeats these checks (tests/test_worker_plugin_launch_check.py); saving refuses early where the scope is
known. Each test names the mutation that turns it red. Not checkable at save, and left to the launch check: the
system-wide and role-wide layers (the scopes are every project, and a project's agent room is on unless it turned
it off), and a task role's profile chosen later."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from looper.agents import agent_settings, config_transfer as transfer, dsh_plugin_switch, profile_registry, projects
from looper.agents.ops import config as ops_config
from looper.agents.ops.planner import PlannerOps
from looper.db import agent_setting_layers, projects as db_projects, tasks
from tests.db_support import DSN
from tests.test_config_transfer_db import _installation
from tests.test_profile_engine_options_db import _exported, _profile, _refused, _setup, entry, run

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@pytest.fixture
def anyio_backend():
    return "asyncio"


# --- what the Manager sees ---------------------------------------------------------------------------------------------


def _main_profile_listed(view, profiles):
    """``ops/config.py::_profile_listed`` as origin/main renders it, copied verbatim: a profile without plugins must
    list exactly like this."""
    from looper.agents.runtimes import TOOL_ROLES
    from looper.agents.ops.config import _tool_roles

    used_by = view["used_by"]
    used = profile_registry.usage_text({**used_by, "layers": [
        layer for layer in used_by["layers"] if layer["role"] is None or layer["role"] in TOOL_ROLES]})
    fallback_id = view.get("fallback_profile_id")
    return {"profile_id": view["profile_id"], "name": view["name"], "runtime": view["runtime_name"],
            "provider": view["provider"], "model_id": view["model_id"], "model": view["model"],
            "effort": view["effort"], "model_path": view["model_path"],
            "agent_teams": view["agent_teams"], "web_search": view.get("web_search", True),
            "custom_prompt": view.get("custom_prompt", ""),
            "fallback_profile_id": fallback_id,
            "fallback_profile_name": next((p["name"] for p in profiles if p["profile_id"] == fallback_id), None),
            "roles": _tool_roles(view["roles"]), "builtin": view["builtin"],
            "used_by": used or None}


def test_the_managers_profile_listing_is_unchanged_for_a_profile_without_plugins(monkeypatch):
    """Mutation: always add ``engine_options`` in ``_profile_listed`` and the byte comparison turns red."""
    async def check(pool):
        await dsh_plugin_switch.update(True)
        await _profile("Plain")
        await _profile("With plugins", plugins=[entry()])
        broken = await _profile("Broken")
        await pool.execute("UPDATE agent_profiles SET engine_options = '{\"dsh_plugins\": \"damaged by hand\"}'::jsonb "
                           "WHERE id = $1", broken["profile_id"])
        registry = await profile_registry.registry_view()
        listed = {p["name"]: ops_config._profile_listed(p, registry["profiles"]) for p in registry["profiles"]}
        for name, view in ((p["name"], p) for p in registry["profiles"]):
            if name in ("With plugins", "Broken"):
                continue
            main = _main_profile_listed(view, registry["profiles"])
            assert json.dumps(listed[name]) == json.dumps(main), name
            assert "engine_options" not in listed[name]
        shown = listed["With plugins"]["engine_options"]
        assert [p["name"] for p in shown["dsh_plugins"]] == ["@synthetic/ro"] and "unreadable" not in shown
        assert "secret-value" not in json.dumps(listed["With plugins"])
        marked = listed["Broken"]["engine_options"]
        assert marked == {"dsh_plugins": [], "unreadable": ops_config.UNREADABLE_MARKER}
        assert "damaged by hand" not in json.dumps(listed["Broken"])

    run(check, monkeypatch)


# --- save-time gaps ----------------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_an_import_adding_plugins_to_a_profile_bound_to_another_role_is_refused(tmp_path, monkeypatch):
    """Mutation: drop the ``check_roles`` call in the importer's ``profile`` and the plugins are written."""
    async with _installation() as (pool, url):
        await _setup(pool)
        from looper.db import connection as conn_module

        monkeypatch.setattr(conn_module, "_pool", pool)
        await dsh_plugin_switch.update(True)
        plugin = await _profile(plugins=[entry()])
        bound = await _profile("Bound")
        await agent_settings.update_role("planner", {"profile_id": bound["profile_id"]})
        base = transfer.read_file(await _exported(url, tmp_path))
        new = json.loads(json.dumps(base))
        source = next(p for p in new["profiles"] if p["name"] == plugin["name"])
        target = next(p for p in new["profiles"] if p["name"] == "Bound")
        target["engine_options"] = {"dsh_plugins": [{**source["engine_options"]["dsh_plugins"][0],
                                                     "config": {"limit": 1}}]}
        target["engine_options"]["dsh_plugins"][0].pop("config_sha256")
        async with pool.acquire() as conn:
            plan = await transfer.run_import(conn, new, apply=True)
            skipped = [c.reason for c in plan.changes if c.section == "profiles" and c.action == transfer.Action.SKIPPED]
            assert any("only a Worker" in reason for reason in skipped), skipped
            assert await conn.fetchval("SELECT engine_options FROM agent_profiles WHERE name = 'Bound'") in ("{}", {})


@pytest.mark.anyio
async def test_an_import_refuses_a_masked_config_even_when_its_hash_matches(tmp_path, monkeypatch):
    """The hash covers the masked config, so a file's masked config matches its own hash; importing it would store
    the mask as the secret. Mutation: drop ``_carries_mask`` from the importer and the profile is written."""
    async with _installation() as (pool, url):
        await _setup(pool)
        from looper.db import connection as conn_module

        monkeypatch.setattr(conn_module, "_pool", pool)
        await dsh_plugin_switch.update(True)
        await _profile(plugins=[entry()])
        base = transfer.read_file(await _exported(url, tmp_path))
        new = json.loads(json.dumps(base))
        copy = next(p for p in new["profiles"] if p["name"] == "Plugin profile")
        copy["name"] = "Copied profile"
        assert copy["engine_options"]["dsh_plugins"][0]["config"]["apiToken"] == "***"
        async with pool.acquire() as conn:
            plan = await transfer.run_import(conn, new, apply=True)
            skipped = [c.reason for c in plan.changes if c.section == "profiles" and c.action == transfer.Action.SKIPPED]
            assert any("masked" in reason for reason in skipped), skipped
            assert not await conn.fetchval("SELECT count(*) FROM agent_profiles WHERE name = 'Copied profile'")


@pytest.mark.parametrize("table", ["task_roles", "project_role_templates"])
def test_a_task_role_or_a_role_template_selecting_a_profile_counts_as_a_selection(monkeypatch, table):
    """Mutation: drop ``role_definition_agents`` from ``_selected_roles``. A review role is not a Worker's."""
    async def check(pool):
        await dsh_plugin_switch.update(True)
        await pool.execute("INSERT INTO projects (id, name) VALUES ('project-one', 'One')")
        await pool.execute("INSERT INTO tasks (id, requirement, project_id) VALUES ('task-one', 'Do it', 'project-one')")
        pid = (await _profile("Selected"))["profile_id"]
        plain = (await _profile("Plain selected"))["profile_id"]
        for profile_id in (pid, plain):
            # The full profile id keeps each role/template key unique. The old key used
            # profile_id[:8], which keeps only two random hex chars after the shared "agent-"
            # prefix, so the two profiles collided with probability 1/256 and violated the
            # table's primary key.
            if table == "task_roles":
                await pool.execute("INSERT INTO task_roles (task_id, role_key, version, kind, profile_id, role_prompt) "
                                   "VALUES ('task-one', $1, 1, 'review', $2, 'Review it')", "r-" + profile_id, profile_id)
            else:
                await pool.execute("INSERT INTO project_role_templates (project_id, template_key, kind, profile_id, "
                                   "role_prompt) VALUES ('project-one', $1, 'review', $2, 'Review it')",
                                   "t-" + profile_id, profile_id)
        assert await profile_registry._selected_roles(pid) == []  # an ordinary profile: as before
        assert await profile_registry._selected_roles(pid, role_definitions=True) == ["reviewer"]
        error = await _refused(profile_registry.update_profile(pid, {"engine_options": {"dsh_plugins": [entry()]}}),
                               "role")
        assert "only a Worker" in str(error)
        # An ordinary profile's checks are as before: nothing of this applies to it.
        await profile_registry.update_profile(plain, {"effort": None})

    run(check, monkeypatch)


def test_a_work_role_selecting_a_plugin_profile_is_allowed(monkeypatch):
    async def check(pool):
        await dsh_plugin_switch.update(True)
        await pool.execute("INSERT INTO projects (id, name) VALUES ('project-one', 'One')")
        await pool.execute("INSERT INTO tasks (id, requirement, project_id) VALUES ('task-one', 'Do it', 'project-one')")
        pid = (await _profile("Selected"))["profile_id"]
        await pool.execute("INSERT INTO task_roles (task_id, role_key, version, kind, profile_id, role_prompt) "
                           "VALUES ('task-one', 'builder', 1, 'work', $1, 'Build it')", pid)
        await profile_registry.update_profile(pid, {"engine_options": {"dsh_plugins": [entry()]}})

    run(check, monkeypatch)


def test_a_project_layer_cannot_bind_a_plugin_worker_while_the_room_is_on(monkeypatch):
    """Mutation: drop the ``check_plugin_room`` call from ``agent_settings.update_project``."""
    async def check(pool):
        await dsh_plugin_switch.update(True)
        await pool.execute("INSERT INTO projects (id, name) VALUES ('room-on', 'On'), ('room-off', 'Off')")
        await pool.execute("UPDATE projects SET agent_room = 'off' WHERE id = 'room-off'")
        pid = (await _profile(plugins=[entry()]))["profile_id"]
        with pytest.raises(agent_settings.SettingsError) as caught:
            await agent_settings.update_project("room-on", {"profile_id": pid}, "worker")
        assert "agent room" in str(caught.value)
        assert not await agent_setting_layers.selected_roles(pid)
        await agent_settings.update_project("room-off", {"profile_id": pid}, "worker")
        assert await agent_setting_layers.selected_roles(pid)

    run(check, monkeypatch)


def test_the_room_cannot_be_turned_on_where_the_worker_is_a_plugin_profile(monkeypatch):
    """Mutation: drop ``_refuse_room_for_plugin_worker`` from ``projects.update_project``."""
    async def check(pool):
        await dsh_plugin_switch.update(True)
        await pool.execute("INSERT INTO projects (id, name) VALUES ('project-one', 'One'), ('project-two', 'Two')")
        await pool.execute("UPDATE projects SET agent_room = 'off'")
        pid = (await _profile(plugins=[entry()]))["profile_id"]
        # The Worker of project one comes from its own layer, that of project two from the role-wide layer.
        await agent_settings.update_project("project-one", {"profile_id": pid}, "worker")
        await agent_settings.update_role("worker", {"profile_id": pid})
        for project in ("project-one", "project-two"):
            with pytest.raises(projects.RequestError) as caught:
                await projects.update_project(project, {"agent_room": "on"})
            assert "agent room" in str(caught.value)
            assert (await db_projects.get_project(project))["agent_room"] == "off"
        await projects.update_project("project-one", {"description": "still editable"})
        await agent_settings.update_role("worker", {"profile_id": None})
        await agent_settings.update_project("project-one", {"profile_id": None}, "worker")
        await projects.update_project("project-one", {"agent_room": "on"})
        await projects.update_project("project-two", {"agent_room": "on"})

    run(check, monkeypatch)


def test_the_planners_choice_of_a_plugin_worker_is_refused_while_the_room_is_on(monkeypatch):
    """Mutation: drop the ``check_plugin_room`` call from ``ops/planner.py::_profile_set``."""
    async def check(pool):
        await dsh_plugin_switch.update(True)
        pid = (await _profile(plugins=[entry()]))["profile_id"]
        project = await db_projects.create_project(name="planner choice")
        await tasks.create_task(task_id="task-a", requirement="Do the step", project_id=project["id"], status="running")
        await pool.execute("INSERT INTO task_steps (id, task_id, step_index, step_key, instruction, status, kind) "
                           "VALUES ('step-a', 'task-a', 0, 'a', 'Do it', 'pending', 'work')")
        ops = PlannerOps(SimpleNamespace(), url="http://127.0.0.1:9", dashboard_url="http://looper.test")
        token = ops.issue("task-a")
        ops.begin_turn(token)
        arguments = {"role": "worker", "profile_id": pid, "step": "a"}
        answer = await ops.call(f"Bearer {token}", "looper_task_profile_set", arguments)
        assert answer["status"] == "error" and "agent room" in answer["error"]["message"], answer
        assert answer["error"]["code"] == "invalid"
        assert await agent_setting_layers.planner_profiles("task-a") == []
        await pool.execute("UPDATE projects SET agent_room = 'off' WHERE id = $1", project["id"])
        answer = await ops.call(f"Bearer {token}", "looper_task_profile_set", arguments)
        assert answer["status"] == "ok", answer

    run(check, monkeypatch)
