"""model_uses.set and model_uses.clear: typed refusals, operator-only use points, the subscription
acknowledgement, the shared-default check, and the unchanged resolution when nothing is set."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from looper.agents import agent_settings, api_v1, model_use_settings
from looper.agents.agent_settings import AgentType, SettingsError, load_agent_settings
from looper.agents.model_uses import REGISTRY, Requirement, SideEffect, list_uses
from looper.agents.ops import ErrorCode, OpError
from looper.agents.runtimes import adapter
from looper.agents.v1_domains import model_uses as api
from looper.db import agent_setting_layers
from tests import subscription_support as stream
from tests.db_support import run_db

_SONNET = "agent-claude-code-sonnet-5-5"
_HAIKU = "agent-claude-code-haiku-5-5"
_CLIENT = api_v1.Principal("client", "client-1", "synthetic client")
_OP = {op.operation_id: op for op in api.OPERATIONS}
_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def _codex_profile(pool) -> str:
    """A profile whose runtime has no tool-less mode: it cannot run the processor, a tool-less check, or the task Manager."""
    capabilities = [item.value for item in adapter("codex").capabilities]
    await pool.execute(
        "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) VALUES "
        "('rt-synthetic-codex', 'synthetic codex', 'codex', 'native', $1)", capabilities)
    await pool.execute(
        "INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
        "('model-synthetic-codex', 'prov-codex-login', 'synthetic-model', 'openai-responses')")
    await pool.execute(
        "INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
        "('profile-synthetic-codex', 'synthetic codex profile', 'rt-synthetic-codex', 'model-synthetic-codex')")
    return "profile-synthetic-codex"


async def _role_rows(pool) -> list[tuple[str, str | None]]:
    rows = await pool.fetch("SELECT role, profile_id FROM agent_setting_layers WHERE scope = 'role' ORDER BY role")
    return [(row["role"], row["profile_id"]) for row in rows]


async def _call(name: str, arguments: dict, principal=api_v1.OPERATOR):
    await api.impact(None, _OP[name], arguments, principal, {})
    return await api.run(None, _OP[name], arguments, principal, {})


async def _refused(name: str, arguments: dict, principal=api_v1.OPERATOR) -> OpError:
    with pytest.raises(OpError) as caught:
        await _call(name, arguments, principal)
    return caught.value


async def _confirmed_subscription(pool, schedule_id: str, *, check_items: bool = False,
                                  output_kind: str = "push") -> None:
    await stream.source(pool, f"src-{schedule_id}")
    await pool.execute("INSERT INTO projects (id, name) VALUES ('p-synthetic', 'Synthetic') ON CONFLICT DO NOTHING")
    await pool.execute(
        "INSERT INTO schedules (id, project_id, name, cron, timezone, requirement, kind) "
        "VALUES ($1, 'p-synthetic', $1, '*/5 * * * *', 'UTC', 'Read', 'subscription')", schedule_id)
    await pool.execute(
        "INSERT INTO subscriptions (schedule_id, source_id, chat_kinds, sender_kinds, max_age_minutes, max_events, "
        "text_max_chars, output_kind, target_confirmed_at, target_confirmed_version, check_items) "
        "VALUES ($1, $2, '{p2p}', '{user}', 180, 500, 200, $5, $3, 'synthetic-version', $4)",
        schedule_id, f"src-{schedule_id}", _NOW, check_items, output_kind)


def test_set_writes_the_role_layer_through_update_role(monkeypatch) -> None:
    calls = []
    real = agent_settings.update_role

    async def spy(role, data, **kwargs):
        calls.append((role, data))
        return await real(role, data, **kwargs)

    monkeypatch.setattr(agent_settings, "update_role", spy)

    async def check(pool) -> None:
        body = await _call("model_uses.set", {"use_id": "worker", "profile_id": _SONNET})
        assert calls == [("worker", {"profile_id": _SONNET})]
        assert body["status"] == "applied" and body["affected_subscriptions"] == 0
        assert body["use"]["layer"] == "role" and body["use"]["profile"]["profile_id"] == _SONNET
        assert await _role_rows(pool) == [("worker", _SONNET)]
        assert api_v1.validate_arguments(_OP["model_uses.set"].result, body) == body
        # The worker's seat use, consult, shows what the worker and reviewer share: they differ now.
        by_id = {row["id"]: row for row in (await list_uses())["uses"]}
        assert by_id["consult"]["profile"] is None
        cleared = await _call("model_uses.clear", {"use_id": "worker"})
        assert cleared["use"]["layer"] == "builtin" and await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_set_accepts_dsh_runner_and_refuses_pi_runner_for_explorer(monkeypatch) -> None:
    from looper.agents.runtimes import ADAPTERS
    from looper.agents.runtimes.dsh_runner import DshRunnerRuntime
    from looper.agents.runtimes.pi_runner import PiRunnerRuntime
    from looper.db.profile_registry import insert_provider

    monkeypatch.setitem(ADAPTERS, "dsh", DshRunnerRuntime(None, dsh=None))
    monkeypatch.setitem(ADAPTERS, "pi", PiRunnerRuntime(None, pi=None))

    async def check(pool) -> None:
        async with pool.acquire() as conn:
            dsh_provider = await insert_provider(conn, {
                "name": "Synthetic DSH", "vendor_type": "custom", "auth": "api_key",
                "oauth_runtime_type": None, "max_concurrency": None,
                "endpoints": [{"protocol": "anthropic-messages", "base_url": "http://127.0.0.1:9/v1"}],
            }, "synthetic-key")
            pi_provider = await insert_provider(conn, {
                "name": "Synthetic Pi", "vendor_type": "custom", "auth": "api_key",
                "oauth_runtime_type": None, "max_concurrency": None,
                "endpoints": [{"protocol": "openai-responses", "base_url": "http://127.0.0.1:9/v1"}],
            }, "synthetic-key")
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) "
            "VALUES ('rt-test-dsh', 'Test DSH', 'dsh', 'native', $1), "
            "('rt-test-pi', 'Test Pi', 'pi', 'native', $2)",
            [item.value for item in adapter("dsh").capabilities],
            [item.value for item in adapter("pi").capabilities])
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, name, protocol, input_usd_per_mtok, output_usd_per_mtok, "
            "cache_read_usd_per_mtok, cache_write_usd_per_mtok) "
            "VALUES ('model-test-dsh', $1, 'deepseek-flash', 'anthropic-messages', 1, 2, 3, 4), "
            "('model-test-pi', $2, 'gpt-6-sol', 'openai-responses', 1, 2, 3, 4)",
            dsh_provider, pi_provider)
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "VALUES ('profile-test-dsh', 'Test DSH', 'rt-test-dsh', 'model-test-dsh'), "
            "('profile-test-pi', 'Test Pi', 'rt-test-pi', 'model-test-pi')")

        refused = await _refused("model_uses.set", {"use_id": "explorer", "profile_id": "profile-test-pi"})
        assert refused.code is ErrorCode.INVALID
        assert refused.details["reasons"] == ["runtime_lacks_cli_command"]
        assert await _role_rows(pool) == []

        applied = await _call("model_uses.set", {"use_id": "explorer", "profile_id": "profile-test-dsh"})
        assert applied["status"] == "applied"
        assert applied["use"]["profile"]["profile_id"] == "profile-test-dsh"
        assert await _role_rows(pool) == [("explorer", "profile-test-dsh")]

    run_db(check, monkeypatch)


def test_a_use_that_follows_another_has_no_setting_of_its_own(monkeypatch) -> None:
    async def check(pool) -> None:
        for use_id, reason in (("manager.handoff", "requires_previous_session_author"),):
            for name, arguments in (("model_uses.set", {"use_id": use_id, "profile_id": _SONNET}),
                                    ("model_uses.clear", {"use_id": use_id})):
                refused = await _refused(name, arguments)
                assert refused.code is ErrorCode.INVALID and refused.details == {"reason": reason}
        assert await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_consult_can_pin_the_inherited_profile_and_clear_its_own_choice(monkeypatch) -> None:
    async def check(pool) -> None:
        before = {row["id"]: row for row in (await _call("model_uses.list", {}))["uses"]}
        inherited = before["consult"]
        assert inherited["setting_scope"] == "use" and inherited["follows"] == "seat"
        assert inherited["requires_source_binding"] and inherited["override_profile_id"] is None
        assert before["manager.handoff"]["edit_reason"] == "requires_previous_session_author"
        profile_id = inherited["profile"]["profile_id"]
        args = {"use_id": "consult", "profile_id": profile_id}
        saved = await _call("model_uses.set", args)
        assert saved["use"]["override_profile_id"] == profile_id
        assert saved["affected_subscriptions"] == 0
        assert api_v1.validate_arguments(_OP["model_uses.set"].result, saved) == saved
        await _call("model_uses.set", {"use_id": "worker", "profile_id": _SONNET})
        after = {row["id"]: row for row in (await list_uses())["uses"]}
        assert after["consult"]["profile"]["profile_id"] == profile_id
        assert await _role_rows(pool) == [("worker", _SONNET)]
        assert after["reviewer"] == before["reviewer"]
        assert after["processor.subscription"] == before["processor.subscription"]
        replaced = await _call("model_uses.set", {"use_id": "consult", "profile_id": _HAIKU})
        assert replaced["use"]["override_profile_id"] == _HAIKU
        await pool.execute("INSERT INTO model_use_profile_overrides VALUES ('synthetic-sibling', $1)", _SONNET)
        for _ in range(2):
            cleared = await _call("model_uses.clear", {"use_id": "consult"})
            assert cleared["use"]["override_profile_id"] is None
            assert cleared["use"]["profile"] is None
            assert await _role_rows(pool) == [("worker", _SONNET)]
            assert await pool.fetchval("SELECT profile_id FROM model_use_profile_overrides "
                                       "WHERE use_id = 'synthetic-sibling'") == _SONNET

    run_db(check, monkeypatch)


@pytest.mark.parametrize("use_id", ["consult", "manager.background", "gate"])
@pytest.mark.parametrize("entry", [api.impact, api.run])
@pytest.mark.parametrize("name", ["model_uses.set", "model_uses.clear"])
def test_independent_pin_write_requires_operator_at_both_api_entry_points(use_id, entry, name) -> None:
    arguments = {"use_id": use_id, "profile_id": _SONNET}
    with pytest.raises(OpError) as refused:
        asyncio.run(entry(None, _OP[name], arguments, _CLIENT, {}))
    assert refused.value.code is ErrorCode.FORBIDDEN
    assert refused.value.details == {"reason": "operator_only"}


@pytest.mark.parametrize("use_id", ["consult", "manager.background", "gate"])
@pytest.mark.parametrize("write", [model_use_settings.set_use, model_use_settings.clear_use])
def test_independent_pin_setting_service_requires_operator(use_id, write) -> None:
    args = (use_id, _SONNET) if write is model_use_settings.set_use else (use_id,)
    with pytest.raises(OpError) as refused:
        asyncio.run(write(*args))
    assert refused.value.details == {"reason": "operator_only"}


def test_generated_cli_routes_pin_list_and_clear_over_http(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    import httpx

    from looper.agents.http_server import AgentHTTPServer
    from looper.agents.ops.clients import ClientOps
    from looper.loopercli import build_parser, request_body

    async def check(pool) -> None:
        token = "synthetic-operator"
        server = AgentHTTPServer(port=0, operator_token=token, runtime_root=tmp_path, static_dir=tmp_path,
                                 web_adapter=SimpleNamespace(), task_router=SimpleNamespace(),
                                 supervisor=SimpleNamespace(), client_ops=ClientOps(SimpleNamespace()))
        await server.start()
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server._port}",
                                         headers={"Authorization": f"Bearer {token}"}) as client:
                document = (await client.get("/api/v1/openapi.json")).raise_for_status().json()
                parser = build_parser(document)

                async def call(*command):
                    args = parser.parse_args(["model-uses", *command])
                    operation = args._generated
                    response = await client.request(operation.method, operation.path, json=request_body(args, operation))
                    assert response.is_success, response.json()
                    return response.raise_for_status().json()["result"]

                pin = await call("set", "--use-id", "consult", "--profile-id", _SONNET)
                assert pin["use"]["override_profile_id"] == _SONNET
                listed = await call("list")
                assert next(row for row in listed["uses"] if row["id"] == "consult") == pin["use"]
                cleared = await call("clear", "--use-id", "consult")
                assert cleared["use"]["override_profile_id"] is None
        finally:
            await server.stop()

    run_db(check, monkeypatch)


def test_consult_refuses_a_candidate_without_fork_support(monkeypatch) -> None:
    async def check(pool) -> None:
        monkeypatch.setattr(adapter("claude-code"), "can_fork_consult", False)
        listed = next(row for row in (await _call("model_uses.list", {}))["uses"] if row["id"] == "consult")
        candidate = next(row for row in listed["compatible_profiles"] if row["profile_id"] == _SONNET)
        assert not candidate["compatible"] and candidate["reasons"] == ["consult_fork_unsupported"]
        refused = await _refused("model_uses.set", {"use_id": "consult", "profile_id": _SONNET})
        assert refused.details == {"reason": "incompatible_profile", "reasons": ["consult_fork_unsupported"]}
        assert await pool.fetchval("SELECT count(*) FROM model_use_profile_overrides") == 0

    run_db(check, monkeypatch)


def test_consult_pin_restricts_profile_deletion_and_a_deleted_candidate_cannot_be_saved(monkeypatch) -> None:
    from asyncpg import ForeignKeyViolationError

    from looper.db import profile_registry

    async def check(pool) -> None:
        profile_id = "synthetic-consult-deletion"
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "SELECT $1, $1, runtime_id, model_id FROM agent_profiles WHERE id = $2", profile_id, _SONNET)
        args = {"use_id": "consult", "profile_id": profile_id}
        await _call("model_uses.set", args)
        with pytest.raises(ForeignKeyViolationError):
            await profile_registry.delete_profile(profile_id)
        await _call("model_uses.clear", {"use_id": "consult"})
        check_compatible = model_use_settings._check_compatible

        async def deleted_before_write(use, profile_id):
            profile = await check_compatible(use, profile_id)
            assert await profile_registry.delete_profile(profile_id)
            return profile

        monkeypatch.setattr(model_use_settings, "_check_compatible", deleted_before_write)
        refused = await _refused("model_uses.set", args)
        assert refused.code is ErrorCode.NOT_FOUND and refused.details == {"reason": "unknown_profile"}
        assert await pool.fetchval("SELECT count(*) FROM model_use_profile_overrides") == 0

    run_db(check, monkeypatch)


def test_consult_pin_config_round_trip_and_client_refusal(monkeypatch) -> None:
    import json

    from looper.agents import config_transfer
    from looper.db import model_use_profiles, profile_registry

    async def check(pool) -> None:
        source_id = "synthetic-consult-transfer"
        name = "Synthetic portable consult"
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "SELECT $1, $2, runtime_id, model_id FROM agent_profiles WHERE id = $3", source_id, name, _SONNET)
        args = {"use_id": "consult", "profile_id": source_id}
        await _call("model_uses.set", args)
        async with pool.acquire() as conn:
            export = config_transfer.export_chunks(conn, include_projects=False, include_secrets=False)
            data = json.loads("".join([chunk async for chunk in export]))
            assert data["model_use_overrides"] == {"consult": name}
            await _call("model_uses.clear", {"use_id": "consult"})
            portable = {"format": data["format"], "model_use_overrides": data["model_use_overrides"]}
            client = await config_transfer.run_import(conn, portable, apply=True, client=True)
            assert any(change.code == "operator_only" for change in client.changes)
            assert await model_use_profiles.selected("consult") is None
            handoff = {"format": data["format"], "model_use_overrides": {"manager.handoff": name}}
            plan = await config_transfer.run_import(conn, handoff, apply=True)
            assert plan.writes == 0 and await model_use_profiles.selected("manager.handoff") is None
            assert await profile_registry.delete_profile(source_id)
            portable["profiles"] = [entry for entry in data["profiles"] if entry["name"] == name]
            preview = await config_transfer.run_import(conn, portable, apply=False)
            assert preview.writes == 2 and await model_use_profiles.selected("consult") is None
            applied = await config_transfer.run_import(conn, portable, apply=True)
            imported = await model_use_profiles.selected("consult")
            assert applied.writes == 2 and imported is not None and imported != source_id
            assert await conn.fetchval("SELECT name FROM agent_profiles WHERE id = $1", imported) == name
            await config_transfer.run_import(conn, {"format": data["format"]}, apply=True)
            assert await model_use_profiles.selected("consult") == imported

    run_db(check, monkeypatch)


def test_consult_pin_migration_leaves_an_upgraded_installation_inheriting(monkeypatch) -> None:
    from looper.db.connection import ensure_schema
    from looper.db.migrations import model_use_profile_overrides as migration

    async def check(pool) -> None:
        await _call("model_uses.set", {"use_id": "worker", "profile_id": _SONNET})
        async with pool.acquire() as conn:
            await conn.execute("DROP TABLE model_use_profile_overrides")
            await conn.execute("DELETE FROM schema_migrations WHERE name = $1", migration.name)
            assert await migration.pending(conn)
            await ensure_schema(conn)
            assert not await migration.pending(conn)
            assert await conn.fetchval("SELECT count(*) FROM model_use_profile_overrides") == 0
            assert await conn.fetchval("SELECT count(*) FROM schema_migrations WHERE name = $1", migration.name) == 1
        assert await _role_rows(pool) == [("worker", _SONNET)]

    run_db(check, monkeypatch, migrate=True)


def test_an_unknown_use_or_profile_is_refused_with_its_reason(monkeypatch) -> None:
    async def check(pool) -> None:
        unknown_use = await _refused("model_uses.set", {"use_id": "nope", "profile_id": _SONNET})
        assert unknown_use.code is ErrorCode.NOT_FOUND and unknown_use.details == {"reason": "unknown_use"}
        unknown_profile = await _refused("model_uses.set", {"use_id": "worker", "profile_id": "missing"})
        assert unknown_profile.code is ErrorCode.NOT_FOUND and unknown_profile.details == {"reason": "unknown_profile"}
        assert await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_an_incompatible_profile_is_refused_with_typed_reasons_and_nothing_is_written(monkeypatch) -> None:
    async def check(pool) -> None:
        codex = await _codex_profile(pool)
        # Every tool-less use, whichever of the processor's four purposes names it, refuses a runtime with no tool-less mode.
        for use_id in ("processor.extraction", "processor.subscription", "leads_check", "advisor", "memory_draft"):
            refused = await _refused("model_uses.set", {"use_id": use_id, "profile_id": codex})
            assert refused.code is ErrorCode.INVALID
            assert refused.details["reason"] == "incompatible_profile"
            assert "runtime_lacks_no_tools" in refused.details["reasons"]
        # The task Manager is Claude Code only.
        refused = await _refused("model_uses.set", {"use_id": "task_manager", "profile_id": codex})
        assert refused.details["reason"] == "incompatible_profile"
        assert "not_claude_code" in refused.details["reasons"]
        assert await _role_rows(pool) == []
        # A compatible profile still goes through for the same uses: processor.* writes a per-use pin, task_manager
        # writes its role layer.
        for use_id in ("processor.extraction", "task_manager"):
            assert (await _call("model_uses.set", {"use_id": use_id, "profile_id": _SONNET}))["status"] == "applied"
        assert await _role_rows(pool) == [("task_manager", _SONNET)]
        assert await pool.fetchval(
            "SELECT profile_id FROM model_use_profile_overrides WHERE use_id = 'processor.extraction'",
        ) == _SONNET

    run_db(check, monkeypatch)


def test_the_task_manager_role_default_is_set_and_cleared_through_the_same_operations(monkeypatch) -> None:
    async def check(pool) -> None:
        body = await _call("model_uses.set", {"use_id": "task_manager", "profile_id": _HAIKU})
        assert body["use"]["profile"]["profile_id"] == _HAIKU and body["use"]["layer"] == "role"
        settings = await load_agent_settings(AgentType.TASK_MANAGER, manager_session=False, wait=False)
        assert settings.profile.id == _HAIKU
        body = await _call("model_uses.clear", {"use_id": "task_manager"})
        assert body["use"]["layer"] == "builtin" and body["use"]["profile"]["profile_id"] != _HAIKU

    run_db(check, monkeypatch)


def test_the_list_answer_reports_whether_the_caller_is_the_operator(monkeypatch) -> None:
    """A non-operator viewer gets the same read-only list plus operator=false, so the UI locks on load."""
    async def check(pool) -> None:
        operator_view = await _call("model_uses.list", {})
        assert operator_view["operator"] is True
        client_view = await _call("model_uses.list", {}, _CLIENT)
        assert client_view["operator"] is False
        # The flag is the only difference: an API client still reads every registry row.
        assert [row["id"] for row in client_view["uses"]] == [use.id for use in REGISTRY]
        assert client_view["uses"] == operator_view["uses"]
        assert api_v1.validate_arguments(_OP["model_uses.list"].result, client_view) == client_view

    run_db(check, monkeypatch)


def test_outbound_check_still_needs_the_operator(monkeypatch) -> None:
    assert {use.id for use in REGISTRY if SideEffect.OPERATOR_ONLY in use.side_effects} == {
        "outbound_check", "consult", "manager.background", "gate", "chat_router",
    }

    async def check(pool) -> None:
        for name, arguments in (("model_uses.set", {"use_id": "outbound_check", "profile_id": _SONNET}),
                                ("model_uses.clear", {"use_id": "outbound_check"})):
            refused = await _refused(name, arguments, _CLIENT)
            assert refused.code is ErrorCode.FORBIDDEN and refused.details == {"reason": "operator_only"}
            # The refusal comes from the confirmation step too, before a client is asked to confirm.
            with pytest.raises(OpError):
                await api.impact(None, _OP[name], arguments, _CLIENT, {})
        assert await _role_rows(pool) == []
        assert (await _call("model_uses.set", {"use_id": "outbound_check", "profile_id": _HAIKU}))["status"] == "applied"
        assert await _role_rows(pool) == [("outbound_check", _HAIKU)]
        assert (await _call("model_uses.clear", {"use_id": "outbound_check"}))["status"] == "applied"
        # A client may change a use that is not operator-only.
        assert (await _call("model_uses.set", {"use_id": "worker", "profile_id": _SONNET}, _CLIENT))["status"] == "applied"

    run_db(check, monkeypatch)


def test_clear_leaves_a_use_without_a_default_unconfigured(monkeypatch) -> None:
    async def check(pool) -> None:
        before = {row["id"]: row for row in (await list_uses())["uses"]}["memory_retro"]
        assert before["no_default"] is False and before["problem"] is None
        assert before["profile"]["profile_id"] == _SONNET and before["layer"] == "builtin"
        set_body = await _call("model_uses.set", {"use_id": "memory_retro", "profile_id": _HAIKU})
        assert set_body["use"]["problem"] is None and set_body["use"]["layer"] == "role"
        assert set_body["use"]["profile"]["profile_id"] == _HAIKU
        cleared = await _call("model_uses.clear", {"use_id": "memory_retro"})
        assert cleared["use"]["layer"] == "builtin"
        assert cleared["use"]["problem"] is None
        assert cleared["use"]["profile"]["profile_id"] == _SONNET
        assert await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_a_change_that_invalidates_confirmed_subscriptions_needs_acknowledgement(monkeypatch) -> None:
    async def check(pool) -> None:
        await _confirmed_subscription(pool, "sub-global", output_kind="push")
        await _confirmed_subscription(pool, "sub-ext", output_kind="leads")
        await _confirmed_subscription(pool, "sub-pinned", output_kind="push")
        await pool.execute("INSERT INTO schedule_profile_overrides (schedule_id, role, profile_id) "
                           "VALUES ('sub-pinned', 'processor', $1)", _HAIKU)
        # Changing processor.subscription invalidates only the unpinned push subscription, not the extraction or schedule-pinned one.
        sub_args = {"use_id": "processor.subscription", "profile_id": _SONNET}
        waiting = await _call("model_uses.set", sub_args)
        assert waiting["status"] == "needs_acknowledgement" and waiting["affected_subscriptions"] == 1
        assert await pool.fetchval("SELECT count(*) FROM model_use_profile_overrides") == 0
        applied = await _call("model_uses.set", {**sub_args, "acknowledge_invalidation": True})
        assert applied["status"] == "applied" and applied["affected_subscriptions"] == 1
        assert await pool.fetchval(
            "SELECT profile_id FROM model_use_profile_overrides WHERE use_id = 'processor.subscription'",
        ) == _SONNET
        # The same profile again changes nothing, so nothing is invalidated and no acknowledgement is asked.
        again = await _call("model_uses.set", sub_args)
        assert again["status"] == "applied" and again["affected_subscriptions"] == 0
        # Changing processor.extraction independently invalidates only the confirmed extraction subscription.
        ext_args = {"use_id": "processor.extraction", "profile_id": _HAIKU}
        ext_waiting = await _call("model_uses.set", ext_args)
        assert ext_waiting["status"] == "needs_acknowledgement" and ext_waiting["affected_subscriptions"] == 1
        ext_applied = await _call("model_uses.set", {**ext_args, "acknowledge_invalidation": True})
        assert ext_applied["status"] == "applied" and ext_applied["affected_subscriptions"] == 1
        # processor.leads_backfill binds no confirmed subscription and pins independently without asking.
        backfill = await _call("model_uses.set", {"use_id": "processor.leads_backfill", "profile_id": _SONNET})
        assert backfill["status"] == "applied" and backfill["affected_subscriptions"] == 0
        # Clearing processor.subscription returns it to the inherited profile, invalidating its push confirmation.
        cleared = await _call("model_uses.clear", {"use_id": "processor.subscription"})
        assert cleared["status"] == "needs_acknowledgement" and cleared["affected_subscriptions"] == 1
        cleared = await _call("model_uses.clear", {"use_id": "processor.subscription", "acknowledge_invalidation": True})
        assert cleared["status"] == "applied"
        assert await pool.fetchval(
            "SELECT profile_id FROM model_use_profile_overrides WHERE use_id = 'processor.extraction'",
        ) == _HAIKU
        assert await pool.fetchval(
            "SELECT profile_id FROM model_use_profile_overrides WHERE use_id = 'processor.subscription'",
        ) is None

    run_db(check, monkeypatch)


def test_processor_uses_pin_independently_and_resolve_per_use_id(monkeypatch) -> None:
    async def check(pool) -> None:
        await _call("model_uses.set", {"use_id": "processor.subscription", "profile_id": _SONNET})
        await _call("model_uses.set", {"use_id": "processor.extraction", "profile_id": _HAIKU})
        listed = {row["id"]: row for row in (await list_uses())["uses"]}
        assert listed["processor.subscription"]["profile"]["profile_id"] == _SONNET
        assert listed["processor.extraction"]["profile"]["profile_id"] == _HAIKU
        assert listed["processor.intent_recognition"]["profile"]["profile_id"] == "agent-claude-code-opus"
        assert listed["processor.leads_backfill"]["profile"]["profile_id"] == "agent-claude-code-opus"
        sub_settings = await load_agent_settings(AgentType.PROCESSOR, wait=False, use_id="processor.subscription")
        ext_settings = await load_agent_settings(AgentType.PROCESSOR, wait=False, use_id="processor.extraction")
        intent_settings = await load_agent_settings(AgentType.PROCESSOR, wait=False, use_id="processor.intent_recognition")
        assert sub_settings.profile.id == _SONNET
        assert ext_settings.profile.id == _HAIKU
        assert intent_settings.profile.id == "agent-claude-code-opus"
        # Clearing one pin leaves sibling pins intact and falls back to the processor role layer.
        await agent_settings.update_role("processor", {"profile_id": _SONNET})
        await _call("model_uses.clear", {"use_id": "processor.subscription"})
        after_sub = await load_agent_settings(AgentType.PROCESSOR, wait=False, use_id="processor.subscription")
        after_ext = await load_agent_settings(AgentType.PROCESSOR, wait=False, use_id="processor.extraction")
        assert after_sub.profile.id == _SONNET  # falls back to processor role layer
        assert after_ext.profile.id == _HAIKU   # independent pin stays

    run_db(check, monkeypatch)


def test_background_model_is_refused_with_catalog_bound(monkeypatch) -> None:
    async def check(pool) -> None:
        for op in ("model_uses.set", "model_uses.clear"):
            args = {"use_id": "background_model", **({"profile_id": _SONNET} if op == "model_uses.set" else {})}
            refused = await _refused(op, args)
            assert refused.code is ErrorCode.INVALID
            assert refused.details == {"reason": "catalog_bound"}

    run_db(check, monkeypatch)


def test_the_leads_check_counts_only_extractions_that_check_items(monkeypatch) -> None:
    async def check(pool) -> None:
        await _confirmed_subscription(pool, "sub-plain")
        arguments = {"use_id": "leads_check", "profile_id": _SONNET}
        assert (await _call("model_uses.set", arguments))["status"] == "applied"
        assert await _role_rows(pool) == [("leads_check", _SONNET)]
        await _call("model_uses.clear", {"use_id": "leads_check"})
        await _confirmed_subscription(pool, "sub-checked", check_items=True)
        waiting = await _call("model_uses.set", arguments)
        assert waiting["status"] == "needs_acknowledgement" and waiting["affected_subscriptions"] == 1
        assert await _role_rows(pool) == []

    run_db(check, monkeypatch)


def test_a_use_with_no_subscription_binding_never_asks(monkeypatch) -> None:
    async def check(pool) -> None:
        await _confirmed_subscription(pool, "sub-any")
        for use in REGISTRY:
            if use.follows is None and SideEffect.INVALIDATES_SUBSCRIPTIONS not in use.side_effects:
                assert await model_use_settings.affected_subscriptions(use.role, None) == 0, use.id

    run_db(check, monkeypatch)


def test_a_shared_default_saves_with_warning_when_a_no_tools_use_inheriting_it_cannot_run(monkeypatch) -> None:
    async def check(pool) -> None:
        codex = await _codex_profile(pool)
        view = await agent_settings.update_system({"profile_id": codex})
        assert await pool.fetchval("SELECT profile_id FROM agent_setting_layers WHERE scope = 'system'") == codex
        assert len(view.get("warnings") or []) == 1
        assert view["warnings"][0]["reason"] == agent_settings.DEFAULT_CANNOT_RUN_USES_REASON
        assert "processor.subscription" in view["warnings"][0]["message"]
        # The v1 operation answers the same non-blocking warning, typed.
        from looper.agents.v1_domains import global_settings
        operation = next(op for op in global_settings.OPERATIONS if op.operation_id == "agent_settings.update_system")
        result = await global_settings.run(None, operation, {"values": {"profile_id": codex}}, api_v1.OPERATOR, {})
        api_v1.validate_arguments(operation.result, result)
        assert result["warnings"][0]["reason"] == agent_settings.DEFAULT_CANNOT_RUN_USES_REASON
        # Pinning only one processor use leaves the other three inheriting the shared default; setting the processor
        # role layer (or all four pins) shadows the default so no warning returns.
        await _call("model_uses.set", {"use_id": "processor.extraction", "profile_id": _SONNET})
        partial = await agent_settings.update_system({"profile_id": codex})
        assert "processor.extraction" not in partial["warnings"][0]["message"]
        assert "processor.subscription" in partial["warnings"][0]["message"]
        await agent_settings.update_role("processor", {"profile_id": _SONNET})
        clean = await agent_settings.update_system({"profile_id": codex})
        assert "warnings" not in clean
        assert await pool.fetchval("SELECT profile_id FROM agent_setting_layers WHERE scope = 'system'") == codex

    run_db(check, monkeypatch)


def test_a_shared_default_that_every_use_can_run_is_saved(monkeypatch) -> None:
    async def check(pool) -> None:
        await agent_settings.update_system({"profile_id": _SONNET})
        assert await pool.fetchval("SELECT profile_id FROM agent_setting_layers WHERE scope = 'system'") == _SONNET

    run_db(check, monkeypatch)


def test_with_no_setting_every_use_resolves_as_it_did_before(monkeypatch) -> None:
    """Section 3.4 test four: this change adds writes only, so a database nothing wrote to resolves as before."""
    async def check(pool) -> None:
        assert await pool.fetchval("SELECT count(*) FROM agent_setting_layers") == 0
        body = await list_uses()
        for use in REGISTRY:
            row = next(item for item in body["uses"] if item["id"] == use.id)
            settings = await load_agent_settings(use.role, manager_session=False, manager_id="manager", wait=False)
            assert row["layer"] == "builtin"
            assert (row["profile"]["name"], row["profile"]["model"]) == (settings.profile.name, settings.profile.model)
        # A set followed by a clear leaves the layers as they were.
        for use_id in ("worker", "explorer", "task_manager", "processor.extraction"):
            await _call("model_uses.set", {"use_id": use_id, "profile_id": _SONNET, "acknowledge_invalidation": True})
            await _call("model_uses.clear", {"use_id": use_id, "acknowledge_invalidation": True})
        assert await pool.fetchval("SELECT count(*) FROM agent_setting_layers") == 0
        assert await agent_setting_layers.list_layers(None) == []

    run_db(check, monkeypatch)


def test_the_manager_use_warns_but_saves_when_its_runtime_cannot_run_restricted_sessions(
        monkeypatch) -> None:
    from looper.agents import session_routing
    from looper.agents.v1_domains import global_settings

    async def check(pool) -> None:
        codex = await _codex_profile(pool)
        monkeypatch.setattr(session_routing, "_routing_enabled", True)
        # model_uses.set entry point: applied, never refused, with a typed warning.
        body = await _call("model_uses.set", {"use_id": "manager", "profile_id": codex})
        assert body["status"] == "applied" and body["affected_subscriptions"] == 0
        assert body["warnings"][0]["reason"] == "restricted_sessions_unsupported"
        assert body["warnings"][0]["fixes"] and all(body["warnings"][0]["fixes"])
        assert api_v1.validate_arguments(_OP["model_uses.set"].result, body) == body
        # The returned use row carries the same conditional requirement and typed problem.
        assert Requirement.PLATFORM_TOOLS.value in body["use"]["requires"]
        assert "restricted_sessions_unsupported" in body["use"]["problem"]
        assert await _role_rows(pool) == [("manager", codex)]  # the explicit choice was stored
        # agent_settings.update_role is the same state's other entry point: it warns too.
        view = await agent_settings.update_role("manager", {"profile_id": codex})
        assert view["warnings"][0]["reason"] == "restricted_sessions_unsupported"
        assert api_v1.validate_arguments(global_settings.AGENT_SETTINGS, view) == view
        # A non-manager role never gets this warning on the same switch.
        worker_view = await agent_settings.update_role("worker", {"profile_id": _SONNET})
        assert "warnings" not in worker_view
        # A runtime that declares the mode: no warning on either entry point.
        clean = await _call("model_uses.set", {"use_id": "manager", "profile_id": _SONNET})
        assert "warnings" not in clean and Requirement.PLATFORM_TOOLS.value not in clean["use"]["requires"]
        # Routing off again: the same codex profile saves with no warning and no conditional mark.
        monkeypatch.setattr(session_routing, "_routing_enabled", False)
        quiet = await _call("model_uses.set", {"use_id": "manager", "profile_id": codex})
        assert "warnings" not in quiet
        assert Requirement.PLATFORM_TOOLS.value not in quiet["use"]["requires"] and quiet["use"]["problem"] is None
        # Clearing falls back to the built-in claude-code profile: no warning while routing is on either.
        monkeypatch.setattr(session_routing, "_routing_enabled", True)
        cleared = await _call("model_uses.clear", {"use_id": "manager"})
        assert "warnings" not in cleared

    run_db(check, monkeypatch)


def test_agy_profile_supports_only_worker_and_reviewer(monkeypatch, tmp_path):
    from fake_claude import fake_claude

    from looper import loopercli
    from looper.agents import profile_registry
    from looper.agents.runtimes import instructions
    from tests.test_profile_registry_db import _ok, _registry

    executable = fake_claude(tmp_path / "agy", """
