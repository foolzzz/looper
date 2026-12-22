"""Integration & unit tests for Session-Level Routing, Route Capsule error-correction,
bounded multi-hop Bot re-routing, and live Session Bot ownership transfer (Wave D)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper.agents import api_v1
from looper.agents.managers_api import ManagerDefinition, ManagerTools, TaskPolicy, TaskScope
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address
from looper.agents.ops import Call, ErrorCode, OpError, Turn
from looper.agents.ops import delegate as ops_delegate
from looper.agents.ops.service import MANAGER_TOOLS, ManagerOps, Platform, scope_for
from looper.agents.v1_domains import session_routing_ops
from looper.db import bot_sessions as db_bot_sessions
from looper.db import chat as db_chat
from looper.db import inbound_bus_and_learning as db_inbound
from looper.db import live_workers as db_live_workers
from looper.db import managers as db_managers
from looper.db import projects as db_projects
from looper.db import session_routing_events as db_session_routing
from looper.db import tasks as db_tasks
from looper.db.connection import ensure_schema
from looper.db.migrations import session_routing_events as mig_2790
from tests.db_support import run_db


def _op(path: str) -> api_v1.Operation:
    op = api_v1.find("POST", path)
    assert op is not None, f"missing v1 operation {path}"
    return op


async def _seed_bot(pool: asyncpg.Pool, bot_id: str, name: str, *, enabled: bool = True) -> None:
    async with pool.acquire() as conn:
        await db_managers.insert_manager(
            {"id": bot_id, "name": name, "system_prompt": f"prompt for {bot_id}", "enabled": enabled},
            conn=conn,
        )


def _parse_block(line: str) -> tuple[str, str, dict]:
    assert line.startswith("[") and "]" in line
    head, payload = line[1:].split("]", 1)
    tag, _, event_id = head.partition(" #")
    return tag, event_id, json.loads(payload)


def test_migration_2790_fresh_online_idempotency_and_check_constraints(monkeypatch):
    async def check(pool: asyncpg.Pool):
        async with pool.acquire() as conn:
            # Fresh schema already ran migration 2790: pending() is False immediately.
            assert await mig_2790.pending(conn) is False
            assert await mig_2790.apply(conn, sql="", state="") is False
            await ensure_schema(conn)

            validated = await conn.fetchval(
                """
                SELECT bool_and(convalidated)
                FROM pg_constraint
                WHERE conrelid = to_regclass('session_route_events')
                  AND conname IN (
                      'session_route_events_target_mode_check',
                      'session_route_events_route_kind_check',
                      'session_route_events_hop_depth_check',
                      'session_route_events_state_check'
                  )
                """
            )
            assert validated is True

            # Verify rollback -> apply -> online validation cycle leaves pending() False.
            await conn.execute(mig_2790.rollback_ddl)
            assert await mig_2790.pending(conn) is True
            ran = await mig_2790.apply(conn, sql="", state="")
            assert ran is True
            assert await mig_2790.pending(conn) is False
            await ensure_schema(conn)
            validated_after = await conn.fetchval(
                """
                SELECT bool_and(convalidated)
                FROM pg_constraint
                WHERE conrelid = to_regclass('session_route_events')
                  AND conname IN (
                      'session_route_events_target_mode_check',
                      'session_route_events_route_kind_check',
                      'session_route_events_hop_depth_check',
                      'session_route_events_state_check'
                  )
                """
            )
            assert validated_after is True

            # Negative CHECK constraint enforcement.
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    """
                    INSERT INTO session_route_events (
                        id, source_bot_id, source_session_key, from_bot_id, to_bot_id,
                        target_session_key, target_mode, route_kind, hop_depth, state
                    ) VALUES ('sre-bad1', 'manager', 'main', 'manager', 'bot-a', 'main', 'bogus', 'auto_route', 1, 'routed')
                    """
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    """
                    INSERT INTO session_route_events (
                        id, source_bot_id, source_session_key, from_bot_id, to_bot_id,
                        target_session_key, target_mode, route_kind, hop_depth, state
                    ) VALUES ('sre-bad2', 'manager', 'main', 'manager', 'bot-a', 'main', 'new_session', 'auto_route', 9, 'routed')
                    """
                )

    run_db(check, monkeypatch)


def test_static_manager_tools_frozen_and_dynamic_mounting_for_secretary_and_peers(monkeypatch: pytest.MonkeyPatch):
    static_names = {tool.name for tool in MANAGER_TOOLS}
    assert ops_delegate.TOOL_NAME not in static_names
    assert ops_delegate.ROUTE_SESSION_TOOL_NAME not in static_names
    assert ops_delegate.SESSION_CONSULT_TOOL_NAME not in static_names

    rows = [
        {"id": "manager", "name": "秘书", "enabled": True, "tools": "all", "task_scope": "all"},
        {"id": "bot-backend", "name": "Backend Lead", "enabled": True, "tools": "tasks", "task_scope": "own"},
        {"id": "bot-frontend", "name": "Frontend Lead", "enabled": True, "tools": "tasks", "task_scope": "own"},
    ]
    monkeypatch.setattr("looper.db.managers.list_managers", AsyncMock(return_value=rows))
    monkeypatch.setattr("looper.db.managers.revision_of", AsyncMock(return_value=(1, True)))
    monkeypatch.setattr(
        "looper.db.system_settings.get_settings",
        AsyncMock(return_value={ops_delegate.SETTING_KEY: "true"}),
    )
    monkeypatch.setattr("looper.agents.ops.delegate.list_archived_manager_ids", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr("looper.db.workflows.list_workflows", AsyncMock(return_value=[]))
    monkeypatch.setattr("looper.db.ledger.enabled", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.failures.typing_mode", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr("looper.agents.ops.service.leads_tool", AsyncMock(return_value=None))
    monkeypatch.setattr("looper.agents.ops.service.manager_vault", AsyncMock(return_value=None))
    monkeypatch.setattr("looper.agents.ops.service.session_search_on", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.ops.service.reminders_on", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.ops.service.intents_recognize.enabled", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.ops.service.attention_ack_tools.enabled", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.ops.service.skill_proposal_tools.enabled", AsyncMock(return_value=False))
    monkeypatch.setattr("looper.agents.ops.service.memory_tools.memory_tool", AsyncMock(return_value=None))
    monkeypatch.setattr("looper.agents.live_workers.enabled", AsyncMock(return_value=False))

    async def _check() -> None:
        # Secretary gets looper_delegate + looper_route_session + looper_session_consult.
        sec_ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:8767")
        sec_scope = await sec_ops.current_scope()
        assert ops_delegate.TOOL_NAME in sec_scope.tools
        assert ops_delegate.ROUTE_SESSION_TOOL_NAME in sec_scope.tools
        assert ops_delegate.SESSION_CONSULT_TOOL_NAME in sec_scope.tools

        # Enabled peer Bot gets looper_route_session + looper_session_consult, NOT looper_delegate.
        peer_def = ManagerDefinition(
            id="bot-backend",
            name="Backend Lead",
            description="Backend",
            system_prompt="p",
            profile_id=None,
            tools=ManagerTools.TASKS,
            task_scope=TaskScope.OWN,
            task_policy=TaskPolicy.FREE,
            enabled=True,
            builtin=False,
            revision=1,
        )
        peer_ops = ManagerOps(
            Platform(bus=None, task_router=None),
            url="http://127.0.0.1:8767",
            scope=scope_for(peer_def),
        )
        peer_scope = await peer_ops.current_scope()
        assert ops_delegate.TOOL_NAME not in peer_scope.tools
        assert ops_delegate.ROUTE_SESSION_TOOL_NAME in peer_scope.tools
        assert ops_delegate.SESSION_CONSULT_TOOL_NAME in peer_scope.tools

    asyncio.run(_check())


def test_active_session_directory_bounded_and_formatted(monkeypatch, tmp_path: Path):
    async def check(pool: asyncpg.Pool):
        p1 = await db_projects.create_project(name="Payments", work_dir=str(tmp_path), pool=pool)
        await _seed_bot(pool, "manager-pay", "Payments Bot", enabled=True)
        await _seed_bot(pool, "manager-disabled", "Disabled Bot", enabled=False)
        # Create 6 active sessions + 1 archived session on manager-pay; per-bot cap of 4 must bound to 4.
        for i in range(6):
            await db_bot_sessions.create_session(
                bot_id="manager-pay", title=f"Pay topic {i}", project_id=p1["id"], pool=pool
            )
        archived_sess = await db_bot_sessions.create_session(bot_id="manager-pay", title="Old archived", pool=pool)
        await db_bot_sessions.set_lifecycle_state(
            "manager-pay", archived_sess["session_key"], state="archived", pool=pool
        )
        await db_bot_sessions.create_session(bot_id="manager-disabled", title="Disabled topic", pool=pool)
        await db_bot_sessions.create_session(bot_id="manager", title="Secretary topic", pool=pool)

        directory = await db_session_routing.list_active_session_directory(
            exclude_bot_id="manager",
            limit_per_bot=4,
            total_limit=24,
            pool=pool,
        )
        assert len(directory) == 4
        assert all(row["bot_id"] == "manager-pay" for row in directory)
        assert all(row["title"] != "Old archived" for row in directory)
        assert directory[0]["project_name"] == "Payments"

        lines = ops_delegate.format_active_session_directory(directory)
        assert lines[0].startswith("Active Bot sessions")
        assert any("manager-pay (Payments Bot)" in line and "[project=Payments]" in line for line in lines)

    run_db(check, monkeypatch)


def test_route_session_high_confidence_new_existing_low_confidence_and_bounded_hops(monkeypatch, tmp_path: Path):
    async def check(pool: asyncpg.Pool):
        published: list[MessageEnvelope] = []

        class _FakeBus:
            async def publish(self, env: MessageEnvelope) -> None:
                published.append(env)

        monkeypatch.setattr("looper.agents.ops.service.operator_call", AsyncMock(return_value=True))
        monkeypatch.setattr("looper.agents.ops.delegate.list_archived_manager_ids", AsyncMock(return_value=frozenset()))

        proj = await db_projects.create_project(name="Core API", work_dir=str(tmp_path), pool=pool)
        await _seed_bot(pool, "manager-alpha", "Bot Alpha", enabled=True)
        await _seed_bot(pool, "manager-beta", "Bot Beta", enabled=True)
        await _seed_bot(pool, "manager-gamma", "Bot Gamma", enabled=True)

        fleet = SimpleNamespace(get=lambda mid: object() if mid in {"manager", "manager-alpha", "manager-beta", "manager-gamma"} else None)
        platform = Platform(bus=_FakeBus(), task_router=None, managers=fleet)

        # 1. Secretary -> Bot A (new workspace session with project_id, hop 1).
        origin_env = replace(
            MessageEnvelope.create(
                source=channel_address("web", "channel-web"),
                target=manager_address("manager"),
                message_type=MessageType.USER_MESSAGE,
                payload={"text": "Fix checkout timeout", "channel_context": {"session_id": "main"}},
                metadata={"origin_channel_id": "channel-web"},
            ),
            message_id="msg-origin-1",
        )
        turn1 = Turn(channel="web", chat="main", message_id="msg-origin-1", envelope=origin_env)
        res1 = await ops_delegate.ROUTE_SESSION_TOOL.run(
            Call(
                arguments={
                    "to_bot_id": "manager-alpha",
                    "target_session_key": "new",
                    "subject": "Fix checkout timeout",
                    "brief": "Investigate p99 spikes on checkout API.",
                    "project_id": proj["id"],
                    "confidence": 0.91,
                },
                turn=turn1,
                platform=platform,
                scope=SimpleNamespace(manager_id="manager"),
            )
        )
        assert res1["status"] == "routed"
        assert res1["hop_depth"] == 1
        assert res1["target_mode"] == "new_session"
        assert res1["target_session_key"].startswith("workspace:web:ws-")
        assert len(published) == 1
        env_hop1 = published[0]
        assert env_hop1.target == manager_address("manager-alpha")
        assert env_hop1.metadata["target_session_key"] == res1["target_session_key"]
        assert env_hop1.metadata["route_event_id"] == res1["event_id"]
        assert env_hop1.metadata["hop_depth"] == 1
        tag, eid, payload = _parse_block(turn1.blocks[-1])
        assert tag == "ROUTE_CAPSULE" and eid == res1["event_id"]
        assert payload["to_bot_id"] == "manager-alpha" and payload["state"] == "routed"

        # 2. High-confidence route to an existing archived Bot Session auto-restores it.
        await db_bot_sessions.set_lifecycle_state(
            "manager-alpha", res1["target_session_key"], state="archived", pool=pool
        )
        turn_existing = Turn(channel="web", chat="main", message_id="msg-origin-2", envelope=origin_env)
        res_existing = await ops_delegate.ROUTE_SESSION_TOOL.run(
            Call(
                arguments={
                    "to_bot_id": "manager-alpha",
                    "target_session_key": res1["target_session_key"],
                    "subject": "Follow-up on checkout timeout",
                    "brief": "Also check retry backoff.",
                    "confidence": 0.88,
                },
                turn=turn_existing,
                platform=platform,
                scope=SimpleNamespace(manager_id="manager"),
            )
        )
        assert res_existing["target_mode"] == "existing_session"
        assert res_existing["auto_restored"] is True
        restored_row = await db_bot_sessions.get_session(
            bot_id="manager-alpha", session_key=res1["target_session_key"], pool=pool
        )
        assert restored_row is not None and restored_row["lifecycle_state"] == "active"

        # 3. Low-confidence (< 0.65) degrades to state='proposed' + [ROUTE_PROPOSAL], zero dispatch!
        published_before = len(published)
        turn_low = Turn(channel="web", chat="main", message_id="msg-low-1", envelope=origin_env)
        res_low = await ops_delegate.ROUTE_SESSION_TOOL.run(
            Call(
                arguments={
                    "to_bot_id": "manager-alpha",
                    "target_session_key": "new",
                    "subject": "Ambiguous alert",
                    "brief": "Could be frontend or backend.",
                    "confidence": 0.45,
                    "candidates": [
                        {"to_bot_id": "manager-alpha", "target_session_key": "new", "reason": "API logs"},
                        {"to_bot_id": "manager-beta", "target_session_key": "new", "reason": "UI error"},
                    ],
                },
                turn=turn_low,
                platform=platform,
                scope=SimpleNamespace(manager_id="manager"),
            )
        )
        assert res_low["status"] == "proposed"
        assert len(published) == published_before  # no blind dispatch
        prop_tag, prop_id, prop_data = _parse_block(turn_low.blocks[-1])
        assert prop_tag == "ROUTE_PROPOSAL" and prop_id == res_low["event_id"]
        assert prop_data["state"] == "proposed" and len(prop_data["candidates"]) == 2
        stored_prop = await db_session_routing.get_route_event(res_low["event_id"], pool=pool)
        assert stored_prop is not None and stored_prop["state"] == "proposed"

        # 4. Hop 2 transfer: Bot A -> Bot B is ALLOWED (hop_depth = 2 <= MAX_ROUTE_HOPS).
        turn2 = Turn(channel="web", chat=res1["chat_session_id"], message_id="msg-hop-2", envelope=env_hop1)
        res2 = await ops_delegate.ROUTE_SESSION_TOOL.run(
            Call(
                arguments={
                    "to_bot_id": "manager-beta",
                    "target_session_key": "new",
                    "subject": "Frontend telemetry fix",
                    "brief": "Root cause is in checkout UI bundle.",
                    "handoff_summary": "Backend p99 is healthy; issue is client-side.",
                    "confidence": 0.9,
                },
                turn=turn2,
                platform=platform,
                scope=SimpleNamespace(manager_id="manager-alpha"),
            )
        )
        assert res2["status"] == "routed"
        assert res2["route_kind"] == "transfer"
        assert res2["hop_depth"] == 2
        env_hop2 = published[-1]
        assert env_hop2.target == manager_address("manager-beta")
        assert env_hop2.metadata["hop_depth"] == 2

        # 5. Hop 3 transfer: Bot B -> Bot C is BLOCKED -> state='needs_you' + [ROUTE_PROPOSAL] (no dispatch).
        published_before_hop3 = len(published)
        turn3 = Turn(channel="web", chat=res2["chat_session_id"], message_id="msg-hop-3", envelope=env_hop2)
        res3 = await ops_delegate.ROUTE_SESSION_TOOL.run(
            Call(
                arguments={
                    "to_bot_id": "manager-gamma",
                    "target_session_key": "new",
                    "subject": "Infra check",
                    "brief": "Need infra team too.",
                    "confidence": 0.95,
                },
                turn=turn3,
                platform=platform,
                scope=SimpleNamespace(manager_id="manager-beta"),
            )
        )
        assert res3["status"] == "needs_you"
        assert res3["reason"] == "hop_limit_exceeded"
        assert len(published) == published_before_hop3
        h3_tag, h3_id, h3_data = _parse_block(turn3.blocks[-1])
        assert h3_tag == "ROUTE_PROPOSAL" and h3_id == res3["event_id"]
        assert h3_data["needs_you"] is True and h3_data["reason"] == "hop_limit_exceeded"

        # 6. Cycle detection: Bot A trying to bounce back to Secretary (already in visited_sessions) -> needs_you!
        published_before_cycle = len(published)
        turn_cycle = Turn(channel="web", chat=res1["chat_session_id"], message_id="msg-cycle", envelope=env_hop1)
        res_cycle = await ops_delegate.ROUTE_SESSION_TOOL.run(
            Call(
                arguments={
                    "to_bot_id": "manager",
                    "target_session_key": "main",
                    "subject": "Bounce back",
                    "brief": "Sending back to Secretary.",
                    "confidence": 0.95,
                },
                turn=turn_cycle,
                platform=platform,
                scope=SimpleNamespace(manager_id="manager-alpha"),
            )
        )
        assert res_cycle["status"] == "needs_you"
        assert res_cycle["reason"] == "cycle_detected"
        assert len(published) == published_before_cycle

        # 7. Consult tool: Bot A consults Bot C without transferring ownership.
        turn_consult = Turn(channel="web", chat=res1["chat_session_id"], message_id="msg-consult", envelope=env_hop1)
        res_consult = await ops_delegate.SESSION_CONSULT_TOOL.run(
            Call(
                arguments={
                    "to_bot_id": "manager-gamma",
                    "subject": "CDN cache TTL",
                    "question": "What is the current edge cache TTL for /checkout?",
                },
                turn=turn_consult,
                platform=platform,
                scope=SimpleNamespace(manager_id="manager-alpha"),
            )
        )
        assert res_consult["status"] == "consulted"
        assert res_consult["collab_id"]
        c_tag, _, c_data = _parse_block(turn_consult.blocks[-1])
        assert c_tag == "ROUTE_CAPSULE" and c_data["route_kind"] == "consult"

    run_db(check, monkeypatch)


def test_v1_reroute_recall_confirm_proposal_and_reassign_bot_end_to_end(monkeypatch, tmp_path: Path):
    async def check(pool: asyncpg.Pool):
        monkeypatch.setattr("looper.agents.v1_domains.session_routing_ops.list_archived_manager_ids", AsyncMock(return_value=frozenset()))
        proj = await db_projects.create_project(name="Storefront", work_dir=str(tmp_path), pool=pool)
        await _seed_bot(pool, "manager-alpha", "Alpha Bot", enabled=True)
        await _seed_bot(pool, "manager-beta", "Beta Bot", enabled=True)

        stopped_calls: list[tuple[str, str, str]] = []
        delivered_calls: list[dict] = []

        class _FakeAgent:
            def __init__(self, mid: str) -> None:
                self.mid = mid

            async def stop_coordinator_session(self, session_key: str, *, via: str = "") -> bool:
                stopped_calls.append((self.mid, session_key, via))
                return True

        class _FakeServer:
            def __init__(self) -> None:
                self._managers = SimpleNamespace(get=lambda mid: _FakeAgent(mid))

            async def _deliver_chat(self, **kwargs):
                delivered_calls.append(kwargs)
                return {"correlation_id": f"corr-{len(delivered_calls)}"}

        server = _FakeServer()

        # Create an initial routed event -> manager-alpha.
        alpha_sess = await db_bot_sessions.create_session(
            bot_id="manager-alpha", title="Checkout bug", project_id=proj["id"], pool=pool
        )
        ev_routed = await db_session_routing.create_route_event(
            source_bot_id="manager",
            source_session_key="main",
            from_bot_id="manager",
            to_bot_id="manager-alpha",
            target_session_key=alpha_sess["session_key"],
            target_mode="new_session",
            route_kind="auto_route",
            confidence=0.82,
            hop_depth=1,
            project_id=proj["id"],
            subject="Checkout bug",
            brief="Fix double-charge on retry.",
            state="routed",
            pool=pool,
        )

        # 1. events_list returns the created event.
        listed = await session_routing_ops.run(
            server,
            _op("/api/v1/session_routing/events_list"),
            {"bot_id": "manager", "session_key": "main"},
            api_v1.OPERATOR,
            {},
        )
        assert any(e["id"] == ev_routed["id"] for e in listed["events"])

        # 2. reroute interrupts manager-alpha, dispatches to manager-beta, marks original rerouted, logs learning proposal.
        rerouted = await session_routing_ops.run(
            server,
            _op("/api/v1/session_routing/reroute"),
            {
                "event_id": ev_routed["id"],
                "to_bot_id": "manager-beta",
                "target_session_key": "new",
                "handoff_summary": "Belongs to Beta team.",
            },
            api_v1.OPERATOR,
            {},
        )
        assert rerouted["stopped_previous"] is True
        assert ("manager-alpha", alpha_sess["session_key"], "session_reroute") in stopped_calls
        assert rerouted["original_event"]["state"] == "rerouted"
        assert rerouted["original_event"]["rerouted_to_event_id"] == rerouted["new_event"]["id"]
        assert rerouted["new_event"]["route_kind"] == "manual_reroute"
        assert rerouted["new_event"]["to_bot_id"] == "manager-beta"
        assert rerouted["learning_tag"] == "routing_correction:manager-alpha->manager-beta"
        proposals = await db_inbound.list_learning_proposals("manager", target_kind="routing_rule", pool=pool)
        expected_ref = f"routing_correction:manager-alpha->manager-beta:project:{proj['id']}"
        assert any(p["target_ref"] == expected_ref for p in proposals)

        # 3. recall stops manager-beta and marks new_event recalled; second recall raises CONFLICT.
        recalled = await session_routing_ops.run(
            server,
            _op("/api/v1/session_routing/recall"),
            {"event_id": rerouted["new_event"]["id"], "reason": "No longer needed"},
            api_v1.OPERATOR,
            {},
        )
        assert recalled["stopped_target"] is True
        assert recalled["event"]["state"] == "recalled"
        with pytest.raises(OpError) as exc_dup:
            await session_routing_ops.run(
                server,
                _op("/api/v1/session_routing/recall"),
                {"event_id": rerouted["new_event"]["id"]},
                api_v1.OPERATOR,
                {},
            )
        assert exc_dup.value.code is ErrorCode.CONFLICT

        # 4. confirm_proposal dispatches a proposed event and transitions state -> routed.
        ev_prop = await db_session_routing.create_route_event(
            source_bot_id="manager",
            source_session_key="main",
            from_bot_id="manager",
            to_bot_id="manager-alpha",
            target_session_key="new",
            target_mode="new_session",
            route_kind="auto_route",
            confidence=0.48,
            hop_depth=1,
            subject="Slow dashboard query",
            brief="Check query plan.",
            candidates=[
                {"to_bot_id": "manager-alpha", "target_session_key": "new", "label": "Alpha"},
                {"to_bot_id": "manager-beta", "target_session_key": "new", "label": "Beta"},
            ],
            state="proposed",
            pool=pool,
        )
        confirmed = await session_routing_ops.run(
            server,
            _op("/api/v1/session_routing/confirm_proposal"),
            {"event_id": ev_prop["id"], "to_bot_id": "manager-beta", "target_session_key": "new"},
            api_v1.OPERATOR,
            {},
        )
        assert confirmed["event"]["state"] == "routed"
        assert confirmed["event"]["to_bot_id"] == "manager-beta"
        assert confirmed["target_session"]["bot_id"] == "manager-beta"
        assert confirmed["correlation_id"] is not None

        # 5. reassign_bot transfers live session (with chat history, provider session_id, legacy task, and live worker).
        live_task_id = "task-reassign-1"
        await db_tasks.create_task(
            task_id=live_task_id,
            project_id=proj["id"],
            requirement="Original task",
            work_dir=str(tmp_path),
            title="Live migration task",
            manager_id="manager-alpha",
            pool=pool,
        )
        sess_key = f"task:web:{live_task_id}"
        await db_live_workers.set_task_coordinator(
            live_task_id, coordinator_mode="employee", coordinator_session_key=sess_key, pool=pool
        )
        await db_bot_sessions.sync_task_to_session(
            await db_tasks.get_task(live_task_id, pool=pool), pool=pool
        )
        # Simulate an active Claude runtime session_id on manager-alpha.
        await pool.execute(
            """
            UPDATE manager_sessions
            SET session_id = 'claude-sess-stale-123',
                runtime_type = 'claude-code',
                profile_id = 'prof-claude',
                provider_id = 'prov-anthropic'
            WHERE manager_id = 'manager-alpha' AND session_key = $1
            """,
            sess_key,
        )
        chat_sid = f"task-chat:{live_task_id}"
        await db_chat.claim_thread(chat_sid, "manager-alpha", pool=pool)
        await db_chat.save_message(
            session_id=chat_sid, message_id="m-u1", role="user", content="Please inspect checkout DB locks", pool=pool
        )
        await db_chat.save_message(
            session_id=chat_sid, message_id="m-a1", role="assistant", content="Found lock contention on orders table.", pool=pool
        )
        await db_live_workers.upsert_dispatch(
            {
                "id": "lw-reassign-1",
                "task_id": live_task_id,
                "manager_id": "manager-alpha",
                "coordinator_session_key": sess_key,
                "seat_key": "worker-1",
                "role_kind": "work",
                "role_key": "worker",
                "role_charter": "DB lock diagnostics",
                "title": "Worker 1",
                "spec": "Inspect DB locks",
                "worktree_mode": "shared",
                "work_dir": str(tmp_path),
                "state": "idle",
                "keep_open": False,
                "transport_mode": "duplex_chat",
                "project_id": proj["id"],
            },
            pool=pool,
        )

        reassigned = await session_routing_ops.run(
            server,
            _op("/api/v1/session_routing/reassign_bot"),
            {
                "from_bot_id": "manager-alpha",
                "session_key": sess_key,
                "to_bot_id": "manager-beta",
                "handoff_summary": "Handing off DB lock tuning to Beta.",
            },
            api_v1.OPERATOR,
            {},
        )
        assert reassigned["session"]["bot_id"] == "manager-beta"
        assert reassigned["route_event"]["route_kind"] == "reassigned"
        assert reassigned["learning_tag"] == "routing_correction:manager-alpha->manager-beta"
        assert "Found lock contention on orders table." in reassigned["handoff_brief"]
        assert "Handing off DB lock tuning to Beta." in reassigned["handoff_brief"]

        # Visible chat history preserved 100%, thread owner updated to manager-beta.
        assert await db_chat.thread_owner(chat_sid, pool=pool) == "manager-beta"
        msgs = await db_chat.list_messages(chat_sid, pool=pool)
        assert [m["message_id"] for m in msgs] == ["m-u1", "m-a1"]

        # Provider session_id & runtime cleared on manager_sessions, pending_handoff populated.
        raw_ms = await pool.fetchrow(
            "SELECT manager_id, session_id, runtime_type, profile_id, provider_id, pending_handoff "
            "FROM manager_sessions WHERE session_key = $1",
            sess_key,
        )
        assert raw_ms is not None
        assert raw_ms["manager_id"] == "manager-beta"
        assert raw_ms["session_id"] is None
        assert raw_ms["runtime_type"] is None
        assert raw_ms["profile_id"] is None
        assert raw_ms["provider_id"] is None
        assert "SESSION OWNERSHIP TRANSFER HANDOFF" in str(raw_ms["pending_handoff"])

        # Legacy task & live worker dispatches transferred to manager-beta.
        task_after = await db_tasks.get_task(live_task_id, pool=pool)
        assert task_after is not None and task_after["manager_id"] == "manager-beta"
        disp_after = await db_live_workers.get_dispatch("lw-reassign-1", pool=pool)
        assert disp_after is not None and disp_after["manager_id"] == "manager-beta"

    run_db(check, monkeypatch)
