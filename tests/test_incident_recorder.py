"""Unit and reconciliation tests for advisory incident de-noising in ``incident_recorder``."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from looper.agents import incident_recorder
from looper.db import system_incidents as db_incidents


class _MemoryIncidentsPool:
    """Minimal in-memory asyncpg pool double for ``incident_recorder`` tests."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def fetchrow(self, query: str, *args: Any) -> dict[str, Any] | None:
        sql = " ".join(query.split())
        if sql.startswith("INSERT INTO system_incidents"):
            (
                incident_id,
                dedup_key,
                source,
                component,
                severity,
                summary,
                detail_json,
                remediation,
                ts,
            ) = args
            existing = next(
                (r for r in self.rows.values() if r["dedup_key"] == dedup_key and r["state"] != "resolved"),
                None,
            )
            if existing is not None:
                if "IS DISTINCT FROM" in sql:
                    old_tuple = (
                        existing["source"],
                        existing["component"],
                        existing["severity"],
                        existing["summary"],
                        existing["detail_json"],
                        existing["remediation"],
                    )
                    new_tuple = (source, component, severity, summary, detail_json, remediation)
                    if old_tuple == new_tuple:
                        return None
                existing["source"] = source
                existing["component"] = component
                existing["severity"] = severity
                existing["summary"] = summary
                existing["detail_json"] = detail_json
                existing["remediation"] = remediation
                existing["occurrences"] += 1
                existing["last_seen_at"] = ts
                return dict(existing)
            row = {
                "incident_id": incident_id,
                "dedup_key": dedup_key,
                "source": source,
                "component": component,
                "severity": severity,
                "state": "open",
                "summary": summary,
                "detail_json": detail_json,
                "remediation": remediation,
                "occurrences": 1,
                "first_seen_at": ts,
                "last_seen_at": ts,
                "acknowledged_at": None,
                "acknowledged_by": None,
                "resolved_at": None,
                "resolution_note": None,
            }
            self.rows[incident_id] = row
            return dict(row)

        if "FROM system_incidents WHERE dedup_key = $1 AND state <> 'resolved'" in sql:
            existing = next(
                (r for r in self.rows.values() if r["dedup_key"] == args[0] and r["state"] != "resolved"),
                None,
            )
            return dict(existing) if existing is not None else None

        raise AssertionError(f"Unhandled fetchrow SQL: {sql}")

    async def fetch(self, query: str, *args: Any) -> list[dict[str, Any]]:
        sql = " ".join(query.split())
        if "SET state = 'resolved'" in sql and "WHERE source = $1" in sql:
            source, active_keys, ts, note, protected = args
            active_set = set(active_keys)
            protected_set = set(protected)
            resolved: list[dict[str, Any]] = []
            for row in self.rows.values():
                if (
                    row["source"] == source
                    and row["state"] != "resolved"
                    and row["dedup_key"] not in active_set
                    and row["component"] not in protected_set
                ):
                    row["state"] = "resolved"
                    row["resolved_at"] = ts
                    row["resolution_note"] = note
                    resolved.append(dict(row))
            return resolved

        if sql.startswith("SELECT incident_id,") and "FROM system_incidents" in sql:
            items = list(self.rows.values())
            order_map = {"open": 0, "acknowledged": 1, "resolved": 2}
            items.sort(
                key=lambda r: (
                    order_map.get(r["state"], 3),
                    -r["last_seen_at"].timestamp(),
                    r["incident_id"],
                )
            )
            return [dict(r) for r in items]

        raise AssertionError(f"Unhandled fetch SQL: {sql}")


