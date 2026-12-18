from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from looper.agents.message import MessageType, planner_address
from looper.agents.project_execution import ProjectExecution
from looper.agents.room import (
    Member,
    MemberKind,
    MessageKind,
    Presence,
    ROOM_BATCH_SECONDS,
    ROOM_LOW_PRIORITY_COALESCE_SEC,
    RoomDelivery,
    RoomService,
    Seat,
)
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.tiers import worker


def test_zero_delay_default_constants() -> None:
    assert ROOM_BATCH_SECONDS == 0.05
    assert ROOM_LOW_PRIORITY_COALESCE_SEC == 3.0
    assert worker.ADDRESSED_INTERVAL_SEC == 0.05
    assert worker.DIRECT_PUSH_COALESCE_SEC == 0.05
    assert worker.REMINDER_INTERVAL_SEC == 5.0
    assert worker.BACKGROUND_REMINDER_INTERVAL_SEC == 5.0


def test_urgent_wake_preempts_slow_wake_while_deduplicating_equal_wakes() -> None:
    async def run() -> None:
        sent: list[object] = []

        class Bus:
            async def publish(self, envelope: object) -> None:
                sent.append(envelope)

        room = RoomService(bus=Bus())
        loop = asyncio.get_running_loop()
        started = loop.time()

        room.wake_planner_after("task-1", 30.0)
        slow_wake = room._wakes["task-1"]

        room.wake_planner_after("task-1", 0.02)
        fast_wake = room._wakes["task-1"]
        assert fast_wake is not slow_wake

        room.wake_planner_after("task-1", 0.02)
        assert room._wakes["task-1"] is fast_wake

        await asyncio.wait_for(fast_wake, 0.3)
        elapsed = loop.time() - started
        await asyncio.gather(slow_wake, return_exceptions=True)

        assert elapsed < 0.3
        assert slow_wake.done()
        assert len(sent) == 1
        assert sent[0].message_type is MessageType.ROOM_MESSAGE
        assert sent[0].target == planner_address("task-1")
        assert not room._wakes
        assert not room._wake_deadlines

    asyncio.run(run())


def test_interface_broadcast_is_urgent_and_preempts_slow_worker_retry(tmp_path, monkeypatch) -> None:
    from looper.agents.room import db_room

    async def run() -> None:
        # Backwards-compatible positional RoomDelivery constructor behavior
        assert RoomDelivery("a", 1, (1,), True, 0).is_urgent is True
        assert RoomDelivery("b", 2, (2,), False, 0).is_urgent is False

        seat = Seat("frontend@s2", "frontend", MemberKind.WORK, step_key="s2", run="w1")
        interface_row = {
            "id": 42,
            "sender_seat": "backend@s1",
            "sender_kind": MemberKind.WORK.value,
            "kind": MessageKind.INTERFACE.value,
            "body": "API now returns {status: 'ok'}",
            "audience": [],
            "audience_all": True,
            "refs": [],
            "reply_to": None,
            "created_at": datetime.now(timezone.utc),
        }
        monkeypatch.setattr(RoomService, "enabled", AsyncMock(return_value=True))
        monkeypatch.setattr(db_room, "last_read", AsyncMock(return_value=0))
        monkeypatch.setattr(db_room, "messages", AsyncMock(return_value=[interface_row]))

        iface_delivery = await RoomService().delivery("task-1", seat)
        assert iface_delivery is not None
        assert iface_delivery.addressed is False
        assert iface_delivery.urgent is True
        assert iface_delivery.is_urgent is True

        # Verify urgent interface delivery preempts a pending slow REMINDER_INTERVAL_SEC retry in < 0.3s
        pool = worker.WorkerPool(config=worker.WorkerConfig(), runtime_root=tmp_path)
        written: list[str] = []

        async def send(text: str, **kwargs: object) -> DeliveryResult:
            written.append(text)
            return DeliveryResult.ACCEPTED

        current_delivery = RoomDelivery("initial", 40, (40,), True, 0)

        async def next_delivery(after: int) -> RoomDelivery | None:
            return current_delivery if current_delivery.through > after else None

        pool._inputs["w1"] = SimpleNamespace(send=send)
        pool._reminders["w1"] = state = worker._Reminders(next_delivery=next_delivery, tools_running=1)

        assert await pool.remind("w1") is True
        assert written == ["initial"]

        # Schedule a non-urgent delivery right away -> hits slow REMINDER_INTERVAL_SEC (5.0s) retry timer
        current_delivery = RoomDelivery("background", 41, (41,), False, 0, urgent=False)
        assert await pool.remind("w1") is False
        slow_retry = state.retry
        assert slow_retry is not None and not slow_retry.done()

        # Wait past the 50ms urgent micro-batch interval, then deliver the urgent interface broadcast
        await asyncio.sleep(0.06)
        started = asyncio.get_running_loop().time()
        current_delivery = iface_delivery
        delivered = await asyncio.wait_for(pool.remind("w1"), 0.3)
        elapsed = asyncio.get_running_loop().time() - started
        await asyncio.gather(slow_retry, return_exceptions=True)

        assert delivered is True
        assert elapsed < 0.3
        assert slow_retry.cancelled()
        assert written == ["initial", iface_delivery.text]
        pool._drop_reminders("w1")

    asyncio.run(run())


