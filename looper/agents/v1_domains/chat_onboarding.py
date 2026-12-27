"""Operator-only HTTP v1 domain for Track C: Inline Visuals & Chat-as-Config Onboarding."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import bot_memory_guardrails as guardrails, chat_onboarding
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object, validate_arguments
from ..ops import ErrorCode, OpError

_NON_EMPTY = {"type": "string", "minLength": 1}

FLAGS_VIEW = _object(
    {
        "inline_visuals_enabled": _BOOL,
        "chat_onboarding_enabled": _BOOL,
    },
    closed=True,
)

SOUL_DRAFT_VIEW = _object(
    {
        "draft_id": _STR,
        "bot_id": _STR,
        "bot_name": _STR,
        "mission": _STR,
        "proposed_soul": _STR,
        "diff_preview": _STR,
        "created_at": _STR,
    },
    closed=True,
)

SETUP_ACTION_VIEW = _object(
    {
        "type": {"type": "string", "enum": ["inline_api", "navigate"]},
        "operation": _STR,
        "target_hash": _STR,
        "payload_preview": _OBJ,
    },
    closed=True,
)

SETUP_CARD_VIEW = _object(
    {
        "card_id": _STR,
        "kind": {
            "type": "string",
            "enum": ["connect_channel", "bind_project", "enable_vault_read", "install_skill"],
        },
        "title_zh": _STR,
        "title_en": _STR,
        "summary_zh": _STR,
        "summary_en": _STR,
        "action": SETUP_ACTION_VIEW,
    },
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "onboarding.settings_get",
        "POST",
        "/api/v1/onboarding/settings_get",
        "Read default-off feature flags for Inline Visuals and Chat-as-Config Onboarding.",
        "Read default-off feature flags for Inline Visuals and Chat-as-Config Onboarding. Covers ui.inline_visuals.enabled and onboarding.chat_config.enabled. Operator only.",
        _object({}, closed=True),
        FLAGS_VIEW,
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "onboarding.settings_update",
        "POST",
        "/api/v1/onboarding/settings_update",
        "Update feature flags for Inline Visuals and Chat-as-Config Onboarding.",
        "Update feature flags for Inline Visuals and Chat-as-Config Onboarding. Controls ui.inline_visuals.enabled and onboarding.chat_config.enabled. Operator only.",
        _object(
            {
                "inline_visuals_enabled": _BOOL,
                "chat_onboarding_enabled": _BOOL,
            },
            [],
            closed=True,
        ),
        FLAGS_VIEW,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "onboarding.state_get",
        "POST",
        "/api/v1/onboarding/state_get",
        "Read a Bot's onboarding state, pending SOUL.md draft, and inline Setup cards.",
        "Read a Bot's onboarding state, pending SOUL.md draft, and inline Setup cards. Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "missing_skills": _array(_STR),
            },
            ["bot_id"],
            closed=True,
        ),
        _object(
            {
                "bot_id": _STR,
                "inline_visuals_enabled": _BOOL,
                "chat_onboarding_enabled": _BOOL,
                "onboarding_state": _STR,
                "goal": _STR,
                "soul_draft": {"anyOf": [SOUL_DRAFT_VIEW, {"type": "null"}]},
                "setup_cards": _array(SETUP_CARD_VIEW),
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "onboarding.quick_create_bot",
        "POST",
        "/api/v1/onboarding/quick_create_bot",
        "Create a Bot in one step from a natural-language goal with safe defaults.",
        "Create a Bot in one step from a natural-language goal with safe defaults. Uses tools=tasks, task_scope=own, routing_mode=explicit_only, and marks it awaiting_first_task. Operator only.",
        _object(
            {
                "goal": _NON_EMPTY,
                "name": _NULL_STR,
                "key": _NULL_STR,
                "icon": _NULL_STR,
                "profile_id": _NULL_STR,
            },
            ["goal"],
            closed=True,
        ),
        _object(
            {
                "manager": _OBJ,
                "onboarding_state": _STR,
                "work_hash": _STR,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "onboarding.generate_soul_draft",
        "POST",
        "/api/v1/onboarding/generate_soul_draft",
        "Synthesize an incremental SOUL.md draft after a Bot's first real task.",
        "Synthesize an incremental SOUL.md draft after a Bot's first real task. Uses the registered memory_draft model use (RFC 0001) and never auto-overwrites SOUL.md. Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "task_summary": _STR,
                "conversation_excerpt": _STR,
                "force": _BOOL,
            },
            ["bot_id"],
            closed=True,
        ),
        _object(
            {
                "bot_id": _STR,
                "generated": _BOOL,
                "reason": _STR,
                "onboarding_state": _STR,
                "soul_draft": {"anyOf": [SOUL_DRAFT_VIEW, {"type": "null"}]},
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "onboarding.apply_soul_draft",
        "POST",
        "/api/v1/onboarding/apply_soul_draft",
        "Confirm and apply a reviewed SOUL.md onboarding draft to a Bot.",
        "Confirm and apply a reviewed SOUL.md onboarding draft to a Bot. Writes both bot_memories and managers.system_prompt. Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "draft_id": _NULL_STR,
                "content": _NULL_STR,
            },
            ["bot_id"],
            closed=True,
        ),
        _object(
            {
                "bot_id": _STR,
                "onboarding_state": _STR,
                "applied": _BOOL,
                "soul_version": _INT,
                "soul_sha256": _STR,
                "guardrail_events": _array(_OBJ),
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "onboarding.dismiss_soul_draft",
        "POST",
        "/api/v1/onboarding/dismiss_soul_draft",
        "Dismiss a pending SOUL.md onboarding draft without applying it.",
        "Dismiss a pending SOUL.md onboarding draft without applying it. Leaves SOUL.md unchanged. Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "draft_id": _NULL_STR,
            },
            ["bot_id"],
            closed=True,
        ),
        _object(
            {
                "bot_id": _STR,
                "onboarding_state": _STR,
                "dismissed": _BOOL,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "onboarding.dismiss_setup_card",
        "POST",
        "/api/v1/onboarding/dismiss_setup_card",
        "Dismiss an inline Connect / Setup card for a Bot.",
        "Dismiss an inline Connect / Setup card for a Bot. Persists card_id in onboarding state. Operator only.",
        _object(
            {
                "bot_id": _NON_EMPTY,
                "card_id": _NON_EMPTY,
            },
            ["bot_id", "card_id"],
            closed=True,
        ),
        _object(
            {
                "bot_id": _STR,
                "card_id": _STR,
                "dismissed_card_ids": _array(_STR),
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


def _checked(operation: Operation, arguments: Any, principal: Any) -> dict[str, Any]:
    if principal.kind != "operator":
        raise OpError(ErrorCode.FORBIDDEN, "only the operator can manage onboarding and inline visuals")
    return validate_arguments(operation.request, arguments)


async def run(server, operation: Operation, arguments: Any, principal: Any, headers: Any):
    args = _checked(operation, arguments, principal)
    op = operation.operation_id
    runtime_root = getattr(server, "_runtime_root", None)
    root_path = Path(runtime_root) if runtime_root else Path.home() / ".looper"

    try:
        if op == "onboarding.settings_get":
            return await chat_onboarding.get_feature_flags()

        if op == "onboarding.settings_update":
            return await chat_onboarding.update_feature_flags(
                inline_visuals_enabled=args.get("inline_visuals_enabled"),
                chat_onboarding_enabled=args.get("chat_onboarding_enabled"),
            )

        if op == "onboarding.state_get":
            flags = await chat_onboarding.get_feature_flags()
            bot_id = guardrails.validate_bot_id(args["bot_id"])
            if not flags["chat_onboarding_enabled"]:
                return {
                    "bot_id": bot_id,
                    "inline_visuals_enabled": flags["inline_visuals_enabled"],
                    "chat_onboarding_enabled": False,
                    "onboarding_state": "none",
                    "goal": "",
                    "soul_draft": None,
                    "setup_cards": [],
                }
            state = await chat_onboarding.get_bot_state(bot_id)
            setup_cards = await chat_onboarding.inspect_bot_setup_gaps(
                bot_id,
                missing_skills=args.get("missing_skills") or (),
            )
            return {
                "bot_id": bot_id,
                "inline_visuals_enabled": flags["inline_visuals_enabled"],
                "chat_onboarding_enabled": True,
                "onboarding_state": state["state"],
                "goal": state["goal"],
                "soul_draft": state["soul_draft"],
                "setup_cards": setup_cards,
            }

        if op == "onboarding.quick_create_bot":
            return await chat_onboarding.quick_create_bot(
                goal=args["goal"],
                name=args.get("name"),
                key=args.get("key"),
                icon=args.get("icon"),
                profile_id=args.get("profile_id"),
            )

        if op == "onboarding.generate_soul_draft":
            return await chat_onboarding.generate_soul_draft(
                args["bot_id"],
                runtime_root=root_path,
                task_summary=args.get("task_summary") or "",
                conversation_excerpt=args.get("conversation_excerpt") or "",
                force=bool(args.get("force", False)),
            )

        if op == "onboarding.apply_soul_draft":
            return await chat_onboarding.apply_soul_draft(
                args["bot_id"],
                content=args.get("content"),
                draft_id=args.get("draft_id"),
                runtime_root=root_path,
            )

        if op == "onboarding.dismiss_soul_draft":
            return await chat_onboarding.dismiss_soul_draft(
                args["bot_id"],
                draft_id=args.get("draft_id"),
            )

        if op == "onboarding.dismiss_setup_card":
            return await chat_onboarding.dismiss_setup_card(
                args["bot_id"],
                card_id=args["card_id"],
            )

        raise OpError(ErrorCode.NOT_FOUND, f"unknown onboarding operation: {op}")
    except guardrails.BotMemoryGuardrailError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    except guardrails.BotMemoryValidationError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    except KeyError as exc:
        raise OpError(ErrorCode.NOT_FOUND, str(exc)) from None
    except ValueError as exc:
        raise OpError(ErrorCode.INVALID, str(exc)) from None
    except RuntimeError as exc:
        raise OpError(ErrorCode.UNAVAILABLE, str(exc)) from None
