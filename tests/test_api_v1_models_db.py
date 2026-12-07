"""Authenticated model CRUD, exact identities and deletion on disposable PostgreSQL."""

import json
from contextlib import asynccontextmanager

import pytest

from looper.agents import api_v1, profile_registry
from looper.agents.bus import MessageBus
from looper.agents.ops.client_policy import Never, never_message
from looper.agents.ops.clients import ClientOps
from looper.agents.ops.service import Platform
from looper.db import api_clients, profile_registry as db
from tests.db_support import DSN, run_with_models
from tests.test_api_v1_auth import _bearer, _send, _serving
from tests.test_operator_auth import TOKEN

CLIENT_REFUSAL = never_message(Never.MODEL_ROUTING)  # never an API client's change

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
CREATE = {"provider": "prov-test", "name": "example-model", "protocol": "anthropic-messages"}
SETTINGS = {"context_window": 100000, "input_usd_per_mtok": 0, "output_usd_per_mtok": 2.5,
            "cache_read_usd_per_mtok": 0.25, "cache_write_usd_per_mtok": 1.25,
            "efforts": ["low", "high"], "background_model": "helper"}


@asynccontextmanager
async def _api(tmp_path, pool):
    _, token = await api_clients.create("Model validation", pool=pool)
    async with _serving(tmp_path) as server:
        server._client_ops = ClientOps(Platform(bus=MessageBus(runtime_root=tmp_path),
            task_router=server._task_router, runtime_root=tmp_path))

        async def call(operation, body=None, *, client=False, session="one", method="POST"):
            if operation.startswith("/"):
                path = operation
            else:
                prefix = "/api/v1/" if operation in {"models.get", "confirm"} else "/api/v1/ops/"
                path = prefix + operation.replace(".", "/")
            status, _, answer = await _send(server, f"{method} {path}",
                {**_bearer(token if client else TOKEN), "X-Looper-Session": session}, json.dumps(body or {}))
            if status == 200 and not operation.startswith("/"):
                schema = api_v1.find(method, path).result
                api_v1.validate_arguments({"type": "object", "properties": {"result": schema}},
                                          {"result": answer["result"]})
            return status, answer

        yield call


async def _create(call, **fields):
    status, answer = await call("models.create", {**CREATE, **fields})
    assert status == 200 and answer["result"]["model"], answer
    return answer["result"]["model"]


