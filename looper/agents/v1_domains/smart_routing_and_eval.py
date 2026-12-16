"""Operator-only Smart Tiered Routing, No-Progress Advisor & Eval Flywheel API.

Exposes:
- ``/api/v1/smart_routing/{get,update,preview}`` (RFC 0001-compliant Agent Profile routing)
- ``/api/v1/no_progress/evaluate`` (deterministic spin-loop detection & redacted Advisor brief)
- ``/api/v1/eval_flywheel/{capture,list,run_smoke}`` (redacted local regression suite)
"""

from __future__ import annotations

from .. import eval_flywheel, no_progress_advisor, smart_routing
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_NULL_NON_EMPTY = {"type": ["string", "null"], "minLength": 1}
_NUMBER = {"type": "number"}
_TIER = {"type": "string", "enum": list(smart_routing.ROUTING_TIERS)}
_NO_PROGRESS_REASON = {
    "type": "string",
    "enum": ["none", "repeated_error_signature", "repeated_empty_diff"],
}
_SOURCE_KIND = {"type": "string", "enum": list(eval_flywheel.VALID_SOURCE_KINDS)}

SMART_ROUTING_CONFIG_VIEW = _object(
    {
        "enabled": _BOOL,
        "fast_profile_id": _NULL_STR,
        "standard_profile_id": _NULL_STR,
        "deep_profile_id": _NULL_STR,
    },
    closed=True,
)

COMPLEXITY_DECISION_VIEW = _object(
    {
        "tier": _TIER,
        "score": _INT,
        "reasons": _array(_STR),
    },
    closed=True,
)

ROUTING_RESOLUTION_VIEW = _object(
    {
        "routed": _BOOL,
        "tier": _TIER,
        "profile_id": _NULL_STR,
        "reason": _STR,
    },
    closed=True,
)

SMART_ROUTING_PREVIEW_VIEW = _object(
    {
        "config": SMART_ROUTING_CONFIG_VIEW,
        "decision": COMPLEXITY_DECISION_VIEW,
        "resolution": ROUTING_RESOLUTION_VIEW,
    },
    closed=True,
)

ATTEMPT_INPUT = _object(
    {
        "attempt_no": {**_INT, "minimum": 1},
        "passed": _BOOL,
        "error_text": _STR,
        "diff_text": _STR,
        "error_signature": _NULL_STR,
        "diff_signature": _NULL_STR,
        "summary": _STR,
    },
    [],
    closed=True,
)

NO_PROGRESS_VERDICT_VIEW = _object(
    {
        "tripped": _BOOL,
        "reason": _NO_PROGRESS_REASON,
        "consecutive_count": _INT,
        "error_signature": _STR,
        "diff_signature": _STR,
        "detail": _STR,
    },
    closed=True,
)

ADVISOR_BRIEF_ATTEMPT_VIEW = _object(
    {
        "attempt_no": _INT,
        "passed": _BOOL,
        "error_signature": _STR,
        "diff_signature": _STR,
        "error_excerpt": _STR,
        "summary": _STR,
    },
    closed=True,
)

ADVISOR_CONSULT_BRIEF_VIEW = _object(
    {
        "read_only": _BOOL,
        "advisor_profile_id": _NULL_STR,
        "task_goal": _STR,
        "trigger_reason": _NO_PROGRESS_REASON,
        "consecutive_count": _INT,
        "error_signature": _STR,
        "diff_signature": _STR,
        "detail": _STR,
        "attempt_summaries": _array(ADVISOR_BRIEF_ATTEMPT_VIEW),
        "prompt_packet": _STR,
    },
    closed=True,
)

NO_PROGRESS_EVALUATE_VIEW = _object(
    {
        "verdict": NO_PROGRESS_VERDICT_VIEW,
        "advisor_brief": {**ADVISOR_CONSULT_BRIEF_VIEW, "type": ["object", "null"]},
    },
    closed=True,
)

EVAL_FLYWHEEL_CASE_VIEW = _object(
    {
        "case_id": _STR,
        "title": _STR,
        "source_kind": _SOURCE_KIND,
        "source_ref": _STR,
        "prompt_excerpt": _STR,
        "expected_patterns": _array(_STR),
        "forbidden_patterns": _array(_STR),
        "target_playbook_slug": _NULL_STR,
        "created_at": _STR,
    },
    closed=True,
)

SMOKE_CASE_RESULT_VIEW = _object(
    {
        "case_id": _STR,
        "title": _STR,
        "target_playbook_slug": _NULL_STR,
        "passed": _BOOL,
        "missing_candidate": _BOOL,
        "missing_expected": _array(_STR),
        "matched_forbidden": _array(_STR),
    },
    closed=True,
)

