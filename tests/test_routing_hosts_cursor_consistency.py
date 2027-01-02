"""Consistency tests for session routing concurrency/lineage, execution host admission, and chat cursor ordering."""

from __future__ import annotations

import asyncio
import os
import types
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg
import pytest

from looper.agents import api_v1, remote_exec, task_workspaces
from looper.agents.http_server import AgentHTTPServer
from looper.agents.message import AgentAddress, MessageEnvelope, channel_address
from looper.agents.ops import Call, ErrorCode, OpError
from looper.agents.ops import delegate as delegate_ops
from looper.agents.ops.service import OpsScope, Turn
from looper.agents.v1_domains import session_routing_ops
from looper.db import bot_sessions as db_bot_sessions
from looper.db import chat as db_chat
from looper.db import connection as db_connection
from looper.db import credential_broker as db_broker
from looper.db import execution_hosts as db_execution_hosts
from looper.db import managers as db_managers
from looper.db import session_routing_events as db_session_routing


def _op(path: str) -> api_v1.Operation:
    for op in session_routing_ops.OPERATIONS:
        if op.path == path:
            return op
    raise AssertionError(f"missing v1 operation {path}")


class _InMemoryRouteStore:
    """In-memory stand-in for session_route_events supporting atomic claim/finalize/release."""

    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self.sessions: dict[tuple[str, str], dict[str, Any]] = {}
        self.created_sessions: list[dict[str, Any]] = []
        self._seq = 0

    def add_session(self, bot_id: str, session_key: str, *, title: str = "s") -> dict[str, Any]:
        chat_sid = session_key.removeprefix("workspace:web:")
        row = {
            "bot_id": bot_id,
            "bot_name": bot_id,
            "session_key": session_key,
            "chat_session_id": chat_sid,
            "kind": "workspace",
            "title": title,
            "project_id": None,
            "legacy_task_id": None,
            "lifecycle_state": "active",
        }
        self.sessions[(bot_id, session_key)] = row
        return row

    async def get_session(self, *, bot_id: str | None = None, session_key: str | None = None, **_kw):
        return self.sessions.get((str(bot_id), str(session_key)))

    async def create_session(self, *, bot_id: str, title: str | None = None, project_id: str | None = None, **_kw):
        self._seq += 1
        skey = f"workspace:web:ws-{self._seq:04d}"
        row = self.add_session(bot_id, skey, title=title or f"Session {self._seq}")
        row["project_id"] = project_id
        self.created_sessions.append(dict(row))
        return dict(row)

    async def get_route_event(self, event_id: str, **_kw):
        ev = self.events.get(event_id)
        return dict(ev) if ev is not None else None

    async def create_route_event(self, **kwargs):
        eid = kwargs.get("event_id") or f"sre-mem-{len(self.events) + 1}"
        row = {
            "id": eid,
            "source_bot_id": kwargs["source_bot_id"],
            "source_session_key": kwargs["source_session_key"],
            "source_message_id": kwargs.get("source_message_id"),
            "from_bot_id": kwargs["from_bot_id"],
            "to_bot_id": kwargs["to_bot_id"],
            "target_session_key": kwargs["target_session_key"],
            "target_mode": kwargs.get("target_mode", "new_session"),
            "route_kind": kwargs.get("route_kind", "auto_route"),
            "confidence": kwargs.get("confidence"),
            "hop_depth": kwargs.get("hop_depth", 1),
            "visited_sessions": list(kwargs.get("visited_sessions") or ()),
            "project_id": kwargs.get("project_id"),
            "subject": kwargs.get("subject", ""),
            "brief": kwargs.get("brief", ""),
            "handoff_summary": kwargs.get("handoff_summary"),
            "candidates": list(kwargs.get("candidates") or ()),
            "state": kwargs.get("state", "routed"),
            "rerouted_to_event_id": kwargs.get("rerouted_to_event_id"),
            "correlation_id": kwargs.get("correlation_id"),
        }
        self.events[eid] = row
        return dict(row)

    async def claim_route_event_for_confirm(
        self,
        event_id: str,
        *,
        to_bot_id: str,
        target_session_key: str,
        target_mode: str,
        correlation_id: str,
        visited_sessions=None,
        **_kw,
    ):
        ev = self.events.get(event_id)
        if ev is None or ev["state"] not in ("proposed", "needs_you") or ev.get("correlation_id") is not None:
            return None
        ev["to_bot_id"] = to_bot_id
        ev["target_session_key"] = target_session_key
        ev["target_mode"] = target_mode
        ev["correlation_id"] = correlation_id
        if visited_sessions is not None:
            ev["visited_sessions"] = list(visited_sessions)
        return dict(ev)

    async def finalize_route_event_delivery(
        self,
        event_id: str,
        *,
        correlation_id: str,
        to_bot_id: str | None = None,
        target_session_key: str | None = None,
        target_mode: str | None = None,
        visited_sessions=None,
        **_kw,
    ):
        ev = self.events.get(event_id)
        if ev is None or ev["state"] not in ("proposed", "needs_you") or ev.get("correlation_id") != correlation_id:
            return None
        ev["state"] = "routed"
        if to_bot_id is not None:
            ev["to_bot_id"] = to_bot_id
        if target_session_key is not None:
            ev["target_session_key"] = target_session_key
        if target_mode is not None:
            ev["target_mode"] = target_mode
        if visited_sessions is not None:
            ev["visited_sessions"] = list(visited_sessions)
        return dict(ev)

    async def release_route_event_claim(
        self,
        event_id: str,
        *,
        correlation_id: str,
        state: str | None = None,
        target_session_key: str | None = None,
        target_mode: str | None = None,
        handoff_summary: str | None = None,
        **_kw,
    ):
        ev = self.events.get(event_id)
        if ev is None or ev["state"] not in ("proposed", "needs_you") or ev.get("correlation_id") != correlation_id:
            return None
        ev["correlation_id"] = None
        if state is not None:
            ev["state"] = state
        if target_session_key is not None:
            ev["target_session_key"] = target_session_key
        if target_mode is not None:
            ev["target_mode"] = target_mode
        if handoff_summary is not None:
            ev["handoff_summary"] = handoff_summary
        return dict(ev)

    async def mark_route_event_state(self, event_id: str, **kwargs):
        ev = self.events.get(event_id)
        if ev is None:
            return None
        for k in (
            "state",
            "rerouted_to_event_id",
            "handoff_summary",
            "to_bot_id",
            "target_session_key",
            "target_mode",
            "correlation_id",
        ):
            if kwargs.get(k) is not None:
                ev[k] = kwargs[k]
        if kwargs.get("visited_sessions") is not None:
            ev["visited_sessions"] = list(kwargs["visited_sessions"])
        return dict(ev)

    async def find_route_event_by_source_message(
        self,
        *,
        source_bot_id: str,
        source_session_key: str,
        source_message_id: str,
        to_bot_id: str,
        subject: str | None = None,
        **_kw,
    ):
        for ev in reversed(list(self.events.values())):
            if (
                ev["source_bot_id"] == source_bot_id
                and ev["source_session_key"] == source_session_key
                and ev.get("source_message_id") == source_message_id
                and ev["to_bot_id"] == to_bot_id
                and (subject is None or ev["subject"] == subject)
            ):
                return dict(ev)
        return None


