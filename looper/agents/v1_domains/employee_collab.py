"""Operator-only Inter-Employee Collaboration, Host Connector Vault, Heartbeat & Rule-of-Three API.

Exposes:
- ``/api/v1/employee_collab/send`` (``employee_collab.send``)
- ``/api/v1/employee_collab/list`` (``employee_collab.list``)
- ``/api/v1/employee_collab/respond`` (``employee_collab.respond``)
- ``/api/v1/connector_vault/list`` (``connector_vault.list``)
- ``/api/v1/connector_vault/upsert`` (``connector_vault.upsert``)
- ``/api/v1/connector_vault/delete`` (``connector_vault.delete``)
- ``/api/v1/connector_vault/authorize`` (``connector_vault.authorize``)
- ``/api/v1/ledger_heartbeat/run`` (``ledger_heartbeat.run``)
- ``/api/v1/ledger_heartbeat/history`` (``ledger_heartbeat.history``)
- ``/api/v1/learning_proposals/rule_of_three`` (``learning_proposals.rule_of_three``)
"""

from __future__ import annotations

from ...db import employee_collab_and_connectors as db_collab
from ...db import inbound_bus_and_learning as db_inbound
from .. import connector_vault, employee_collab, learning_flywheel, ledger_heartbeat, rule_of_three
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_COLLAB_KIND = {"type": "string", "enum": [item.value for item in employee_collab.CollabKind]}
_CALLER_TIER = {"type": "string", "enum": [item.value for item in employee_collab.CallerTier]}
_COLLAB_STATE = {"type": "string", "enum": [item.value for item in employee_collab.CollabState]}
_RESPONSE_STATE = {
    "type": "string",
    "enum": [
        employee_collab.CollabState.ANSWERED.value,
        employee_collab.CollabState.ACCEPTED.value,
        employee_collab.CollabState.REJECTED.value,
    ],
}
_ACTION_POLICY = {"type": "string", "enum": [item.value for item in connector_vault.ActionPolicy]}
_AUTH_DECISION = {"type": "string", "enum": [item.value for item in connector_vault.AuthDecision]}
_HEARTBEAT_OUTCOME = {"type": "string", "enum": [item.value for item in ledger_heartbeat.HeartbeatOutcome]}
_TARGET_KIND = {"type": "string", "enum": [item.value for item in learning_flywheel.ProposalTargetKind]}
_NON_EMPTY = {"type": "string", "minLength": 1}
_NUM = {"type": "number"}
_INT_MAP = {"type": "object", "additionalProperties": _INT}

