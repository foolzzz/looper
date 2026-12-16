"""Operator-only Prompt Diet & Playbook Decomposer API (``/api/v1/prompt_diet/*``).

Provides deterministic monolith ``system_prompt`` decomposition previews,
dry-run-first transactional application with automatic rollback snapshots,
snapshot history listing, and one-click atomic rollback.
"""

from __future__ import annotations

from ...db import digital_employee_autonomy as db_autonomy
from .. import prompt_diet
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_NON_EMPTY = {"type": "string", "minLength": 1}
_NUM = {"type": "number"}
_ACTION = {"type": "string", "enum": ["create", "update", "unchanged"]}
_STAKES = {"type": "string", "enum": sorted(db_autonomy.VALID_STAKES_LEVELS)}
_MAX_SOUL_CHARS = {
    "type": "integer",
    "minimum": prompt_diet.MIN_MAX_SOUL_CHARS,
    "maximum": prompt_diet.MAX_MAX_SOUL_CHARS,
    "default": prompt_diet.DEFAULT_MAX_SOUL_CHARS,
}

PLAYBOOK_CANDIDATE_VIEW = _object(
    {
        "slug": _STR,
        "title": _STR,
        "trigger_keywords": _array(_STR),
        "sop_markdown": _STR,
        "required_tools": _array(_STR),
        "stakes_level": _STAKES,
        "enabled": _BOOL,
        "action": _ACTION,
    },
    closed=True,
)

PLAYBOOK_OVERRIDE_INPUT = _object(
    {
        "slug": _NON_EMPTY,
        "title": _NON_EMPTY,
        "trigger_keywords": _array(_STR),
        "sop_markdown": _STR,
        "required_tools": _array(_STR),
        "stakes_level": _STAKES,
        "enabled": _BOOL,
    },
    ["slug", "title", "sop_markdown"],
    closed=True,
)

PREVIEW_REQUEST = _object(
    {
        "manager_id": _NON_EMPTY,
        "max_soul_chars": _MAX_SOUL_CHARS,
    },
    ["manager_id"],
    closed=True,
)

PREVIEW_RESULT = _object(
    {
        "manager_id": _STR,
        "manager_name": _STR,
        "max_soul_chars": _INT,
        "before_chars": _INT,
        "after_soul_chars": _INT,
        "saved_chars": _INT,
        "saved_ratio": _NUM,
        "estimated_tokens_saved_per_turn": _INT,
        "already_lean": _BOOL,
        "soul_prompt": _STR,
        "playbooks": _array(PLAYBOOK_CANDIDATE_VIEW),
    },
    closed=True,
)

APPLY_REQUEST = _object(
    {
        "manager_id": _NON_EMPTY,
        "max_soul_chars": _MAX_SOUL_CHARS,
        "dry_run": _BOOL,
        "soul_prompt": _NULL_STR,
        "playbooks": _array(PLAYBOOK_OVERRIDE_INPUT),
    },
    ["manager_id"],
    closed=True,
)

APPLY_RESULT = _object(
    {
        "manager_id": _STR,
        "manager_name": _STR,
        "max_soul_chars": _INT,
        "dry_run": _BOOL,
        "applied": _BOOL,
        "changed": _BOOL,
        "snapshot_id": _NULL_STR,
        "before_chars": _INT,
        "after_soul_chars": _INT,
        "saved_chars": _INT,
        "saved_ratio": _NUM,
        "estimated_tokens_saved_per_turn": _INT,
        "already_lean": _BOOL,
        "soul_prompt": _STR,
        "playbooks": _array(PLAYBOOK_CANDIDATE_VIEW),
    },
    closed=True,
)

SNAPSHOTS_REQUEST = _object(
    {
        "manager_id": _NON_EMPTY,
    },
    ["manager_id"],
    closed=True,
)

SNAPSHOT_SUMMARY_VIEW = _object(
    {
        "snapshot_id": _STR,
        "created_at": _STR,
        "manager_id": _STR,
        "before_chars": _INT,
        "after_soul_chars": _INT,
        "playbook_count": _INT,
        "previous_playbook_count": _INT,
    },
    closed=True,
)

