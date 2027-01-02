"""Regression tests for Credential Broker, Dashboard backend projection, and CLI streaming resilience."""

from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import h11
import pytest

from looper import loopercli
from looper.agents import api_v1, credential_broker, serve, work_items
from looper.agents.credential_broker.leases import LeaseStore, LeaseVerificationError
from looper.agents.credential_broker.server import HostCredentialBrokerServer
from looper.agents.credential_broker.upstream import UpstreamCredential
from looper.agents.live_workers import LiveWorkerPool, WorkerSessionSpec, _LiveHandle
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import dashboard
from tests.test_loopercli import Server, _send, write_client_file


# ---------------------------------------------------------------------------
# 1. Credential Broker streaming deadlines, renewal, shutdown, UDS, pruning
# ---------------------------------------------------------------------------


class _DummyWriter:
    def __init__(self, *, block_drain: bool = False) -> None:
        self._closing = False
        self._block_drain = block_drain
        self.written = bytearray()
        self.drain_event = asyncio.Event()
        self.is_closing_checks = 0

    def write(self, data: bytes) -> None:
        self.written.extend(data)

    async def drain(self) -> None:
        if self._block_drain:
            await self.drain_event.wait()

    def is_closing(self) -> bool:
        self.is_closing_checks += 1
        return self._closing

    def close(self) -> None:
        self._closing = True


class _FakeHeaders:
    def __init__(self, items: list[tuple[bytes, bytes]]) -> None:
        self.raw = items

    def __contains__(self, key: str) -> bool:
        k = key.lower().encode("latin-1")
        return any(rk.lower() == k for rk, _ in self.raw)


def test_broker_proxy_aborts_silent_upstream_when_downstream_closes(tmp_path: Path) -> None:
    async def _run() -> None:
        store = LeaseStore()
        issued = await store.issue_lease(
            run_id="run-stream-disconnect",
            provider_id="prov-a",
            runtime_type="claude-code",
            allowed_upstream_host="api.example.com",
            upstream_base_url="https://api.example.com",
            ttl_seconds=120,
        )
        broker = HostCredentialBrokerServer(
            tmp_path,
            lease_store=store,
            first_byte_timeout_s=5.0,
            stream_idle_timeout_s=5.0,
            write_timeout_s=1.0,
            disconnect_check_interval_s=0.02,
        )
        gate = asyncio.Event()
        exited = 0

        class _StalledResp:
            status_code = 200
            headers = _FakeHeaders([(b"content-type", b"text/event-stream")])

            async def aiter_raw(self, chunk_size: int | None = None):
                del chunk_size
                yield b"data: hello\n\n"
                await gate.wait()
                yield b"data: late\n\n"

        class _FakeStreamCM:
            async def __aenter__(self):
                return _StalledResp()

            async def __aexit__(self, exc_type, exc, tb):
                nonlocal exited
                exited += 1
                return False

        class _FakeClient:
            def stream(self, *args: Any, **kwargs: Any):
                return _FakeStreamCM()

        broker._client = _FakeClient()  # type: ignore[assignment]
        writer = _DummyWriter()
        conn = h11.Connection(h11.SERVER)
        conn.receive_data(b"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\n\r\n{}")
        while not isinstance(conn.next_event(), h11.EndOfMessage):
            pass

        async def _close_downstream() -> None:
            await asyncio.sleep(0.05)
            writer.close()

        closer = asyncio.create_task(_close_downstream())
        await asyncio.wait_for(
            broker._proxy_with_retry(
                conn=conn,
                writer=writer,  # type: ignore[arg-type]
                lease=issued.lease,
                method="POST",
                target_url="https://api.example.com/v1/messages",
                cleaned_headers=[],
                body=b"{}",
                credential=UpstreamCredential(
                    auth_kind="api_key", secret="sk-test", provider_id="prov-a", runtime_type="claude-code"
                ),
            ),
            timeout=1.5,
        )
        await closer
        assert exited == 1
        assert writer.is_closing_checks > 0

    asyncio.run(_run())