def test_full_model_create_get_update_and_database_readback(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            created = await _create(call, **SETTINGS)
            mid = created["model_id"]
            assert all(created[key] == value for key, value in SETTINGS.items())
            assert created["endpoint"]["protocol"] == CREATE["protocol"]
            assert created["prices"]["input_usd_per_mtok"] == {"override": 0, "effective": 0, "source": "override"}
            assert created["builtin"] is False and created["profile_count"] == 0
            status, read = await call("models.get", {"model": mid}, client=True)
            assert status == 200 and read["result"] == {"model": created, "warnings": created["warnings"]}
            changes = {"context_window": 200000, "efforts": None, "background_model": None,
                       "input_usd_per_mtok": None, "output_usd_per_mtok": 3.5}
            status, updated = await call("models.update", {"model": mid, **changes})
            assert status == 200 and updated["result"]["warnings"] == updated["result"]["model"]["warnings"]
            assert all(updated["result"]["model"][key] == value for key, value in changes.items())
            assert (await call("models.get", {"model": mid}))[1]["result"] == updated["result"]
            saved = await db.get_model(mid)
            assert all(saved[key] == value for key, value in changes.items())
    run_with_models(run, monkeypatch)


@pytest.mark.parametrize("field,value", [("provider", "prov-other"), ("name", "renamed"),
                                         ("protocol", "openai-chat"), ("runtime", "rt-claude-code")])
def test_update_rejects_identity_changes_and_preserves_settings(tmp_path, monkeypatch, field, value):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            model = await _create(call, context_window=100)
            status, answer = await call("models.update", {"model": model["model_id"], field: value, "context_window": 200})
            assert status == 400 and answer["error"]["code"] == "invalid", answer
            assert (await call("models.get", {"model": model["model_id"]}))[1]["result"]["model"] == model
    run_with_models(run, monkeypatch)


def test_exact_provider_name_protocol_references_select_only_the_matching_model(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            await pool.execute("INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
                               "VALUES ('prov-test', 'openai-responses', 'https://responses.example.invalid')")
            variants = [{}, {"protocol": "openai-chat"}, {"protocol": "openai-responses"},
                        {"provider": "prov-other"}, {"name": "Example-model"}]
            models = [await _create(call, **fields) for fields in variants]
            assert len({m["model_id"] for m in models}) == len(variants)
            for index, (model, fields) in enumerate(zip(models, variants)):
                reference = {**CREATE, **fields}
                status, answer = await call("models.update", {"model": reference, "context_window": 100 + index})
                assert status == 200 and answer["result"]["model"]["model_id"] == model["model_id"], answer
            assert [(await db.get_model(m["model_id"]))["context_window"] for m in models] == [100, 101, 102, 103, 104]
            status, answer = await call("models.list", {"provider": "Test account", "runtime": "claude-code"})
            assert status == 200
            assert {m["model_id"] for m in answer["result"]["models"]} == {
                models[0]["model_id"], models[1]["model_id"], models[4]["model_id"]}
    run_with_models(run, monkeypatch)


@pytest.mark.parametrize("kind,code", [("builtin", "invalid"), ("in-use", "conflict")])
def test_builtin_and_referenced_model_deletion_is_rejected(tmp_path, monkeypatch, kind, code):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            if kind == "builtin":
                status, answer = await call("models.list", {"provider": "prov-claude-subscription"})
                assert status == 200 and answer["result"]["models"]
                mid = answer["result"]["models"][0]["model_id"]
            else:
                mid = (await _create(call))["model_id"]
                await profile_registry.create_profile({"name": "Reference", "runtime_id": "rt-claude-code", "model_id": mid})
            status, answer = await call("models.delete", {"model": mid})
            assert status == (409 if kind == "in-use" else 400) and answer["error"]["code"] == code, answer
            assert "confirmation_id" not in answer and await db.get_model(mid) is not None
            # A client is refused by the policy before the model is even looked at.
            status, answer = await call("models.delete", {"model": mid}, client=True)
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": CLIENT_REFUSAL}, answer
            assert "confirmation_id" not in answer and await db.get_model(mid) is not None
    run_with_models(run, monkeypatch)


def test_client_delete_is_refused_without_a_confirmation(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            mid = (await _create(call))["model_id"]
            status, pending = await call("models.delete", {"model": mid}, client=True)
            assert status == 403 and pending["error"] == {"code": "forbidden", "message": CLIENT_REFUSAL}, pending
            assert "confirmation_id" not in pending and "impact" not in pending
            assert await db.get_model(mid) is not None
    run_with_models(run, monkeypatch)


def test_operator_delete_executes_without_transport_confirmation(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            mid = (await _create(call))["model_id"]
            status, answer = await call("models.delete", {"model": mid})
            assert status == 200 and answer["result"] == {"deleted": mid}, answer
            assert await db.get_model(mid) is None
    run_with_models(run, monkeypatch)


def test_unknown_model_returns_typed_not_found_after_successful_lookup(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            model = await _create(call)
            assert (await call("models.get", {"model": model["model_id"]}, client=True))[0] == 200
            status, answer = await call("models.get", {"model": "model-missing"}, client=True)
            assert status == 404 and answer["error"]["code"] == "not_found" and "result" not in answer, answer
    run_with_models(run, monkeypatch)


@pytest.mark.parametrize("method,action", [("GET", "list"), ("POST", "create"), ("GET", "get"),
                                           ("PUT", "update"), ("DELETE", "delete")])
def test_old_model_routes_are_404_with_matching_v1_positive_controls(tmp_path, monkeypatch, method, action):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            mid = (await _create(call))["model_id"]
            legacy = "/api/models" + ("/" + mid if action in {"get", "update", "delete"} else "")
            body = {**CREATE, "name": "another-model"} if action == "create" else {"model": mid}
            if action == "update":
                body["context_window"] = 100
            assert (await call(legacy, body, method=method))[0] == 404
            status, answer = await call("models." + action, {} if action == "list" else body)
            assert status == 200 and answer["result"], answer
    run_with_models(run, monkeypatch)


def test_parameterized_model_api_registration_and_background_update_roundtrip(tmp_path, monkeypatch):
    name = "grok-4.7[context=500k,reasoning_effort=high,fast=true]"

    async def run(pool):
        async with _api(tmp_path, pool) as call:
            model = await _create(call, name=name)
            assert model["name"] == name
            assert (await db.get_model(model["model_id"]))["name"] == name
            status, answer = await call("models.update", {"model": model["model_id"], "background_model": name})
            assert status == 200, answer
            assert answer["result"]["model"]["background_model"] == name
            status, answer = await call("/api/v1/models/add_many", {"provider_id": "prov-test", "models": [
                {"name": "other[context=500k]", "protocol": "anthropic-messages"}]})
            assert status == 200 and answer["result"]["models"][0]["name"] == "other[context=500k]", answer
            for invalid in ("name[]", "name[a=b]x", "name[a b=c]", "name\n", ""):
                status, answer = await call("models.create", {**CREATE, "name": invalid})
                assert status == 400 and answer["error"]["code"] == "invalid", answer
            assert len(await db.list_models(provider_id="prov-test")) == 2
    run_with_models(run, monkeypatch)


def test_declared_free_is_allowed_for_the_operator_and_typed_refused_for_a_client(tmp_path, monkeypatch):
    async def run(pool):
        async with _api(tmp_path, pool) as call:
            # The operator's console token may declare a model self-hosted and free.
            model = await _create(call, name="declared-free", declared_free=True)
            assert model["declared_free"] is True
            assert all(price["source"] == "declared_free" and price["effective"] == 0
                       for price in model["prices"].values())
            mid = model["model_id"]
            status, answer = await call("models.update", {"model": mid, "declared_free": False})
            assert status == 200 and answer["result"]["model"]["declared_free"] is False
            # An API client is refused by the client policy (model routing) before the declared_free guard.
            status, answer = await call("models.create", {**CREATE, "name": "client-free",
                                                           "declared_free": True}, client=True)
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": CLIENT_REFUSAL}, answer
            status, answer = await call("models.update", {"model": mid, "declared_free": True}, client=True)
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": CLIENT_REFUSAL}, answer
            # An operator update that omits the flag leaves declared_free untouched.
            status, answer = await call("models.update", {"model": mid, "context_window": 256})
            assert status == 200 and answer["result"]["model"]["context_window"] == 256, answer
            assert (await db.get_model(mid))["declared_free"] is False
    run_with_models(run, monkeypatch)
