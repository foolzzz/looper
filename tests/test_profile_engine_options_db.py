"""An Agent Profile's engine options (DSH plugins) on PostgreSQL: the migration, saving, the role and room refusals in
every layer, the API client and import write guards, export masking and old rows.

Each guard has its mutation recorded in the PR: dropping the check named in the test turns it red."""

from __future__ import annotations

import json

import pytest

from looper.agents import agent_settings, config_transfer as transfer, dsh_plugin_switch, projects, profile_registry
from looper.agents.engine_options import EngineOptions
from looper.agents.ops import client_policy
from looper.agents.profile_registry import RegistryError
from looper.agents.v1_domains import dsh_plugins as plugin_domain
from looper.db import agent_setting_layers, connection, migrations, profile_registry as db
from tests.db_support import DSN, fresh_schema, run_db
from tests.test_config_transfer_db import _installation

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

FINGERPRINT = "b" * 64
DSH_CAPABILITIES = "ARRAY['run','mcp','resident_session','resume','no_tools']"


def entry(**changes):
    return {**{"id": "ro", "name": "@synthetic/ro", "version": "0.0.1", "fingerprint": FINGERPRINT,
               "config": {"limit": 3, "apiToken": "secret-value"}}, **changes}


async def _setup(pool):
    await pool.execute(f"""
        INSERT INTO llm_providers (id, name, vendor_type, auth) VALUES ('prov-test', 'Test account', 'custom', 'api_key');
        INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) VALUES
          ('prov-test', 'anthropic-messages', 'https://messages.example.invalid');
        INSERT INTO agent_runtimes (id, name, type, capabilities, version, builtin)
          VALUES ('rt-dsh', 'dsh', 'dsh', {DSH_CAPABILITIES}, '0.2.2-rc.5', true);
    """)


def run(test, monkeypatch):
    from looper.agents import profile_registry as service

    monkeypatch.setattr(service, "_login_modules", lambda: {})
    run_db(test, monkeypatch, setup=_setup, timeout=60)


async def _model():
    from looper.db.connection import get_pool

    existing = await get_pool().fetchval("SELECT id FROM llm_models WHERE provider_id = 'prov-test' AND name = 'deepseek-flash'")
    if existing:
        return existing
    return (await profile_registry.create_model({"provider_id": "prov-test", "name": "deepseek-flash",
                                                 "protocol": "anthropic-messages"}))["model"]["model_id"]


async def _profile(name="Plugin profile", runtime="rt-dsh", plugins=(), model=None, **fields):
    data = {"name": name, "runtime_id": runtime, "model_id": model or await _model(), **fields}
    if plugins:
        data["engine_options"] = {"dsh_plugins": list(plugins)}
    return (await profile_registry.create_profile(data))["profile"]


async def _refused(call, code):
    with pytest.raises(RegistryError) as caught:
        await call
    assert caught.value.code == code, (caught.value.code, str(caught.value))
    return caught.value


# --- the migration -------------------------------------------------------------------------------------------------


def test_the_migration_takes_the_next_free_order_and_changes_nothing_for_old_rows():
    module = {item.name: item for item in migrations.discover()}["profile_engine_options"]
    assert (module.order, module.pending_order) == (2270, 2270) and not getattr(module, "online", ())
    discovered = migrations.discover()
    assert sum(item.order == 2270 for item in discovered) == 1 and sum(item.pending_order == 2270 for item in discovered) == 1
    assert "engine_options" not in connection.SCHEMA_PATH.read_text(encoding="utf-8")


