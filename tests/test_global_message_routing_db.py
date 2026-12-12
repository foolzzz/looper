"""Database-backed tests for Global Message Routing Phase 1: migration, v1 API, CLI, simulate & scope intersection."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper import loopercli
from looper.agents import api_v1, chat_scopes, managers_api
from looper.agents.channels import chat_routing
from looper.agents.channels.registry import ChannelRegistry
from looper.agents.chat_router_role import RouterAction, RouterVerdict
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address
from looper.agents.ops import ErrorCode, OpError
from looper.agents.tiers.manager_routing import SessionRouter
from looper.agents.v1_domains import global_routing as v1_global_routing
from looper.agents.v1_domains import managers as v1_managers
from looper.db import bridge_upgrade, chat_admissions, connection, migrations
from looper.db.migrations import global_message_routing as gmr_migration
from tests.bridge_schema_support import structure
from tests.db_support import DSN, fresh_connection, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

LARK_BOT = "channel-lark_bot-401"
TELEGRAM_BOT = "channel-telegram-402"
CHAT_ID = "oc_global01"


def test_global_message_routing_migration_fresh_vs_upgrade_and_rollback(monkeypatch) -> None:
    async def check() -> None:
        async with fresh_connection() as upgraded, fresh_connection() as fresh:
            registry = connection._MIGRATIONS
            before_gmr = tuple(m for m in registry if m.name != gmr_migration.name)
            with monkeypatch.context() as patch:
                patch.setattr(connection, "_MIGRATIONS", before_gmr)
                patch.setattr(connection, "_PENDING_MIGRATIONS", migrations.pending_migrations(before_gmr))
                patch.setattr(connection, "_ONLINE_STEPS", migrations.online_steps(before_gmr))
                await connection.ensure_schema(upgraded)
                assert not await connection.schema_change_pending(upgraded)

            # Pre-upgrade data: default manager + scenario manager + channel_configs
            await upgraded.execute(
                "INSERT INTO managers (id, name, system_prompt) VALUES ('manager-ops', 'Ops', 'Handle ops')"
            )
            await upgraded.execute(
                "INSERT INTO channel_configs (channel_id, channel_type, display_name, enabled, config, manager_id) "
                "VALUES ('channel-lark_bot', 'lark_bot', 'Lark', false, '{}', 'manager')"
            )
            assert await connection.schema_change_pending(upgraded)

            await connection.ensure_schema(upgraded)
            await connection.ensure_schema(fresh)

            # Schema structure matches byte-for-byte between upgraded and fresh DBs.
            assert await structure(upgraded) == await structure(fresh)
            assert not await connection.schema_change_pending(upgraded)

            # Default 'manager' backfilled to routing_mode='global' on BOTH upgraded and fresh DBs;
            # scenario manager stays 'explicit_only' / 'operator_only'.
            assert await upgraded.fetchval("SELECT routing_mode FROM managers WHERE id = 'manager'") == "global"
            assert await fresh.fetchval("SELECT routing_mode FROM managers WHERE id = 'manager'") == "global"
            ops_row = await upgraded.fetchrow(
                "SELECT routing_mode, access_scope, default_scope_id, routing_priority FROM managers WHERE id = 'manager-ops'"
            )
            assert dict(ops_row) == {
                "routing_mode": "explicit_only",
                "access_scope": "operator_only",
                "default_scope_id": None,
                "routing_priority": 100,
            }

            # channel_chat_admissions must NOT have a manager_id column!
            cols = {
                r["column_name"]
                for r in await upgraded.fetch(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = 'channel_chat_admissions'"
                )
            }
            assert "manager_id" not in cols
            assert {
                "channel_id",
                "chat_id",
                "admit_mode",
                "sender_policy",
                "allowed_senders",
                "scope_cap_id",
                "ambient_min_conf",
                "ambient_rate_limit",
                "updated_at",
            } <= cols

            # DB CHECK constraint rejects default_scope_id in ('full', 'legacy').
            with pytest.raises(asyncpg.CheckViolationError):
                await upgraded.execute("UPDATE managers SET default_scope_id = 'full' WHERE id = 'manager-ops'")
            with pytest.raises(asyncpg.CheckViolationError):
                await upgraded.execute("UPDATE managers SET default_scope_id = 'legacy' WHERE id = 'manager-ops'")

            # rollback_ddl cleanly reverts the migration.
            await upgraded.execute(gmr_migration.rollback_ddl)
            await upgraded.execute("DELETE FROM schema_migrations WHERE name = $1", gmr_migration.name)
            assert await upgraded.fetchval("SELECT to_regclass('channel_chat_admissions') IS NULL")
            assert await connection.schema_change_pending(upgraded)

    asyncio.run(check())


async def _seed_routing(pool) -> None:
    await pool.execute("""
        INSERT INTO managers (id, name, system_prompt, tools, routing_aliases, routing_hint,
                              routing_mode, access_scope, default_scope_id, routing_priority) VALUES
          ('manager-ops', 'Ops', 'Ops specialist.', 'tasks', ARRAY['ops'], 'Incidents and logs',
           'global', 'all_admitted', 'task_reader', 50),
          ('manager-review', 'Reviewer', 'Code reviewer.', 'tasks', ARRAY['review'], 'PR review',
           'explicit_only', 'all_admitted', 'chat_only', 60);
        INSERT INTO channel_configs (channel_id, channel_type, display_name, enabled, config, manager_id,
                                     routing_mode, default_admit_mode) VALUES
          ('channel-lark_bot-401', 'lark_bot', 'Team Bot', false, '{"operator_sender_id":"ou_operator"}', 'manager',
           'global_router', 'mention_only'),
          ('channel-telegram-402', 'telegram', 'TG Bot', false, '{"operator_sender_id":"100"}', 'manager',
           'global_router', 'mention_only');
    """)


def test_v1_admissions_crud_confirmations_and_routing_simulate_db(monkeypatch) -> None:
    async def run(pool) -> None:
        await _seed_routing(pool)
        registry = ChannelRegistry(bus=AsyncMock())
        registry.bindings_changed(LARK_BOT, await chat_routing.load_snapshot(LARK_BOT, pool=pool))
        registry.bindings_changed(TELEGRAM_BOT, await chat_routing.load_snapshot(TELEGRAM_BOT, pool=pool))
        server = SimpleNamespace(_channels=registry)
        operator = SimpleNamespace(kind="operator")

        op_list = next(o for o in v1_global_routing.OPERATIONS if o.operation_id == "channel_chat_admissions.list")
        op_put = next(o for o in v1_global_routing.OPERATIONS if o.operation_id == "channel_chat_admissions.put")
        op_del = next(o for o in v1_global_routing.OPERATIONS if o.operation_id == "channel_chat_admissions.delete")
        op_sim = next(o for o in v1_global_routing.OPERATIONS if o.operation_id == "routing.simulate")

        # All 4 operations are operator-only.
        for op in (op_list, op_put, op_del, op_sim):
            assert op.operator_only is True

        # Tightening/default mention_only needs no confirmation; loosening to ambient or chat DOES!
        assert await v1_global_routing.impact(
            server, op_put, {"channel_id": LARK_BOT, "chat_id": CHAT_ID, "admit_mode": "mention_only"}, operator, {}
        ) is None
        warn_amb = await v1_global_routing.impact(
            server, op_put, {"channel_id": LARK_BOT, "chat_id": CHAT_ID, "admit_mode": "ambient", "sender_policy": "chat"},
            operator, {},
        )
        assert warn_amb is not None and "ambient" in warn_amb and "sender_policy" in warn_amb

        # Telegram refuses sender_policy='chat'
        with pytest.raises(OpError) as tg_err:
            await v1_global_routing.impact(
                server, op_put, {"channel_id": TELEGRAM_BOT, "chat_id": "-1001", "sender_policy": "chat"}, operator, {}
            )
        assert tg_err.value.code is ErrorCode.INVALID

        # Put admission and verify live snapshot updates immediately.
        put_res = await v1_global_routing.run(
            server,
            op_put,
            {
                "channel_id": LARK_BOT,
                "chat_id": CHAT_ID,
                "admit_mode": "ambient",
                "sender_policy": "chat",
                "scope_cap_id": "task_entry",
                "ambient_min_conf": 0.8,
                "ambient_rate_limit": 30,
            },
            operator,
            {},
        )
        assert put_res["admission"]["admit_mode"] == "ambient"
        assert put_res["admission"]["scope_cap_id"] == "task_entry"
        decision = registry.resolve_chat(LARK_BOT, CHAT_ID)
        assert decision.global_router is True
        assert decision.admit_mode.value == "ambient"
        assert decision.scope_cap_id == "task_entry"

        # List admissions
        listed = await v1_global_routing.run(server, op_list, {"channel_id": LARK_BOT}, operator, {})
        assert len(listed["admissions"]) == 1

        # routing.simulate: pure dry-run (R1 explicit tag + effective_scope_id intersection + ZERO DB writes)
        sim_r1 = await v1_global_routing.run(
            server,
            op_sim,
            {
                "channel_id": LARK_BOT,
                "chat_id": CHAT_ID,
                "chat_kind": "group",
                "trigger_kind": "mention",
                "sender_id": "ou_member",
                "is_operator": False,
                "text": "#ops check prod latency",
                "use_llm": False,
            },
            operator,
            {},
        )
        api_v1.validate_arguments(op_sim.result, sim_r1)
        assert sim_r1["action"] == "route"
        assert sim_r1["manager_id"] == "manager-ops"
        assert sim_r1["route_layer"] == "explicit_tag"
        assert sim_r1["r0_eligible_ids"] == ["manager-ops", "manager-review"]
        assert sim_r1["auto_pool_ids"] == ["manager-ops"]
        assert sim_r1["effective_scope_id"] == "task_reader&task_entry"
        # Dry-run writes NOTHING to DB!
        assert await pool.fetchval("SELECT count(*) FROM chat_message_routes") == 0
        assert await pool.fetchval("SELECT count(*) FROM channel_seen_chats") == 0

        # routing.simulate: ambient ignore with mocked verdict runner
        registry.route_with_verdict = AsyncMock(
            return_value=RouterVerdict(RouterAction.IGNORE, None, 0.91, "casual chat")
        )
        sim_ign = await v1_global_routing.run(
            server,
            op_sim,
            {
                "channel_id": LARK_BOT,
                "chat_id": CHAT_ID,
                "chat_kind": "group",
                "trigger_kind": "ambient",
                "sender_id": "ou_member",
                "is_operator": False,
                "text": "good morning everyone",
                "use_llm": True,
            },
            operator,
            {},
        )
        assert sim_ign["action"] == "ignore"
        assert sim_ign["manager_id"] is None
        assert sim_ign["route_layer"] == "intent_ignore"
        assert sim_ign["effective_scope_id"] is None

        # Delete admission
        del_res = await v1_global_routing.run(
            server, op_del, {"channel_id": LARK_BOT, "chat_id": CHAT_ID}, operator, {}
        )
        assert del_res["deleted"] is True
        assert registry.resolve_chat(LARK_BOT, CHAT_ID).admit_mode.value == "mention_only"

    run_db(run, monkeypatch, timeout=20)


def test_managers_update_new_fields_and_access_scope_confirmation_db(monkeypatch) -> None:
    async def run(pool) -> None:
        await _seed_routing(pool)
        # Create manager with new routing fields
        created = await managers_api.create_manager({
            "key": "triage",
            "name": "Triage Bot",
            "system_prompt": "Triage incoming bugs.",
            "routing_mode": "global",
            "access_scope": "operator_only",
            "default_scope_id": "task_reader",
            "routing_priority": 40,
        })
        view = created["manager"]
        assert view["routing_mode"] == "global"
        assert view["access_scope"] == "operator_only"
        assert view["default_scope_id"] == "task_reader"
        assert view["routing_priority"] == 40

        # Widening access_scope to all_admitted triggers confirmation even for operator!
        op_update = next(o for o in v1_managers.OPERATIONS if o.operation_id == "managers.update")
        warn = await v1_managers.impact(
            SimpleNamespace(),
            op_update,
            {"manager_id": "manager-triage", "fields": {"access_scope": "all_admitted"}},
            SimpleNamespace(kind="operator"),
            {},
        )
        assert warn is not None and "all_admitted" in warn

        # Rejects default_scope_id='full' / 'legacy'
        with pytest.raises(managers_api.RequestError) as exc:
            await managers_api.update_manager("manager-triage", {"default_scope_id": "full"})
        assert exc.value.status == managers_api.HTTP_400

    run_db(run, monkeypatch, timeout=20)


def test_global_routed_group_turn_resolves_intersected_scope_db(monkeypatch) -> None:
    async def run(pool) -> None:
        await _seed_routing(pool)
        async with pool.acquire() as conn, conn.transaction():
            await chat_admissions.put_admission(
                LARK_BOT,
                CHAT_ID,
                conn=conn,
                admit_mode="mention_only",
                sender_policy="chat",
                scope_cap_id="task_entry",
            )
        # manager-ops has default_scope_id='task_reader', chat has scope_cap_id='task_entry'
        # Intersection MUST yield only TaskAction.READ (task_reader ∩ task_entry), LaunchMode.PLATFORM_TOOLS!
        row = await pool.fetchrow("SELECT * FROM managers WHERE id = 'manager-ops'")
        definition = managers_api.ManagerDefinition.from_row(row)
        fake_agent = SimpleNamespace(agent_id="manager-ops", _definition=definition, _sessions={})
        router = SessionRouter(fake_agent)
        router._operator_id = AsyncMock(return_value="ou_operator")

        non_op_env = MessageEnvelope.create(
            source=channel_address("lark_bot", LARK_BOT),
            target=manager_address("manager-ops"),
            message_type=MessageType.USER_MESSAGE,
            payload={
                "text": "list tasks",
                "channel_context": {
                    "chat_id": CHAT_ID,
                    "chat_type": "group",
                    "sender_id": "ou_member",
                    "sender_kind": "person",
                },
            },
            metadata={"origin_channel_id": LARK_BOT, "global_routed": True},
        )
        key_member = await router._scoped_key(non_op_env)
        _, member_scope = router._principals[non_op_env.message_id]
        assert key_member.scope_fingerprint == member_scope.fingerprint
        assert member_scope.mode is chat_scopes.LaunchMode.PLATFORM_TOOLS
        assert chat_scopes.tasks_item(member_scope.effective).actions == frozenset({chat_scopes.TaskAction.READ})

        # Operator in the same global-routed group retains isolated FULL group session!
        op_env = MessageEnvelope.create(
            source=channel_address("lark_bot", LARK_BOT),
            target=manager_address("manager-ops"),
            message_type=MessageType.USER_MESSAGE,
            payload={
                "text": "run check",
                "channel_context": {
                    "chat_id": CHAT_ID,
                    "chat_type": "group",
                    "sender_id": "ou_operator",
                    "sender_kind": "person",
                },
            },
            metadata={"origin_channel_id": LARK_BOT, "global_routed": True},
        )
        key_op = await router._scoped_key(op_env)
        _, op_scope = router._principals[op_env.message_id]
        assert op_scope.mode is chat_scopes.LaunchMode.FULL
        assert op_scope.resolved.audience is chat_scopes.ScopeAudience.OPERATOR
        assert key_op.scope_fingerprint != key_member.scope_fingerprint

    run_db(run, monkeypatch, timeout=20)


def test_generated_cli_supports_global_routing_operations() -> None:
    doc = api_v1.document()
    parser = loopercli.build_parser(doc)
    args = parser.parse_args([
        "routing", "simulate",
        "--channel-id", "channel-lark_bot",
        "--chat-id", "oc_123",
        "--chat-kind", "group",
        "--trigger-kind", "ambient",
        "--text", "hello",
    ])
    calls = []
    api = SimpleNamespace(call=lambda *parts: (calls.append(parts) or (200, {"status": "ok", "result": {}})))
    assert args._run(args, SimpleNamespace(api=lambda: api, as_json=True, session="test", operator=True)) == 0
    assert calls == [(
        "POST",
        "/api/v1/routing/simulate",
        {
            "channel_id": "channel-lark_bot",
            "chat_id": "oc_123",
            "chat_kind": "group",
            "trigger_kind": "ambient",
            "text": "hello",
        },
    )]
