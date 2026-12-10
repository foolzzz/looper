"""Database-backed tests for multi-manager chat capability pools, route ledger, scope isolation, and v1 API."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import managers_api
from looper.agents.channels import chat_routing
from looper.agents.channels.registry import ChannelRegistry
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import chat_bindings as v1_chat_bindings
from looper.db import chat_bindings as store, managers as db_managers
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

LARK_BOT = "channel-lark_bot-301"
CHAT_ID = "oc_multipool01"


async def _seed(pool: Any) -> None:
    await pool.execute("""
        INSERT INTO managers (id, name, system_prompt, tools, routing_aliases, routing_hint) VALUES
          ('manager-qa', 'QA Specialist', 'Handle QA and testing.', 'tasks', ARRAY['qa', 'review'], 'Tests and reviews'),
          ('manager-admin', 'Admin Ops', 'Handle admin operations.', 'all', ARRAY['admin'], 'Operator-only ops');
        INSERT INTO channel_configs (channel_id, channel_type, display_name, enabled, config, manager_id) VALUES
          ('channel-lark_bot-301', 'lark_bot', 'Team Bot', false, '{"operator_sender_id":"ou_operator"}', 'manager');
    """)


def test_routing_aliases_validation_default_manager_update_and_409_uniqueness(monkeypatch) -> None:
    async def run(pool: Any) -> None:
        await _seed(pool)
        # Default Manager accepts routing_aliases and routing_hint updates.
        updated = await managers_api.update_manager(
            "manager",
            {"routing_aliases": [" #Main ", "DEFAULT", "main"], "routing_hint": "General fallback   manager"},
        )
        assert updated["manager"]["routing_aliases"] == ["main", "default"]
        assert updated["manager"]["routing_hint"] == "General fallback manager"

        # Alias collision on create returns 409 naming the conflicting Manager.
        with pytest.raises(managers_api.RequestError) as exc_create:
            await managers_api.create_manager({
                "key": "conflict",
                "name": "Conflict Manager",
                "system_prompt": "Test conflict.",
                "routing_aliases": ["QA"],
            })
        assert exc_create.value.status == managers_api.HTTP_409
        assert "QA Specialist" in str(exc_create.value)

        # Alias collision on update returns 409.
        with pytest.raises(managers_api.RequestError) as exc_update:
            await managers_api.update_manager("manager-admin", {"routing_aliases": ["review"]})
        assert exc_update.value.status == managers_api.HTTP_409
        assert "QA Specialist" in str(exc_update.value)

        # Invalid alias token rejected with 400.
        with pytest.raises(managers_api.RequestError) as exc_bad:
            await managers_api.update_manager("manager-admin", {"routing_aliases": ["bad alias with spaces"]})
        assert exc_bad.value.status == managers_api.HTTP_400

    run_db(run, monkeypatch, timeout=15)


def test_pool_binding_scope_config_delete_guard_and_restart_affinity(monkeypatch) -> None:
    async def run(pool: Any) -> None:
        await _seed(pool)
        registry = ChannelRegistry(bus=AsyncMock())

        # Bind chat with primary=manager + secondary pool [manager-qa (all_admitted), manager-admin (operator_only)]
        snapshot = await chat_routing.bind_chat(
            LARK_BOT,
            CHAT_ID,
            "manager",
            pool_managers=[
                {"manager_id": "manager-qa", "access_scope": "all_admitted", "priority": 50},
                {"manager_id": "manager-admin", "access_scope": "operator_only", "priority": 100},
                {"manager_id": "manager", "access_scope": "all_admitted", "priority": 10},  # primary silently omitted
            ],
            registry=registry,
        )
        decision = snapshot.resolve(CHAT_ID)
        assert [m.manager_id for m in decision.pool] == ["manager", "manager-qa", "manager-admin"]
        assert decision.pool[1].access_scope is store.PoolAccessScope.ALL_ADMITTED
        assert decision.pool[2].access_scope is store.PoolAccessScope.OPERATOR_ONLY

        # list_bindings(manager_id='manager-qa') finds the chat even though manager-qa is a secondary pool member.
        qa_bindings = await store.list_bindings(manager_id="manager-qa", pool=pool)
        assert len(qa_bindings) == 1
        assert qa_bindings[0]["chat_id"] == CHAT_ID
        assert [pm["manager_id"] for pm in qa_bindings[0]["pool_managers"]] == ["manager-qa", "manager-admin"]

        # scope_config recognizes BOTH primary and secondary pool Managers identically.
        primary_scope = await store.scope_config(LARK_BOT, CHAT_ID, "manager", pool=pool)
        secondary_scope = await store.scope_config(LARK_BOT, CHAT_ID, "manager-qa", pool=pool)
        unbound_scope = await store.scope_config(LARK_BOT, CHAT_ID, "manager-other", pool=pool)
        assert primary_scope.bound is True
        assert secondary_scope.bound is True
        assert secondary_scope == primary_scope
        assert unbound_scope.bound is False

        # delete_manager refuses deleting a secondary pool Manager with 'has_bindings'.
        assert await db_managers.delete_manager("manager-qa") == "has_bindings"

        # Durable L1 route ledger survives a fresh snapshot reload (simulating process restart).
        await store.record_message_route(
            LARK_BOT, "om_in_100", CHAT_ID, "manager-qa",
            direction="inbound", route_layer="explicit_tag", thread_id="omt_42", pool=pool,
        )
        await store.record_message_route(
            LARK_BOT, "om_out_101", CHAT_ID, "manager-qa",
            direction="outbound", route_layer="outbound_reply", thread_id="omt_42", pool=pool,
        )
        reloaded = await chat_routing.load_snapshot(LARK_BOT, pool=pool)
        reloaded_decision = reloaded.resolve(CHAT_ID)
        assert [m.manager_id for m in reloaded_decision.pool] == ["manager", "manager-qa", "manager-admin"]

        # Reply to outbound bot message hits L1 in 0ms without invoking L4 router.
        resolved = await chat_routing.resolve_message_route(
            channel_id=LARK_BOT,
            channel_type="lark_bot",
            chat_id=CHAT_ID,
            decision=reloaded_decision,
            text="follow up question",
            sender_id="ou_member",
            group=True,
            reply_refs=("om_out_101",),
            thread_id="omt_42",
            operator_id="ou_operator",
            router_runner=AsyncMock(side_effect=AssertionError("L1 must not call L4")),
        )
        assert resolved.manager_id == "manager-qa"
        assert resolved.route_layer is chat_routing.RouteLayer.THREAD_AFFINITY

        # Thread-only reply (without reply_refs) also hits L1 via thread_id index.
        resolved_thread = await chat_routing.resolve_message_route(
            channel_id=LARK_BOT,
            channel_type="lark_bot",
            chat_id=CHAT_ID,
            decision=reloaded_decision,
            text="another follow up in thread",
            sender_id="ou_member",
            group=True,
            reply_refs=(),
            thread_id="omt_42",
            operator_id="ou_operator",
            router_runner=AsyncMock(side_effect=AssertionError("L1 thread_id must not call L4")),
        )
        assert resolved_thread.manager_id == "manager-qa"
        assert resolved_thread.route_layer is chat_routing.RouteLayer.THREAD_AFFINITY

        # Removing manager-qa from pool allows deleting it afterward.
        await chat_routing.bind_chat(LARK_BOT, CHAT_ID, "manager", pool_managers=[], registry=registry)
        assert await db_managers.delete_manager("manager-qa") == "deleted"

    run_db(run, monkeypatch, timeout=20)


def test_v1_chat_bindings_impact_warns_only_for_all_admitted_all_tools_pool_member(monkeypatch) -> None:
    async def run(pool: Any) -> None:
        await _seed(pool)
        op = next(o for o in v1_chat_bindings.OPERATIONS if o.operation_id == "manager_chat_bindings.put")
        reconciled: list[tuple[str, str, str]] = []

        def _fake_manager_for(mid: str) -> Any:
            async def scope_config_changed(ch: str, cid: str, **_kw: Any) -> None:
                reconciled.append((mid, ch, cid))

            return type("FakeAgent", (), {"scope_config_changed": staticmethod(scope_config_changed)})()

        server = type(
            "FakeServer",
            (),
            {"_channels": ChannelRegistry(bus=AsyncMock()), "_managers": object(), "_manager_for": staticmethod(_fake_manager_for)},
        )()
        principal = type("Principal", (), {"kind": "operator"})()

        # Primary is manager-qa (tools='tasks'), secondary is manager-admin (tools='all', operator_only):
        # open chat policy does NOT warn because non-operators cannot reach operator_only admin.
        confirmation_op_only: dict[str, Any] = {}
        impact_op_only = await v1_chat_bindings.impact(
            server,
            op,
            {
                "channel_id": LARK_BOT,
                "chat_id": CHAT_ID,
                "manager_id": "manager-qa",
                "sender_policy": "chat",
                "pool_managers": [{"manager_id": "manager-admin", "access_scope": "operator_only"}],
            },
            principal,
            {},
            confirmation=confirmation_op_only,
        )
        assert impact_op_only is None
        assert set(confirmation_op_only["manager_revisions"]) == {"manager-qa", "manager-admin"}

        # Making manager-admin all_admitted in an open Lark chat MUST trigger the all-tools warning!
        confirmation_open: dict[str, Any] = {}
        impact_open = await v1_chat_bindings.impact(
            server,
            op,
            {
                "channel_id": LARK_BOT,
                "chat_id": CHAT_ID,
                "manager_id": "manager-qa",
                "sender_policy": "chat",
                "pool_managers": [{"manager_id": "manager-admin", "access_scope": "all_admitted"}],
            },
            principal,
            {},
            confirmation=confirmation_open,
        )
        assert impact_open is not None and "all tools" in impact_open

        # Run put + verify response includes full pool_managers metadata.
        result = await v1_chat_bindings.run(
            server,
            op,
            {
                "channel_id": LARK_BOT,
                "chat_id": CHAT_ID,
                "manager_id": "manager-qa",
                "sender_policy": "chat",
                "pool_managers": [{"manager_id": "manager-admin", "access_scope": "operator_only", "priority": 25}],
            },
            principal,
            {},
            confirmation=confirmation_op_only,
        )
        binding = result["binding"]
        assert len(binding["pool_managers"]) == 1
        assert binding["pool_managers"][0]["manager_id"] == "manager-admin"
        assert binding["pool_managers"][0]["manager_name"] == "Admin Ops"
        assert binding["pool_managers"][0]["access_scope"] == "operator_only"
        assert binding["pool_managers"][0]["priority"] == 25
        assert {mid for mid, _, _ in reconciled} == {"manager-qa", "manager-admin"}

        # Revision mismatch on a secondary pool Manager rejects with 409 CONFLICT.
        await managers_api.update_manager("manager-admin", {"description": "Changed revision"})
        with pytest.raises(OpError) as conflict:
            await v1_chat_bindings.run(
                server,
                op,
                {
                    "channel_id": LARK_BOT,
                    "chat_id": CHAT_ID,
                    "manager_id": "manager-qa",
                    "pool_managers": [{"manager_id": "manager-admin", "access_scope": "operator_only"}],
                },
                principal,
                {},
                confirmation=confirmation_op_only,
            )
        assert conflict.value.code is ErrorCode.CONFLICT

    run_db(run, monkeypatch, timeout=20)