def test_an_upgraded_database_matches_a_fresh_one_and_old_profiles_read_as_none(monkeypatch):
    import asyncio

    async def check():
        async with fresh_schema() as upgraded, fresh_schema() as fresh:
            previous = tuple(m for m in connection._MIGRATIONS if m.name != "profile_engine_options")
            monkeypatch.setattr(connection, "_MIGRATIONS", previous)
            monkeypatch.setattr(connection, "_PENDING_MIGRATIONS", migrations.pending_migrations(previous))
            monkeypatch.setattr(connection, "_ONLINE_STEPS", migrations.online_steps(previous))
            await connection.ensure_schema(upgraded)
            assert not await upgraded.fetchval(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
                "AND table_name = 'agent_profiles' AND column_name = 'engine_options')")
            before = await upgraded.fetchval("SELECT count(*) FROM agent_profiles")
            discovered = migrations.discover()
            monkeypatch.setattr(connection, "_MIGRATIONS", discovered)
            monkeypatch.setattr(connection, "_PENDING_MIGRATIONS", migrations.pending_migrations(discovered))
            monkeypatch.setattr(connection, "_ONLINE_STEPS", migrations.online_steps(discovered))
            module = next(m for m in discovered if m.name == "profile_engine_options")
            assert await module.pending(upgraded)
            await connection.ensure_schema(upgraded)
            await connection.ensure_schema(fresh)
            shape = "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns " \
                    "WHERE table_schema = current_schema() AND table_name = 'agent_profiles' ORDER BY column_name"
            assert [tuple(r) for r in await upgraded.fetch(shape)] == [tuple(r) for r in await fresh.fetch(shape)]
            assert await upgraded.fetchval("SELECT count(*) FROM agent_profiles") == before
            assert await upgraded.fetchval("SELECT count(*) FROM agent_profiles WHERE engine_options <> '{}'::jsonb") == 0
            assert not await module.pending(upgraded) and await module.apply(upgraded, sql="", state="current") is False
            await upgraded.execute(module.rollback_ddl)
            assert not await module.pending(upgraded)  # the marker stays

    asyncio.run(check())


# --- saving ---------------------------------------------------------------------------------------------------------


def test_a_profile_with_plugins_is_saved_stored_and_shown_without_its_config(monkeypatch):
    async def check(pool):
        model = await _model()
        await _refused(_profile(plugins=[entry()], model=model), "switch_off")  # experimental, off by default
        assert await pool.fetchval("SELECT count(*) FROM agent_profiles WHERE name = 'Plugin profile'") == 0
        assert (await dsh_plugin_switch.update(True)) == {"enabled": True}
        profile = await _profile(plugins=[entry()], model=model)
        shown = profile["engine_options"]["dsh_plugins"]
        assert shown == [{"id": "ro", "name": "@synthetic/ro", "version": "0.0.1", "fingerprint": FINGERPRINT[:12],
                          "config_sha256": shown[0]["config_sha256"]}]
        assert "secret-value" not in json.dumps(profile)
        stored = json.loads(await pool.fetchval("SELECT engine_options FROM agent_profiles WHERE id = $1",
                                                profile["profile_id"]))
        assert stored["dsh_plugins"][0]["config"]["apiToken"] == "secret-value"  # the launch needs the real value
        # the list shows the same
        listed = next(p for p in (await profile_registry.registry_view())["profiles"]
                      if p["profile_id"] == profile["profile_id"])
        assert listed["engine_options"] == profile["engine_options"]

    run(check, monkeypatch)


def test_another_runtime_and_a_malformed_entry_are_typed_refusals_at_save(monkeypatch):
    async def check(pool):
        await dsh_plugin_switch.update(True)
        model = await _model()
        await _refused(_profile(runtime="rt-claude-code", plugins=[entry()], model=model), "unsupported_runtime")
        await _refused(_profile(plugins=[entry(fingerprint="short")], model=model), "invalid")
        await _refused(_profile(plugins=[entry(id="looper-dsh-guard")], model=model), "reserved")
        assert await pool.fetchval("SELECT count(*) FROM agent_profiles WHERE NOT builtin") == 0
        plain = await _profile("Plain", model=model)
        # moving a profile with plugins to another runtime is refused too
        with_plugins = await _profile("With", plugins=[entry()], model=model)
        await _refused(profile_registry.update_profile(with_plugins["profile_id"], {"runtime_id": "rt-claude-code"}),
                       "unsupported_runtime")
        await _refused(profile_registry.update_profile(plain["profile_id"], {
            "runtime_id": "rt-claude-code", "engine_options": {"dsh_plugins": [entry()]}}), "unsupported_runtime")

    run(check, monkeypatch)


