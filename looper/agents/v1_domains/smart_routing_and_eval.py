"""Operator-only Smart Tiered Routing, Circuit Breaker, No-Progress Advisor & Eval Flywheel API.

Exposes:
- ``/api/v1/smart_routing/{get,update,preview,circuits_list,circuit_reset,evaluate_circuits}``
  (RFC 0001-compliant Agent Profile canary routing & anti-cost-inversion circuit breaker)
- ``/api/v1/no_progress/evaluate`` (deterministic spin-loop detection & redacted Advisor brief)
- ``/api/v1/eval_flywheel/{capture,list,run_smoke}`` (redacted local regression suite)
"""

from __future__ import annotations

from ...db import smart_routing_circuit as db_circuit
from .. import (
    eval_flywheel,
    no_progress_advisor,
    smart_routing,
    smart_routing_circuit,
    smart_routing_engine,
)
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_NULL_NON_EMPTY = {"type": ["string", "null"], "minLength": 1}
_NUMBER = {"type": "number"}
_NULL_NUMBER = {"type": ["number", "null"]}
_NULL_INT = {"type": ["integer", "null"]}
_TIER = {"type": "string", "enum": list(smart_routing.ROUTING_TIERS)}
_CIRCUIT_STATE = {"type": "string", "enum": list(smart_routing_circuit.VALID_CIRCUIT_STATES)}
_RESET_STATE = {"type": "string", "enum": list(smart_routing_circuit.VALID_RESET_STATES)}
_TRIGGER_REASON = {"type": "string", "enum": list(smart_routing_circuit.VALID_TRIGGER_REASONS)}
_NULL_TRIGGER_REASON = {
    "type": ["string", "null"],
    "enum": [*smart_routing_circuit.VALID_TRIGGER_REASONS, None],
}
_COST_STATUS = {
    "type": "string",
    "enum": ["known", "estimated", "subscription_unpriced", "unknown"],
}
_NO_PROGRESS_REASON = {
    "type": "string",
    "enum": ["none", "repeated_error_signature", "repeated_empty_diff"],
}
_SOURCE_KIND = {"type": "string", "enum": list(eval_flywheel.VALID_SOURCE_KINDS)}

PROJECT_OPT_IN_VIEW = _object(
    {
        "enabled": _BOOL,
        "rollout_percent": {**_INT, "minimum": 0, "maximum": 100},
        "fast_profile_id": _NULL_STR,
        "deep_profile_id": _NULL_STR,
    },
    closed=True,
)

PROJECT_OPT_IN_INPUT = _object(
    {
        "enabled": _BOOL,
        "rollout_percent": {**_INT, "minimum": 0, "maximum": 100},
        "fast_profile_id": _NULL_NON_EMPTY,
        "deep_profile_id": _NULL_NON_EMPTY,
    },
    [],
    closed=True,
)

PHASE_POLICY_VIEW = _object(
    {
        "allow_fast_phases": _array(_STR),
        "lock_deep_phases": _array(_STR),
    },
    closed=True,
)

PHASE_POLICY_INPUT = _object(
    {
        "allow_fast_phases": _array(_NON_EMPTY),
        "lock_deep_phases": _array(_NON_EMPTY),
    },
    [],
    closed=True,
)

CIRCUIT_BREAKER_CONFIG_VIEW = _object(
    {
        "enabled": _BOOL,
        "window_days": {**_INT, "minimum": 1, "maximum": 90},
        "min_samples": {**_INT, "minimum": 1, "maximum": 10000},
        "max_retry_rate_delta": {**_NUMBER, "minimum": 0.0, "maximum": 1.0},
        "max_first_pass_drop": {**_NUMBER, "minimum": 0.0, "maximum": 1.0},
        "max_cost_inversion_ratio": {**_NUMBER, "minimum": 1.0, "maximum": 10.0},
        "cooldown_hours": {**_INT, "minimum": 1, "maximum": 720},
    },
    closed=True,
)

