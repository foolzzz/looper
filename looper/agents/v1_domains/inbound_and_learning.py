"""Operator-only Unified InboundEvent Bus & Diff-Gated Learning API.

Exposes:
- ``/api/v1/inbound_bus/ingest`` (``inbound_bus.ingest``)
- ``/api/v1/inbound_bus/events_list`` (``inbound_bus.events_list``)
- ``/api/v1/inbound_bus/github_ingest`` (``inbound_bus.github_ingest``)
- ``/api/v1/learning_proposals/list`` (``learning_proposals.list``)
- ``/api/v1/learning_proposals/create`` (``learning_proposals.create``)
- ``/api/v1/learning_proposals/decide`` (``learning_proposals.decide``)
"""

from __future__ import annotations

import json

from ...db import inbound_bus_and_learning as db_inbound
from .. import github_connector, inbound_bus, learning_flywheel
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError
from .digital_employees import ENTITY_WATCH_VIEW, PLAYBOOK_VIEW

_SOURCE_KIND = {"type": "string", "enum": [item.value for item in inbound_bus.SourceKind]}
_DECISION = {"type": "string", "enum": [item.value for item in inbound_bus.EventDecision]}
_GITHUB_EVENT = {"type": "string", "enum": sorted(github_connector.SUPPORTED_GITHUB_EVENTS)}
_TARGET_KIND = {"type": "string", "enum": [item.value for item in learning_flywheel.ProposalTargetKind]}
_PROPOSAL_STATUS = {"type": "string", "enum": [item.value for item in learning_flywheel.ProposalStatus]}
_PROPOSAL_DECISION = {"type": "string", "enum": [item.value for item in learning_flywheel.ProposalDecision]}
_NON_EMPTY = {"type": "string", "minLength": 1}


def _nullable(schema: dict) -> dict:
    return {"anyOf": [schema, {"type": "null"}]}


INBOUND_EVENT_LOG_VIEW = _object(
    {
        "event_id": _STR,
        "dedupe_key": _STR,
        "source_kind": _SOURCE_KIND,
        "source_ref": _STR,
        "subject_key": _STR,
        "author_id": _STR,
        "is_self_bot": _BOOL,
        "routed_manager_id": _NULL_STR,
        "watch_id": _NULL_STR,
        "decision": _DECISION,
        "payload_summary": _OBJ,
        "created_at": _NULL_STR,
    },
    closed=True,
)

INBOUND_DISPATCH_RESULT_VIEW = _object(
    {
        "decision": _DECISION,
        "deduped": _BOOL,
        "event": INBOUND_EVENT_LOG_VIEW,
        "routed_manager_id": _NULL_STR,
        "watch": _nullable(ENTITY_WATCH_VIEW),
        "effective_capabilities": _array(_STR),
        "reason": _STR,
    },
    closed=True,
)