def test_old_rows_read_as_no_plugins_and_stay_editable_with_the_switch_off(monkeypatch):
    async def check(pool):
        model = await _model()
        plain = await _profile("Plain", model=model)
        await pool.execute("UPDATE agent_profiles SET engine_options = DEFAULT")  # a row from before the field
        row = await db.get_profile(plain["profile_id"])
        assert AgentProfileOptions(row) == EngineOptions() and plain["engine_options"] == {"dsh_plugins": []}
        again = (await profile_registry.update_profile(plain["profile_id"], {"custom_prompt": "x"}))["profile"]
        assert again["engine_options"] == {"dsh_plugins": []}
        assert await pool.fetchval("SELECT engine_options FROM agent_profiles WHERE id = $1",
                                   plain["profile_id"]) == "{}"
        # a damaged value reads as unreadable (never an error) and refuses every role until saved again
        await pool.execute("UPDATE agent_profiles SET engine_options = '{\"dsh_plugins\": [1]}'::jsonb WHERE id = $1",
                           plain["profile_id"])
        view = (await profile_registry.registry_view())["profiles"]
        shown = next(p for p in view if p["profile_id"] == plain["profile_id"])["engine_options"]
        assert shown["dsh_plugins"] == [] and "cannot be read" in shown["unreadable"]
        await _refused(profile_registry.check_selection(plain["profile_id"], ["worker"]), "unreadable")
        fixed = await profile_registry.update_profile(plain["profile_id"], {"engine_options": {}})
        assert fixed["profile"]["engine_options"] == {"dsh_plugins": []}
        await profile_registry.check_selection(plain["profile_id"], ["worker"])

    run(check, monkeypatch)


def AgentProfileOptions(row):
    return profile_registry.AgentProfile.from_row(row).engine_options


def test_plugins_can_be_removed_while_the_switch_is_off_but_not_added(monkeypatch):
    async def check(pool):
        await dsh_plugin_switch.update(True)
        model = await _model()
        made = await _profile(plugins=[entry()], model=model)
        await dsh_plugin_switch.update(False)
        await _refused(profile_registry.update_profile(made["profile_id"], {
            "engine_options": {"dsh_plugins": [entry(id="two", name="@synthetic/two")]}}), "switch_off")
        edited = await profile_registry.update_profile(made["profile_id"], {"custom_prompt": "still saves"})
        assert edited["profile"]["engine_options"]["dsh_plugins"][0]["name"] == "@synthetic/ro"
        cleared = await profile_registry.update_profile(made["profile_id"], {"engine_options": {}})
        assert cleared["profile"]["engine_options"] == {"dsh_plugins": []}

    run(check, monkeypatch)


def test_the_referencing_query_names_the_profiles_and_blocks_unregister(monkeypatch):
    async def check(pool):
        await dsh_plugin_switch.update(True)
        model = await _model()
        await _profile("B profile", plugins=[entry()], model=model)
        await _profile("A profile", plugins=[entry()], model=model)
        await _profile("Other", model=model)
        assert await plugin_domain.profile_references("@synthetic/ro") == ["A profile", "B profile"]
        assert await plugin_domain.profile_references("@synthetic/none") == []

    run(check, monkeypatch)


# --- roles: both directions, every layer -----------------------------------------------------------------------------

ROLE_PATHS = ("system", "role", "project", "role_project")


async def _bind(path, role, profile_id, project_id):
    if path == "system":
        return await agent_settings.update_system({"profile_id": profile_id})
    if path == "role":
        return await agent_settings.update_role(role, {"profile_id": profile_id})
    if path == "project":
        return await agent_settings.update_project(project_id, {"profile_id": profile_id})
    return await agent_settings.update_project(project_id, {"profile_id": profile_id}, role)


@pytest.mark.parametrize("path,role", [("system", None), *(("role", r) for r in ("planner", "reviewer", "manager")),
                                       ("project", None), *(("role_project", r) for r in ("planner", "reviewer"))])
def test_binding_a_profile_with_plugins_to_any_role_but_the_worker_is_refused(monkeypatch, path, role):
    """Mutation: dropping ``engine_options.check_role`` from ``check_roles`` lets every one of these save."""
    async def check(pool):
        await dsh_plugin_switch.update(True)
        await pool.execute("INSERT INTO projects (id, name) VALUES ('project-one', 'One')")
        pid = (await _profile(plugins=[entry()]))["profile_id"]
        with pytest.raises(agent_settings.SettingsError) as caught:
            await _bind(path, role, pid, "project-one")
        assert "only a Worker" in str(caught.value)
        assert not await agent_setting_layers.selected_roles(pid)

    run(check, monkeypatch)