def _patch_in_memory_routing(monkeypatch: pytest.MonkeyPatch, store: _InMemoryRouteStore) -> None:
    monkeypatch.setattr(db_session_routing, "get_route_event", store.get_route_event)
    monkeypatch.setattr(db_session_routing, "create_route_event", store.create_route_event)
    monkeypatch.setattr(db_session_routing, "claim_route_event_for_confirm", store.claim_route_event_for_confirm)
    monkeypatch.setattr(db_session_routing, "finalize_route_event_delivery", store.finalize_route_event_delivery)
    monkeypatch.setattr(db_session_routing, "release_route_event_claim", store.release_route_event_claim)
    monkeypatch.setattr(db_session_routing, "mark_route_event_state", store.mark_route_event_state)
    monkeypatch.setattr(
        db_session_routing,
        "find_route_event_by_source_message",
        store.find_route_event_by_source_message,
    )
    monkeypatch.setattr(db_bot_sessions, "get_session", store.get_session)
    monkeypatch.setattr(db_bot_sessions, "create_session", store.create_session)

    async def _fake_get_manager(bid: str):
        return {"id": bid, "name": bid.title(), "enabled": True}

    async def _fake_archived():
        return set()

    monkeypatch.setattr(db_managers, "get_manager", _fake_get_manager)
    monkeypatch.setattr(session_routing_ops, "list_archived_manager_ids", _fake_archived)
    monkeypatch.setattr(delegate_ops, "list_archived_manager_ids", _fake_archived)


