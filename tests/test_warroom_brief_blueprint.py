"""Unit and API v1 tests for Track W16-B:
- Oncall 30s Three-Diagnostics War-Room (``looper.agents.warroom_and_brief.generate_warroom``)
- Pre-Meeting 5-Min Context Brief (``looper.agents.warroom_and_brief.generate_meeting_brief``)
- Portable Digital Employee Blueprint export/import/rollback (``looper.agents.employee_blueprint``)
"""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, employee_blueprint, mobile_auth, warroom_and_brief
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import digital_employees as de_domain
from looper.db import (
    digital_employee_autonomy as db_autonomy,
    inbound_bus_and_learning as db_inbound,
    ledger as db_ledger,
    managers as db_managers,
    schedules as db_schedules,
    system_incidents as db_incidents,
    system_settings as db_system_settings,
    tasks as db_tasks,
)


# --- Oncall 30s Three-Diagnostics War-Room ---


def test_warroom_generates_four_sections_and_redacts_secrets(monkeypatch):
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        db_incidents,
        "list_incidents",
        AsyncMock(return_value=[
            {
                "incident_id": "inc-crit01",
                "dedup_key": "gateway:5xx",
                "source": "health_probe",
                "component": "api-gateway",
                "severity": "critical",
                "state": "open",
                "summary": "5xx spike on api-gateway (Bearer sk-secret-token-1234567890)",
                "remediation": "Rollback canary deployment and drain erroring nodes.",
                "occurrences": 5,
                "last_seen_at": now - timedelta(minutes=2),
            },
            {
                "incident_id": "inc-warn02",
                "dedup_key": "queue:lag",
                "source": "scheduler",
                "component": "worker-queue",
                "severity": "warn",
                "state": "acknowledged",
                "summary": "Queue lag above threshold",
                "remediation": "",
                "occurrences": 1,
                "last_seen_at": now - timedelta(minutes=10),
            },
        ]),
    )
    monkeypatch.setattr(
        db_autonomy,
        "list_watches",
        AsyncMock(return_value=[
            {
                "watch_id": "ew-cb1",
                "manager_id": "manager-ops",
                "entity_kind": "pull_request",
                "entity_ref": "org/api-gateway#99",
                "state": "circuit_broken",
                "attempt_count": 3,
                "max_attempts": 3,
                "human_takeover": False,
            }
        ]),
    )
    monkeypatch.setattr(
        db_tasks,
        "list_tasks",
        AsyncMock(return_value=[
            {
                "id": "task-fail-1",
                "name": "Deploy api-gateway hotfix",
                "status": "failed",
                "project_id": "proj-gw",
                "project_name": "api-gateway",
                "fail_kind": "quota_exhausted",
                "error": "api_key=sk-live-secret9999999999 quota exhausted",
                "updated_at": now - timedelta(minutes=15),
            }
        ]),
    )
    monkeypatch.setattr(db_inbound, "list_inbound_events", AsyncMock(return_value=[]))

    result = asyncio.run(
        warroom_and_brief.generate_warroom(
            manager_id="manager-ops",
            symptom="api-gateway 5xx spike",
            now=now,
        )
    )

    assert result["partial"] is False
    assert result["degraded_sources"] == []
    assert result["budget_seconds"] == 30.0

    # 1. Authenticity
    auth = result["authenticity"]
    assert auth["verdict"] == "confirmed_incident"
    assert auth["active_incident_count"] == 2
    assert auth["open_incident_count"] == 1
    assert auth["critical_or_error_count"] == 1
    assert auth["severity_breakdown"]["critical"] == 1
    assert auth["source_breakdown"]["health_probe"] == 1
    assert len(auth["repeat_patterns"]) == 1
    assert auth["repeat_patterns"][0]["occurrences"] == 5

    # 2. Blast Radius
    blast = result["blast_radius"]
    assert blast["severity_tier"] == "P0"
    assert "api-gateway" in blast["affected_components"]
    assert blast["affected_projects"][0]["project_name"] == "api-gateway"
    assert len(blast["affected_watches"]) == 1
    assert len(blast["affected_tasks"]) == 1

    # 3. Root Cause Hypotheses
    hyps = result["root_cause_hypotheses"]
    assert len(hyps) >= 3
    assert hyps[0]["rank"] == 1
    assert "api-gateway" in hyps[0]["title"]

    # 4. Stop-Loss Actions & Markdown redaction
    actions = result["stop_loss_actions"]
    assert any(a["priority"] == "P0" and "Rollback canary" in a["detail"] for a in actions)
    assert any(a["action_type"] == "watch_triage" for a in actions)
    assert any(a["action_type"] == "quota_failover" for a in actions)

    md = result["markdown"]
    assert "## 1. Authenticity" in md
    assert "## 2. Blast Radius" in md
    assert "## 3. Root Cause Hypotheses" in md
    assert "## 4. Stop-Loss Actions" in md
    assert "sk-secret-token-1234567890" not in md
    assert "sk-live-secret9999999999" not in md
    assert "[redacted]" in md


