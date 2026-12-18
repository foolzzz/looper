"""The v1 operations and the OpenAPI document generated from the API client's tools (RFC §5.1–§5.3). No database."""

from __future__ import annotations

import json

import pytest

from looper import __version__
from looper.agents import api_v1
from looper.agents.ops import ErrorCode, OpError, check_arguments
from looper.agents.ops.clients import CLIENT_TOOLS

# system.health is hand-written: the degraded start's liveness body must be readable without a credential.
HAND = {"chat.send", "chat.messages", "chat.conversations", "confirm", "openapi", "llm_requests.export",
        "system.health"}


def test_operator_history_paging_is_closed_and_has_no_model_tool():
    operation = api_v1.find("POST", "/api/v1/operator_chat/messages")
    assert operation.operator_only and operation.tool is None
    assert operation.request["additionalProperties"] is False
    assert operation.result["additionalProperties"] is False
    assert set(operation.request["properties"]) == {"session_id", "manager", "before", "limit", "wire_diet"}
    assert set(operation.result["properties"]) == {"messages", "has_more", "next_before", "turn_state"}
    assert operation.result["required"] == ["messages", "has_more", "next_before"]


@pytest.mark.parametrize("path,field,values", [
    ("attention/settings_update", "enabled", [True, False, None]),
    ("reminders_settings/update", "enabled", [True, False, None]),
    ("stable_context_settings/update", "enabled", [True, False, None]),
    ("decision_snapshots_settings/update", "enabled", [True, False, None]),
    ("leads_search_settings/update", "mode", ["words", "fulltext", None]),
])
def test_operator_switch_writes_have_closed_nullable_schemas(path, field, values):
    operation = api_v1.find("POST", f"/api/v1/{path}")
    assert operation is not None and operation.operator_only and operation.tool is None
    assert operation.risk == "high" and operation.confirms
    assert operation.request["additionalProperties"] is False
    assert operation.request["required"] == [field]
    for value in values:
        assert api_v1.validate_arguments(operation.request, {field: value}) == {field: value}
    documented = api_v1.document()["paths"][f"/{path}"]["post"]
    assert documented["x-looper-operator-only"] and "202" in documented["responses"]


def _actions(tool) -> list[str] | None:
    if "action" in (tool.schema.get("required") or ()):
        return tool.schema["properties"]["action"].get("enum") or None
    return None


def test_every_tool_is_covered_by_its_operations() -> None:
    ops = api_v1.operations()
    by_tool: dict[str, list[api_v1.Operation]] = {}
    for op in ops:
        if op.tool:
            by_tool.setdefault(op.tool, []).append(op)
    assert set(by_tool) == {tool.name for tool in CLIENT_TOOLS}
    for tool in CLIENT_TOOLS:
        actions = _actions(tool)
        base = tool.name.removeprefix("looper_")
        if actions:
            assert sorted(op.action for op in by_tool[tool.name]) == sorted(actions)
            for op in by_tool[tool.name]:
                assert op.operation_id == f"{base}.{op.action}" and op.path == f"/api/v1/ops/{base}/{op.action}"
                assert "action" not in op.request["properties"]
                assert "action" not in (op.request.get("required") or ())
                assert op.risk == ("read" if op.action in tool.read_actions else tool.risk.value)
        else:
            (op,) = by_tool[tool.name]
            assert (op.operation_id, op.path, op.action) == (base, f"/api/v1/ops/{base}", None)
            assert op.request == tool.schema and op.request is not tool.schema
    names = {op.tool for op in ops}
    assert "looper_task_gate_reply" not in names and "looper_confirm" not in names
    assert not any("gate_reply" in op.operation_id or op.operation_id.startswith("confirm.") for op in ops)
    ids = [op.operation_id for op in ops]
    assert len(set(ids)) == len(ids)
    assert len({(op.method, op.path) for op in ops}) == len(ops)


def test_an_operation_does_not_share_its_schema_with_the_tool() -> None:
    gates = next(tool for tool in CLIENT_TOOLS if tool.name == "looper_gates")
    api_v1.tool_operations([gates])
    assert "action" in gates.schema["properties"] and "action" in gates.schema["required"]


