"""Operator API, import refusal, and migration for process confinement."""
import json

import asyncpg
import pytest

from looper.agents import api_v1, config_transfer
from looper.agents.ops.service import MANAGER_TOOLS
from looper.agents.process_confinement import MODE_KEY
from looper.db import projects, system_settings
from looper.db.migrations import process_confinement as migration
from tests.db_support import DSN, run_db, v1_api

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def _message(answer):
    return answer.get("error", {}).get("message", "")


def test_operator_can_store_the_mode_and_a_client_cannot(tmp_path, monkeypatch):
    async def check(pool):
        project = await projects.create_project(name="Example", work_dir=str(tmp_path), pool=pool)
        async with v1_api(tmp_path, pool) as call:
            for action, body in (
                ("process_confinement.update", {"mode": "off"}),
                ("project_sandbox.update", {"project_id": project["id"], "exemption": "exempt", "reason": "legacy"}),
            ):
                status, answer = await call(action, body, client=True)
                assert status == 403 and _message(answer) == "operator identity is required", answer
            status, answer = await call("process_confinement.get")
            assert status == 200 and answer["result"]["mode"] == "off" and answer["result"]["source"] == "default"
            assert answer["result"]["host"]["self_check"] == "skipped"
            assert answer["result"]["policy"]["applied_to_launches"] is False
            status, answer = await call("process_confinement.update", {"mode": "enforced"})
            assert status == 200 and answer["result"]["mode"] == "enforced" and answer["result"]["source"] == "stored"
            status, answer = await call("process_confinement.update", {"mode": None})
            assert status == 200 and answer["result"]["mode"] == "off" and answer["result"]["source"] == "default"
            assert await system_settings.get_settings([MODE_KEY], pool=pool) == {}
            status, answer = await call("project_admin.list")
            visible = next(row for row in answer["result"]["projects"] if row["project_id"] == project["id"])
            assert "sandbox_exemption" not in visible
            status, answer = await call("project_sandbox.update", {
                "project_id": project["id"], "exemption": "exempt", "reason": "  legacy runner  "})
            assert status == 200 and answer["result"]["exemption"] == "exempt"
            assert answer["result"]["reason"] == "legacy runner"
            audit = await pool.fetch("SELECT tool, status FROM manager_actions WHERE tool = 'project_sandbox.update'")
            assert audit and all(row["status"] == "ok" for row in audit)
            status, answer = await call("project_admin.list")
            visible = next(row for row in answer["result"]["projects"] if row["project_id"] == project["id"])
            assert visible["sandbox_exemption"] == "exempt" and visible["sandbox_exemption_reason"] == "legacy runner"
            for reason in ("", "   ", "x" * 201):
                status, answer = await call("project_sandbox.update", {
                    "project_id": project["id"], "exemption": "exempt", "reason": reason})
                assert status == 400 and "reason" in _message(answer), answer
            status, answer = await call("project_sandbox.update", {
                "project_id": project["id"], "exemption": None, "reason": None})
            assert status == 200 and answer["result"]["exemption"] is None
            status, answer = await call("ops/projects/update", {"project": "Example", "sandbox_exemption": "exempt"})
            assert status == 400, answer
            status, answer = await call("project_admin.update", {
                "project_id": project["id"], "fields": {"sandbox_exemption": "exempt", "description": "kept"}})
            assert status == 400, answer
            names = {tool.name for tool in MANAGER_TOOLS}
            for operation_id in ("process_confinement.get", "process_confinement.update",
                                 "project_sandbox.get", "project_sandbox.update"):
                operation = next(item for item in api_v1.operations() if item.operation_id == operation_id)
                assert operation.tool is None and operation_id not in names
    run_db(check, monkeypatch)


