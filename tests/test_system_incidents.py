"""Unit tests for the built-in System Incidents Ledger (DB repo, reconciler, API, migration)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from looper.agents import api_v1, incident_recorder
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import incidents as incidents_domain
from looper.agents.v1_domains import status as status_domain
from looper.db import system_incidents as db_incidents
from looper.db.connection import PoolFencedError, PoolNotInitializedError
from looper.db.migrations import system_incidents as incidents_migration


class _FakeIncidentsPool:
    """In-memory stand-in for asyncpg pool implementing ``system_incidents`` queries."""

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

        if "SET state = 'acknowledged'" in sql:
            incident_id, ts, actor = args
            row = self.rows.get(incident_id)
            if row is None or row["state"] == "resolved":
                return None
            row["state"] = "acknowledged"
            row["acknowledged_at"] = row["acknowledged_at"] or ts
            row["acknowledged_by"] = actor or row["acknowledged_by"] or "operator"
            return dict(row)

        if "SET state = 'resolved'" in sql and "WHERE incident_id = $1" in sql:
            incident_id, ts, note = args
            row = self.rows.get(incident_id)
            if row is None:
                return None
            row["state"] = "resolved"
            row["resolved_at"] = row["resolved_at"] or ts
            if note is not None:
                row["resolution_note"] = note
            elif row["resolution_note"] is None:
                row["resolution_note"] = ""
            return dict(row)

        if sql.startswith("SELECT state FROM system_incidents WHERE incident_id = $1"):
            row = self.rows.get(args[0])
            return {"state": row["state"]} if row is not None else None

        if "FROM system_incidents WHERE dedup_key = $1 AND state <> 'resolved'" in sql:
            existing = next(
                (r for r in self.rows.values() if r["dedup_key"] == args[0] and r["state"] != "resolved"),
                None,
            )
            return dict(existing) if existing is not None else None

        if "WHERE state <> 'resolved'" in sql and "LIMIT 1" in sql:
            active = [r for r in self.rows.values() if r["state"] != "resolved"]
            if not active:
                return None
            active.sort(
                key=lambda r: (
                    0 if r["state"] == "open" else 1,
                    -r["last_seen_at"].timestamp(),
                    r["incident_id"],
                )
            )
            return dict(active[0])

        if "FROM system_incidents WHERE incident_id = $1" in sql:
            row = self.rows.get(args[0])
            return dict(row) if row is not None else None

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

        if "SELECT state, COUNT(*)::int AS cnt" in sql:
            counts: dict[str, int] = {}
            for row in self.rows.values():
                counts[row["state"]] = counts.get(row["state"], 0) + 1
            return [{"state": st, "cnt": cnt} for st, cnt in counts.items()]

        if sql.startswith("SELECT incident_id,") and "FROM system_incidents" in sql:
            items = list(self.rows.values())
            param_idx = 0
            if "state IN ('open', 'acknowledged')" in sql:
                items = [r for r in items if r["state"] in ("open", "acknowledged")]
            elif "state = $" in sql:
                want_state = args[param_idx]
                param_idx += 1
                items = [r for r in items if r["state"] == want_state]
            if "component = $" in sql:
                want_comp = args[param_idx]
                param_idx += 1
                items = [r for r in items if r["component"] == want_comp]
            limit = args[param_idx]
            order_map = {"open": 0, "acknowledged": 1, "resolved": 2}
            items.sort(
                key=lambda r: (
                    order_map.get(r["state"], 3),
                    -r["last_seen_at"].timestamp(),
                    r["incident_id"],
                )
            )
            return [dict(r) for r in items[:limit]]

        raise AssertionError(f"Unhandled fetch SQL: {sql}")


def test_schema_and_migration_define_system_incidents() -> None:
    schema_sql = (Path(__file__).resolve().parents[1] / "looper/db/schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS system_incidents" in schema_sql
    assert "idx_system_incidents_active_dedup" in schema_sql
    assert incidents_migration.name == "system_incidents"
    assert incidents_migration.order == incidents_migration.pending_order == 2750
    assert incidents_migration.fresh_ddl == ""


def test_migration_apply_and_pending_flow() -> None:
    executed: list[str] = []

    class _FakeConn:
        def __init__(self, *, has_marker: bool, has_table: bool) -> None:
            self.has_marker = has_marker
            self.has_table = has_table

        async def fetchval(self, sql: str, *args: Any) -> Any:
            if "schema_migrations" in sql:
                return self.has_marker
            if "to_regclass('system_incidents')" in sql:
                return self.has_table
            raise AssertionError(sql)

        async def execute(self, sql: str, *args: Any) -> None:
            executed.append(sql)
            if "CREATE TABLE IF NOT EXISTS system_incidents" in sql:
                self.has_table = True
            if "INSERT INTO schema_migrations" in sql:
                self.has_marker = True

    async def scenario() -> None:
        fresh = _FakeConn(has_marker=False, has_table=True)
        assert not await incidents_migration.pending(fresh)
        assert not await incidents_migration.apply(fresh, sql="", state="empty")

        upgrade = _FakeConn(has_marker=False, has_table=False)
        assert await incidents_migration.pending(upgrade)
        assert await incidents_migration.apply(upgrade, sql="", state="current")
        assert not await incidents_migration.pending(upgrade)
        assert not await incidents_migration.apply(upgrade, sql="", state="current")

    asyncio.run(scenario())
    assert any("CREATE TABLE IF NOT EXISTS system_incidents" in stmt for stmt in executed)


def test_repository_dedup_lifecycle_ordering_and_cap() -> None:
    pool = _FakeIncidentsPool()
    t0 = datetime(2026, 12, 16, 1, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=5)
    t2 = t0 + timedelta(minutes=10)
    t3 = t0 + timedelta(minutes=15)

    async def scenario() -> None:
        first = await db_incidents.record_or_bump_incident(
            dedup_key="status_checks:channel-lark:channel_down",
            source="status_checks",
            component="channel-lark",
            severity="error",
            summary="Channel down (5m)",
            detail_json={"minutes": 5},
            remediation="Restart channel",
            now=t0,
            pool=pool,
        )
        assert first["state"] == "open"
        assert first["occurrences"] == 1
        assert first["first_seen_at"] == t0

        # Duplicate bumps occurrences while preserving incident_id & first_seen_at.
        bumped = await db_incidents.record_or_bump_incident(
            dedup_key="status_checks:channel-lark:channel_down",
            source="status_checks",
            component="channel-lark",
            severity="error",
            summary="Channel down (10m)",
            detail_json={"minutes": 10},
            remediation="Restart channel",
            now=t1,
            pool=pool,
        )
        assert bumped["incident_id"] == first["incident_id"]
        assert bumped["occurrences"] == 2
        assert bumped["first_seen_at"] == t0
        assert bumped["last_seen_at"] == t1
        assert bumped["summary"] == "Channel down (10m)"

        # Acknowledge preserves state even if bumped again.
        acked = await db_incidents.acknowledge_incident(first["incident_id"], actor="alice", now=t1, pool=pool)
        assert acked is not None and acked["state"] == "acknowledged" and acked["acknowledged_by"] == "alice"

        bumped_acked = await db_incidents.record_or_bump_incident(
            dedup_key="status_checks:channel-lark:channel_down",
            source="status_checks",
            component="channel-lark",
            severity="error",
            summary="Channel down (15m)",
            now=t2,
            pool=pool,
        )
        assert bumped_acked["incident_id"] == first["incident_id"]
        assert bumped_acked["state"] == "acknowledged"
        assert bumped_acked["occurrences"] == 3

        # Second open incident appears ahead of acknowledged one in list_incidents.
        second = await db_incidents.record_or_bump_incident(
            dedup_key="status_checks:gateway:fail",
            source="status_checks",
            component="gateway",
            severity="critical",
            summary="Local gateway unavailable",
            now=t0,
            pool=pool,
        )

        # Auto-resolve missing keys resolves gateway but keeps channel-lark.
        resolved_rows = await db_incidents.auto_resolve_missing_incidents(
            "status_checks",
            ["status_checks:channel-lark:channel_down"],
            resolution_note="Recovered automatically",
            now=t2,
            pool=pool,
        )
        assert [r["incident_id"] for r in resolved_rows] == [second["incident_id"]]
        assert resolved_rows[0]["state"] == "resolved"

        # Acknowledging a resolved incident raises IncidentStateError.
        with pytest.raises(db_incidents.IncidentStateError):
            await db_incidents.acknowledge_incident(second["incident_id"], pool=pool)

        # Re-opening after resolution creates a brand new row without colliding.
        reopened = await db_incidents.record_or_bump_incident(
            dedup_key="status_checks:gateway:fail",
            source="status_checks",
            component="gateway",
            severity="error",
            summary="Local gateway unavailable again",
            now=t3,
            pool=pool,
        )
        assert reopened["incident_id"] != second["incident_id"]
        assert reopened["occurrences"] == 1
        assert reopened["state"] == "open"

        ordered = await db_incidents.list_incidents(limit=999, pool=pool)
        assert [r["state"] for r in ordered] == ["open", "acknowledged", "resolved"]

        active_only = await db_incidents.list_incidents(state="active", pool=pool)
        assert len(active_only) == 2

        by_comp = await db_incidents.list_incidents(component="gateway", pool=pool)
        assert len(by_comp) == 2

        summary = await db_incidents.summarize_incidents(pool=pool)
        assert summary["open"] == 1
        assert summary["acknowledged"] == 1
        assert summary["resolved"] == 1
        assert summary["active"] == 2
        assert summary["latest_active"]["incident_id"] == reopened["incident_id"]

        # Hard limit cap <= 200.
        for idx in range(215):
            await db_incidents.record_or_bump_incident(
                dedup_key=f"bulk:comp-{idx}:warn",
                source="bulk",
                component=f"comp-{idx}",
                severity="warn",
                summary=f"Bulk warning {idx}",
                now=t3,
                pool=pool,
            )
        capped = await db_incidents.list_incidents(limit=500, pool=pool)
        assert len(capped) == db_incidents.MAX_LIST_LIMIT == 200

    asyncio.run(scenario())


def test_reconciler_normalizes_redacts_protects_pending_and_auto_resolves() -> None:
    pool = _FakeIncidentsPool()

    async def scenario() -> None:
        first_pass = await incident_recorder.reconcile_status_checks(
            [
                {
                    "id": "channel_down:channel-lark",
                    "label": "Channel channel-lark",
                    "status": "fail",
                    "detail": "Down for 15 minutes with token=sk-secret-value-1234567890",
                    "fix": "Check channel credentials",
                },
                {
                    "id": "process_confinement",
                    "label": "Process confinement",
                    "status": "fail",
                    "detail": "Host cannot enforce process confinement",
                    "fix": "Run looper doctor",
                },
                {
                    "id": "gateway",
                    "label": "Local gateway",
                    "status": "warn",
                    "detail": "auth_failures=2 since startup",
                    "fix": "Check client credentials",
                },
                {
                    "id": "database",
                    "label": "PostgreSQL",
                    "status": "ok",
                    "detail": "connected",
                    "fix": "",
                },
            ],
            pool=pool,
        )
        assert first_pass == {"recorded": 3, "resolved": 0, "skipped": False}

        all_rows = await db_incidents.list_incidents(pool=pool)
        by_key = {row["dedup_key"]: row for row in all_rows}
        assert set(by_key) == {
            "status_checks:channel-lark:channel_down",
            "status_checks:process_confinement:fail",
            "status_checks:gateway:warn",
        }
        assert by_key["status_checks:process_confinement:fail"]["severity"] == "critical"
        assert by_key["status_checks:channel-lark:channel_down"]["severity"] == "error"
        assert by_key["status_checks:gateway:warn"]["severity"] == "warn"
        assert "sk-secret-value-1234567890" not in by_key["status_checks:channel-lark:channel_down"]["summary"]
        assert "sk-secret-value-1234567890" not in by_key["status_checks:channel-lark:channel_down"]["detail_json"]
        parsed_detail = json.loads(by_key["status_checks:gateway:warn"]["detail_json"])
        assert parsed_detail["check_id"] == "gateway"

        # Second pass: channel-lark is pending (protected from auto-resolve), process_confinement recovers, gateway stays warn.
        second_pass = await incident_recorder.reconcile_status_checks(
            [
                {
                    "id": "channel_down:channel-lark",
                    "label": "Channel channel-lark",
                    "status": "pending",
                    "detail": "checking",
                    "fix": "",
                },
                {
                    "id": "process_confinement",
                    "label": "Process confinement",
                    "status": "ok",
                    "detail": "ok",
                    "fix": "",
                },
                {
                    "id": "gateway",
                    "label": "Local gateway",
                    "status": "warn",
                    "detail": "auth_failures=3 since startup",
                    "fix": "Check client credentials",
                },
            ],
            pool=pool,
        )
        assert second_pass == {"recorded": 1, "resolved": 1, "skipped": False}
        refreshed = {row["dedup_key"]: row for row in await db_incidents.list_incidents(pool=pool)}
        assert refreshed["status_checks:process_confinement:fail"]["state"] == "resolved"
        assert refreshed["status_checks:channel-lark:channel_down"]["state"] == "open"
        assert refreshed["status_checks:gateway:warn"]["occurrences"] == 2

    asyncio.run(scenario())


def test_reconciler_and_repo_skip_bump_when_unchanged() -> None:
    pool = _FakeIncidentsPool()
    t0 = datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=2)
    t2 = t0 + timedelta(minutes=4)

    async def scenario() -> None:
        first = await db_incidents.record_or_bump_incident(
            dedup_key="status_checks:gateway:warn",
            source="status_checks",
            component="gateway",
            severity="warn",
            summary="Local gateway: auth_failures=1",
            detail_json='{"detail":"auth_failures=1"}',
            remediation="Check client credentials",
            now=t0,
            bump_unchanged=False,
            pool=pool,
        )
        assert first["occurrences"] == 1
        assert first["last_seen_at"] == t0

        # Identical payload with bump_unchanged=False performs zero mutation.
        same = await db_incidents.record_or_bump_incident(
            dedup_key="status_checks:gateway:warn",
            source="status_checks",
            component="gateway",
            severity="warn",
            summary="Local gateway: auth_failures=1",
            detail_json='{"detail":"auth_failures=1"}',
            remediation="Check client credentials",
            now=t1,
            bump_unchanged=False,
            pool=pool,
        )
        assert same["incident_id"] == first["incident_id"]
        assert same["occurrences"] == 1
        assert same["last_seen_at"] == t0

        # Changed summary bumps occurrences and advances last_seen_at.
        changed = await db_incidents.record_or_bump_incident(
            dedup_key="status_checks:gateway:warn",
            source="status_checks",
            component="gateway",
            severity="warn",
            summary="Local gateway: auth_failures=2",
            detail_json='{"detail":"auth_failures=2"}',
            remediation="Check client credentials",
            now=t2,
            bump_unchanged=False,
            pool=pool,
        )
        assert changed["incident_id"] == first["incident_id"]
        assert changed["occurrences"] == 2
        assert changed["last_seen_at"] == t2

        # End-to-end reconciler: two identical failing snapshots keep occurrences and last_seen_at stable.
        pool2 = _FakeIncidentsPool()
        check = {
            "id": "channel_down:channel-lark",
            "label": "Channel channel-lark",
            "status": "fail",
            "detail": "Disconnected",
            "fix": "Check network",
        }
        await incident_recorder.reconcile_status_checks([check], pool=pool2)
        after_first = (await db_incidents.list_incidents(pool=pool2))[0]
        assert after_first["occurrences"] == 1

        await incident_recorder.reconcile_status_checks([check], pool=pool2)
        after_second = (await db_incidents.list_incidents(pool=pool2))[0]
        assert after_second["occurrences"] == 1
        assert after_second["last_seen_at"] == after_first["last_seen_at"]

        # Changing check detail bumps occurrences to 2.
        await incident_recorder.reconcile_status_checks([{**check, "detail": "Still disconnected (5m)"}], pool=pool2)
        after_third = (await db_incidents.list_incidents(pool=pool2))[0]
        assert after_third["occurrences"] == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "exc",
    [
        PoolNotInitializedError("no pool"),
        PoolFencedError("fenced"),
        asyncpg.ReadOnlySQLTransactionError("read-only"),
        RuntimeError("unexpected db failure"),
    ],
)
def test_reconciler_is_safe_when_db_unavailable_or_read_only(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> None:
    async def boom(**_kwargs: Any) -> dict[str, Any]:
        raise exc

    monkeypatch.setattr(db_incidents, "record_or_bump_incident", boom)
    outcome = asyncio.run(
        incident_recorder.reconcile_status_checks(
            [{"id": "gateway", "label": "Local gateway", "status": "fail", "detail": "down", "fix": ""}]
        )
    )
    assert outcome == {"recorded": 0, "resolved": 0, "skipped": True}


def test_reconciler_respects_timeout_without_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stall(**_kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(5)
        return {}

    monkeypatch.setattr(db_incidents, "record_or_bump_incident", stall)
    outcome = asyncio.run(
        incident_recorder.reconcile_status_checks(
            [{"id": "gateway", "label": "Local gateway", "status": "fail", "detail": "down", "fix": ""}],
            timeout_seconds=0.05,
        )
    )
    assert outcome == {"recorded": 0, "resolved": 0, "skipped": True}


def test_v1_incidents_operations_and_status_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = _FakeIncidentsPool()
    monkeypatch.setattr(db_incidents, "get_pool", lambda: pool)

    expected_ops = {
        "incidents.list": "/api/v1/incidents/list",
        "incidents.summary": "/api/v1/incidents/summary",
        "incidents.acknowledge": "/api/v1/incidents/acknowledge",
        "incidents.resolve": "/api/v1/incidents/resolve",
    }
    for op_id, path in expected_ops.items():
        op = api_v1.find("POST", path)
        assert op is not None and op.operation_id == op_id

    async def scenario() -> None:
        # system.status reconciles checks into the incidents ledger automatically.
        class _FakeServer:
            async def _status_result(self, _headers: Any) -> dict[str, Any]:
                return {
                    "status": "running",
                    "agents": {},
                    "tasks": {"total": 0, "running": 0, "completed": 0},
                    "channels": {"web": {"channel": "web", "healthy": True, "active_sse_streams": 0}},
                    "checks": [
                        {
                            "id": "channel_down:channel-telegram",
                            "label": "Channel channel-telegram",
                            "status": "fail",
                            "detail": "Disconnected",
                            "fix": "Verify bot token",
                        }
                    ],
                    "can_sign_out": True,
                }

        status_op = api_v1.find("POST", "/api/v1/system/status")
        assert status_op is not None
        status_payload = await status_domain.run(_FakeServer(), status_op, {}, api_v1.OPERATOR, {})
        assert status_payload["status"] == "running"

        list_op = api_v1.find("POST", "/api/v1/incidents/list")
        summary_op = api_v1.find("POST", "/api/v1/incidents/summary")
        ack_op = api_v1.find("POST", "/api/v1/incidents/acknowledge")
        resolve_op = api_v1.find("POST", "/api/v1/incidents/resolve")
        assert list_op and summary_op and ack_op and resolve_op

        listed = await incidents_domain.run(None, list_op, {}, api_v1.OPERATOR, {})
        assert api_v1.validate_arguments(list_op.result, listed) == listed
        assert len(listed["incidents"]) == 1
        inc = listed["incidents"][0]
        assert inc["component"] == "channel-telegram"
        assert inc["state"] == "open"
        assert listed["summary"]["active"] == 1

        summary = await incidents_domain.run(None, summary_op, {}, api_v1.OPERATOR, {})
        assert api_v1.validate_arguments(summary_op.result, summary) == summary
        assert summary["open"] == 1 and summary["active"] == 1

        acked = await incidents_domain.run(
            None, ack_op, {"incident_id": inc["incident_id"], "actor": "oncall"}, api_v1.OPERATOR, {}
        )
        assert api_v1.validate_arguments(ack_op.result, acked) == acked
        assert acked["incident"]["state"] == "acknowledged"
        assert acked["incident"]["acknowledged_by"] == "oncall"

        resolved = await incidents_domain.run(
            None, resolve_op, {"incident_id": inc["incident_id"], "note": "Token rotated"}, api_v1.OPERATOR, {}
        )
        assert api_v1.validate_arguments(resolve_op.result, resolved) == resolved
        assert resolved["incident"]["state"] == "resolved"
        assert resolved["incident"]["resolution_note"] == "Token rotated"

        # Acknowledging resolved returns 409 CONFLICT.
        with pytest.raises(PublicOpError) as conflict_err:
            await incidents_domain.run(None, ack_op, {"incident_id": inc["incident_id"]}, api_v1.OPERATOR, {})
        assert conflict_err.value.code is ErrorCode.CONFLICT

        # Missing incident returns 404 NOT_FOUND.
        with pytest.raises(PublicOpError) as not_found_err:
            await incidents_domain.run(None, resolve_op, {"incident_id": "inc-doesnotexist"}, api_v1.OPERATOR, {})
        assert not_found_err.value.code is ErrorCode.NOT_FOUND

    asyncio.run(scenario())


def test_resolving_lark_catchup_fail_incident_writes_delivery_ack_to_prevent_resurrection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents import attention
    from looper.db import attention_acks as db_acks

    pool = _FakeIncidentsPool()
    monkeypatch.setattr(db_incidents, "get_pool", lambda: pool)
    acked_rows: list[dict[str, Any]] = []

    async def fake_upsert(rows: list[dict[str, Any]], *, db: Any = None) -> None:
        acked_rows.extend(rows)

    async def fake_active(*, kinds: Any = None, db: Any = None) -> list[dict[str, Any]]:
        return list(acked_rows)

    monkeypatch.setattr(db_acks, "upsert", fake_upsert)
    monkeypatch.setattr(db_acks, "active", fake_active)

    check = {
        "id": "lark_catchup:channel-lark:record:fail42",
        "label": "Lark catch-up dropped (permission)",
        "status": "fail",
        "detail": "Ops Group: an unknown number of messages not handled, 2026-12-16T00:00:00+00:00 – 2026-12-16T00:05:00+00:00; failure (permission)",
        "fix": "Forward any you still need to Looper, then acknowledge this item in Needs you.",
    }

    async def scenario() -> None:
        await incident_recorder.reconcile_status_checks([check], pool=pool)
        active = await db_incidents.list_incidents(state="active", pool=pool)
        assert len(active) == 1
        inc = active[0]

        resolve_op = api_v1.find("POST", "/api/v1/incidents/resolve")
        assert resolve_op is not None
        res = await incidents_domain.run(
            None, resolve_op, {"incident_id": inc["incident_id"], "note": "checked"}, api_v1.OPERATOR, {}
        )
        assert res["incident"]["state"] == "resolved"
        assert len(acked_rows) == 1
        assert acked_rows[0]["item_key"] == check["id"]
        assert acked_rows[0]["kind"] == "deliveries"

        # Next status poll settles the catch-up check to ok, so reconciliation does NOT reopen it.
        settled = await attention.settle_catchup_checks([check])
        assert settled[0]["status"] == "ok"
        reconciled = await incident_recorder.reconcile_status_checks(settled, pool=pool)
        assert reconciled["recorded"] == 0
        assert await db_incidents.list_incidents(state="active", pool=pool) == []

    asyncio.run(scenario())
