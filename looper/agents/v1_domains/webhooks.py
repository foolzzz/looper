"""Operator-only Event-Driven Webhook Gateway management (``/api/v1/webhooks/*``)."""

from __future__ import annotations

import json

from ...db import webhooks as db_webhooks
from .. import webhooks as webhook_engine
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, PublicOpError

_TARGET_KIND = {"type": "string", "enum": ["manager", "task"]}
_WHERE_OP = {"type": "string", "enum": sorted(webhook_engine.VALID_WHERE_OPS)}
_DELIVERY_STATUS = {"type": "string", "enum": sorted(db_webhooks.VALID_DELIVERY_STATUSES)}

WHERE_RULE = _object(
    {
        "path": _STR,
        "op": _WHERE_OP,
        "value": {},
    },
    ["path", "op"],
    closed=True,
)

WEBHOOK_VIEW = _object(
    {
        "webhook_id": _STR,
        "name": _STR,
        "enabled": _BOOL,
        "secret_hint": _STR,
        "signature_header": _STR,
        "where_rules": _array(WHERE_RULE),
        "pick_paths": _array(_STR),
        "subject_from": _array(_STR),
        "target_kind": _TARGET_KIND,
        "target_manager_id": _STR,
        "target_project_id": _NULL_STR,
        "prompt_template": _STR,
        "endpoint_path": _STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

WEBHOOK_DELIVERY = _object(
    {
        "delivery_id": _STR,
        "webhook_id": _STR,
        "external_event_id": _STR,
        "subject_key": _STR,
        "status": _DELIVERY_STATUS,
        "target_ref": _STR,
        "picked_payload": _OBJ,
        "error": _STR,
        "received_at": _NULL_STR,
    },
    closed=True,
)

SCHEMAS = {
    "WebhookWhereRule": WHERE_RULE,
    "WebhookDefinition": WEBHOOK_VIEW,
    "WebhookDelivery": WEBHOOK_DELIVERY,
}
RESULTS: dict[str, dict] = {}


def _op(action, summary, description, request, result, *, risk="write", credential_write=False):
    return Operation(
        "webhooks." + action,
        "POST",
        "/api/v1/webhooks/" + action,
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
        "list",
        "List configured inbound webhooks without exposing signing secrets.",
        "List configured inbound webhooks without exposing signing secrets. Operator only.",
        _object({}, [], closed=True),
        _object({"webhooks": _array(WEBHOOK_VIEW)}, closed=True),
        risk="read",
        credential_write=False,
    ),
    _op(
        "create",
        "Create an inbound webhook and return its generated signing secret once.",
        "Create an inbound webhook and return its generated signing secret once. Operator only.",
        _object(
            {
                "webhook_id": _STR,
                "name": _STR,
                "enabled": _BOOL,
                "signature_header": _STR,
                "where_rules": _array(WHERE_RULE),
                "pick_paths": _array(_STR),
                "subject_from": _array(_STR),
                "target_kind": _TARGET_KIND,
                "target_manager_id": _STR,
                "target_project_id": _NULL_STR,
                "prompt_template": _STR,
            },
            ["name", "target_kind"],
            closed=True,
        ),
        _object({"webhook": WEBHOOK_VIEW, "signing_secret": _STR}, closed=True),
        risk="write",
        credential_write=True,
    ),
    _op(
        "update",
        "Update an inbound webhook's rules, routing target, or enabled state.",
        "Update an inbound webhook's rules, routing target, or enabled state. Operator only.",
        _object(
            {
                "webhook_id": _STR,
                "name": _STR,
                "enabled": _BOOL,
                "signature_header": _STR,
                "where_rules": _array(WHERE_RULE),
                "pick_paths": _array(_STR),
                "subject_from": _array(_STR),
                "target_kind": _TARGET_KIND,
                "target_manager_id": _STR,
                "target_project_id": _NULL_STR,
                "prompt_template": _STR,
            },
            ["webhook_id"],
            closed=True,
        ),
        _object({"webhook": WEBHOOK_VIEW}, closed=True),
        risk="write",
        credential_write=False,
    ),
    _op(
        "delete",
        "Delete an inbound webhook, its delivery history, and its local secret file.",
        "Delete an inbound webhook, its delivery history, and its local secret file. Operator only.",
        _object({"webhook_id": _STR}, ["webhook_id"], closed=True),
        _object({"deleted": _STR}, closed=True),
        risk="high",
        credential_write=True,
    ),
    _op(
        "rotate_secret",
        "Rotate an inbound webhook's HMAC signing secret and return the new value once.",
        "Rotate an inbound webhook's HMAC signing secret and return the new value once. Operator only.",
        _object({"webhook_id": _STR}, ["webhook_id"], closed=True),
        _object({"webhook": WEBHOOK_VIEW, "signing_secret": _STR}, closed=True),
        risk="write",
        credential_write=True,
    ),
    _op(
        "deliveries_list",
        "List recent webhook deliveries with filter, fold, and dispatch outcomes.",
        "List recent webhook deliveries with filter, fold, and dispatch outcomes. Operator only.",
        _object(
            {
                "webhook_id": _STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"deliveries": _array(WEBHOOK_DELIVERY)}, closed=True),
        risk="read",
        credential_write=False,
    ),
    _op(
        "test_fire",
        "Send a synthetic test payload through a webhook's filter and folding pipeline.",
        "Send a synthetic test payload through a webhook's filter and folding pipeline. Operator only.",
        _object(
            {
                "webhook_id": _STR,
                "payload": _OBJ,
                "external_event_id": _STR,
            },
            ["webhook_id"],
            closed=True,
        ),
        _object(
            {
                "http_status": _INT,
                "status": _DELIVERY_STATUS,
                "delivery_id": _STR,
                "subject_key": _STR,
                "target_ref": _STR,
                "error": _STR,
            },
            ["http_status", "status", "delivery_id", "subject_key", "target_ref"],
            closed=True,
        ),
        risk="write",
        credential_write=False,
    ),
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id == "webhooks.delete":
        return f"Delete webhook {arguments.get('webhook_id', '')!r}, its delivery records, and its local secret file?"
    return None


def _raise_webhook_error(exc: webhook_engine.WebhookError) -> None:
    code_map = {
        "not_found": ErrorCode.NOT_FOUND,
        "conflict": ErrorCode.CONFLICT,
    }
    raise PublicOpError(code_map.get(exc.code, ErrorCode.INVALID), str(exc)) from None


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.rsplit(".", 1)[1]
    runtime_root = getattr(server, "_runtime_root", None)
    try:
        if action == "list":
            rows = await db_webhooks.list_webhooks()
            return {"webhooks": [webhook_engine.serialize_webhook(row) for row in rows]}

        if action == "create":
            view, secret = await webhook_engine.create_webhook(
                webhook_id=arguments.get("webhook_id"),
                name=arguments["name"],
                enabled=arguments.get("enabled", True),
                signature_header=arguments.get("signature_header", "X-Hub-Signature-256"),
                where_rules=arguments.get("where_rules", ()),
                pick_paths=arguments.get("pick_paths", ()),
                subject_from=arguments.get("subject_from", ()),
                target_kind=arguments["target_kind"],
                target_manager_id=arguments.get("target_manager_id", "manager"),
                target_project_id=arguments.get("target_project_id"),
                prompt_template=arguments.get("prompt_template", ""),
                runtime_root=runtime_root,
            )
            return {"webhook": view, "signing_secret": secret}

        if action == "update":
            kwargs: dict = {}
            for field in (
                "name",
                "enabled",
                "signature_header",
                "where_rules",
                "pick_paths",
                "subject_from",
                "target_kind",
                "target_manager_id",
                "prompt_template",
            ):
                if field in arguments:
                    kwargs[field] = arguments[field]
            if "target_project_id" in arguments:
                kwargs["target_project_id"] = arguments["target_project_id"]
            view = await webhook_engine.update_webhook(arguments["webhook_id"], **kwargs)
            return {"webhook": view}

        if action == "delete":
            deleted = await webhook_engine.delete_webhook(arguments["webhook_id"], runtime_root=runtime_root)
            return {"deleted": deleted["webhook_id"]}

        if action == "rotate_secret":
            view, secret = await webhook_engine.rotate_webhook_secret(
                arguments["webhook_id"], runtime_root=runtime_root
            )
            return {"webhook": view, "signing_secret": secret}

        if action == "deliveries_list":
            webhook_id = arguments.get("webhook_id")
            if webhook_id is not None:
                webhook_engine.validate_webhook_id(webhook_id)
            rows = await db_webhooks.list_deliveries(
                webhook_id=webhook_id,
                limit=int(arguments.get("limit", 50)),
            )
            return {"deliveries": [webhook_engine.serialize_delivery(row) for row in rows]}

        # test_fire
        wid = webhook_engine.validate_webhook_id(arguments["webhook_id"])
        payload = arguments.get("payload")
        if payload is None:
            payload = {"event": "test", "action": "ping", "source": "looper_test_fire"}
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers: dict[str, str] = {}
        ext_id = arguments.get("external_event_id")
        if isinstance(ext_id, str) and ext_id.strip():
            req_headers["x-webhook-id"] = ext_id.strip()
        http_status, outcome = await webhook_engine.process_inbound_webhook(
            server, wid, raw_body, req_headers, skip_signature=True
        )
        if http_status == 404:
            raise PublicOpError(ErrorCode.NOT_FOUND, "webhook not found")
        if http_status == 403:
            raise PublicOpError(ErrorCode.CONFLICT, "webhook is disabled")
        if "delivery_id" not in outcome:
            raise PublicOpError(ErrorCode.INVALID, str(outcome.get("error") or "test fire rejected"))
        result = {
            "http_status": http_status,
            "status": outcome["status"],
            "delivery_id": outcome["delivery_id"],
            "subject_key": outcome.get("subject_key", ""),
            "target_ref": outcome.get("target_ref", ""),
        }
        if outcome.get("error"):
            result["error"] = str(outcome["error"])
        return result
    except PublicOpError:
        raise
    except webhook_engine.WebhookError as exc:
        _raise_webhook_error(exc)
    except ValueError:
        raise PublicOpError(ErrorCode.INVALID, "invalid webhook request") from None
