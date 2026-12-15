"""Operator-only Multi-Model Brainstorm Room v1 API.

Exposes:
- ``/api/v1/brainstorm/list`` (``brainstorm.list``)
- ``/api/v1/brainstorm/get`` (``brainstorm.get``)
- ``/api/v1/brainstorm/create`` (``brainstorm.create``)
- ``/api/v1/brainstorm/run_round1`` (``brainstorm.run_round1``)
- ``/api/v1/brainstorm/run_critique`` (``brainstorm.run_critique``)
- ``/api/v1/brainstorm/ask`` (``brainstorm.ask``)
- ``/api/v1/brainstorm/synthesize`` (``brainstorm.synthesize``)
- ``/api/v1/brainstorm/export_erd`` (``brainstorm.export_erd``)
- ``/api/v1/brainstorm/convert_task`` (``brainstorm.convert_task``)
"""

from __future__ import annotations

from .. import brainstorm
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops.config import answered

_NUM = {"type": "number"}
_NULL_INT = {"type": ["integer", "null"]}
_NON_EMPTY = {**_STR, "minLength": 1}
_ROOM_STATUS = {**_STR, "enum": ["draft", "round1_ready", "critiqued", "discussing", "completed"]}
_AUTHOR_KIND = {**_STR, "enum": ["seat", "moderator", "operator"]}
_MSG_STATUS = {**_STR, "enum": ["completed", "failed"]}

SEAT_INPUT = _object(
    {
        "seat_id": {**_STR, "maxLength": brainstorm.MAX_SEAT_ID_CHARS},
        "label": {**_STR, "maxLength": brainstorm.MAX_SEAT_LABEL_CHARS},
        "profile_id": _NON_EMPTY,
        "lens": {**_STR, "maxLength": brainstorm.MAX_LENS_CHARS},
    },
    ["profile_id"],
    closed=True,
)

SEAT_VIEW = _object(
    {
        "seat_id": _STR,
        "label": _STR,
        "profile_id": _STR,
        "lens": _STR,
    },
    closed=True,
)

ROOM_VIEW = _object(
    {
        "room_id": _STR,
        "title": _STR,
        "topic": _STR,
        "project_id": _NULL_STR,
        "status": _ROOM_STATUS,
        "seats": _array(SEAT_VIEW),
        "moderator_profile_id": _NULL_STR,
        "max_hops": _INT,
        "budget_cap_usd": _NUM,
        "spent_usd": _NUM,
        "consensus_markdown": _STR,
        "converted_task_id": _NULL_STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
    },
    closed=True,
)

MESSAGE_VIEW = _object(
    {
        "message_id": _STR,
        "room_id": _STR,
        "round_no": _INT,
        "author_kind": _AUTHOR_KIND,
        "seat_id": _NULL_STR,
        "profile_id": _NULL_STR,
        "hop": _INT,
        "blind": _BOOL,
        "content": _STR,
        "cost_usd": _NUM,
        "record_id": _NULL_INT,
        "status": _MSG_STATUS,
        "created_at": _NULL_STR,
    },
    closed=True,
)

ROOM_DETAIL_VIEW = _object(
    {
        "room": ROOM_VIEW,
        "messages": _array(MESSAGE_VIEW),
        "current_hop": _INT,
        "remaining_budget_usd": _NUM,
    },
    closed=True,
)

ROUND_RESULT_VIEW = _object(
    {
        "room": ROOM_VIEW,
        "messages": _array(MESSAGE_VIEW),
        "new_messages": _array(MESSAGE_VIEW),
        "current_hop": _INT,
        "remaining_budget_usd": _NUM,
    },
    closed=True,
)

ASK_RESULT_VIEW = _object(
    {
        "room": ROOM_VIEW,
        "messages": _array(MESSAGE_VIEW),
        "new_messages": _array(MESSAGE_VIEW),
        "targeted_seat_ids": _array(_STR),
        "hop": _INT,
        "current_hop": _INT,
        "remaining_budget_usd": _NUM,
    },
    closed=True,
)

SYNTHESIZE_RESULT_VIEW = _object(
    {
        "room": ROOM_VIEW,
        "message": MESSAGE_VIEW,
        "consensus_markdown": _STR,
        "messages": _array(MESSAGE_VIEW),
        "current_hop": _INT,
        "remaining_budget_usd": _NUM,
    },
    closed=True,
)

EXPORT_ERD_RESULT_VIEW = _object(
    {
        "room_id": _STR,
        "filename": _STR,
        "markdown": _STR,
        "saved_path": _NULL_STR,
    },
    closed=True,
)