def test_broker_proxy_exits_on_downstream_write_backpressure_timeout(tmp_path: Path) -> None:
    async def _run() -> None:
        store = LeaseStore()
        issued = await store.issue_lease(
            run_id="run-stream-backpressure",
            provider_id="prov-a",
            runtime_type="claude-code",
            allowed_upstream_host="api.example.com",
            upstream_base_url="https://api.example.com",
            ttl_seconds=120,
        )
        broker = HostCredentialBrokerServer(
            tmp_path,
            lease_store=store,
            first_byte_timeout_s=2.0,
            stream_idle_timeout_s=2.0,
            write_timeout_s=0.05,
        )
        exited = 0

        class _ChunkResp:
            status_code = 200
            headers = _FakeHeaders([(b"content-type", b"text/event-stream")])

            async def aiter_raw(self, chunk_size: int | None = None):
                del chunk_size
                yield b"data: chunk\n\n"

        class _FakeStreamCM:
            async def __aenter__(self):
                return _ChunkResp()

            async def __aexit__(self, exc_type, exc, tb):
                nonlocal exited
                exited += 1
                return False

        class _FakeClient:
            def stream(self, *args: Any, **kwargs: Any):
                return _FakeStreamCM()

        broker._client = _FakeClient()  # type: ignore[assignment]
        writer = _DummyWriter(block_drain=True)
        conn = h11.Connection(h11.SERVER)
        conn.receive_data(b"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\n\r\n{}")
        while not isinstance(conn.next_event(), h11.EndOfMessage):
            pass

        await asyncio.wait_for(
            broker._proxy_with_retry(
                conn=conn,
                writer=writer,  # type: ignore[arg-type]
                lease=issued.lease,
                method="POST",
                target_url="https://api.example.com/v1/messages",
                cleaned_headers=[],
                body=b"{}",
                credential=UpstreamCredential(
                    auth_kind="api_key", secret="sk-test", provider_id="prov-a", runtime_type="claude-code"
                ),
            ),
            timeout=1.0,
        )
        assert exited == 1

    asyncio.run(_run())


def test_broker_proxy_enforces_first_byte_and_idle_timeouts(tmp_path: Path) -> None:
    async def _run() -> None:
        store = LeaseStore()
        issued = await store.issue_lease(
            run_id="run-stream-idle",
            provider_id="prov-a",
            runtime_type="claude-code",
            allowed_upstream_host="api.example.com",
            upstream_base_url="https://api.example.com",
            ttl_seconds=120,
        )
        broker = HostCredentialBrokerServer(
            tmp_path,
            lease_store=store,
            first_byte_timeout_s=0.05,
            stream_idle_timeout_s=0.05,
            write_timeout_s=0.5,
        )

        class _SlowEnterCM:
            async def __aenter__(self):
                await asyncio.sleep(5.0)

            async def __aexit__(self, exc_type, exc, tb):
                return False

        class _SlowEnterClient:
            def stream(self, *args: Any, **kwargs: Any):
                return _SlowEnterCM()

        broker._client = _SlowEnterClient()  # type: ignore[assignment]
        writer = _DummyWriter()
        conn = h11.Connection(h11.SERVER)
        conn.receive_data(b"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\n\r\n{}")
        while not isinstance(conn.next_event(), h11.EndOfMessage):
            pass

        await asyncio.wait_for(
            broker._proxy_with_retry(
                conn=conn,
                writer=writer,  # type: ignore[arg-type]
                lease=issued.lease,
                method="POST",
                target_url="https://api.example.com/v1/messages",
                cleaned_headers=[],
                body=b"{}",
                credential=UpstreamCredential(
                    auth_kind="api_key", secret="sk-test", provider_id="prov-a", runtime_type="claude-code"
                ),
            ),
            timeout=1.0,
        )
        assert b"504" in bytes(writer.written)
        assert b"broker_upstream_timeout" in bytes(writer.written)

    asyncio.run(_run())


def test_broker_uds_only_fails_and_rolls_back_when_path_exceeds_limit(tmp_path: Path) -> None:
    async def _run() -> None:
        long_root = tmp_path / ("a" * 90) / "nested"
        broker = HostCredentialBrokerServer(long_root, listen_mode="uds")
        with pytest.raises(OSError, match="AF_UNIX"):
            await broker.start()
        assert broker.running is False
        assert broker.uds_path is None
        assert broker.loopback_url is None
        assert broker._client is None

        # Dual-listener mode keeps loopback running and records degraded_reason.
        dual = HostCredentialBrokerServer(long_root, listen_mode="both")
        snap = await dual.start()
        try:
            assert dual.running is True
            assert dual.loopback_url is not None
            assert dual.uds_path is None
            assert "AF_UNIX" in str(snap.get("degraded_reason") or "")
        finally:
            await dual.close()

    asyncio.run(_run())


def test_broker_lease_store_prunes_ended_leases_and_bounds_cache() -> None:
    async def _run() -> None:
        store = LeaseStore(max_ended_leases=16, ended_retention_seconds=3600.0)
        tokens: list[tuple[str, str]] = []
        for idx in range(100):
            issued = await store.issue_lease(
                run_id=f"run-{idx}",
                provider_id="prov-a",
                runtime_type="claude-code",
                allowed_upstream_host="api.example.com",
                upstream_base_url="https://api.example.com",
                ttl_seconds=60,
            )
            tokens.append((issued.lease.lease_id, issued.token))
            await store.revoke_lease(issued.lease.lease_id, reason="done")

        assert store.active_count() == 0
        assert len(store._by_id) == 0
        assert len(store._by_run) == 0
        assert len(store._ended_by_id) == 16

        # Most recently revoked token still produces typed broker_lease_revoked.
        with pytest.raises(LeaseVerificationError) as exc_info:
            await store.verify_request(tokens[-1][1], path="/v1/messages")
        assert exc_info.value.error_code == "broker_lease_revoked"

    asyncio.run(_run())


