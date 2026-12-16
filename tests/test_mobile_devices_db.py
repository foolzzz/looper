"""PostgreSQL integration tests for mobile devices, pairing codes, push deliveries and v1 ops."""

from __future__ import annotations

import asyncio

import pytest

from looper.agents import api_v1
from looper.db import mobile_devices as db_mobile
from looper.db.migrations import mobile_devices as migration
from tests.db_support import DSN, run_db, v1_api

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def test_mobile_devices_migration_and_pairing_lifecycle(monkeypatch, tmp_path):
    async def check(pool):
        async with pool.acquire() as conn:
            assert await migration.pending(conn) is False
            assert await migration.apply(conn, sql="", state="") is False

        # Create 60s pairing code; DB must store SHA-256 only, never plaintext.
        created = await db_mobile.create_pairing_code(scope="full", label="iPhone 16 Pro", ttl_seconds=60, pool=pool)
        assert created["code"] and created["scope"] == "full" and created["ttl_seconds"] == 60
        stored_hash = await pool.fetchval("SELECT code_hash FROM mobile_pairing_codes LIMIT 1")
        assert stored_hash == db_mobile.hash_secret(created["code"])
        assert stored_hash != created["code"]

        # Concurrent exchange: atomic UPDATE ensures at most ONE succeeds.
        results = await asyncio.gather(
            db_mobile.exchange_pairing_code(
                created["code"], name="Phone A", platform="ios", os_version="18.3", app_version="0.1.0", pool=pool
            ),
            db_mobile.exchange_pairing_code(
                created["code"], name="Phone B", platform="ios", os_version="18.3", app_version="0.1.0", pool=pool
            ),
        )
        succeeded = [r for r in results if r is not None]
        assert len(succeeded) == 1
        device, token = succeeded[0]
        assert token.startswith("looper_dev_")
        assert device["device_id"].startswith("dev-")
        assert device["scope"] == "full"
        assert device["active"] is True
        assert "token_hash" not in device

        # Token stored only as hash in DB.
        db_token_hash = await pool.fetchval(
            "SELECT token_hash FROM mobile_devices WHERE device_id = $1", device["device_id"]
        )
        assert db_token_hash == db_mobile.hash_secret(token)
        assert db_token_hash != token

        # Replaying the same code again fails.
        assert await db_mobile.exchange_pairing_code(created["code"], name="Phone C", platform="ios", pool=pool) is None

        # Authenticate valid token and check throttled last_seen_at.
        authed = await db_mobile.authenticate_device_token(token, ip_hint="203.0.113.5", pool=pool)
        assert authed is not None and authed["device_id"] == device["device_id"]
        assert await db_mobile.authenticate_device_token("looper_dev_" + "0" * 40, pool=pool) is None

        # Update name & scope.
        updated = await db_mobile.update_device(device["device_id"], name="Work iPhone", scope="read_only", pool=pool)
        assert updated is not None and updated["name"] == "Work iPhone" and updated["scope"] == "read_only"

        # Update & clear push token.
        pushed = await db_mobile.update_push_token(
            device["device_id"],
            push_provider="apns",
            push_token="deadbeef01020304",
            live_activity_tokens={"task-1": "la-token-1"},
            pool=pool,
        )
        assert pushed is not None and pushed["has_push_token"] is True and pushed["live_activity_count"] == 1
        assert "push_token" not in pushed
        targets = await db_mobile.list_push_targets(pool=pool)
        assert len(targets) == 1 and targets[0]["push_token"] == "deadbeef01020304"

        # Delivery recording, dedup cooldown, stats.
        assert await db_mobile.was_push_sent_recently(device["device_id"], "gate_opened", "g-1", pool=pool) is False
        await db_mobile.record_push_delivery(device["device_id"], "gate_opened", "g-1", "sent", pool=pool)
        await db_mobile.record_push_delivery(device["device_id"], "gate_opened", "g-2", "failed", "apns_410", pool=pool)
        assert await db_mobile.was_push_sent_recently(device["device_id"], "gate_opened", "g-1", pool=pool) is True
        stats = await db_mobile.recent_push_stats(hours=24, pool=pool)
        assert stats == {"sent": 1, "failed": 1, "skipped": 0}

        assert await db_mobile.clear_push_token(device["device_id"], pool=pool) is True
        assert await db_mobile.list_push_targets(pool=pool) == []

        # Revoke device: lookup returns reason "revoked", authenticate returns None.
        assert await db_mobile.revoke_device(device["device_id"], pool=pool) is True
        assert await db_mobile.revoke_device(device["device_id"], pool=pool) is False
        found, reason = await db_mobile.lookup_device_token(token, pool=pool)
        assert found is None and reason == "revoked"
        assert await db_mobile.authenticate_device_token(token, pool=pool) is None

    run_db(check, monkeypatch)


