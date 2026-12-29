"""PostgreSQL tests for Migration 2910 (credential_broker_leases) and DB/API CRUD."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from looper.agents.credential_broker import LeaseStore, generate_token
from looper.agents.v1_domains import credential_broker as v1_broker
from looper.db import credential_broker as db_broker
from looper.db import migrations
from looper.db.migrations import credential_broker_leases as mig_2910
from tests.db_support import DSN, run_db


def test_migration_2910_metadata_and_discovery():
    discovered = migrations.discover()
    by_name = {m.name: m for m in discovered}
    assert "credential_broker_leases" in by_name
    mod = by_name["credential_broker_leases"]
    assert mod.order == 2910
    assert mod.pending_order == 2910
    assert "CREATE TABLE IF NOT EXISTS credential_broker_leases" in mod.fresh_ddl
    assert "CREATE TABLE IF NOT EXISTS credential_broker_audit_events" in mod.fresh_ddl
    assert "DROP TABLE IF EXISTS credential_broker_audit_events" in mod.rollback_ddl
    assert "DROP TABLE IF EXISTS credential_broker_leases" in mod.rollback_ddl


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_credential_broker_config_default_off_and_validation(monkeypatch):
    async def test(pool):
        cfg = await db_broker.get_config(pool=pool)
        assert cfg == {
            "enabled": False,
            "default_ttl_seconds": 3600,
            "listen_mode": "both",
        }

        updated = await db_broker.update_config(
            enabled=True,
            default_ttl_seconds=600,
            listen_mode="uds",
            pool=pool,
        )
        assert updated == {
            "enabled": True,
            "default_ttl_seconds": 600,
            "listen_mode": "uds",
        }

        with pytest.raises(ValueError, match="default_ttl_seconds"):
            await db_broker.update_config(default_ttl_seconds=10, pool=pool)
        with pytest.raises(ValueError, match="listen_mode"):
            await db_broker.update_config(listen_mode="0.0.0.0", pool=pool)

        restored = await db_broker.update_config(
            enabled=False,
            default_ttl_seconds=900,
            listen_mode="both",
            pool=pool,
        )
        assert restored["enabled"] is False

    run_db(test, monkeypatch)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_credential_broker_lease_and_audit_lifecycle_db(monkeypatch):
    async def test(pool):
        now = datetime.now(timezone.utc)
        token, digest = generate_token()
        assert token.startswith("lcb_")
        assert len(digest) == 64

        created = await db_broker.create_lease(
            token_sha256=digest,
            run_id="run_test_001",
            session_key="sess_abc",
            provider_id="anthropic-api",
            runtime_type="claude-code",
            allowed_upstream_host="api.anthropic.com",
            expires_at=now + timedelta(seconds=600),
            audience="sandbox",
            issued_at=now,
            pool=pool,
        )
        assert created["state"] == "active"
        assert created["token_sha256"] == digest
        assert created["request_count"] == 0

        fetched = await db_broker.get_lease_by_token_sha256(digest, pool=pool)
        assert fetched is not None
        assert fetched["lease_id"] == created["lease_id"]

        await db_broker.record_lease_usage(created["lease_id"], count_delta=3, pool=pool)
        after_use = await db_broker.get_lease_by_id(created["lease_id"], pool=pool)
        assert after_use is not None
        assert after_use["request_count"] == 3
        assert after_use["last_used_at"] is not None

        assert await db_broker.count_active_leases(pool=pool) >= 1

        renewed = await db_broker.renew_run_leases("run_test_001", extend_seconds=1200, now=now, pool=pool)
        assert len(renewed) == 1

        await db_broker.record_audit_event(
            event_kind="issued",
            lease_id=created["lease_id"],
            run_id="run_test_001",
            provider_id="anthropic-api",
            detail={"runtime_type": "claude-code"},
            pool=pool,
        )
        await db_broker.record_audit_event(
            event_kind="account_rotated",
            lease_id=created["lease_id"],
            run_id="run_test_001",
            provider_id="anthropic-api",
            detail={"account_id": "acct_2"},
            pool=pool,
        )
        summary = await db_broker.summarize_recent_audit_events(hours=24, pool=pool)
        assert summary["issued"] >= 1
        assert summary["account_rotated"] >= 1

        revoked = await db_broker.revoke_lease(created["lease_id"], reason="run_finished", pool=pool)
        assert revoked is not None
        assert revoked["state"] == "revoked"
        assert revoked["revoked_at"] is not None
        assert revoked["revoke_reason"] == "run_finished"

        async with pool.acquire() as conn:
            assert await mig_2910.pending(conn) is False

    run_db(test, monkeypatch, migrate=True)


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_v1_domain_credential_broker_never_leaks_tokens_or_hashes(monkeypatch):
    async def test(pool):
        store = LeaseStore(pool=pool)
        issued = await store.issue_lease(
            run_id="run_v1_001",
            session_key="sess_v1",
            provider_id="openai-api",
            runtime_type="codex",
            allowed_upstream_host="api.openai.com",
            upstream_base_url="https://api.openai.com/v1",
            protocol="openai-responses",
            auth_kind="api_key",
        )

        ops = {op.operation_id: op for op in v1_broker.OPERATIONS}
        assert set(ops) == {
            "credential_broker.status",
            "credential_broker.list_leases",
            "credential_broker.revoke_lease",
            "credential_broker.update_config",
        }

        status_res = await v1_broker.run(None, ops["credential_broker.status"], {}, None, {})
        assert status_res["config"]["enabled"] is False
        assert status_res["active_leases"] >= 1
        assert issued.token not in str(status_res)
        assert issued.lease.token_sha256 not in str(status_res)

        list_res = await v1_broker.run(
            None,
            ops["credential_broker.list_leases"],
            {"run_id": "run_v1_001"},
            None,
            {},
        )
        assert len(list_res["leases"]) == 1
        lease_view = list_res["leases"][0]
        assert lease_view["lease_id"] == issued.lease.lease_id
        assert "token_sha256" not in lease_view
        assert issued.token not in str(list_res)
        assert issued.lease.token_sha256 not in str(list_res)

        revoke_res = await v1_broker.run(
            None,
            ops["credential_broker.revoke_lease"],
            {"lease_id": issued.lease.lease_id, "reason": "operator_test"},
            None,
            {},
        )
        assert revoke_res["revoked_count"] == 1
        assert revoke_res["leases"][0]["state"] == "revoked"

    run_db(test, monkeypatch)