def test_broker_lease_renewal_keeps_memory_and_db_aligned_on_transient_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.db import credential_broker as db_broker

    async def _run() -> None:
        db_rows: dict[str, dict[str, Any]] = {}
        fail_next = {"renew": True}

        async def _create_lease(**kwargs: Any) -> dict[str, Any]:
            row = {
                "lease_id": kwargs["lease_id"],
                "state": "active",
                "expires_at": kwargs["expires_at"].isoformat(),
                "revoked_at": None,
                "revoke_reason": "",
            }
            db_rows[kwargs["lease_id"]] = row
            return row

        async def _renew_lease(lease_id: str, *, expires_at: datetime, now: datetime, pool: Any = None):
            del pool
            if fail_next["renew"]:
                fail_next["renew"] = False
                raise OSError("transient db error")
            row = db_rows.get(lease_id)
            if row is None or row["state"] != "active":
                return None
            cur_exp = datetime.fromisoformat(row["expires_at"])
            if cur_exp <= now:
                return None
            row["expires_at"] = max(cur_exp, expires_at).isoformat()
            return dict(row)

        async def _get_lease_by_id(lease_id: str, *, pool: Any = None):
            del pool
            row = db_rows.get(lease_id)
            return dict(row) if row is not None else None

        async def _record_audit(**kwargs: Any):
            return kwargs

        monkeypatch.setattr(db_broker, "create_lease", _create_lease)
        monkeypatch.setattr(db_broker, "renew_lease", _renew_lease)
        monkeypatch.setattr(db_broker, "get_lease_by_id", _get_lease_by_id)
        monkeypatch.setattr(db_broker, "record_audit_event", _record_audit)

        t0 = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        store = LeaseStore(pool=object())
        issued = await store.issue_lease(
            run_id="run-db-renew",
            provider_id="prov-a",
            runtime_type="claude-code",
            allowed_upstream_host="api.example.com",
            upstream_base_url="https://api.example.com",
            ttl_seconds=60,
            now=t0,
        )
        orig_exp = issued.lease.expires_at

        # Transient DB failure must NOT advance memory or emit renewed audit.
        with pytest.raises(OSError, match="transient db error"):
            await store.renew_lease(issued.lease.lease_id, extend_seconds=60, now=t0 + timedelta(seconds=30))
        assert issued.lease.expires_at == orig_exp
        assert not any(ev["event_kind"] == "renewed" for ev in store.audit_log)

        # Retry within TTL succeeds and aligns both memory and DB.
        renewed = await store.renew_lease(issued.lease.lease_id, extend_seconds=60, now=t0 + timedelta(seconds=35))
        assert renewed is not None
        assert renewed.expires_at == t0 + timedelta(seconds=95)
        assert db_rows[issued.lease.lease_id]["expires_at"] == (t0 + timedelta(seconds=95)).isoformat()
        assert sum(1 for ev in store.audit_log if ev["event_kind"] == "renewed") == 1

        # Zero-row DB update when lease was revoked externally reconciles memory to revoked.
        db_rows[issued.lease.lease_id]["state"] = "revoked"
        db_rows[issued.lease.lease_id]["revoke_reason"] = "external_revoke"
        res = await store.renew_lease(issued.lease.lease_id, extend_seconds=60, now=t0 + timedelta(seconds=50))
        assert res is None
        assert store.active_count(now=t0 + timedelta(seconds=50)) == 0
        lease_after = store.get_lease(issued.lease.lease_id)
        assert lease_after is not None and lease_after.state == "revoked"

    asyncio.run(_run())


def test_broker_close_settles_active_leases_and_serve_stops_workers_before_broker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.db import credential_broker as db_broker

    # Verify shutdown ordering in serve.py: live_workers.stop_all happens BEFORE stop_global_broker.
    src = inspect.getsource(serve._run_agent_system_watched)
    idx_workers = src.index('stop_component(live_workers, "stop_all")')
    idx_broker = src.index("_credential_broker.stop_global_broker()")
    idx_pool = src.index("await close_pool()")
    assert idx_workers < idx_broker < idx_pool

    async def _run() -> None:
        revoked_in_db: list[tuple[str, str]] = []

        async def _create_lease(**kwargs: Any) -> dict[str, Any]:
            return {"lease_id": kwargs["lease_id"], "state": "active", "expires_at": kwargs["expires_at"].isoformat()}

        async def _revoke_lease(lease_id: str, *, reason: str = "", revoked_at: Any = None, pool: Any = None):
            del revoked_at, pool
            revoked_in_db.append((lease_id, reason))
            return {"lease_id": lease_id, "state": "revoked"}

        async def _record_audit(**kwargs: Any):
            return kwargs

        monkeypatch.setattr(db_broker, "create_lease", _create_lease)
        monkeypatch.setattr(db_broker, "revoke_lease", _revoke_lease)
        monkeypatch.setattr(db_broker, "record_audit_event", _record_audit)

        broker = HostCredentialBrokerServer(tmp_path, lease_store=LeaseStore(pool=object()), listen_mode="loopback")
        await broker.start()
        issued = await broker.lease_store.issue_lease(
            run_id="run-shutdown",
            provider_id="prov-a",
            runtime_type="claude-code",
            allowed_upstream_host="api.example.com",
            upstream_base_url="https://api.example.com",
            ttl_seconds=120,
        )
        assert broker.lease_store.active_count() == 1
        await broker.close()
        assert broker.lease_store.active_count() == 0
        assert (issued.lease.lease_id, "broker_shutdown") in revoked_in_db

    asyncio.run(_run())


