"""An API client cannot change a settings layer's environment or a provider's endpoints and environment: the client
policy refuses it as a NEVER field or operation (typed ``forbidden``, never requestable). The operator can, and a
model's call asks first for a provider's. A settings call of a client that carries no NEVER field is refused as an
operator change that waits for the operator (``client_policy.MESSAGE``)."""

import json

import pytest

from looper.agents import agent_settings, profile_registry
from looper.agents.ops import client_policy
from looper.db import agent_setting_layers, projects
from tests.db_support import DSN, run_db
from tests.test_api_v1_auth import clients as clients
from tests.test_api_v1_global_role_settings_db import _configured, _post
from tests.test_env_write_guard import API_CASES
from tests.test_manager_config_tools_db import _Chat
from tests.test_task_agents_db import _profiles

pytestmark = [pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set"),
              pytest.mark.usefixtures("clients")]

LAYER_MESSAGE = client_policy.never_message(client_policy.Never.ENVIRONMENT)
PROVIDER_MESSAGE = client_policy.never_message(client_policy.Never.PROVIDER)
AWAIT_MESSAGE = client_policy.MESSAGE
# The writing step's own refusal (a second guard behind the policy, for a call that reaches it directly)
STEP_MESSAGE = "endpoint and env changes need the operator: use the dashboard or the operator credential"
STORED = [{"key": "KEPT", "value": "stored"}]
URL = "https://stored.example.invalid"
OTHER = "https://other.example.invalid"
ENV_CHANGES = {
    "add": [*STORED, {"key": "NODE_OPTIONS", "value": "--example"}],
    "change": [{"key": "KEPT", "value": "other"}],
    "remove": [],
    "clear": None,
}
LAYERS = {
    "agent_settings.update_system": ("agent_settings/update_system", "system", None, False),
    "agent_settings.update_role": ("agent_settings/update_role", "role", "manager", False),
    "project_agent_settings.update": ("project_agent_settings/update", "project", None, True),
    "project_agent_settings.update_role": ("project_agent_settings/update_role", "role_project", "worker", True),
}


async def _seed(pool):
    await _profiles(pool)
    return (await projects.create_project(name="Example", pool=pool))["id"]


async def _state(pool):
    """Every stored layer environment and provider route."""
    rows = []
    for query in ("SELECT scope, role, project_id, env::text, harness_prompt FROM agent_setting_layers",
                  "SELECT name, env::text FROM llm_providers",
                  "SELECT provider_id, protocol, base_url FROM llm_provider_endpoints"):
        rows.append(sorted((tuple(r.values()) for r in await pool.fetch(query)), key=repr))
    return rows


async def _write_layer(operation, project_id, env):
    _, _, role, in_project = LAYERS[operation]
    if in_project:
        await agent_settings.update_project(project_id, {"env": env}, role=role)
    elif role:
        await agent_settings.update_role(role, {"env": env})
    else:
        await agent_settings.update_system({"env": env})


def _body(operation, project_id, values):
    _, _, role, in_project = LAYERS[operation]
    return {**({"project_id": project_id} if in_project else {}), **({"role": role} if role else {}),
            "values": values}


async def _layer(pool, operation, project_id):
    _, scope, role, in_project = LAYERS[operation]
    rows = await agent_setting_layers.list_layers(project_id, pool=pool)
    row = next((r for r in rows if r["scope"] == scope and r["role"] == role
                and r["project_id"] == (project_id if in_project else None)), None)
    return None if row is None else (row["env"], row["harness_prompt"])


@pytest.mark.parametrize("change", ENV_CHANGES)
@pytest.mark.parametrize("operation", LAYERS)
def test_client_cannot_change_a_layer_env_and_the_operator_can(tmp_path, monkeypatch, operation, change):
    async def run(pool):
        project_id = await _seed(pool)
        await _write_layer(operation, project_id, STORED)
        before = await _state(pool)
        body = _body(operation, project_id, {"env": ENV_CHANGES[change], "harness_prompt": "Example"})
        async with _configured(tmp_path) as server:
            status, answer = await _post(server, LAYERS[operation][0], body)
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": LAYER_MESSAGE}, answer
            assert await _state(pool) == before
            status, answer = await _post(server, LAYERS[operation][0], body, operator=True)
            assert status == 200 and answer["status"] == "ok", answer
            stored = await _layer(pool, operation, project_id)
            assert {e["key"]: e["value"] for e in stored[0]} == {
                e["key"]: e["value"] for e in ENV_CHANGES[change] or []}
    run_db(run, monkeypatch, timeout=30)