SMOKE_SUITE_VIEW = _object(
    {
        "total": _INT,
        "passed": _INT,
        "failed": _INT,
        "pass_rate": _NUMBER,
        "results": _array(SMOKE_CASE_RESULT_VIEW),
    },
    closed=True,
)

SCHEMAS = {
    "SmartRoutingConfig": SMART_ROUTING_CONFIG_VIEW,
    "ComplexityDecision": COMPLEXITY_DECISION_VIEW,
    "RoutingResolution": ROUTING_RESOLUTION_VIEW,
    "SmartRoutingPreview": SMART_ROUTING_PREVIEW_VIEW,
    "NoProgressAttemptInput": ATTEMPT_INPUT,
    "NoProgressVerdict": NO_PROGRESS_VERDICT_VIEW,
    "AdvisorConsultBrief": ADVISOR_CONSULT_BRIEF_VIEW,
    "NoProgressEvaluateResult": NO_PROGRESS_EVALUATE_VIEW,
    "EvalFlywheelCase": EVAL_FLYWHEEL_CASE_VIEW,
    "EvalFlywheelSmokeCaseResult": SMOKE_CASE_RESULT_VIEW,
    "EvalFlywheelSmokeResult": SMOKE_SUITE_VIEW,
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
    risk: str,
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
        level=ActionLevel.INSIDE,
    )


OPERATIONS = (
    _op(
        "smart_routing.get",
        "/api/v1/smart_routing/get",
        "Read smart tiered model routing configuration.",
        "Returns the enabled flag and operator-configured Agent Profile IDs for fast, standard, and deep tiers. Operator only.",
        _object({}, [], closed=True),
        SMART_ROUTING_CONFIG_VIEW,
        risk="read",
    ),
    _op(
        "smart_routing.update",
        "/api/v1/smart_routing/update",
        "Update smart tiered model routing configuration.",
        "Persists enabled flag and Agent Profile IDs after verifying every non-null profile exists in agent_profiles. Operator only.",
        _object(
            {
                "enabled": _BOOL,
                "fast_profile_id": _NULL_NON_EMPTY,
                "standard_profile_id": _NULL_NON_EMPTY,
                "deep_profile_id": _NULL_NON_EMPTY,
            },
            [],
            closed=True,
        ),
        SMART_ROUTING_CONFIG_VIEW,
        risk="write",
    ),
    _op(
        "smart_routing.preview",
        "/api/v1/smart_routing/preview",
        "Preview deterministic complexity classification and routed Agent Profile.",
        "Classifies sample turn input without invoking any model and resolves the configured tier profile or fallback. Operator only.",
        _object(
            {
                "text": _NON_EMPTY,
                "has_stack_trace": _BOOL,
                "file_count": {**_INT, "minimum": 0},
                "prior_failures": {**_INT, "minimum": 0},
                "is_readonly_query": _BOOL,
                "fallback_profile_id": _NULL_NON_EMPTY,
            },
            ["text"],
            closed=True,
        ),
        SMART_ROUTING_PREVIEW_VIEW,
        risk="read",
    ),
    _op(
        "no_progress.evaluate",
        "/api/v1/no_progress/evaluate",
        "Evaluate attempt history for no-progress spin loops.",
        "Detects repeated normalized error signatures or stalled diffs and returns a redacted read-only Advisor brief when tripped. Operator only.",
        _object(
            {
                "attempts": _array(ATTEMPT_INPUT),
                "task_goal": _STR,
                "advisor_profile_id": _NULL_NON_EMPTY,
                "repeat_threshold": {**_INT, "minimum": 1, "maximum": 20},
                "max_empty_diffs": {**_INT, "minimum": 1, "maximum": 20},
            },
            ["attempts"],
            closed=True,
        ),
        NO_PROGRESS_EVALUATE_VIEW,
        risk="read",
    ),
    _op(
        "eval_flywheel.capture",
        "/api/v1/eval_flywheel/capture",
        "Capture a redacted failure-to-eval regression case.",
        "Redacts secrets and local paths and atomically stores the case under the runtime eval_flywheel directory. Operator only.",
        _object(
            {
                "case_id": _NON_EMPTY,
                "title": _NON_EMPTY,
                "source_kind": _SOURCE_KIND,
                "source_ref": _STR,
                "prompt_excerpt": _NON_EMPTY,
                "expected_patterns": _array(_NON_EMPTY),
                "forbidden_patterns": _array(_NON_EMPTY),
                "target_playbook_slug": _NULL_NON_EMPTY,
            },
            ["title", "source_kind", "prompt_excerpt"],
            closed=True,
        ),
        _object({"case": EVAL_FLYWHEEL_CASE_VIEW}, closed=True),
        risk="write",
    ),
    _op(
        "eval_flywheel.list",
        "/api/v1/eval_flywheel/list",
        "List captured local eval flywheel regression cases.",
        "Reads redacted regression cases stored under Looper's runtime eval_flywheel directory. Operator only.",
        _object(
            {
                "limit": {**_INT, "minimum": 1, "maximum": eval_flywheel.MAX_LIST_LIMIT},
            },
            [],
            closed=True,
        ),
        _object({"cases": _array(EVAL_FLYWHEEL_CASE_VIEW), "total": _INT}, closed=True),
        risk="read",
    ),
    _op(
        "eval_flywheel.run_smoke",
        "/api/v1/eval_flywheel/run_smoke",
        "Run deterministic smoke assertions over captured eval flywheel cases.",
        "Evaluates expected and forbidden regex/substring contracts against candidate texts with zero LLM cost. Operator only.",
        _object(
            {
                "candidate_texts": {"type": "object", "additionalProperties": _STR},
                "case_ids": _array(_NON_EMPTY),
            },
            ["candidate_texts"],
            closed=True,
        ),
        SMOKE_SUITE_VIEW,
        risk="read",
    ),
)


