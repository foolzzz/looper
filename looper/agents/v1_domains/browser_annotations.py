"""Operator-only `/api/v1/browser/annotation_*` endpoints (M2 Track C, migration 2880)."""

from __future__ import annotations

import logging
from typing import Any

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..browser import annotations as browser_annotations
from ..ops import ErrorCode, OpError, optional_capabilities

logger = logging.getLogger(__name__)

ENABLED_BY = optional_capabilities.browser_annotations_v1_enabled

_SELECTION_MODE = {"type": "string", "enum": ["element", "region"]}
_SEVERITY = {"type": "string", "enum": ["bug", "ux", "copy", "question"]}
_STATUS = {"type": "string", "enum": ["open", "consumed", "dismissed"]}
_DELIVERY = {"type": "string", "enum": ["steer", "interrupt", "queue"]}
_DELIVERY_CHANNEL = {"type": "string", "enum": ["live_worker", "session_queue", "none"]}

_ANNOTATION = _object(
    {
        "annotation_id": _STR,
        "tab_id": _STR,
        "worktree_key": _STR,
        "session_key": _NULL_STR,
        "selection_mode": _SELECTION_MODE,
        "page_url": _STR,
        "page_title": _STR,
        "css_selector": _STR,
        "ax_role": _STR,
        "ax_name": _STR,
        "snapshot_ref": _NULL_STR,
        "element_text_excerpt": _STR,
        "viewport_rect": _OBJ,
        "crop_screenshot_path": _STR,
        "severity": _SEVERITY,
        "comment_text": _STR,
        "status": _STATUS,
        "created_by": _STR,
        "consumed_by_session": _NULL_STR,
        "consumed_by_dispatch": _NULL_STR,
        "consumed_at": _NULL_STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    [
        "annotation_id",
        "tab_id",
        "worktree_key",
        "session_key",
        "selection_mode",
        "page_url",
        "page_title",
        "css_selector",
        "ax_role",
        "ax_name",
        "snapshot_ref",
        "element_text_excerpt",
        "viewport_rect",
        "crop_screenshot_path",
        "severity",
        "comment_text",
        "status",
        "created_by",
        "consumed_by_session",
        "consumed_by_dispatch",
        "consumed_at",
        "created_at",
        "updated_at",
    ],
    closed=True,
)

_CREATE_REQ = _object(
    {
        "tab_id": {**_STR, "minLength": 1, "maxLength": 64},
        "worktree_key": {**_STR, "minLength": 1, "maxLength": 256},
        "session_key": _NULL_STR,
        "selection_mode": _SELECTION_MODE,
        "page_url": {**_STR, "minLength": 1, "maxLength": 4096},
        "page_title": {**_STR, "maxLength": 512},
        "css_selector": {**_STR, "maxLength": 1024},
        "ax_role": {**_STR, "maxLength": 128},
        "ax_name": {**_STR, "maxLength": 512},
        "snapshot_ref": _NULL_STR,
        "element_text_excerpt": {**_STR, "maxLength": 2000},
        "viewport_rect": _OBJ,
        "crop_screenshot_base64": _NULL_STR,
        "crop_screenshot_path": _NULL_STR,
        "severity": _SEVERITY,
        "comment_text": {**_STR, "minLength": 1, "maxLength": 2000},
    },
    ["tab_id", "worktree_key", "page_url", "comment_text"],
    closed=True,
)

_LIST_REQ = _object(
    {
        "tab_id": _NULL_STR,
        "worktree_key": _NULL_STR,
        "session_key": _NULL_STR,
        "status": {"type": ["string", "null"], "enum": ["open", "consumed", "dismissed", None]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
    [],
    closed=True,
)

_UPDATE_REQ = _object(
    {
        "annotation_id": {**_STR, "minLength": 1, "maxLength": 64},
        "comment_text": {"type": ["string", "null"], "minLength": 1, "maxLength": 2000},
        "severity": {"type": ["string", "null"], "enum": ["bug", "ux", "copy", "question", None]},
        "status": {"type": ["string", "null"], "enum": ["dismissed", None]},
    },
    ["annotation_id"],
    closed=True,
)

_INJECT_REQ = _object(
    {
        "annotation_ids": {**_array({**_STR, "minLength": 1, "maxLength": 64}), "maxItems": 100},
        "tab_id": _NULL_STR,
        "worktree_key": _NULL_STR,
        "session_key": _NULL_STR,
        "task_id": _NULL_STR,
        "dispatch_id": _NULL_STR,
        "delivery": _DELIVERY,
    },
    [],
    closed=True,
)

_INJECT_RES = _object(
    {
        "injected_count": _INT,
        "annotation_ids": _array(_STR),
        "delivery_channel": _DELIVERY_CHANNEL,
        "target_dispatch_id": _NULL_STR,
        "target_task_id": _NULL_STR,
        "target_session_key": _NULL_STR,
        "consumed_at": _NULL_STR,
        "message_preview": _STR,
    },
    [
        "injected_count",
        "annotation_ids",
        "delivery_channel",
        "target_dispatch_id",
        "target_task_id",
        "target_session_key",
        "consumed_at",
        "message_preview",
    ],
    closed=True,
)

RESULTS: dict[str, Any] = {}

OPERATIONS = (
    Operation(
        "browser.annotation_create",
        "POST",
        "/api/v1/browser/annotation_create",
        "Create a browser page element or region annotation.",
        "Create a browser page element or region annotation. Persists selector/AX/viewport metadata "
        "and optional 0o600 crop screenshot for later injection into an active Worktree worker.",
        _CREATE_REQ,
        _object({"annotation": _ANNOTATION}, ["annotation"], closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "browser.annotation_list",
        "POST",
        "/api/v1/browser/annotation_list",
        "List browser page annotations.",
        "List browser page annotations filtered by tab_id, worktree_key, session_key, and/or status.",
        _LIST_REQ,
        _object({"annotations": _array(_ANNOTATION)}, ["annotations"], closed=True),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "browser.annotation_update",
        "POST",
        "/api/v1/browser/annotation_update",
        "Update or dismiss a browser page annotation.",
        "Update an open browser page annotation's comment or severity, or mark it dismissed.",
        _UPDATE_REQ,
        _object({"annotation": _ANNOTATION}, ["annotation"], closed=True),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "browser.annotation_inject",
        "POST",
        "/api/v1/browser/annotation_inject",
        "Inject open browser page annotations into the active Worktree worker.",
        "Atomically consume one or more open browser page annotations and deliver them with untrusted "
        "page fencing to the active Worktree live worker (or bound session queue).",
        _INJECT_REQ,
        _INJECT_RES,
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
)


def _publish_annotation_updated(
    server: Any,
    payload: dict[str, Any],
    *,
    task_id: str | None = None,
) -> None:
    """Broadcast a ``browser.annotation_updated`` SSE topic event if a broadcaster is attached."""
    if server is None:
        return
    broadcaster = getattr(server, "_broadcaster", None) or getattr(server, "broadcaster", None)
    publish_topic = getattr(broadcaster, "publish_topic", None) if broadcaster is not None else None
    if not callable(publish_topic):
        return
    try:
        publish_topic(
            "browser.annotation_updated",
            payload,
            task_id=(str(task_id).strip() if task_id and str(task_id).strip() else "*"),
        )
    except Exception:
        logger.warning("failed to publish browser.annotation_updated event", exc_info=True)


async def run(server: Any, operation: Operation, arguments: dict[str, Any], principal: Any, headers: Any) -> dict[str, Any]:
    del principal, headers
    op_id = operation.operation_id
    runtime_root = getattr(server, "_runtime_root", None) if server is not None else None
    live_workers = (
        getattr(server, "_live_workers", None) or getattr(server, "live_workers", None)
        if server is not None
        else None
    )

    if op_id == "browser.annotation_create":
        ann = await browser_annotations.create_annotation(
            tab_id=str(arguments["tab_id"]),
            worktree_key=str(arguments["worktree_key"]),
            page_url=str(arguments["page_url"]),
            comment_text=str(arguments["comment_text"]),
            session_key=arguments.get("session_key"),
            selection_mode=str(arguments.get("selection_mode") or "element"),
            page_title=str(arguments.get("page_title") or ""),
            css_selector=str(arguments.get("css_selector") or ""),
            ax_role=str(arguments.get("ax_role") or ""),
            ax_name=str(arguments.get("ax_name") or ""),
            snapshot_ref=arguments.get("snapshot_ref"),
            element_text_excerpt=str(arguments.get("element_text_excerpt") or ""),
            viewport_rect=arguments.get("viewport_rect"),
            crop_screenshot_base64=arguments.get("crop_screenshot_base64"),
            crop_screenshot_path=arguments.get("crop_screenshot_path"),
            severity=str(arguments.get("severity") or "ux"),
            runtime_root=runtime_root,
        )
        _publish_annotation_updated(
            server,
            {
                "action": "created",
                "worktree_key": str(ann.get("worktree_key") or ""),
                "tab_id": str(ann.get("tab_id") or ""),
                "annotation_ids": [str(ann["annotation_id"])],
                "status": str(ann.get("status") or "open"),
                "delivery_channel": "none",
                "target_dispatch_id": None,
                "consumed_at": None,
            },
        )
        return {"annotation": ann}

    if op_id == "browser.annotation_list":
        rows = await browser_annotations.list_annotations(
            tab_id=arguments.get("tab_id"),
            worktree_key=arguments.get("worktree_key"),
            session_key=arguments.get("session_key"),
            status=arguments.get("status"),
            limit=int(arguments.get("limit") or 100),
        )
        return {"annotations": rows}

    if op_id == "browser.annotation_update":
        ann = await browser_annotations.update_annotation(
            str(arguments["annotation_id"]),
            comment_text=arguments.get("comment_text"),
            severity=arguments.get("severity"),
            status=arguments.get("status"),
        )
        _publish_annotation_updated(
            server,
            {
                "action": "updated",
                "worktree_key": str(ann.get("worktree_key") or ""),
                "tab_id": str(ann.get("tab_id") or ""),
                "annotation_ids": [str(ann["annotation_id"])],
                "status": str(ann.get("status") or "open"),
                "delivery_channel": "none",
                "target_dispatch_id": ann.get("consumed_by_dispatch"),
                "consumed_at": ann.get("consumed_at"),
            },
        )
        return {"annotation": ann}

    if op_id == "browser.annotation_inject":
        result = await browser_annotations.inject_annotations(
            annotation_ids=arguments.get("annotation_ids"),
            tab_id=arguments.get("tab_id"),
            worktree_key=arguments.get("worktree_key"),
            session_key=arguments.get("session_key"),
            task_id=arguments.get("task_id"),
            dispatch_id=arguments.get("dispatch_id"),
            delivery=str(arguments.get("delivery") or "steer"),
            live_workers=live_workers,
        )
        if int(result.get("injected_count") or 0) > 0:
            _publish_annotation_updated(
                server,
                {
                    "action": "injected",
                    "worktree_key": str(arguments.get("worktree_key") or ""),
                    "tab_id": str(arguments.get("tab_id") or ""),
                    "annotation_ids": list(result.get("annotation_ids") or ()),
                    "status": "consumed",
                    "delivery_channel": str(result.get("delivery_channel") or "none"),
                    "target_dispatch_id": result.get("target_dispatch_id"),
                    "consumed_at": result.get("consumed_at"),
                },
                task_id=result.get("target_task_id") or arguments.get("task_id"),
            )
        return result

    raise OpError(ErrorCode.INVALID, f"unknown browser annotation operation {op_id!r}")
