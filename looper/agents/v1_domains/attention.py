"""``attention.summary``: what needs the operator now (``agents.attention``), for the dashboard's Needs you page.

The summary is read-only and the operator's alone: it lists intents and the Manager's confirmations, which an API
client does not see. The operator can change its default-on switch through ``attention.settings_update``.
"""

from .. import attention, attention_acks
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _STR, _NULL_STR, _INT, _OBJ, _BOOL
from ..ops import ErrorCode, OpError, attention_ack
from ..ops.service import _plain

_ITEM = _object({"key": _STR, "title": _STR, "context": _STR, "since": _NULL_STR, "href": _NULL_STR,
                 "ref": _NULL_STR, "facts": _OBJ}, closed=True)
_ACKED_ITEM = _object({**_ITEM["properties"], "acknowledged_at": _STR, "via": _STR}, closed=True)
_SECTION = _object({"kind": {"type": "string", "enum": list(attention.KINDS)},
                    "state": {"type": "string", "enum": ["ok", "error", "unknown"]}, "count": _INT,
                    "items": _array(_ITEM), "error": _NULL_STR, "acknowledged_count": _INT,
                    "acknowledged": _array(_ACKED_ITEM)}, closed=True)
_FILTER = _object({"kinds": {"type": "array", "items": {"type": "string", "enum": list(attention_acks.ACKABLE)},
                             "minItems": 1, "uniqueItems": True},
                   "older_than_days": {"type": "integer", "minimum": 1}}, required=["kinds"], closed=True)
_KEYS = {"type": "array", "items": _STR, "minItems": 1, "maxItems": attention_acks.KEYS_MAX, "uniqueItems": True}
_EXPECT = {"type": "integer", "minimum": 0}
_LISTED = _array(_object({"key": _STR, "kind": _STR, "title": _STR}, closed=True))
ACK_RESULT = _object({"batch_id": _NULL_STR, "count": _INT, "acknowledged": _LISTED,
                      "not_ackable": _array(_object({"key": _STR, "kind": _STR, "use": _STR}, closed=True)),
                      "not_found": _array(_STR)}, closed=True)
UNDO_RESULT = _object({"count": _INT, "undone": _LISTED}, closed=True)
REJECT_RESULT = _object({"count": _INT, "rejected": _array(_object({"key": _STR, "title": _STR}, closed=True)),
                         "skipped": _array(_object({"key": _STR, "state": _STR}, closed=True))}, closed=True)
SUMMARY = _object({"read_at": _STR, "total": _INT, "sections": _array(_SECTION)}, closed=True)

RESULTS = {}
_SETTINGS_VIEW = _object({"enabled": _BOOL, "source": {"type": "string", "enum": ["default", "stored"]}},
                         closed=True)
