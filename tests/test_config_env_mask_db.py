"""A configuration export without secrets keeps environment variable names only; importing it keeps stored values."""
from __future__ import annotations

import json

import pytest

from looper.agents import config_transfer as transfer
from looper.db import config_transfer as db
from tests.db_support import DSN
from tests.test_config_transfer_db import _installation

pytestmark = [pytest.mark.anyio, pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")]

VALUES = {
    "provider": "synthetic-env-provider-value",
    "system": "synthetic-env-system-value",
    "role": "synthetic-env-role-value",
    "project": "synthetic-env-project-value",
    "mcp_env": "synthetic-env-mcp-value",
    "mcp_header": "synthetic-env-header-value",
    "schedule": "synthetic-env-schedule-value",
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _layer(env):
    return {"harness_prompt": None, "profile_id": None, "env": env, "run_budget_usd": None, "max_concurrency": None}


async def _seed(pool):
    await pool.execute(
        "INSERT INTO llm_providers (id, name, vendor_type, auth, env, max_concurrency) "
        "VALUES ('prov-env', 'Env account', 'custom', 'api_key', $1::jsonb, NULL)",
        json.dumps([{"key": "REGION_NAME", "value": VALUES["provider"]}]))
    await pool.execute(
        "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url, use_runtime_default) "
        "VALUES ('prov-env', 'openai-chat', 'https://chat.example.invalid/v1', false)")
    await pool.execute("INSERT INTO projects (id, name, work_dir, description) VALUES ('proj-env', 'Env project', '/tmp/p', 'd')")
    async with pool.acquire() as conn:
        await db.write_layer(conn, "system", None, None, _layer([{"key": "SYSTEM_MODE", "value": VALUES["system"]}]))
        await db.write_layer(conn, "role", "worker", None, _layer([{"key": "ROLE_MODE", "value": VALUES["role"]}]))
        await db.write_layer(conn, "project", None, "proj-env",
                             _layer([{"key": "PROJECT_MODE", "value": VALUES["project"]}]))
        base = {"origin": "ui", "source": "", "version": "", "modified": False, "sha256": "t", "size_bytes": 0,
                "file_count": 0}
        await db.write_item(conn, None, {**base, "kind": "mcp", "name": "env-mcp", "description": "d"},
                            owner_project_id=None, files=None,
                            server={"transport": "stdio", "command": "example-mcp", "args": [],
                                    "env": {"MCP_MODE": VALUES["mcp_env"]}, "url": "", "headers": {}})
        await db.write_item(conn, None, {**base, "kind": "mcp", "name": "env-http-mcp", "description": "d"},
                            owner_project_id=None, files=None,
                            server={"transport": "http", "command": "", "args": [], "env": {},
                                    "url": "https://mcp.example.invalid",
                                    "headers": {"X-Mode": VALUES["mcp_header"]}})
    await pool.execute(
        "INSERT INTO schedules (id, project_id, name, cron, timezone, requirement, enabled, kind, command, env, run_timeout_mode) "
        "VALUES ('sched-env', 'proj-env', 'Cmd', '0 * * * *', 'UTC', '', false, 'command', 'true', $1::jsonb, 'none')",
        json.dumps({"SCHEDULE_MODE": VALUES["schedule"]}))


async def _export(conn, *, secrets):
    summary = transfer.ExportSummary()
    text = "".join([chunk async for chunk in transfer.export_chunks(
        conn, include_projects=True, include_secrets=secrets, summary=summary)])
    return text, summary


async def _stored(pool):
    """Every stored environment value, field by field."""
    return {
        "providers": [dict(r) for r in await pool.fetch("SELECT name, env FROM llm_providers ORDER BY name")],
        "layers": [dict(r) for r in await pool.fetch(
            "SELECT scope, role, project_id, env FROM agent_setting_layers ORDER BY scope, role, project_id")],
        "schedules": [dict(r) for r in await pool.fetch("SELECT name, env FROM schedules ORDER BY name")],
        "mcp": [dict(r) for r in await pool.fetch(
            "SELECT i.name, m.env, m.headers FROM library_items i JOIN library_mcp_servers m ON m.item_id = i.id "
            "ORDER BY i.name")],
    }


def _all_env_values(stored):
    return json.dumps(stored, sort_keys=True, default=str)


async def test_export_without_secrets_keeps_names_and_no_values():
    async with _installation() as (pool, _):
        await _seed(pool)
        async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            text, summary = await _export(conn, secrets=False)
        for value in VALUES.values():
            assert value not in text
        data = json.loads(text)
        ph = transfer.PLACEHOLDER
        assert data["providers"][0]["env"] == [{"key": "REGION_NAME", "value": ph}]
        layers = {(layer["scope"], layer.get("role")): layer["env"] for layer in data["settings"]["layers"]}
        assert layers[("system", None)] == [{"key": "SYSTEM_MODE", "value": ph}]
        assert layers[("role", "worker")] == [{"key": "ROLE_MODE", "value": ph}]
        project = data["projects"][0]
        assert project["layers"][0]["env"] == [{"key": "PROJECT_MODE", "value": ph}]
        assert project["schedules"][0]["env"] == {"SCHEDULE_MODE": ph}
        servers = {i["name"]: i["server"] for i in data["catalog"] if i["kind"] == "mcp"}
        assert servers["env-mcp"]["env"] == {"MCP_MODE": ph}
        assert servers["env-http-mcp"]["headers"] == {"X-Mode": ph}
        assert summary.secrets == 7  # every masked value is counted


async def test_export_with_secrets_writes_values_and_round_trips():
    async with _installation() as (pool, _):
        await _seed(pool)
        async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            text, _ = await _export(conn, secrets=True)
        for value in VALUES.values():
            assert value in text
        async with _installation() as (other, _):
            async with other.acquire() as conn:
                plan = await transfer.run_import(conn, json.loads(text), apply=True)
                assert not [c for c in plan.changes if c.action == transfer.Action.SKIPPED], plan.changes
                again, _ = await _export(conn, secrets=True)
        first, second = json.loads(text), json.loads(again)
        for data in (first, second):
            data.pop("exported_at")
        assert second == first


async def test_import_of_masked_export_keeps_every_stored_value():
    async with _installation() as (pool, _):
        await _seed(pool)
        async with pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                text, _ = await _export(conn, secrets=False)
            before = await _stored(pool)
            plan = await transfer.run_import(conn, json.loads(text), apply=True)
            after = await _stored(pool)
        assert after == before
        assert VALUES["provider"] in _all_env_values(after)  # positive control: values are really stored
        assert "omitted" not in _all_env_values(after)
        assert not [n for n in plan.need_secret if any(name.startswith("env ") for name in n.names)]
        env_changes = [c for c in plan.changes if c.section in ("providers", "settings.layers", "project.layers",
                                                                 "project.schedules", "catalog")]
        assert env_changes and all(c.action == transfer.Action.UNCHANGED for c in env_changes), env_changes


async def test_masked_import_without_stored_value_leaves_variable_out_and_reports_it():
    async with _installation() as (source, _):
        await _seed(source)
        async with source.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            text, _ = await _export(conn, secrets=False)
    async with _installation() as (target, _):
        async with target.acquire() as conn:
            plan = await transfer.run_import(conn, json.loads(text), apply=True)
        stored = await _stored(target)
        dump = _all_env_values(stored)
        assert "omitted" not in dump and not any(v in dump for v in VALUES.values())
        assert [p["env"] for p in stored["providers"]] == [[]] or all(p["env"] in ([], "[]") for p in stored["providers"])
        names = {name for n in plan.need_secret for name in n.names}
        assert {"env REGION_NAME", "env SYSTEM_MODE", "env ROLE_MODE", "env PROJECT_MODE",
                "env SCHEDULE_MODE"} <= names