def test_config_import_refuses_sandbox_downgrade(tmp_path, monkeypatch):
    async def check(pool):
        project = await projects.create_project(name="Example", work_dir=str(tmp_path), pool=pool)
        await system_settings.put_settings({MODE_KEY: "enforced"}, pool=pool)
        off = {"format": config_transfer.FORMAT, "settings": {"system": {MODE_KEY: "off"}}}
        async with pool.acquire() as conn:
            plan = await config_transfer.run_import(conn, off, apply=True)
        assert await system_settings.get_settings([MODE_KEY], pool=pool) == {MODE_KEY: "enforced"}
        assert any(change.reason == "import refuses to turn process confinement off" for change in plan.changes)
        clearing = {"format": config_transfer.FORMAT, "settings": {"system": {MODE_KEY: None}}}
        async with pool.acquire() as conn:
            plan = await config_transfer.run_import(conn, clearing, apply=True)
        assert await system_settings.get_settings([MODE_KEY], pool=pool) == {MODE_KEY: "enforced"}
        assert any(change.reason == "import refuses to turn process confinement off" for change in plan.changes)
        exempt = {"format": config_transfer.FORMAT, "projects": [{"name": "Example", "execution": {
            "sandbox_exemption": "exempt", "sandbox_exemption_reason": "legacy runner"}}]}
        async with pool.acquire() as conn:
            plan = await config_transfer.run_import(conn, exempt, apply=True)
        assert await pool.fetchval("SELECT sandbox_exemption FROM projects WHERE id = $1", project["id"]) is None
        assert any(change.reason == "import refuses a project sandbox exemption" for change in plan.changes)
        await projects.set_sandbox_exemption(project["id"], "exempt", "legacy runner", pool=pool)
        cleared = {"format": config_transfer.FORMAT, "projects": [{"name": "Example", "execution": {
            "sandbox_exemption": None}}]}
        async with pool.acquire() as conn:
            await config_transfer.run_import(conn, cleared, apply=True)
        assert await pool.fetchval("SELECT sandbox_exemption FROM projects WHERE id = $1", project["id"]) is None
    run_db(check, monkeypatch)


def test_export_omits_the_default_and_keeps_a_stored_exemption(tmp_path, monkeypatch):
    async def check(pool):
        project = await projects.create_project(name="Example", work_dir=str(tmp_path), pool=pool)

        async def exported():
            async with pool.acquire() as conn:
                text = "".join([chunk async for chunk in config_transfer.export_chunks(
                    conn, include_projects=True, include_secrets=False)])
            return json.loads(text)

        document = await exported()
        assert MODE_KEY not in document.get("settings", {}).get("system", {})
        exported_project = next(row for row in document["projects"] if row["name"] == "Example")
        assert "sandbox_exemption" not in exported_project["execution"]
        await system_settings.put_settings({MODE_KEY: "enforced"}, pool=pool)
        await projects.set_sandbox_exemption(project["id"], "exempt", "legacy runner", pool=pool)
        document = await exported()
        assert document["settings"]["system"][MODE_KEY] == "enforced"
        exported_project = next(row for row in document["projects"] if row["name"] == "Example")
        assert exported_project["execution"]["sandbox_exemption"] == "exempt"
        assert exported_project["execution"]["sandbox_exemption_reason"] == "legacy runner"
        assert "sandbox_exemption_updated_at" not in exported_project["execution"]
    run_db(check, monkeypatch)


def test_migration_is_idempotent_and_the_check_rejects_a_bad_pair(monkeypatch):
    async def check(pool):
        project = await projects.create_project(name="Checked", pool=pool)
        async with pool.acquire() as conn:
            assert await migration.pending(conn) is False
            assert await migration.apply(conn, sql="", state="current") is False
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute(
                "UPDATE projects SET sandbox_exemption = 'exempt', sandbox_exemption_reason = '   ' WHERE id = $1",
                project["id"])
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute("UPDATE projects SET sandbox_exemption = 'no' WHERE id = $1", project["id"])
        stored = await pool.fetchrow(
            "SELECT sandbox_exemption, sandbox_exemption_reason FROM projects WHERE id = $1", project["id"])
        assert stored["sandbox_exemption"] is None and stored["sandbox_exemption_reason"] is None
    run_db(check, monkeypatch)


def test_migration_adds_missing_columns(monkeypatch):
    async def check(pool):
        await pool.execute("ALTER TABLE projects DROP CONSTRAINT IF EXISTS projects_sandbox_exemption_pair")
        await pool.execute("""
            ALTER TABLE projects
              DROP COLUMN IF EXISTS sandbox_exemption,
              DROP COLUMN IF EXISTS sandbox_exemption_reason,
              DROP COLUMN IF EXISTS sandbox_exemption_updated_at
        """)
        await pool.execute("DELETE FROM schema_migrations WHERE name = 'process_confinement'")
        async with pool.acquire() as conn:
            assert await migration.pending(conn) is True
            assert await migration.apply(conn, sql="", state="current") is True
            assert await migration.pending(conn) is False
            assert await migration.apply(conn, sql="", state="current") is False
    run_db(check, monkeypatch, fresh=True)