def test_warroom_partial_degradation_under_timeout(monkeypatch):
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)

    async def slow_incidents(**_kwargs):
        await asyncio.sleep(5.0)
        return []

    async def failing_watches(*_args, **_kwargs):
        raise RuntimeError("watch store offline")

    monkeypatch.setattr(db_incidents, "list_incidents", slow_incidents)
    monkeypatch.setattr(db_autonomy, "list_watches", failing_watches)
    monkeypatch.setattr(
        db_tasks,
        "list_tasks",
        AsyncMock(return_value=[
            {
                "id": "task-1",
                "name": "Nightly sync",
                "status": "failed",
                "project_id": "proj-1",
                "project_name": "sync-svc",
                "fail_kind": "environment",
                "error": "disk full",
                "updated_at": now - timedelta(minutes=5),
            }
        ]),
    )
    monkeypatch.setattr(db_inbound, "list_inbound_events", AsyncMock(return_value=[]))

    result = asyncio.run(
        warroom_and_brief.generate_warroom(timeout_seconds=0.1, now=now)
    )

    assert result["partial"] is True
    assert result["elapsed_ms"] < 2000
    degraded_by_src = {d["source"]: d["reason"] for d in result["degraded_sources"]}
    assert "incidents" in degraded_by_src and "timed out" in degraded_by_src["incidents"]
    assert "watches" in degraded_by_src and "watch store offline" in degraded_by_src["watches"]
    assert len(result["blast_radius"]["affected_tasks"]) == 1
    assert any(a["action_type"] == "source_verification" for a in result["stop_loss_actions"])


def test_warroom_healthy_empty_state(monkeypatch):
    monkeypatch.setattr(db_incidents, "list_incidents", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_autonomy, "list_watches", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_tasks, "list_tasks", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_inbound, "list_inbound_events", AsyncMock(return_value=[]))

    result = asyncio.run(warroom_and_brief.generate_warroom())
    assert result["authenticity"]["verdict"] == "no_active_alerts"
    assert result["blast_radius"]["severity_tier"] == "P3"
    assert result["stop_loss_actions"][0]["action_type"] == "monitor"


# --- Pre-Meeting 5-Min Context Brief ---