LEARNING_PROPOSAL_VIEW = _object(
    {
        "proposal_id": _STR,
        "manager_id": _STR,
        "target_kind": _TARGET_KIND,
        "target_ref": _STR,
        "title": _STR,
        "rationale": _STR,
        "base_sha256": _STR,
        "proposed_diff": _STR,
        "proposed_content": _STR,
        "status": _PROPOSAL_STATUS,
        "reviewer_note": _STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

SCHEMAS = {
    "InboundEventLog": INBOUND_EVENT_LOG_VIEW,
    "InboundDispatchResult": INBOUND_DISPATCH_RESULT_VIEW,
    "LearningProposal": LEARNING_PROPOSAL_VIEW,
}
RESULTS: dict[str, dict] = {}


def _op(
    operation_id: str,
    path: str,
    summary: str,
    detail: str,
    request: dict,
    result: dict,
    *,
    risk: str = "write",
    credential_write: bool = False,
) -> Operation:
    description = f"{summary} {detail}".strip() if detail else summary
    return Operation(
        operation_id,
        "POST",
        path,
        summary,
        description,
        request,
        result,
        risk=risk,
        operator_only=True,
        credential_write=credential_write,
        level=ActionLevel.INSIDE,
    )


OPERATIONS = (
    _op(
        "inbound_bus.ingest",
        "/api/v1/inbound_bus/ingest",
        "Ingest a unified InboundEvent through the Global Routing Phase 3 bus.",
        "Enforces deduplication, anti-self-loop guard, monotonic capability ceiling, and EntityWatch rules. Operator only.",
        _object(
            {
                "source_kind": _SOURCE_KIND,
                "dedupe_key": _NON_EMPTY,
                "source_ref": _STR,
                "subject_key": _STR,
                "author_id": _STR,
                "is_bot": _BOOL,
                "is_human_takeover_signal": _BOOL,
                "routed_manager_id": _NULL_STR,
                "entity_kind": _STR,
                "entity_ref": _STR,
                "fingerprint": _STR,
                "title": _STR,
                "body": _STR,
                "payload_summary": _OBJ,
                "manager_capabilities": _array(_STR),
                "source_capability_ceiling": _array(_STR),
                "bot_identities": _array(_STR),
            },
            ["source_kind", "dedupe_key"],
            closed=True,
        ),
        INBOUND_DISPATCH_RESULT_VIEW,
    ),
    _op(
        "inbound_bus.events_list",
        "/api/v1/inbound_bus/events_list",
        "List persisted InboundEvent Bus audit log entries.",
        "Optionally filtered by manager_id, source_kind, decision, or subject_key. Operator only.",
        _object(
            {
                "manager_id": _STR,
                "source_kind": _SOURCE_KIND,
                "decision": _DECISION,
                "subject_key": _STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"events": _array(INBOUND_EVENT_LOG_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "inbound_bus.github_ingest",
        "/api/v1/inbound_bus/github_ingest",
        "Verify and ingest a native GitHub Issues or Pull Request webhook event.",
        "Supports constant-time HMAC-SHA256 verification, PR fingerprints, and human-takeover auto-pause. Operator only.",
        _object(
            {
                "event_type": _GITHUB_EVENT,
                "payload": _OBJ,
                "delivery_id": _STR,
                "signature_header": _STR,
                "webhook_secret": _STR,
                "raw_body": _STR,
                "fingerprint_scope": _STR,
                "routed_manager_id": _NULL_STR,
                "manager_capabilities": _array(_STR),
                "source_capability_ceiling": _array(_STR),
                "bot_identities": _array(_STR),
            },
            ["event_type", "payload"],
            closed=True,
        ),
        INBOUND_DISPATCH_RESULT_VIEW,
        credential_write=True,
    ),
    _op(
        "learning_proposals.list",
        "/api/v1/learning_proposals/list",
        "List Diff-gated self-learning proposals for a Digital Employee.",
        "Optionally filtered by manager_id, target_kind, or status. Operator only.",
        _object(
            {
                "manager_id": _STR,
                "target_kind": _TARGET_KIND,
                "status": _PROPOSAL_STATUS,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"proposals": _array(LEARNING_PROPOSAL_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "learning_proposals.create",
        "/api/v1/learning_proposals/create",
        "Create a pending Diff-gated self-learning proposal.",
        "Generates base_sha256 and unified diff; Playbook and vault proposals never auto-apply. Operator only.",
        _object(
            {
                "proposal_id": _STR,
                "manager_id": _NON_EMPTY,
                "target_kind": _TARGET_KIND,
                "target_ref": _NON_EMPTY,
                "title": _NON_EMPTY,
                "rationale": _STR,
                "current_content": _STR,
                "proposed_content": _STR,
            },
            ["manager_id", "target_kind", "target_ref", "title", "proposed_content"],
            closed=True,
        ),
        _object({"proposal": LEARNING_PROPOSAL_VIEW}, closed=True),
    ),
    _op(
        "learning_proposals.decide",
        "/api/v1/learning_proposals/decide",
        "Approve or reject a pending Diff-gated self-learning proposal.",
        "Verifies base_sha256 (409 on drift), atomically bumps Playbook version, or marks vault notes approved. Operator only.",
        _object(
            {
                "proposal_id": _NON_EMPTY,
                "decision": _PROPOSAL_DECISION,
                "reviewer_note": _STR,
                "current_content": _STR,
                "apply_to_vault": _BOOL,
            },
            ["proposal_id", "decision"],
            closed=True,
        ),
        _object(
            {
                "proposal": LEARNING_PROPOSAL_VIEW,
                "applied_playbook": _nullable(PLAYBOOK_VIEW),
                "ready_for_vault_apply": _BOOL,
                "verified_base_sha256": _STR,
                "vault_write": _nullable(
                    _object(
                        {
                            "path": _STR,
                            "sha256": _STR,
                            "commit": _NULL_STR,
                            "backend": _STR,
                        },
                        closed=True,
                    )
                ),
            },
            ["proposal", "applied_playbook", "ready_for_vault_apply", "verified_base_sha256"],
            closed=True,
        ),
    ),
)


async def run(server, operation, arguments, principal, headers):
    op_id = operation.operation_id
    try:
        if op_id == "inbound_bus.ingest":
            event = inbound_bus.InboundEvent.from_mapping(arguments)
            result = await inbound_bus.process_inbound_event(
                event,
                manager_capabilities=arguments.get("manager_capabilities"),
                bot_identities=arguments.get("bot_identities"),
            )
            return result.to_dict()

        if op_id == "inbound_bus.events_list":
            rows = await db_inbound.list_inbound_events(
                arguments.get("manager_id"),
                source_kind=arguments.get("source_kind"),
                decision=arguments.get("decision"),
                subject_key=arguments.get("subject_key"),
                limit=int(arguments.get("limit", 50)),
            )
            return {"events": rows}

        if op_id == "inbound_bus.github_ingest":
            secret = arguments.get("webhook_secret")
            if secret is not None:
                raw_body = arguments.get("raw_body")
                if raw_body is None:
                    raw_body = json.dumps(arguments["payload"], separators=(",", ":"), ensure_ascii=False)
                sig_header = arguments.get("signature_header")
                if not sig_header and headers:
                    sig_header = headers.get("x-hub-signature-256")
                if not github_connector.verify_github_signature(secret, raw_body, sig_header):
                    raise PublicOpError(ErrorCode.FORBIDDEN, "invalid GitHub webhook signature")

            parsed = github_connector.parse_github_event(
                arguments["event_type"],
                arguments["payload"],
                delivery_id=arguments.get("delivery_id", ""),
                fingerprint_scope=arguments.get("fingerprint_scope", "pr"),
                routed_manager_id=arguments.get("routed_manager_id"),
            )
            ceiling = arguments.get("source_capability_ceiling")
            if ceiling is not None:
                parsed = inbound_bus.InboundEvent.from_mapping(
                    {**parsed.to_dict(), "source_capability_ceiling": ceiling}
                )
            result = await inbound_bus.process_inbound_event(
                parsed,
                manager_capabilities=arguments.get("manager_capabilities"),
                bot_identities=arguments.get("bot_identities"),
            )
            return result.to_dict()

        if op_id == "learning_proposals.list":
            rows = await db_inbound.list_learning_proposals(
                arguments.get("manager_id"),
                target_kind=arguments.get("target_kind"),
                status=arguments.get("status"),
                limit=int(arguments.get("limit", 100)),
            )
            return {"proposals": rows}

        if op_id == "learning_proposals.create":
            manager_id = arguments["manager_id"].strip()
            target_kind = arguments["target_kind"]
            target_ref = arguments["target_ref"].strip()
            title = arguments["title"].strip()
            rationale = arguments.get("rationale", "")
            proposed_content = arguments["proposed_content"]
            current_content = arguments.get("current_content")

            if target_kind == learning_flywheel.ProposalTargetKind.PLAYBOOK.value:
                if current_content is None:
                    existing_pb = await db_inbound.find_playbook_for_proposal(manager_id, target_ref)
                    current_content = str(existing_pb["sop_markdown"]) if existing_pb is not None else ""
                proposal = learning_flywheel.create_playbook_proposal(
                    manager_id=manager_id,
                    playbook_slug=target_ref,
                    title=title,
                    current_sop_markdown=current_content,
                    proposed_sop_markdown=proposed_content,
                    rationale=rationale,
                    proposal_id=arguments.get("proposal_id"),
                )
            elif target_kind == learning_flywheel.ProposalTargetKind.KNOWLEDGE_NOTE.value:
                if current_content is None:
                    try:
                        current_content, _, _ = await learning_flywheel.read_vault_note_for_proposal(target_ref)
                    except learning_flywheel.LearningProposalError:
                        current_content = ""
                proposal = learning_flywheel.create_knowledge_note_proposal(
                    manager_id=manager_id,
                    note_path=target_ref,
                    title=title,
                    current_content=current_content or "",
                    proposed_content=proposed_content,
                    rationale=rationale,
                    proposal_id=arguments.get("proposal_id"),
                )
            else:
                proposal = learning_flywheel.create_routing_rule_proposal(
                    manager_id=manager_id,
                    rule_ref=target_ref,
                    title=title,
                    current_content=current_content or "",
                    proposed_content=proposed_content,
                    rationale=rationale,
                    proposal_id=arguments.get("proposal_id"),
                )

            persisted = await db_inbound.create_learning_proposal(
                proposal_id=proposal.proposal_id,
                manager_id=proposal.manager_id,
                target_kind=proposal.target_kind.value,
                target_ref=proposal.target_ref,
                title=proposal.title,
                rationale=proposal.rationale,
                base_sha256=proposal.base_sha256,
                proposed_diff=proposal.proposed_diff,
                proposed_content=proposal.proposed_content,
                status=proposal.status.value,
                reviewer_note="",
            )
            return {"proposal": persisted}

        if op_id == "learning_proposals.decide":
            return await learning_flywheel.apply_learning_proposal_decision(
                arguments["proposal_id"],
                decision=arguments["decision"],
                reviewer_note=arguments.get("reviewer_note", ""),
                current_content=arguments.get("current_content"),
                apply_to_vault=bool(arguments.get("apply_to_vault", False)),
            )

        raise PublicOpError(ErrorCode.INVALID, f"unknown operation: {op_id}")
    except PublicOpError:
        raise
    except LookupError as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except learning_flywheel.ProposalConflictError as exc:
        details = {}
        if exc.expected_sha256 is not None:
            details["reason"] = "base_sha256_drifted"
        raise PublicOpError(
            ErrorCode.CONFLICT,
            str(exc),
            details=details or None,
        ) from None
    except (
        inbound_bus.InboundBusError,
        github_connector.GitHubEventError,
        learning_flywheel.LearningProposalError,
        ValueError,
    ) as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