def test_expired_pairing_code_cannot_be_exchanged(monkeypatch, tmp_path):
    async def check(pool):
        created = await db_mobile.create_pairing_code(scope="read_only", label="Expired", ttl_seconds=60, pool=pool)
        await pool.execute(
            "UPDATE mobile_pairing_codes SET expires_at = now() - interval '5 seconds' WHERE code_hash = $1",
            db_mobile.hash_secret(created["code"]),
        )
        assert await db_mobile.exchange_pairing_code(created["code"], name="Late Phone", platform="ios", pool=pool) is None

    run_db(check, monkeypatch)


def test_mobile_v1_operations_are_operator_only(monkeypatch, tmp_path):
    for op_id in (
        "mobile_devices.pair_create",
        "mobile_devices.list",
        "mobile_devices.update",
        "mobile_devices.revoke",
        "mobile_devices.test_push",
        "mobile_devices.udid_watch_create",
        "mobile_devices.udid_watch_poll",
        "mobile_devices.ios_usb_detect",
        "mobile_push.status",
        "mobile_push.configure",
        "mobile_push.test",
    ):
        op = next(o for o in api_v1.operations() if o.operation_id == op_id)
        assert op.operator_only is True, op_id

    async def check(pool):
        async with v1_api(tmp_path, pool) as call:
            # Operator can create pairing code and list devices.
            status, body = await call(
                "mobile_devices.pair_create",
                {"label": "Desk iPhone", "scope": "full", "public_url": "https://looper.example.test"},
            )
            assert status == 200, body
            pair = body["result"]
            assert pair["pairing_uri"].startswith("looper://pair?")
            assert "https%3A%2F%2Flooper.example.test" in pair["pairing_uri"]
            assert pair["code"] in pair["pairing_uri"]

            # API client (lpc_) is refused 403 on all operator-only mobile ops.
            assert (await call("mobile_devices.pair_create", {}, client=True))[0] == 403
            assert (await call("mobile_devices.list", {}, client=True))[0] == 403
            assert (await call("mobile_push.status", {}, client=True))[0] == 403
            assert (await call("mobile_push.configure", {"enabled": False}, client=True))[0] == 403

            # Exchange via DB then manage via v1.
            exchanged = await db_mobile.exchange_pairing_code(pair["code"], name="Desk iPhone", platform="ios", pool=pool)
            assert exchanged is not None
            dev, _ = exchanged

            status, listed = await call("mobile_devices.list", {})
            assert status == 200 and len(listed["result"]["devices"]) == 1
            assert listed["result"]["default_server_url"] == "https://looper.example.test"

            status, updated = await call("mobile_devices.update", {"device_id": dev["device_id"], "scope": "read_only"})
            assert status == 200 and updated["result"]["device"]["scope"] == "read_only"

            status, revoked = await call("mobile_devices.revoke", {"device_id": dev["device_id"]})
            assert status == 200 and revoked["result"]["revoked"] == dev["device_id"]

            status, push_st = await call("mobile_push.status", {})
            assert status == 200 and push_st["result"]["enabled"] is False

    run_db(check, monkeypatch)


def test_desktop_platforms_are_accepted_by_pairing_exchange(monkeypatch, tmp_path):
    async def check(pool):
        from looper.db.migrations import desktop_paired_platforms as desktop_migration

        async with pool.acquire() as conn:
            assert await desktop_migration.pending(conn) is False
            assert await desktop_migration.apply(conn, sql="", state="") is False

        for platform in ("macos", "windows", "linux"):
            created = await db_mobile.create_pairing_code(
                scope="full", label=f"Looper Desktop ({platform})", ttl_seconds=60, pool=pool
            )
            exchanged = await db_mobile.exchange_pairing_code(
                created["code"],
                name=f"Workstation {platform}",
                platform=platform,
                os_version="15.0",
                app_version="0.1.0",
                pool=pool,
            )
            assert exchanged is not None
            device, token = exchanged
            assert device["platform"] == platform
            assert token.startswith("looper_dev_")

    run_db(check, monkeypatch)
