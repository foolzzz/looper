"""The escalation ladder's operator-only project settings and its additive migration, on disposable PostgreSQL.

Default off: a project that sets nothing reads and exports exactly as before; the three ladder
columns and ``step_attempts.ladder_level`` are nullable, so existing rows survive the migration.
"""

from __future__ import annotations

import asyncpg
import pytest

from looper.agents import api_v1, config_transfer
from looper.agents.action_levels import ActionLevel
from looper.agents.project_execution import ProjectExecution
from looper.agents.projects import project_view
from looper.agents.v1_domains.ladder_settings import OPERATIONS
from looper.agents.ops.client_policy import MESSAGE as CLIENT_REFUSAL
from looper.db import migrations, projects, tasks
from looper.db.migrations import ladder as migration
from looper.db.projects import EXECUTION_COLUMNS
from tests.db_support import DSN, run_db, v1_api

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def test_operations_are_operator_only_high_risk_and_default_off(tmp_path, monkeypatch):
    async def run(pool):
        for operation in OPERATIONS:
            assert operation.operator_only and operation.tool is None
            assert operation.level is ActionLevel.INSIDE and operation.level_of is None
            assert operation.description.startswith(operation.summary)
            assert len(operation.summary) <= 120
        update = next(op for op in OPERATIONS if op.operation_id == "ladder_settings.update")
        assert update.risk == "high" and update.confirms
        project = await projects.create_project(name="Ladder", pool=pool)
        async with v1_api(tmp_path, pool) as call:
            for action in ("get", "update"):
                body = {"project_id": project["id"]}
                if action == "update":
                    body["ladder"] = "on"
                status, answer = await call(f"ladder_settings.{action}", body, client=True)
                assert status == 403 and answer["error"]["code"] == "forbidden", answer
            status, answer = await call("ladder_settings.get", {"project_id": project["id"]})
            assert status == 200 and answer["result"] == {
                "ladder": "off", "ladder_strong_profile": None, "ladder_repeat": None}, answer
            assert (await projects.get_project(project["id"], pool=pool))["ladder"] is None

    run_db(run, monkeypatch)


def test_settings_roundtrip_clear_and_validate(tmp_path, monkeypatch):
    async def run(pool):
        project = await projects.create_project(name="Roundtrip", pool=pool)
        profile = await pool.fetchval("SELECT name FROM agent_profiles WHERE id = 'agent-claude-code-opus'")
        async with v1_api(tmp_path, pool) as call:
            status, answer = await call("ladder_settings.update", {
                "project_id": project["id"], "ladder": "on", "ladder_strong_profile": profile,
                "ladder_repeat": 3})
            assert status == 200, answer
            assert answer["result"] == {"ladder": "on", "ladder_strong_profile": profile,
                                        "ladder_repeat": 3}
            stored = await projects.get_project(project["id"], pool=pool)
            assert (stored["ladder"], stored["ladder_strong_profile"], stored["ladder_repeat"]) == (
                "on", profile, 3)
            execution = ProjectExecution.from_row(stored)
            assert execution.ladder_on and execution.ladder_repeat_count == 3
            assert execution.ladder_strong_profile_name == profile
            # Each field clears independently back to its inheriting default.
            status, answer = await call("ladder_settings.update", {
                "project_id": project["id"], "ladder_repeat": None, "ladder_strong_profile": None})
            assert status == 200 and answer["result"]["ladder_repeat"] is None
            assert answer["result"]["ladder_strong_profile"] is None
            stored = await projects.get_project(project["id"], pool=pool)
            assert stored["ladder_repeat"] is None and stored["ladder_strong_profile"] is None
            assert ProjectExecution.from_row(stored).ladder_repeat_count == 2
            for bad in ({"ladder": "yes"}, {"ladder_repeat": 1}, {"ladder_repeat": 4},
                        {"ladder_repeat": "2"}, {"ladder_strong_profile": ""}):
                status, answer = await call("ladder_settings.update", {"project_id": project["id"], **bad})
                assert status == 400, (bad, answer)
            status, answer = await call("ladder_settings.update", {"project_id": project["id"]})
            assert status == 400, answer
            # A strong profile must name an existing Agent Profile; nothing is written on refusal.
            status, answer = await call("ladder_settings.update", {
                "project_id": project["id"], "ladder_strong_profile": "no-such-profile"})
            assert status == 400, answer
            assert (await projects.get_project(project["id"], pool=pool))["ladder_strong_profile"] is None
            # The description promises null restores each default, so the switch accepts null too.
            status, answer = await call("ladder_settings.update", {"project_id": project["id"], "ladder": "on"})
            assert status == 200 and answer["result"]["ladder"] == "on", answer
            status, answer = await call("ladder_settings.update", {"project_id": project["id"], "ladder": None})
            assert status == 200 and answer["result"]["ladder"] == "off", answer
            for action in ("get", "update"):
                status, answer = await call(f"ladder_settings.{action}",
                                            {"project_id": "missing", **({"ladder": "on"} if action == "update" else {})})
                assert status == 404, answer

    run_db(run, monkeypatch)


