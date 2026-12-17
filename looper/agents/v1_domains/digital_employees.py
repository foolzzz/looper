"""Operator-only Digital Employee Core Engine API (``/api/v1/digital_employees/*``).

Covers on-demand Playbooks, Manager-owned schedule/webhook triggers, durable
EntityWatch state machines with Fingerprint-Guarded Action Gates, L0-L3 trust
graduation policies, safe built-in role templates, and bounded working-scratchpad
Tidy-up/Undo.
"""

from __future__ import annotations

from ...db import digital_employee_autonomy as db_autonomy
from .. import (
    employee_blueprint,
    employee_soul_assembly,
    entity_watch,
    manager_consolidation,
    playbooks,
    trust_graduation,
    warroom_and_brief,
)
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_STAKES = {"type": "string", "enum": [lvl.value for lvl in trust_graduation.STAKES_ORDER]}
_AUTONOMY = {"type": "string", "enum": [lvl.value for lvl in trust_graduation.AUTONOMY_ORDER]}
_OUTCOME = {"type": "string", "enum": [item.value for item in trust_graduation.TrustOutcome]}
_TRIGGER_KIND = {"type": "string", "enum": sorted(db_autonomy.VALID_TRIGGER_KINDS)}
_WATCH_STATE = {"type": "string", "enum": [state.value for state in entity_watch.WatchState]}
_NON_EMPTY = {"type": "string", "minLength": 1}