def test_a_clients_settings_call_is_refused_at_staging_so_nothing_is_confirmed_later(tmp_path, monkeypatch):
    async def run(pool):
        await _seed(pool)
        await agent_settings.update_role("worker", {"env": STORED})
        before = await _state(pool)
        async with _configured(tmp_path) as server:
            # Repeating the stored env still carries the NEVER field: refused whole, no confirmation is staged.
            arguments = {"role": "worker", "values": {"env": {"KEPT": "stored"}, "max_concurrency": 3}}
            status, answer = await _post(server, "ops/settings/set", arguments)
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": LAYER_MESSAGE}, answer
            assert "confirmation_id" not in answer
            # Without a NEVER field the settings call still waits for the operator: refused, not staged.
            status, answer = await _post(server, "ops/settings/set", {"role": "worker", "values": {"harness_prompt": "Example"}})
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": AWAIT_MESSAGE}, answer
            assert "confirmation_id" not in answer
            assert await _state(pool) == before
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("operation", [name for name, case in LAYERS.items() if case[1] != "system"])
def test_client_cannot_unset_or_restore_an_inherited_variable(tmp_path, monkeypatch, operation):
    async def run(pool):
        project_id = await _seed(pool)
        unset = [{"key": "KEPT", "value": None}]
        async with _configured(tmp_path) as server:
            for stored, wanted in (([], unset), (unset, [])):
                await _write_layer(operation, project_id, stored)
                before = await _state(pool)
                status, answer = await _post(server, LAYERS[operation][0],
                                             _body(operation, project_id, {"env": wanted}))
                assert status == 403 and answer["error"]["message"] == LAYER_MESSAGE, answer
                assert await _state(pool) == before
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("operation", LAYERS)
def test_client_resending_the_stored_env_or_changing_other_fields_is_refused_too(tmp_path, monkeypatch, operation):
    async def run(pool):
        from tests.test_api_v1_auth import CLIENT

        project_id = await _seed(pool)
        await pool.execute("INSERT INTO api_clients (id, name, token_sha256) VALUES ($1, $2, $3) "
                           "ON CONFLICT (id) DO NOTHING", CLIENT["id"], CLIENT["name"], "h" * 64)
        await _write_layer(operation, project_id, STORED)
        before = await _state(pool)
        async with _configured(tmp_path) as server:
            # Any call that carries env is refused whole, even with the stored value.
            for values in ({"env": STORED, "harness_prompt": "Example"}, {"env": STORED}):
                status, answer = await _post(server, LAYERS[operation][0], _body(operation, project_id, values))
                assert status == 403 and answer["error"] == {"code": "forbidden", "message": LAYER_MESSAGE}, answer
            # Without env: update_role with harness_prompt waits for operator confirmation; other layers stay refused.
            status, answer = await _post(server, LAYERS[operation][0],
                                         _body(operation, project_id, {"harness_prompt": "Example"}))
            if operation == "agent_settings.update_role":
                assert status == 202 and answer["status"] == "pending_operator", answer
            else:
                assert status == 403 and answer["error"] == {"code": "forbidden", "message": AWAIT_MESSAGE}, answer
            assert await _state(pool) == before
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("arguments", [
    {"values": {"env": {"ANTHROPIC_BASE_URL": OTHER}}, "role": "manager"},
    {"values": {"env": {"NODE_OPTIONS": "--example"}}, "role": "worker", "project": "Example"},
    {"values": {"env": {"KEPT": "other"}}},
    {"values": {"env": None}},
])
def test_client_settings_tool_cannot_change_env(tmp_path, monkeypatch, arguments):
    async def run(pool):
        await _seed(pool)
        await agent_settings.update_system({"env": STORED})
        before = await _state(pool)
        async with _configured(tmp_path) as server:
            status, answer = await _post(server, "ops/settings/set", arguments)
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": LAYER_MESSAGE}, answer
            assert await _state(pool) == before
    run_db(run, monkeypatch, timeout=30)


async def _provider(pool):
    return (await profile_registry.create_provider({
        "name": "stored", "vendor_type": "custom", "env": STORED,
        "endpoints": [{"protocol": "openai-chat", "base_url": URL}]}))["provider"]["provider_id"]