import sys
assert sys.argv[1] == "--version"
print("1.5.25")
""")
    monkeypatch.setattr(instructions, "_runtime_root", tmp_path / "runtime")
    monkeypatch.setattr(adapter("agy"), "default_executable", str(executable))
    monkeypatch.setattr("looper.agents.runtimes.agy.DEFAULT_EXECUTABLE", str(executable))

    expected = {
        "manager": ["runtime_lacks_resident_session", "runtime_lacks_resume"],
        "manager.background": ["runtime_lacks_resident_session", "runtime_lacks_resume", "read_only_not_enforced"],
        "manager.handoff": ["runtime_lacks_resident_session", "runtime_lacks_resume"],
        "background_model": ["runtime_lacks_resident_session", "runtime_lacks_resume"],
        "planner": ["runtime_lacks_resident_session", "runtime_lacks_resume"],
        "gate": ["runtime_lacks_resident_session", "runtime_lacks_resume", "read_only_not_enforced"],
        "consult": ["read_only_not_enforced", "consult_fork_unsupported"],
        "explorer": ["read_only_not_enforced"],
        "task_manager": ["runtime_lacks_resident_session", "runtime_lacks_resume", "not_claude_code"],
        **{key: ["runtime_lacks_no_tools"] for key in (
            "processor.subscription", "processor.extraction", "processor.intent_recognition",
            "processor.leads_backfill", "leads_check", "advisor", "advice_check",
            "outbound_check", "memory_draft", "memory_retro", "chat_router")},
    }

    async def check(pool):
        await profile_registry._detect(adapter("agy"))
        registry = await _registry()
        provider = next(row for row in registry["providers"] if row["provider_id"] == "prov-agy-login")
        assert (provider["builtin"], provider["vendor_type"], provider["auth"], provider["oauth_runtime_type"]) == (
            True, "agy-login", "oauth", "agy")
        assert provider["login"]["state"] == "unknown"
        assert next(row for row in registry["runtimes"] if row["runtime_id"] == "rt-agy")["version"] == "1.5.25"
        assert provider["suggested_models"] == []
        assert not [row for row in registry["models"] if row["provider_id"] == provider["provider_id"]]
        parser = loopercli.build_parser(api_v1.document())
        args = parser.parse_args([
            "models", "create", "--provider", provider["provider_id"],
            "--name", "operator-selected-model", "--protocol", "openai-responses",
        ])
        operation = args._generated
        assert operation.path == "/api/v1/ops/models/create"
        model = (await _ok(operation.method, operation.path, loopercli.request_body(args, operation)))["model"]
        assert all(price["source"] == "unknown" for price in model["prices"].values())
        # Isolate runtime compatibility from the extra refusal for unpriced capped uses.
        from looper.agents.profile_registry import PRICE_FIELDS
        await pool.execute("UPDATE llm_models SET " + ", ".join(f"{field} = 1" for field in PRICE_FIELDS)
                           + " WHERE id = $1", model["model_id"])
        args = parser.parse_args([
            "profiles", "create", "--name", "Agy run", "--runtime-id", "rt-agy", "--model-id", model["model_id"],
        ])
        operation = args._generated
        assert operation.path == "/api/v1/profiles/create"
        profile = (await _ok(operation.method, operation.path, loopercli.request_body(args, operation)))["profile"]
        assert set(profile["roles"]) == {"worker", "reviewer"}
        profile_id = profile["profile_id"]
        for use in REGISTRY:
            if use.id in ("worker", "reviewer"):
                outcome = await _call("model_uses.set", {"use_id": use.id, "profile_id": profile_id})
                assert outcome["status"] == "applied"
            elif use.follows is None or use.id in {"manager.background", "gate"}:
                refused = await _refused("model_uses.set", {"use_id": use.id, "profile_id": profile_id})
                assert refused.details["reasons"] == expected[use.id]
        listed = {row["id"]: row for row in (await list_uses())["uses"]}
        assert set(listed) == set(expected) | {"worker", "reviewer"}
        for use_id, row in listed.items():
            option = next(p for p in row["compatible_profiles"] if p["profile_id"] == profile_id)
            assert option["reasons"] == expected.get(use_id, []), use_id
            assert option["compatible"] == (use_id not in expected)
        assert await _role_rows(pool) == [("reviewer", profile_id), ("worker", profile_id)]

    run_db(check, monkeypatch)


@pytest.mark.parametrize(("use_id", "parent_use", "parent_role"), [
    ("manager.background", "manager", "manager"),
    ("gate", "planner", "planner"),
])
def test_background_and_gate_pin_inherited_or_alt_profile_and_clear_independently(
    use_id: str, parent_use: str, parent_role: str, monkeypatch,
) -> None:
    async def check(pool) -> None:
        other_use = "gate" if use_id == "manager.background" else "manager.background"
        before = {row["id"]: row for row in (await _call("model_uses.list", {}))["uses"]}
        row = before[use_id]
        assert row["setting_scope"] == "use" and row["follows"] == parent_use
        assert row["override_profile_id"] is None and row["requires_source_binding"] is False
        inherited_id = row["profile"]["profile_id"]
        # Pinning the exact inherited profile marks override_profile_id without touching role layers.
        pinned = await _call("model_uses.set", {"use_id": use_id, "profile_id": inherited_id})
        assert pinned["status"] == "applied" and pinned["affected_subscriptions"] == 0
        assert pinned["use"]["override_profile_id"] == inherited_id
        assert api_v1.validate_arguments(_OP["model_uses.set"].result, pinned) == pinned
        assert await _role_rows(pool) == []
        # Changing the parent role leaves the pinned use on its pinned profile and leaves sibling/processor untouched.
        await _call("model_uses.set", {"use_id": parent_use, "profile_id": _SONNET})
        after = {r["id"]: r for r in (await list_uses())["uses"]}
        assert after[use_id]["profile"]["profile_id"] == inherited_id
        assert after[use_id]["override_profile_id"] == inherited_id
        assert after[other_use]["override_profile_id"] is None
        assert after["processor.subscription"] == before["processor.subscription"]
        assert await _role_rows(pool) == [(parent_role, _SONNET)]
        # Replacing and clearing twice (idempotent) leaves sibling pins untouched and restores live follow.
        await _call("model_uses.set", {"use_id": other_use, "profile_id": _HAIKU})
        for _ in range(2):
            cleared = await _call("model_uses.clear", {"use_id": use_id})
            assert cleared["status"] == "applied" and cleared["use"]["override_profile_id"] is None
            assert cleared["use"]["profile"]["profile_id"] == _SONNET
            assert await pool.fetchval(
                "SELECT profile_id FROM model_use_profile_overrides WHERE use_id = $1", other_use,
            ) == _HAIKU
            assert await pool.fetchval(
                "SELECT count(*) FROM model_use_profile_overrides WHERE use_id = $1", use_id,
            ) == 0

    run_db(check, monkeypatch)


def test_background_and_gate_refuse_non_enforcing_read_only_runtimes_at_save_and_launch(monkeypatch) -> None:
    """Every CHECK-mode runtime in the catalogue is refused at save and launch with read_only_not_enforced."""
    from looper.agents import model_use_override
    from looper.agents.runtimes import ADAPTERS, Capability, ReadOnly

    async def check(pool) -> None:
        # Insert one valid-binding profile per runtime class whose read_only_for is ReadOnly.CHECK (including degraded OMP).
        await pool.execute(
            "INSERT INTO llm_providers (id, name, vendor_type, auth) VALUES "
            "('prov-ro-api', 'Synthetic RO API Provider', 'custom', 'api_key') "
            "ON CONFLICT (id) DO NOTHING"
        )
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) VALUES "
            "('prov-ro-api', 'openai-responses', 'https://example.invalid') "
            "ON CONFLICT (provider_id, protocol) DO NOTHING"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
            "('model-ro-api', 'prov-ro-api', 'synthetic-ro-model', 'openai-responses') "
            "ON CONFLICT (id) DO NOTHING"
        )
        await pool.execute(
            "INSERT INTO llm_provider_secrets (provider_id, api_key) VALUES ('prov-ro-api', 'synthetic-key') "
            "ON CONFLICT (provider_id) DO NOTHING"
        )
        oauth_models: dict[str, str] = {}
        for rt_type, vendor in (("cursor-agent", "cursor-login"), ("acp", "acp-command")):
            prov_id = f"prov-ro-{rt_type}"
            model_id = f"model-ro-{rt_type}"
            await pool.execute(
                "INSERT INTO llm_providers (id, name, vendor_type, auth, oauth_runtime_type) VALUES "
                "($1, $1, $2, 'oauth', $3) ON CONFLICT (id) DO NOTHING",
                prov_id, vendor, rt_type,
            )
            await pool.execute(
                "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url, use_runtime_default) VALUES "
                "($1, 'openai-responses', '', false) ON CONFLICT (provider_id, protocol) DO NOTHING",
                prov_id,
            )
            await pool.execute(
                "INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
                "($1, $2, 'synthetic-oauth-model', 'openai-responses') ON CONFLICT (id) DO NOTHING",
                model_id, prov_id,
            )
            oauth_models[rt_type] = model_id

        cases: list[tuple[str, str, list[str], str]] = []
        for rt_type, rt_adapter in sorted(ADAPTERS.items()):
            model_id = oauth_models.get(rt_type, "model-ro-api")
            if rt_adapter.read_only_for(rt_adapter.capabilities) is ReadOnly.CHECK:
                cases.append((rt_type, rt_type, [c.value for c in rt_adapter.capabilities], model_id))
            degraded = rt_adapter.capabilities - {Capability.READ_TOOLS}
            if rt_adapter.read_only_for(rt_adapter.capabilities) is not ReadOnly.CHECK and (
                rt_adapter.read_only_for(degraded) is ReadOnly.CHECK
            ):
                cases.append((f"{rt_type}-no-read-tools", rt_type, [c.value for c in degraded], model_id))
        assert {"acp", "api", "cursor-agent", "omp-no-read-tools"} <= {label for label, _, _, _ in cases}

        for label, rt_type, caps, model_id in cases:
            rt_id = f"rt-check-{label}"
            prof_id = f"prof-check-{label}"
            await pool.execute(
                "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) VALUES ($1, $1, $2, 'native', $3)",
                rt_id, rt_type, caps,
            )
            await pool.execute(
                "INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES ($1, $1, $2, $3)",
                prof_id, rt_id, model_id,
            )
            for use_id, role in (("manager.background", AgentType.MANAGER), ("gate", AgentType.PLANNER)):
                refused = await _refused("model_uses.set", {"use_id": use_id, "profile_id": prof_id})
                assert refused.code is ErrorCode.INVALID, (label, use_id)
                assert refused.details["reason"] == "incompatible_profile", (label, use_id)
                assert "read_only_not_enforced" in refused.details["reasons"], (label, use_id, refused.details)
                assert await pool.fetchval("SELECT count(*) FROM model_use_profile_overrides") == 0
                # Simulate post-save downgrade by inserting directly and verifying launch re-check refuses.
                await pool.execute(
                    "INSERT INTO model_use_profile_overrides (use_id, profile_id) VALUES ($1, $2)",
                    use_id, prof_id,
                )
                try:
                    with pytest.raises(model_use_override.OverrideUnavailable) as unavail:
                        await model_use_override.load_override_settings(
                            use_id, role, manager_id="manager" if role is AgentType.MANAGER else None,
                        )
                    assert "read_only_not_enforced" in unavail.value.reasons, (label, use_id, unavail.value.reasons)
                finally:
                    await pool.execute("DELETE FROM model_use_profile_overrides WHERE use_id = $1", use_id)

    run_db(check, monkeypatch)


def test_per_use_pin_profile_deletion_precheck_and_used_by(monkeypatch) -> None:
    """Profile deletion pre-check names referencing model uses; empty overrides omit model_uses from used_by."""
    from asyncpg import ForeignKeyViolationError

    from looper.agents import profile_registry
    from looper.db import profile_registry as db_profiles

    async def check(pool) -> None:
        prof_id = "synthetic-bg-delete-guard"
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "SELECT $1, $1, runtime_id, model_id FROM agent_profiles WHERE id = $2", prof_id, _SONNET,
        )
        # Unset: used_by has no model_uses key (byte-identical to empty installation).
        before_used = (await db_profiles.profile_usage(prof_id)).get(prof_id, {})
        assert "model_uses" not in before_used
        await _call("model_uses.set", {"use_id": "manager.background", "profile_id": prof_id})
        used = (await db_profiles.profile_usage(prof_id))[prof_id]
        assert used["model_uses"] == ["manager.background"]
        with pytest.raises(profile_registry.RegistryConflict, match="manager.background"):
            await profile_registry.delete_profile(prof_id)
        with pytest.raises(ForeignKeyViolationError):
            await db_profiles.delete_profile(prof_id)
        await _call("model_uses.clear", {"use_id": "manager.background"})
        after_used = (await db_profiles.profile_usage(prof_id)).get(prof_id, {})
        assert "model_uses" not in after_used
        await profile_registry.delete_profile(prof_id)

    run_db(check, monkeypatch)


def test_background_and_gate_config_transfer_round_trip_and_refusals(monkeypatch) -> None:
    """Top-level model_use_overrides exports/imports background and gate pins and skips invalid or non-enforcing ones."""
    import json

    from looper.agents import config_transfer
    from looper.db import model_use_profiles

    async def check(pool) -> None:
        async with pool.acquire() as conn:
            empty = json.loads("".join([chunk async for chunk in config_transfer.export_chunks(
                conn, include_projects=False, include_secrets=False)]))
            assert "model_use_overrides" not in empty
            await _call("model_uses.set", {"use_id": "manager.background", "profile_id": _SONNET})
            await _call("model_uses.set", {"use_id": "gate", "profile_id": _HAIKU})
            exported = json.loads("".join([chunk async for chunk in config_transfer.export_chunks(
                conn, include_projects=False, include_secrets=False)]))
            assert exported["model_use_overrides"] == {
                "gate": "claude-code/haiku-5-5",
                "manager.background": "claude-code/sonnet-5-5",
            }
            await _call("model_uses.clear", {"use_id": "manager.background"})
            await _call("model_uses.clear", {"use_id": "gate"})
            portable = {"format": exported["format"], "model_use_overrides": exported["model_use_overrides"]}
            client_plan = await config_transfer.run_import(conn, portable, apply=True, client=True)
            client_rows = {c.key: c.code for c in client_plan.changes if c.section == "model_use_overrides"}
            assert client_rows == {"gate": "operator_only", "manager.background": "operator_only"}
            assert await model_use_profiles.selections(conn=conn) == {}
            preview = await config_transfer.run_import(conn, portable, apply=False)
            assert preview.writes == 2 and await model_use_profiles.selections(conn=conn) == {}
            applied = await config_transfer.run_import(conn, portable, apply=True)
            assert applied.writes == 2
            assert await model_use_profiles.selections(conn=conn) == {
                "gate": _HAIKU,
                "manager.background": _SONNET,
            }
            # Omitting model_use_overrides preserves existing pins.
            await config_transfer.run_import(conn, {"format": exported["format"]}, apply=True)
            assert await model_use_profiles.selections(conn=conn) == {
                "gate": _HAIKU,
                "manager.background": _SONNET,
            }
            # Non-enforcing runtime (cursor-agent) is refused on import with read_only_not_enforced.
            await pool.execute(
                "INSERT INTO llm_providers (id, name, vendor_type, auth, oauth_runtime_type) VALUES "
                "('prov-import-ca', 'Import CA Provider', 'cursor-login', 'oauth', 'cursor-agent')"
            )
            await pool.execute(
                "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url, use_runtime_default) VALUES "
                "('prov-import-ca', 'openai-responses', '', false)"
            )
            await pool.execute(
                "INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
                "('model-import-ca', 'prov-import-ca', 'ca-model', 'openai-responses')"
            )
            await pool.execute(
                "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) VALUES "
                "('rt-import-ca', 'Import Cursor', 'cursor-agent', 'native', '{resident_session,resume}')"
            )
            await pool.execute(
                "INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
                "('prof-import-ca', 'Import Cursor Profile', 'rt-import-ca', 'model-import-ca')"
            )
            bad = {
                "format": exported["format"],
                "model_use_overrides": {
                    "manager.background": "Import Cursor Profile",
                    "gate": "Import Cursor Profile",
                    "manager.handoff": "claude-code/sonnet-5-5",
                },
            }
            bad_plan = await config_transfer.run_import(conn, bad, apply=True)
            by_key = {c.key: c for c in bad_plan.changes if c.section == "model_use_overrides"}
            assert by_key["manager.background"].code == "incompatible_profile"
            assert by_key["manager.background"].reasons == ("read_only_not_enforced",)
            assert "read_only_not_enforced" in (by_key["manager.background"].reason or "")
            assert by_key["gate"].code == "incompatible_profile"
            assert by_key["gate"].reasons == ("read_only_not_enforced",)
            assert "read_only_not_enforced" in (by_key["gate"].reason or "")
            view_by_key = {
                c["key"]: c for c in bad_plan.view()["changes"] if c["section"] == "model_use_overrides"
            }
            assert view_by_key["manager.background"]["reasons"] == ["read_only_not_enforced"]
            assert view_by_key["gate"]["reasons"] == ["read_only_not_enforced"]
            from looper.agents import api_v1

            api_v1.validate_arguments(api_v1._PLAN, bad_plan.view())
            assert by_key["manager.handoff"].action is config_transfer.Action.SKIPPED
            # Existing valid pins remain untouched.
            assert await model_use_profiles.selections(conn=conn) == {
                "gate": _HAIKU,
                "manager.background": _SONNET,
            }

    run_db(check, monkeypatch)


def test_background_and_gate_refuse_dsh_cli_at_save_import_and_launch(monkeypatch) -> None:
    """DSH in CLI mode is refused with side_run_unsupported at save, config import, and launch re-check."""
    from looper.agents import config_transfer, model_use_override
    from looper.agents.agent_settings import AgentType
    from looper.agents.runtimes import ADAPTERS
    from looper.agents.runtimes.dsh import DshRuntime

    async def check(pool) -> None:
        cli_dsh = DshRuntime()
        monkeypatch.setitem(ADAPTERS, "dsh", cli_dsh)
        await pool.execute(
            "INSERT INTO llm_providers (id, name, vendor_type, auth) VALUES "
            "('prov-dsh-cli', 'DSH CLI Provider', 'custom', 'api_key')"
        )
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url, use_runtime_default) VALUES "
            "('prov-dsh-cli', 'anthropic-messages', 'https://example.invalid/v1', false)"
        )
        await pool.execute(
            "INSERT INTO llm_provider_secrets (provider_id, api_key) VALUES ('prov-dsh-cli', 'synthetic-key')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
            "('model-dsh-cli', 'prov-dsh-cli', 'deepseek-v4-pro', 'anthropic-messages')"
        )
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) VALUES "
            "('rt-dsh-cli', 'DSH CLI', 'dsh', 'native', '{run,mcp,resident_session,resume,no_tools}')"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
            "('prof-dsh-cli', 'DSH CLI Profile', 'rt-dsh-cli', 'model-dsh-cli')"
        )

        for use_id, role in (("manager.background", AgentType.MANAGER), ("gate", AgentType.PLANNER)):
            refused = await _refused("model_uses.set", {"use_id": use_id, "profile_id": "prof-dsh-cli"})
            assert refused.code is ErrorCode.INVALID, use_id
            assert refused.details == {"reason": "incompatible_profile", "reasons": ["side_run_unsupported"]}, use_id
            assert await pool.fetchval("SELECT count(*) FROM model_use_profile_overrides") == 0

            async with pool.acquire() as conn:
                plan = await config_transfer.run_import(
                    conn,
                    {"format": config_transfer.FORMAT, "model_use_overrides": {use_id: "DSH CLI Profile"}},
                    apply=True,
                )
            row = next(c for c in plan.changes if c.section == "model_use_overrides" and c.key == use_id)
            assert row.action is config_transfer.Action.SKIPPED
            assert row.code == "incompatible_profile"
            assert row.reasons == ("side_run_unsupported",)
            assert await pool.fetchval("SELECT count(*) FROM model_use_profile_overrides") == 0

            await pool.execute(
                "INSERT INTO model_use_profile_overrides (use_id, profile_id) VALUES ($1, $2)",
                use_id, "prof-dsh-cli",
            )
            try:
                with pytest.raises(model_use_override.OverrideUnavailable) as unavail:
                    await model_use_override.load_override_settings(
                        use_id, role, manager_id="manager" if role is AgentType.MANAGER else None,
                    )
                assert unavail.value.reason == "side_run_unsupported"
                assert unavail.value.reasons == ("side_run_unsupported",)
            finally:
                await pool.execute("DELETE FROM model_use_profile_overrides WHERE use_id = $1", use_id)

    run_db(check, monkeypatch)
