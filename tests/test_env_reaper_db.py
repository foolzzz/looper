"""Tests for setup-failure auto-cleanup, Write-Ahead orphan reaper, backoff, and P1 escalation."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from looper.agents import env_provider, env_reaper, workspace_hooks
from looper.db import execution_hosts as db_execution_hosts
from looper.db import workspace_env as db_workspace_env


class _FakeDriver:
    kind = "ssh_devbox"

    def __init__(self, *, destroy_ok: bool = True, destroy_error: str = "") -> None:
        self.destroy_ok = destroy_ok
        self.destroy_error = destroy_error
        self.provision_calls = 0
        self.destroy_calls = 0

    async def provision(self, config, *, instance_id, project_id, task_id=None, project_work_dir=""):
        self.provision_calls += 1
        return env_provider.ProvisionResult(
            ok=True,
            endpoint_meta={"mode": "ssh_devbox", "ssh_host": "dev@box.example.com"},
        )

    async def resume(self, *args, **kwargs):
        return env_provider.ProvisionResult(ok=True)

    async def suspend(self, *args, **kwargs):
        return env_provider.ProvisionResult(ok=True)

    async def destroy(self, config, *, instance_id, project_id, task_id=None, endpoint_meta=None, project_work_dir=""):
        self.destroy_calls += 1
        return env_provider.ProvisionResult(
            ok=self.destroy_ok,
            endpoint_meta=dict(endpoint_meta or {}),
            error=self.destroy_error,
        )


def test_backoff_and_eligibility_rules() -> None:
    assert env_reaper.backoff_seconds_for_attempt(0) == 0
    assert env_reaper.backoff_seconds_for_attempt(1) == 30
    assert env_reaper.backoff_seconds_for_attempt(2) == 60
    assert env_reaper.backoff_seconds_for_attempt(3) == 120

    now = datetime.now(timezone.utc)
    recent = {"reap_attempts": 1, "last_reap_attempt_at": (now - timedelta(seconds=5)).isoformat()}
    eligible, reason = env_reaper.is_eligible_for_reap(recent, now=now)
    assert eligible is False
    assert reason.startswith("backoff_wait_")

    ready = {"reap_attempts": 1, "last_reap_attempt_at": (now - timedelta(seconds=45)).isoformat()}
    assert env_reaper.is_eligible_for_reap(ready, now=now) == (True, "ready")

    exhausted = {"reap_attempts": env_reaper.MAX_REAP_ATTEMPTS, "last_reap_attempt_at": (now - timedelta(hours=2)).isoformat()}
    assert env_reaper.is_eligible_for_reap(exhausted, now=now) == (False, "max_attempts_exhausted")
    assert env_reaper.is_eligible_for_reap(exhausted, now=now, force=True) == (True, "ready")


def test_setup_failure_triggers_teardown_and_auto_reap(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, dict[str, Any]] = {}
    leases: dict[str, dict[str, Any]] = {}
    audits: list[dict[str, Any]] = []
    teardown_ran: list[str] = []

    async def fake_create_instance(**kwargs):
        row = dict(kwargs)
        store[row["instance_id"]] = row
        return row

    async def fake_get_instance(instance_id, *, pool=None):
        return store.get(instance_id)

    async def fake_transition(instance_id, state, *, endpoint_meta=None, last_error=None, allowed_from=None, pool=None):
        row = store[instance_id]
        row["state"] = state
        if endpoint_meta is not None:
            row["endpoint_meta"] = dict(endpoint_meta)
        if last_error is not None:
            row["last_error"] = last_error
        return dict(row)

    async def fake_upsert_lease(instance_id, **kwargs):
        leases[instance_id] = {"instance_id": instance_id, **kwargs}
        return leases[instance_id]

    async def fake_record_audit(**kwargs):
        audits.append(dict(kwargs))
        return kwargs

    monkeypatch.setattr(db_workspace_env, "create_instance", fake_create_instance)
    monkeypatch.setattr(db_workspace_env, "get_instance", fake_get_instance)
    monkeypatch.setattr(db_workspace_env, "transition_instance", fake_transition)
    monkeypatch.setattr(db_execution_hosts, "upsert_instance_lease", fake_upsert_lease)
    monkeypatch.setattr(db_execution_hosts, "record_reap_audit", fake_record_audit)

    driver = _FakeDriver(destroy_ok=True)

    async def failing_setup(inst):
        return workspace_hooks.HookResult(
            ok=False, exit_code=1, stdout="", stderr="npm install failed", timed_out=False, duration_ms=50
        )

    async def teardown_hook(inst):
        teardown_ran.append(inst["instance_id"])

    outcome = asyncio.run(
        env_provider.provision_and_setup_with_auto_cleanup(
            "proj-auto",
            task_id="task-auto-1",
            host_id="eh_auto000001",
            config={"provider_kind": "ssh_devbox", "ssh_host": "dev@box.example.com"},
            setup_fn=failing_setup,
            teardown_fn=teardown_hook,
            driver_override=driver,
        )
    )
    assert outcome["ok"] is False
    assert outcome["setup_ok"] is False
    assert outcome["auto_reaped"] is True
    assert outcome["instance"]["state"] == "destroyed"
    assert driver.destroy_calls == 1
    assert len(teardown_ran) == 1
    assert len(audits) == 1
    assert audits[0]["trigger_reason"] == "setup_failed_auto_cleanup"
    assert audits[0]["outcome"] == "destroyed"


def test_orphan_reaper_escalates_p1_incident_after_max_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    incidents: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []
    candidate = {
        "instance_id": "env-stuck000001",
        "project_id": "proj-stuck",
        "task_id": "task-stuck",
        "provider_kind": "ssh_devbox",
        "state": "provisioning",
        "endpoint_meta": {"ssh_host": "dev@box.example.com"},
        "host_id": None,
        "reap_attempts": env_reaper.MAX_REAP_ATTEMPTS - 1,
        "last_reap_attempt_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
    }

    async def fake_candidates(**kwargs):
        return [candidate]

    async def fake_record_attempt(instance_id, *, pool=None):
        return {"instance_id": instance_id, "reap_attempts": env_reaper.MAX_REAP_ATTEMPTS}

    async def fake_reap_instance(instance_id, **kwargs):
        return {"ok": False, "error": "remote host unreachable"}

    async def fake_record_audit(**kwargs):
        audits.append(dict(kwargs))
        return kwargs

    async def fake_incident(**kwargs):
        incidents.append(dict(kwargs))
        return kwargs

    monkeypatch.setattr(db_execution_hosts, "list_orphan_candidates", fake_candidates)
    monkeypatch.setattr(db_execution_hosts, "record_reap_attempt", fake_record_attempt)
    monkeypatch.setattr(env_provider, "reap_instance", fake_reap_instance)
    monkeypatch.setattr(db_execution_hosts, "record_reap_audit", fake_record_audit)

    report = asyncio.run(
        env_reaper.reap_orphan_instances(
            trigger_reason="lease_expired_orphan",
            incident_recorder=fake_incident,
        )
    )
    assert report["scanned"] == 1
    assert report["reaped"] == 0
    assert report["failed"] == 1
    assert report["escalated"] == 1
    assert len(audits) == 1 and audits[0]["outcome"] == "failed"
    assert len(incidents) == 1
    assert incidents[0]["severity"] == "critical"
    assert incidents[0]["dedup_key"] == "env_reaper:orphan:env-stuck000001"


@pytest.mark.skipif(
    not os.environ.get("LOOPER_TEST_DATABASE_URL"),
    reason="LOOPER_TEST_DATABASE_URL is required for PostgreSQL integration tests",
)
def test_orphan_reaper_zero_leak_pg_round_trip() -> None:
    from looper.db import connection

    dsn = os.environ["LOOPER_TEST_DATABASE_URL"]

    async def _run() -> None:
        await connection.init_pool(dsn)
        try:
            pool = connection.get_pool()
            async with pool.acquire() as conn:
                await connection.ensure_schema(conn)

            # Simulate a process crash leaving a 'provisioning' instance with an expired lease.
            inst = await db_workspace_env.create_instance(
                instance_id="env-orphanpg001",
                project_id="proj-orphanpg",
                provider_kind="local",
                state="provisioning",
            )
            await pool.execute(
                """
                INSERT INTO workspace_env_instance_leases (
                    instance_id, lease_expires_at, auto_reap_on_failure
                )
                VALUES ($1, now() - interval '10 minutes', true)
                """,
                inst["instance_id"],
            )

            # Startup reconcile reaps it to 'destroyed' and logs audit row.
            report = await env_reaper.reap_orphan_instances(
                trigger_reason="startup_reconcile",
                driver_override=_FakeDriver(destroy_ok=True),
            )
            assert report["reaped"] >= 1
            after = await db_workspace_env.get_instance(inst["instance_id"])
            assert after is not None and after["state"] == "destroyed"

            audit_rows = await db_execution_hosts.list_reap_audit(instance_id=inst["instance_id"])
            assert len(audit_rows) >= 1
            assert audit_rows[0]["trigger_reason"] == "startup_reconcile"
            assert audit_rows[0]["outcome"] == "destroyed"

            # Verify zero remaining orphan candidates for this instance.
            remaining = await db_execution_hosts.list_orphan_candidates()
            assert all(row["instance_id"] != inst["instance_id"] for row in remaining)

            await db_workspace_env.delete_instance(inst["instance_id"])
        finally:
            await connection.close_pool()

    asyncio.run(_run())