def test_meeting_brief_caps_headline_at_200_chars_and_correlates_sources(monkeypatch):
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(
        db_tasks,
        "list_tasks",
        AsyncMock(return_value=[
            {
                "id": "t-done",
                "name": "Ship checkout latency cache optimization",
                "status": "completed",
                "project_id": "proj-checkout",
                "project_name": "checkout",
                "updated_at": now - timedelta(hours=3),
            },
            {
                "id": "t-gate",
                "name": "Approve checkout database migration plan",
                "status": "waiting_user",
                "project_id": "proj-checkout",
                "project_name": "checkout",
                "updated_at": now - timedelta(hours=1),
            },
            {
                "id": "t-unrelated",
                "name": "Update marketing copy",
                "status": "completed",
                "project_id": "proj-mkt",
                "project_name": "marketing",
                "updated_at": now - timedelta(hours=2),
            },
        ]),
    )
    monkeypatch.setattr(
        db_autonomy,
        "list_watches",
        AsyncMock(return_value=[
            {
                "watch_id": "ew-2",
                "entity_kind": "pull_request",
                "entity_ref": "org/checkout#204",
                "state": "waiting_gate",
                "attempt_count": 1,
                "max_attempts": 3,
                "human_takeover": False,
                "updated_at": now - timedelta(hours=1),
            }
        ]),
    )
    monkeypatch.setattr(
        db_incidents,
        "list_incidents",
        AsyncMock(return_value=[
            {
                "incident_id": "inc-chk1",
                "component": "checkout-db",
                "severity": "error",
                "state": "open",
                "summary": "Checkout replica lag exceeded 45 seconds during peak write burst " + ("x" * 180),
                "last_seen_at": now - timedelta(minutes=30),
            }
        ]),
    )
    monkeypatch.setattr(
        db_ledger,
        "list_items",
        AsyncMock(return_value=(
            [
                {
                    "id": "L-0042",
                    "kind": "decision",
                    "title": "Confirm checkout read-replica failover threshold",
                    "detail": "Needs sign-off before Friday release",
                    "overdue": True,
                }
            ],
            0,
        )),
    )

    brief = asyncio.run(
        warroom_and_brief.generate_meeting_brief(
            title="Weekly Checkout Architecture & Release Readiness Sync " + ("Very Long Subtitle " * 10),
            topic="checkout latency database replica failover",
            participants=["Alice", "Bob"],
            lookback_hours=48,
            now=now,
        )
    )

    assert len(brief["headline"]) <= 200
    assert len(brief["headline"]) > 20
    assert brief["recent_progress"][0].startswith("[completed] Ship checkout latency")
    assert any("checkout-db" in r for r in brief["open_risks"])
    assert any("L-0042" in r for r in brief["open_risks"])
    assert any("Approve checkout database migration" in d for d in brief["decisions_needed"])
    assert any("L-0042" in d for d in brief["decisions_needed"])
    assert len(brief["suggested_questions"]) >= 2
    assert brief["correlated_counts"] == {"tasks": 3, "watches": 1, "incidents": 1, "ledger_items": 1}
    assert "## Recent Progress" in brief["markdown"]
    assert "## Decisions Needed" in brief["markdown"]


# --- Portable Digital Employee Blueprint ---


