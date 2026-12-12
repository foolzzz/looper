"""PostgreSQL integration tests for Global Message Routing Phase 2."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1
from looper.agents.channels import chat_routing
from looper.agents.channels.registry import ChannelRegistry
from looper.agents.chat_router_role import TriggerKind
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import global_routing as v1_global_routing
from looper import loopercli
from looper.db import chat, chat_bindings, connection, migrations, routing_rules
from looper.db.migrations import global_message_routing_p2 as p2_migration
from tests.bridge_schema_support import structure
from tests.db_support import DSN, fresh_connection, run_db, v1_api

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

LARK_BOT = "channel-lark_bot"
CHAT_ID = "oc_gmrp2demo001"


async def _seed_p2(pool) -> None:
    await pool.execute(
        """
        INSERT INTO managers (id, name, system_prompt, routing_aliases, routing_hint,
                              routing_mode, access_scope, default_scope_id, routing_priority) VALUES
          ('manager-ops', 'Ops', 'Handle ops', ARRAY['ops'], 'Production incidents',
           'global', 'all_admitted', 'task_reader', 50),
          ('manager-review', 'Review', 'Review PRs', ARRAY['review'], 'Code review',
           'explicit_only', 'all_admitted', 'chat_only', 60);
        INSERT INTO channel_configs (channel_id, channel_type, display_name, enabled, config, manager_id,
                                     routing_mode, default_admit_mode) VALUES
          ('channel-lark_bot', 'lark_bot', 'Lark Bot', true,
           '{"app_id":"cli_demo","domain":"feishu","allowed_open_ids":["ou_operator"],"operator_sender_id":"ou_operator"}',
           'manager', 'global_router', 'mention_only');
        """
    )


def test_p2_migration_fresh_vs_upgrade_and_rule_route_check_db(monkeypatch) -> None:
    async def check() -> None:
        async with fresh_connection() as upgraded, fresh_connection() as fresh:
            registry = connection._MIGRATIONS
            before_p2 = tuple(m for m in registry if m.name != p2_migration.name)
            with monkeypatch.context() as patch:
                patch.setattr(connection, "_MIGRATIONS", before_p2)
                patch.setattr(connection, "_PENDING_MIGRATIONS", migrations.pending_migrations(before_p2))
                patch.setattr(connection, "_ONLINE_STEPS", migrations.online_steps(before_p2))
                await connection.ensure_schema(upgraded)
                assert not await connection.schema_change_pending(upgraded)

            await upgraded.execute(
                "INSERT INTO channel_configs (channel_id, channel_type, display_name, enabled, config, manager_id) "
                "VALUES ('channel-lark_bot', 'lark_bot', 'Lark', false, '{}', 'manager')"
            )
            assert await connection.schema_change_pending(upgraded)

            await connection.ensure_schema(upgraded)
            await connection.ensure_schema(fresh)

            assert await structure(upgraded) == await structure(fresh)
            assert not await connection.schema_change_pending(upgraded)

            # Default column values preserve zero silent default-behavior change.
            row = await upgraded.fetchrow(
                "SELECT reply_attribution, handoff_context_turns FROM channel_configs WHERE channel_id = 'channel-lark_bot'"
            )
            assert dict(row) == {"reply_attribution": "prefix", "handoff_context_turns": 0}

            # Widened chat_message_routes CHECK constraint allows 'rule_route'.
            await chat_bindings.record_message_route(
                "channel-lark_bot",
                "om_rule_msg_1",
                CHAT_ID,
                "manager",
                direction="inbound",
                route_layer="rule_route",
                pool=upgraded,
            )
            assert await upgraded.fetchval(
                "SELECT route_layer FROM chat_message_routes WHERE message_id = 'om_rule_msg_1'"
            ) == "rule_route"

            # Re-running ensure_schema is idempotent.
            await connection.ensure_schema(upgraded)
            assert not await connection.schema_change_pending(upgraded)

    asyncio.run(asyncio.wait_for(check(), 45))


def test_routing_rules_v1_crud_cache_invalidation_and_simulate_db(monkeypatch, tmp_path) -> None:
    async def check(pool) -> None:
        await _seed_p2(pool)
        registry = ChannelRegistry(bus=AsyncMock())
        registry.bindings_changed(LARK_BOT, await chat_routing.load_snapshot(LARK_BOT, pool=pool))

        # Populate rules cache before any rule exists -> empty tuple.
        assert list(await registry.load_routing_rules()) == []

        async with v1_api(tmp_path, pool) as call:
            # All 4 routing_rules operations are operator-only (403 for API client).
            for op_name, body in (
                ("routing_rules.list", {}),
                ("routing_rules.create", {"name": "Blocked", "action": "ignore"}),
                ("routing_rules.update", {"rule_id": "rule-x", "fields": {"enabled": False}}),
                ("routing_rules.delete", {"rule_id": "rule-x"}),
            ):
                status, err = await call(op_name, body, client=True)
                assert status == 403 and err["error"]["code"] == "forbidden"

            # ReDoS regex rejected with 400.
            status, body = await call(
                "routing_rules.create",
                {"name": "Bad ReDoS", "action": "ignore", "text_regex": "(a+)+"},
            )
            assert status == 400

            # Invalid action/target mismatch rejected with 400.
            status, _ = await call(
                "routing_rules.create",
                {"name": "Bad route_to", "action": "route_to"},
            )
            assert status == 400

            # Unknown manager returns 404.
            status, _ = await call(
                "routing_rules.create",
                {"name": "Missing mgr", "action": "route_to", "target_manager_id": "manager-nonexistent"},
            )
            assert status == 404

            # Create valid R2 rule (route P0 alerts to manager-ops).
            status, created = await call(
                "routing_rules.create",
                {
                    "name": "P0 alerts to Ops",
                    "priority": 10,
                    "channel_id": LARK_BOT,
                    "text_regex": r"(?i)\bP0\b",
                    "action": "route_to",
                    "target_manager_id": "manager-ops",
                },
            )
            assert status == 200
            rule_id = created["result"]["rule"]["id"]

            # List returns the created rule.
            status, listed = await call("routing_rules.list", {"channel_id": LARK_BOT})
            assert status == 200
            assert [r["id"] for r in listed["result"]["rules"]] == [rule_id]

            # routing.simulate evaluates R2 rule and NEVER inserts into chat_routing_events!
            status, sim = await call(
                "routing.simulate",
                {
                    "channel_id": LARK_BOT,
                    "chat_id": CHAT_ID,
                    "chat_kind": "group",
                    "trigger_kind": "mention",
                    "sender_id": "ou_member",
                    "is_operator": False,
                    "text": "P0 database latency spike",
                    "use_llm": False,
                },
            )
            assert status == 200
            res = sim["result"]
            assert res["action"] == "route"
            assert res["manager_id"] == "manager-ops"
            assert res["route_layer"] == "rule_route"
            assert res["matched_rule_id"] == rule_id
            assert res["matched_rule_name"] == "P0 alerts to Ops"
            assert await pool.fetchval("SELECT count(*) FROM chat_routing_events") == 0

            # Update rule to ignore and disable, then verify update and delete.
            status, updated = await call(
                "routing_rules.update",
                {"rule_id": rule_id, "fields": {"action": "ignore", "enabled": False}},
            )
            assert status == 200
            assert updated["result"]["rule"]["action"] == "ignore"
            assert updated["result"]["rule"]["target_manager_id"] is None
            assert updated["result"]["rule"]["enabled"] is False

            status, deleted = await call("routing_rules.delete", {"rule_id": rule_id})
            assert status == 200 and deleted["result"]["deleted"] is True

        # Verify live ChannelRegistry invalidation through v1_global_routing.run directly.
        server = SimpleNamespace(_channels=registry)
        operator = SimpleNamespace(kind="operator")
        op_create = next(o for o in v1_global_routing.OPERATIONS if o.operation_id == "routing_rules.create")
        op_del = next(o for o in v1_global_routing.OPERATIONS if o.operation_id == "routing_rules.delete")
        assert list(await registry.load_routing_rules()) == []
        created_live = await v1_global_routing.run(
            server, op_create, {"name": "Live rule", "action": "ignore"}, operator, {}
        )
        live_id = created_live["rule"]["id"]
        assert [r.id for r in await registry.load_routing_rules()] == [live_id]
        await v1_global_routing.run(server, op_del, {"rule_id": live_id}, operator, {})
        assert list(await registry.load_routing_rules()) == []

    run_db(check, monkeypatch, timeout=25)


def test_channel_configs_update_attribution_and_handoff_refreshes_snapshot_db(monkeypatch, tmp_path) -> None:
    async def check(pool) -> None:
        await _seed_p2(pool)
        async with v1_api(tmp_path, pool) as call:
            # Invalid values rejected with 400.
            assert (
                await call(
                    "channel_configs.update",
                    {"channel_id": LARK_BOT, "fields": {"reply_attribution": "bogus"}},
                )
            )[0] == 400
            assert (
                await call(
                    "channel_configs.update",
                    {"channel_id": LARK_BOT, "fields": {"handoff_context_turns": 5}},
                )
            )[0] == 400

            # Valid update persists and reads back.
            status, body = await call(
                "channel_configs.update",
                {
                    "channel_id": LARK_BOT,
                    "fields": {"reply_attribution": "hidden", "handoff_context_turns": 2},
                },
            )
            assert status == 200
            assert body["result"]["reply_attribution"] == "hidden"
            assert body["result"]["handoff_context_turns"] == 2

        snap = await chat_routing.load_snapshot(LARK_BOT, pool=pool)
        decision = snap.resolve(CHAT_ID)
        assert decision.reply_attribution.value == "hidden"
        assert decision.handoff_context_turns == 2

    run_db(check, monkeypatch, timeout=20)


def test_routing_events_and_manager_metrics_routing_group_db(monkeypatch, tmp_path) -> None:
    async def check(pool) -> None:
        await _seed_p2(pool)
        # Insert 6 R4 events (2 failed -> 33.3% error rate >= 20% with >= 5 calls -> r4_alert=True)
        # plus 1 rule_ignore, 1 ambient_rate_limited, and R0 pruning counts.
        events = [
            ("route", "intent_router", "manager-ops", None, 0.9, 120.0, 1, "intent_router"),
            ("route", "intent_router", "manager-ops", None, 0.85, 200.0, 1, "intent_router"),
            ("ignore", "intent_ignore", None, None, 0.88, 160.0, 0, "intent_ignore"),
            ("route", "intent_router", "manager", None, 0.95, 300.0, 0, "intent_router"),
            ("route", "fallback_default", "manager", None, None, 5000.0, 0, "router_failed"),
            ("ignore", "ambient_fallback_ignore", None, None, None, 400.0, 1, "invalid_manager_id"),
            ("ignore", "rule_ignore", None, "rule-1", None, None, 2, "rule:rule-1"),
            ("ignore", "ambient_rate_limited", None, None, None, None, 0, "ambient_rate_limited"),
        ]
        for action, layer, mid, rid, conf, lat, pruned, reason in events:
            await routing_rules.record_routing_event(
                channel_id=LARK_BOT,
                chat_kind="group",
                trigger_kind="ambient",
                principal_kind="person",
                action=action,
                route_layer=layer,
                manager_id=mid,
                matched_rule_id=rid,
                confidence=conf,
                router_latency_ms=lat,
                r0_pruned_count=pruned,
                reason=reason,
                pool=pool,
            )

        async with v1_api(tmp_path, pool) as call:
            status, body = await call("manager_metrics.get", {"days": 7})
            assert status == 200
            m = body["result"]["routing"]
            assert m["total"] == 8
            assert m["routed"] == 4
            assert m["ignored"] == 4
            assert m["ignore_rate"] == pytest.approx(0.5)
            assert m["fallback_rate"] == pytest.approx(2 / 8)
            assert m["rate_limited_count"] == 1
            assert m["r0_pruned_total"] == 5
            assert m["by_layer"]["intent_router"] == 3
            assert m["by_layer"]["rule_ignore"] == 1
            assert m["by_manager"] == {"manager": 2, "manager-ops": 2}
            assert m["r4_calls"] == 6
            assert m["r4_error_count"] == 2
            assert m["r4_error_rate"] == pytest.approx(2 / 6)
            assert m["r4_latency_p50_ms"] is not None
            assert m["r4_latency_p95_ms"] is not None
            assert m["r4_alert"] is True

    run_db(check, monkeypatch, timeout=20)


def test_cross_manager_handoff_strict_trust_boundary_isolation_db(monkeypatch) -> None:
    async def check(pool) -> None:
        await _seed_p2(pool)
        prev_thread = f"lark_bot:{CHAT_ID}#manager-ops"
        op_session_key = f"group:{LARK_BOT}:{CHAT_ID}~1111111111111111"
        shared_session_key = f"group:{LARK_BOT}:{CHAT_ID}~2222222222222222"

        await pool.execute(
            """
            INSERT INTO manager_sessions (manager_id, session_key, kind, channel_id, chat,
                                          scope_id, scope_version, audience, scope_fingerprint) VALUES
              ('manager-ops', $1, 'group', $3, $4, 'full', 1, 'operator', '1111111111111111'),
              ('manager-ops', $2, 'group', $3, $4, 'chat_only', 1, 'shared', '2222222222222222')
            """,
            op_session_key,
            shared_session_key,
            LARK_BOT,
            CHAT_ID,
        )
        # Operator private turn + unscoped legacy/main turn (MUST NEVER leak to non-operator!)
        await chat.save_channel_message(
            session_id=prev_thread,
            message_id="m-op-1",
            role="user",
            content="OPERATOR_SECRET_PROMPT",
            manager_id="manager-ops",
            channel="lark_bot",
            manager_session=op_session_key,
            pool=pool,
        )
        await chat.save_channel_message(
            session_id=prev_thread,
            message_id="m-op-1:reply",
            role="assistant",
            content="OPERATOR_SECRET_ANSWER",
            manager_id="manager-ops",
            channel="lark_bot",
            manager_session=op_session_key,
            pool=pool,
        )
        await chat.save_channel_message(
            session_id=prev_thread,
            message_id="m-main-1",
            role="assistant",
            content="MAIN_SESSION_SECRET",
            manager_id="manager-ops",
            channel="lark_bot",
            manager_session="main",
            pool=pool,
        )
        # Shared non-operator turn in the same chat
        await chat.save_channel_message(
            session_id=prev_thread,
            message_id="m-shared-1",
            role="user",
            content="SHARED_PUBLIC_QUESTION",
            manager_id="manager-ops",
            channel="lark_bot",
            manager_session=shared_session_key,
            pool=pool,
        )
        await chat.save_channel_message(
            session_id=prev_thread,
            message_id="m-shared-1:reply",
            role="assistant",
            content="SHARED_PUBLIC_REPLY",
            manager_id="manager-ops",
            channel="lark_bot",
            manager_session=shared_session_key,
            pool=pool,
        )

        # Non-operator handoff MUST ONLY see shared turns and NEVER operator or main turns!
        non_op_handoff = await chat_routing.load_cross_manager_handoff(
            channel_id=LARK_BOT,
            chat_id=CHAT_ID,
            previous_manager_id="manager-ops",
            bot_manager_id="manager",
            is_operator=False,
            max_turns=4,
            pool=pool,
        )
        assert "SHARED_PUBLIC_QUESTION" in non_op_handoff
        assert "SHARED_PUBLIC_REPLY" in non_op_handoff
        assert "OPERATOR_SECRET_PROMPT" not in non_op_handoff
        assert "OPERATOR_SECRET_ANSWER" not in non_op_handoff
        assert "MAIN_SESSION_SECRET" not in non_op_handoff
        assert "<recent_chat_handoff " in non_op_handoff
        assert "<untrusted " in non_op_handoff

        # Operator handoff stays strictly within operator boundary turns.
        op_handoff = await chat_routing.load_cross_manager_handoff(
            channel_id=LARK_BOT,
            chat_id=CHAT_ID,
            previous_manager_id="manager-ops",
            bot_manager_id="manager",
            is_operator=True,
            max_turns=4,
            pool=pool,
        )
        assert "OPERATOR_SECRET_PROMPT" in op_handoff
        assert "OPERATOR_SECRET_ANSWER" in op_handoff
        assert "SHARED_PUBLIC_QUESTION" not in op_handoff
        assert "SHARED_PUBLIC_REPLY" not in op_handoff

        # max_turns=0 produces empty string.
        assert (
            await chat_routing.load_cross_manager_handoff(
                channel_id=LARK_BOT,
                chat_id=CHAT_ID,
                previous_manager_id="manager-ops",
                bot_manager_id="manager",
                is_operator=True,
                max_turns=0,
                pool=pool,
            )
            == ""
        )

    run_db(check, monkeypatch, timeout=20)


def test_generated_cli_supports_routing_rules_operations() -> None:
    doc = api_v1.document()
    parser = loopercli.build_parser(doc)
    args = parser.parse_args(["routing-rules", "list"])
    calls = []
    api = SimpleNamespace(call=lambda *parts: (calls.append(parts) or (200, {"status": "ok", "result": {"rules": []}})))
    assert args._run(args, SimpleNamespace(api=lambda: api, as_json=True, session="test", operator=True)) == 0
    assert calls == [("POST", "/api/v1/routing_rules/list", {})]