def test_live_worker_session_replacement_revokes_old_broker_lease(tmp_path: Path) -> None:
    async def _run() -> None:
        broker = HostCredentialBrokerServer(tmp_path, listen_mode="loopback")
        await broker.start()
        prev_broker = credential_broker.get_global_broker()
        credential_broker.set_global_broker(broker)
        try:
            issued1 = await broker.lease_store.issue_lease(
                run_id="live-disp-1",
                provider_id="prov-a",
                runtime_type="claude-code",
                allowed_upstream_host="api.example.com",
                upstream_base_url="https://api.example.com",
                ttl_seconds=60,
            )
            issued2 = await broker.lease_store.issue_lease(
                run_id="live-disp-1",
                provider_id="prov-a",
                runtime_type="claude-code",
                allowed_upstream_host="api.example.com",
                upstream_base_url="https://api.example.com",
                ttl_seconds=60,
            )

            @dataclass(frozen=True)
            class _FakeLaunch:
                credential_broker_route: credential_broker.BrokerRoute

            class _FakeSession:
                def __init__(self, launch: _FakeLaunch, alive_state: dict[str, bool]) -> None:
                    self._looper_launch = launch
                    self._looper_broker_alive_state = alive_state
                    self.runtime_type = "claude-code"

                async def stop(self) -> None:
                    pass

            route1 = credential_broker.BrokerRoute(
                lease_id=issued1.lease.lease_id,
                token=issued1.token,
                base_url=broker.loopback_url or "http://127.0.0.1:1",
                runtime_type="claude-code",
                provider_id="prov-a",
            )
            route2 = credential_broker.BrokerRoute(
                lease_id=issued2.lease.lease_id,
                token=issued2.token,
                base_url=broker.loopback_url or "http://127.0.0.1:1",
                runtime_type="claude-code",
                provider_id="prov-a",
            )
            state1 = {"registered": False, "released": False}
            state2 = {"registered": False, "released": False}
            sess1 = _FakeSession(_FakeLaunch(route1), state1)
            sess2 = _FakeSession(_FakeLaunch(route2), state2)

            broker.start_lease_renewal(
                issued1.lease.lease_id,
                ttl_seconds=60,
                renew_interval_seconds=0.05,
                is_alive=lambda: not state1["released"],
            )
            assert issued1.lease.lease_id in broker._renewal_tasks

            handle = _LiveHandle(
                dispatch_id="disp-1",
                task_id="task-1",
                manager_id="manager",
                seat_key="worker-1",
                role_kind="work",
                role_key="worker",
                session=sess1,  # type: ignore[arg-type]
                prompt_signature="sig",
                run_id="live-disp-1",
                work_dir=str(tmp_path),
                launch=sess1._looper_launch,
            )
            assert state1["registered"] is True

            pool = LiveWorkerPool.__new__(LiveWorkerPool)
            await pool._release_replaced_launch(handle, reason="account_failover")
            assert state1["released"] is True
            assert issued1.lease.lease_id not in broker._renewal_tasks
            assert broker.lease_store.get_lease(issued1.lease.lease_id).state == "revoked"  # type: ignore[union-attr]

            spec = WorkerSessionSpec(
                dispatch_id="disp-1",
                task_id="task-1",
                seat_key="worker-1",
                role_kind="work",
                role_key="worker",
                work_dir=str(tmp_path),
                prompt_file=tmp_path / "prompt.md",
                prompt_signature="sig",
                profile_id=None,
                project_id=None,
                resume_session_id=None,
                mcp_token=None,
            )
            pool._attach_replaced_session(handle, sess2, new_spec=spec, new_settings=None)  # type: ignore[arg-type]
            assert state2["registered"] is True
            assert handle.launch is sess2._looper_launch
            assert broker.lease_store.active_count() == 1
        finally:
            credential_broker.set_global_broker(prev_broker)
            await broker.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Dashboard backend projection, filtering, archival, status, dual-id, SSE
# ---------------------------------------------------------------------------