OPERATIONS = (
    Operation("attention.settings_get", "POST", "/api/v1/attention/settings_get",
              "Read whether the needs-you summary is enabled.",
              "Read whether the needs-you summary is enabled. The source is stored when the attention.enabled "
              "row exists. Otherwise the source is default and the summary is on. Explicit off reads no summary sources.",
              _object({}, closed=True), _SETTINGS_VIEW, operator_only=True,
              level=ActionLevel.INSIDE),  # reads only Looper's own feature setting
    Operation("attention.settings_update", "POST", "/api/v1/attention/settings_update",
              "Turn the needs-you summary on or off.",
              "Turn the needs-you summary on or off. Null restores the default, on. On, the dashboard's Needs you "
              "page and the operator's /todo read the summary assembled by code, without a model call.",
              _object({"enabled": {"type": ["boolean", "null"]}}, closed=True),
              _SETTINGS_VIEW, risk="high", confirms=True, operator_only=True,
              level=ActionLevel.INSIDE),  # stores only Looper's own feature switch
    Operation("attention.manager_ack_get", "POST", "/api/v1/attention/manager_ack_get",
              "Read whether the Manager may acknowledge needs-you items.",
              "Read whether the Manager may acknowledge needs-you items. It may for the operator's own turns only. "
              "Disabled by default; it takes effect only while attention.enabled is on.",
              _object({}, closed=True), _object({"enabled": _BOOL, "in_effect": _BOOL}, closed=True),
              operator_only=True, level=ActionLevel.INSIDE),  # reads only Looper's own feature setting
    Operation("attention.manager_ack_update", "POST", "/api/v1/attention/manager_ack_update",
              "Let the Manager acknowledge needs-you items, or not.",
              "Let the Manager acknowledge needs-you items, or not. When on, the default Manager acknowledges or "
              "rejects items when the operator asks in their own chat. Null restores the default, off. Off, the Manager has no such tool and its prompt is unchanged. "
              "In a turn that holds outside content it asks the operator to confirm a list Looper generates.",
              _object({"enabled": {"type": ["boolean", "null"]}}, closed=True),
              _object({"enabled": _BOOL, "in_effect": _BOOL}, closed=True), risk="high", confirms=True,
              operator_only=True, level=ActionLevel.INSIDE),  # stores only Looper's own feature switch
    Operation("attention.summary", "POST", "/api/v1/attention/summary",
              "Read what needs the operator now.",
              "Read what needs the operator now. The sections: user gates waiting for an answer, a Manager's "
              "operations waiting for confirmation, failing schedules, failing runtime logins, pending intents, the "
              "ledger's items that wait for the user, terminal reminder failures, and messages that may not have arrived. Each section is ok, error (its source "
              "could not be read) or unknown, with its count and up to 20 items; a feature that is off leaves its "
              "section out. Read-only: nothing is stored and no model runs. Answers conflict while "
              "attention.enabled is off.",
              _object({}, closed=True), SUMMARY, risk="read", operator_only=True),
    Operation("attention.ack", "POST", "/api/v1/attention/ack",
              "Acknowledge items on the needs-you list (知道了).",
              "Acknowledge items on the needs-you list (知道了). Give keys (up to 20 item keys from the summary) or a "
              "filter {kinds, older_than_days} with expect_count, the number of items the operator saw: a different "
              "count now answers conflict and writes nothing. Acknowledged items leave the pending list, the badge, "
              "/todo, the morning brief and a schedule's chat notices, and show again by the rule of their kind (a "
              "new kind of alert, a changed reason, an urgent priority, a day later when still failing). It changes "
              "nothing in the item's source. Gates, confirmations, spend holds, failure holds and task Manager "
              "reports answer not_ackable with the operation that answers them. Operator only. Answers conflict "
              "while attention.enabled is off.",
              _object({"keys": _KEYS, "filter": _FILTER, "expect_count": _EXPECT}, required=[], closed=True),
              ACK_RESULT, risk="write", operator_only=True,
              level=ActionLevel.INSIDE),  # a row in Looper's own reminder table; no source changes
    Operation("attention.undo", "POST", "/api/v1/attention/undo",
              "Show acknowledged needs-you items again.",
              "Show acknowledged needs-you items again. Give keys (up to 20) or the batch_id an acknowledgement "
              "answered. The row is kept, marked undone, for 30 days. Operator only. Answers not_found when nothing "
              "active matches.",
              _object({"keys": _KEYS, "batch_id": _STR}, required=[], closed=True), UNDO_RESULT, risk="write",
              operator_only=True, level=ActionLevel.INSIDE),  # clears a mark in Looper's own reminder table
    Operation("attention.intents_reject", "POST", "/api/v1/attention/intents_reject",
              "Reject the pending intents a needs-you filter selects.",
              "Reject the pending intents a needs-you filter selects. The filter is {kinds: [intents], "
              "older_than_days} and expect_count is the number the operator saw: a different count answers conflict "
              "and rejects nothing. Each intent is rejected through intents.reject, so the 30-day rule that merges the "
              "same request into a rejected one applies; acknowledged intents are left alone. Operator only.",
              _object({"filter": _FILTER, "expect_count": _EXPECT, "reason": {"type": "string", "maxLength": 200}},
                      required=["filter", "expect_count"], closed=True),
              REJECT_RESULT, risk="write", operator_only=True,
              level=ActionLevel.INSIDE),  # the intents' own state in Looper's database
)


async def impact(server, operation, arguments, principal, headers):
    if operation.operation_id == "attention.manager_ack_update":
        value = arguments["enabled"]
        return (f"Set {attention_ack.SETTING_KEY} to {str(value is True).lower()}"
                f"{' (built-in default)' if value is None else ''}? "
                "On, the Manager can acknowledge or reject needs-you items when you ask in your own chat; in a turn "
                "that read outside content it asks you to confirm the list first.")
    if operation.operation_id != "attention.settings_update":
        return None
    value = arguments["enabled"]
    enabled = attention.DEFAULT_ENABLED if value is None else value is True
    return (f"Set attention.enabled to {str(enabled).lower()}"
            f"{' (built-in default)' if value is None else ''}? "
            "This controls the Needs you page, attention.summary and the operator's code-only /todo reply.")


async def run(server, operation, arguments, principal, headers):
    if operation.operation_id == "attention.settings_get":
        return await attention.view()
    if operation.operation_id == "attention.settings_update":
        return await attention.update(arguments["enabled"])
    if operation.operation_id == "attention.manager_ack_get":
        return await attention_ack.view()
    if operation.operation_id == "attention.manager_ack_update":
        return await attention_ack.update(arguments["enabled"])
    if not await attention.enabled():
        raise OpError(ErrorCode.CONFLICT, "the needs-you summary is not enabled (system setting attention.enabled)")
    managers = getattr(server, "_managers", None)
    if operation.operation_id == "attention.ack":
        return _plain(await attention_acks.acknowledge(
            keys=arguments.get("keys"), filter=arguments.get("filter"), expect_count=arguments.get("expect_count"),
            via="web", operator="operator", managers=managers))
    if operation.operation_id == "attention.undo":
        return _plain(await attention_acks.undo(keys=arguments.get("keys"), batch_id=arguments.get("batch_id")))
    if operation.operation_id == "attention.intents_reject":
        return _plain(await attention_acks.reject_intents(
            filter=arguments["filter"], expect_count=arguments["expect_count"], reason=arguments.get("reason"),
            managers=managers))
    return _plain(await attention.collect(managers=managers))