@pytest.mark.parametrize("fields", [
    {"endpoints": [{"protocol": "openai-chat", "base_url": OTHER}]},
    {"env": [{"key": "HTTPS_PROXY", "value": OTHER}]},
    {"env": []},
])
def test_client_cannot_change_a_providers_endpoints_or_env(tmp_path, monkeypatch, fields):
    async def run(pool):
        await _provider(pool)
        before = await _state(pool)
        async with _configured(tmp_path) as server:
            status, answer = await _post(server, "ops/providers/update", {"provider": "stored", "name": "renamed", **fields})
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": PROVIDER_MESSAGE}, answer
            assert await _state(pool) == before
            status, answer = await _post(server, "ops/providers/update", {"provider": "stored", **fields}, operator=True)
            assert status == 200 and answer["status"] == "ok", answer
            assert await _state(pool) != before
    run_db(run, monkeypatch, timeout=30)


def test_client_resending_a_providers_stored_route_is_refused_too(tmp_path, monkeypatch):
    async def run(pool):
        await _provider(pool)
        route = {"endpoints": [{"protocol": "openai-chat", "base_url": URL}], "env": STORED}
        before = await _state(pool)
        async with _configured(tmp_path) as server:
            for extra in ({}, {"name": "renamed"}):
                status, answer = await _post(server, "ops/providers/update", {"provider": "stored", **extra, **route})
                assert status == 403 and answer["error"] == {"code": "forbidden", "message": PROVIDER_MESSAGE}, answer
            assert await _state(pool) == before
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("fields", [
    {"endpoints": [{"protocol": "openai-chat", "base_url": OTHER}]},
    {"env": [{"key": "HTTPS_PROXY", "value": OTHER}], "vendor_type": "deepseek"},
])
def test_client_cannot_register_a_provider_with_its_own_route(tmp_path, monkeypatch, fields):
    async def run(pool):
        before = await _state(pool)
        arguments = {"name": "new", "vendor_type": "custom", **fields}
        async with _configured(tmp_path) as server:
            status, answer = await _post(server, "ops/providers/register", arguments)
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": PROVIDER_MESSAGE}, answer
            assert await _state(pool) == before
            if "endpoints" not in fields:
                arguments["endpoints"] = [{"protocol": "openai-chat", "base_url": URL}]
            status, answer = await _post(server, "ops/providers/register", arguments, operator=True)
            assert status == 200 and answer["status"] == "ok", answer
    run_db(run, monkeypatch, timeout=30)


