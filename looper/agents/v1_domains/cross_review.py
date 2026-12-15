"""Operator-only Multi-Profile Cross-Review & Arbiter API (``/api/v1/cross_review/*``).

Manages settings-backed cross-review presets referencing configured Agent Profile IDs
(zero hardcoded models) and evaluates/deduplicates findings with consensus verdicts
bound to ``head_sha``.
"""

from __future__ import annotations

from .. import cross_review
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_SEVERITY = {"type": "string", "enum": [sev.value for sev in cross_review.SEVERITY_ORDER]}
_CONSENSUS_TIER = {"type": "string", "enum": [tier.value for tier in cross_review.ConsensusTier]}
_VERDICT = {"type": "string", "enum": [verdict.value for verdict in cross_review.ReviewVerdict]}

PRESET_VIEW = _object(
    {
        "id": _STR,
        "name": _STR,
        "reviewer_profile_ids": _array(_STR),
        "arbiter_profile_id": _NULL_STR,
        "min_blocking_consensus": _INT,
        "require_head_sha_match": _BOOL,
    },
    closed=True,
)

FINDING_INPUT = _object(
    {
        "reviewer_profile_id": _NON_EMPTY,
        "path": _NON_EMPTY,
        "line_start": {**_INT, "minimum": 1},
        "line_end": {**_INT, "minimum": 1},
        "severity": _SEVERITY,
        "category": _NON_EMPTY,
        "summary": _NON_EMPTY,
        "suggestion": _STR,
    },
    ["reviewer_profile_id", "path", "line_start", "severity", "category", "summary"],
    closed=True,
)

SYNTHESIZED_FINDING_VIEW = _object(
    {
        "finding_id": _STR,
        "path": _STR,
        "line_start": _INT,
        "line_end": _INT,
        "severity": _SEVERITY,
        "category": _STR,
        "summary": _STR,
        "suggestion": _STR,
        "consensus_count": _INT,
        "total_reviewers": _INT,
        "consensus_tier": _CONSENSUS_TIER,
        "supporting_profiles": _array(_STR),
        "supporting_summaries": _array(_STR),
        "merged_count": _INT,
        "qualifies_blocking": _BOOL,
    },
    closed=True,
)

SYNTHESIS_VIEW = _object(
    {
        "verdict": _VERDICT,
        "head_sha": _STR,
        "fingerprint": _STR,
        "reviewer_profile_ids": _array(_STR),
        "arbiter_profile_id": _NULL_STR,
        "min_blocking_consensus": _INT,
        "findings": _array(SYNTHESIZED_FINDING_VIEW),
        "blocking_count": _INT,
        "qualifying_blocking_count": _INT,
        "disputed_blocking_count": _INT,
        "advisory_count": _INT,
        "nit_count": _INT,
        "needs_arbiter": _BOOL,
        "reason": _STR,
    },
    closed=True,
)

SCHEMAS = {
    "CrossReviewPreset": PRESET_VIEW,
    "CrossReviewFindingInput": FINDING_INPUT,
    "CrossReviewSynthesizedFinding": SYNTHESIZED_FINDING_VIEW,
    "CrossReviewSynthesis": SYNTHESIS_VIEW,
}
RESULTS: dict[str, dict] = {}