def test_the_switch_cannot_be_smuggled_through_the_agent_writable_project_patch(tmp_path, monkeypatch):
    async def run(pool):
        project = await projects.create_project(name="Guarded", pool=pool)
        async with v1_api(tmp_path, pool) as call:
            status, answer = await call("project_admin.update", {
                "project_id": project["id"], "fields": {"ladder": "on"}}, client=True)
            # The client policy refuses operator-only project changes with 403 before schema
            # validation; the ladder fields stay out of the agent-writable patch below.
            assert status == 403 and answer["error"]["code"] == "forbidden", answer
            assert answer["error"]["message"] == CLIENT_REFUSAL
        patch = api_v1.document()["components"]["schemas"]["ProjectPatch"]
        for field in ("ladder", "ladder_strong_profile", "ladder_repeat"):
            assert field not in patch["properties"]
        assert not any(field in EXECUTION_COLUMNS
                       for field in ("ladder", "ladder_strong_profile", "ladder_repeat"))
        assert (await projects.get_project(project["id"], pool=pool))["ladder"] is None

    run_db(run, monkeypatch)


def test_project_view_and_export_stay_byte_identical_while_off_and_show_it_when_on(tmp_path, monkeypatch):
    async def run(pool):
        project = await projects.create_project(name="Off by default", description="", work_dir="",
                                                background="", pool=pool)
        row = await projects.get_project(project["id"], pool=pool)
        view = project_view(row)
        for field in ("ladder", "ladder_strong_profile", "ladder_repeat"):
            assert field not in view
        async with pool.acquire() as conn:
            exported = await _export(conn)
        assert "ladder" not in exported["projects"][0]["execution"]

        await projects.set_ladder_settings(project["id"], ladder="on", ladder_strong_profile="opus-high",
                                           ladder_repeat=3, pool=pool)
        shown = project_view(await projects.get_project(project["id"], pool=pool))
        assert shown["ladder"] == "on" and shown["ladder_strong_profile"] == "opus-high"
        assert shown["ladder_repeat"] == 3
        async with pool.acquire() as conn:
            exported_on = await _export(conn)
        assert exported_on["projects"][0]["execution"]["ladder"] == "on"
        assert exported_on["projects"][0]["execution"]["ladder_strong_profile"] == "opus-high"
        assert exported_on["projects"][0]["execution"]["ladder_repeat"] == 3

    run_db(run, monkeypatch)


async def _export(conn):
    import json
    return json.loads("".join([chunk async for chunk in config_transfer.export_chunks(
        conn, include_projects=True, include_secrets=False)]))


def test_config_import_roundtrips_the_settings_and_rejects_invalid_values(tmp_path, monkeypatch):
    async def run(pool):
        project = await projects.create_project(name="Importable", pool=pool)
        document = {"format": config_transfer.FORMAT, "projects": [{
            "name": project["name"], "execution": {
                "ladder": "on", "ladder_strong_profile": "opus-high", "ladder_repeat": 3}}]}
        async with pool.acquire() as conn, conn.transaction():
            await config_transfer.import_config(conn, document, apply=True)
        stored = await projects.get_project(project["id"], pool=pool)
        assert (stored["ladder"], stored["ladder_strong_profile"], stored["ladder_repeat"]) == (
            "on", "opus-high", 3)
        # An import without the section preserves the target's operator settings.
        async with pool.acquire() as conn, conn.transaction():
            await config_transfer.import_config(conn, {"format": config_transfer.FORMAT, "projects": [
                {"name": project["name"]}]}, apply=True)
        assert (await projects.get_project(project["id"], pool=pool))["ladder"] == "on"
        off_document = {"format": config_transfer.FORMAT, "projects": [{
            "name": project["name"], "execution": {"ladder": "off", "ladder_repeat": None,
                                                   "ladder_strong_profile": None}}]}
        async with pool.acquire() as conn, conn.transaction():
            await config_transfer.import_config(conn, off_document, apply=True)
        cleared = await projects.get_project(project["id"], pool=pool)
        assert cleared["ladder"] is None and cleared["ladder_repeat"] is None
        assert cleared["ladder_strong_profile"] is None
        async with pool.acquire() as conn:
            preview = await config_transfer.import_config(conn, {"format": config_transfer.FORMAT, "projects": [
                {"name": "Bad", "execution": {"ladder_repeat": 9}}]}, apply=False)
        error = next(change for change in preview.changes if change.section == "projects")
        assert error.action is config_transfer.Action.SKIPPED and "ladder_repeat" in error.reason

    run_db(run, monkeypatch)