CIRCUIT_BREAKER_CONFIG_INPUT = _object(
    {
        "enabled": _BOOL,
        "window_days": {**_INT, "minimum": 1, "maximum": 90},
        "min_samples": {**_INT, "minimum": 1, "maximum": 10000},
        "max_retry_rate_delta": {**_NUMBER, "minimum": 0.0, "maximum": 1.0},
        "max_first_pass_drop": {**_NUMBER, "minimum": 0.0, "maximum": 1.0},
        "max_cost_inversion_ratio": {**_NUMBER, "minimum": 1.0, "maximum": 10.0},
        "cooldown_hours": {**_INT, "minimum": 1, "maximum": 720},
    },
    [],
    closed=True,
)

SMART_ROUTING_CONFIG_VIEW = _object(
    {
        "enabled": _BOOL,
        "rollout_percent": {**_INT, "minimum": 0, "maximum": 100},
        "allow_upgrade": _BOOL,
        "fast_profile_id": _NULL_STR,
        "standard_profile_id": _NULL_STR,
        "deep_profile_id": _NULL_STR,
        "project_opt_in": {"type": "object", "additionalProperties": PROJECT_OPT_IN_VIEW},
        "phase_policy": PHASE_POLICY_VIEW,
        "circuit_breaker": CIRCUIT_BREAKER_CONFIG_VIEW,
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
        "bucket": _NULL_INT,
        "effective_rollout_percent": _INT,
        "circuit_state": _CIRCUIT_STATE,
    },
    ["routed", "tier", "profile_id", "reason"],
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

ROUTING_CIRCUIT_RECORD_VIEW = _object(
    {
        "break_id": _STR,
        "project_id": _STR,
        "use_id": _STR,
        "state": _CIRCUIT_STATE,
        "from_profile_id": _STR,
        "fallback_profile_id": _STR,
        "trigger_reason": _TRIGGER_REASON,
        "window_days": _INT,
        "sample_size": _INT,
        "routed_retry_rate": _NULL_NUMBER,
        "baseline_retry_rate": _NULL_NUMBER,
        "routed_mean_cost_usd": _NULL_NUMBER,
        "baseline_mean_cost_usd": _NULL_NUMBER,
        "sample_task_ids": _array(_STR),
        "eval_lead_status": _STR,
        "opened_at": _NULL_STR,
        "cooldown_until": _NULL_STR,
        "cooldown_elapsed": _BOOL,
        "reset_at": _NULL_STR,
        "reset_by": _NULL_STR,
        "reset_reason": _STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

GROUP_METRICS_VIEW = _object(
    {
        "sample_size": _INT,
        "retry_rate": _NUMBER,
        "first_pass_rate": _NUMBER,
        "mean_cost_usd": _NULL_NUMBER,
        "cost_status": _COST_STATUS,
        "top_rework_task_ids": _array(_STR),
    },
    closed=True,
)

GROUP_METRICS_INPUT = _object(
    {
        "sample_size": {**_INT, "minimum": 0},
        "retry_rate": {**_NUMBER, "minimum": 0.0, "maximum": 1.0},
        "first_pass_rate": {**_NUMBER, "minimum": 0.0, "maximum": 1.0},
        "mean_cost_usd": _NULL_NUMBER,
        "cost_status": _COST_STATUS,
        "top_rework_task_ids": _array(_STR),
    },
    ["sample_size", "retry_rate", "first_pass_rate"],
    closed=True,
)

CIRCUIT_EVALUATION_VIEW = _object(
    {
        "should_trip": _BOOL,
        "trigger_reason": _NULL_TRIGGER_REASON,
        "detail": _STR,
        "retry_rate_delta": _NULL_NUMBER,
        "first_pass_drop": _NULL_NUMBER,
        "cost_ratio": _NULL_NUMBER,
        "sample_task_ids": _array(_STR),
    },
    closed=True,
)

CIRCUIT_EVALUATE_RESULT_VIEW = _object(
    {
        "project_id": _STR,
        "use_id": _STR,
        "dry_run": _BOOL,
        "evaluation": CIRCUIT_EVALUATION_VIEW,
        "routed": GROUP_METRICS_VIEW,
        "baseline": GROUP_METRICS_VIEW,
        "circuit": {**ROUTING_CIRCUIT_RECORD_VIEW, "type": ["object", "null"]},
        "fallback_event": {"type": ["object", "null"]},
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
    "SmartRoutingProjectOptIn": PROJECT_OPT_IN_VIEW,
    "SmartRoutingPhasePolicy": PHASE_POLICY_VIEW,
    "SmartRoutingCircuitBreakerConfig": CIRCUIT_BREAKER_CONFIG_VIEW,
    "SmartRoutingConfig": SMART_ROUTING_CONFIG_VIEW,
    "ComplexityDecision": COMPLEXITY_DECISION_VIEW,
    "RoutingResolution": ROUTING_RESOLUTION_VIEW,
    "SmartRoutingPreview": SMART_ROUTING_PREVIEW_VIEW,
    "RoutingCircuitRecord": ROUTING_CIRCUIT_RECORD_VIEW,
    "RoutingCohortMetrics": GROUP_METRICS_VIEW,
    "RoutingCircuitEvaluation": CIRCUIT_EVALUATION_VIEW,
    "RoutingCircuitEvaluateResult": CIRCUIT_EVALUATE_RESULT_VIEW,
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
        "Returns the enabled flag, canary rollout, project opt-ins, phase policy, circuit breaker config, and Agent Profile IDs. Operator only.",
        _object({}, [], closed=True),
        SMART_ROUTING_CONFIG_VIEW,
        risk="read",
    ),
    _op(
        "smart_routing.update",
        "/api/v1/smart_routing/update",
        "Update smart tiered model routing configuration.",
        "Persists canary rollout, project opt-ins, phase policy, circuit breaker thresholds, and Agent Profile IDs after RFC 0001 validation. Operator only.",
        _object(
            {
                "enabled": _BOOL,
                "rollout_percent": {**_INT, "minimum": 0, "maximum": 100},
                "allow_upgrade": _BOOL,
                "fast_profile_id": _NULL_NON_EMPTY,
                "standard_profile_id": _NULL_NON_EMPTY,
                "deep_profile_id": _NULL_NON_EMPTY,
                "project_opt_in": {"type": "object", "additionalProperties": PROJECT_OPT_IN_INPUT},
                "phase_policy": PHASE_POLICY_INPUT,
                "circuit_breaker": CIRCUIT_BREAKER_CONFIG_INPUT,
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
        "Classifies sample turn input without invoking any model and resolves the configured tier profile, canary bucket, phase lock, or fallback. Operator only.",
        _object(
            {
                "text": _NON_EMPTY,
                "has_stack_trace": _BOOL,
                "file_count": {**_INT, "minimum": 0},
                "prior_failures": {**_INT, "minimum": 0},
                "is_readonly_query": _BOOL,
                "fallback_profile_id": _NULL_NON_EMPTY,
                "project_id": _NULL_NON_EMPTY,
                "task_id": _NULL_NON_EMPTY,
                "use_id": _NON_EMPTY,
                "phase": _NULL_NON_EMPTY,
            },
            ["text"],
            closed=True,
        ),
        SMART_ROUTING_PREVIEW_VIEW,
        risk="read",
    ),
    _op(
        "smart_routing.circuits_list",
        "/api/v1/smart_routing/circuits_list",
        "List smart routing anti-cost-inversion circuit breaker records.",
        "Returns open, half-open, and closed circuit records with cohort metrics and pending eval negative-sample leads. Operator only.",
        _object(
            {
                "project_id": _NULL_NON_EMPTY,
                "use_id": _NULL_NON_EMPTY,
                "state": _CIRCUIT_STATE,
                "limit": {**_INT, "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"circuits": _array(ROUTING_CIRCUIT_RECORD_VIEW), "total": _INT}, closed=True),
        risk="read",
    ),
    _op(
        "smart_routing.circuit_reset",
        "/api/v1/smart_routing/circuit_reset",
        "Reset or half-open a smart routing circuit breaker.",
        "Transitions a tripped circuit record to closed or half_open (5% canary probe) with an operator audit reason. Operator only.",
        _object(
            {
                "break_id": _NON_EMPTY,
                "target_state": _RESET_STATE,
                "reason": _STR,
            },
            ["break_id"],
            closed=True,
        ),
        _object({"circuit": ROUTING_CIRCUIT_RECORD_VIEW}, closed=True),
        risk="write",
    ),
    _op(
        "smart_routing.evaluate_circuits",
        "/api/v1/smart_routing/evaluate_circuits",
        "Evaluate smart routing circuit breaker window signals.",
        "Compares routed-fast and baseline retry rates, first-pass rates, and known task costs and trips the circuit on regression or cost inversion. Operator only.",
        _object(
            {
                "project_id": _NULL_NON_EMPTY,
                "use_id": _NON_EMPTY,
                "dry_run": _BOOL,
                "routed_signals": GROUP_METRICS_INPUT,
                "baseline_signals": GROUP_METRICS_INPUT,
            },
            [],
            closed=True,
        ),
        CIRCUIT_EVALUATE_RESULT_VIEW,
        risk="write",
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
            fields = (
                "enabled",
                "rollout_percent",
                "allow_upgrade",
                "fast_profile_id",
                "standard_profile_id",
                "deep_profile_id",
                "project_opt_in",
                "phase_policy",
                "circuit_breaker",
            )
            if not any(field in arguments for field in fields):
                raise PublicOpError(
                    ErrorCode.INVALID,
                    "provide at least one of enabled, rollout_percent, allow_upgrade, fast_profile_id, "
                    "standard_profile_id, deep_profile_id, project_opt_in, phase_policy, circuit_breaker",
                )
            kwargs = {field: arguments[field] for field in fields if field in arguments}
            config = await smart_routing.update_config(**kwargs)
            return config.to_dict()

        if op_id == "smart_routing.preview":
            config = await smart_routing.get_config()
            use_canary_preview = (
                any(key in arguments for key in ("project_id", "task_id", "use_id", "phase"))
                or config.rollout_percent > 0
                or bool(config.project_opt_in)
            )
            if use_canary_preview:
                ctx = smart_routing_engine.RoutingContext(
                    use_id=arguments.get("use_id", "worker"),
                    text=arguments["text"],
                    project_id=arguments.get("project_id"),
                    task_id=arguments.get("task_id"),
                    phase=arguments.get("phase"),
                    has_stack_trace=arguments.get("has_stack_trace", False),
                    file_count=arguments.get("file_count", 0),
                    prior_failures=arguments.get("prior_failures", 0),
                    is_readonly_query=arguments.get("is_readonly_query", False),
                    fallback_profile_id=arguments.get("fallback_profile_id"),
                )
                active_circuit = None
                try:
                    active_circuit = await db_circuit.get_active_circuit(ctx.project_id, ctx.use_id)
                except Exception:
                    active_circuit = None
                outcome = smart_routing_engine.evaluate_routing_sync(
                    config, ctx, active_circuit=active_circuit
                )
                res_dict = outcome.to_resolution_dict()
                res_dict.pop("fallback_event", None)
                return {
                    "config": config.to_dict(),
                    "decision": outcome.decision.to_dict(),
                    "resolution": res_dict,
                }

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

        if op_id == "smart_routing.circuits_list":
            circuits = await smart_routing_circuit.list_circuits(
                project_id=arguments.get("project_id"),
                use_id=arguments.get("use_id"),
                state=arguments.get("state"),
                limit=arguments.get("limit", 50),
            )
            return {"circuits": circuits, "total": len(circuits)}

        if op_id == "smart_routing.circuit_reset":
            actor = getattr(principal, "id", None) or "operator"
            circuit = await smart_routing_circuit.reset_circuit(
                arguments["break_id"],
                target_state=arguments.get("target_state", "closed"),
                reset_by=str(actor),
                reset_reason=arguments.get("reason", ""),
            )
            return {"circuit": circuit}

        if op_id == "smart_routing.evaluate_circuits":
            return await smart_routing_circuit.evaluate_and_trip(
                project_id=arguments.get("project_id"),
                use_id=arguments.get("use_id", "worker"),
                dry_run=arguments.get("dry_run", False),
                routed_signals=arguments.get("routed_signals"),
                baseline_signals=arguments.get("baseline_signals"),
            )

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
    except db_circuit.CircuitTableUnavailableError as exc:
        raise PublicOpError(ErrorCode.UNAVAILABLE, str(exc)) from None
    except (smart_routing_circuit.CircuitNotFoundError, eval_flywheel.CaseNotFoundError) as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except (smart_routing.SmartRoutingError, eval_flywheel.EvalFlywheelError, ValueError) as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
