"""Operator-only M3 Track A intelligence-loop observability, unpriced_runs diagnosis, and eval export API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...db import intelligence_loop as db_il
from .. import eval_flywheel, intelligence_loop_metrics as il_metrics
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_NUMBER = {"type": "number"}
_NULL_NUMBER: dict[str, Any] = {"type": ["number", "null"]}
_TARGET_MODE = {"type": "string", "enum": list(eval_flywheel.VALID_TARGET_MODES)}
_SOURCE_KIND = {"type": "string", "enum": list(eval_flywheel.VALID_SOURCE_KINDS)}

EVAL_FLYWHEEL_EXPORT_VIEW = _object(
    {
        "export_id": _STR,
        "case_id": _STR,
        "source_kind": _SOURCE_KIND,
        "source_ref": _STR,
        "task_id": _NULL_STR,
        "target_mode": _TARGET_MODE,
        "export_path": _STR,
        "redaction_sha256": _STR,
        "ci_gate_status": _STR,
        "last_smoke_at": _NULL_STR,
        "created_by": _STR,
        "created_at": _STR,
        "updated_at": _STR,
    },
    closed=True,
)

INTELLIGENCE_LOOP_RES = _object(
    {
        "days": _INT,
        "filters": _OBJ,
        "window": _OBJ,
        "task_quality": _OBJ,
        "bot_memory": _OBJ,
        "smart_routing_health": _OBJ,
        "eval_flywheel": _OBJ,
        "bot_collab": _OBJ,
    },
    ["days", "filters", "window", "task_quality", "bot_memory", "smart_routing_health", "eval_flywheel"],
    closed=True,
)

UNPRICED_DIAGNOSE_RES = _object(
    {
        "days": _INT,
        "window": _OBJ,
        "total_ended_runs": _INT,
        "unpriced_total": _INT,
        "unpriced_rate": _NUMBER,
        "sampled_unpriced_count": _INT,
        "sample_truncated": _BOOL,
        "sample_coverage_rate": _NUMBER,
        "by_cause": _OBJ,
        "top_offenders": _array(_OBJ),
        "causes": _array(_OBJ),
    },
    ["days", "window", "total_ended_runs", "unpriced_total", "unpriced_rate", "by_cause", "top_offenders", "causes"],
    closed=True,
)

EXPORT_TASK_CASE_RES = _object(
    {
        "case": _OBJ,
        "export": EVAL_FLYWHEEL_EXPORT_VIEW,
    },
    ["case", "export"],
    closed=True,
)

LIST_EXPORTS_RES = _object(
    {
        "exports": _array(EVAL_FLYWHEEL_EXPORT_VIEW),
        "total": _INT,
        "last_smoke_pass_rate": _NULL_NUMBER,
    },
    ["exports", "total", "last_smoke_pass_rate"],
    closed=True,
)

SCHEMAS = {
    "EvalFlywheelExport": EVAL_FLYWHEEL_EXPORT_VIEW,
    "IntelligenceLoopMetrics": INTELLIGENCE_LOOP_RES,
    "UnpricedRunsDiagnosis": UNPRICED_DIAGNOSE_RES,
    "ExportTaskCaseResult": EXPORT_TASK_CASE_RES,
    "EvalFlywheelExportList": LIST_EXPORTS_RES,
}
RESULTS: dict[str, dict[str, Any]] = {}

OPERATIONS = (
    Operation(
        "metrics.intelligence_loop",
        "POST",
        "/api/v1/metrics/intelligence_loop",
        "Read unified intelligence-loop observability metrics for a window.",
        "Read unified intelligence-loop observability metrics for a window. Zero LLM cost; aggregates task first-pass rate, "
        "attempts per accepted step, cost per completed task, 4-cause unpriced_runs summary, 4-tier Bot memory hit rate, "
        "6 deterministic guardrail counts and operator false-positive override rate, 3am Tidy-up undo rate, smart routing health, "
        "eval flywheel leads, and cross-Bot collaboration telemetry (bot_collab). Operator only.",
        _object(
            {
                "days": {"type": "integer", "minimum": 1, "maximum": 90, "default": 7},
                "project_id": _NON_EMPTY,
                "bot_id": _NON_EMPTY,
            },
            [],
            closed=True,
        ),
        INTELLIGENCE_LOOP_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "metrics.unpriced_runs_diagnose",
        "POST",
        "/api/v1/metrics/unpriced_runs_diagnose",
        "Diagnose unpriced LLM runs into 4 deterministic root causes with remediation links.",
        "Diagnose unpriced LLM runs into 4 deterministic root causes with remediation links. "
        "Classifies every ended llm_records row with cost_usd IS NULL in the window into missing_catalog_price, "
        "subscription_oauth, aborted_no_result, or model_alias_mismatch with redacted top offenders. Operator only.",
        _object(
            {
                "days": {"type": "integer", "minimum": 1, "maximum": 90, "default": 7},
                "project_id": _NON_EMPTY,
                "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 500},
            },
            [],
            closed=True,
        ),
        UNPRICED_DIAGNOSE_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "eval_flywheel.export_task_case",
        "POST",
        "/api/v1/eval_flywheel/export_task_case",
        "Extract, redact, and export a failed/reworked task or routing circuit break as a regression eval case.",
        "Extract, redact, and export a failed/reworked task or routing circuit break as a regression eval case. "
        "Automatically pulls minimal failure/retry context from tasks and step_attempts (or routing_circuit_breaks), "
        "applies multi-stage fail-closed redaction, writes the local .local/eval_flywheel case (and optionally repo evals), "
        "and records the export in eval_flywheel_exports. Operator only.",
        _object(
            {
                "task_id": _NON_EMPTY,
                "circuit_break_id": _NON_EMPTY,
                "target_mode": _TARGET_MODE,
                "title": _NON_EMPTY,
                "case_id": _NON_EMPTY,
                "expected_patterns": _array(_NON_EMPTY),
                "forbidden_patterns": _array(_NON_EMPTY),
                "target_playbook_slug": _NON_EMPTY,
                "contract_target": _NON_EMPTY,
                "repo_root": _NON_EMPTY,
            },
            [],
            closed=True,
        ),
        EXPORT_TASK_CASE_RES,
        risk="write",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "eval_flywheel.list_exports",
        "POST",
        "/api/v1/eval_flywheel/list_exports",
        "List exported eval flywheel regression cases and their CI gate status.",
        "List exported eval flywheel regression cases and their CI gate status. "
        "Reads eval_flywheel_exports with optional source_kind/target_mode filters. Operator only.",
        _object(
            {
                "source_kind": _SOURCE_KIND,
                "target_mode": _TARGET_MODE,
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
            },
            [],
            closed=True,
        ),
        LIST_EXPORTS_RES,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


def _runtime_root_from_server(server: Any) -> Path:
    root = getattr(server, "_runtime_root", None)
    if root is not None:
        return Path(root)
    return Path.home() / ".looper"


async def run(server, operation, arguments, principal, headers):
    del principal, headers
    op = operation.operation_id
    runtime_root = _runtime_root_from_server(server)

    if op == "metrics.intelligence_loop":
        return await il_metrics.compute_intelligence_loop(
            days=int(arguments.get("days", 7)),
            project_id=arguments.get("project_id"),
            bot_id=arguments.get("bot_id"),
            runtime_root=runtime_root,
        )

    if op == "metrics.unpriced_runs_diagnose":
        return await il_metrics.diagnose_unpriced_runs(
            days=int(arguments.get("days", 7)),
            project_id=arguments.get("project_id"),
            limit=int(arguments.get("limit", 500)),
        )

    if op == "eval_flywheel.export_task_case":
        try:
            repo_root = arguments.get("repo_root") or getattr(server, "_repo_root", None)
            return await eval_flywheel.export_task_case(
                runtime_root,
                task_id=arguments.get("task_id"),
                circuit_break_id=arguments.get("circuit_break_id"),
                target_mode=str(arguments.get("target_mode") or "local_only"),
                title=arguments.get("title"),
                expected_patterns=arguments.get("expected_patterns"),
                forbidden_patterns=arguments.get("forbidden_patterns"),
                target_playbook_slug=arguments.get("target_playbook_slug"),
                contract_target=arguments.get("contract_target"),
                case_id=arguments.get("case_id"),
                repo_root=repo_root,
            )
        except eval_flywheel.CaseNotFoundError as exc:
            raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
        except eval_flywheel.RedactionFailedError as exc:
            raise PublicOpError(ErrorCode.INVALID, str(exc), details={"reason": "redaction_failed"}) from None
        except eval_flywheel.EvalFlywheelError as exc:
            raise PublicOpError(ErrorCode.INVALID, str(exc)) from None

    if op == "eval_flywheel.list_exports":
        exports = await db_il.list_eval_flywheel_exports(
            source_kind=arguments.get("source_kind"),
            target_mode=arguments.get("target_mode"),
            limit=int(arguments.get("limit", 100)),
        )
        counts = await db_il.eval_flywheel_export_counts()
        return {
            "exports": exports,
            "total": len(exports),
            "last_smoke_pass_rate": counts["last_smoke_pass_rate"],
        }

    raise PublicOpError(ErrorCode.INVALID, f"unknown operation: {op}")