@pytest.mark.parametrize("execution", [
    {"ladder": "on"}, {"ladder": "off"}, {"ladder_strong_profile": "anything"},
    {"ladder_strong_profile": None}, {"ladder_repeat": 3}, {"ladder_repeat": None}])
def test_client_config_import_of_each_ladder_setting_is_refused_and_writes_nothing(
        tmp_path, monkeypatch, execution):
    async def run(pool):
        project = await projects.create_project(name="Client import", pool=pool)
        document = {"format": config_transfer.FORMAT, "projects": [
            {"name": project["name"], "execution": execution}]}
        async with v1_api(tmp_path, pool) as call:
            status, answer = await call("config.import_preview", {"document": document}, client=True)
            assert status == 403 and answer["error"]["code"] == "forbidden", answer
            assert "operator" in answer["error"]["message"]
        stored = await projects.get_project(project["id"], pool=pool)
        assert (stored["ladder"], stored["ladder_strong_profile"], stored["ladder_repeat"]) == (None, None, None)
        # The operator's own import is unchanged.
        async with pool.acquire() as conn, conn.transaction():
            await config_transfer.import_config(conn, document, apply=True)

    run_db(run, monkeypatch)


def test_migration_uses_its_reserved_order_is_additive_and_idempotent(monkeypatch):
    async def run(pool):
        found = next(item for item in migrations.discover() if item.name == "ladder")
        assert (found.order, found.pending_order) == (2390, 2390)
        assert migration.order == migration.pending_order == 2390
        for table, column in (("projects", "ladder"), ("projects", "ladder_strong_profile"),
                              ("projects", "ladder_repeat"), ("step_attempts", "ladder_level")):
            assert await pool.fetchval("""
                SELECT EXISTS (SELECT 1 FROM information_schema.columns
                               WHERE table_name = $1 AND column_name = $2)""", table, column)
        async with pool.acquire() as conn:
            assert not await migration.pending(conn)
            await migration.apply(conn, sql="", state="")
            assert not await migration.pending(conn)
        project = await projects.create_project(name="Kept rows", pool=pool)
        await pool.execute("ALTER TABLE projects DROP COLUMN ladder")
        await pool.execute("ALTER TABLE projects DROP COLUMN ladder_strong_profile")
        await pool.execute("ALTER TABLE projects DROP COLUMN ladder_repeat")
        await pool.execute("ALTER TABLE step_attempts DROP COLUMN ladder_level")
        # The baseline is read only after the columns are gone, so the re-added nullable columns cannot differ.
        before = await pool.fetchval("SELECT to_jsonb(p)::text FROM projects p WHERE id=$1", project["id"])
        async with pool.acquire() as conn:
            await connection_ensure(conn)
        assert (await projects.get_project(project["id"], pool=pool))["ladder"] is None
        assert await pool.fetchval(
            "SELECT (to_jsonb(p)-'ladder'-'ladder_strong_profile'-'ladder_repeat')::text "
            "FROM projects p WHERE id=$1", project["id"]) == before
        # The typed CHECK constraints reach the database.
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute("UPDATE projects SET ladder='yes' WHERE id=$1", project["id"])
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute("UPDATE projects SET ladder_repeat=1 WHERE id=$1", project["id"])
        await tasks.create_task(task_id="task-ladder", requirement="Report", project_id=project["id"], pool=pool)
        await pool.execute(
            "INSERT INTO step_attempts (task_id, step_key, task_run_no, attempt, trigger) "
            "VALUES ('task-ladder', 's-key', 1, 1, 'first')")
        for valid in ("base", "evidence_retry", "advisor", "strong", "handoff", None):
            await pool.execute("UPDATE step_attempts SET ladder_level=$1", valid)
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute("UPDATE step_attempts SET ladder_level='unknown'")

    run_db(run, monkeypatch)


async def connection_ensure(conn):
    from looper.db import connection
    await connection.ensure_schema(conn)