@pytest.mark.parametrize("path,role", [("role", "worker"), ("role_project", "worker")])
def test_the_worker_may_be_bound(monkeypatch, path, role):
    async def check(pool):
        await dsh_plugin_switch.update(True)
        # A project's agent room is on unless it turned it off, and a plugin Worker runs only where it is off.
        await pool.execute("INSERT INTO projects (id, name, agent_room) VALUES ('project-one', 'One', 'off')")
        pid = (await _profile(plugins=[entry()]))["profile_id"]
        await _bind(path, role, pid, "project-one")
        assert await agent_setting_layers.selected_roles(pid)

    run(check, monkeypatch)


@pytest.mark.parametrize("path,role", [("system", None), ("role", "planner"), ("role", "reviewer"), ("role", "manager"),
                                       ("project", None), ("role_project", "planner")])
def test_adding_plugins_to_a_profile_already_bound_to_such_a_role_is_refused(monkeypatch, path, role):
    """Mutation: dropping the ``check_roles`` call of ``update_profile`` lets the plugins in."""
    async def check(pool):
        await dsh_plugin_switch.update(True)
        await pool.execute("INSERT INTO projects (id, name) VALUES ('project-one', 'One')")
        pid = (await _profile("Bound"))["profile_id"]
        if path == "system":
            # A shared default has to run the processor too unless the processor has a profile of its own.
            await agent_setting_layers.put_layer(
                "role", "processor", None, {"profile_id": "agent-claude-code-sonnet-5-5"})
        await _bind(path, role, pid, "project-one")
        error = await _refused(profile_registry.update_profile(pid, {"engine_options": {"dsh_plugins": [entry()]}}),
                               "role")
        assert "only a Worker" in str(error)
        assert json.loads(await pool.fetchval("SELECT engine_options FROM agent_profiles WHERE id = $1", pid)) == {}

    run(check, monkeypatch)


def test_a_task_a_schedule_a_session_and_a_task_role_choice_are_checked_the_same_way(monkeypatch):
    from looper.agents.projects import RequestError

    async def check(pool):
        await dsh_plugin_switch.update(True)
        pid = (await _profile(plugins=[entry()]))["profile_id"]
        for role in ("planner", "reviewer"):
            with pytest.raises(RequestError):
                await projects.profile_choices({role: pid}, clearing=False)
            with pytest.raises(RequestError):
                await projects._profile_overrides({role: pid})
        assert await projects.profile_choices({"worker": pid}, clearing=False) == {"worker": pid}
        await _refused(profile_registry.check_selection(pid, ["manager"]), "role")  # a Manager's session choice
        await _refused(profile_registry.check_selection(pid, ["task_manager"]), "role")
        await _refused(profile_registry.check_selection(pid, ["planner", "worker"]), "role")
        await profile_registry.check_selection(pid, ["worker"])

    run(check, monkeypatch)


def test_a_task_with_the_agent_room_on_cannot_choose_a_worker_profile_with_plugins(monkeypatch):
    """Mutation: dropping ``_refuse_plugin_room`` from the task's creation lets the room-on task through."""
    from looper.agents.projects import RequestError
    from looper.db import projects as db_projects

    async def check(pool):
        await dsh_plugin_switch.update(True)
        pid = (await _profile(plugins=[entry()]))["profile_id"]
        plain = (await _profile("Plain"))["profile_id"]
        await pool.execute("INSERT INTO projects (id, name) VALUES ('room-on', 'On'), ('room-off', 'Off')")
        await pool.execute("UPDATE projects SET agent_room = 'off' WHERE id = 'room-off'")
        on, off = await db_projects.get_project("room-on"), await db_projects.get_project("room-off")
        with pytest.raises(RequestError) as caught:
            await projects._refuse_plugin_room({"worker": pid}, project=on, pool=pool)
        assert "agent room" in str(caught.value)
        with pytest.raises(RequestError):
            await projects._refuse_plugin_room({"worker": pid}, project=None, pool=pool)  # a new project: room on
        await projects._refuse_plugin_room({"worker": pid}, project=off, pool=pool)
        await projects._refuse_plugin_room({"worker": plain}, project=on, pool=pool)
        await projects._refuse_plugin_room({"reviewer": pid}, project=on, pool=pool)  # refused elsewhere, by role

    run(check, monkeypatch)