CONVERT_TASK_RESULT_VIEW = _object(
    {
        "room": ROOM_VIEW,
        "task_id": _STR,
        "status": _STR,
        "project_id": _STR,
        "title": _STR,
        "created_at": _STR,
    },
    closed=True,
)

SCHEMAS = {
    "BrainstormSeat": SEAT_VIEW,
    "BrainstormRoom": ROOM_VIEW,
    "BrainstormMessage": MESSAGE_VIEW,
    "BrainstormRoomDetail": ROOM_DETAIL_VIEW,
    "BrainstormRoundResult": ROUND_RESULT_VIEW,
    "BrainstormAskResult": ASK_RESULT_VIEW,
    "BrainstormSynthesizeResult": SYNTHESIZE_RESULT_VIEW,
    "BrainstormExportErdResult": EXPORT_ERD_RESULT_VIEW,
    "BrainstormConvertTaskResult": CONVERT_TASK_RESULT_VIEW,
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
    risk: str = "write",
    level: ActionLevel = ActionLevel.INSIDE,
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
        level=level,
    )


OPERATIONS = (
    _op(
        "brainstorm.list",
        "/api/v1/brainstorm/list",
        "List persisted multi-model brainstorm rooms.",
        "Optionally filtered by project_id or status, ordered by most recently updated. Operator only.",
        _object(
            {
                "project_id": _NULL_STR,
                "status": {"type": ["string", "null"], "enum": ["draft", "round1_ready", "critiqued", "discussing", "completed", None]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object({"rooms": _array(ROOM_VIEW)}, closed=True),
        risk="read",
    ),
    _op(
        "brainstorm.get",
        "/api/v1/brainstorm/get",
        "Get a brainstorm room and all recorded messages.",
        "Returns the room metadata, ordered round messages, current follow-up hop, and remaining USD budget. Operator only.",
        _object({"room_id": _NON_EMPTY}, ["room_id"], closed=True),
        ROOM_DETAIL_VIEW,
        risk="read",
    ),
    _op(
        "brainstorm.create",
        "/api/v1/brainstorm/create",
        "Create a new multi-model brainstorm room.",
        "Validates 2 to 4 configured Agent Profile seats, optional moderator profile, max_hops (1-2), and budget_cap_usd. Operator only.",
        _object(
            {
                "title": {**_NON_EMPTY, "maxLength": brainstorm.MAX_TITLE_CHARS},
                "topic": {**_NON_EMPTY, "maxLength": brainstorm.MAX_TOPIC_CHARS},
                "project_id": _NULL_STR,
                "seats": {
                    **_array(SEAT_INPUT),
                    "minItems": brainstorm.MIN_SEATS,
                    "maxItems": brainstorm.MAX_SEATS,
                },
                "moderator_profile_id": _NULL_STR,
                "max_hops": {"type": "integer", "minimum": brainstorm.MIN_HOPS, "maximum": brainstorm.MAX_HOPS},
                "budget_cap_usd": {
                    "type": "number",
                    "minimum": brainstorm.MIN_BUDGET_USD,
                    "maximum": brainstorm.MAX_BUDGET_USD,
                },
            },
            ["title", "topic", "seats"],
            closed=True,
        ),
        ROOM_DETAIL_VIEW,
    ),
    _op(
        "brainstorm.run_round1",
        "/api/v1/brainstorm/run_round1",
        "Run blind parallel Round 1 proposals across all seats.",
        "Each seat sees only the topic and its own optional lens, never sibling proposals, while enforcing the room budget cap. Operator only.",
        _object({"room_id": _NON_EMPTY}, ["room_id"], closed=True),
        ROUND_RESULT_VIEW,
    ),
    _op(
        "brainstorm.run_critique",
        "/api/v1/brainstorm/run_critique",
        "Run parallel Round 2 cross-critique across all seats.",
        "Each seat reviews all completed Round 1 proposals and identifies blind spots and trade-offs within budget. Operator only.",
        _object({"room_id": _NON_EMPTY}, ["room_id"], closed=True),
        ROUND_RESULT_VIEW,
    ),
    _op(
        "brainstorm.ask",
        "/api/v1/brainstorm/ask",
        "Ask targeted @seat or @all follow-up questions in a brainstorm room.",
        "Parses @seat / @all mentions or explicit target_seat_ids and enforces max_hops and budget limits. Operator only.",
        _object(
            {
                "room_id": _NON_EMPTY,
                "question": {**_NON_EMPTY, "maxLength": brainstorm.MAX_QUESTION_CHARS},
                "target_seat_ids": _array(_NON_EMPTY),
            },
            ["room_id", "question"],
            closed=True,
        ),
        ASK_RESULT_VIEW,
    ),
    _op(
        "brainstorm.synthesize",
        "/api/v1/brainstorm/synthesize",
        "Synthesize consensus and disagreements with the Moderator profile.",
        "Runs the configured moderator (or default manager) Agent Profile to produce structured consensus Markdown. Operator only.",
        _object(
            {
                "room_id": _NON_EMPTY,
                "moderator_profile_id": _NULL_STR,
            },
            ["room_id"],
            closed=True,
        ),
        SYNTHESIZE_RESULT_VIEW,
    ),
    _op(
        "brainstorm.export_erd",
        "/api/v1/brainstorm/export_erd",
        "Export a brainstorm room as a structured ERD Markdown file.",
        "Atomically writes confined <work_dir>/docs/<safe_slug>.md when bound to a project with a work_dir, rejecting traversal and symlink escapes. Operator only.",
        _object(
            {
                "room_id": _NON_EMPTY,
                "filename": _NULL_STR,
            },
            ["room_id"],
            closed=True,
        ),
        EXPORT_ERD_RESULT_VIEW,
        level=ActionLevel.MACHINE,  # atomically writes confined ERD markdown into local project docs/
    ),
    _op(
        "brainstorm.convert_task",
        "/api/v1/brainstorm/convert_task",
        "Convert a brainstorm room consensus into a governed Looper task.",
        "Creates a governed draft or ready Looper task from consensus_markdown (or round summary) and saves converted_task_id. Operator only.",
        _object(
            {
                "room_id": _NON_EMPTY,
                "project_id": _NULL_STR,
                "title": _NULL_STR,
                "start": _BOOL,
            },
            ["room_id"],
            closed=True,
        ),
        CONVERT_TASK_RESULT_VIEW,
    ),
)


async def run(server, operation, arguments, principal, headers):
    name = operation.operation_id
    runtime_root = getattr(server, "_runtime_root", None) if server is not None else None
    claude_bin = getattr(server, "_claude_bin", "claude") if server is not None else "claude"

    if name == "brainstorm.list":
        return await answered(brainstorm.list_rooms(
            project_id=arguments.get("project_id"),
            status=arguments.get("status"),
            limit=arguments.get("limit", 50),
        ))
    if name == "brainstorm.get":
        return await answered(brainstorm.get_room(arguments["room_id"]))
    if name == "brainstorm.create":
        return await answered(brainstorm.create_room(
            title=arguments["title"],
            topic=arguments["topic"],
            seats=arguments["seats"],
            project_id=arguments.get("project_id"),
            moderator_profile_id=arguments.get("moderator_profile_id"),
            max_hops=arguments.get("max_hops", brainstorm.DEFAULT_MAX_HOPS),
            budget_cap_usd=arguments.get("budget_cap_usd", brainstorm.DEFAULT_BUDGET_CAP_USD),
        ))
    if name == "brainstorm.run_round1":
        return await answered(brainstorm.run_round1(
            arguments["room_id"],
            runtime_root=runtime_root,
            claude_bin=claude_bin,
        ))
    if name == "brainstorm.run_critique":
        return await answered(brainstorm.run_critique(
            arguments["room_id"],
            runtime_root=runtime_root,
            claude_bin=claude_bin,
        ))
    if name == "brainstorm.ask":
        return await answered(brainstorm.ask_room(
            arguments["room_id"],
            arguments["question"],
            target_seat_ids=arguments.get("target_seat_ids"),
            runtime_root=runtime_root,
            claude_bin=claude_bin,
        ))
    if name == "brainstorm.synthesize":
        return await answered(brainstorm.synthesize(
            arguments["room_id"],
            moderator_profile_id=arguments.get("moderator_profile_id"),
            runtime_root=runtime_root,
            claude_bin=claude_bin,
        ))
    if name == "brainstorm.export_erd":
        return await answered(brainstorm.export_erd(
            arguments["room_id"],
            filename=arguments.get("filename"),
        ))
    return await answered(brainstorm.convert_to_task(
        arguments["room_id"],
        project_id=arguments.get("project_id"),
        title=arguments.get("title"),
        start=bool(arguments.get("start", False)),
        client_id=principal.client_id,
        initiator="operator" if principal.kind == "operator" else "client",
    ))