SNAPSHOTS_RESULT = _object(
    {
        "manager_id": _STR,
        "snapshots": _array(SNAPSHOT_SUMMARY_VIEW),
    },
    closed=True,
)

ROLLBACK_REQUEST = _object(
    {
        "manager_id": _NON_EMPTY,
        "snapshot_id": _NON_EMPTY,
    },
    ["manager_id", "snapshot_id"],
    closed=True,
)

ROLLBACK_RESULT = _object(
    {
        "manager_id": _STR,
        "snapshot_id": _STR,
        "restored": _BOOL,
        "restored_system_prompt_chars": _INT,
        "restored_playbooks": _array(_STR),
        "deleted_playbooks": _array(_STR),
    },
    closed=True,
)

OPERATIONS = (
    Operation(
        "prompt_diet.preview",
        "POST",
        "/api/v1/prompt_diet/preview",
        "Preview deterministic decomposition of a Manager system prompt into a lean SOUL and on-demand Playbooks.",
        "Preview deterministic decomposition of a Manager system prompt into a lean SOUL and on-demand Playbooks. "
        "Read-only: performs zero database writes and returns character/token savings and Playbook candidates.",
        PREVIEW_REQUEST,
        PREVIEW_RESULT,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "prompt_diet.apply",
        "POST",
        "/api/v1/prompt_diet/apply",
        "Apply Prompt Diet decomposition to a Manager system prompt and upsert extracted Playbooks.",
        "Apply Prompt Diet decomposition to a Manager system prompt and upsert extracted Playbooks. "
        "Defaults to dry_run=true; when dry_run=false, saves an atomic rollback snapshot before updating in one transaction.",
        APPLY_REQUEST,
        APPLY_RESULT,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "prompt_diet.snapshots",
        "POST",
        "/api/v1/prompt_diet/snapshots",
        "List recent Prompt Diet rollback snapshots for a Manager.",
        "List recent Prompt Diet rollback snapshots for a Manager. Returns up to 5 newest snapshots with char and Playbook counts.",
        SNAPSHOTS_REQUEST,
        SNAPSHOTS_RESULT,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "prompt_diet.rollback",
        "POST",
        "/api/v1/prompt_diet/rollback",
        "Roll back a Manager system prompt and Playbooks to a stored Prompt Diet snapshot.",
        "Roll back a Manager system prompt and Playbooks to a stored Prompt Diet snapshot. "
        "Restores the exact previous system_prompt and Playbook set atomically in one transaction.",
        ROLLBACK_REQUEST,
        ROLLBACK_RESULT,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)

RESULTS: dict[str, object] = {}


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.split(".", 1)[1]
    fleet = getattr(server, "_managers", None)
    try:
        if action == "preview":
            return await prompt_diet.preview_prompt_diet(
                arguments["manager_id"],
                max_soul_chars=int(arguments.get("max_soul_chars", prompt_diet.DEFAULT_MAX_SOUL_CHARS)),
            )

        if action == "apply":
            return await prompt_diet.apply_prompt_diet(
                arguments["manager_id"],
                max_soul_chars=int(arguments.get("max_soul_chars", prompt_diet.DEFAULT_MAX_SOUL_CHARS)),
                dry_run=bool(arguments.get("dry_run", True)),
                soul_prompt=arguments.get("soul_prompt"),
                playbooks=arguments.get("playbooks"),
                fleet=fleet,
            )

        if action == "snapshots":
            return await prompt_diet.list_prompt_diet_snapshots(arguments["manager_id"])

        if action == "rollback":
            return await prompt_diet.rollback_prompt_diet(
                arguments["manager_id"],
                arguments["snapshot_id"],
                fleet=fleet,
            )

        raise PublicOpError(ErrorCode.INVALID, f"unknown action: {action}")
    except LookupError as exc:
        raise PublicOpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except ValueError as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc)) from None