def _require_runtime_root(server):
    runtime_root = getattr(server, "_runtime_root", None) if server is not None else None
    if runtime_root is None:
        raise PublicOpError(ErrorCode.UNAVAILABLE, "runtime root is not configured")
    return runtime_root


async def run(server, operation, arguments, principal, headers):
    op_id = operation.operation_id
    try:
        if op_id == "smart_routing.get":
            config = await smart_routing.get_config()
            return config.to_dict()

        if op_id == "smart_routing.update":
            fields = ("enabled", "fast_profile_id", "standard_profile_id", "deep_profile_id")
            if not any(field in arguments for field in fields):
                raise PublicOpError(
                    ErrorCode.INVALID,
                    "provide at least one of enabled, fast_profile_id, standard_profile_id, deep_profile_id",
                )
            kwargs = {field: arguments[field] for field in fields if field in arguments}
            config = await smart_routing.update_config(**kwargs)
            return config.to_dict()

        if op_id == "smart_routing.preview":
            config = await smart_routing.get_config()
            decision = smart_routing.classify_turn_complexity(
                arguments["text"],
                has_stack_trace=arguments.get("has_stack_trace", False),
                file_count=arguments.get("file_count", 0),
                prior_failures=arguments.get("prior_failures", 0),
                is_readonly_query=arguments.get("is_readonly_query", False),
            )
            resolution = smart_routing.resolve_routed_profile(
                config,
                decision,
                fallback_profile_id=arguments.get("fallback_profile_id"),
            )
            return {
                "config": config.to_dict(),
                "decision": decision.to_dict(),
                "resolution": resolution,
            }

        if op_id == "no_progress.evaluate":
            attempts = arguments["attempts"]
            verdict = no_progress_advisor.evaluate_no_progress(
                attempts,
                repeat_threshold=arguments.get("repeat_threshold", 2),
                max_empty_diffs=arguments.get("max_empty_diffs", 2),
            )
            advisor_brief = (
                no_progress_advisor.build_advisor_consult_brief(
                    arguments.get("task_goal", ""),
                    attempts,
                    verdict,
                    advisor_profile_id=arguments.get("advisor_profile_id"),
                )
                if verdict.tripped
                else None
            )
            return {
                "verdict": verdict.to_dict(),
                "advisor_brief": advisor_brief,
            }

        if op_id == "eval_flywheel.capture":
            runtime_root = _require_runtime_root(server)
            case = await eval_flywheel.capture_case(
                runtime_root,
                case_id=arguments.get("case_id"),
                title=arguments["title"],
                source_kind=arguments["source_kind"],
                source_ref=arguments.get("source_ref", ""),
                prompt_excerpt=arguments["prompt_excerpt"],
                expected_patterns=arguments.get("expected_patterns", ()),
                forbidden_patterns=arguments.get("forbidden_patterns", ()),
                target_playbook_slug=arguments.get("target_playbook_slug"),
            )
            return {"case": case.to_dict()}

        if op_id == "eval_flywheel.list":
            runtime_root = _require_runtime_root(server)
            cases = await eval_flywheel.list_cases(
                runtime_root,
                limit=arguments.get("limit", eval_flywheel.DEFAULT_LIST_LIMIT),
            )
            return {"cases": [case.to_dict() for case in cases], "total": len(cases)}

        if op_id == "eval_flywheel.run_smoke":
            runtime_root = _require_runtime_root(server)
            return await eval_flywheel.run_smoke_suite(
                runtime_root,
                candidate_texts=arguments["candidate_texts"],
                case_ids=arguments.get("case_ids"),
            )

        raise PublicOpError(ErrorCode.INVALID, f"unknown operation: {op_id}")
    except eval_flywheel.CaseNotFoundError as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except (smart_routing.SmartRoutingError, eval_flywheel.EvalFlywheelError, ValueError) as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