def test_concurrent_confirm_proposal_creates_single_session_and_single_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryRouteStore()
    _patch_in_memory_routing(monkeypatch, store)
    deliveries: list[dict[str, Any]] = []
    gate = asyncio.Event()

    class _SlowServer:
        async def _deliver_chat(self, **kwargs):
            deliveries.append(kwargs)
            await gate.wait()
            return {"correlation_id": kwargs["message_id"]}

    async def _run() -> None:
        ev = await store.create_route_event(
            event_id="sre-concurrent-1",
            source_bot_id="manager",
            source_session_key="main",
            from_bot_id="manager",
            to_bot_id="bot-b",
            target_session_key="new",
            target_mode="new_session",
            route_kind="auto_route",
            subject="Fix auth race",
            brief="Investigate concurrent session creation",
            state="proposed",
            candidates=[{"to_bot_id": "bot-b", "target_session_key": "new"}],
        )
        op = _op("/api/v1/session_routing/confirm_proposal")
        srv = _SlowServer()
        t1 = asyncio.create_task(
            session_routing_ops.run(srv, op, {"event_id": ev["id"], "to_bot_id": "bot-b", "target_session_key": "new"}, None, {})
        )
        await asyncio.sleep(0)
        # Second concurrent caller arrives while first is still delivering.
        with pytest.raises(OpError) as exc_info:
            await session_routing_ops.run(
                srv, op, {"event_id": ev["id"], "to_bot_id": "bot-b", "target_session_key": "new"}, None, {}
            )
        assert exc_info.value.code is ErrorCode.CONFLICT

        gate.set()
        res1 = await t1
        assert res1["event"]["state"] == "routed"
        assert len(store.created_sessions) == 1
        assert len(deliveries) == 1
        assert deliveries[0]["message_id"] == f"route-{ev['id']}"

        # Post-commit retry (e.g., lost HTTP response) returns the exact same receipt idempotently.
        res_retry = await session_routing_ops.run(
            srv, op, {"event_id": ev["id"], "to_bot_id": "bot-b", "target_session_key": "new"}, None, {}
        )
        assert res_retry["event"]["id"] == res1["event"]["id"]
        assert res_retry["target_session"]["session_key"] == res1["target_session"]["session_key"]
        assert res_retry["correlation_id"] == res1["correlation_id"]
        assert len(store.created_sessions) == 1
        assert len(deliveries) == 1

        # Retrying with a conflicting target bot is still rejected with CONFLICT.
        with pytest.raises(OpError) as conflict_exc:
            await session_routing_ops.run(
                srv, op, {"event_id": ev["id"], "to_bot_id": "bot-c", "target_session_key": "new"}, None, {}
            )
        assert conflict_exc.value.code is ErrorCode.CONFLICT

    asyncio.run(_run())