EMPLOYEE_COLLAB_REQUEST_VIEW = _object(
    {
        "collab_id": _STR,
        "from_manager_id": _STR,
        "to_manager_id": _STR,
        "collab_kind": _COLLAB_KIND,
        "caller_tier": _CALLER_TIER,
        "hop_depth": _INT,
        "subject": _STR,
        "payload": _OBJ,
        "effective_capabilities": _array(_STR),
        "state": _COLLAB_STATE,
        "response_text": _STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

EMPLOYEE_COLLAB_SEND_RESULT_VIEW = _object(
    {
        "request": EMPLOYEE_COLLAB_REQUEST_VIEW,
        "wakes_target": _BOOL,
        "effective_capabilities": _array(_STR),
    },
    closed=True,
)

HOST_CONNECTOR_CREDENTIAL_VIEW = _object(
    {
        "credential_id": _STR,
        "connector_kind": _STR,
        "display_name": _STR,
        "secret_digest": _STR,
        "secret_hint": _STR,
        "allowed_managers": _array(_STR),
        "action_policy": _ACTION_POLICY,
        "rotated_at": _NULL_STR,
        "created_at": _NULL_STR,
    },
    closed=True,
)

CONNECTOR_AUTHORIZE_RESULT_VIEW = _object(
    {
        "credential_id": _STR,
        "manager_id": _STR,
        "decision": _AUTH_DECISION,
        "reason": _STR,
        "credential": HOST_CONNECTOR_CREDENTIAL_VIEW,
    },
    closed=True,
)

ESCALATED_LEDGER_ITEM_VIEW = _object(
    {
        "item_id": _STR,
        "manager_id": _NULL_STR,
        "title": _STR,
        "status": _STR,
        "severity": _STR,
        "breach_reason": _STR,
        "age_hours": _NUM,
        "overdue_hours": _NUM,
        "due_at": _NULL_STR,
    },
    closed=True,
)

LEDGER_HEARTBEAT_RESULT_VIEW = _object(
    {
        "run_id": _NULL_STR,
        "manager_id": _NULL_STR,
        "outcome": _HEARTBEAT_OUTCOME,
        "notify": _BOOL,
        "checked_at": _STR,
        "scanned_count": _INT,
        "due_count": _INT,
        "escalated_count": _INT,
        "sla_hours": _NUM,
        "escalated": _array(ESCALATED_LEDGER_ITEM_VIEW),
    },
    closed=True,
)

LEDGER_HEARTBEAT_RUN_VIEW = _object(
    {
        "run_id": _STR,
        "manager_id": _NULL_STR,
        "checked_at": _NULL_STR,
        "due_count": _INT,
        "escalated_count": _INT,
        "outcome": _HEARTBEAT_OUTCOME,
        "details": _OBJ,
    },
    closed=True,
)

RULE_OF_THREE_CANDIDATE_VIEW = _object(
    {
        "manager_id": _STR,
        "target_kind": _STR,
        "normalized_tag": _STR,
        "count": _INT,
        "threshold": _INT,
        "recommendation": _STR,
        "status_breakdown": _INT_MAP,
        "proposal_ids": _array(_STR),
        "sample_titles": _array(_STR),
        "latest_updated_at": _NULL_STR,
    },
    closed=True,
)

SCHEMAS = {
    "EmployeeCollabRequest": EMPLOYEE_COLLAB_REQUEST_VIEW,
    "EmployeeCollabSendResult": EMPLOYEE_COLLAB_SEND_RESULT_VIEW,
    "HostConnectorCredential": HOST_CONNECTOR_CREDENTIAL_VIEW,
    "ConnectorAuthorizeResult": CONNECTOR_AUTHORIZE_RESULT_VIEW,
    "EscalatedLedgerItem": ESCALATED_LEDGER_ITEM_VIEW,
    "LedgerHeartbeatResult": LEDGER_HEARTBEAT_RESULT_VIEW,
    "LedgerHeartbeatRun": LEDGER_HEARTBEAT_RUN_VIEW,
    "RuleOfThreeCandidate": RULE_OF_THREE_CANDIDATE_VIEW,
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
        "employee_collab.send",
        "/api/v1/employee_collab/send",
        "Send a typed inter-employee collaboration request.",
        "Enforces question hop_depth <= 2, refuses worker handoffs with 403, logs status without wakeups, and intersects capabilities. Operator only.",
        _object(
            {
                "collab_id": _STR,
                "from_manager_id": _NON_EMPTY,
                "to_manager_id": _NON_EMPTY,
                "collab_kind": _COLLAB_KIND,
                "caller_tier": _CALLER_TIER,
                "hop_depth": {"type": "integer", "minimum": 0},
                "subject": _NON_EMPTY,
                "payload": _OBJ,
                "from_capabilities": _array(_STR),
                "to_capabilities": _array(_STR),
            },
            ["from_manager_id", "to_manager_id", "collab_kind", "caller_tier", "subject"],
            closed=True,
        ),
        EMPLOYEE_COLLAB_SEND_RESULT_VIEW,
    ),
    _op(
        "employee_collab.list",
        "/api/v1/employee_collab/list",
        "List persisted inter-employee collaboration requests.",
        "Optionally filtered by manager_id, from_manager_id, to_manager_id, collab_kind, or state. Operator only.",
        _object(
            {
                "manager_id": _STR,
                "from_manager_id": _STR,
                "to_manager_id": _STR,
                "collab_kind": _COLLAB_KIND,
                "state": _COLLAB_STATE,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"requests": _array(EMPLOYEE_COLLAB_REQUEST_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "employee_collab.respond",
        "/api/v1/employee_collab/respond",
        "Respond to an open inter-employee question or handoff.",
        "Transitions open questions to answered/rejected or open handoffs to accepted/rejected. Operator only.",
        _object(
            {
                "collab_id": _NON_EMPTY,
                "state": _RESPONSE_STATE,
                "response_text": _STR,
            },
            ["collab_id", "state"],
            closed=True,
        ),
        _object({"request": EMPLOYEE_COLLAB_REQUEST_VIEW}, closed=True),
    ),
    _op(
        "connector_vault.list",
        "/api/v1/connector_vault/list",
        "List host-managed connector credentials with redacted hints.",
        "Never exposes raw secrets or ciphertext; returns safe metadata and per-manager policies only. Operator only.",
        _object(
            {
                "connector_kind": _STR,
                "manager_id": _STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"credentials": _array(HOST_CONNECTOR_CREDENTIAL_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "connector_vault.upsert",
        "/api/v1/connector_vault/upsert",
        "Store or rotate a host-managed connector credential.",
        "Encrypts the secret on the host and returns only redacted hint and policy metadata. Operator only.",
        _object(
            {
                "credential_id": _STR,
                "connector_kind": _NON_EMPTY,
                "display_name": _NON_EMPTY,
                "secret": _NON_EMPTY,
                "allowed_managers": _array(_STR),
                "action_policy": _ACTION_POLICY,
            },
            ["connector_kind", "display_name", "secret"],
            closed=True,
        ),
        _object({"credential": HOST_CONNECTOR_CREDENTIAL_VIEW}, closed=True),
        credential_write=True,
    ),
    _op(
        "connector_vault.delete",
        "/api/v1/connector_vault/delete",
        "Delete a host-managed connector credential.",
        "Removes the encrypted credential from the host vault and returns its redacted metadata. Operator only.",
        _object(
            {
                "credential_id": _NON_EMPTY,
            },
            ["credential_id"],
            closed=True,
        ),
        _object({"deleted": HOST_CONNECTOR_CREDENTIAL_VIEW}, closed=True),
        credential_write=True,
    ),
    _op(
        "connector_vault.authorize",
        "/api/v1/connector_vault/authorize",
        "Evaluate per-manager access gate for a host connector credential.",
        "Returns fail-closed allow, ask, or deny decision with reason and redacted credential metadata. Operator only.",
        _object(
            {
                "credential_id": _NON_EMPTY,
                "manager_id": _NON_EMPTY,
            },
            ["credential_id", "manager_id"],
            closed=True,
        ),
        CONNECTOR_AUTHORIZE_RESULT_VIEW,
        risk="read",
    ),
    _op(
        "ledger_heartbeat.run",
        "/api/v1/ledger_heartbeat/run",
        "Run the quiet Work-Ledger heartbeat patrol.",
        "Returns HEARTBEAT_OK with notify=false when zero items breach SLA, or ESCALATED with overdue items sorted by severity and age. Operator only.",
        _object(
            {
                "manager_id": _NULL_STR,
                "sla_hours": {"type": "number", "exclusiveMinimum": 0},
                "now": _STR,
                "persist": _BOOL,
                "entries": _array(_OBJ),
            },
            [],
            closed=True,
        ),
        LEDGER_HEARTBEAT_RESULT_VIEW,
    ),
    _op(
        "ledger_heartbeat.history",
        "/api/v1/ledger_heartbeat/history",
        "List persisted Work-Ledger heartbeat patrol runs.",
        "Optionally filtered by manager_id or outcome (HEARTBEAT_OK or ESCALATED). Operator only.",
        _object(
            {
                "manager_id": _STR,
                "outcome": _HEARTBEAT_OUTCOME,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"runs": _array(LEDGER_HEARTBEAT_RUN_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "learning_proposals.rule_of_three",
        "/api/v1/learning_proposals/rule_of_three",
        "Detect repeated learning proposals eligible for deterministic rule promotion.",
        "Groups proposals by normalized (manager_id, target_kind, tag) and flags groups meeting the threshold. Operator only.",
        _object(
            {
                "manager_id": _STR,
                "target_kind": _TARGET_KIND,
                "threshold": {"type": "integer", "minimum": 1, "maximum": 50},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object(
            {
                "threshold": _INT,
                "scanned_count": _INT,
                "candidates": _array(RULE_OF_THREE_CANDIDATE_VIEW),
            },
            closed=True,
        ),
        risk="read",
    ),
)


def _server_host_key(server) -> str | None:
    if server is None:
        return None
    token = getattr(server, "_operator_token", None)
    return str(token) if token else None


async def run(server, operation, arguments, principal, headers):
    op_id = operation.operation_id
    try:
        if op_id == "employee_collab.send":
            return await employee_collab.send_collab_request(
                collab_id=arguments.get("collab_id"),
                from_manager_id=arguments["from_manager_id"],
                to_manager_id=arguments["to_manager_id"],
                collab_kind=arguments["collab_kind"],
                caller_tier=arguments["caller_tier"],
                hop_depth=int(arguments.get("hop_depth", 0)),
                subject=arguments["subject"],
                payload=arguments.get("payload"),
                from_capabilities=arguments.get("from_capabilities"),
                to_capabilities=arguments.get("to_capabilities"),
            )

        if op_id == "employee_collab.list":
            rows = await db_collab.list_collab_requests(
                arguments.get("manager_id"),
                from_manager_id=arguments.get("from_manager_id"),
                to_manager_id=arguments.get("to_manager_id"),
                collab_kind=arguments.get("collab_kind"),
                state=arguments.get("state"),
                limit=int(arguments.get("limit", 50)),
            )
            return {"requests": rows}

        if op_id == "employee_collab.respond":
            updated = await employee_collab.respond_collab_request(
                arguments["collab_id"],
                state=arguments["state"],
                response_text=arguments.get("response_text", ""),
            )
            return {"request": updated}

        if op_id == "connector_vault.list":
            rows = await connector_vault.list_credentials(
                connector_kind=arguments.get("connector_kind"),
                manager_id=arguments.get("manager_id"),
                limit=int(arguments.get("limit", 100)),
            )
            return {"credentials": rows}

        if op_id == "connector_vault.upsert":
            cred = await connector_vault.upsert_credential(
                credential_id=arguments.get("credential_id"),
                connector_kind=arguments["connector_kind"],
                display_name=arguments["display_name"],
                secret=arguments["secret"],
                allowed_managers=arguments.get("allowed_managers", ()),
                action_policy=arguments.get("action_policy", connector_vault.ActionPolicy.ASK.value),
                host_key=_server_host_key(server),
            )
            return {"credential": cred}

        if op_id == "connector_vault.delete":
            deleted = await connector_vault.delete_credential(arguments["credential_id"])
            return {"deleted": deleted}

        if op_id == "connector_vault.authorize":
            return await connector_vault.authorize_credential(
                arguments["credential_id"],
                arguments["manager_id"],
            )

        if op_id == "ledger_heartbeat.run":
            return await ledger_heartbeat.run_ledger_heartbeat(
                manager_id=arguments.get("manager_id"),
                entries=arguments.get("entries"),
                sla_hours=float(arguments.get("sla_hours", ledger_heartbeat.DEFAULT_SLA_HOURS)),
                now=arguments.get("now"),
                persist=bool(arguments.get("persist", True)),
            )

        if op_id == "ledger_heartbeat.history":
            rows = await db_collab.list_ledger_heartbeat_runs(
                arguments.get("manager_id"),
                outcome=arguments.get("outcome"),
                limit=int(arguments.get("limit", 50)),
            )
            return {"runs": rows}

        if op_id == "learning_proposals.rule_of_three":
            threshold = int(arguments.get("threshold", rule_of_three.DEFAULT_RULE_OF_THREE_THRESHOLD))
            proposals = await db_inbound.list_learning_proposals(
                arguments.get("manager_id"),
                target_kind=arguments.get("target_kind"),
                limit=int(arguments.get("limit", 200)),
            )
            candidates = rule_of_three.detect_rule_of_three(proposals, threshold=threshold)
            return {
                "threshold": threshold,
                "scanned_count": len(proposals),
                "candidates": [item.to_dict() for item in candidates],
            }

        raise PublicOpError(ErrorCode.INVALID, f"unknown operation: {op_id}")
    except PublicOpError:
        raise
    except LookupError as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except employee_collab.CollabConflictError as exc:
        raise PublicOpError(ErrorCode.CONFLICT, str(exc)) from None
    except (
        employee_collab.CollabError,
        connector_vault.ConnectorVaultError,
        ValueError,
    ) as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