def test_is_non_actionable_advisory_check_classification() -> None:
    # Unused-profile advisory warning (case-insensitive detail match)
    assert incident_recorder.is_non_actionable_advisory_check(
        {
            "id": "runtime_profile:unused-cli",
            "label": "Saved profile unused-cli",
            "status": "warn",
            "detail": "CLI auth expired (No active role, manager, or task uses this profile)",
        }
    )
    # Explicit advisory=True flag on warn
    assert incident_recorder.is_non_actionable_advisory_check(
        {
            "id": "optional_probe",
            "status": "warn",
            "advisory": True,
            "detail": "Optional integration not configured",
        }
    )
    # Failures are never suppressed even when advisory=True or detail mentions unused profile
    assert not incident_recorder.is_non_actionable_advisory_check(
        {
            "id": "runtime_profile:unused-cli",
            "status": "fail",
            "advisory": True,
            "detail": "No active role, manager, or task uses this profile",
        }
    )
    # Genuine active warn without advisory flag or unused-profile text
    assert not incident_recorder.is_non_actionable_advisory_check(
        {
            "id": "gateway",
            "status": "warn",
            "detail": "auth_failures=3 since startup",
        }
    )
    # Non-boolean truthy advisory value is ignored unless strictly True
    assert not incident_recorder.is_non_actionable_advisory_check(
        {
            "id": "gateway",
            "status": "warn",
            "advisory": "true",
            "detail": "active warning",
        }
    )
    # Mixed "; "-joined active + unused-profile warnings must NOT be suppressed
    assert not incident_recorder.is_non_actionable_advisory_check(
        {
            "id": "runtime_profile:mixed",
            "status": "warn",
            "detail": (
                "active-cli: auth token expired; "
                "unused-cli: login missing (no active role, manager, or task uses this profile)"
            ),
        }
    )
    # Multiple "; "-joined segments where EVERY segment is an unused-profile warning are suppressed
    assert incident_recorder.is_non_actionable_advisory_check(
        {
            "id": "runtime_profile:all-unused",
            "status": "warn",
            "detail": (
                "unused-a: login missing (no active role, manager, or task uses this profile); "
                "unused-b: launcher absent (no active role, manager, or task uses this profile)"
            ),
        }
    )


def test_build_incident_payload_skips_advisory_warns_and_keeps_actionable_checks() -> None:
    assert (
        incident_recorder.build_incident_payload(
            {
                "id": "runtime_profile:unused-cli",
                "label": "Saved profile unused-cli",
                "status": "warn",
                "detail": "Not logged in (no active role, manager, or task uses this profile)",
            }
        )
        is None
    )
    assert (
        incident_recorder.build_incident_payload(
            {
                "id": "optional_tool",
                "label": "Optional tool",
                "status": "warn",
                "advisory": True,
                "detail": "Not installed",
            }
        )
        is None
    )

    active_warn = incident_recorder.build_incident_payload(
        {
            "id": "gateway",
            "label": "Local gateway",
            "status": "warn",
            "detail": "auth_failures=2 since startup",
            "fix": "Verify client credentials",
        }
    )
    assert active_warn is not None
    assert active_warn["severity"] == "warn"
    assert active_warn["dedup_key"] == "status_checks:gateway:warn"

    active_fail = incident_recorder.build_incident_payload(
        {
            "id": "channel_down:channel-web",
            "label": "Channel web",
            "status": "fail",
            "detail": "Listener exited",
            "fix": "Restart service",
        }
    )
    assert active_fail is not None
    assert active_fail["severity"] == "error"
    assert active_fail["dedup_key"] == "status_checks:channel-web:channel_down"


def test_reconcile_ignores_unused_profile_advisory_and_auto_resolves_legacy_incident() -> None:
    pool = _MemoryIncidentsPool()
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)

    async def scenario() -> None:
        # Simulate a previously opened incident for an unused saved profile.
        legacy = await db_incidents.record_or_bump_incident(
            dedup_key="status_checks:unused-cli:runtime_profile",
            source=incident_recorder.DEFAULT_SOURCE,
            component="unused-cli",
            severity="warn",
            summary="Saved profile unused-cli: login missing (no active role, manager, or task uses this profile)",
            detail_json='{"check_id":"runtime_profile:unused-cli","status":"warn"}',
            remediation="Sign in or remove profile",
            now=t0,
            pool=pool,
        )
        assert legacy["state"] == "open"

        # Reconcile with the unused-profile advisory warn, an explicit advisory warn,
        # plus genuine active warn and fail checks.
        first = await incident_recorder.reconcile_status_checks(
            [
                {
                    "id": "runtime_profile:unused-cli",
                    "label": "Saved profile unused-cli",
                    "status": "warn",
                    "detail": "login missing (no active role, manager, or task uses this profile)",
                    "fix": "Sign in or remove profile",
                },
                {
                    "id": "advisory_probe",
                    "label": "Advisory probe",
                    "status": "warn",
                    "advisory": True,
                    "detail": "Optional check skipped",
                },
                {
                    "id": "gateway",
                    "label": "Local gateway",
                    "status": "warn",
                    "detail": "auth_failures=1 since startup",
                    "fix": "Check client token",
                },
                {
                    "id": "channel_down:channel-bot",
                    "label": "Channel bot",
                    "status": "fail",
                    "detail": "Connection lost",
                    "fix": "Check network",
                },
            ],
            pool=pool,
        )
        assert first == {"recorded": 2, "resolved": 1, "skipped": False}

        by_key = {row["dedup_key"]: row for row in await db_incidents.list_incidents(pool=pool)}
        assert by_key["status_checks:unused-cli:runtime_profile"]["state"] == "resolved"
        assert "status_checks:advisory_probe:warn" not in by_key
        assert by_key["status_checks:gateway:warn"]["state"] == "open"
        assert by_key["status_checks:gateway:warn"]["occurrences"] == 1
        assert by_key["status_checks:channel-bot:channel_down"]["state"] == "open"
        assert by_key["status_checks:channel-bot:channel_down"]["severity"] == "error"

        # Next reconciliation with updated active warn detail bumps occurrences while keeping advisory suppressed.
        second = await incident_recorder.reconcile_status_checks(
            [
                {
                    "id": "runtime_profile:unused-cli",
                    "label": "Saved profile unused-cli",
                    "status": "warn",
                    "detail": "login missing (no active role, manager, or task uses this profile)",
                },
                {
                    "id": "gateway",
                    "label": "Local gateway",
                    "status": "warn",
                    "detail": "auth_failures=4 since startup",
                    "fix": "Check client token",
                },
                {
                    "id": "channel_down:channel-bot",
                    "label": "Channel bot",
                    "status": "fail",
                    "detail": "Connection lost (5m)",
                    "fix": "Check network",
                },
            ],
            pool=pool,
        )
        assert second == {"recorded": 2, "resolved": 0, "skipped": False}

        refreshed = {row["dedup_key"]: row for row in await db_incidents.list_incidents(pool=pool)}
        assert refreshed["status_checks:unused-cli:runtime_profile"]["state"] == "resolved"
        assert refreshed["status_checks:gateway:warn"]["occurrences"] == 2
        assert refreshed["status_checks:channel-bot:channel_down"]["occurrences"] == 2

    asyncio.run(scenario())