def test_confirm_proposal_delivery_failure_releases_claim_and_reuses_session_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryRouteStore()
    _patch_in_memory_routing(monkeypatch, store)
    attempts = 0

    class _FlakyServer:
        async def _deliver_chat(self, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transient bus outage")
            return {"correlation_id": kwargs["message_id"]}

    async def _run() -> None:
        ev = await store.create_route_event(
            event_id="sre-flaky-1",
            source_bot_id="manager",
            source_session_key="main",
            from_bot_id="manager",
            to_bot_id="bot-b",
            target_session_key="new",
            target_mode="new_session",
            route_kind="auto_route",
            subject="Retry delivery",
            brief="Should reuse created session on retry",
            state="proposed",
        )
        op = _op("/api/v1/session_routing/confirm_proposal")
        srv = _FlakyServer()

        with pytest.raises(RuntimeError, match="transient bus outage"):
            await session_routing_ops.run(srv, op, {"event_id": ev["id"]}, None, {})

        after_fail = await store.get_route_event(ev["id"])
        assert after_fail is not None
        assert after_fail["state"] == "proposed"
        assert after_fail["correlation_id"] is None
        assert len(store.created_sessions) == 1
        pinned_skey = store.created_sessions[0]["session_key"]
        assert after_fail["target_session_key"] == pinned_skey

        res = await session_routing_ops.run(srv, op, {"event_id": ev["id"]}, None, {})
        assert res["event"]["state"] == "routed"
        assert res["target_session"]["session_key"] == pinned_skey
        assert len(store.created_sessions) == 1

    asyncio.run(_run())


def test_confirm_proposal_bot_only_override_matches_unique_candidate_and_rejects_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryRouteStore()
    _patch_in_memory_routing(monkeypatch, store)
    store.add_session("bot-a", "workspace:web:ws-a", title="A")
    store.add_session("bot-b", "workspace:web:ws-b", title="B")
    store.add_session("bot-b", "workspace:web:ws-b2", title="B2")

    class _OkServer:
        async def _deliver_chat(self, **kwargs):
            return {"correlation_id": kwargs["message_id"]}

    async def _run() -> None:
        op = _op("/api/v1/session_routing/confirm_proposal")
        srv = _OkServer()

        # 1. Unique candidate for bot-b: passing only to_bot_id='bot-b' picks bot-b's session ws-b (NOT bot-a's ws-a).
        ev1 = await store.create_route_event(
            event_id="sre-cand-unique",
            source_bot_id="manager",
            source_session_key="main",
            from_bot_id="manager",
            to_bot_id="bot-a",
            target_session_key="workspace:web:ws-a",
            target_mode="existing_session",
            route_kind="auto_route",
            subject="Pick B",
            brief="Route to B",
            state="proposed",
            candidates=[
                {"to_bot_id": "bot-a", "target_session_key": "workspace:web:ws-a"},
                {"to_bot_id": "bot-b", "target_session_key": "workspace:web:ws-b"},
            ],
        )
        res1 = await session_routing_ops.run(srv, op, {"event_id": ev1["id"], "to_bot_id": "bot-b"}, None, {})
        assert res1["event"]["to_bot_id"] == "bot-b"
        assert res1["event"]["target_session_key"] == "workspace:web:ws-b"
        assert res1["target_session"]["bot_id"] == "bot-b"

        # 2. Ambiguous candidates for bot-b: passing only to_bot_id='bot-b' is rejected.
        ev2 = await store.create_route_event(
            event_id="sre-cand-ambig",
            source_bot_id="manager",
            source_session_key="main",
            from_bot_id="manager",
            to_bot_id="bot-a",
            target_session_key="workspace:web:ws-a",
            target_mode="existing_session",
            route_kind="auto_route",
            subject="Ambiguous B",
            brief="Two B sessions",
            state="proposed",
            candidates=[
                {"to_bot_id": "bot-b", "target_session_key": "workspace:web:ws-b"},
                {"to_bot_id": "bot-b", "target_session_key": "workspace:web:ws-b2"},
            ],
        )
        with pytest.raises(OpError) as ambig_exc:
            await session_routing_ops.run(srv, op, {"event_id": ev2["id"], "to_bot_id": "bot-b"}, None, {})
        assert ambig_exc.value.code is ErrorCode.INVALID

        # 3. Non-candidate bot-c without explicit target_session_key is rejected (never grafts bot-a's ws-a).
        with pytest.raises(OpError) as noncand_exc:
            await session_routing_ops.run(srv, op, {"event_id": ev2["id"], "to_bot_id": "bot-c"}, None, {})
        assert noncand_exc.value.code is ErrorCode.INVALID

        # 4. Selecting by candidate_index resolves the exact candidate pair cleanly.
        res2 = await session_routing_ops.run(srv, op, {"event_id": ev2["id"], "candidate_index": 1}, None, {})
        assert res2["event"]["to_bot_id"] == "bot-b"
        assert res2["event"]["target_session_key"] == "workspace:web:ws-b2"

    asyncio.run(_run())


def test_http_deliver_chat_propagates_visited_sessions_and_blocks_bounce_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryRouteStore()
    _patch_in_memory_routing(monkeypatch, store)
    store.add_session("bot-b", "workspace:web:ws-b", title="B")

    published: list[MessageEnvelope] = []

    class _FakeBus:
        async def publish(self, env: MessageEnvelope) -> None:
            published.append(env)

    class _FakeWebAdapter:
        channel_id = "channel-web"
        _address = channel_address("web", "channel-web")

        def __init__(self) -> None:
            self._bus = _FakeBus()

        async def begin_reply(self, session_id: str | None, message_id: str | None, *, persist: bool = True) -> str:
            return message_id or "corr-1"

    async def _noop_save_message(**_kw):
        return None

    monkeypatch.setattr(db_chat, "save_message", _noop_save_message)

    async def _run() -> None:
        # Build a real HttpServer instance (without binding a socket) to exercise the formal _deliver_chat path.
        http_srv = object.__new__(AgentHTTPServer)
        http_srv._web_adapter = _FakeWebAdapter()

        ev = await store.create_route_event(
            event_id="sre-lineage-1",
            source_bot_id="bot-a",
            source_session_key="workspace:web:ws-a",
            from_bot_id="bot-a",
            to_bot_id="bot-b",
            target_session_key="workspace:web:ws-b",
            target_mode="existing_session",
            route_kind="transfer",
            visited_sessions=["bot-a:workspace:web:ws-a"],
            subject="Check billing",
            brief="Please inspect invoice pipeline",
            state="proposed",
        )
        op = _op("/api/v1/session_routing/confirm_proposal")
        await session_routing_ops.run(http_srv, op, {"event_id": ev["id"]}, None, {})

        assert len(published) == 1
        delivered_env = published[0]
        assert delivered_env.metadata["route_event_id"] == ev["id"]
        assert delivered_env.metadata["hop_depth"] == 0
        assert "bot-a:workspace:web:ws-a" in delivered_env.metadata["visited_sessions"]
        assert "bot-b:workspace:web:ws-b" in delivered_env.metadata["visited_sessions"]

        # Now Bot B tries to auto-route back to Bot A using the received envelope: must escalate to needs_you!
        async def _always_operator(_turn) -> bool:
            return True

        monkeypatch.setattr("looper.agents.ops.service.operator_call", _always_operator)
        turn = Turn(
            channel="web",
            channel_id="channel-web",
            chat="ws-b",
            sender="operator",
            message_id="msg-b-1",
            envelope=delivered_env,
        )
        platform = types.SimpleNamespace(bus=_FakeBus(), managers=None)
        call = Call(
            arguments={
                "to_bot_id": "bot-a",
                "target_session_key": "new",
                "subject": "Bounce back to A",
                "brief": "Sending back to A",
                "confidence": 0.95,
            },
            turn=turn,
            platform=platform,
            scope=types.SimpleNamespace(manager_id="bot-b"),
        )
        bounce_res = await delegate_ops._run_route_session(call)
        assert bounce_res["status"] == "needs_you"
        assert bounce_res["reason"] == "cycle_detected"

    asyncio.run(_run())


def test_direct_route_publish_failure_does_not_leave_routed_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryRouteStore()
    _patch_in_memory_routing(monkeypatch, store)
    store.add_session("bot-b", "workspace:web:ws-b", title="B")

    async def _always_operator(_turn) -> bool:
        return True

    monkeypatch.setattr("looper.agents.ops.service.operator_call", _always_operator)

    class _FailingBus:
        async def publish(self, _env: MessageEnvelope) -> None:
            raise ConnectionError("bus broker down")

    async def _run() -> None:
        turn = Turn(
            channel="web",
            channel_id="channel-web",
            chat="main",
            sender="operator",
            message_id="msg-direct-1",
            envelope=None,
        )
        platform = types.SimpleNamespace(bus=_FailingBus(), managers=None)
        call = Call(
            arguments={
                "to_bot_id": "bot-b",
                "target_session_key": "workspace:web:ws-b",
                "subject": "Handle incident",
                "brief": "Triage alert",
                "confidence": 0.95,
            },
            turn=turn,
            platform=platform,
            scope=types.SimpleNamespace(manager_id="manager"),
        )
        with pytest.raises(OpError) as exc_info:
            await delegate_ops._run_route_session(call)
        assert exc_info.value.code is ErrorCode.UNAVAILABLE

        assert len(store.events) == 1
        only_ev = next(iter(store.events.values()))
        assert only_ev["state"] != "routed"
        assert only_ev["state"] == "needs_you"
        assert only_ev["correlation_id"] is None

        # Retry with a healthy bus reuses the same event and transitions it cleanly to routed.
        published: list[MessageEnvelope] = []

        class _HealthyBus:
            async def publish(self, env: MessageEnvelope) -> None:
                published.append(env)

        call_retry = Call(
            arguments=call.arguments,
            turn=turn,
            platform=types.SimpleNamespace(bus=_HealthyBus(), managers=None),
            scope=types.SimpleNamespace(manager_id="manager"),
        )
        ok_res = await delegate_ops._run_route_session(call_retry)
        assert ok_res["status"] == "routed"
        assert ok_res["event_id"] == only_ev["id"]
        assert len(store.events) == 1
        assert store.events[only_ev["id"]]["state"] == "routed"
        assert len(published) == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Disposable PostgreSQL integration tests (host admission + chat cursor order)
# ---------------------------------------------------------------------------


def _pg_url() -> str | None:
    return (os.environ.get("LOOPER_TEST_DATABASE_URL") or "").strip() or None


@pytest.mark.skipif(_pg_url() is None, reason="LOOPER_TEST_DATABASE_URL not set")
def test_pg_execution_host_concurrency_admission_serializes_last_slot() -> None:
    url = _pg_url()
    assert url is not None

    async def _run() -> None:
        pool = await asyncpg.create_pool(url, min_size=2, max_size=6)
        try:
            async with pool.acquire() as conn:
                await db_connection.ensure_schema(conn)
            await db_execution_hosts.set_remote_execution_enabled(True, pool=pool)
            await db_broker.update_config(enabled=True, pool=pool)

            host = await db_execution_hosts.upsert_host(
                name="devbox-cap-test",
                host_kind="ssh_devbox",
                ssh_host="dev@devbox.example.com",
                remote_workdir="~/repo",
                max_concurrent_runs=1,
                enabled=True,
                pool=pool,
            )
            hid = host["host_id"]

            # Two concurrent callers contending for the single slot: strictly one succeeds, one raises capacity error.
            async def _attempt(run_id: str) -> str:
                try:
                    await task_workspaces.resolve_task_execution_target(
                        {"id": f"task-{run_id}", "execution_host_id": hid},
                        admit_run_id=run_id,
                        pool=pool,
                    )
                    return f"admitted:{run_id}"
                except remote_exec.RemoteHostCapacityError as exc:
                    assert exc.code == "host_capacity_exceeded"
                    assert exc.max_concurrent_runs == 1
                    return f"rejected:{run_id}"

            outcomes = await asyncio.gather(_attempt("run-1"), _attempt("run-2"))
            admitted = [o for o in outcomes if o.startswith("admitted:")]
            rejected = [o for o in outcomes if o.startswith("rejected:")]
            assert len(admitted) == 1
            assert len(rejected) == 1

            winner_run = admitted[0].split(":", 1)[1]
            loser_run = rejected[0].split(":", 1)[1]

            # Idempotent re-acquire by the same run_id succeeds without consuming a second slot.
            target = await task_workspaces.resolve_task_execution_target(
                {"id": f"task-{winner_run}", "execution_host_id": hid},
                admit_run_id=winner_run,
                pool=pool,
            )
            assert target.host_id == hid

            # Releasing the winner's slot lets the loser acquire immediately.
            assert await task_workspaces.release_task_execution_slot(hid, winner_run, pool=pool) is True
            target2 = await task_workspaces.resolve_task_execution_target(
                {"id": f"task-{loser_run}", "execution_host_id": hid},
                admit_run_id=loser_run,
                pool=pool,
            )
            assert target2.host_id == hid

            # Reconciling with an empty active_run_ids set prunes stale slots cleanly.
            summary = await db_execution_hosts.reconcile_host_run_slots(
                host_id=hid,
                active_run_ids=[],
                pool=pool,
            )
            assert summary["pruned"] >= 1
            assert await db_execution_hosts.list_active_host_runs(hid, pool=pool) == []
            assert await db_execution_hosts.delete_host(hid, pool=pool) is True
        finally:
            await db_execution_hosts.set_remote_execution_enabled(False, pool=pool)
            await db_broker.update_config(enabled=False, pool=pool)
            await pool.close()

    asyncio.run(_run())


@pytest.mark.skipif(_pg_url() is None, reason="LOOPER_TEST_DATABASE_URL not set")
def test_pg_chat_messages_incremental_cursor_never_skips_concurrent_late_commit() -> None:
    url = _pg_url()
    assert url is not None

    async def _run() -> None:
        pool = await asyncpg.create_pool(url, min_size=3, max_size=6)
        try:
            async with pool.acquire() as conn:
                await db_connection.ensure_schema(conn)
            session_id = "cursor-order-test-session"

            # Seed an initial message so incremental polling starts from a known cursor.
            await db_chat.save_message(
                session_id=session_id,
                message_id="m-0",
                role="user",
                content="seed",
                pool=pool,
            )

            tx_a_inserted = asyncio.Event()
            release_tx_a = asyncio.Event()

            async def _tx_a() -> None:
                async with pool.acquire() as conn, conn.transaction():
                    await db_chat.save_message(
                        session_id=session_id,
                        message_id="m-a",
                        role="user",
                        content="from tx A",
                        pool=conn,
                    )
                    tx_a_inserted.set()
                    await release_tx_a.wait()

            async def _tx_b() -> None:
                await tx_a_inserted.wait()
                await db_chat.save_message(
                    session_id=session_id,
                    message_id="m-b",
                    role="assistant",
                    content="from tx B",
                    pool=pool,
                )

            task_a = asyncio.create_task(_tx_a())
            task_b = asyncio.create_task(_tx_b())
            await tx_a_inserted.wait()
            await asyncio.sleep(0.05)

            # While tx A holds the per-session advisory lock, tx B cannot commit ahead of A.
            page1, _ = await db_chat.messages_page(session_id, after="m-0", limit=10, pool=pool)
            assert [m["message_id"] for m in page1] == []

            release_tx_a.set()
            await asyncio.gather(task_a, task_b)

            # Incremental polling from m-0 sees BOTH m-a and m-b in strict commit order.
            seen: list[str] = []
            cursor = "m-0"
            for _ in range(4):
                page, has_more = await db_chat.messages_page(session_id, after=cursor, limit=1, pool=pool)
                if not page:
                    break
                seen.extend(m["message_id"] for m in page)
                cursor = page[-1]["message_id"]
                if not has_more:
                    break
            assert seen == ["m-a", "m-b"]
        finally:
            await db_execution_hosts.set_remote_execution_enabled(False, pool=pool)
            await db_broker.update_config(enabled=False, pool=pool)
            await pool.close()

    asyncio.run(_run())
