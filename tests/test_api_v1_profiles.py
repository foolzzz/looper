"""Closed profile requests, real preview projection and generated standard-library CLI."""

import asyncio
import hashlib
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper import loopercli
from looper.agents import api_v1
from looper.agents.ops import OpError
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients as clients
from tests.test_operator_auth import TOKEN
from tests.test_prompt_preview import _dependencies


@pytest.mark.parametrize("action,body", [
    ("create", {"name": "Example", "runtime_id": "rt-claude-code"}),
    ("create", {"name": "Example", "runtime_id": 3, "model_id": "model-example"}),
    ("create", {"name": "Example", "runtime_id": "rt-claude-code", "model_id": "model-example", "extra": 1}),
    ("update", {"profile_id": "agent-example", "fields": {}}),
    ("update", {"profile_id": "agent-example", "fields": {"custom_prompt": None}}),
    ("update", {"profile_id": "agent-example", "fields": {"agent_teams": "true"}}),
    ("update", {"profile_id": "agent-example", "fields": {"web_search": "false"}}),
    ("update", {"profile_id": "agent-example", "fields": {"web_search": 0}}),
    ("delete", {"profile_id": None}),
    ("prompt_preview", {"profile_id": "agent-example", "role": "Worker"}),
    ("prompt_preview", {"profile_id": "agent-example", "role": "worker", "project_id": None}),
])
def test_profile_requests_reject_invalid_fields(action, body):
    with pytest.raises(OpError):
        api_v1.validate_arguments(api_v1.find("POST", "/api/v1/profiles/" + action).request, body)


@pytest.mark.parametrize("token", [TOKEN, CLIENT_TOKEN], ids=["operator", "client"])
def test_preview_preserves_json_parameters_layers_hash_sources_and_nullable_blocks(tmp_path, monkeypatch, clients, token):
    module, profile, layers = _dependencies(monkeypatch)
    project_id = "project /?& 中文"
    layers.return_value[2]["project_id"] = project_id
    monkeypatch.setattr(module.db_projects, "get_project", AsyncMock(return_value={
        "id": project_id, "name": "Example", "background": "Project context", "work_dir": None}))
    monkeypatch.setattr(module.db_documents, "list_documents", AsyncMock(return_value=[]))

    async def run():
        async with _serving(tmp_path) as server:
            path = "/api/v1/profiles/prompt_preview"
            status, _, answer = await _send(server, "POST " + path, _bearer(token), json.dumps({
                "profile_id": profile.id, "role": "worker", "project_id": project_id}))
            assert status == 200, answer
            preview = answer["result"]
            api_v1.validate_arguments(api_v1.find("POST", path).result, preview)
            assert preview["profile"] == {"id": profile.id, "name": profile.name}
            assert layers.await_args.args == (project_id,)
            assert preview["prompt_layers"]["project"]["id"] == project_id
            assert preview["prompt_layers"]["harness"]["source"] == "project"
            assert preview["role"] == "worker" and len(preview["looper_prompt_sha256"]) == 64
            text = "".join(block["text"] or "" for block in preview["blocks"] if block["owner"] == "looper")
            assert preview["looper_prompt_sha256"] == hashlib.sha256(text.encode()).hexdigest()
            assert preview["system_prompt_mode_source"] and preview["role_system_prompt_mode_source"]
            assert any(block["text"] is None for block in preview["blocks"])
            assert any("Project context" in (block["text"] or "") for block in preview["blocks"])
    asyncio.run(run())


