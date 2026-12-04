"""Requests an API client made that only the operator confirms: the operator lists, confirms and declines them; the
client reads the outcome of its own. A client can never list, confirm or decline: those are operator only."""

import json

from ...db import client_requests as db_requests
from ...db.connection import get_pool
from .. import api_v1, client_requests
from ..api_v1 import Operation, _array, _object, _STR
from ..ops import ErrorCode, OpError
from ..ops.service import _plain

_TIME = {"type": ["string", "null"]}
_VIEW = _object({
    "request_id": _STR, "client": _object({"id": _STR, "name": _STR}, closed=True), "operation": _STR, "state": _STR,
    "created_at": _STR, "expires_at": _STR, "decided_at": _TIME, "decided_by": _TIME, "reason": _TIME,
    "shown": _array(_STR), "arguments": {"type": "object"}}, closed=True)
_STATUS = _object({"request_id": _STR, "state": _STR, "reason": _TIME, "created_at": _STR, "expires_at": _STR,
                   "decided_at": _TIME, "result": {}}, ["request_id", "state"], closed=True)
_REQUEST_ID = {"type": "string", "pattern": "^cr-[0-9a-f]{24}$"}

RESULTS = {}
OPERATIONS = (
    Operation("client_requests.list", "POST", "/api/v1/client_requests/list",
              "List the requests API clients made for the operator.",
              "List the requests API clients made for the operator. Newest first, as the operator reads them; "
              "operator only.",
              _object({"state": {"type": "string", "enum": list(db_requests.STATES)}, "request_id": _REQUEST_ID,
                       "limit": {"type": "integer", "minimum": 1, "maximum": 200}}, [], closed=True),
              _object({"requests": _array(_VIEW)}, closed=True), risk="read", operator_only=True),
    Operation("client_requests.confirm", "POST", "/api/v1/client_requests/confirm",
              "Confirm a client's request and apply it as that client.",
              "Confirm a client's request and apply it as that client. It applies once, operator only, and shows "
              "what the client asked for before it applies anything.",
              _object({"request_id": _REQUEST_ID}, closed=True),
              _object({"request_id": _STR, "state": _STR, "result": {}}, closed=True),
              risk="high", confirms=True, operator_only=True),
    Operation("client_requests.decline", "POST", "/api/v1/client_requests/decline",
              "Decline a client's request without applying it.",
              "Decline a client's request without applying it. Operator only; a decided request cannot be declined.",
              _object({"request_id": _REQUEST_ID, "reason": {"type": "string", "maxLength": 200}},
                      ["request_id"], closed=True),
              _object({"request_id": _STR, "state": _STR}, closed=True), risk="write", operator_only=True),
    Operation("client_requests.status", "POST", "/api/v1/client_requests/status",
              "Read the outcome of a request this client made.",
              "Read the outcome of a request this client made. It gives its state, why it ended and, once applied, "
              "the result; a client reads only its own requests, any other id is not_found.",
              _object({"request_id": _REQUEST_ID}, closed=True), _STATUS, risk="read"),
)


def _iso(value):
    return value.isoformat() if value is not None else None


def _first(row):
    """The fields the operation's rule is about: shown first, with a larger share of the quote budget."""
    from ..ops import TOOL_CLIENT_CONFIRM

    operation = next((op for op in api_v1.operations() if op.operation_id == row["operation_id"]), None)
    rule = operation.client_confirm if operation is not None and operation.client_confirm is not None \
        else TOOL_CLIENT_CONFIRM.get(row["operation_id"])
    return rule.fields if rule is not None else ()


def _view(row, summary=None):
    return _plain({
        "request_id": row["id"], "client": {"id": row["client_id"], "name": row["client_name"]},
        "operation": row["operation_id"], "state": row["state"], "created_at": _iso(row["created_at"]),
        "expires_at": _iso(row["expires_at"]), "decided_at": _iso(row["decided_at"]),
        "decided_by": row["decided_by"], "reason": row["reason"],
        "shown": client_requests.render(row, summary=summary, first=_first(row)), "arguments": row["arguments"]})


async def _row(request_id):
    await db_requests.settle()
    row = await db_requests.get(request_id)
    if row is None:
        raise OpError(ErrorCode.NOT_FOUND, f"no request {request_id}")
    return row


async def impact(server, operation, arguments, principal, headers):
    """What the operator reads before the confirmation applies anything: the request as ``render`` shows it."""
    if operation.operation_id != "client_requests.confirm":
        return None
    row = await _row(arguments["request_id"])
    if row["state"] != db_requests.PENDING:
        raise OpError(ErrorCode.CONFLICT, f"request {row['id']} is already {row['state']}")
    return "\n".join(client_requests.render(row, first=_first(row)))


async def run(server, operation, arguments, principal, headers):
    name = operation.operation_id
    if name == "client_requests.list":
        await server._client_ops.started()  # a request an earlier process left claimed reads as interrupted
        if arguments.get("request_id"):
            await db_requests.settle()
            row = await db_requests.get(arguments["request_id"])
            rows = [row] if row is not None and arguments.get("state") in (None, row["state"]) else []
        else:
            rows = await db_requests.listing(state=arguments.get("state"), limit=arguments.get("limit") or 50)
        return {"requests": [_view(row) for row in rows]}
    if name == "client_requests.confirm":
        return await server._client_ops.apply_request(arguments["request_id"], server._resolve_request_tool)
    if name == "client_requests.decline":
        request_id = arguments["request_id"]
        if not await db_requests.decline(request_id, arguments.get("reason")):
            await _row(request_id)
            raise OpError(ErrorCode.CONFLICT, f"request {request_id} is not pending")
        return {"request_id": request_id, "state": db_requests.DECLINED}
    row = await _row(arguments["request_id"])
    if principal.kind == "client" and row["client_id"] != principal.client_id:
        raise OpError(ErrorCode.NOT_FOUND, f"no request {arguments['request_id']}")  # another client's: as if none
    status = {"request_id": row["id"], "state": row["state"], "reason": row["reason"],
              "created_at": _iso(row["created_at"]), "expires_at": _iso(row["expires_at"]),
              "decided_at": _iso(row["decided_at"])}
    if row["state"] == db_requests.APPLIED and row["action_id"] is not None:
        recorded = await get_pool().fetchval("SELECT result FROM manager_actions WHERE id = $1", row["action_id"])
        status["result"] = recorded if not isinstance(recorded, str) else json.loads(recorded)
    return _plain(status)