def test_blueprint_export_redacts_secrets_paths_emails_urls_and_is_deterministic(monkeypatch):
    sample_manager = {
        "id": "manager-ops",
        "name": "Ops Guardian",
        "description": "Oncall assistant for alice@example.com at /Users/alice/workspace/app",
        "system_prompt": (
            "Check logs in /home/bob/logs and C:\\Users\\bob\\secrets.txt. "
            "Use token ghp_1234567890abcdef1234567890 and api_key=sk-proj-supersecret9876543210 "
            "against http://localhost:8767/internal and https://admin:pw123@service.internal/api."
        ),
        "tools": ["looper_tasks"],
        "task_scope": "all",
        "task_policy": "allow",
        "routing_mode": "global",
        "routing_aliases": ["oncall"],
        "routing_hint": "Route alerts from ops@company.org",
        "routing_priority": 10,
    }
    monkeypatch.setattr(db_managers, "get_manager", AsyncMock(return_value=sample_manager))
    monkeypatch.setattr(
        db_autonomy,
        "list_playbooks",
        AsyncMock(return_value=[
            {
                "playbook_id": "pb-1",
                "manager_id": "manager-ops",
                "slug": "triage-5xx",
                "title": "5xx Triage",
                "trigger_keywords": ["5xx", "outage"],
                "sop_markdown": "Inspect /Users/alice/runbooks/5xx.md with Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop",
                "required_tools": ["looper_tasks"],
                "stakes_level": "medium",
                "enabled": True,
            }
        ]),
    )
    monkeypatch.setattr(
        db_autonomy,
        "list_trust_policies",
        AsyncMock(return_value=[
            {
                "policy_id": "tp-1",
                "manager_id": "manager-ops",
                "action_class": "prod_rollback",
                "stakes_level": "critical",
                "autonomy_level": "L1_confirm",
                "auto_demote_threshold": 2,
            }
        ]),
    )
    monkeypatch.setattr(
        db_autonomy,
        "list_watches",
        AsyncMock(return_value=[
            {
                "watch_id": "ew-1",
                "manager_id": "manager-ops",
                "entity_kind": "pull_request",
                "entity_ref": "org/repo#12",
                "last_fingerprint": "should-not-export",
                "max_attempts": 3,
                "bot_allowlist": ["github-actions[bot]"],
            }
        ]),
    )
    monkeypatch.setattr(db_autonomy, "list_owned_triggers", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_schedules, "list_schedules", AsyncMock(return_value=[]))

    exported = asyncio.run(employee_blueprint.blueprint_export(employee_id="manager-ops"))
    bp = exported["blueprint"]

    assert exported["filename"] == "manager-ops.looper-employee.json"
    assert bp["schema_version"] == employee_blueprint.SCHEMA_VERSION
    assert bp["sha256"] == exported["sha256"]
    assert bp["sha256"] == employee_blueprint.compute_payload_sha256(bp["payload"])
    assert exported["redaction_summary"]["redacted_count"] >= 5

    serialized = json.dumps(bp)
    for leaked in (
        "/Users/alice",
        "/home/bob",
        "C:\\\\Users\\\\bob",
        "alice@example.com",
        "ops@company.org",
        "ghp_1234567890",
        "sk-proj-supersecret",
        "eyJhbGciOiJIUzI1NiJ9",
        "localhost:8767",
        "service.internal",
        "pw123",
        "should-not-export",
    ):
        assert leaked not in serialized, f"leaked sensitive string: {leaked}"

    # RFC 0001 check: no hardcoded model/provider names.
    lower = serialized.lower()
    for forbidden in ("claude-", "gpt-", "gemini-", "openai", "anthropic"):
        assert forbidden not in lower


def test_blueprint_import_rejects_bad_schema_tampered_sha_and_unredacted_secrets(monkeypatch):
    valid_payload = {
        "employee": {"source_id": "manager", "name": "Ops", "description": "Clean", "soul_markdown": "Safe SOUL."},
        "playbooks": [],
        "trust_policies": [],
        "watch_templates": [],
        "schedules": [],
        "routing_hints": {"routing_aliases": [], "routing_hint": ""},
    }
    good_sha = employee_blueprint.compute_payload_sha256(valid_payload)
    valid_bp = {
        "schema_version": employee_blueprint.SCHEMA_VERSION,
        "exported_at": "2026-12-16T12:00:00+00:00",
        "sha256": good_sha,
        "payload": valid_payload,
    }

    # 1. Bad schema version
    bad_schema = {**valid_bp, "schema_version": "looper-employee-blueprint/v99"}
    with pytest.raises(employee_blueprint.BlueprintIntegrityError, match="schema_version"):
        asyncio.run(employee_blueprint.blueprint_import(blueprint_json=bad_schema))

    # 2. Tampered payload without updating sha256
    tampered = copy.deepcopy(valid_bp)
    tampered["payload"]["employee"]["description"] = "Tampered!"
    with pytest.raises(employee_blueprint.BlueprintIntegrityError, match="sha256 digest mismatch"):
        asyncio.run(employee_blueprint.blueprint_import(blueprint_json=tampered))

    # 3. Re-hashed payload containing raw secret -> rejected by secret hygiene gate
    secret_payload = copy.deepcopy(valid_payload)
    secret_payload["employee"]["soul_markdown"] = "Use secret token ghp_abcdef1234567890abcdef123456"
    secret_bp = {
        "schema_version": employee_blueprint.SCHEMA_VERSION,
        "sha256": employee_blueprint.compute_payload_sha256(secret_payload),
        "payload": secret_payload,
    }
    with pytest.raises(employee_blueprint.BlueprintHygieneError, match="secret hygiene"):
        asyncio.run(employee_blueprint.blueprint_import(blueprint_json=secret_bp))


