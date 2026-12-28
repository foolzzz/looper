"""Code-level Contract Gates and DecisionLedger HTTP v1 domain (``/api/v1/contract_gates/*``)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ...db import contract_gates as db_contract_gates
from .. import contract_gates as gate_engine
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}
_STRINGS = _array(_STR)

_POLICY_ENUM = {"type": "string", "enum": sorted(db_contract_gates.VALID_MERGE_POLICIES)}
_PREAPPROVAL_STATUS_ENUM = {"type": "string", "enum": sorted(db_contract_gates.VALID_PREAPPROVAL_STATUSES)}
_GATE_DECISION_ENUM = {"type": "string", "enum": sorted(db_contract_gates.VALID_GATE_DECISIONS)}
_AUTONOMY_LEVEL_ENUM = {"type": "string", "enum": sorted(db_contract_gates.VALID_AUTONOMY_LEVELS)}
_BASIS_KIND_ENUM = {"type": "string", "enum": sorted(db_contract_gates.VALID_BASIS_KINDS)}
_DECISION_OUTCOME_ENUM = {"type": "string", "enum": sorted(db_contract_gates.VALID_DECISION_OUTCOMES)}

REPO_MERGE_POLICY_VIEW = _object(
    {
        "repo": _STR,
        "policy": _POLICY_ENUM,
        "require_ci_green": _BOOL,
        "require_review_clean": _BOOL,
        "protected_paths": _STRINGS,
        "require_browser_verification": _BOOL,
        "browser_verification_paths": _STRINGS,
        "updated_by": _STR,
        "updated_at": _NULL_STR,
        "is_default": _BOOL,
    },
    closed=True,
)

MERGE_PREAPPROVAL_VIEW = _object(
    {
        "preapproval_id": _STR,
        "repo": _STR,
        "work_item_id": _NULL_STR,
        "branch_pattern": _STR,
        "allowed_paths": _STRINGS,
        "acceptance_criteria": _STR,
        "max_files_changed": _INT,
        "status": _PREAPPROVAL_STATUS_ENUM,
        "approved_by": _STR,
        "expires_at": _NULL_STR,
        "consumed_by_pkg_id": _NULL_STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

NULLABLE_PREAPPROVAL_VIEW: dict[str, Any] = {**MERGE_PREAPPROVAL_VIEW, "type": ["object", "null"]}

_NULL_OBJ: dict[str, Any] = {"type": ["object", "null"]}

CHANGE_PACKAGE_VIEW = _object(
    {
        "package_id": _STR,
        "repo": _STR,
        "branch": _STR,
        "head_sha": _STR,
        "pr_number": _NULL_INT,
        "pr_url": _NULL_STR,
        "task_id": _NULL_STR,
        "work_item_id": _NULL_STR,
        "preapproval_id": _NULL_STR,
        "changed_paths": _STRINGS,
        "executed_ci_jobs_count": _INT,
        "ci_green": _BOOL,
        "review_clean": _BOOL,
        "open_review_threads": _INT,
        "behaviour_change": _BOOL,
        "security_relevant": _BOOL,
        "browser_verification_run_id": _NULL_STR,
        "browser_verification_evidence": _NULL_OBJ,
        "gate_decision": _GATE_DECISION_ENUM,
        "gate_reasons": _STRINGS,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

DECISION_LEDGER_VIEW = _object(
    {
        "decision_id": _STR,
        "manager_id": _STR,
        "session_key": _NULL_STR,
        "work_item_id": _NULL_STR,
        "action_class": _STR,
        "requested_level": _AUTONOMY_LEVEL_ENUM,
        "level_applied": _AUTONOMY_LEVEL_ENUM,
        "basis_kind": _BASIS_KIND_ENUM,
        "basis_ref": _STR,
        "demoted": _BOOL,
        "demote_reason": _STR,
        "outcome": _DECISION_OUTCOME_ENUM,
        "payload_summary": _OBJ,
        "created_at": _NULL_STR,
    },
    closed=True,
)

SCHEMAS = {
    "RepoMergePolicy": REPO_MERGE_POLICY_VIEW,
    "MergePreapproval": MERGE_PREAPPROVAL_VIEW,
    "ChangePackage": CHANGE_PACKAGE_VIEW,
    "DecisionLedgerEntry": DECISION_LEDGER_VIEW,
}
RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "contract_gates.policy_get",
        "POST",
        "/api/v1/contract_gates/policy_get",
        "Get the effective merge gate policy for a repository.",
        "Get the effective merge gate policy for a repository. Unconfigured repositories fall back to confirm_each.",
        _object({"repo": _NON_EMPTY}, ["repo"], closed=True),
        _object({"policy": REPO_MERGE_POLICY_VIEW}, closed=True),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "contract_gates.policy_set",
        "POST",
        "/api/v1/contract_gates/policy_set",
        "Set or update the merge gate policy for a repository.",
        "Set or update the merge gate policy for a repository. Operator only; high-risk confirmation required.",
        _object(
            {
                "repo": _NON_EMPTY,
                "policy": _POLICY_ENUM,
                "require_ci_green": _BOOL,
                "require_review_clean": _BOOL,
                "protected_paths": _STRINGS,
                "require_browser_verification": _BOOL,
                "browser_verification_paths": _STRINGS,
            },
            ["repo", "policy"],
            closed=True,
        ),
        _object({"policy": REPO_MERGE_POLICY_VIEW}, closed=True),
        risk="high",
        operator_only=True,
        level=ActionLevel.OPERATOR,
    ),
    Operation(
        "contract_gates.preapproval_create",
        "POST",
        "/api/v1/contract_gates/preapproval_create",
        "Create a scoped merge preapproval envelope for a repository.",
        "Create a scoped merge preapproval envelope for a repository. Defines allowed_paths, branch pattern, acceptance criteria, and expiry. Operator only.",
        _object(
            {
                "repo": _NON_EMPTY,
                "allowed_paths": {"type": "array", "items": _NON_EMPTY, "minItems": 1},
                "branch_pattern": _NON_EMPTY,
                "acceptance_criteria": _STR,
                "max_files_changed": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": db_contract_gates.MAX_FILES_CHANGED_LIMIT,
                },
                "work_item_id": _NULL_STR,
                "ttl_hours": {"type": "integer", "minimum": 1, "maximum": 24 * 90},
                "expires_at": _NULL_STR,
            },
            ["repo", "allowed_paths"],
            closed=True,
        ),
        _object({"preapproval": MERGE_PREAPPROVAL_VIEW}, closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.OPERATOR,
    ),
    Operation(
        "contract_gates.preapproval_revoke",
        "POST",
        "/api/v1/contract_gates/preapproval_revoke",
        "Revoke an existing merge preapproval envelope.",
        "Revoke an existing merge preapproval envelope. Prevents it from authorizing automatic merges. Operator only.",
        _object({"preapproval_id": _NON_EMPTY}, ["preapproval_id"], closed=True),
        _object({"preapproval": MERGE_PREAPPROVAL_VIEW}, closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.OPERATOR,
    ),
    Operation(
        "contract_gates.preapproval_list",
        "POST",
        "/api/v1/contract_gates/preapproval_list",
        "List merge preapproval envelopes filtered by repository or status.",
        "List merge preapproval envelopes filtered by repository or status.",
        _object(
            {
                "repo": _NON_EMPTY,
                "status": _PREAPPROVAL_STATUS_ENUM,
                "limit": {"type": "integer", "minimum": 1, "maximum": db_contract_gates.MAX_LIST_LIMIT},
            },
            [],
            closed=True,
        ),
        _object({"preapprovals": _array(MERGE_PREAPPROVAL_VIEW)}, closed=True),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "contract_gates.package_submit",
        "POST",
        "/api/v1/contract_gates/package_submit",
        "Submit or refresh a structured change package for merge gate evaluation.",
        "Submit or refresh a structured change package for merge gate evaluation. Records head_sha, changed_paths, CI job count, review state, and risk flags.",
        _object(
            {
                "package_id": _NON_EMPTY,
                "repo": _NON_EMPTY,
                "branch": _NON_EMPTY,
                "head_sha": _NON_EMPTY,
                "changed_paths": _STRINGS,
                "executed_ci_jobs_count": {"type": "integer", "minimum": 0},
                "ci_green": _BOOL,
                "review_clean": _BOOL,
                "open_review_threads": {"type": "integer", "minimum": 0},
                "behaviour_change": _BOOL,
                "security_relevant": _BOOL,
                "pr_number": _NULL_INT,
                "pr_url": _NULL_STR,
                "task_id": _NULL_STR,
                "work_item_id": _NULL_STR,
                "preapproval_id": _NULL_STR,
                "browser_verification_run_id": _NULL_STR,
                "browser_verification_evidence": _NULL_OBJ,
            },
            ["repo", "branch", "head_sha"],
            closed=True,
        ),
        _object({"package": CHANGE_PACKAGE_VIEW}, closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "contract_gates.evaluate_merge",
        "POST",
        "/api/v1/contract_gates/evaluate_merge",
        "Evaluate code-level merge contract gates for a submitted change package.",
        "Evaluate code-level merge contract gates for a submitted change package. Returns allowed, needs_you, or blocked, or raises BLOCKED when enforce is true.",
        _object(
            {
                "package_id": _NON_EMPTY,
                "preapproval_id": _NULL_STR,
                "enforce": _BOOL,
            },
            ["package_id"],
            closed=True,
        ),
        _object(
            {
                "gate_decision": _GATE_DECISION_ENUM,
                "gate_reasons": _STRINGS,
                "allowed": _BOOL,
                "package": CHANGE_PACKAGE_VIEW,
                "policy": REPO_MERGE_POLICY_VIEW,
                "preapproval": NULLABLE_PREAPPROVAL_VIEW,
                "exceeded_preapproval_id": _NULL_STR,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "contract_gates.decisions_list",
        "POST",
        "/api/v1/contract_gates/decisions_list",
        "List autonomous decision ledger audit entries.",
        "List autonomous decision ledger audit entries. Optionally filtered by manager_id, action_class, basis_kind, or demoted_only.",
        _object(
            {
                "manager_id": _NON_EMPTY,
                "action_class": _NON_EMPTY,
                "basis_kind": _BASIS_KIND_ENUM,
                "demoted_only": _BOOL,
                "limit": {"type": "integer", "minimum": 1, "maximum": db_contract_gates.MAX_LIST_LIMIT},
            },
            [],
            closed=True,
        ),
        _object({"decisions": _array(DECISION_LEDGER_VIEW)}, closed=True),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


async def impact(server, operation, arguments, principal, headers):
    del server, principal, headers
    if operation.operation_id == "contract_gates.policy_set":
        repo = arguments.get("repo", "")
        policy = arguments.get("policy", "")
        return f"Set merge contract gate policy for {repo!r} to {policy!r}?"
    return None


def _parse_expires_at(arguments: dict[str, Any]) -> datetime | None:
    raw_expires = arguments.get("expires_at")
    if isinstance(raw_expires, str) and raw_expires.strip():
        try:
            dt = datetime.fromisoformat(raw_expires.strip())
        except ValueError as exc:
            raise PublicOpError(ErrorCode.INVALID, f"invalid expires_at timestamp: {exc}") from None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    ttl_hours = arguments.get("ttl_hours")
    if ttl_hours is not None:
        return datetime.now(timezone.utc) + timedelta(hours=int(ttl_hours))
    return None


async def run(server, operation, arguments, principal, headers):
    del headers
    action = operation.operation_id.rsplit(".", 1)[1]
    actor = getattr(principal, "key", "operator") if principal is not None else "operator"
    broadcaster = getattr(server, "_broadcaster", None)
    try:
        if action == "policy_get":
            policy = await gate_engine.get_effective_repo_policy(arguments["repo"])
            return {"policy": policy}

        if action == "policy_set":
            policy = await db_contract_gates.upsert_repo_merge_policy(
                arguments["repo"],
                policy=arguments["policy"],
                require_ci_green=arguments.get("require_ci_green", True),
                require_review_clean=arguments.get("require_review_clean", True),
                protected_paths=arguments.get("protected_paths", ()),
                require_browser_verification=arguments.get("require_browser_verification", False),
                browser_verification_paths=arguments.get("browser_verification_paths", ()),
                updated_by=actor,
            )
            return {"policy": policy}

        if action == "preapproval_create":
            expires_at = _parse_expires_at(arguments)
            preapproval = await db_contract_gates.create_merge_preapproval(
                arguments["repo"],
                allowed_paths=arguments["allowed_paths"],
                branch_pattern=arguments.get("branch_pattern", "codex/*"),
                acceptance_criteria=arguments.get("acceptance_criteria", ""),
                max_files_changed=arguments.get("max_files_changed", 50),
                work_item_id=arguments.get("work_item_id"),
                approved_by=actor,
                expires_at=expires_at,
            )
            return {"preapproval": preapproval}

        if action == "preapproval_revoke":
            revoked = await db_contract_gates.revoke_merge_preapproval(arguments["preapproval_id"])
            if revoked is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, "merge preapproval not found")
            return {"preapproval": revoked}

        if action == "preapproval_list":
            rows = await db_contract_gates.list_merge_preapprovals(
                repo=arguments.get("repo"),
                status=arguments.get("status"),
                limit=int(arguments.get("limit", 50)),
            )
            return {"preapprovals": rows}

        if action == "package_submit":
            pkg = await gate_engine.submit_change_package(
                package_id=arguments.get("package_id"),
                repo=arguments["repo"],
                branch=arguments["branch"],
                head_sha=arguments["head_sha"],
                changed_paths=arguments.get("changed_paths", ()),
                executed_ci_jobs_count=arguments.get("executed_ci_jobs_count", 0),
                ci_green=arguments.get("ci_green", False),
                review_clean=arguments.get("review_clean", False),
                open_review_threads=arguments.get("open_review_threads", 0),
                behaviour_change=arguments.get("behaviour_change", False),
                security_relevant=arguments.get("security_relevant", False),
                pr_number=arguments.get("pr_number"),
                pr_url=arguments.get("pr_url"),
                task_id=arguments.get("task_id"),
                work_item_id=arguments.get("work_item_id"),
                preapproval_id=arguments.get("preapproval_id"),
                browser_verification_run_id=arguments.get("browser_verification_run_id"),
                browser_verification_evidence=arguments.get("browser_verification_evidence"),
            )
            return {"package": pkg}

        if action == "evaluate_merge":
            enforce = bool(arguments.get("enforce", False))
            if enforce:
                return await gate_engine.assert_merge_allowed(
                    arguments["package_id"],
                    preapproval_id=arguments.get("preapproval_id"),
                    broadcaster=broadcaster,
                )
            return await gate_engine.evaluate_merge_gate(
                arguments["package_id"],
                preapproval_id=arguments.get("preapproval_id"),
                broadcaster=broadcaster,
            )

        # decisions_list
        rows = await db_contract_gates.list_decision_ledger(
            manager_id=arguments.get("manager_id"),
            action_class=arguments.get("action_class"),
            basis_kind=arguments.get("basis_kind"),
            demoted_only=bool(arguments.get("demoted_only", False)),
            limit=int(arguments.get("limit", 50)),
        )
        return {"decisions": rows}
    except PublicOpError:
        raise
    except gate_engine.ContractGateBlockedError as exc:
        raise PublicOpError(ErrorCode.BLOCKED, str(exc), details=exc.details) from None
    except gate_engine.ContractGateError as exc:
        code = ErrorCode.NOT_FOUND if exc.code == "not_found" else ErrorCode.INVALID
        raise PublicOpError(code, str(exc), details=exc.details or None) from None
    except ValueError as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