def test_client_registering_a_provider_on_the_vendors_defaults_is_refused_too(tmp_path, monkeypatch):
    async def run(pool):
        before = await _state(pool)
        async with _configured(tmp_path) as server:
            status, answer = await _post(server, "ops/providers/register", {"name": "new", "vendor_type": "deepseek"})
            assert status == 403 and answer["error"] == {"code": "forbidden", "message": PROVIDER_MESSAGE}, answer
            assert await _state(pool) == before
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("fields", [
    {"endpoints": [{"protocol": "openai-chat", "base_url": OTHER}]},
    {"env": [{"key": "HTTPS_PROXY", "value": OTHER}], "vendor_type": "deepseek"},
    {"env": [], "endpoints": [{"protocol": "openai-chat", "base_url": OTHER}]},
])
def test_a_models_provider_registration_with_a_route_asks_first(tmp_path, monkeypatch, fields):
    async def run(pool):
        chat = _Chat(tmp_path)
        arguments = {"action": "register", "name": "new", "vendor_type": "custom", **fields}
        before = await _state(pool)
        (asked,) = await chat.say("register", ("looper_providers", arguments))
        assert asked["status"] == "needs_confirmation", asked
        shown = chat.turns[-1].blocks[0]
        assert "new" in shown, shown
        assert (OTHER in shown) == ("endpoints" in fields) and ("HTTPS_PROXY" in shown) == bool(fields.get("env")), shown
        assert await _state(pool) == before
        (done,) = await chat.say("confirm", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert done["status"] == "ok" and await _state(pool) != before, done
        # What was stored is exactly what the confirmation showed.
        row = await pool.fetchrow("SELECT id, env FROM llm_providers WHERE name = 'new'")
        urls = [r["base_url"] for r in await pool.fetch(
            "SELECT base_url FROM llm_provider_endpoints WHERE provider_id = $1", row["id"])]
        stored_env = json.loads(row["env"]) if isinstance(row["env"], str) else row["env"]
        assert [entry["key"] for entry in stored_env] == [e["key"] for e in fields.get("env", [])]
        assert (urls == [e["base_url"] for e in fields["endpoints"]]) if "endpoints" in fields else True, urls
        assert all(e["base_url"] in shown for e in fields.get("endpoints", [])), shown
        if fields.get("env") == []:
            assert "环境变量：无" in shown and "全部去掉" not in shown, shown
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("stored, wording", [(STORED, "全部去掉"), ([], "环境变量：无")])
def test_a_models_empty_env_update_says_what_it_removes(tmp_path, monkeypatch, stored, wording):
    async def run(pool):
        await profile_registry.create_provider({
            "name": "stored", "vendor_type": "custom", "env": stored,
            "endpoints": [{"protocol": "openai-chat", "base_url": URL}]})
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("update", ("looper_providers", {
            "action": "update", "provider": "stored", "env": []}))
        assert asked["status"] == "needs_confirmation", asked
        shown = chat.turns[-1].blocks[0]
        assert wording in shown and (wording == "全部去掉" or "全部去掉" not in shown), shown
    run_db(run, monkeypatch, timeout=30)


def test_a_taken_provider_name_is_refused_before_asking(tmp_path, monkeypatch):
    async def run(pool):
        await _provider(pool)
        (answer,) = await _Chat(tmp_path).say("register", ("looper_providers", {
            "action": "register", "name": "stored", "vendor_type": "custom",
            "endpoints": [{"protocol": "openai-chat", "base_url": OTHER}]}))
        assert answer["status"] == "error" and answer["error"]["code"] == "conflict", answer
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("call, message", [
    (("looper_providers", {"action": "register", "name": "new", "vendor_type": "custom",
                           "endpoints": [{"protocol": "openai-chat", "base_url": OTHER}]}), PROVIDER_MESSAGE),
    (("looper_providers", {"action": "update", "provider": "stored", "env": []}), PROVIDER_MESSAGE),
    (("looper_settings", {"action": "set", "role": "worker", "values": {"env": {"NODE_OPTIONS": "--example"}}}),
     LAYER_MESSAGE),
])
def test_a_model_answering_a_clients_chat_is_refused(tmp_path, monkeypatch, call, message):
    async def run(pool):
        from looper.agents.ops import Turn

        await _provider(pool)
        before = await _state(pool)
        chat = _Chat(tmp_path)
        turn = Turn(channel="web", chat="client-chat", message_id="client-message", client_id="client-0123456789ab",
                    client_name="my agent")
        chat.ops.begin_turn(turn)
        answer = await chat.ops.call(*call)
        assert answer["status"] == "error" and answer["error"]["code"] == "forbidden", answer
        assert answer["error"]["message"] == message, answer
        assert await _state(pool) == before
    run_db(run, monkeypatch, timeout=30)


@pytest.mark.parametrize("arguments, message", [
    ({"action": "register", "name": "new", "vendor_type": "custom",
      "endpoints": [{"protocol": "openai-chat", "base_url": OTHER}]}, "registration with endpoints"),
    ({"action": "register", "name": "new", "vendor_type": "deepseek",
      "env": [{"key": "HTTPS_PROXY", "value": OTHER}]}, "registration with env"),
    ({"action": "update", "provider": "stored", "endpoints": [{"protocol": "openai-chat", "base_url": OTHER}]},
     "update of the endpoints"),
    ({"action": "update", "provider": "stored", "env": []}, "update of the env"),
])
def test_the_step_that_writes_a_providers_route_refuses_a_client_by_itself(tmp_path, monkeypatch, arguments, message):
    """Not through the check that runs before the user is asked: the writing step refuses on its own."""
    async def run(pool):
        from looper.agents.ops import Call, OpError, Turn
        from looper.agents.ops.config import _providers

        await _provider(pool)
        before = await _state(pool)
        turn = Turn(channel="web", chat="client-chat", message_id="client-message", client_id="client-0123456789ab",
                    client_name="my agent")
        given = arguments
        if given["action"] == "update":
            given = {**given, "provider": await pool.fetchval("SELECT id FROM llm_providers WHERE name='stored'")}
        with pytest.raises(OpError) as refused:
            await _providers(Call(given, turn, None))
        assert refused.value.code.value == "forbidden" and STEP_MESSAGE in str(refused.value), message
        assert await _state(pool) == before
    run_db(run, monkeypatch, timeout=30)


def _document(section=None):
    """The configuration as stored, or with ``section``'s guarded field changed."""
    from looper.agents import config_transfer

    layer = {"scope": "system", "harness_prompt": "Example",
             "env": [{"key": "KEPT", "value": "other"}] if section == "layers" else STORED}
    provider = {"name": "stored", "vendor_type": "custom", "auth": "api_key", "env": STORED,
                "endpoints": {"openai-chat": {"base_url": OTHER if section == "providers" else URL}}}
    return {"format": config_transfer.FORMAT, "providers": [provider], "settings": {"layers": [layer]}}


def test_every_guarded_api_operation_has_a_refusal_case_here():
    covered = {*LAYERS, "settings.set", "providers.update", "providers.register"}
    assert covered == API_CASES
