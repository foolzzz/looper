"""Tests for Digital Employee DE-4: migration 2730, inter-employee collaboration,
quiet HEARTBEAT_OK ledger patrol, host connector credential vault, Rule of Three
detector, and operator v1 API domain (no live database required).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from looper.agents import (
    api_v1,
    connector_vault,
    employee_collab,
    ledger_heartbeat,
    mobile_auth,
    rule_of_three,
)
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, OpError, PublicOpError
from looper.agents.v1_domains import employee_collab as v1_collab
from looper.db import employee_collab_and_connectors as db_collab
from looper.db import inbound_bus_and_learning as db_inbound
from looper.db import migrations
from looper.db.migrations import employee_collab_and_connectors as migration_2730


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 1. Migration 2730 & DB Layer
# ---------------------------------------------------------------------------


def test_migration_2730_registered_and_metadata_valid():
    discovered = migrations.discover()
    by_name = {m.name: m for m in discovered}
    assert "employee_collab_and_connectors" in by_name
    mig = by_name["employee_collab_and_connectors"]
    assert mig.order == 2730
    assert mig.pending_order == 2730
    assert "CREATE TABLE IF NOT EXISTS employee_collab_requests" in mig.fresh_ddl
    assert "CREATE TABLE IF NOT EXISTS host_connector_credentials" in mig.fresh_ddl
    assert "CREATE TABLE IF NOT EXISTS ledger_heartbeat_runs" in mig.fresh_ddl
    assert "DROP TABLE IF EXISTS ledger_heartbeat_runs" in mig.rollback_ddl
    assert "DROP TABLE IF EXISTS host_connector_credentials" in mig.rollback_ddl
    assert "DROP TABLE IF EXISTS employee_collab_requests" in mig.rollback_ddl

    # Ordered strictly after 2720 (inbound_bus_and_learning).
    assert discovered.index(by_name["inbound_bus_and_learning"]) < discovered.index(mig)


def test_migration_2730_pending_and_apply_idempotent():
    class _FakeConn:
        def __init__(self) -> None:
            self.applied_names: set[str] = set()
            self.tables: set[str] = set()
            self.executed: list[str] = []

        async def fetchval(self, sql: str, *args):
            if "FROM schema_migrations" in sql:
                return args[0] in self.applied_names
            if "to_regclass" in sql:
                return args[0] in self.tables
            raise AssertionError(f"unexpected fetchval: {sql}")

        async def execute(self, sql: str, *args):
            self.executed.append(sql)
            if "CREATE TABLE IF NOT EXISTS employee_collab_requests" in sql:
                self.tables.add("employee_collab_requests")
            elif "CREATE TABLE IF NOT EXISTS host_connector_credentials" in sql:
                self.tables.add("host_connector_credentials")
            elif "CREATE TABLE IF NOT EXISTS ledger_heartbeat_runs" in sql:
                self.tables.add("ledger_heartbeat_runs")
            elif "INSERT INTO schema_migrations" in sql:
                self.applied_names.add(args[0])

    conn = _FakeConn()
    assert _run(migration_2730.pending(conn)) is True
    assert _run(migration_2730.apply(conn, sql="", state="")) is True
    assert _run(migration_2730.pending(conn)) is False
    assert _run(migration_2730.apply(conn, sql="", state="")) is False
    assert conn.tables == {
        "employee_collab_requests",
        "host_connector_credentials",
        "ledger_heartbeat_runs",
    }


def test_db_module_never_imports_agents():
    source = Path(db_collab.__file__).read_text(encoding="utf-8")
    assert "looper.agents" not in source
    assert "from ..agents" not in source


# ---------------------------------------------------------------------------
# 2. Typed Inter-Employee Collaboration Protocol
# ---------------------------------------------------------------------------


def test_intersect_employee_capabilities_is_monotonic():
    from_caps = ["chat", "tasks.read", "files.read", "github.comment"]
    to_caps = ["tasks.read", "files.read", "shell.exec"]
    result = employee_collab.intersect_employee_capabilities(from_caps, to_caps)
    assert result == frozenset({"tasks.read", "files.read"})
    assert result <= frozenset(from_caps)
    assert result <= frozenset(to_caps)

    # Wildcard never escalates beyond explicit capabilities.
    assert employee_collab.intersect_employee_capabilities(["*"], ["chat", "vault.read"]) == frozenset(
        {"chat", "vault.read"}
    )
    assert employee_collab.intersect_employee_capabilities(["*"], ["*"]) == frozenset()
    assert employee_collab.intersect_employee_capabilities([], ["chat"]) == frozenset()
    with pytest.raises(employee_collab.CollabError):
        employee_collab.intersect_employee_capabilities("chat", ["chat"])


def test_question_hop_depth_guard_and_self_question_refused():
    # hop_depth 0, 1, 2 allowed
    for depth in (0, 1, 2):
        prepared = employee_collab.prepare_collab_request(
            from_manager_id="mgr-triage",
            to_manager_id="mgr-sec",
            collab_kind="question",
            caller_tier="manager",
            hop_depth=depth,
            subject="Is endpoint rate limited?",
            from_capabilities=["chat", "files.read", "tasks.create"],
            to_capabilities=["chat", "files.read"],
        )
        assert prepared.initial_state == employee_collab.CollabState.OPEN
        assert prepared.wakes_target is True
        assert prepared.hop_depth == depth
        assert prepared.effective_capabilities == ("chat", "files.read")

    # hop_depth > 2 rejected
    with pytest.raises(employee_collab.CollabError, match="hop_depth"):
        employee_collab.prepare_collab_request(
            from_manager_id="mgr-triage",
            to_manager_id="mgr-sec",
            collab_kind="question",
            caller_tier="manager",
            hop_depth=3,
            subject="Looping question",
        )

    # self-question rejected
    with pytest.raises(employee_collab.CollabError, match="self-question"):
        employee_collab.prepare_collab_request(
            from_manager_id="mgr-ops",
            to_manager_id="mgr-ops",
            collab_kind="question",
            caller_tier="manager",
            hop_depth=0,
            subject="Talking to myself",
        )


def test_handoff_strictly_refuses_worker_tier_with_forbidden():
    with pytest.raises(OpError) as exc_info:
        employee_collab.prepare_collab_request(
            from_manager_id="mgr-dev",
            to_manager_id="mgr-release",
            collab_kind="handoff",
            caller_tier="worker",
            subject="Unauthorized re-delegation",
        )
    assert isinstance(exc_info.value, PublicOpError)
    assert exc_info.value.code == ErrorCode.FORBIDDEN

    # operator, manager, planner tiers are allowed
    for tier in ("operator", "manager", "planner"):
        prepared = employee_collab.prepare_collab_request(
            from_manager_id="mgr-dev",
            to_manager_id="mgr-release",
            collab_kind="handoff",
            caller_tier=tier,
            subject="Hand off release cut",
        )
        assert prepared.initial_state == employee_collab.CollabState.OPEN
        assert prepared.wakes_target is True


def test_status_logs_without_waking_target_llm():
    prepared = employee_collab.prepare_collab_request(
        from_manager_id="mgr-ci",
        to_manager_id="mgr-dev",
        collab_kind="status",
        caller_tier="worker",
        subject="Nightly build green",
        payload={"build": 104},
    )
    assert prepared.initial_state == employee_collab.CollabState.LOGGED
    assert prepared.wakes_target is False


# ---------------------------------------------------------------------------
# 3. Quiet HEARTBEAT_OK Work-Ledger Patrol
# ---------------------------------------------------------------------------


def test_ledger_heartbeat_returns_quiet_heartbeat_ok_when_no_overdue_items():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    entries = [
        {
            "id": "L-0001",
            "owner": "manager:ops",
            "title": "Fresh open work",
            "status": "open",
            "updated_at": (now - timedelta(hours=4)).isoformat(),
        },
        {
            "id": "L-0002",
            "owner": "manager:ops",
            "title": "Future deadline",
            "status": "waiting_external",
            "due_at": (now + timedelta(hours=12)).isoformat(),
            "updated_at": (now - timedelta(hours=48)).isoformat(),
        },
        {
            "id": "L-0003",
            "owner": "manager:dev",
            "title": "Already finished old item",
            "status": "done",
            "updated_at": (now - timedelta(hours=200)).isoformat(),
        },
    ]
    res = ledger_heartbeat.evaluate_ledger_heartbeat(entries, now=now, sla_hours=24)
    assert res.outcome == ledger_heartbeat.HeartbeatOutcome.HEARTBEAT_OK
    assert res.notify is False
    assert res.scanned_count == 2
    assert res.due_count == 0
    assert res.escalated_count == 0
    assert res.escalated == ()


def test_ledger_heartbeat_escalates_and_sorts_by_severity_and_age():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    entries = [
        {
            "id": "L-0010",
            "manager_id": "mgr-a",
            "title": "Slightly overdue open item",
            "status": "open",
            "updated_at": (now - timedelta(hours=26)).isoformat(),
        },
        {
            "id": "L-0011",
            "manager_id": "mgr-b",
            "title": "Waiting on external vendor",
            "status": "waiting_external",
            "due_at": (now - timedelta(hours=8)).isoformat(),
            "updated_at": (now - timedelta(hours=36)).isoformat(),
        },
        {
            "id": "L-0012",
            "manager_id": "mgr-c",
            "title": "Blocked deployment past SLA",
            "status": "blocked",
            "due_at": (now - timedelta(hours=30)).isoformat(),
            "updated_at": (now - timedelta(hours=72)).isoformat(),
        },
        {
            "id": "L-0013",
            "manager_id": "mgr-d",
            "title": "Cancelled item should be skipped",
            "status": "cancelled",
            "due_at": (now - timedelta(hours=90)).isoformat(),
        },
    ]
    res = ledger_heartbeat.evaluate_ledger_heartbeat(entries, now=now, sla_hours=24)
    assert res.outcome == ledger_heartbeat.HeartbeatOutcome.ESCALATED
    assert res.notify is True
    assert res.scanned_count == 3
    assert res.due_count == 3
    assert res.escalated_count == 3
    assert [item.item_id for item in res.escalated] == ["L-0012", "L-0011", "L-0010"]
    assert res.escalated[0].severity == "critical"
    assert res.escalated[0].breach_reason == "past_due_at"
    assert res.escalated[1].severity == "medium"
    assert res.escalated[2].severity == "low"
    assert res.escalated[2].breach_reason == "sla_breached"


# ---------------------------------------------------------------------------
# 4. Host-Managed Connector Credential Vault
# ---------------------------------------------------------------------------


def test_connector_vault_encrypt_decrypt_and_safe_hints():
    raw = "whsec_abcdef123456789"
    hint = connector_vault.make_secret_hint(raw)
    assert hint == "whsec_ab…89"
    assert hint != raw

    assert connector_vault.make_secret_hint("tiny") == "****"
    assert connector_vault.make_secret_hint("abcdefgh") == "ab…gh"
    assert connector_vault.make_secret_hint("tokensecretvalue99") == "toke…99"

    ct = connector_vault.encrypt_secret(raw, host_key="host-master-key")
    assert raw not in ct
    assert connector_vault.decrypt_secret(ct, host_key="host-master-key") == raw
    with pytest.raises(connector_vault.ConnectorVaultError):
        connector_vault.decrypt_secret(ct, host_key="wrong-key")


def test_connector_vault_authorize_fail_closed_gate():
    cred_allow = {
        "credential_id": "cred-1",
        "connector_kind": "github",
        "display_name": "GH Bot",
        "allowed_managers": ["mgr-ops", "mgr-dev"],
        "action_policy": "allow",
    }
    assert connector_vault.authorize_connector_action(cred_allow, "mgr-ops")[0] == "allow"
    assert connector_vault.authorize_connector_action(cred_allow, "mgr-unlisted")[0] == "deny"
    assert connector_vault.authorize_connector_action(cred_allow, "")[0] == "deny"

    cred_ask = {**cred_allow, "action_policy": "ask"}
    assert connector_vault.authorize_connector_action(cred_ask, "mgr-ops")[0] == "ask"

    cred_off = {**cred_allow, "action_policy": "off"}
    assert connector_vault.authorize_connector_action(cred_off, "mgr-ops")[0] == "deny"

    # Wildcard never grants implicit access; empty allowlist fails closed.
    cred_wildcard = {**cred_allow, "allowed_managers": ["*"]}
    assert connector_vault.authorize_connector_action(cred_wildcard, "mgr-ops")[0] == "deny"
    cred_empty = {**cred_allow, "allowed_managers": []}
    assert connector_vault.authorize_connector_action(cred_empty, "mgr-ops")[0] == "deny"


def test_sanitize_credential_view_strips_all_secret_fields():
    dirty = {
        "credential_id": "cred-1",
        "connector_kind": "webhook",
        "display_name": "Alerts",
        "secret": "whsec_super_secret_value_1234",
        "raw_secret": "whsec_super_secret_value_1234",
        "secret_ciphertext": "fernet:v1:encryptedblob",
        "secret_digest": "sha256:abcd",
        "secret_hint": "whsec_su…34",
        "allowed_managers": ["mgr-ops"],
        "action_policy": "ask",
        "rotated_at": "2026-12-15T00:00:00Z",
        "created_at": "2026-12-15T00:00:00Z",
    }
    clean = connector_vault.sanitize_credential_view(dirty)
    serialized = json.dumps(clean)
    assert "secret_ciphertext" not in clean
    assert "raw_secret" not in clean
    assert "whsec_super_secret_value_1234" not in serialized
    assert "encryptedblob" not in serialized
    assert clean["secret_hint"] == "whsec_su…34"


# ---------------------------------------------------------------------------
# 5. Cursor "Rule of Three" Repeat-Correction Detector
# ---------------------------------------------------------------------------


def test_rule_of_three_groups_normalized_corrections_and_flags_promotion():
    proposals = [
        {
            "proposal_id": "lp-1",
            "manager_id": "mgr-ops",
            "target_kind": "playbook",
            "target_ref": "Incident_Triage",
            "title": "Check timeout logs first",
            "status": "applied",
            "updated_at": "2026-12-10T01:00:00Z",
        },
        {
            "proposal_id": "lp-2",
            "manager_id": "mgr-ops",
            "target_kind": "playbook",
            "target_ref": "incident-triage",
            "title": "Include upstream latency check",
            "status": "pending",
            "updated_at": "2026-12-12T01:00:00Z",
        },
        {
            "proposal_id": "lp-3",
            "manager_id": "mgr-ops",
            "target_kind": "playbook",
            "target_ref": "incident triage",
            "title": "Verify dependency circuit breaker",
            "status": "rejected",
            "updated_at": "2026-12-14T01:00:00Z",
        },
        # Only 2 occurrences -> must NOT be returned at threshold=3
        {
            "proposal_id": "lp-4",
            "manager_id": "mgr-ops",
            "target_kind": "knowledge_note",
            "target_ref": "notes/deploy.md",
            "title": "Deploy note 1",
            "status": "pending",
        },
        {
            "proposal_id": "lp-5",
            "manager_id": "mgr-ops",
            "target_kind": "knowledge_note",
            "target_ref": "notes/deploy.md",
            "title": "Deploy note 2",
            "status": "applied",
        },
    ]
    candidates = rule_of_three.detect_rule_of_three(proposals, threshold=3)
    assert len(candidates) == 1
    cand = candidates[0]
    assert cand.manager_id == "mgr-ops"
    assert cand.target_kind == "playbook"
    assert cand.normalized_tag == "incident-triage"
    assert cand.count == 3
    assert cand.recommendation == "promote_to_deterministic_rule"
    assert cand.status_breakdown == {"applied": 1, "pending": 1, "rejected": 1}
    assert cand.proposal_ids == ("lp-1", "lp-2", "lp-3")
    assert cand.latest_updated_at == "2026-12-14T01:00:00Z"

    with pytest.raises(ValueError):
        rule_of_three.detect_rule_of_three(proposals, threshold=0)


# ---------------------------------------------------------------------------
# 6. Operator v1 API Domain, Frozen Contracts & End-to-End Flow (Mocked DB)
# ---------------------------------------------------------------------------


def test_v1_operations_contracts_and_mobile_read_only_gate():
    expected_ops = {
        "employee_collab.send": "write",
        "employee_collab.list": "read",
        "employee_collab.respond": "write",
        "connector_vault.list": "read",
        "connector_vault.upsert": "write",
        "connector_vault.delete": "write",
        "connector_vault.authorize": "read",
        "ledger_heartbeat.run": "write",
        "ledger_heartbeat.history": "read",
        "learning_proposals.rule_of_three": "read",
    }
    by_id = {op.operation_id: op for op in api_v1.operations()}
    for op_id, expected_risk in expected_ops.items():
        assert op_id in by_id, op_id
        op = by_id[op_id]
        assert op.operator_only is True
        assert op.level == ActionLevel.INSIDE
        assert op.risk == expected_risk
        assert 0 < len(op.summary) <= 120
        assert op.description.startswith(op.summary.rstrip("…"))
        assert op.request["additionalProperties"] is False
        assert op.result["additionalProperties"] is False

        if expected_risk == "write":
            assert mobile_auth.is_read_only_allowed(op) is False, op_id
        else:
            assert mobile_auth.is_read_only_allowed(op) is True, op_id

    # Verify connector vault schemas never include raw secrets or ciphertext.
    cred_props = set(v1_collab.HOST_CONNECTOR_CREDENTIAL_VIEW["properties"])
    assert "secret" not in cred_props
    assert "secret_ciphertext" not in cred_props


def test_v1_domain_end_to_end_with_in_memory_store(monkeypatch):
    collab_rows: dict[str, dict[str, Any]] = {}
    cred_rows: dict[str, dict[str, Any]] = {}
    heartbeat_rows: list[dict[str, Any]] = []
    proposal_rows: list[dict[str, Any]] = [
        {
            "proposal_id": f"lp-{idx}",
            "manager_id": "mgr-ops",
            "target_kind": "routing_rule",
            "target_ref": "ci-flake",
            "title": f"Ignore flake #{idx}",
            "status": status,
            "updated_at": f"2026-12-1{idx}T00:00:00Z",
        }
        for idx, status in enumerate(("pending", "applied", "rejected"), start=1)
    ]

    async def _create_collab(**kwargs):
        cid = kwargs.get("collab_id") or f"col-{len(collab_rows) + 1}"
        row = {
            "collab_id": cid,
            "from_manager_id": kwargs["from_manager_id"],
            "to_manager_id": kwargs["to_manager_id"],
            "collab_kind": kwargs["collab_kind"],
            "caller_tier": kwargs["caller_tier"],
            "hop_depth": kwargs["hop_depth"],
            "subject": kwargs["subject"],
            "payload": dict(kwargs.get("payload") or {}),
            "effective_capabilities": list(kwargs.get("effective_capabilities") or ()),
            "state": kwargs["state"],
            "response_text": kwargs.get("response_text", ""),
            "created_at": "2026-12-15T00:00:00Z",
            "updated_at": "2026-12-15T00:00:00Z",
        }
        collab_rows[cid] = row
        return dict(row)

    async def _get_collab(cid, **kwargs):
        row = collab_rows.get(cid)
        return dict(row) if row is not None else None

    async def _list_collab(manager_id=None, **kwargs):
        return [
            dict(r)
            for r in collab_rows.values()
            if manager_id is None or r["from_manager_id"] == manager_id or r["to_manager_id"] == manager_id
        ]

    async def _update_collab(cid, *, state, response_text="", **kwargs):
        if cid not in collab_rows:
            return None
        collab_rows[cid]["state"] = state
        collab_rows[cid]["response_text"] = response_text
        return dict(collab_rows[cid])

    async def _upsert_cred(**kwargs):
        cid = kwargs.get("credential_id") or f"cred-{len(cred_rows) + 1}"
        full_row = {
            "credential_id": cid,
            "connector_kind": kwargs["connector_kind"],
            "display_name": kwargs["display_name"],
            "secret_digest": kwargs["secret_digest"],
            "secret_ciphertext": kwargs["secret_ciphertext"],
            "secret_hint": kwargs["secret_hint"],
            "allowed_managers": list(kwargs.get("allowed_managers") or ()),
            "action_policy": kwargs["action_policy"],
            "rotated_at": "2026-12-15T00:00:00Z",
            "created_at": "2026-12-15T00:00:00Z",
        }
        cred_rows[cid] = full_row
        return {k: v for k, v in full_row.items() if k != "secret_ciphertext"}

    async def _get_cred(cid, *, include_secret=False, **kwargs):
        row = cred_rows.get(cid)
        if row is None:
            return None
        return dict(row) if include_secret else {k: v for k, v in row.items() if k != "secret_ciphertext"}

    async def _list_creds(**kwargs):
        return [
            {k: v for k, v in row.items() if k != "secret_ciphertext"}
            for row in cred_rows.values()
        ]

    async def _delete_cred(cid, **kwargs):
        row = cred_rows.pop(cid, None)
        if row is None:
            return None
        return {k: v for k, v in row.items() if k != "secret_ciphertext"}

    async def _record_hb(**kwargs):
        row = {
            "run_id": f"hb-{len(heartbeat_rows) + 1}",
            "manager_id": kwargs.get("manager_id"),
            "checked_at": "2026-12-15T12:00:00+00:00",
            "due_count": kwargs["due_count"],
            "escalated_count": kwargs["escalated_count"],
            "outcome": kwargs["outcome"],
            "details": dict(kwargs.get("details") or {}),
        }
        heartbeat_rows.append(row)
        return dict(row)

    async def _list_hb(manager_id=None, **kwargs):
        return [dict(r) for r in reversed(heartbeat_rows)]

    async def _list_proposals(*args, **kwargs):
        return list(proposal_rows)

    monkeypatch.setattr(db_collab, "create_collab_request", _create_collab)
    monkeypatch.setattr(db_collab, "get_collab_request", _get_collab)
    monkeypatch.setattr(db_collab, "list_collab_requests", _list_collab)
    monkeypatch.setattr(db_collab, "update_collab_response", _update_collab)
    monkeypatch.setattr(db_collab, "upsert_connector_credential", _upsert_cred)
    monkeypatch.setattr(db_collab, "get_connector_credential", _get_cred)
    monkeypatch.setattr(db_collab, "list_connector_credentials", _list_creds)
    monkeypatch.setattr(db_collab, "delete_connector_credential", _delete_cred)
    monkeypatch.setattr(db_collab, "record_ledger_heartbeat_run", _record_hb)
    monkeypatch.setattr(db_collab, "list_ledger_heartbeat_runs", _list_hb)
    monkeypatch.setattr(db_inbound, "list_learning_proposals", _list_proposals)

    ops = {op.operation_id: op for op in v1_collab.OPERATIONS}

    # 1. Worker handoff -> 403 FORBIDDEN
    with pytest.raises(PublicOpError) as forbidden_exc:
        _run(
            v1_collab.run(
                None,
                ops["employee_collab.send"],
                {
                    "from_manager_id": "mgr-a",
                    "to_manager_id": "mgr-b",
                    "collab_kind": "handoff",
                    "caller_tier": "worker",
                    "subject": "Illegal handoff",
                },
                api_v1.OPERATOR,
                {},
            )
        )
    assert forbidden_exc.value.code == ErrorCode.FORBIDDEN

    # 2. Valid question -> respond -> duplicate respond fails with 409 CONFLICT
    sent = _run(
        v1_collab.run(
            None,
            ops["employee_collab.send"],
            {
                "from_manager_id": "mgr-a",
                "to_manager_id": "mgr-b",
                "collab_kind": "question",
                "caller_tier": "manager",
                "hop_depth": 1,
                "subject": "Need schema check",
                "from_capabilities": ["chat", "files.read"],
                "to_capabilities": ["files.read", "tasks.read"],
            },
            api_v1.OPERATOR,
            {},
        )
    )
    assert sent["wakes_target"] is True
    assert sent["effective_capabilities"] == ["files.read"]
    cid = sent["request"]["collab_id"]

    answered = _run(
        v1_collab.run(
            None,
            ops["employee_collab.respond"],
            {"collab_id": cid, "state": "answered", "response_text": "Schema looks good"},
            api_v1.OPERATOR,
            {},
        )
    )
    assert answered["request"]["state"] == "answered"

    with pytest.raises(PublicOpError) as conflict_exc:
        _run(
            v1_collab.run(
                None,
                ops["employee_collab.respond"],
                {"collab_id": cid, "state": "rejected", "response_text": "Late"},
                api_v1.OPERATOR,
                {},
            )
        )
    assert conflict_exc.value.code == ErrorCode.CONFLICT

    # 3. Status collab logs directly with wakes_target=False
    status_res = _run(
        v1_collab.run(
            None,
            ops["employee_collab.send"],
            {
                "from_manager_id": "mgr-b",
                "to_manager_id": "mgr-a",
                "collab_kind": "status",
                "caller_tier": "manager",
                "subject": "Build green",
            },
            api_v1.OPERATOR,
            {},
        )
    )
    assert status_res["wakes_target"] is False
    assert status_res["request"]["state"] == "logged"

    listed = _run(
        v1_collab.run(None, ops["employee_collab.list"], {"manager_id": "mgr-a"}, api_v1.OPERATOR, {})
    )
    assert len(listed["requests"]) == 2

    # 4. Connector vault upsert / list / authorize / delete NEVER expose raw secret or ciphertext
    raw_secret = "whsec_abcdef123456789"
    upserted = _run(
        v1_collab.run(
            None,
            ops["connector_vault.upsert"],
            {
                "connector_kind": "github",
                "display_name": "GitHub Webhook Secret",
                "secret": raw_secret,
                "allowed_managers": ["mgr-ops"],
                "action_policy": "ask",
            },
            api_v1.OPERATOR,
            {},
        )
    )
    cred_id = upserted["credential"]["credential_id"]
    assert upserted["credential"]["secret_hint"] == "whsec_ab…89"
    assert raw_secret not in json.dumps(upserted)
    assert "secret_ciphertext" not in json.dumps(upserted)

    auth_ask = _run(
        v1_collab.run(
            None,
            ops["connector_vault.authorize"],
            {"credential_id": cred_id, "manager_id": "mgr-ops"},
            api_v1.OPERATOR,
            {},
        )
    )
    assert auth_ask["decision"] == "ask"
    assert raw_secret not in json.dumps(auth_ask)

    auth_deny = _run(
        v1_collab.run(
            None,
            ops["connector_vault.authorize"],
            {"credential_id": cred_id, "manager_id": "mgr-other"},
            api_v1.OPERATOR,
            {},
        )
    )
    assert auth_deny["decision"] == "deny"

    creds_list = _run(
        v1_collab.run(None, ops["connector_vault.list"], {}, api_v1.OPERATOR, {})
    )
    assert len(creds_list["credentials"]) == 1
    assert raw_secret not in json.dumps(creds_list)
    assert "secret_ciphertext" not in json.dumps(creds_list)

    deleted = _run(
        v1_collab.run(
            None,
            ops["connector_vault.delete"],
            {"credential_id": cred_id},
            api_v1.OPERATOR,
            {},
        )
    )
    assert deleted["deleted"]["credential_id"] == cred_id
    assert raw_secret not in json.dumps(deleted)

    # 5. Heartbeat run (HEARTBEAT_OK and ESCALATED) + history
    hb_ok = _run(
        v1_collab.run(
            None,
            ops["ledger_heartbeat.run"],
            {
                "manager_id": "mgr-ops",
                "now": "2026-12-15T12:00:00Z",
                "sla_hours": 24,
                "entries": [
                    {
                        "id": "L-1",
                        "manager_id": "mgr-ops",
                        "title": "Fresh task",
                        "status": "open",
                        "updated_at": "2026-12-15T10:00:00Z",
                    }
                ],
            },
            api_v1.OPERATOR,
            {},
        )
    )
    assert hb_ok["outcome"] == "HEARTBEAT_OK"
    assert hb_ok["notify"] is False

    hb_esc = _run(
        v1_collab.run(
            None,
            ops["ledger_heartbeat.run"],
            {
                "manager_id": "mgr-ops",
                "now": "2026-12-15T12:00:00Z",
                "sla_hours": 24,
                "entries": [
                    {
                        "id": "L-2",
                        "manager_id": "mgr-ops",
                        "title": "Blocked migration",
                        "status": "blocked",
                        "due_at": "2026-12-14T00:00:00Z",
                    }
                ],
            },
            api_v1.OPERATOR,
            {},
        )
    )
    assert hb_esc["outcome"] == "ESCALATED"
    assert hb_esc["notify"] is True
    assert hb_esc["escalated_count"] == 1

    hist = _run(
        v1_collab.run(None, ops["ledger_heartbeat.history"], {"manager_id": "mgr-ops"}, api_v1.OPERATOR, {})
    )
    assert len(hist["runs"]) == 2

    # 6. Rule of Three endpoint
    rot = _run(
        v1_collab.run(
            None,
            ops["learning_proposals.rule_of_three"],
            {"manager_id": "mgr-ops", "threshold": 3},
            api_v1.OPERATOR,
            {},
        )
    )
    assert rot["threshold"] == 3
    assert rot["scanned_count"] == 3
    assert len(rot["candidates"]) == 1
    assert rot["candidates"][0]["recommendation"] == "promote_to_deterministic_rule"
    assert rot["candidates"][0]["normalized_tag"] == "ci-flake"