def test_reconcile_suppresses_lark_catchup_advisory_warns_and_auto_resolves_legacy() -> None:
    pool = _MemoryIncidentsPool()
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)

    boundary_warn = {
        "id": "lark_catchup:channel-lark:record:202fc272cfdd",
        "label": "Lark catch-up skipped (boundary_expired)",
        "status": "warn",
        "detail": (
            "Chat discovery: an unknown number of messages not handled, "
            "2026-12-15T23:26:30+00:00 – 2026-12-15T23:54:47+00:00; boundary_expired"
        ),
        "fix": "Forward any messages you still need to Looper.",
    }
    pending_warn = {
        "id": "lark_catchup:channel-lark:::1797487088.8:pending:None",
        "label": "Lark catch-up pending retry",
        "status": "warn",
        "detail": "Chat discovery: 2026-12-17T05:00:00+00:00 – 2026-12-17T05:01:00+00:00; pending; attempts=1;",
        "fix": "Looper will retry this window automatically.",
    }
    perm_fail = {
        "id": "lark_catchup:channel-lark:record:fail99",
        "label": "Lark catch-up dropped (permission)",
        "status": "fail",
        "detail": "Ops Group: an unknown number of messages not handled; failure (permission)",
        "fix": "Forward any you still need to Looper, then acknowledge this item in Needs you.",
    }

    assert incident_recorder.is_non_actionable_advisory_check(boundary_warn)
    assert incident_recorder.is_non_actionable_advisory_check(pending_warn)
    assert not incident_recorder.is_non_actionable_advisory_check(perm_fail)

    async def scenario() -> None:
        legacy = await db_incidents.record_or_bump_incident(
            dedup_key="status_checks:channel-lark:record:202fc272cfdd:lark_catchup",
            source=incident_recorder.DEFAULT_SOURCE,
            component="channel-lark:record:202fc272cfdd",
            severity="warn",
            summary="Lark catch-up skipped (boundary_expired)",
            detail_json='{"check_id":"lark_catchup:channel-lark:record:202fc272cfdd","status":"warn"}',
            remediation="Forward any messages you still need to Looper.",
            now=t0,
            pool=pool,
        )
        assert legacy["state"] == "open"

        result = await incident_recorder.reconcile_status_checks(
            [boundary_warn, pending_warn, perm_fail],
            pool=pool,
        )
        assert result == {"recorded": 1, "resolved": 1, "skipped": False}

        by_key = {row["dedup_key"]: row for row in await db_incidents.list_incidents(pool=pool)}
        assert by_key["status_checks:channel-lark:record:202fc272cfdd:lark_catchup"]["state"] == "resolved"
        assert "status_checks:channel-lark:::1797487088.8:pending:None:lark_catchup" not in by_key
        assert by_key["status_checks:channel-lark:record:fail99:lark_catchup"]["state"] == "open"
        assert by_key["status_checks:channel-lark:record:fail99:lark_catchup"]["severity"] == "error"

    asyncio.run(scenario())
