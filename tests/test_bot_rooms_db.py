"""PostgreSQL integration tests for Track B: Multi-Bot Group Rooms (Migration 2950)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import bot_collab_guards as guards
from looper.agents import bot_rooms as bot_rooms_service
from looper.agents import work_items as work_items_service
from looper.agents.broadcast import Broadcaster
from looper.agents.ops import ErrorCode, OpError, PublicOpError
from looper.agents.ops import bot_rooms as ops_bot_rooms
from looper.agents.v1_domains import bot_rooms as v1_bot_rooms
from looper.db import bot_rooms as db_bot_rooms
from looper.db import managers as db_managers
from looper.db import system_settings as db_settings
from looper.db import work_items as db_work_items
from looper.db.migrations import bot_group_rooms as mig_2950
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


class _FakeBus:
    def __init__(self, *, fail_times: int = 0) -> None:
        self.published: list[Any] = []
        self._fail_remaining = fail_times

    async def publish(self, envelope: Any) -> None:
        if self._fail_remaining > 0:
            self._fail_remaining -= 1
            raise RuntimeError("simulated bus outage")
        self.published.append(envelope)


def _op(op_id: str):
    return next(op for op in v1_bot_rooms.OPERATIONS if op.operation_id == op_id)


async def _seed_bots(pool: Any, *, enable_rooms: bool = True) -> None:
    async with pool.acquire() as conn:
        for bot_id, name, enabled, alias in (
            ("manager-coord", "Coordinator Bot", True, "coord"),
            ("manager-alpha", "Alpha Bot", True, "alpha"),
            ("manager-beta", "Beta Bot", True, "beta"),
            ("manager-gamma", "Gamma Bot", True, "gamma"),
            ("manager-delta", "Delta Bot", True, "delta"),
            ("manager-disabled", "Disabled Bot", False, "disabled"),
            ("manager-archived", "Archived Bot", True, "archived"),
        ):
            await db_managers.insert_manager(
                {
                    "id": bot_id,
                    "name": name,
                    "description": f"{name} description",
                    "system_prompt": f"You are {name}.",
                    "profile_id": None,
                    "tools": "all",
                    "task_scope": "all",
                    "task_policy": "free",
                    "enabled": enabled,
                    "idle_timeout_seconds": 0,
                    "scope_project_ids": [],
                    "routing_aliases": [alias],
                    "routing_hint": f"Handles {alias}",
                },
                conn=conn,
            )
    await db_settings.put_settings({"managers.archived_ids": '["manager-archived"]'}, pool=pool)
    if enable_rooms:
        await bot_rooms_service.set_settings(
            enabled_value=True,
            default_max_wakes_per_message=2,
            default_max_auto_rounds=6,
            pool=pool,
        )


def test_migration_2950_rollback_and_reapply(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        async with pool.acquire() as conn:
            assert await mig_2950.pending(conn) is False
            await conn.execute(mig_2950.rollback_ddl)
            assert await mig_2950.pending(conn) is True
            assert await mig_2950.apply(conn, sql="", state="clean") is True
            assert await mig_2950.pending(conn) is False
            # Idempotent second apply
            assert await mig_2950.apply(conn, sql="", state="clean") is False

    run_db(test, monkeypatch)


def test_default_off_fail_closed_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool, enable_rooms=False)
        server = SimpleNamespace(_bus=_FakeBus(), _broadcaster=Broadcaster())

        # Settings read works while off and returns defaults
        cfg = await v1_bot_rooms.run(server, _op("bot_rooms.settings_get"), {}, None, {})
        assert cfg == {
            "enabled": False,
            "default_max_wakes_per_message": 2,
            "default_max_auto_rounds": 6,
        }

        # All other endpoints fail-closed with 403 FORBIDDEN (feature_disabled)
        for op_id, args in (
            ("bot_rooms.list", {}),
            ("bot_rooms.create", {"name": "Blocked", "member_bot_ids": ["manager-alpha"]}),
            ("bot_rooms.get", {"room_id": "bgr_000000000000"}),
            ("bot_rooms.members_update", {"room_id": "bgr_000000000000"}),
            ("bot_rooms.post", {"room_id": "bgr_000000000000", "body": "hi"}),
            ("bot_rooms.archive", {"room_id": "bgr_000000000000"}),
        ):
            with pytest.raises(PublicOpError) as exc_info:
                await v1_bot_rooms.run(server, _op(op_id), args, None, {})
            assert exc_info.value.code == ErrorCode.FORBIDDEN
            assert exc_info.value.details.get("reason") == "feature_disabled"

    run_db(test, monkeypatch)


def test_room_creation_work_item_linkage_and_member_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        await work_items_service.set_enabled(True, pool=pool)
        wi, _ = await work_items_service.create_work_item(
            title="Track B Group Room Coordination",
            summary="Coordinate schema and routing",
            status="in_progress",
            manager_id="manager-coord",
            created_by="operator",
            pool=pool,
        )

        # Disabled or archived bots cannot be added to a room
        with pytest.raises(PublicOpError) as exc_disabled:
            await bot_rooms_service.create_room(
                name="Bad Room",
                member_bot_ids=["manager-disabled"],
                pool=pool,
            )
        assert exc_disabled.value.code == ErrorCode.NOT_FOUND

        with pytest.raises(PublicOpError) as exc_archived:
            await bot_rooms_service.create_room(
                name="Bad Room 2",
                member_bot_ids=["manager-archived"],
                pool=pool,
            )
        assert exc_archived.value.code == ErrorCode.NOT_FOUND

        created = await bot_rooms_service.create_room(
            name="Architecture Sync",
            topic="Review v2.19.0 room fanout",
            member_bot_ids=["manager-coord", "manager-alpha", "manager-beta"],
            coordinator_bot_id="manager-coord",
            work_item_id=wi["item_id"],
            pool=pool,
        )
        room = created["room"]
        members = created["members"]
        assert room["room_id"].startswith("bgr_")
        assert room["work_item_id"] == wi["item_id"]
        assert room["max_wakes_per_message"] == 2
        assert room["max_auto_rounds"] == 6
        assert [m["bot_id"] for m in members] == ["manager-coord", "manager-alpha", "manager-beta"]
        assert members[0]["role"] == "coordinator"

        # Work Item link exists with target_kind='bot_group_room'
        wi_bundle = await db_work_items.get_item(wi["item_id"], include_links=True, pool=pool)
        links = wi_bundle["links"]
        assert any(
            lnk["target_kind"] == "bot_group_room" and lnk["target_ref"] == room["room_id"]
            for lnk in links
        )

    run_db(test, monkeypatch)


def test_bounded_fanout_anti_echo_sse_and_idempotency(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        bus = _FakeBus()
        broadcaster = Broadcaster()
        q = broadcaster.subscribe_events("*")
        limiter = guards.BotCollabRateLimiter()

        created = await bot_rooms_service.create_room(
            name="Fanout Room",
            member_bot_ids=[
                "manager-coord",
                "manager-alpha",
                "manager-beta",
                "manager-gamma",
                "manager-delta",
            ],
            coordinator_bot_id="manager-coord",
            max_wakes_per_message=2,
            pool=pool,
        )
        room_id = created["room"]["room_id"]

        # 1. Bot mentions 4 peers -> bounded fanout wakes only first 2
        res = await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-coord",
            body="@alpha @beta @gamma @delta please inspect migration 2950?",
            idempotency_key="room-idem-1",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert res["deduplicated"] is False
        assert res["woken_bots"] == ["manager-alpha", "manager-beta"]
        assert res["suppressed_bots"] == ["manager-gamma", "manager-delta"]
        assert res["message"]["wake_suppressed_reason"] == "fanout_capped"
        assert len(bus.published) == 2
        assert {e.target.agent_id for e in bus.published} == {"manager-alpha", "manager-beta"}
        assert all("bot_room_wake" in e.metadata for e in bus.published)

        # SSE event emitted with bot_room.message schema
        _event_id, _task_scope, sse_event = q.get_nowait()
        assert sse_event["type"] == "bot_room.message"
        assert sse_event["room_id"] == room_id
        assert sse_event["woken_bots"] == ["manager-alpha", "manager-beta"]
        assert sse_event["suppressed_bots"] == ["manager-gamma", "manager-delta"]
        assert sse_event["wake_suppressed_reason"] == "fanout_capped"

        # 2. Idempotent duplicate post -> deduplicated=True, no extra bus wake
        dup = await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-coord",
            body="@alpha @beta @gamma @delta please inspect migration 2950?",
            idempotency_key="room-idem-1",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert dup["deduplicated"] is True
        assert dup["message"]["message_id"] == res["message"]["message_id"]
        assert len(bus.published) == 2

        # 3. Pure polite ack echo from bot -> persisted, zero wakes, zero outbox rows
        ack_res = await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-alpha",
            body="@coord 收到，谢谢！",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert ack_res["woken_bots"] == []
        assert ack_res["suppressed_bots"] == ["manager-coord"]
        assert ack_res["message"]["wake_suppressed_reason"] == "polite_ack_echo"
        assert len(bus.published) == 2

        # 4. Status update without @mention -> persisted, zero wakes
        status_res = await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-beta",
            body="Status: unit tests are running locally.",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert status_res["woken_bots"] == []
        assert status_res["message"]["wake_suppressed_reason"] == "no_explicit_mention"
        assert len(bus.published) == 2

    run_db(test, monkeypatch)


def test_auto_round_circuit_breaker_system_summary_and_operator_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        bus = _FakeBus()
        broadcaster = Broadcaster()
        limiter = guards.BotCollabRateLimiter()

        created = await bot_rooms_service.create_room(
            name="PingPong Guard Room",
            member_bot_ids=["manager-coord", "manager-alpha", "manager-beta"],
            coordinator_bot_id="manager-coord",
            max_auto_rounds=2,
            pool=pool,
        )
        room_id = created["room"]["room_id"]

        # Round 1: alpha -> beta (auto_round_count becomes 1 == max_auto_rounds - 1 -> convergence nudge!)
        r1 = await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-alpha",
            body="@beta can you check step 1?",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert r1["woken_bots"] == ["manager-beta"]
        assert r1["room"]["auto_round_count"] == 1
        assert bus.published[-1].metadata["bot_room_wake"]["convergence_nudge"] is True
        assert "[CONVERGENCE NUDGE]" in bus.published[-1].payload["text"]

        # Round 2: beta -> alpha (auto_round_count becomes 2)
        r2 = await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-beta",
            body="@alpha what about step 2?",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert r2["woken_bots"] == ["manager-alpha"]
        assert r2["room"]["auto_round_count"] == 2

        # Round 3: alpha -> beta -> BLOCKED by auto_round_limit, system convergence message appended!
        prev_published = len(bus.published)
        r3 = await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-alpha",
            body="@beta one more follow-up?",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert r3["woken_bots"] == []
        assert r3["suppressed_bots"] == ["manager-beta"]
        assert r3["message"]["wake_suppressed_reason"] == "auto_round_limit"
        assert r3["system_message"] is not None
        assert r3["system_message"]["sender_kind"] == "system"
        assert len(bus.published) == prev_published

        # Operator posts without @mention -> resets auto_round_count to 0 and wakes coordinator
        r_op = await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="operator",
            sender_id="operator",
            body="Let us finalize and ship.",
            bus=bus,
            broadcaster=broadcaster,
            rate_limiter=limiter,
            pool=pool,
        )
        assert r_op["room"]["auto_round_count"] == 0
        assert r_op["woken_bots"] == ["manager-coord"]

    run_db(test, monkeypatch)


def test_durable_outbox_recovery_and_dead_letter(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        created = await bot_rooms_service.create_room(
            name="Outbox Room",
            member_bot_ids=["manager-alpha", "manager-beta"],
            pool=pool,
        )
        room_id = created["room"]["room_id"]

        # Simulate bus failure during initial post -> outbox remains pending
        failing_bus = _FakeBus(fail_times=1)
        await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-alpha",
            body="@beta please verify durability?",
            bus=failing_bus,
            pool=pool,
        )
        assert len(failing_bus.published) == 0
        pending = await db_bot_rooms.list_pending_outbox(pool=pool)
        assert len(pending) == 1
        assert pending[0]["attempts"] == 1

        # Restart recovery replays pending outbox row
        healthy_bus = _FakeBus()
        stats = await bot_rooms_service.reconcile_pending_wakes(bus=healthy_bus, pool=pool)
        assert stats == {"dispatched": 1, "failed": 0, "dead_letter": 0}
        assert len(healthy_bus.published) == 1
        assert await db_bot_rooms.list_pending_outbox(pool=pool) == []

        # Permanent outage transitions outbox to dead_letter after max_attempts
        always_fail = _FakeBus(fail_times=10)
        await bot_rooms_service.post_message(
            room_id=room_id,
            sender_kind="bot",
            sender_id="manager-alpha",
            body="@beta second message?",
            bus=None,  # enqueue only
            pool=pool,
        )
        dispatcher = bot_rooms_service.BotRoomWakeDispatcher(bus=always_fail, max_attempts=2)
        s1 = await dispatcher.dispatch_pending(pool=pool)
        assert s1 == {"dispatched": 0, "failed": 1, "dead_letter": 0}
        s2 = await dispatcher.dispatch_pending(pool=pool)
        assert s2 == {"dispatched": 0, "failed": 1, "dead_letter": 1}
        assert await db_bot_rooms.list_pending_outbox(max_attempts=2, pool=pool) == []

    run_db(test, monkeypatch)


def test_member_updates_observer_restrictions_archive_and_agent_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        await _seed_bots(pool)
        bus = _FakeBus()
        broadcaster = Broadcaster()
        server = SimpleNamespace(_bus=bus, _broadcaster=broadcaster)

        # Create via v1 domain
        created = await v1_bot_rooms.run(
            server,
            _op("bot_rooms.create"),
            {
                "name": "Ops Room",
                "member_bot_ids": ["manager-alpha", "manager-beta"],
                "coordinator_bot_id": "manager-alpha",
            },
            None,
            {},
        )
        room_id = created["room"]["room_id"]

        # Add gamma as observer and mute beta
        updated = await v1_bot_rooms.run(
            server,
            _op("bot_rooms.members_update"),
            {
                "room_id": room_id,
                "add_bot_ids": ["manager-gamma"],
                "roles": {"manager-gamma": "observer"},
                "muted": {"manager-beta": True},
            },
            None,
            {},
        )
        by_id = {m["bot_id"]: m for m in updated["members"]}
        assert by_id["manager-gamma"]["role"] == "observer"
        assert by_id["manager-beta"]["muted"] is True

        # Observer cannot post via agent tool
        obs_scope = SimpleNamespace(manager_id="manager-gamma")
        platform = SimpleNamespace(bus=bus, broadcaster=broadcaster)
        with pytest.raises(OpError) as exc_obs:
            await ops_bot_rooms.BOT_ROOM_POST_TOOL.run(
                SimpleNamespace(
                    arguments={"room_id": room_id, "body": "@alpha hi?"},
                    scope=obs_scope,
                    platform=platform,
                )
            )
        assert exc_obs.value.code == ErrorCode.FORBIDDEN
        assert exc_obs.value.details.get("reason") == "observer_cannot_post"

        # Active member posts via agent tool -> muted beta is suppressed
        alpha_scope = SimpleNamespace(manager_id="manager-alpha")
        post_out = await ops_bot_rooms.BOT_ROOM_POST_TOOL.run(
            SimpleNamespace(
                arguments={"room_id": room_id, "body": "@beta please check?"},
                scope=alpha_scope,
                platform=platform,
            )
        )
        assert post_out["woken_bots"] == []
        assert post_out["suppressed_bots"] == ["manager-beta"]
        assert post_out["wake_suppressed_reason"] == "observer_or_muted"

        # Read & members tools work
        read_out = await ops_bot_rooms.BOT_ROOM_READ_TOOL.run(
            SimpleNamespace(
                arguments={"room_id": room_id, "limit": 10},
                scope=alpha_scope,
                platform=platform,
            )
        )
        assert len(read_out["messages"]) == 1

        members_out = await ops_bot_rooms.BOT_ROOM_MEMBERS_TOOL.run(
            SimpleNamespace(
                arguments={"room_id": room_id},
                scope=alpha_scope,
                platform=platform,
            )
        )
        assert len(members_out["members"]) == 3

        # Archive room -> further posts fail with 409 CONFLICT (room_archived)
        archived = await v1_bot_rooms.run(server, _op("bot_rooms.archive"), {"room_id": room_id}, None, {})
        assert archived["room"]["status"] == "archived"

        with pytest.raises(PublicOpError) as exc_arch:
            await v1_bot_rooms.run(
                server,
                _op("bot_rooms.post"),
                {"room_id": room_id, "body": "@alpha wake up"},
                None,
                {},
            )
        assert exc_arch.value.code == ErrorCode.CONFLICT
        assert exc_arch.value.details.get("reason") == "room_archived"

    run_db(test, monkeypatch)