def _op(action: str, summary: str, detail: str, request: dict, result: dict, *, risk: str) -> Operation:
    description = f"{summary} {detail}".strip() if detail else summary
    return Operation(
        "cross_review." + action,
        "POST",
        "/api/v1/cross_review/" + action,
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
        "presets_list",
        "List configured multi-profile cross-review presets.",
        "Returns all saved presets from system settings referencing configured Agent Profile IDs. Operator only.",
        _object({}, [], closed=True),
        _object({"presets": _array(PRESET_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "presets_save",
        "Create or update a multi-profile cross-review preset.",
        "Validates 2 to 4 distinct configured reviewer Agent Profile IDs and an optional arbiter profile ID. Operator only.",
        _object(
            {
                "id": _STR,
                "name": _NON_EMPTY,
                "reviewer_profile_ids": {
                    **_array(_NON_EMPTY),
                    "minItems": cross_review.MIN_PRESET_REVIEWERS,
                    "maxItems": cross_review.MAX_PRESET_REVIEWERS,
                },
                "arbiter_profile_id": _NULL_STR,
                "min_blocking_consensus": {
                    **_INT,
                    "minimum": 1,
                    "maximum": cross_review.MAX_PRESET_REVIEWERS,
                },
                "require_head_sha_match": _BOOL,
            },
            ["name", "reviewer_profile_ids"],
            closed=True,
        ),
        _object({"preset": PRESET_VIEW}, closed=True),
        risk="write",
    ),
    _op(
        "presets_delete",
        "Delete a multi-profile cross-review preset.",
        "Removes the preset by preset_id from system settings. Operator only.",
        _object({"preset_id": _NON_EMPTY}, ["preset_id"], closed=True),
        _object({"preset_id": _STR, "deleted": _BOOL}, closed=True),
        risk="write",
    ),
    _op(
        "evaluate_findings",
        "Deduplicate multi-profile review findings and synthesize a verdict.",
        "Merges overlapping findings by path, line range, and category across reviewers, enforcing optional head_sha match. Operator only.",
        _object(
            {
                "head_sha": _NON_EMPTY,
                "expected_head_sha": _NULL_STR,
                "preset_id": _NULL_STR,
                "reviewer_profile_ids": {
                    **_array(_NON_EMPTY),
                    "minItems": 1,
                    "maxItems": cross_review.MAX_PRESET_REVIEWERS,
                },
                "arbiter_profile_id": _NULL_STR,
                "min_blocking_consensus": {
                    **_INT,
                    "minimum": 1,
                    "maximum": cross_review.MAX_PRESET_REVIEWERS,
                },
                "require_head_sha_match": _BOOL,
                "line_tolerance": {
                    **_INT,
                    "minimum": 0,
                    "maximum": cross_review.MAX_LINE_TOLERANCE,
                },
                "findings": _array(FINDING_INPUT),
            },
            ["head_sha", "findings"],
            closed=True,
        ),
        SYNTHESIS_VIEW,
        risk="read",
    ),
)


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.split(".", 1)[1]
    try:
        if action == "presets_list":
            presets = await cross_review.list_presets()
            return {"presets": [preset.to_dict() for preset in presets]}

        if action == "presets_save":
            preset = await cross_review.save_preset(arguments)
            return {"preset": preset.to_dict()}

        if action == "presets_delete":
            preset_id = arguments["preset_id"].strip()
            deleted = await cross_review.delete_preset(preset_id)
            if not deleted:
                raise cross_review.PresetNotFoundError(
                    f"cross-review preset {preset_id!r} not found"
                )
            return {"preset_id": preset_id, "deleted": True}

        if action == "evaluate_findings":
            preset_id = arguments.get("preset_id")
            preset: cross_review.CrossReviewPreset | None = None
            if preset_id is not None and str(preset_id).strip():
                preset = await cross_review.get_preset(str(preset_id).strip())
                if preset is None:
                    raise cross_review.PresetNotFoundError(
                        f"cross-review preset {preset_id!r} not found"
                    )

            reviewer_ids = arguments.get("reviewer_profile_ids")
            if reviewer_ids is None:
                if preset is None:
                    raise cross_review.CrossReviewError(
                        "provide reviewer_profile_ids or preset_id"
                    )
                reviewer_ids = preset.reviewer_profile_ids

            arbiter_id = (
                arguments["arbiter_profile_id"]
                if "arbiter_profile_id" in arguments
                else (preset.arbiter_profile_id if preset is not None else None)
            )
            min_consensus = (
                arguments["min_blocking_consensus"]
                if "min_blocking_consensus" in arguments
                else (preset.min_blocking_consensus if preset is not None else 1)
            )
            require_head_sha_match = (
                arguments["require_head_sha_match"]
                if "require_head_sha_match" in arguments
                else (preset.require_head_sha_match if preset is not None else True)
            )
            line_tolerance = arguments.get("line_tolerance", cross_review.DEFAULT_LINE_TOLERANCE)

            synthesis = cross_review.deduplicate_and_synthesize(
                arguments["findings"],
                head_sha=arguments["head_sha"],
                reviewer_profile_ids=reviewer_ids,
                min_blocking_consensus=min_consensus,
                expected_head_sha=arguments.get("expected_head_sha"),
                require_head_sha_match=require_head_sha_match,
                line_tolerance=line_tolerance,
                arbiter_profile_id=arbiter_id,
            )
            return synthesis.to_dict()

        raise PublicOpError(ErrorCode.INVALID, f"unknown action: {action}")
    except cross_review.HeadShaDriftError as exc:
        raise PublicOpError(
            ErrorCode.FINGERPRINT_DRIFTED,
            str(exc),
            details={"reason": "head_sha_mismatch"},
        ) from None
    except cross_review.PresetConflictError as exc:
        raise PublicOpError(ErrorCode.CONFLICT, str(exc)) from None
    except cross_review.PresetNotFoundError as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except (cross_review.CrossReviewError, ValueError) as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