@pytest.mark.parametrize("action,flags,body", [
    ("create", ["--name", "Example", "--runtime-id", "rt-claude-code", "--model-id", "model-example"],
     {"name": "Example", "runtime_id": "rt-claude-code", "model_id": "model-example"}),
    ("update", ["--profile-id", "agent-example", "--fields", '{"effort":null}'],
     {"profile_id": "agent-example", "fields": {"effort": None}}),
    ("delete", ["--profile-id", "agent-example"], {"profile_id": "agent-example"}),
    ("prompt-preview", ["--profile-id", "agent-example", "--role", "worker", "--project-id", "project /?&"],
     {"profile_id": "agent-example", "role": "worker", "project_id": "project /?&"}),
])
def test_generated_cli_builds_profile_requests_with_only_standard_library(tmp_path, action, flags, body):
    document = api_v1.document()
    args = loopercli.build_parser(document).parse_args(["profiles", action, *flags])
    calls = []
    api = SimpleNamespace(call=lambda *parts: (calls.append(parts) or (200, {"status": "ok", "result": {}})))
    assert args._run(args, SimpleNamespace(api=lambda: api, as_json=True, session="profiles")) == 0
    path = "/api/v1/profiles/" + action.replace("-", "_")
    assert calls == [("POST", path, body)] and not api_v1.find("POST", path).hand
    source = tmp_path / "openapi.json"
    source.write_text(json.dumps(document))
    subprocess.run([sys.executable, "-c", """import json,sys
from looper import loopercli
args = loopercli.build_parser(json.load(open(sys.argv[1]))).parse_args(sys.argv[2:])
assert callable(args._run)
assert not any(m.startswith(('looper.agents', 'asyncpg', 'httpx')) for m in sys.modules)
""", str(source), "profiles", action, *flags], check=True, timeout=10)


@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize("web_search", [False, True])
def test_generated_agent_profiles_cli_round_trips_web_search(action, web_search):
    flags = ["--runtime", "grok", "--model", json.dumps("model-grok"), "--name", "Grok"] if action == "create" else ["--profile", "profile-grok"]
    args = loopercli.build_parser(api_v1.document()).parse_args([
        "agent-profiles", action, *flags, "--web-search" if web_search else "--no-web-search"])
    calls = []
    api = SimpleNamespace(call=lambda *parts: (calls.append(parts) or (200, {"status": "ok", "result": {}})))
    assert args._run(args, SimpleNamespace(api=lambda: api, as_json=True, session="profiles")) == 0
    assert calls[0][2]["web_search"] is web_search
    api_v1.validate_arguments(api_v1.find("POST", calls[0][1]).request, calls[0][2])


def test_builtin_profile_deletable_when_unused_and_tombstone_recorded(monkeypatch):
    from looper.agents import profile_registry as service
    from looper.db import profile_registry as db_profiles, workflows as db_workflows

    builtin_row = {
        "id": "agent-claude-code-opus",
        "name": "claude-code/opus",
        "builtin": True,
        "fallback_profile_id": None,
    }
    usage_state = {}

    async def fake_get_profile(profile_id: str, *, pool=None):
        return builtin_row if profile_id == builtin_row["id"] else None

    async def fake_list_profiles(*, pool=None):
        return [builtin_row]

    async def fake_profile_usage(profile_id: str, *, pool=None):
        return dict(usage_state)

    monkeypatch.setattr(db_profiles, "get_profile", fake_get_profile)
    monkeypatch.setattr(db_profiles, "list_profiles", fake_list_profiles)
    monkeypatch.setattr(db_profiles, "profile_usage", fake_profile_usage)

    async def run():
        # Unused built-in profile is deletable.
        assert (await service.deletable_profile(builtin_row["id"]))["id"] == builtin_row["id"]
        # Selected built-in profile is still protected with RegistryConflict.
        usage_state[builtin_row["id"]] = {
            "layers": [{"scope": "role", "role": "worker", "project_id": None, "project_name": None}],
            "task_count": 0, "schedule_count": 0, "allowed_in": [], "manager_session": False,
            "manager_sessions": [], "managers": [], "manager_templates": [], "workflows": [],
        }
        with pytest.raises(service.RegistryConflict, match="worker"):
            await service.deletable_profile(builtin_row["id"])

        # _delete_profile records a tombstone in system_settings when deleting a built-in profile.
        stored: dict[str, str] = {}

        class _FakeConn:
            async def fetchrow(self, sql: str, *args):
                if "DELETE FROM agent_profiles" in sql:
                    return {"builtin": True}
                return None

            async def fetchval(self, sql: str, *args):
                if "FROM system_settings" in sql:
                    return stored.get(args[0])
                return None

            async def execute(self, sql: str, *args):
                if "INSERT INTO system_settings" in sql:
                    stored[args[0]] = args[1]
                return "INSERT 0 1"

        async def no_workflows(profile_id: str, *, pool=None):
            return []

        monkeypatch.setattr(db_workflows, "profile_references", no_workflows)
        assert await db_profiles._delete_profile(_FakeConn(), builtin_row["id"]) is True
        assert json.loads(stored[db_profiles._DELETED_BUILTIN_PROFILES_KEY]) == [builtin_row["id"]]

    asyncio.run(run())