# --- who may write the field -----------------------------------------------------------------------------------------


def test_an_api_client_cannot_write_engine_options_but_the_operator_can(tmp_path, monkeypatch):
    from tests.test_api_v1_profiles_db import _api

    async def check(pool):
        await dsh_plugin_switch.update(True)
        model = await _model()
        stored = await _profile(plugins=[entry()], model=model)
        pid = stored["profile_id"]
        async with _api(tmp_path, pool) as call:
            before = await pool.fetchval("SELECT engine_options FROM agent_profiles WHERE id = $1", pid)
            for body in (
                {"profile_id": pid, "fields": {"engine_options": {"dsh_plugins": [entry(id="two", name="@s/two")]}}},
                {"profile_id": pid, "fields": {"engine_options": {}}},
            ):
                status, answer = await call("profiles.update", body, client=True)
                assert status == 403 and "operator" in json.dumps(answer), answer
            status, answer = await call("profiles.create", {
                "name": "Client made", "runtime_id": "rt-dsh", "model_id": model,
                "engine_options": {"dsh_plugins": [entry()]}}, client=True)
            assert status == 403, answer
            assert await pool.fetchval("SELECT engine_options FROM agent_profiles WHERE id = $1", pid) == before
            assert await pool.fetchval("SELECT count(*) FROM agent_profiles WHERE name = 'Client made'") == 0
            # a read-modify-write body that sends the stored value back unchanged is refused too: a profile change
            # waits for the operator, whatever it carries
            status, answer = await call("profiles.update", {"profile_id": pid, "fields": {
                "engine_options": json.loads(before), "web_search": False}}, client=True)
            assert (status, answer["error"]["code"], answer["error"]["message"]) == (
                403, "forbidden", client_policy.MESSAGE), answer
            assert await pool.fetchval("SELECT engine_options FROM agent_profiles WHERE id = $1", pid) == before
            # the operator writes as today
            status, answer = await call("profiles.update", {"profile_id": pid, "fields": {
                "engine_options": {"dsh_plugins": [entry(id="two", name="@synthetic/two")]}}})
            assert status == 200, answer
            assert answer["result"]["profile"]["engine_options"]["dsh_plugins"][0]["name"] == "@synthetic/two"
            status, answer = await call("profiles.create", {
                "name": "Operator made", "runtime_id": "rt-dsh", "model_id": model,
                "engine_options": {"dsh_plugins": [entry()]}})
            assert status == 200, answer
            # read-only display: the prompt preview of the Worker shows the names, never the configuration; another
            # role is refused with the typed reason
            status, answer = await call("profiles.prompt_preview", {"profile_id": pid, "role": "worker"})
            assert status == 200, answer
            shown = answer["result"]["engine_options"]["dsh_plugins"]
            assert [item["name"] for item in shown] == ["@synthetic/two"] and "secret-value" not in json.dumps(answer)
            status, answer = await call("profiles.prompt_preview", {"profile_id": pid, "role": "planner"})
            assert status != 200 and "only a Worker" in json.dumps(answer), answer

    run(check, monkeypatch)


def test_the_manager_profile_tool_carries_no_engine_options():
    from looper.agents.ops.service import MANAGER_TOOLS

    tool = next(tool for tool in MANAGER_TOOLS if tool.name == "looper_agent_profiles")
    assert "engine_options" not in json.dumps(tool.schema)


# --- export and import -----------------------------------------------------------------------------------------------


async def _exported(url, tmp_path, name="config.json"):
    path = tmp_path / name
    await transfer.export_to_file(url, path, include_projects=False, include_secrets=False)
    return path


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_export_masks_the_config_and_carries_the_field_only_for_profiles_that_have_it(tmp_path):
    async with _installation() as (pool, url):
        await _setup(pool)
        from looper.db import connection as conn_module

        conn_module._pool = pool
        try:
            await dsh_plugin_switch.update(True)
            await _profile(plugins=[entry()])
            await _profile("Plain")
            path = await _exported(url, tmp_path)
        finally:
            conn_module._pool = None
        text = path.read_text()
        data = json.loads(text)
        assert "secret-value" not in text
        by_name = {p["name"]: p for p in data["profiles"]}
        [exported] = by_name["Plugin profile"]["engine_options"]["dsh_plugins"]
        assert exported["config"]["apiToken"] == "***" and exported["config"]["limit"] == 3
        assert len(exported["config_sha256"]) == 64
        assert "engine_options" not in by_name["Plain"]  # a profile without plugins exports as it always did


