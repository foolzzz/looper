"""Tests for ``/api/v1/provider_pool/*`` operations, mobile read-only denial, and PG migration 2660."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import account_pool, api_v1, mobile_auth
from looper.agents.v1_domains import provider_pool as pool_domain


def test_provider_pool_operations_registered_and_mobile_read_only_guarded():
    op_ids = {op.operation_id for op in pool_domain.OPERATIONS}
    assert op_ids == {
        "provider_pool.list",
        "provider_pool.import_host",
        "provider_pool.import_credential",
        "provider_pool.update",
        "provider_pool.remove",
        "provider_pool.poll_usage",
        "provider_pool.clear_cooldown",
        "provider_pool.oauth_start",
        "provider_pool.oauth_poll",
        "provider_pool.oauth_submit_code",
        "provider_pool.pin_session_account",
        "provider_pool.get_session_account",
        "provider_pool.bind_profile_account",
        "provider_pool.profile_bindings",
        "provider_pool.modes",
        "provider_pool.set_mode",
    }
    read_only_ops = {
        "provider_pool.list",
        "provider_pool.oauth_poll",
        "provider_pool.get_session_account",
        "provider_pool.profile_bindings",
        "provider_pool.modes",
    }
    for op in pool_domain.OPERATIONS:
        assert op.operator_only is True
        found = api_v1.find(op.method, op.path)
        assert found is not None and found.operation_id == op.operation_id
        if op.operation_id in read_only_ops:
            assert mobile_auth.is_read_only_allowed(op) is True
        else:
            assert mobile_auth.is_read_only_allowed(op) is False


def test_provider_login_pool_migration_and_api_round_trip(tmp_path: Path, monkeypatch):
    from looper.db import connection, provider_pool as db_pool
    from tests.db_support import DSN, fresh_connection

    if not DSN:
        pytest.skip("requires disposable LOOPER_TEST_DATABASE_URL")

    async def scenario():
        async with fresh_connection() as conn:
            await connection.ensure_schema(conn)
            assert not await connection.schema_change_pending(conn)
            for table in ("provider_pool_accounts", "provider_pool_cooldowns", "provider_pool_limit_windows"):
                assert await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", table)

        await connection.init_pool(DSN)
        try:
            async with connection.get_pool().acquire() as conn:
                await connection.ensure_schema(conn)
            server = SimpleNamespace(_runtime_root=tmp_path)
            raw_token = json.dumps({
                "auth_method": "consumer",
                "unified": True,
                "id_token_email": "pool-test@example.com",
                "token": {
                    "access_token": "ya29.test-access-secret",
                    "refresh_token": "1//test-refresh-secret",
                    "expiry": "2026-12-20T00:00:00Z",
                },
            })
            import_op = api_v1.find("POST", "/api/v1/provider_pool/import_credential")
            assert import_op is not None
            created = await pool_domain.run(
                server,
                import_op,
                {
                    "provider_id": "prov-agy-login",
                    "label": "Agy Test Pool",
                    "priority": 10,
                    "credential_json": raw_token,
                },
                None,
                {},
            )
            acct = created["account"]
            assert acct["label"] == "Agy Test Pool"
            assert acct["auth_slot"] == "unified"
            assert acct["email_hint"] == "pool-test@example.com"
            assert "ya29.test-access-secret" not in json.dumps(created)
            assert "1//test-refresh-secret" not in json.dumps(created)
            assert "storage_relpath" not in acct

            # Update priority & status
            update_op = api_v1.find("POST", "/api/v1/provider_pool/update")
            assert update_op is not None
            updated = await pool_domain.run(
                server,
                update_op,
                {"account_id": acct["account_id"], "status": "paused", "priority": 50},
                None,
                {},
            )
            assert updated["account"]["status"] == "paused"
            assert updated["account"]["priority"] == 50

            # List returns the account without raw credentials
            list_op = api_v1.find("POST", "/api/v1/provider_pool/list")
            assert list_op is not None
            listed = await pool_domain.run(server, list_op, {"provider_id": "prov-agy-login"}, None, {})
            assert len(listed["accounts"]) == 1

            # Remove deletes DB row and wipes disk directory
            row = await db_pool.get_account(acct["account_id"])
            assert row is not None
            acct_dir = account_pool.resolve_account_dir(tmp_path, row["storage_relpath"])
            assert acct_dir.is_dir()

            remove_op = api_v1.find("POST", "/api/v1/provider_pool/remove")
            assert remove_op is not None
            removed = await pool_domain.run(server, remove_op, {"account_id": acct["account_id"]}, None, {})
            assert removed["deleted"] == acct["account_id"]
            assert not acct_dir.exists()
            assert await db_pool.get_account(acct["account_id"]) is None
        finally:
            await connection.close_pool()

    asyncio.run(scenario())


def test_pool_cli_with_db_loads_ops_config_with_flags(tmp_path: Path, monkeypatch):
    import argparse
    from types import SimpleNamespace
    from looper import ops_config
    from looper.agents import pool_cli
    from looper.db import connection

    seen: dict[str, object] = {}

    def fake_load(flags, **kwargs):
        assert isinstance(flags, ops_config.Flags)
        seen["flags"] = flags
        return SimpleNamespace(database_url="postgresql://example.invalid/looper")

    async def fake_init_pool(dsn: str):
        seen["dsn"] = dsn

    async def fake_close_pool():
        seen["closed"] = True

    monkeypatch.setattr(ops_config, "load", fake_load)
    monkeypatch.setattr(connection, "init_pool", fake_init_pool)
    monkeypatch.setattr(connection, "close_pool", fake_close_pool)

    async def body(root: Path):
        seen["root"] = root
        return 0

    args = argparse.Namespace(runtime_root=str(tmp_path), config=str(tmp_path / "ops" / "server.toml"))
    rc = asyncio.run(pool_cli._with_db(args, body))
    assert rc == 0
    assert seen["flags"].runtime_root == str(tmp_path.resolve())
    assert seen["flags"].config == str(tmp_path / "ops" / "server.toml")
    assert seen["dsn"] == "postgresql://example.invalid/looper"
    assert seen["closed"] is True
    assert seen["root"] == tmp_path.resolve()