def test_lifecycle_schema_values_come_from_the_enum() -> None:
    from looper.agents.skill_lifecycle import Lifecycle
    from looper.agents.v1_domains.catalog import CATALOG_ITEM
    from looper.agents.v1_domains.project_skills import PROJECT_SKILL

    values = [member.value for member in Lifecycle]
    assert CATALOG_ITEM["properties"]["lifecycle"]["enum"] == values
    assert PROJECT_SKILL["properties"]["lifecycle"]["enum"] == values


def test_summary_and_escalation_note() -> None:
    for op in api_v1.operations():
        assert 0 < len(op.summary) <= 120 and op.description.startswith(op.summary.rstrip("…")), op.operation_id
    create = next(op for op in api_v1.operations() if op.operation_id == "task_create")
    assert create.description.endswith("POST /api/v1/confirm runs them.")
    overview = next(op for op in api_v1.operations() if op.operation_id == "overview")
    assert "needs_confirmation" not in overview.description


def test_the_document_is_shaped_as_openapi() -> None:
    doc = api_v1.document()
    assert doc["openapi"] == "3.1.0"
    assert doc["info"]["version"] == __version__ and doc["info"]["x-looper-api"] == 1
    assert "Complete public v1 dashboard and client operations" in doc["info"]["description"]
    assert "retained private /api/agent/v1 transport" in doc["info"]["description"]
    assert doc["servers"] == [{"url": "/api/v1"}] and doc["security"] == [{"bearer": []}]
    assert doc["components"]["securitySchemes"] == {"bearer": {"type": "http", "scheme": "bearer"}}
    schemas = doc["components"]["schemas"]
    assert schemas["ErrorCode"]["enum"] == [c.value for c in ErrorCode]
    assert {"OpError", "OpOk", "OpNeedsConfirmation"} <= set(schemas)
    ids, hand = [], set()
    for path, item in doc["paths"].items():
        assert path.startswith("/")
        ((method, op),) = item.items()
        ids.append(op["operationId"])
        assert op["responses"]["default"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/OpError"}
        if op.get("x-looper-cli-hand"):
            hand.add(op["operationId"])
        if method == "post":
            (session,) = op["parameters"]
            assert session["name"] == "X-Looper-Session" and session["in"] == "header" and not session["required"]
            assert session["schema"]["pattern"] == "^[A-Za-z0-9._:-]{1,64}$"
        else:
            assert "parameters" not in op and "requestBody" not in op
    assert len(set(ids)) == len(ids) and hand == HAND
    assert "whoami" in ids
    assert doc is api_v1.document()  # built once


def test_responses_say_which_calls_may_ask_for_confirmation() -> None:
    paths = api_v1.document()["paths"]
    assert "202" not in paths["/ops/tasks/list"]["post"]["responses"]
    assert "202" in paths["/ops/task_create"]["post"]["responses"]
    assert "202" in paths["/ops/gates/reply"]["post"]["responses"]
    assert "202" not in paths["/ops/gates/list"]["post"]["responses"]
    send = paths["/chat/send"]["post"]["responses"]["200"]
    assert list(send["content"]) == ["text/event-stream"]
    assert all(event in send["description"] for event in ("accepted", "delta", "status", "final", "heartbeat",
                                                          "timeout"))
    ok = paths["/ops/tasks/list"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert ok["allOf"][0] == {"$ref": "#/components/schemas/OpOk"}
    assert ok["allOf"][1]["properties"]["result"]["required"] == ["tasks", "more"]
    assert paths["/ops/tasks/get"]["post"]["x-looper-risk"] == "read"
    assert paths["/ops/tasks/get"]["post"]["x-looper-tool"] == "looper_tasks"
    assert paths["/ops/tasks/get"]["post"]["x-looper-action"] == "get"
    assert paths["/whoami"]["get"]["operationId"] == "whoami"
    assert "x-looper-cli-hand" not in paths["/whoami"]["get"]


def test_only_explicit_operator_operations_touch_credentials() -> None:
    for op in api_v1.operations():
        if op.operation_id.startswith("clients."):
            assert op.operation_id in {"clients.list", "clients.create", "clients.revoke"}
            assert op.operator_only and op.tool is None
        if op.operation_id.startswith("auth."):
            assert op.operation_id in {"auth.set_password", "auth.clear_password", "auth.sign_out_everywhere"}
            assert op.tool is None
    for tool in CLIENT_TOOLS:
        assert not any(word in tool.name for word in ("password", "token", "client"))


@pytest.mark.parametrize("op", [op for op in api_v1.operations() if op.request is not None],
                         ids=lambda op: op.operation_id)
def test_a_request_schema_checks_arguments_like_the_tool(op: api_v1.Operation) -> None:
    if op.request.get("required"):
        with pytest.raises(OpError) as raised:
            check_arguments(op.request, {})
        assert raised.value.code is ErrorCode.INVALID
    else:
        assert check_arguments(op.request, {}) == {}


def test_every_operation_has_a_concrete_result_schema() -> None:
    ops = api_v1.operations()
    untyped = {op.operation_id for op in ops if op.result.get("x-looper-result-typed") is False}
    assert untyped == set()
    def concrete(schema, stream):
        assert schema
        if "$ref" in schema:
            concrete(api_v1.document()["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]], stream)
        elif "oneOf" in schema or "anyOf" in schema:
            branches = schema.get("oneOf", schema.get("anyOf"))
            assert branches
            for branch in branches:
                concrete(branch, stream)
        else:
            assert schema.get("properties") or (stream and schema == {"type": "string"})
    for op in ops:
        concrete(op.result, op.stream)


def test_the_hand_operations_declare_their_requests() -> None:
    by_id = {op.operation_id: op for op in api_v1.operations()}
    send = by_id["chat.send"]
    assert send.stream and send.request["additionalProperties"] is False
    assert send.request["properties"]["text"] == {"type": "string", "minLength": 1, "maxLength": 32_000}
    assert send.request["properties"]["language"]["enum"] == ["zh", "en"]
    assert by_id["chat.messages"].request["required"] == ["conversation_id"]
    assert by_id["chat.messages"].result["required"] == [
        "conversation_id", "manager_id", "messages", "next_cursor", "has_more"]
    assert by_id["chat.conversations"].request == {"type": "object", "additionalProperties": False,
                                                   "properties": {}}
    assert by_id["confirm"].request["required"] == ["confirmation_id"]
    assert by_id["openapi"].method == "GET" and by_id["openapi"].request is None


def test_find_matches_method_and_path_exactly() -> None:
    assert api_v1.find("POST", "/api/v1/ops/tasks/list").operation_id == "tasks.list"
    assert api_v1.find("GET", "/api/v1/ops/tasks/list") is None
    assert api_v1.find("GET", "/api/v1/openapi.json").operation_id == "openapi"
    assert api_v1.find("POST", "/api/v1/ops/tasks/list/") is None
    assert api_v1.allowed_method("/api/v1/ops/tasks/list") == "POST"
    assert api_v1.allowed_method("/api/v1/ops/nope") is None


def test_the_document_is_json() -> None:
    text = json.dumps(api_v1.document())
    assert json.loads(text) == api_v1.document()


def test_domain_registration_extends_the_document_without_extending_tools():
    from looper.agents.v1_domains import MODULES

    assert "status" in MODULES and len(MODULES) == len(set(MODULES))
    op = api_v1.find("POST", "/api/v1/system/status")
    assert op.operation_id == "system.status" and op.tool is None and not op.hand
    assert api_v1.document()["paths"]["/system/status"]["post"]["operationId"] == op.operation_id


def test_error_details_are_optional_and_typed():
    error = api_v1.document()["components"]["schemas"]["OpError"]["properties"]["error"]
    assert error["required"] == ["code", "message"]
    details = error["properties"]["details"]
    assert details["additionalProperties"] is False and "required" not in details
    assert details["properties"] == {"manager_id": {"type": "string"}, "state": {"type": "string"},
        "phase": {"type": ["string", "null"]}, "method": {"type": ["string", "null"]},
        "current_version": {"type": "integer"}, "current_run_no": {"type": "integer"},
        "requested_runtime": {"type": "string"}, "supported": {"type": "string"},
        "reason": {"type": "string"}, "reasons": {"type": "array", "items": {"type": "string"}},
        "affected_uses": {"type": "array", "items": {"type": "string"}},
        "branch": {"type": "string"}, "dirty_files": {"type": "array", "items": {"type": "string"}},
        "unmerged_commits": {"type": "array", "items": {"type": "string"}},
        "worktree_path": {"type": "string"}}
    assert api_v1.STATUS[ErrorCode.TASK_ACTIVE] == "400 Bad Request"
    assert api_v1.STATUS[ErrorCode.TASK_RUN_CHANGED] == "409 Conflict"


def test_requirement_expected_version_is_optional_and_not_a_tool():
    operation = api_v1.find("POST", "/api/v1/tasks/requirement_update")
    assert operation.tool is None
    assert operation.request["required"] == ["task_id", "requirement"]
    assert operation.request["properties"]["expected_version"] == {"type": "integer"}
    assert api_v1.STATUS[ErrorCode.REQUIREMENT_CHANGED] == "409 Conflict"
    assert api_v1.STATUS[ErrorCode.TASK_MANAGER_OFF] == "409 Conflict"


def test_acceptance_permission_has_only_operator_operations():
    for action in ("get", "update"):
        operation = api_v1.find("POST", f"/api/v1/acceptance_checks/{action}")
        assert operation.operator_only and operation.tool is None
        assert operation.description.startswith(operation.summary)
    # Permission cannot be smuggled through the agent-writable project patch.
    patch = api_v1.document()["components"]["schemas"]["ProjectPatch"]
    assert "acceptance_checks" not in patch["properties"]


def test_channel_start_state_is_read_only_and_described():
    from looper.agents.v1_domains.channel_configs import CHANNEL_CONFIG

    runtime = CHANNEL_CONFIG["properties"]["runtime"]
    assert runtime["readOnly"] and len(runtime["description"]) <= 120
    for state in ("starting", "running", "retrying", "failed"):
        api_v1.validate_arguments(runtime, {"state": state, "last_error": None, "next_attempt_at": None})
    update = api_v1.find("POST", "/api/v1/channel_configs/update")
    with pytest.raises(OpError):
        api_v1.validate_arguments(update.request, {"channel_id": "channel-lark", "fields": {
            "runtime": {"state": "running", "last_error": None, "next_attempt_at": None}}})


@pytest.mark.parametrize("fact", [None, "", "- Builds compilers [kind:: fact]\n"])
def test_profile_result_and_document_accept_the_compiled_about_group(tmp_path, fact):
    from looper.agents.operator_profile import _unconfigured, compile_profile

    if fact is None:
        view = _unconfigured()
    else:
        (tmp_path / "关于我.md").write_text("## Name\nAda\n" + fact, encoding="utf-8")
        view = compile_profile(tmp_path, source="关于我.md").view(1)
    operation = api_v1.find("POST", "/api/v1/profile/get")
    response = api_v1.document()["paths"]["/profile/get"]["post"]["responses"]["200"]
    published = response["content"]["application/json"]["schema"]["allOf"][1]["properties"]["result"]
    assert published == operation.result
    fields = published["properties"]["fields"]
    assert fields["additionalProperties"] is False
    assert fields["properties"]["about"] == fields["properties"]["standing_rules"]
    assert api_v1.validate_arguments(operation.result, view) == view
    assert bool(view["fields"]["about"]) == bool(fact)
    for invalid in ("a fact", [{}], [42]):
        with pytest.raises(OpError):
            api_v1.validate_arguments(published, {**view, "fields": {**view["fields"], "about": invalid}})


def test_profile_about_is_additive_for_existing_field_readers(tmp_path):
    from looper.agents.operator_profile import compile_profile

    note = tmp_path / "关于我.md"
    text = "## Name\nAda\n- Use short replies [kind:: preference]\n- Keep tests [kind:: decision]\n"
    note.write_text(text, encoding="utf-8")
    before = compile_profile(tmp_path, source="关于我.md").view(1)
    note.write_text(text + "- Builds compilers [kind:: fact]\n", encoding="utf-8")
    response = json.loads(json.dumps(compile_profile(tmp_path, source="关于我.md").view(2)))
    legacy_fields = {"name", "address", "working_hours", "time_zone", "reply_language",
                     "communication_preferences", "standing_rules"}
    assert set(response["fields"]) == legacy_fields | {"about"}
    assert {key: response["fields"][key] for key in legacy_fields} == {
        key: before["fields"][key] for key in legacy_fields}