@pytest.mark.anyio
async def test_import_restores_a_masked_config_from_the_stored_one_and_refuses_one_it_cannot(tmp_path):
    async with _installation() as (pool, url):
        await _setup(pool)
        from looper.db import connection as conn_module

        conn_module._pool = pool
        try:
            await dsh_plugin_switch.update(True)
            made = await _profile(plugins=[entry()])
            data = transfer.read_file(await _exported(url, tmp_path))
        finally:
            conn_module._pool = None
        async with pool.acquire() as conn:
            same = await transfer.run_import(conn, data, apply=True)
            assert not [c for c in same.changes if c.action == transfer.Action.SKIPPED], same.changes
            stored = json.loads(await conn.fetchval("SELECT engine_options FROM agent_profiles WHERE id = $1",
                                                    made["profile_id"]))
            assert stored["dsh_plugins"][0]["config"]["apiToken"] == "secret-value"  # kept, not overwritten with ***
            # the same file into an installation that does not have the profile: the masked config is refused
            await conn.execute("DELETE FROM agent_profiles WHERE id = $1", made["profile_id"])
            lost = await transfer.run_import(conn, data, apply=True)
            skipped = [c for c in lost.changes if c.section == "profiles" and c.action == transfer.Action.SKIPPED]
            assert skipped and "masked" in skipped[0].reason
            assert await conn.fetchval("SELECT count(*) FROM agent_profiles WHERE name = 'Plugin profile'") == 0


@pytest.mark.anyio
async def test_import_checks_runtime_switch_role_and_client(tmp_path, monkeypatch):
    """Mutations: no ``check_engine_options`` in the import (a Claude profile with plugins is written); no
    ``imported_profile`` (a client's import changes the plugins)."""
    async with _installation() as (pool, url):
        await _setup(pool)
        from looper.db import connection as conn_module

        monkeypatch.setattr(conn_module, "_pool", pool)
        await dsh_plugin_switch.update(True)
        await _profile(plugins=[entry()])
        base = transfer.read_file(await _exported(url, tmp_path))
        await dsh_plugin_switch.update(False)
        profile = next(p for p in base["profiles"] if p["name"] == "Plugin profile")
        async with pool.acquire() as conn:
            async def reasons(data, **kwargs):
                plan = await transfer.run_import(conn, data, apply=False, **kwargs)
                return [c.reason for c in plan.changes if c.section in ("profiles", "settings.layers")
                        and c.action == transfer.Action.SKIPPED]

            new = json.loads(json.dumps(base))
            new_profile = next(p for p in new["profiles"] if p["name"] == "Plugin profile")
            new_profile["name"] = "Imported plugin profile"
            new_profile["engine_options"]["dsh_plugins"][0]["config"] = {"limit": 5}
            new_profile["engine_options"]["dsh_plugins"][0]["config_sha256"] = transfer.dsh_plugins.config_fingerprint(
                {"limit": 5})
            assert any("experimental and off" in r for r in await reasons(new))  # the switch is off
            await dsh_plugin_switch.update(True)
            assert not await reasons(new)
            other_runtime = json.loads(json.dumps(new))
            next(p for p in other_runtime["profiles"] if p["name"] == "Imported plugin profile")["runtime"] = "claude-code"
            assert any("only by the DSH runtime" in r for r in await reasons(other_runtime))
            bound = json.loads(json.dumps(new))
            bound["settings"] = {"layers": [{"scope": "role", "role": "planner", "profile": "Imported plugin profile"}]}
            assert any("only a Worker" in r for r in await reasons(bound))
            # an API client's import may not add plugins or change them; the operator's may
            assert any("operator" in str(exc) for exc in [await _client_refusal(conn, new)])
            await transfer.run_import(conn, new, apply=True)
            assert await conn.fetchval("SELECT count(*) FROM agent_profiles WHERE name = 'Imported plugin profile'") == 1


async def _client_refusal(conn, data):
    from looper.agents.ops import OpError

    with pytest.raises(OpError) as caught:
        await transfer.run_import(conn, data, apply=False, client=True)
    return caught.value