class _DashboardFakeConn:
    def __init__(
        self,
        *,
        tasks: list[dict[str, Any]] | None = None,
        work_items: list[dict[str, Any]] | None = None,
        links: list[dict[str, Any]] | None = None,
        gates: list[dict[str, Any]] | None = None,
        comments: list[dict[str, Any]] | None = None,
        archived: dict[str, dict[str, Any]] | None = None,
        dispatches: list[dict[str, Any]] | None = None,
    ) -> None:
        self._tasks = tasks or []
        self._work_items = work_items or []
        self._links = links or []
        self._gates = gates or []
        self._comments = comments or []
        self._archived = archived or {}
        self._dispatches = dispatches or []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        norm = " ".join(sql.split()).lower()
        if "from projects" in norm or "from managers" in norm or "from llm_records" in norm:
            return []
        if "from tasks" in norm:
            return list(self._tasks)
        if "from work_items" in norm:
            return list(self._work_items)
        if "from work_item_links" in norm:
            if args and isinstance(args[0], list):
                wanted = set(args[0])
                return [r for r in self._links if r.get("item_id") in wanted]
            if args:
                return [r for r in self._links if r.get("item_id") == args[0]]
            return list(self._links)
        if "from task_user_gates" in norm:
            if args and isinstance(args[0], list):
                wanted = set(args[0])
                return [r for r in self._gates if r.get("task_id") in wanted]
            if args:
                return [r for r in self._gates if r.get("task_id") == args[0]]
            return list(self._gates)
        if "from worktree_diff_comments" in norm:
            return list(self._comments)
        if "from live_worker_dispatches" in norm:
            return list(self._dispatches)
        return []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        norm = " ".join(sql.split()).lower()
        if "from tasks" in norm:
            tid = args[0] if args else None
            return next((r for r in self._tasks if r.get("id") == tid), None)
        if "from work_items" in norm:
            wid = args[0] if args else None
            return next((r for r in self._work_items if r.get("item_id") == wid), None)
        if "from worktree_diff_comments" in norm:
            key = args[0] if args else None
            return next((r for r in self._comments if r.get("worktree_key") == key), None)
        if "from live_worker_dispatches" in norm:
            did = args[0] if args else None
            return next((r for r in self._dispatches if r.get("id") == did), None)
        return None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        norm = " ".join(sql.split()).lower()
        if "from system_settings" in norm:
            return json.dumps(self._archived) if self._archived else None
        if "from work_item_links" in norm:
            if "where item_id = $1" in norm:
                row = next(
                    (r for r in self._links if r.get("item_id") == args[0] and r.get("target_kind") == "task"),
                    None,
                )
                return row.get("target_ref") if row else None
            row = next(
                (r for r in self._links if r.get("target_kind") == "task" and r.get("target_ref") == args[0]),
                None,
            )
            return row.get("item_id") if row else None
        if "count(*)" in norm and "from task_user_gates" in norm:
            return sum(1 for g in self._gates if g.get("task_id") == args[0])
        return None


class _DashboardFakePool:
    def __init__(self, conn: _DashboardFakeConn) -> None:
        self._conn = conn

    def acquire(self):
        conn = self._conn

        class _Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, exc_type, exc, tb):
                return False

        return _Ctx()