PLAYBOOK_VIEW = _object(
    {
        "playbook_id": _STR,
        "manager_id": _STR,
        "slug": _STR,
        "title": _STR,
        "trigger_keywords": _array(_STR),
        "sop_markdown": _STR,
        "required_tools": _array(_STR),
        "stakes_level": _STAKES,
        "enabled": _BOOL,
        "version": _INT,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

MATCHED_PLAYBOOK_VIEW = _object(
    {
        "playbook": PLAYBOOK_VIEW,
        "score": _INT,
        "matched_keywords": _array(_STR),
        "rendered_markdown": _STR,
        "truncated": _BOOL,
    },
    closed=True,
)

OWNED_TRIGGER_VIEW = _object(
    {
        "binding_id": _STR,
        "manager_id": _STR,
        "trigger_kind": _TRIGGER_KIND,
        "trigger_id": _STR,
        "created_at": _NULL_STR,
    },
    closed=True,
)

ENTITY_WATCH_VIEW = _object(
    {
        "watch_id": _STR,
        "manager_id": _STR,
        "entity_kind": _STR,
        "entity_ref": _STR,
        "state": _WATCH_STATE,
        "last_fingerprint": _STR,
        "attempt_count": _INT,
        "max_attempts": _INT,
        "human_takeover": _BOOL,
        "bot_allowlist": _array(_STR),
        "metadata": _OBJ,
        "updated_at": _NULL_STR,
        "created_at": _NULL_STR,
    },
    closed=True,
)

TRUST_DECISION_VIEW = _object(
    {
        "effective_autonomy": _AUTONOMY,
        "configured_autonomy": _AUTONOMY,
        "stakes_level": _STAKES,
        "requires_gate": _BOOL,
        "clamped_by_stakes": _BOOL,
        "reason": _STR,
    },
    closed=True,
)

TRUST_POLICY_VIEW = _object(
    {
        "policy_id": _STR,
        "manager_id": _STR,
        "action_class": _STR,
        "stakes_level": _STAKES,
        "autonomy_level": _AUTONOMY,
        "consecutive_successes": _INT,
        "consecutive_rejections": _INT,
        "auto_demote_threshold": _INT,
        "updated_at": _NULL_STR,
        "decision": TRUST_DECISION_VIEW,
    },
    closed=True,
)

ROLE_TEMPLATE_PLAYBOOK_VIEW = _object(
    {
        "slug": _STR,
        "title": _STR,
        "trigger_keywords": _array(_STR),
        "sop_markdown": _STR,
        "required_tools": _array(_STR),
        "stakes_level": _STAKES,
    },
    closed=True,
)

ROLE_TEMPLATE_TRUST_VIEW = _object(
    {
        "action_class": _STR,
        "stakes_level": _STAKES,
        "autonomy_level": _AUTONOMY,
        "auto_demote_threshold": _INT,
    },
    closed=True,
)

ROLE_TEMPLATE_VIEW = _object(
    {
        "template_id": _STR,
        "name": _STR,
        "summary": _STR,
        "posture": _STR,
        "soul_markdown": _STR,
        "read_only": _BOOL,
        "playbooks": _array(ROLE_TEMPLATE_PLAYBOOK_VIEW),
        "trust_policies": _array(ROLE_TEMPLATE_TRUST_VIEW),
    },
    closed=True,
)

_SOUL_AUDIENCE = {"type": "string", "enum": ["operator", "group", "client"]}
_SOUL_ENVELOPE = {"type": "string", "enum": ["system_prompt", "turn_context", "autonomy"]}
_SOUL_LAYER_STATUS = {"type": "string", "enum": ["active", "standby", "omitted"]}

SOUL_ASSEMBLY_LAYER_VIEW = _object(
    {
        "layer_id": _STR,
        "order": _INT,
        "envelope": _SOUL_ENVELOPE,
        "title_zh": _STR,
        "title_en": _STR,
        "source": _STR,
        "status": _SOUL_LAYER_STATUS,
        "status_reason": _STR,
        "status_reason_zh": _STR,
        "status_reason_en": _STR,
        "chars": _INT,
        "sha256": _STR,
        "edit_target": _STR,
        "default_expanded": _BOOL,
        "content": _STR,
    },
    closed=True,
)

SOUL_PLAYBOOK_INDEX_ITEM_VIEW = _object(
    {
        "playbook_id": _STR,
        "slug": _STR,
        "title": _STR,
        "trigger_keywords": _array(_STR),
        "stakes_level": _STAKES,
        "enabled": _BOOL,
        "sop_chars": _INT,
    },
    closed=True,
)

SOUL_ASSEMBLY_VIEW = _object(
    {
        "employee": _object(
            {
                "manager_id": _STR,
                "name": _STR,
                "description": _STR,
                "builtin": _BOOL,
                "enabled": _BOOL,
                "tools": _STR,
                "task_scope": _STR,
                "task_policy": _STR,
                "routing_mode": _STR,
                "routing_aliases": _array(_STR),
                "routing_hint": _STR,
                "routing_priority": _INT,
                "access_scope": _STR,
                "default_scope_id": _NULL_STR,
                "profile_id": _NULL_STR,
                "profile_name": _STR,
                "runtime": _STR,
                "model": _STR,
                "system_prompt_mode": _STR,
                "profile_warning": _STR,
                "active_watches": _INT,
                "enabled_playbooks": _INT,
                "mounted_installs": _INT,
            },
            closed=True,
        ),
        "audience": _SOUL_AUDIENCE,
        "sample_message": _STR,
        "budget": _object(
            {
                "system_prompt_chars": _INT,
                "initial_turn_context_chars": _INT,
                "triggered_playbooks_chars": _INT,
                "total_initial_chars": _INT,
                "estimated_tokens": _INT,
                "core_soul_chars": _INT,
                "recommended_soul_max_chars": _INT,
                "needs_prompt_diet": _BOOL,
            },
            closed=True,
        ),
        "layers": _array(SOUL_ASSEMBLY_LAYER_VIEW),
        "playbook_index": _array(SOUL_PLAYBOOK_INDEX_ITEM_VIEW),
        "matched_playbooks": _array(MATCHED_PLAYBOOK_VIEW),
        "soul_markdown": _STR,
    },
    closed=True,
)

_CONSOLIDATION_ACTION = {"type": "string", "enum": ["create", "update", "unchanged"]}
_CONSOLIDATION_SKIP_REASON = {"type": "string", "enum": ["explicit_only", "disabled", "not_selected"]}
_CONSOLIDATION_ROUTING_KIND = {"type": "string", "enum": ["routing_rule", "chat_binding", "chat_binding_pool"]}
_CONSOLIDATION_WORK_BUCKET = {"type": "string", "enum": ["open", "blocked", "waiting_external"]}

CONSOLIDATION_SOURCE_VIEW = _object(
    {
        "manager_id": _STR,
        "name": _STR,
        "routing_mode": _STR,
        "enabled": _BOOL,
        "already_retired": _BOOL,
    },
    closed=True,
)

CONSOLIDATION_SKIPPED_VIEW = _object(
    {
        "manager_id": _STR,
        "name": _STR,
        "routing_mode": _STR,
        "enabled": _BOOL,
        "reason": _CONSOLIDATION_SKIP_REASON,
    },
    closed=True,
)

CONSOLIDATION_PLAYBOOK_VIEW = _object(
    {
        "source_manager_id": _STR,
        "slug": _STR,
        "title": _STR,
        "trigger_keywords": _array(_STR),
        "sop_markdown": _STR,
        "action": _CONSOLIDATION_ACTION,
    },
    closed=True,
)

CONSOLIDATION_TEMPLATE_VIEW = _object(
    {
        "source_manager_id": _STR,
        "source_key": _STR,
        "target_key": _STR,
        "name": _STR,
        "action": _CONSOLIDATION_ACTION,
    },
    closed=True,
)

CONSOLIDATION_ROUTING_UPDATE_VIEW = _object(
    {
        "kind": _CONSOLIDATION_ROUTING_KIND,
        "ref": _STR,
        "source_manager_id": _STR,
        "target_manager_id": _STR,
        "detail": _STR,
    },
    closed=True,
)

CONSOLIDATION_TRIGGER_UPDATE_VIEW = _object(
    {
        "binding_id": _STR,
        "trigger_kind": _TRIGGER_KIND,
        "trigger_id": _STR,
        "source_manager_id": _STR,
        "target_manager_id": _STR,
    },
    closed=True,
)

CONSOLIDATION_LEDGER_ITEM_VIEW = _object(
    {
        "item_id": _STR,
        "number": _INT,
        "title": _STR,
        "bucket": _CONSOLIDATION_WORK_BUCKET,
        "source_manager_id": _STR,
        "target_scope": _STR,
    },
    closed=True,
)

CONSOLIDATION_RENAME_VIEW = _object(
    {
        "from": _STR,
        "to": _STR,
        "will_rename": _BOOL,
        "skipped_reason": _NULL_STR,
    },
    closed=True,
)

CONSOLIDATION_RESULT_VIEW = _object(
    {
        "dry_run": _BOOL,
        "applied": _BOOL,
        "target_manager_id": _STR,
        "sources_to_consolidate": _array(CONSOLIDATION_SOURCE_VIEW),
        "skipped_sources": _array(CONSOLIDATION_SKIPPED_VIEW),
        "playbooks_to_upsert": _array(CONSOLIDATION_PLAYBOOK_VIEW),
        "templates_to_migrate": _array(CONSOLIDATION_TEMPLATE_VIEW),
        "routing_updates": _array(CONSOLIDATION_ROUTING_UPDATE_VIEW),
        "trigger_updates": _array(CONSOLIDATION_TRIGGER_UPDATE_VIEW),
        "ledger_items_to_merge": _array(CONSOLIDATION_LEDGER_ITEM_VIEW),
        "aliases_to_add": _array(_STR),
        "aliases_overflow": _array(_STR),
        "rename_default": {"oneOf": [CONSOLIDATION_RENAME_VIEW, {"type": "null"}]},
        "retired_manager_ids": _array(_STR),
    },
    closed=True,
)

SPLIT_TO_BACKOFFICE_RESULT_VIEW = _object(
    {
        "dry_run": _BOOL,
        "secretary_id": _STR,
        "secretary_name": _STR,
        "target_manager_id": _STR,
        "target_name": _STR,
        "reactivated_deleted": _BOOL,
        "moved_templates": _array(_STR),
        "moved_playbooks": _array(_STR),
        "moved_chat_bindings": _INT,
        "moved_routing_rules": _INT,
        "moved_triggers": _INT,
        "moved_watches": _INT,
        "moved_ledger_items": _INT,
        "delegation_enabled": _BOOL,
    },
    closed=True,
)

DEGRADED_SOURCE_VIEW = _object(
    {
        "source": _STR,
        "reason": _STR,
    },
    closed=True,
)

WARROOM_REPEAT_PATTERN_VIEW = _object(
    {
        "incident_id": _STR,
        "component": _STR,
        "dedup_key": _STR,
        "occurrences": _INT,
        "severity": _STR,
        "summary": _STR,
    },
    closed=True,
)

WARROOM_AUTHENTICITY_VIEW = _object(
    {
        "verdict": {"type": "string", "enum": ["confirmed_incident", "elevated_signal", "no_active_alerts"]},
        "active_incident_count": _INT,
        "recent_incident_count": _INT,
        "open_incident_count": _INT,
        "acknowledged_incident_count": _INT,
        "critical_or_error_count": _INT,
        "severity_breakdown": _OBJ,
        "source_breakdown": _OBJ,
        "repeat_patterns": _array(WARROOM_REPEAT_PATTERN_VIEW),
        "summary": _STR,
    },
    closed=True,
)

WARROOM_AFFECTED_PROJECT_VIEW = _object(
    {
        "project_id": _STR,
        "project_name": _STR,
        "failed_count": _INT,
        "blocked_count": _INT,
    },
    closed=True,
)

WARROOM_AFFECTED_WATCH_VIEW = _object(
    {
        "watch_id": _STR,
        "entity_kind": _STR,
        "entity_ref": _STR,
        "state": _STR,
        "attempt_count": _INT,
        "max_attempts": _INT,
        "human_takeover": _BOOL,
    },
    closed=True,
)

WARROOM_AFFECTED_TASK_VIEW = _object(
    {
        "task_id": _STR,
        "title": _STR,
        "status": _STR,
        "project_id": _STR,
        "project_name": _STR,
        "fail_kind": _STR,
        "error": _STR,
    },
    closed=True,
)

WARROOM_BLAST_RADIUS_VIEW = _object(
    {
        "severity_tier": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
        "affected_projects": _array(WARROOM_AFFECTED_PROJECT_VIEW),
        "affected_components": _array(_STR),
        "affected_watches": _array(WARROOM_AFFECTED_WATCH_VIEW),
        "affected_tasks": _array(WARROOM_AFFECTED_TASK_VIEW),
        "summary": _STR,
    },
    closed=True,
)

WARROOM_HYPOTHESIS_VIEW = _object(
    {
        "rank": _INT,
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "category": _STR,
        "title": _STR,
        "evidence": _array(_STR),
        "refs": _array(_STR),
    },
    closed=True,
)

WARROOM_STOP_LOSS_VIEW = _object(
    {
        "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
        "action_type": _STR,
        "title": _STR,
        "detail": _STR,
        "target_ref": _STR,
        "requires_confirmation": _BOOL,
    },
    closed=True,
)

WARROOM_RESULT_VIEW = _object(
    {
        "generated_at": _STR,
        "elapsed_ms": _INT,
        "budget_seconds": {"type": "number"},
        "partial": _BOOL,
        "degraded_sources": _array(DEGRADED_SOURCE_VIEW),
        "manager_id": _NULL_STR,
        "project_id": _NULL_STR,
        "symptom": _STR,
        "lookback_hours": _INT,
        "authenticity": WARROOM_AUTHENTICITY_VIEW,
        "blast_radius": WARROOM_BLAST_RADIUS_VIEW,
        "root_cause_hypotheses": _array(WARROOM_HYPOTHESIS_VIEW),
        "stop_loss_actions": _array(WARROOM_STOP_LOSS_VIEW),
        "markdown": _STR,
    },
    closed=True,
)

MEETING_BRIEF_RESULT_VIEW = _object(
    {
        "generated_at": _STR,
        "title": _STR,
        "topic": _STR,
        "manager_id": _NULL_STR,
        "project_id": _NULL_STR,
        "participants": _array(_STR),
        "lookback_hours": _INT,
        "headline": _STR,
        "recent_progress": _array(_STR),
        "open_risks": _array(_STR),
        "decisions_needed": _array(_STR),
        "suggested_questions": _array(_STR),
        "correlated_counts": _object(
            {"tasks": _INT, "watches": _INT, "incidents": _INT, "ledger_items": _INT},
            closed=True,
        ),
        "partial": _BOOL,
        "degraded_sources": _array(DEGRADED_SOURCE_VIEW),
        "markdown": _STR,
    },
    closed=True,
)

BLUEPRINT_REDACTION_SUMMARY_VIEW = _object(
    {
        "redacted_count": _INT,
        "categories": _array(_STR),
    },
    closed=True,
)

BLUEPRINT_EXPORT_VIEW = _object(
    {
        "blueprint": _OBJ,
        "filename": _STR,
        "sha256": _STR,
        "redaction_summary": BLUEPRINT_REDACTION_SUMMARY_VIEW,
    },
    closed=True,
)

BLUEPRINT_DIFF_VIEW = _object(
    {
        "added": _array(_OBJ),
        "updated": _array(_OBJ),
        "unchanged": _array(_OBJ),
    },
    closed=True,
)

BLUEPRINT_IMPORT_VIEW = _object(
    {
        "dry_run": _BOOL,
        "applied": _BOOL,
        "target_employee_id": _STR,
        "schema_version": _STR,
        "sha256": _STR,
        "diff": BLUEPRINT_DIFF_VIEW,
        "warnings": _array(_STR),
        "rollback_snapshot_id": _NULL_STR,
    },
    closed=True,
)

BLUEPRINT_ROLLBACK_VIEW = _object(
    {
        "snapshot_id": _STR,
        "employee_id": _STR,
        "restored_playbooks": _array(_STR),
        "removed_playbooks": _array(_STR),
        "restored_trust_policies": _array(_STR),
        "restored_employee_fields": _array(_STR),
    },
    closed=True,
)

SCHEMAS = {
    "DigitalEmployeePlaybook": PLAYBOOK_VIEW,
    "DigitalEmployeeMatchedPlaybook": MATCHED_PLAYBOOK_VIEW,
    "DigitalEmployeeOwnedTrigger": OWNED_TRIGGER_VIEW,
    "DigitalEmployeeEntityWatch": ENTITY_WATCH_VIEW,
    "DigitalEmployeeTrustDecision": TRUST_DECISION_VIEW,
    "DigitalEmployeeTrustPolicy": TRUST_POLICY_VIEW,
    "DigitalEmployeeRoleTemplate": ROLE_TEMPLATE_VIEW,
    "DigitalEmployeeConsolidationResult": CONSOLIDATION_RESULT_VIEW,
    "DigitalEmployeeSplitToBackofficeResult": SPLIT_TO_BACKOFFICE_RESULT_VIEW,
    "DigitalEmployeeWarRoomResult": WARROOM_RESULT_VIEW,
    "DigitalEmployeeMeetingBriefResult": MEETING_BRIEF_RESULT_VIEW,
    "DigitalEmployeeBlueprintExportResult": BLUEPRINT_EXPORT_VIEW,
    "DigitalEmployeeBlueprintImportResult": BLUEPRINT_IMPORT_VIEW,
    "DigitalEmployeeBlueprintRollbackResult": BLUEPRINT_ROLLBACK_VIEW,
}
RESULTS: dict[str, dict] = {}


def _op(action: str, summary: str, detail: str, request: dict, result: dict, *, risk: str = "write") -> Operation:
    description = f"{summary} {detail}".strip() if detail else summary
    return Operation(
        "digital_employees." + action,
        "POST",
        "/api/v1/digital_employees/" + action,
        summary,
        description,
        request,
        result,
        risk=risk,
        operator_only=True,
        level=ActionLevel.INSIDE,
    )


OPERATIONS = (
    _op(
        "playbooks_list",
        "List on-demand Playbooks for a Digital Employee.",
        "Optionally filtered by manager_id or enabled state. Operator only.",
        _object({"manager_id": _STR, "enabled_only": _BOOL}, [], closed=True),
        _object({"playbooks": _array(PLAYBOOK_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "playbooks_upsert",
        "Create or update an on-demand Playbook for a Digital Employee.",
        "Upserts by (manager_id, slug) and increments version on updates. Operator only.",
        _object(
            {
                "playbook_id": _STR,
                "manager_id": _NON_EMPTY,
                "slug": _NON_EMPTY,
                "title": _NON_EMPTY,
                "trigger_keywords": _array(_STR),
                "sop_markdown": _STR,
                "required_tools": _array(_STR),
                "stakes_level": _STAKES,
                "enabled": _BOOL,
            },
            ["manager_id", "slug", "title"],
            closed=True,
        ),
        _object({"playbook": PLAYBOOK_VIEW}, closed=True),
    ),
    _op(
        "playbooks_delete",
        "Delete a Digital Employee Playbook by playbook_id.",
        "Operator only.",
        _object({"playbook_id": _NON_EMPTY}, ["playbook_id"], closed=True),
        _object({"deleted": _STR}, closed=True),
    ),
    _op(
        "playbooks_match",
        "Select turn-relevant Playbooks for a query under a strict character budget.",
        "Returns matched Playbooks and bounded injection markdown. Operator only.",
        _object(
            {
                "manager_id": _NON_EMPTY,
                "query_text": _STR,
                "max_playbooks": {"type": "integer", "minimum": 1, "maximum": 10},
                "max_chars": {"type": "integer", "minimum": 100, "maximum": 16000},
            },
            ["manager_id", "query_text"],
            closed=True,
        ),
        _object(
            {
                "matches": _array(MATCHED_PLAYBOOK_VIEW),
                "rendered_markdown": _STR,
            },
            closed=True,
        ),
        risk="read",
    ),
    _op(
        "triggers_list",
        "List schedules and webhooks owned by a Digital Employee.",
        "Optionally filtered by manager_id or trigger_kind. Operator only.",
        _object({"manager_id": _STR, "trigger_kind": _TRIGGER_KIND}, [], closed=True),
        _object({"triggers": _array(OWNED_TRIGGER_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "triggers_bind",
        "Bind exclusive ownership of a schedule or webhook trigger to a Digital Employee.",
        "Fails with 409 if owned by another manager. Operator only.",
        _object(
            {
                "binding_id": _STR,
                "manager_id": _NON_EMPTY,
                "trigger_kind": _TRIGGER_KIND,
                "trigger_id": _NON_EMPTY,
            },
            ["manager_id", "trigger_kind", "trigger_id"],
            closed=True,
        ),
        _object({"trigger": OWNED_TRIGGER_VIEW}, closed=True),
    ),
    _op(
        "triggers_unbind",
        "Unbind a schedule or webhook trigger from its Digital Employee.",
        "Matches by binding_id or (trigger_kind, trigger_id). Operator only.",
        _object(
            {
                "binding_id": _STR,
                "manager_id": _STR,
                "trigger_kind": _TRIGGER_KIND,
                "trigger_id": _STR,
            },
            [],
            closed=True,
        ),
        _object({"deleted": _STR}, closed=True),
    ),
    _op(
        "watches_list",
        "List durable EntityWatch records for a Digital Employee.",
        "Optionally filtered by manager_id, state, or entity_kind. Operator only.",
        _object({"manager_id": _STR, "state": _WATCH_STATE, "entity_kind": _STR}, [], closed=True),
        _object({"watches": _array(ENTITY_WATCH_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "watches_upsert",
        "Create or update an EntityWatch tracked by a Digital Employee.",
        "Upserts by (manager_id, entity_kind, entity_ref). Operator only.",
        _object(
            {
                "watch_id": _STR,
                "manager_id": _NON_EMPTY,
                "entity_kind": _NON_EMPTY,
                "entity_ref": _NON_EMPTY,
                "state": _WATCH_STATE,
                "last_fingerprint": _STR,
                "attempt_count": {"type": "integer", "minimum": 0},
                "max_attempts": {"type": "integer", "minimum": 1, "maximum": 20},
                "human_takeover": _BOOL,
                "bot_allowlist": _array(_STR),
                "metadata": _OBJ,
            },
            ["manager_id", "entity_kind", "entity_ref"],
            closed=True,
        ),
        _object({"watch": ENTITY_WATCH_VIEW}, closed=True),
    ),
    _op(
        "watches_transition",
        "Advance an EntityWatch state with transition validation and safety breakers.",
        "Enforces validated transitions, human-takeover auto-pause, and 3-strike circuit breaker. Operator only.",
        _object(
            {
                "watch_id": _NON_EMPTY,
                "target_state": _WATCH_STATE,
                "fingerprint": _STR,
                "increment_attempt": _BOOL,
                "reset_attempts": _BOOL,
                "clear_human_takeover": _BOOL,
                "record_human_activity": _BOOL,
                "actor": _STR,
                "summary": _STR,
                "reason": _STR,
            },
            ["watch_id"],
            closed=True,
        ),
        _object({"watch": ENTITY_WATCH_VIEW, "circuit_breaker_tripped": _BOOL}, closed=True),
    ),
    _op(
        "watches_verify_fingerprint",
        "Verify an EntityWatch fingerprint before executing an approved action.",
        "Returns 409 fingerprint_drifted on mismatch. Operator only.",
        _object(
            {
                "watch_id": _NON_EMPTY,
                "expected_fingerprint": _NON_EMPTY,
            },
            ["watch_id", "expected_fingerprint"],
            closed=True,
        ),
        _object(
            {
                "verified": _BOOL,
                "watch_id": _STR,
                "fingerprint": _STR,
                "state": _WATCH_STATE,
                "action_permitted": _BOOL,
            },
            closed=True,
        ),
        risk="read",
    ),
    _op(
        "trust_list",
        "List L0-L3 trust graduation policies and effective clamped decisions.",
        "Optionally filtered by manager_id. Operator only.",
        _object({"manager_id": _STR}, [], closed=True),
        _object({"policies": _array(TRUST_POLICY_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "trust_set",
        "Set or update an L0-L3 trust graduation policy for an action class.",
        "High and critical stakes always remain clamped to L1_confirm. Operator only.",
        _object(
            {
                "policy_id": _STR,
                "manager_id": _NON_EMPTY,
                "action_class": _NON_EMPTY,
                "stakes_level": _STAKES,
                "autonomy_level": _AUTONOMY,
                "auto_demote_threshold": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            ["manager_id", "action_class"],
            closed=True,
        ),
        _object({"policy": TRUST_POLICY_VIEW}, closed=True),
    ),
    _op(
        "trust_record_outcome",
        "Record a trust outcome and run the auto-demotion circuit breaker.",
        "Accepts approved, rejected, failed, or rolled_back and demotes on consecutive failures. Operator only.",
        _object(
            {
                "manager_id": _NON_EMPTY,
                "action_class": _NON_EMPTY,
                "outcome": _OUTCOME,
            },
            ["manager_id", "action_class", "outcome"],
            closed=True,
        ),
        _object(
            {
                "policy": TRUST_POLICY_VIEW,
                "outcome": _OUTCOME,
                "previous_autonomy": _AUTONOMY,
                "new_autonomy": _AUTONOMY,
                "demoted": _BOOL,
                "promotion_eligible": _BOOL,
                "reason": _STR,
            },
            closed=True,
        ),
    ),
    _op(
        "role_templates_list",
        "List built-in safe Digital Employee role templates.",
        "Includes read_only_investigator and pr_review_guardian. Operator only.",
        _object({}, [], closed=True),
        _object({"templates": _array(ROLE_TEMPLATE_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "apply_role_template",
        "Apply a built-in safe role template's Playbooks and Trust Matrix.",
        "Populates Playbooks and Trust Policies for the chosen Digital Employee. Operator only.",
        _object(
            {
                "manager_id": _NON_EMPTY,
                "template_id": _NON_EMPTY,
            },
            ["manager_id", "template_id"],
            closed=True,
        ),
        _object(
            {
                "manager_id": _STR,
                "template": ROLE_TEMPLATE_VIEW,
                "playbooks": _array(PLAYBOOK_VIEW),
                "trust_policies": _array(TRUST_POLICY_VIEW),
            },
            closed=True,
        ),
    ),
    _op(
        "scratchpad_tidy",
        "Run deterministic zero-tool Tidy-up on a Digital Employee's working scratchpad.",
        "Strictly scoped to ephemeral scratchpad entries; never mutates vault or Playbooks. Operator only.",
        _object(
            {
                "manager_id": _NON_EMPTY,
                "max_active": {"type": "integer", "minimum": 0, "maximum": 500},
                "stale_days": {"type": "integer", "minimum": 0, "maximum": 365},
                "dry_run": _BOOL,
            },
            ["manager_id"],
            closed=True,
        ),
        _object(
            {
                "manager_id": _STR,
                "dry_run": _BOOL,
                "batch_id": _STR,
                "archived_count": _INT,
                "archive_entry_ids": _array(_STR),
                "kept_entry_ids": _array(_STR),
                "reasons": _OBJ,
                "total_active_before": _INT,
                "total_active_after": _INT,
            },
            closed=True,
        ),
    ),
    _op(
        "scratchpad_undo",
        "Undo a working-scratchpad Tidy-up batch and restore archived entries.",
        "Restores entries archived under batch_id. Operator only.",
        _object(
            {
                "batch_id": _NON_EMPTY,
                "manager_id": _STR,
            },
            ["batch_id"],
            closed=True,
        ),
        _object(
            {
                "batch_id": _STR,
                "restored_count": _INT,
                "restored_entry_ids": _array(_STR),
            },
            closed=True,
        ),
    ),
    _op(
        "consolidate_managers",
        "Consolidate scenario Managers into the primary Digital Employee.",
        (
            "Defaults to dry_run=true preview; compiles Playbooks, migrates templates, routing, "
            "triggers, aliases and active Work Ledger items, and retires sources without deleting history. "
            "Operator only."
        ),
        _object(
            {
                "source_manager_ids": _array(_NON_EMPTY),
                "include_explicit_only": _BOOL,
                "include_disabled": _BOOL,
                "rename_default_to": _NULL_STR,
                "dry_run": _BOOL,
            },
            [],
            closed=True,
        ),
        CONSOLIDATION_RESULT_VIEW,
    ),
    _op(
        "split_to_backoffice",
        "Split domain workload from the default Manager into a back-office Digital Employee.",
        (
            "Resets id='manager' into the Built-in Front-Desk Secretary while atomically extracting "
            "domain templates, Playbooks, chat bindings, routing rules, triggers, watches, and active "
            "Work Ledger items into a dedicated explicit_only back-office Digital Employee. Operator only."
        ),
        _object(
            {
                "target_key": _NON_EMPTY,
                "target_name": _NULL_STR,
                "secretary_name": _STR,
                "keep_template_keys": _array(_STR),
                "move_templates": _BOOL,
                "move_playbooks": _BOOL,
                "move_bindings_and_rules": _BOOL,
                "enable_delegation": _BOOL,
                "dry_run": _BOOL,
            },
            ["target_key"],
            closed=True,
        ),
        SPLIT_TO_BACKOFFICE_RESULT_VIEW,
    ),
    _op(
        "generate_warroom",
        "Generate an Oncall 30s Three-Diagnostics stop-loss War-Room card.",
        (
            "Concurrently aggregates active incidents, EntityWatches, failed/blocked tasks, and inbound events "
            "under a hard <=30s timeout with graceful partial degradation. Zero model calls. Operator only."
        ),
        _object(
            {
                "manager_id": _STR,
                "project_id": _STR,
                "symptom": _STR,
                "lookback_hours": {"type": "integer", "minimum": 1, "maximum": 336},
                "timeout_seconds": {"type": "number", "minimum": 0.05, "maximum": 30},
            },
            [],
            closed=True,
        ),
        WARROOM_RESULT_VIEW,
        risk="read",
    ),
    _op(
        "generate_meeting_brief",
        "Generate a Pre-Meeting 5-Min Context Brief with a <=200-char headline.",
        (
            "Correlates recent tasks, active watches, incidents, and open ledger items into a concise brief "
            "with progress, open risks, decisions needed, and suggested questions. Operator only."
        ),
        _object(
            {
                "title": _STR,
                "topic": _STR,
                "manager_id": _STR,
                "project_id": _STR,
                "participants": _array(_STR),
                "lookback_hours": {"type": "integer", "minimum": 1, "maximum": 336},
            },
            [],
            closed=True,
        ),
        MEETING_BRIEF_RESULT_VIEW,
        risk="read",
    ),
    _op(
        "blueprint_export",
        "Export a sanitized, SHA-256-verified Digital Employee blueprint bundle.",
        (
            "Produces schema looper-employee-blueprint/v1 (.looper-employee.json) with secrets, local paths, "
            "personal emails, and private URLs strictly redacted. Operator only."
        ),
        _object(
            {
                "employee_id": _STR,
                "manager_id": _STR,
            },
            [],
            closed=True,
        ),
        BLUEPRINT_EXPORT_VIEW,
        risk="read",
    ),
    _op(
        "blueprint_import",
        "Preview (dry_run=true default) or apply a Digital Employee blueprint bundle.",
        (
            "Verifies schema looper-employee-blueprint/v1, SHA-256 digest, and secret/path hygiene. "
            "Creates a persisted pre-import rollback snapshot before applying when dry_run=false. Operator only."
        ),
        _object(
            {
                "blueprint_json": {"oneOf": [_STR, _OBJ]},
                "target_employee_id": _STR,
                "manager_id": _STR,
                "dry_run": _BOOL,
                "apply_watch_templates": _BOOL,
            },
            ["blueprint_json"],
            closed=True,
        ),
        BLUEPRINT_IMPORT_VIEW,
    ),
    _op(
        "blueprint_rollback",
        "Roll back a Digital Employee to a persisted pre-import blueprint snapshot.",
        "Restores employee profile fields, Playbooks, and Trust Policies from snapshot_id. Operator only.",
        _object(
            {
                "snapshot_id": _NON_EMPTY,
            },
            ["snapshot_id"],
            closed=True,
        ),
        BLUEPRINT_ROLLBACK_VIEW,
    ),
    _op(
        "soul_assembly",
        "Assemble a Digital Employee's initial startup prompt pipeline and synthesized SOUL.md view.",
        (
            "Read-only initial-state inspector showing the ordered startup prompt layers, audience isolation "
            "(operator/group/client), optional sample-message Playbook trigger match, and synthesized SOUL.md. "
            "Zero model calls. Operator only."
        ),
        _object(
            {
                "manager_id": _STR,
                "audience": _SOUL_AUDIENCE,
                "sample_message": _STR,
                "max_playbooks": {"type": "integer", "minimum": 1, "maximum": 10},
                "max_playbook_chars": {"type": "integer", "minimum": 200, "maximum": 20000},
            },
            [],
            closed=True,
        ),
        SOUL_ASSEMBLY_VIEW,
        risk="read",
    ),
)


def _with_trust_decision(policy_row: dict) -> dict:
    decision = trust_graduation.evaluate_autonomy(policy_row)
    return {**policy_row, "decision": decision.to_dict()}


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.rsplit(".", 1)[1]
    try:
        if action == "playbooks_list":
            rows = await db_autonomy.list_playbooks(
                arguments.get("manager_id"),
                enabled_only=bool(arguments.get("enabled_only", False)),
            )
            return {"playbooks": rows}

        if action == "playbooks_upsert":
            slug = playbooks.normalize_slug(arguments["slug"])
            row = await db_autonomy.upsert_playbook(
                playbook_id=arguments.get("playbook_id"),
                manager_id=arguments["manager_id"].strip(),
                slug=slug,
                title=arguments["title"].strip(),
                trigger_keywords=arguments.get("trigger_keywords", ()),
                sop_markdown=arguments.get("sop_markdown", ""),
                required_tools=arguments.get("required_tools", ()),
                stakes_level=arguments.get("stakes_level", "medium"),
                enabled=arguments.get("enabled", True),
            )
            return {"playbook": row}

        if action == "playbooks_delete":
            deleted = await db_autonomy.delete_playbook(arguments["playbook_id"])
            if deleted is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, f"playbook {arguments['playbook_id']!r} not found")
            return {"deleted": deleted["playbook_id"]}

        if action == "playbooks_match":
            rows = await db_autonomy.list_playbooks(arguments["manager_id"], enabled_only=True)
            max_playbooks = int(arguments.get("max_playbooks", playbooks.DEFAULT_MAX_PLAYBOOKS))
            max_chars = int(arguments.get("max_chars", playbooks.DEFAULT_MAX_PLAYBOOK_CHARS))
            matched = playbooks.select_relevant_playbooks(
                rows,
                arguments["query_text"],
                max_playbooks=max_playbooks,
                max_chars=max_chars,
            )
            rendered = playbooks.render_playbook_injection(matched, max_chars=max_chars)
            return {
                "matches": [m.to_dict() for m in matched],
                "rendered_markdown": rendered,
            }

        if action == "triggers_list":
            rows = await db_autonomy.list_owned_triggers(
                arguments.get("manager_id"),
                trigger_kind=arguments.get("trigger_kind"),
            )
            return {"triggers": rows}

        if action == "triggers_bind":
            try:
                row = await db_autonomy.bind_owned_trigger(
                    binding_id=arguments.get("binding_id"),
                    manager_id=arguments["manager_id"].strip(),
                    trigger_kind=arguments["trigger_kind"],
                    trigger_id=arguments["trigger_id"].strip(),
                )
            except PermissionError as exc:
                raise PublicOpError(ErrorCode.CONFLICT, str(exc)) from None
            return {"trigger": row}

        if action == "triggers_unbind":
            deleted = await db_autonomy.unbind_owned_trigger(
                binding_id=arguments.get("binding_id"),
                manager_id=arguments.get("manager_id"),
                trigger_kind=arguments.get("trigger_kind"),
                trigger_id=arguments.get("trigger_id"),
            )
            if deleted is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, "owned trigger binding not found")
            return {"deleted": deleted["binding_id"]}

        if action == "watches_list":
            rows = await db_autonomy.list_watches(
                arguments.get("manager_id"),
                state=arguments.get("state"),
                entity_kind=arguments.get("entity_kind"),
            )
            return {"watches": rows}

        if action == "watches_upsert":
            row = await db_autonomy.upsert_watch(
                watch_id=arguments.get("watch_id"),
                manager_id=arguments["manager_id"].strip(),
                entity_kind=arguments["entity_kind"].strip(),
                entity_ref=arguments["entity_ref"].strip(),
                state=arguments.get("state", entity_watch.WatchState.WATCHING.value),
                last_fingerprint=arguments.get("last_fingerprint", "").strip(),
                attempt_count=int(arguments.get("attempt_count", 0)),
                max_attempts=int(arguments.get("max_attempts", 3)),
                human_takeover=bool(arguments.get("human_takeover", False)),
                bot_allowlist=arguments.get("bot_allowlist", ()),
                metadata=arguments.get("metadata") or {},
            )
            return {"watch": row}

        if action == "watches_transition":
            existing = await db_autonomy.get_watch(arguments["watch_id"])
            if existing is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, f"entity watch {arguments['watch_id']!r} not found")
            tripped = False
            if arguments.get("record_human_activity"):
                updated_model = entity_watch.record_human_activity(
                    existing,
                    actor=arguments.get("actor", ""),
                    summary=arguments.get("summary", ""),
                )
            else:
                target_state = arguments.get("target_state")
                if not target_state:
                    raise PublicOpError(
                        ErrorCode.INVALID,
                        "provide target_state or set record_human_activity=true",
                    )
                updated_model, tripped = entity_watch.transition_watch(
                    existing,
                    target_state,
                    fingerprint=arguments.get("fingerprint"),
                    increment_attempt=bool(arguments.get("increment_attempt", False)),
                    reset_attempts=bool(arguments.get("reset_attempts", False)),
                    clear_human_takeover=bool(arguments.get("clear_human_takeover", False)),
                    reason=arguments.get("reason", ""),
                )
            persisted = await db_autonomy.update_watch(
                existing["watch_id"],
                state=updated_model.state.value,
                last_fingerprint=updated_model.last_fingerprint,
                attempt_count=updated_model.attempt_count,
                max_attempts=updated_model.max_attempts,
                human_takeover=updated_model.human_takeover,
                bot_allowlist=updated_model.bot_allowlist,
                metadata=updated_model.metadata,
            )
            return {"watch": persisted, "circuit_breaker_tripped": tripped}

        if action == "watches_verify_fingerprint":
            existing = await db_autonomy.get_watch(arguments["watch_id"])
            if existing is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, f"entity watch {arguments['watch_id']!r} not found")
            return entity_watch.verify_action_fingerprint(
                existing,
                arguments["expected_fingerprint"],
            )

        if action == "trust_list":
            rows = await db_autonomy.list_trust_policies(arguments.get("manager_id"))
            return {"policies": [_with_trust_decision(row) for row in rows]}

        if action == "trust_set":
            manager_id = arguments["manager_id"].strip()
            action_class = arguments["action_class"].strip()
            existing = await db_autonomy.get_trust_policy(manager_id, action_class)
            row = await db_autonomy.upsert_trust_policy(
                policy_id=arguments.get("policy_id") or (existing["policy_id"] if existing else None),
                manager_id=manager_id,
                action_class=action_class,
                stakes_level=arguments.get("stakes_level", existing["stakes_level"] if existing else "medium"),
                autonomy_level=arguments.get(
                    "autonomy_level",
                    existing["autonomy_level"] if existing else trust_graduation.AutonomyLevel.L1_CONFIRM.value,
                ),
                consecutive_successes=existing["consecutive_successes"] if existing else 0,
                consecutive_rejections=existing["consecutive_rejections"] if existing else 0,
                auto_demote_threshold=int(
                    arguments.get(
                        "auto_demote_threshold",
                        existing["auto_demote_threshold"] if existing else 2,
                    )
                ),
            )
            return {"policy": _with_trust_decision(row)}

        if action == "trust_record_outcome":
            manager_id = arguments["manager_id"].strip()
            action_class = arguments["action_class"].strip()
            existing = await db_autonomy.get_trust_policy(manager_id, action_class)
            if existing is None:
                raise PublicOpError(
                    ErrorCode.NOT_FOUND,
                    f"trust policy for ({manager_id!r}, {action_class!r}) not found",
                )
            outcome_result = trust_graduation.record_trust_outcome(
                existing,
                outcome=arguments["outcome"],
            )
            updated_row = await db_autonomy.upsert_trust_policy(
                policy_id=existing["policy_id"],
                manager_id=manager_id,
                action_class=action_class,
                stakes_level=outcome_result.policy.stakes_level.value,
                autonomy_level=outcome_result.policy.autonomy_level.value,
                consecutive_successes=outcome_result.policy.consecutive_successes,
                consecutive_rejections=outcome_result.policy.consecutive_rejections,
                auto_demote_threshold=outcome_result.policy.auto_demote_threshold,
            )
            return {
                "policy": _with_trust_decision(updated_row),
                "outcome": outcome_result.outcome.value,
                "previous_autonomy": outcome_result.previous_autonomy.value,
                "new_autonomy": outcome_result.new_autonomy.value,
                "demoted": outcome_result.demoted,
                "promotion_eligible": outcome_result.promotion_eligible,
                "reason": outcome_result.reason,
            }

        if action == "role_templates_list":
            return {"templates": playbooks.list_role_templates()}

        if action == "apply_role_template":
            manager_id = arguments["manager_id"].strip()
            try:
                template = playbooks.get_role_template(arguments["template_id"].strip())
            except KeyError as exc:
                raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
            applied_playbooks = []
            for pb in template.playbooks:
                applied_playbooks.append(
                    await db_autonomy.upsert_playbook(
                        manager_id=manager_id,
                        slug=pb.slug,
                        title=pb.title,
                        trigger_keywords=pb.trigger_keywords,
                        sop_markdown=pb.sop_markdown,
                        required_tools=pb.required_tools,
                        stakes_level=pb.stakes_level,
                        enabled=True,
                    )
                )
            applied_policies = []
            for tp in template.trust_policies:
                row = await db_autonomy.upsert_trust_policy(
                    manager_id=manager_id,
                    action_class=tp.action_class,
                    stakes_level=tp.stakes_level,
                    autonomy_level=tp.autonomy_level,
                    consecutive_successes=0,
                    consecutive_rejections=0,
                    auto_demote_threshold=tp.auto_demote_threshold,
                )
                applied_policies.append(_with_trust_decision(row))
            return {
                "manager_id": manager_id,
                "template": template.to_dict(),
                "playbooks": applied_playbooks,
                "trust_policies": applied_policies,
            }

        if action == "scratchpad_tidy":
            manager_id = arguments["manager_id"].strip()
            max_active = int(arguments.get("max_active", trust_graduation.DEFAULT_SCRATCHPAD_MAX_ACTIVE))
            stale_days = int(arguments.get("stale_days", trust_graduation.DEFAULT_SCRATCHPAD_STALE_DAYS))
            dry_run = bool(arguments.get("dry_run", False))
            entries = await db_autonomy.list_scratchpad_entries(manager_id, include_archived=False)
            plan = trust_graduation.plan_scratchpad_tidy(
                entries,
                max_active=max_active,
                stale_days=stale_days,
            )
            archived_rows = []
            if not dry_run and plan.archive_entry_ids:
                archived_rows = await db_autonomy.apply_scratchpad_tidy_batch(
                    manager_id,
                    plan.archive_entry_ids,
                    plan.batch_id,
                )
            archived_count = len(plan.archive_entry_ids) if dry_run else len(archived_rows)
            return {
                "manager_id": manager_id,
                "dry_run": dry_run,
                "batch_id": plan.batch_id,
                "archived_count": archived_count,
                "archive_entry_ids": list(plan.archive_entry_ids),
                "kept_entry_ids": list(plan.kept_entry_ids),
                "reasons": dict(plan.reasons),
                "total_active_before": plan.total_active_before,
                "total_active_after": plan.total_active_after,
            }

        if action == "scratchpad_undo":
            result = await trust_graduation.undo_tidy_batch(
                arguments["batch_id"],
                manager_id=arguments.get("manager_id"),
            )
            return {
                "batch_id": result["batch_id"],
                "restored_count": result["restored_count"],
                "restored_entry_ids": result["restored_entry_ids"],
            }

        if action == "consolidate_managers":
            dry_run = bool(arguments.get("dry_run", True))
            rename_default_to = (
                arguments["rename_default_to"]
                if "rename_default_to" in arguments
                else manager_consolidation.DEFAULT_UNIFIED_NAME
            )
            try:
                return await manager_consolidation.consolidate_managers(
                    source_manager_ids=arguments.get("source_manager_ids"),
                    include_explicit_only=bool(arguments.get("include_explicit_only", False)),
                    include_disabled=bool(arguments.get("include_disabled", True)),
                    rename_default_to=rename_default_to,
                    dry_run=dry_run,
                    fleet=getattr(server, "_managers", None),
                )
            except LookupError as exc:
                raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None

        if action == "split_to_backoffice":
            keep_template_keys = (
                arguments["keep_template_keys"]
                if "keep_template_keys" in arguments
                else ("bugfix",)
            )
            secretary_name = (
                arguments["secretary_name"]
                if "secretary_name" in arguments
                else manager_consolidation.DEFAULT_SECRETARY_NAME
            )
            try:
                return await manager_consolidation.split_to_backoffice(
                    target_key=arguments["target_key"],
                    target_name=arguments.get("target_name"),
                    secretary_name=secretary_name,
                    keep_template_keys=keep_template_keys,
                    move_templates=bool(arguments.get("move_templates", True)),
                    move_playbooks=bool(arguments.get("move_playbooks", True)),
                    move_bindings_and_rules=bool(arguments.get("move_bindings_and_rules", True)),
                    enable_delegation=bool(arguments.get("enable_delegation", True)),
                    dry_run=bool(arguments.get("dry_run", False)),
                    fleet=getattr(server, "_managers", None),
                )
            except LookupError as exc:
                raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None

        if action == "generate_warroom":
            return await warroom_and_brief.generate_warroom(
                manager_id=arguments.get("manager_id"),
                project_id=arguments.get("project_id"),
                symptom=str(arguments.get("symptom") or ""),
                lookback_hours=int(arguments.get("lookback_hours", warroom_and_brief.DEFAULT_WARROOM_LOOKBACK_HOURS)),
                timeout_seconds=float(
                    arguments.get("timeout_seconds", warroom_and_brief.DEFAULT_WARROOM_BUDGET_SECONDS)
                ),
            )

        if action == "generate_meeting_brief":
            return await warroom_and_brief.generate_meeting_brief(
                title=str(arguments.get("title") or ""),
                topic=str(arguments.get("topic") or ""),
                manager_id=arguments.get("manager_id"),
                project_id=arguments.get("project_id"),
                participants=arguments.get("participants") or (),
                lookback_hours=int(arguments.get("lookback_hours", warroom_and_brief.DEFAULT_BRIEF_LOOKBACK_HOURS)),
            )

        if action == "blueprint_export":
            emp_id = str(arguments.get("employee_id") or arguments.get("manager_id") or "manager").strip()
            try:
                return await employee_blueprint.blueprint_export(employee_id=emp_id)
            except LookupError as exc:
                raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None

        if action == "blueprint_import":
            target_id = arguments.get("target_employee_id") or arguments.get("manager_id")
            dry_run = bool(arguments.get("dry_run", True))
            try:
                return await employee_blueprint.blueprint_import(
                    blueprint_json=arguments["blueprint_json"],
                    target_employee_id=str(target_id).strip() if target_id else None,
                    dry_run=dry_run,
                    apply_watch_templates=bool(arguments.get("apply_watch_templates", False)),
                )
            except LookupError as exc:
                raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None

        if action == "blueprint_rollback":
            try:
                return await employee_blueprint.blueprint_rollback(
                    snapshot_id=str(arguments["snapshot_id"]).strip(),
                )
            except LookupError as exc:
                raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None

        if action == "soul_assembly":
            try:
                return await employee_soul_assembly.assemble_employee_soul(
                    manager_id=str(arguments.get("manager_id") or "manager").strip() or "manager",
                    audience=str(arguments.get("audience") or "operator"),
                    sample_message=str(arguments.get("sample_message") or ""),
                    max_playbooks=int(arguments.get("max_playbooks", playbooks.DEFAULT_MAX_PLAYBOOKS)),
                    max_playbook_chars=int(
                        arguments.get("max_playbook_chars", playbooks.DEFAULT_MAX_PLAYBOOK_CHARS)
                    ),
                )
            except LookupError as exc:
                raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None

        raise PublicOpError(ErrorCode.INVALID, f"unknown action: {action}")
    except entity_watch.FingerprintDriftError as exc:
        raise PublicOpError(
            ErrorCode.FINGERPRINT_DRIFTED,
            str(exc),
            details={
                "watch_id": exc.watch_id,
                "expected_fingerprint": exc.expected_fingerprint,
                "actual_fingerprint": exc.actual_fingerprint,
            },
        ) from None
    except entity_watch.InvalidWatchTransitionError as exc:
        raise PublicOpError(ErrorCode.CONFLICT, str(exc)) from None
    except (entity_watch.WatchError, ValueError) as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