def test_live_worker_room_hooks(monkeypatch) -> None:
    from looper.agents import room as room_mod

    async def run() -> None:
        bus_sent: list[object] = []

        class Bus:
            async def publish(self, envelope: object) -> None:
                bus_sent.append(envelope)

        pool_reminded: list[str] = []

        class FakeWorkerPool:
            def room_runs(self, task_id: str) -> dict[str, tuple[str, datetime]]:
                return {"run-s1": ("running", datetime.now(timezone.utc))}

            async def remind(self, run_id: str) -> bool:
                pool_reminded.append(run_id)
                return True

        live_reminded: list[tuple[str, str, str | None]] = []
        wake_results = [True, False]
        wake_calls: list[str] = []

        class FakeLivePool:
            async def remind_seat(self, task_id: str, seat: str, *, run_id: str | None = None) -> None:
                live_reminded.append((task_id, seat, run_id))

            async def wake_coordinator(self, task_id: str) -> bool:
                wake_calls.append(task_id)
                return wake_results.pop(0)

        monkeypatch.setattr(room_mod.db_tasks, "get_task", AsyncMock(return_value={"id": "t1", "status": "executing"}))
        monkeypatch.setattr(room_mod.db_projects, "get_project", AsyncMock(return_value=None))
        monkeypatch.setattr(room_mod.ProjectExecution, "for_task", classmethod(lambda cls, p, t: ProjectExecution()))
        monkeypatch.setattr(
            room_mod.db_steps,
            "list_steps",
            AsyncMock(return_value=[{"id": "s1", "step_key": "s1", "status": "running", "worker_id": "run-s1"}]),
        )
        monkeypatch.setattr(room_mod.db_room, "consults", AsyncMock(return_value=[]))

        live_member = Member("backend@w1", "backend", MemberKind.WORK, "w1", "running", Presence.ONLINE, run=None)
        dup_member = Member("worker@s1", "worker", MemberKind.WORK, "s1", "running", Presence.ONLINE, run="other")

        room = RoomService(bus=Bus(), worker_pool=FakeWorkerPool(), batch_seconds=0.01)
        room.live_worker_pool = FakeLivePool()

        # 1. Async live_workers_provider merges new seats and skips duplicates
        async def async_provider(task_id: str) -> list[Member]:
            assert task_id == "t1"
            return [dup_member, live_member]

        room.live_workers_provider = async_provider
        ctx = await room._context("t1")
        assert [m.seat for m in ctx.members] == ["worker@s1", "backend@w1"]
        assert ctx.member("worker@s1").run == "run-s1"

        # 2. Sync live_workers_provider also works
        room.live_workers_provider = lambda task_id: [live_member]
        ctx_sync = await room._context("t1")
        assert [m.seat for m in ctx_sync.members] == ["worker@s1", "backend@w1"]

        # 3. _remind calls live_worker_pool.remind_seat AND legacy worker_pool.remind when run is present
        await room._remind("t1", ctx.member("worker@s1"))
        await room._remind("t1", live_member)
        assert live_reminded == [("t1", "worker@s1", "run-s1"), ("t1", "backend@w1", None)]
        assert pool_reminded == ["run-s1"]

        # 4. wake_coordinator returning True suppresses legacy planner_address publish
        room.wake_planner_after("t1", 0.01)
        await asyncio.wait_for(room._wakes["t1"], 0.3)
        assert wake_calls == ["t1"]
        assert bus_sent == []

        # 5. wake_coordinator returning False falls through to legacy planner_address publish
        room.wake_planner_after("t1", 0.01)
        await asyncio.wait_for(room._wakes["t1"], 0.3)
        assert wake_calls == ["t1", "t1"]
        assert len(bus_sent) == 1
        assert bus_sent[0].target == planner_address("t1")

    asyncio.run(run())