def test_blueprint_import_dry_run_apply_and_rollback_roundtrip(monkeypatch):
    # In-memory fake store for manager, playbooks, trust policies, and system_settings.
    state: dict[str, object] = {
        "manager": {
            "id": "manager-ops",
            "name": "Ops",
            "description": "Original description",
            "system_prompt": "Original SOUL",
            "routing_hint": "Original hint",
            "routing_aliases": ["ops"],
        },
        "playbooks": [
            {
                "playbook_id": "pb-existing",
                "manager_id": "manager-ops",
                "slug": "existing-sop",
                "title": "Existing SOP",
                "trigger_keywords": ["alert"],
                "sop_markdown": "Old steps",
                "required_tools": [],
                "stakes_level": "low",
                "enabled": True,
            }
        ],
        "trust": [
            {
                "policy_id": "tp-existing",
                "manager_id": "manager-ops",
                "action_class": "post_summary",
                "stakes_level": "low",
                "autonomy_level": "L1_confirm",
                "consecutive_successes": 2,
                "consecutive_rejections": 0,
                "auto_demote_threshold": 2,
            }
        ],
        "settings": {},
    }

    async def fake_get_manager(emp_id: str):
        mgr = state["manager"]
        return copy.deepcopy(mgr) if mgr["id"] == emp_id else None

    async def fake_update_manager(emp_id: str, fields: dict):
        assert emp_id == "manager-ops"
        state["manager"].update(fields)
        return copy.deepcopy(state["manager"])

    async def fake_list_playbooks(emp_id: str):
        return copy.deepcopy(state["playbooks"])

    async def fake_upsert_playbook(**kw):
        pbs = state["playbooks"]
        for idx, pb in enumerate(pbs):
            if pb["slug"] == kw["slug"]:
                pbs[idx] = {**pb, **kw, "trigger_keywords": list(kw["trigger_keywords"]), "required_tools": list(kw["required_tools"])}
                return copy.deepcopy(pbs[idx])
        new_pb = {
            "playbook_id": kw.get("playbook_id") or f"pb-{kw['slug']}",
            **kw,
            "trigger_keywords": list(kw["trigger_keywords"]),
            "required_tools": list(kw["required_tools"]),
        }
        pbs.append(new_pb)
        return copy.deepcopy(new_pb)

    async def fake_delete_playbook(playbook_id: str):
        pbs = state["playbooks"]
        for idx, pb in enumerate(pbs):
            if pb["playbook_id"] == playbook_id:
                return pbs.pop(idx)
        return None

    async def fake_list_trust(emp_id: str):
        return copy.deepcopy(state["trust"])

    async def fake_upsert_trust(**kw):
        tps = state["trust"]
        for idx, tp in enumerate(tps):
            if tp["action_class"] == kw["action_class"]:
                tps[idx] = {**tp, **kw}
                return copy.deepcopy(tps[idx])
        new_tp = {"policy_id": kw.get("policy_id") or f"tp-{kw['action_class']}", **kw}
        tps.append(new_tp)
        return copy.deepcopy(new_tp)

    async def fake_get_settings(keys):
        return {k: state["settings"][k] for k in keys if k in state["settings"]}

    async def fake_update_setting(key, updater):
        next_val = updater(state["settings"].get(key))
        state["settings"][key] = next_val
        return next_val

    monkeypatch.setattr(db_managers, "get_manager", fake_get_manager)
    monkeypatch.setattr(employee_blueprint, "_update_manager_fields", fake_update_manager)
    monkeypatch.setattr(db_autonomy, "list_playbooks", fake_list_playbooks)
    monkeypatch.setattr(db_autonomy, "upsert_playbook", fake_upsert_playbook)
    monkeypatch.setattr(db_autonomy, "delete_playbook", fake_delete_playbook)
    monkeypatch.setattr(db_autonomy, "list_trust_policies", fake_list_trust)
    monkeypatch.setattr(db_autonomy, "upsert_trust_policy", fake_upsert_trust)
    monkeypatch.setattr(db_autonomy, "list_watches", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(db_system_settings, "update_setting", fake_update_setting)

    incoming_payload = {
        "employee": {
            "source_id": "manager-ops",
            "name": "Ops",
            "description": "Updated description from /Users/dev/notes",
            "soul_markdown": "Updated SOUL",
        },
        "playbooks": [
            {
                "slug": "existing-sop",
                "title": "Existing SOP",
                "trigger_keywords": ["alert", "5xx"],
                "sop_markdown": "New steps",
                "required_tools": [],
                "stakes_level": "medium",
                "enabled": True,
            },
            {
                "slug": "new-warroom-sop",
                "title": "War-Room SOP",
                "trigger_keywords": ["warroom"],
                "sop_markdown": "1. Verify authenticity.",
                "required_tools": [],
                "stakes_level": "low",
                "enabled": True,
            },
        ],
        "trust_policies": [
            {
                "action_class": "post_summary",
                "stakes_level": "low",
                "autonomy_level": "L2_act_notify",
                "auto_demote_threshold": 2,
            },
            {
                "action_class": "prod_deploy",
                "stakes_level": "high",
                "autonomy_level": "L3_silent",
                "auto_demote_threshold": 2,
            },
        ],
        "watch_templates": [],
        "schedules": [{"name": "nightly", "cron": "0 2 * * *", "kind": "agent"}],
        "routing_hints": {"routing_aliases": ["ops", "sre"], "routing_hint": "Route oncall"},
    }
    incoming_bp = {
        "schema_version": employee_blueprint.SCHEMA_VERSION,
        "sha256": employee_blueprint.compute_payload_sha256(incoming_payload),
        "payload": incoming_payload,
    }

    # 1. Default dry_run=True MUST NOT mutate state or store a snapshot.
    preview = asyncio.run(
        employee_blueprint.blueprint_import(
            blueprint_json=json.dumps(incoming_bp),
            target_employee_id="manager-ops",
        )
    )
    assert preview["dry_run"] is True
    assert preview["applied"] is False
    assert preview["rollback_snapshot_id"] is None
    assert state["manager"]["description"] == "Original description"
    assert len(state["playbooks"]) == 1
    assert employee_blueprint.ROLLBACK_SETTINGS_KEY not in state["settings"]

    added_keys = {(item["kind"], item["key"]) for item in preview["diff"]["added"]}
    updated_keys = {(item["kind"], item["key"]) for item in preview["diff"]["updated"]}
    assert ("playbook", "new-warroom-sop") in added_keys
    assert ("trust_policy", "prod_deploy") in added_keys
    assert ("playbook", "existing-sop") in updated_keys
    assert ("trust_policy", "post_summary") in updated_keys
    assert ("employee_field", "description") in updated_keys
    assert any("clamped to L1_confirm" in w for w in preview["warnings"])
    assert any("absolute local path" in w for w in preview["warnings"])
    assert any("schedule template" in w for w in preview["warnings"])

    # 2. Apply with dry_run=False persists rollback snapshot BEFORE mutating & redacts path.
    applied = asyncio.run(
        employee_blueprint.blueprint_import(
            blueprint_json=incoming_bp,
            target_employee_id="manager-ops",
            dry_run=False,
        )
    )
    assert applied["dry_run"] is False
    assert applied["applied"] is True
    snap_id = applied["rollback_snapshot_id"]
    assert snap_id and snap_id.startswith("bpsnap-")
    assert "/Users/dev" not in state["manager"]["description"]
    assert "[local-path]" in state["manager"]["description"]
    assert {pb["slug"] for pb in state["playbooks"]} == {"existing-sop", "new-warroom-sop"}
    assert employee_blueprint.ROLLBACK_SETTINGS_KEY in state["settings"]

    # 3. Rollback restores original fields, restores original playbook, and deletes newly added playbook.
    rolled_back = asyncio.run(employee_blueprint.blueprint_rollback(snapshot_id=snap_id))
    assert rolled_back["snapshot_id"] == snap_id
    assert rolled_back["removed_playbooks"] == ["new-warroom-sop"]
    assert rolled_back["restored_playbooks"] == ["existing-sop"]
    assert state["manager"]["description"] == "Original description"
    assert state["manager"]["system_prompt"] == "Original SOUL"
    assert len(state["playbooks"]) == 1
    assert state["playbooks"][0]["sop_markdown"] == "Old steps"
    assert state["trust"][0]["autonomy_level"] == "L1_confirm"


# --- API v1 Domain & Mobile Auth Integration ---


def test_w16b_v1_operations_handlers_and_mobile_guards(monkeypatch):
    op_by_id = {op.operation_id: op for op in de_domain.OPERATIONS}
    for op_id in (
        "digital_employees.generate_warroom",
        "digital_employees.generate_meeting_brief",
        "digital_employees.blueprint_export",
    ):
        assert mobile_auth.is_read_only_allowed(op_by_id[op_id]) is True

    for op_id in (
        "digital_employees.blueprint_import",
        "digital_employees.blueprint_rollback",
    ):
        assert op_id in mobile_auth._READ_ONLY_DENIED_OPS
        assert mobile_auth.is_read_only_allowed(op_by_id[op_id]) is False

    monkeypatch.setattr(db_incidents, "list_incidents", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_autonomy, "list_watches", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_tasks, "list_tasks", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_inbound, "list_inbound_events", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_ledger, "list_items", AsyncMock(return_value=([], 0)))
    monkeypatch.setattr(db_managers, "get_manager", AsyncMock(return_value=None))
    monkeypatch.setattr(db_system_settings, "get_settings", AsyncMock(return_value={}))

    async def checks():
        wr = await de_domain.run(
            None,
            op_by_id["digital_employees.generate_warroom"],
            {"symptom": "test"},
            api_v1.OPERATOR,
            {},
        )
        assert wr["authenticity"]["verdict"] == "elevated_signal"

        mb = await de_domain.run(
            None,
            op_by_id["digital_employees.generate_meeting_brief"],
            {"title": "Standup", "topic": "deploy"},
            api_v1.OPERATOR,
            {},
        )
        assert len(mb["headline"]) <= 200

        with pytest.raises(PublicOpError) as missing_emp:
            await de_domain.run(
                None,
                op_by_id["digital_employees.blueprint_export"],
                {"employee_id": "missing-id"},
                api_v1.OPERATOR,
                {},
            )
        assert missing_emp.value.code is ErrorCode.NOT_FOUND

        with pytest.raises(PublicOpError) as bad_import:
            await de_domain.run(
                None,
                op_by_id["digital_employees.blueprint_import"],
                {"blueprint_json": "{not valid json"},
                api_v1.OPERATOR,
                {},
            )
        assert bad_import.value.code is ErrorCode.INVALID

        with pytest.raises(PublicOpError) as missing_snap:
            await de_domain.run(
                None,
                op_by_id["digital_employees.blueprint_rollback"],
                {"snapshot_id": "bpsnap-unknown"},
                api_v1.OPERATOR,
                {},
            )
        assert missing_snap.value.code is ErrorCode.NOT_FOUND

    asyncio.run(checks())