def test_dashboard_board_associates_and_filters_before_limit_and_excludes_archived(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.db import live_workers as db_live_workers

    async def _no_workers(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(db_live_workers, "list_dispatches", _no_workers)

    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    conn = _DashboardFakeConn(
        tasks=[
            {
                "id": "task-new",
                "requirement": "Newest routine task",
                "status": "executing",
                "phase": "working",
                "result_summary": "",
                "error": None,
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
                "work_dir": "/wt/new",
                "workspace_dir": "/wt/new",
                "workspace_base": "main",
                "project_id": "proj-1",
                "manager_id": "manager",
                "config": {},
            },
            {
                "id": "task-old-decision",
                "requirement": "Older task needing decision",
                "status": "running",
                "phase": "working",
                "result_summary": "",
                "error": None,
                "created_at": now - timedelta(hours=5),
                "updated_at": now - timedelta(hours=4),
                "completed_at": None,
                "work_dir": "/wt/old",
                "workspace_dir": "/wt/old",
                "workspace_base": "main",
                "project_id": "proj-1",
                "manager_id": "manager",
                "config": {},
            },
            {
                "id": "task-archived",
                "requirement": "Archived stopped task",
                "status": "stopped",
                "phase": "stopped",
                "result_summary": "",
                "error": None,
                "created_at": now - timedelta(hours=1),
                "updated_at": now - timedelta(minutes=5),
                "completed_at": now - timedelta(minutes=5),
                "work_dir": "/wt/arch",
                "workspace_dir": "/wt/arch",
                "workspace_base": "main",
                "project_id": "proj-1",
                "manager_id": "manager",
                "config": {},
            },
        ],
        work_items=[
            {
                "item_id": "wi-decision",
                "title": "Approve deployment",
                "summary": "Need go/no-go",
                "status": "needs_you",
                "priority": "high",
                "manager_id": "manager",
                "project_id": "proj-1",
                "session_key": None,
                "worker_dispatch_id": None,
                "version": 1,
                "asks_json": json.dumps([{"id": "a1", "question": "Deploy now?"}]),
                "answers_json": "[]",
                "needs_you_since": now,
                "created_at": now,
                "updated_at": now,
                "closed_at": None,
            },
            {
                "item_id": "wi-archived",
                "title": "Archived task work item",
                "summary": "",
                "status": "done",
                "priority": "normal",
                "manager_id": "manager",
                "project_id": "proj-1",
                "session_key": None,
                "worker_dispatch_id": None,
                "version": 1,
                "asks_json": "[]",
                "answers_json": "[]",
                "needs_you_since": None,
                "created_at": now - timedelta(hours=1),
                "updated_at": now - timedelta(minutes=5),
                "closed_at": now - timedelta(minutes=5),
            },
        ],
        links=[
            {"item_id": "wi-decision", "target_kind": "task", "target_ref": "task-old-decision", "relation": "owns", "metadata_json": "{}"},
            {"item_id": "wi-archived", "target_kind": "task", "target_ref": "task-archived", "relation": "owns", "metadata_json": "{}"},
        ],
        archived={"task-archived": {"archived_at": now.isoformat(), "status_at_archive": "stopped"}},
    )
    pool = _DashboardFakePool(conn)

    # limit=1 with needs_you_only still finds task-old-decision + wi-decision.
    ny = asyncio.run(dashboard.build_task_board(needs_you_only=True, limit=1, pool=pool))
    assert len(ny["items"]) == 1
    assert ny["items"][0]["task_id"] == "task-old-decision"
    assert ny["items"][0]["work_item_id"] == "wi-decision"

    # Default board excludes archived task AND its linked work item.
    default_board = asyncio.run(dashboard.build_task_board(limit=50, pool=pool))
    task_ids = [c["task_id"] for c in default_board["items"]]
    wi_ids = [c["work_item_id"] for c in default_board["items"]]
    assert "task-archived" not in task_ids
    assert "wi-archived" not in wi_ids
    assert any(c["task_id"] == "task-new" and c["board_column"] == "in_progress" for c in default_board["items"])

    # include_archived=True surfaces archived task.
    with_arch = asyncio.run(dashboard.build_task_board(include_archived=True, limit=50, pool=pool))
    assert any(c["task_id"] == "task-archived" for c in with_arch["items"])


def test_dashboard_status_mapping_and_cancelled_unanswered_asks() -> None:
    for active_status in ("assigned", "running", "planning", "executing", "verifying", "stopping"):
        assert dashboard.classify_board_column(task_status=active_status) == "in_progress"
    for planned_status in ("init", "draft", "pending", "ready"):
        assert dashboard.classify_board_column(task_status=planned_status) == "planned"
    for done_status in ("completed", "failed", "cancelled", "stopped"):
        assert dashboard.classify_board_column(task_status=done_status) == "done"

    unanswered_asks = json.dumps([{"id": "ask-1", "question": "Proceed?"}])
    for status in ("cancelled", "done", "planned", "in_progress", "waiting"):
        wi = {"item_id": "wi-1", "title": "Item", "status": status, "asks_json": unanswered_asks, "answers_json": "[]"}
        assert dashboard._build_needs_you(wi, []) is None

    # Active needs_you work item still produces interactive payload.
    wi_active = {"item_id": "wi-1", "title": "Item", "status": "needs_you", "asks_json": unanswered_asks, "answers_json": "[]"}
    assert dashboard._build_needs_you(wi_active, []) is not None

    # Cancelled work item does not suppress a genuine open task user gate.
    wi_cancelled = {"item_id": "wi-1", "title": "Item", "status": "cancelled", "asks_json": unanswered_asks, "answers_json": "[]"}
    gate_payload = dashboard._build_needs_you(wi_cancelled, [{"step_id": "s1", "topic": "Approve plan"}])
    assert gate_payload is not None and gate_payload["source"] == "user_gate"


def test_dashboard_workspace_validates_dual_id_and_separates_diff_counts_and_pr_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.db import live_workers as db_live_workers

    async def _no_workers(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(db_live_workers, "list_dispatches", _no_workers)

    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    conn = _DashboardFakeConn(
        tasks=[
            {
                "id": "task-a",
                "requirement": "Task A",
                "status": "executing",
                "phase": "working",
                "result_summary": "",
                "error": None,
                "created_at": now,
                "updated_at": now,
                "completed_at": None,
                "work_dir": "/wt/a",
                "workspace_dir": "/wt/a",
                "workspace_base": "main",
                "project_id": None,
                "manager_id": "manager",
                "config": {},
            },
        ],
        work_items=[
            {
                "item_id": "wi-linked",
                "title": "Linked item",
                "summary": "",
                "status": "in_progress",
                "priority": "normal",
                "manager_id": "manager",
                "project_id": None,
                "session_key": None,
                "worker_dispatch_id": None,
                "version": 1,
                "asks_json": "[]",
                "answers_json": "[]",
                "needs_you_since": None,
                "created_at": now,
                "updated_at": now,
                "closed_at": None,
            },
            {
                "item_id": "wi-unrelated",
                "title": "Unrelated item",
                "summary": "",
                "status": "needs_you",
                "priority": "high",
                "manager_id": "manager",
                "project_id": None,
                "session_key": None,
                "worker_dispatch_id": None,
                "version": 1,
                "asks_json": json.dumps([{"id": "a1", "question": "Wrong question"}]),
                "answers_json": "[]",
                "needs_you_since": now,
                "created_at": now,
                "updated_at": now,
                "closed_at": None,
            },
        ],
        links=[
            {"item_id": "wi-linked", "target_kind": "task", "target_ref": "task-a", "relation": "owns", "metadata_json": "{}"},
            {
                "item_id": "wi-linked",
                "target_kind": "pr",
                "target_ref": "42",
                "relation": "produced",
                "metadata_json": json.dumps({"pr_number": 42, "ci_status": "passing", "url": "https://example.com/pr/42"}),
            },
        ],
        comments=[
            {"worktree_key": "/wt/a", "open_count": 3, "file_count": 2},
        ],
    )
    pool = _DashboardFakePool(conn)

    # Mismatched dual identifiers must be rejected.
    with pytest.raises(PublicOpError) as exc_info:
        asyncio.run(dashboard.build_task_workspace(task_id="task-a", work_item_id="wi-unrelated", pool=pool))
    assert exc_info.value.code is ErrorCode.INVALID

    # Valid linked pair succeeds with separated diff counts and aligned PR aliases.
    ws = asyncio.run(dashboard.build_task_workspace(task_id="task-a", work_item_id="wi-linked", pool=pool))
    assert ws["task_id"] == "task-a"
    assert ws["work_item_id"] == "wi-linked"
    assert ws["board_column"] == "in_progress"
    assert ws["open_comment_count"] == 3
    assert ws["diff_commented_files"] == 2
    assert ws["diff_changed_files"] is None
    assert ws["pr_status"]["pr_number"] == 42
    assert ws["pr_status"]["number"] == 42
    assert ws["pr_status"]["ci_status"] == "passing"
    assert ws["pr_status"]["ci_state"] == "passing"
    assert ws["pr_status"]["label"] == "PR #42"


def test_work_item_sse_preserves_linked_task_state_and_active_worker_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.db import live_workers as db_live_workers
    from looper.db import work_items as db_work_items

    async def _count_needs_you(*, pool: Any = None) -> int:
        return 2

    async def _list_dispatches(*, task_id: str | None = None, states: Any = None, pool: Any = None):
        del states, pool
        if task_id == "task-live":
            return [{"id": "disp-live-1", "task_id": "task-live", "state": "working"}]
        return []

    monkeypatch.setattr(db_work_items, "count_needs_you", _count_needs_you)
    monkeypatch.setattr(db_live_workers, "list_dispatches", _list_dispatches)

    conn = _DashboardFakeConn(
        tasks=[{"id": "task-live", "status": "executing"}],
        links=[{"item_id": "wi-live", "target_kind": "task", "target_ref": "task-live"}],
    )
    pool = _DashboardFakePool(conn)
    published: list[tuple[str, dict[str, Any], str]] = []

    class _Broadcaster:
        def publish_topic(self, topic: str, payload: dict[str, Any], *, task_id: str = "*") -> None:
            published.append((topic, payload, task_id))

    item = {
        "item_id": "wi-live",
        "status": "waiting",
        "version": 3,
        "manager_id": "manager",
        "title": "Waiting on CI",
    }
    asyncio.run(work_items.emit_work_item_sse(_Broadcaster(), item, pool=pool))
    board_events = [(p, tid) for topic, p, tid in published if topic == "dashboard.task_board.updated"]
    assert len(board_events) == 1
    payload, tid = board_events[0]
    assert tid == "task-live"
    assert payload["task_id"] == "task-live"
    assert payload["work_item_id"] == "wi-live"
    assert payload["next_column"] == "in_progress"
    assert payload["active_worker_count"] == 1
    assert payload["needs_you_count"] == 2


# ---------------------------------------------------------------------------
# 3. CLI worktree-diff command discovery and generated stream exit codes
# ---------------------------------------------------------------------------


def test_loopercli_merges_openapi_worktree_diff_comment_commands(tmp_path: Path) -> None:
    doc = api_v1.document()
    parser = loopercli.build_parser(doc)

    body_file = tmp_path / "comment.json"
    body_file.write_text(json.dumps({"body": "Check null handling"}))

    # Discovered OpenAPI subcommands parse alongside hand-written ones.
    args_create = parser.parse_args([
        "worktree-diff",
        "comment-create",
        "--worktree-key",
        "/tmp/wt",
        "--file-path",
        "looper/cli.py",
        "--line-start",
        "10",
        "--body",
        str(body_file),
    ])
    assert args_create._generated.path == "/api/v1/worktree_diff/comment_create"

    args_update = parser.parse_args([
        "worktree-diff",
        "comment-update",
        "--comment-id",
        "wdc_123",
        "--status",
        '"resolved"',
    ])
    assert args_update._generated.path == "/api/v1/worktree_diff/comment_update"

    # End-to-end execution through loopercli.main() posts to the discovered endpoints.
    def respond(handler: Any, request: Any) -> None:
        if request[1].endswith("openapi.json"):
            _send(handler, 200, doc)
        else:
            _send(handler, 200, {"status": "ok", "result": {"echo": request[3], "path": request[1]}})

    server = Server(respond)
    op_token_file = tmp_path / "op.token"
    op_token_file.write_text("op_secret_token\n")
    op_token_file.chmod(0o600)
    try:
        code = loopercli.main([
            "--json",
            "worktree-diff",
            "comment-create",
            "--url",
            server.url,
            "--operator-token-file",
            str(op_token_file),
            "--worktree-key",
            "/tmp/wt",
            "--file-path",
            "a.py",
            "--line-start",
            "12",
            "--body",
            str(body_file),
        ])
        assert code == 0
        assert server.requests[-1][1] == "/api/v1/worktree_diff/comment_create"
        assert server.requests[-1][3]["line_start"] == 12
        assert server.requests[-1][3]["body"] == "Check null handling"
    finally:
        server.close()


@pytest.mark.parametrize(
    ("raw_stream", "expected_code", "expected_err_substr"),
    [
        # Premature EOF after delta without answer.final -> non-zero exit code.
        (b'id: c:1\nevent: answer.delta\ndata: {"text": "partial"}\n\n', 1, "without a terminal event"),
        # Empty stream (e.g. unknown correlation) -> non-zero exit code.
        (b"", 1, "without a terminal event"),
        # Truncated trailing frame without blank line -> non-zero exit code and no corrupted cursor.
        (b'id: c:1\nevent: answer.delta\ndata: {"text": "ok"}\n\nid: c:2\nevent: answer.final\ndata: {"text":', 1, "incomplete frame"),
        # Explicit timeout event without terminal answer -> exit code 6.
        (b'id: c:1\nevent: timeout\ndata: {"message": "still running"}\n\n', 6, ""),
        # Complete stream ending with answer.final -> exit code 0.
        (b'id: c:1\nevent: answer.delta\ndata: {"text": "hi"}\n\nid: c:2\nevent: answer.final\ndata: {"text": "hi", "outcome": "answered"}\n\n', 0, ""),
    ],
)
def test_loopercli_generated_reply_stream_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    raw_stream: bytes,
    expected_code: int,
    expected_err_substr: str,
) -> None:
    doc = api_v1.document()

    def respond(handler: Any, request: Any) -> None:
        if request[1].endswith("openapi.json"):
            _send(handler, 200, doc)
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Content-Length", str(len(raw_stream)))
        handler.end_headers()
        handler.wfile.write(raw_stream)
        handler.wfile.flush()

    server = Server(respond)
    op_token_file = tmp_path / "op.token"
    op_token_file.write_text("op_secret_token\n")
    op_token_file.chmod(0o600)
    try:
        code = loopercli.main([
            "--json",
            "operator-chat",
            "reply-events",
            "--url",
            server.url,
            "--operator-token-file",
            str(op_token_file),
            "--correlation-id",
            "corr-1",
        ])
        captured = capsys.readouterr()
        assert code == expected_code, f"stdout={captured.out!r} stderr={captured.err!r}"
        if expected_err_substr:
            assert expected_err_substr in captured.err
    finally:
        server.close()


def test_loopercli_activity_stream_premature_eof_returns_nonzero(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    doc = api_v1.document()
    raw = b'id: 7\nevent: activity\ndata: {"seq": 7, "summary": "halfway"}\n\n'

    def respond(handler: Any, request: Any) -> None:
        if request[1].endswith("openapi.json"):
            _send(handler, 200, doc)
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)
        handler.wfile.flush()

    server = Server(respond)
    client = write_client_file(tmp_path / "client.json", server.url)
    try:
        code = loopercli.main(["--client-file", str(client), "--json", "tasks", "activity-stream", "--task-id", "t1"])
        captured = capsys.readouterr()
        assert code == 1
        assert "without a terminal event" in captured.err
        assert "last_event_id=7" in captured.err
    finally:
        server.close()
