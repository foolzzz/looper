"""Regression tests for DB transaction isolation, pool bounds, hot indexes, cost guard, housekeeping and obs-srv."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import httpx
import pytest

from looper.agents import cost_guard as cg, housekeeping, memory_closeout, memory_write, vault, vault_obs_srv
from looper.agents.cost_guard_settings import Config, Mode
from looper.db import connection, cost_guard as db_cost_guard, message_stream, migrations, subscriptions, tasks
from looper.db.migrations import hot_path_indexes

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 1. Memory write transaction isolation & SAVEPOINT in note_written
# ---------------------------------------------------------------------------


class _TxTrackingConn:
    """Fake asyncpg connection that simulates PG transaction-abort semantics on unguarded SQL errors."""

    def __init__(self, pool: _TxTrackingPool):
        self.pool = pool
        self._tx_depth = 0
        self.aborted = False
        self.committed_outer = False
        self.rolled_back_outer = False

    def is_in_transaction(self) -> bool:
        return self._tx_depth > 0

    @asynccontextmanager
    async def transaction(self):
        is_outer = self._tx_depth == 0
        if self.aborted:
            raise RuntimeError("InFailedSQLTransactionError: current transaction is aborted")
        self._tx_depth += 1
        self.pool.active_transactions += 1
        was_aborted = self.aborted
        try:
            yield
        except BaseException:
            if is_outer:
                self.rolled_back_outer = True
                self.aborted = False
            else:
                # Savepoint rollback restores the enclosing transaction state.
                self.aborted = was_aborted
            raise
        else:
            if is_outer:
                if self.aborted:
                    raise RuntimeError("InFailedSQLTransactionError: cannot commit aborted transaction")
                self.committed_outer = True
        finally:
            self._tx_depth -= 1
            self.pool.active_transactions -= 1


class _TxTrackingPool:
    def __init__(self, conn_factory):
        self._conn_factory = conn_factory
        self.active_connections = 0
        self.active_transactions = 0
        self.acquire_count = 0

    @asynccontextmanager
    async def acquire(self):
        self.acquire_count += 1
        self.active_connections += 1
        conn = self._conn_factory(self)
        try:
            yield conn
        finally:
            self.active_connections -= 1


def test_memory_write_attempt_runs_git_outside_db_transaction_and_pool(monkeypatch, tmp_path):
    """Git worktree subprocesses must not hold a DB pool connection or an open PostgreSQL transaction."""
    state = {"state": "writing", "attempts": 1, "revision": 1, "confirmed_hash": "h" * 64}
    finished_commits: list[str] = []
    observed_during_git: dict[str, int] = {}

    class _MemConn(_TxTrackingConn):
        async def fetch(self, sql, *args):
            return []

        async def fetchrow(self, sql, *args):
            if "FROM memory_candidates WHERE id" in sql:
                return dict(id=7, **state) if state["state"] is not None else None
            if "FROM memory_candidate_events WHERE id" in sql:
                return {"id": 99, "created_at": NOW, "via": "dashboard"}
            return None

        async def execute(self, sql, *args):
            executed.append((sql, args))

    executed: list[tuple[str, tuple]] = []

    pool = _TxTrackingPool(_MemConn)
    config = vault.VaultConfig(tmp_path, (), "mem/AGENTS.md")
    settings = SimpleNamespace(branch="main", root="mem", commit_prefix="mem")

    async def fake_store_get(cid, *, db=None):
        return {
            "candidate": {"id": cid, "kind": "preference", "title": "t", "confirmed_event_id": 99, **state},
            "revision": {"changes": []},
            "sources": [],
        }

    async def fake_vault_load():
        return config, None

    async def fake_stored(_conn):
        return {"enabled": True}

    def fake_write(*args):
        observed_during_git["active_connections"] = pool.active_connections
        observed_during_git["active_transactions"] = pool.active_transactions
        return "abc123def456" * 3 + "abcd"

    async def fake_finish(self, conn, row, commit):
        assert conn.is_in_transaction()
        finished_commits.append(commit)
        state["state"] = "written"

    monkeypatch.setattr(memory_write.store, "get", fake_store_get)
    monkeypatch.setattr(memory_write.vault, "load_any", fake_vault_load)
    monkeypatch.setattr(memory_write.memory_settings, "stored", fake_stored)
    monkeypatch.setattr(memory_write.model, "check_settings", lambda raw, cfg: settings)
    monkeypatch.setattr(memory_write, "_write", fake_write)
    monkeypatch.setattr(memory_write.MemoryWriteService, "_finish", fake_finish)

    service = memory_write.MemoryWriteService(tmp_path / "runtime", db=pool)
    asyncio.run(service._attempt(pool, config, settings, None, tmp_path, 7))

    assert observed_during_git == {"active_connections": 0, "active_transactions": 0}
    assert pool.acquire_count == 2
    assert len(finished_commits) == 1 and state["state"] == "written"

    # Candidate disappearing during git (e.g., concurrent source deletion) reconciles cleanly without raising.
    def deleting_write(*args):
        state["state"] = None
        return "deadbeef" * 5

    monkeypatch.setattr(memory_write, "_write", deleting_write)
    state["state"] = "writing"
    asyncio.run(service._attempt(pool, config, settings, None, tmp_path, 7))
    assert len(finished_commits) == 1
    assert any("deadbeef" * 5 in str(args) for _, args in executed)

    # Writeback timeout after Git commit discards repo from _reconciled so the next pass reconciles instead of stranding.
    service._reconciled.add(str(tmp_path))

    async def timeout_finish(self, conn, row, commit):
        raise TimeoutError("db writeback timeout")

    monkeypatch.setattr(memory_write, "_write", fake_write)
    monkeypatch.setattr(memory_write.MemoryWriteService, "_finish", timeout_finish)
    state["state"] = "writing"
    with pytest.raises(TimeoutError):
        asyncio.run(service._attempt(pool, config, settings, None, tmp_path, 7))
    assert str(tmp_path) not in service._reconciled


def test_memory_write_reconcile_runs_git_outside_db_transaction_and_pool(monkeypatch, tmp_path):
    """Startup commit recovery inspects git outside any DB transaction or checked-out pool connection."""
    state = {"state": "writing", "attempts": 1, "revision": 1, "confirmed_hash": "h" * 64}
    observed_during_recover: dict[str, int] = {}
    moved: list[tuple[int, str, str]] = []

    class _RecConn(_TxTrackingConn):
        async def fetch(self, sql, *args):
            if "SELECT id FROM memory_candidates" in sql:
                return [{"id": 11}]
            return []

        async def fetchrow(self, sql, *args):
            if "FROM memory_candidates WHERE id" in sql:
                return dict(id=11, **state)
            return None

    pool = _TxTrackingPool(_RecConn)
    config = vault.VaultConfig(tmp_path, (), "mem/AGENTS.md")
    settings = SimpleNamespace(branch="main", root="mem", commit_prefix="mem")

    async def fake_store_get(cid, *, db=None):
        return {"candidate": {"id": cid, "kind": "preference", "title": "t", **state}, "revision": {"changes": []}, "sources": []}

    def fake_recover(*args):
        observed_during_recover["active_connections"] = pool.active_connections
        observed_during_recover["active_transactions"] = pool.active_transactions
        return None

    async def fake_move(self, conn, cid, to, action, **kwargs):
        assert conn.is_in_transaction()
        moved.append((cid, to, action))

    monkeypatch.setattr(memory_write.store, "get", fake_store_get)
    monkeypatch.setattr(memory_write, "_recover_commit", fake_recover)
    monkeypatch.setattr(memory_write.MemoryWriteService, "_move", fake_move)

    service = memory_write.MemoryWriteService(tmp_path / "runtime", db=pool)
    asyncio.run(service._reconcile(pool, config, settings, tmp_path))
    assert observed_during_recover == {"active_connections": 0, "active_transactions": 0}
    assert moved == [(11, "confirmed", "recover")]


def test_note_written_isolates_insert_activity_sql_error_in_savepoint(monkeypatch):
    """A failing insert_activity (e.g., FK error on deleted task) rolls back only its SAVEPOINT, not the outer tx."""

    class _SavepointConn(_TxTrackingConn):
        async def fetchrow(self, sql, *args):
            return {"changes": [{"path": "mem/prefs/note.md"}]}

        async def fetch(self, sql, *args):
            return [{"task_id": "deleted-task"}, {"task_id": "live-task"}]

    pool = _TxTrackingPool(_SavepointConn)
    conn = _SavepointConn(pool)
    recorded: list[str] = []

    async def fake_insert_activity(*, task_id, worker, kind, category, summary, pool):
        assert pool is conn
        # Without an inner SAVEPOINT (_tx_depth == 1), a SQL error would abort the outer tx.
        if task_id == "deleted-task":
            conn.aborted = True
            raise RuntimeError("ForeignKeyViolationError: task deleted")
        if conn.aborted:
            raise RuntimeError("InFailedSQLTransactionError")
        recorded.append(task_id)

    monkeypatch.setattr(memory_closeout.activity, "insert_activity", fake_insert_activity)

    async def check():
        async with conn.transaction():
            await memory_closeout.note_written(conn, {"id": 42, "revision": 1}, "abcdef0123456789")

    asyncio.run(check())
    assert conn.committed_outer is True
    assert conn.rolled_back_outer is False
    assert recorded == ["live-task"]


# ---------------------------------------------------------------------------
# 2. Transactional delete_task & reset_task_for_restart
# ---------------------------------------------------------------------------


def test_delete_task_and_reset_task_for_restart_use_single_for_update_transaction(monkeypatch):
    events: list[tuple[str, str]] = []

    class _FakeConn:
        def __init__(self, *, task_status: str | None = "stopped", in_tx: bool = False):
            self.task_status = task_status
            self._in_tx = in_tx
            self.tx_count = 0

        def is_in_transaction(self) -> bool:
            return self._in_tx

        @asynccontextmanager
        async def transaction(self):
            self.tx_count += 1
            self._in_tx = True
            events.append(("tx", "begin"))
            try:
                yield
            finally:
                events.append(("tx", "commit"))
                self._in_tx = False

        async def fetchval(self, sql, *args):
            assert self._in_tx, f"must be inside tx: {sql}"
            events.append(("fetchval", sql))
            if "FROM tasks WHERE id = $1 FOR UPDATE" in sql:
                return 1 if self.task_status is not None else None
            return None

        async def fetchrow(self, sql, *args):
            assert self._in_tx, f"must be inside tx: {sql}"
            events.append(("fetchrow", sql))
            if "FROM tasks WHERE id = $1 FOR UPDATE" in sql:
                return {"status": self.task_status} if self.task_status is not None else None
            if "SELECT template, workflow FROM tasks" in sql:
                return {"template": None, "workflow": None}
            return None

        async def execute(self, sql, *args):
            assert self._in_tx, f"must be inside tx: {sql}"
            events.append(("execute", sql.strip().splitlines()[0]))
            if "DELETE FROM tasks" in sql:
                return "DELETE 1"
            if "UPDATE tasks" in sql:
                return "UPDATE 1"
            return "DELETE 0"

    # delete_task with existing row
    conn = _FakeConn(task_status="stopped")
    assert asyncio.run(tasks.delete_task("t1", pool=conn)) is True
    assert conn.tx_count == 1
    assert any("FOR UPDATE" in sql for _, sql in events)
    assert events[0] == ("tx", "begin") and events[-1] == ("tx", "commit")

    # delete_task with missing row does not delete child tables
    events.clear()
    missing = _FakeConn(task_status=None)
    assert asyncio.run(tasks.delete_task("missing", pool=missing)) is False
    assert not any(kind == "execute" for kind, _ in events)

    # reset_task_for_restart with expected_status=None and keep_steps=False runs in ONE tx with FOR UPDATE
    events.clear()
    ended_calls: list[str] = []

    async def fake_ended(tid: str) -> None:
        assert not restart_conn.is_in_transaction()
        ended_calls.append(tid)

    monkeypatch.setattr(tasks, "_task_ended", fake_ended)
    restart_conn = _FakeConn(task_status="failed")
    assert asyncio.run(tasks.reset_task_for_restart("t2", keep_steps=False, pool=restart_conn)) is True
    assert restart_conn.tx_count == 1
    assert events[0] == ("tx", "begin") and events[-1] == ("tx", "commit")
    assert any("SELECT status, run_no FROM tasks WHERE id = $1 FOR UPDATE" in sql for _, sql in events)
    assert any("DELETE FROM task_steps" in sql for _, sql in events)
    assert any("UPDATE tasks" in sql for _, sql in events)
    assert ended_calls == ["t2"]

    # reset_task_for_restart with missing row does not clear plan or fire listeners
    events.clear()
    ended_calls.clear()
    missing_restart = _FakeConn(task_status=None)
    assert asyncio.run(tasks.reset_task_for_restart("missing", keep_steps=False, pool=missing_restart)) is False
    assert not any(kind == "execute" for kind, _ in events)
    assert ended_calls == []


# ---------------------------------------------------------------------------
# 3. Subscriptions lock wait outside tx + pool sizing & bounded acquire
# ---------------------------------------------------------------------------


def test_subscriptions_reset_cursor_after_polls_lock_outside_transaction(monkeypatch):
    """Lock polling runs before opening the FOR UPDATE transaction, and SourceBusy never opens a tx."""
    from looper.db import message_stream as ms

    log: list[tuple[str, bool]] = []
    attempts = [0]

    class _SubConn:
        def __init__(self):
            self._in_tx = False

        def is_in_transaction(self) -> bool:
            return self._in_tx

        @asynccontextmanager
        async def transaction(self):
            self._in_tx = True
            log.append(("tx_begin", self._in_tx))
            try:
                yield
            finally:
                log.append(("tx_commit", self._in_tx))
                self._in_tx = False

        async def fetchval(self, sql, *args):
            if "FOR UPDATE" in sql:
                log.append(("for_update", self._in_tx))
                return "src-1"
            if "SELECT source_id FROM subscriptions" in sql:
                log.append(("read_source", self._in_tx))
                return "src-1"
            if "committed_seq" in sql:
                return 10
            if "min(seq)" in sql:
                return 6
            if "count(*)" in sql:
                return 5
            return None

        async def execute(self, sql, *args):
            log.append(("update_cursor", self._in_tx))
            return "UPDATE 1"

    conn = _SubConn()

    async def fake_try_lock(c, source_id):
        log.append(("try_lock", c.is_in_transaction()))
        attempts[0] += 1
        return attempts[0] >= 3

    async def fake_unlock(c, source_id):
        log.append(("unlock", c.is_in_transaction()))

    async def fast_sleep(_delay):
        log.append(("sleep", conn.is_in_transaction()))

    monkeypatch.setattr(ms, "try_lock", fake_try_lock)
    monkeypatch.setattr(ms, "unlock", fake_unlock)
    monkeypatch.setattr(subscriptions.asyncio, "sleep", fast_sleep)

    found = asyncio.run(subscriptions.reset_cursor_after(conn, "sched-1", NOW, wait=5.0))
    assert found == {"cursor_seq": 5, "committed_seq": 10, "events_after": 5}
    # Every try_lock and sleep happened outside any transaction and before FOR UPDATE.
    lock_events = [item for item in log if item[0] in ("try_lock", "sleep")]
    assert len(lock_events) == 5
    assert all(in_tx is False for _, in_tx in lock_events)
    assert log.index(("tx_begin", True)) > max(i for i, item in enumerate(log) if item[0] == "try_lock")
    assert ("for_update", True) in log and ("update_cursor", True) in log
    assert log[-1] == ("unlock", False)

    # Timeout case: SourceBusy raised with zero transactions opened.
    log.clear()

    async def always_busy(c, source_id):
        log.append(("try_lock", c.is_in_transaction()))
        return False

    monkeypatch.setattr(ms, "try_lock", always_busy)
    with pytest.raises(subscriptions.SourceBusy):
        asyncio.run(subscriptions.reset_cursor_after(conn, "sched-1", NOW, wait=0.0))
    assert not any(name == "tx_begin" or name == "for_update" for name, _ in log)

    # Caller already inside a transaction: uses a nested savepoint so an SQL error rolls back cleanly
    # and finally: unlock() runs without hitting an aborted transaction.
    log.clear()
    conn._in_tx = True
    monkeypatch.setattr(ms, "try_lock", AsyncMock(return_value=True))

    async def fail_on_update(sql, *args):
        log.append(("update_cursor_fail", conn._in_tx))
        raise RuntimeError("synthetic sql failure")

    monkeypatch.setattr(conn, "execute", fail_on_update)
    with pytest.raises(RuntimeError, match="synthetic sql failure"):
        asyncio.run(subscriptions.reset_cursor_after(conn, "sched-1", NOW, wait=5.0))
    assert ("tx_begin", True) in log
    assert ("tx_commit", True) in log
    assert log[-1][0] == "unlock"


def test_schedules_reset_cursor_polls_source_lock_outside_transaction(monkeypatch):
    """schedules.reset_cursor acquires a non-transactional connection so source-lock polling never runs in_tx."""
    from looper.agents import schedules as agent_schedules
    from looper.db import message_stream as ms, schedules as db_schedules

    events: list[tuple[str, bool]] = []
    attempts = [0]

    class _Conn:
        def __init__(self):
            self._in_tx = False

        def is_in_transaction(self) -> bool:
            return self._in_tx

        @asynccontextmanager
        async def transaction(self):
            self._in_tx = True
            events.append(("tx_begin", self._in_tx))
            try:
                yield
            finally:
                events.append(("tx_end", self._in_tx))
                self._in_tx = False

        async def fetchval(self, sql, *args):
            if "FOR UPDATE" in sql:
                events.append(("sub_for_update", self._in_tx))
                return "src-1"
            if "SELECT source_id FROM subscriptions" in sql:
                events.append(("read_source", self._in_tx))
                return "src-1"
            if "committed_seq" in sql:
                return 10
            if "min(seq)" in sql:
                return 6
            if "count(*)" in sql:
                return 5
            return None

        async def execute(self, sql, *args):
            events.append(("update_cursor", self._in_tx))
            return "UPDATE 1"

    conn = _Conn()

    class _Pool:
        @asynccontextmanager
        async def acquire(self):
            yield conn

    row = {"id": "sched-1", "kind": "subscription", "subscription": {"window": "cursor"}}

    async def fake_get_schedule(schedule_id, *, pool=None):
        events.append(("get_schedule", pool.is_in_transaction()))
        return row

    async def fake_lock_schedule(c, schedule_id):
        events.append(("lock_schedule", c.is_in_transaction()))
        return row

    async def fake_open_runs(c, schedule_id):
        events.append(("open_runs", c.is_in_transaction()))
        return []

    async def fake_try_lock(c, source_id):
        events.append(("try_lock", c.is_in_transaction()))
        attempts[0] += 1
        return attempts[0] >= 2

    async def fake_unlock(c, source_id):
        events.append(("unlock", c.is_in_transaction()))

    monkeypatch.setattr(agent_schedules.db_connection, "get_pool", lambda: _Pool())
    monkeypatch.setattr(db_schedules, "get_schedule", fake_get_schedule)
    monkeypatch.setattr(db_schedules, "lock_schedule", fake_lock_schedule)
    monkeypatch.setattr(db_schedules, "open_runs", fake_open_runs)
    monkeypatch.setattr(ms, "try_lock", fake_try_lock)
    monkeypatch.setattr(ms, "unlock", fake_unlock)
    monkeypatch.setattr(subscriptions.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(agent_schedules, "_schedule_answer", AsyncMock(return_value={"id": "sched-1"}))

    result = asyncio.run(agent_schedules.reset_cursor("sched-1", NOW - timedelta(minutes=5)))
    assert result == {"id": "sched-1", "cursor": {"cursor_seq": 5, "committed_seq": 10, "events_after": 5}}
    # Source-lock polling happened outside any transaction, while lock_schedule ran inside the inner tx.
    lock_polls = [e for e in events if e[0] == "try_lock"]
    assert len(lock_polls) == 2 and all(in_tx is False for _, in_tx in lock_polls)
    assert ("lock_schedule", True) in events
    assert events.index(("tx_begin", True)) > max(i for i, e in enumerate(events) if e[0] == "try_lock")
    assert events[-1] == ("unlock", False)


def test_connection_pool_max_size_and_acquire_timeout_configuration(monkeypatch):
    created: list[dict] = []

    class _FakePool:
        def terminate(self):
            pass

    async def fake_create_pool(dsn, **kwargs):
        created.append(kwargs)
        return _FakePool()

    monkeypatch.setattr(connection, "_fenced", False)
    monkeypatch.setattr(connection, "_pool", None)
    monkeypatch.setattr(connection.asyncpg, "create_pool", fake_create_pool)

    # Default max_size is 20 and default acquire timeout is 30.0.
    monkeypatch.delenv(connection.POOL_MAX_SIZE_ENV, raising=False)
    monkeypatch.delenv(connection.ACQUIRE_TIMEOUT_ENV, raising=False)
    asyncio.run(connection.init_pool("postgresql://localhost/test"))
    assert created[-1]["max_size"] == 20 and created[-1]["min_size"] == 2
    assert connection._acquire_timeout == 30.0

    # Env overrides default max_size and acquire timeout.
    monkeypatch.setenv(connection.POOL_MAX_SIZE_ENV, "32")
    monkeypatch.setenv(connection.ACQUIRE_TIMEOUT_ENV, "12.5")
    asyncio.run(connection.init_pool("postgresql://localhost/test"))
    assert created[-1]["max_size"] == 32
    assert connection._acquire_timeout == 12.5

    # Explicit max_size argument takes precedence over env (e.g., CLI tools).
    asyncio.run(connection.init_pool("postgresql://localhost/test", min_size=1, max_size=3, acquire_timeout=5.0))
    assert created[-1]["min_size"] == 1 and created[-1]["max_size"] == 3
    assert connection._acquire_timeout == 5.0

    # Invalid env values fail fast.
    monkeypatch.setenv(connection.POOL_MAX_SIZE_ENV, "0")
    with pytest.raises(ValueError, match=connection.POOL_MAX_SIZE_ENV):
        connection.resolved_pool_max_size()
    monkeypatch.delenv(connection.POOL_MAX_SIZE_ENV, raising=False)
    monkeypatch.setenv(connection.ACQUIRE_TIMEOUT_ENV, "-1")
    with pytest.raises(ValueError, match=connection.ACQUIRE_TIMEOUT_ENV):
        connection.resolved_acquire_timeout()

    # _BoundedPool enforces default timeout while allowing explicit overrides.
    seen_timeouts: list[float | None] = []
    monkeypatch.setattr(asyncpg.Pool, "acquire", lambda self, *, timeout=None: seen_timeouts.append(timeout))
    bounded = object.__new__(connection._BoundedPool)
    bounded.acquire()
    bounded.acquire(timeout=2.5)
    assert seen_timeouts == [5.0, 2.5]


# ---------------------------------------------------------------------------
# 4. Hot-path indexes migration registration and idempotency
# ---------------------------------------------------------------------------


def test_hot_path_indexes_migration_registration_order_and_idempotency():
    discovered = migrations.discover()
    names = [m.name for m in discovered]
    assert hot_path_indexes.name in names
    assert hot_path_indexes.name in [m.name for m in migrations.pending_migrations(discovered)]

    steps = migrations.online_steps(discovered)
    step = next(s for s in steps if s.migration == hot_path_indexes.name)
    assert step.marker == "hot_path_indexes_online"
    index_names = {idx for idx, _ in step.indexes}
    assert index_names == {
        "idx_schedule_notifications_channel_status",
        "idx_llm_records_created_at",
        "idx_llm_records_running",
        "idx_tasks_created_at_id",
        "idx_proactive_deliveries_body_stored",
        "idx_source_events_source_ingested",
    }

    # Fresh schema SQL adds proactive_bodies columns before creating the proactive_deliveries partial index.
    full_sql = migrations.schema_sql(connection.SCHEMA_PATH.read_text(encoding="utf-8"), discovered)
    col_pos = full_sql.index("ADD COLUMN IF NOT EXISTS body_stored_at")
    idx_pos = full_sql.index("idx_proactive_deliveries_body_stored")
    assert col_pos < idx_pos

    # Idempotent pending/apply behavior.
    class _MigConn:
        def __init__(self, *, marked: bool, present: bool):
            self.marked = marked
            self.present = present
            self.inserts: list[str] = []

        async def fetchval(self, sql, *args):
            if "schema_migrations" in sql:
                return self.marked
            return self.present

        async def execute(self, sql, *args):
            self.inserts.append(args[0])
            self.marked = True

    conn_missing = _MigConn(marked=False, present=False)
    assert asyncio.run(hot_path_indexes.pending(conn_missing)) is True
    assert asyncio.run(hot_path_indexes.apply(conn_missing, sql=full_sql, state="current")) is True
    assert conn_missing.inserts == [hot_path_indexes.name]
    assert asyncio.run(hot_path_indexes.pending(conn_missing)) is False
    assert asyncio.run(hot_path_indexes.apply(conn_missing, sql=full_sql, state="current")) is False

    conn_fresh = _MigConn(marked=False, present=True)
    assert asyncio.run(hot_path_indexes.pending(conn_fresh)) is False
    assert asyncio.run(hot_path_indexes.apply(conn_fresh, sql=full_sql, state="empty")) is False


# ---------------------------------------------------------------------------
# 5. cost_guard SQL optimization, single initialize load, and reservation rollback
# ---------------------------------------------------------------------------


def test_cost_guard_db_queries_use_union_metadata_projection_and_scoped_limits():
    queries: list[tuple[str, tuple]] = []

    class _CapturePool:
        async def fetch(self, sql, *args):
            queries.append((sql, args))
            return []

    pool = _CapturePool()
    asyncio.run(db_cost_guard.history(NOW, pool=pool))
    history_sql, history_args = queries[-1]
    assert "UNION" in history_sql
    assert "WHERE created_at >= $1" in history_sql
    assert "WHERE status = 'running'" in history_sql
    assert "jsonb_build_object" in history_sql
    assert ", r.metadata," not in history_sql
    assert history_args == (NOW - timedelta(days=30),)

    queries.clear()
    asyncio.run(db_cost_guard.limits(now=NOW, pool=pool))
    tasks_sql, tasks_args = queries[0]
    assert "t.status NOT IN ('completed', 'failed', 'cancelled', 'stopped')" in tasks_sql
    assert "t.created_at >= $1" in tasks_sql
    assert tasks_args == (NOW - timedelta(days=30),)


def test_cost_guard_initialize_deduplicates_settings_load(monkeypatch):
    from looper.agents import cost_holds

    load_mock = AsyncMock()
    monkeypatch.setattr(cg.settings, "load", load_mock)
    monkeypatch.setattr(cg.settings, "cached", lambda: Config(mode=Mode.OFF))
    monkeypatch.setattr(cost_holds, "initialize", AsyncMock())

    asyncio.run(cg.initialize(day_start=cg._local_day, pool=None))
    assert load_mock.await_count == 1


@pytest.mark.parametrize("exc_cls", [asyncio.CancelledError, RuntimeError])
def test_cost_guard_before_run_and_task_gate_roll_back_reservations_on_outer_io_failure(monkeypatch, exc_cls):
    async def check():
        g = cg.Guard(Config(mode=Mode.ENFORCE, daily_usd=10.0), clock=lambda: NOW)
        monkeypatch.setattr(cg, "_guard", g)
        monkeypatch.setattr(cg.store, "history", AsyncMock(return_value=[]))
        monkeypatch.setattr(cg.store, "limits", AsyncMock(return_value={}))
        monkeypatch.setattr(cg.store, "context", AsyncMock(return_value={"tasks": {}, "schedules": {}}))
        monkeypatch.setattr(g, "_usage_hold", AsyncMock(return_value=(None, None)))
        launch = SimpleNamespace(
            profile=SimpleNamespace(id="prof-1", provider=SimpleNamespace(auth="api_key")),
            max_budget_usd=2.0,
            model="claude-sonnet-4-6",
        )

        # before_run: failure during lock-outer _flush_problem rolls back _pending and _reserved.
        monkeypatch.setattr(cg, "_flush_problem", AsyncMock(side_effect=exc_cls("flush boom")))
        with pytest.raises(exc_cls):
            await cg.before_run(launch=launch, run_kind="worker", task_id="task-a")
        assert not g._pending
        assert all(v == 0.0 for v in g._reserved.values())
        await g.rebuild()
        assert all(v == 0.0 for v in g._reserved.values())

        # task_gate: failure during lock-outer _flush_problem rolls back _pending, _reserved and _queued.
        if exc_cls is asyncio.CancelledError:
            with pytest.raises(asyncio.CancelledError):
                await cg.task_gate("task-a", cg.RunKind.WORKER, launch, reserve=True, step_id="s1")
        else:
            # First _flush_problem raises RuntimeError; second (inside except Exception) succeeds.
            monkeypatch.setattr(cg, "_flush_problem", AsyncMock(side_effect=[RuntimeError("flush boom"), None]))
            res = await cg.task_gate("task-a", cg.RunKind.WORKER, launch, reserve=True, step_id="s1")
            assert res.problem is not None
        assert not g._pending
        assert not g._queued
        assert all(v == 0.0 for v in g._reserved.values())
        await g.rebuild()
        assert all(v == 0.0 for v in g._reserved.values())

        # task_gate success binds dispatch_task_id & dispatch_step_id inside the lock so release_queued works immediately.
        monkeypatch.setattr(cg, "_flush_problem", AsyncMock(return_value=None))
        admitted = await cg.task_gate("task-b", cg.RunKind.WORKER, launch, reserve=True, step_id="s2")
        assert admitted.reservation is not None
        assert admitted.reservation.dispatch_task_id == "task-b"
        assert admitted.reservation.dispatch_step_id == "s2"
        await cg.release_queued("task-b")
        assert not g._pending
        assert not g._queued
        assert all(v == 0.0 for v in g._reserved.values())

    asyncio.run(check())


# ---------------------------------------------------------------------------
# 6. Batched housekeeping: llm_record_events, scheduled tasks, retain_bodies
# ---------------------------------------------------------------------------


def test_housekeeping_batched_prune_helpers_and_loop(monkeypatch, tmp_path):
    executed: list[tuple[str, tuple]] = []

    class _HkConn:
        async def fetch(self, sql, *args):
            executed.append((sql, args))
            return [{"id": "sched-task-1"}, {"id": "sched-task-2"}]

        async def execute(self, sql, *args):
            executed.append((sql, args))
            if "DELETE FROM llm_record_events" in sql:
                return "DELETE 42"
            if "DELETE FROM tasks" in sql:
                return "DELETE 2"
            return "DELETE 0"

    conn = _HkConn()
    before = NOW - timedelta(days=30)

    ev_count = asyncio.run(housekeeping._prune_llm_record_events(conn, before, batch_size=250))
    assert ev_count == 42
    ev_sql, ev_args = executed[-1]
    assert "r.status <> 'running'" in ev_sql and "LIMIT $2" in ev_sql
    assert ev_args == (before, 250)

    executed.clear()
    task_count = asyncio.run(housekeeping._prune_expired_scheduled_tasks(conn, before, batch_size=100))
    assert task_count == 2
    select_sql, select_args = executed[0]
    assert "t.schedule_id IS NOT NULL" in select_sql
    assert "NOT EXISTS (SELECT 1 FROM schedule_runs sr WHERE sr.task_id = t.id)" in select_sql
    assert "NOT EXISTS (SELECT 1 FROM schedules s WHERE s.planner_session_task_id = t.id)" in select_sql
    assert "NOT EXISTS (SELECT 1 FROM task_worktrees tw WHERE tw.task_id = t.id AND tw.state = 'active')" in select_sql
    assert "NOT EXISTS (SELECT 1 FROM step_workspaces sw WHERE sw.task_id = t.id AND sw.removed_at IS NULL)" in select_sql
    assert "FOR UPDATE SKIP LOCKED" in select_sql and "LIMIT $2" in select_sql
    assert select_args == (before, 100)
    delete_tables = [sql.split()[2] for sql, _ in executed[1:]]
    assert delete_tables == ["task_steps", "activity", "task_plans", "agent_sessions", "tasks"]

    # run_once accumulates multi-batch counts cleanly.
    from looper.agents import memory_lessons, skill_proposal_notice, skill_proposals, skill_versions

    @asynccontextmanager
    async def fake_tx():
        yield None

    monkeypatch.setattr(housekeeping.db_connection, "transaction", fake_tx)
    monkeypatch.setattr(housekeeping.scheduler_settings, "run_retention_days", AsyncMock(return_value=30))
    monkeypatch.setattr(housekeeping.db_schedules, "prune_runs", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.db_schedules, "prune_notifications", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.db_schedules, "open_log_paths", AsyncMock(return_value=[]))
    monkeypatch.setattr(housekeeping, "_prune_expired_scheduled_tasks", AsyncMock(side_effect=[500, 12, 0]))
    monkeypatch.setattr(housekeeping, "_prune_llm_record_events", AsyncMock(side_effect=[5000, 3, 0]))
    monkeypatch.setattr(housekeeping.manager_events, "prune", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.channel_outbox, "purge", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.admission, "enabled", lambda: False)
    monkeypatch.setattr(skill_versions, "purge_tombstones", AsyncMock(return_value=0))
    monkeypatch.setattr(skill_proposals, "expire_due", AsyncMock(return_value=0))
    monkeypatch.setattr(skill_proposal_notice, "notify_pending", AsyncMock(return_value=False))
    monkeypatch.setattr(memory_lessons, "settings_view", AsyncMock(return_value={"enabled": False}))
    monkeypatch.setattr(housekeeping.decision_snapshots, "enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(housekeeping.proactive_deliveries, "clear_bodies", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.proactive_deliveries, "purge", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.idle_checks, "purge", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping.attention_acks, "housekeeping", AsyncMock(return_value=0))
    monkeypatch.setattr(housekeeping, "_prune_llm_requests", AsyncMock())

    report = asyncio.run(housekeeping.run_once(tmp_path, NOW, current_runner=None, commands=None))
    assert report.scheduled_tasks == 512
    assert report.llm_record_events == 5003
    assert report.failed_steps == {}


def test_retain_bodies_batches_updates_with_limit_across_transactions(monkeypatch):
    tx_opens = [0]
    batch_results = iter(["UPDATE 10", "UPDATE 10", "UPDATE 4"])
    update_sqls: list[tuple[str, tuple]] = []
    retention_marks: list[datetime] = []
    retention_days = [30]

    class _BodyConn:
        async def fetchrow(self, sql, *args):
            return {"app_body_retention_days": 30, "body_retention_days": retention_days[0]}

        async def execute(self, sql, *args):
            if "pg_advisory_xact_lock" in sql:
                return "SELECT 1"
            if "UPDATE source_events" in sql:
                update_sqls.append((sql, args))
                if len(update_sqls) == 1:
                    retention_days[0] = 90
                return next(batch_results)
            if "UPDATE event_sources SET retention_last_at" in sql:
                retention_marks.append(args[1])
                return "UPDATE 1"
            return "OK"

    @asynccontextmanager
    async def fake_tx(_db):
        tx_opens[0] += 1
        yield _BodyConn()

    monkeypatch.setattr(message_stream, "transaction", fake_tx)
    dropped = asyncio.run(message_stream.retain_bodies("src-1", now=NOW, batch_size=10))
    assert dropped == 24
    # 3 batched update txs, each re-reading retention_days under FOR UPDATE
    assert tx_opens[0] == 3
    assert len(update_sqls) == 3
    assert all("LIMIT $5" in sql and args[-1] == 10 for sql, args in update_sqls)
    assert [args[3] for _, args in update_sqls] == [30, 90, 90]
    assert retention_marks == [NOW]


# ---------------------------------------------------------------------------
# 7. vault_obs_srv shared HTTP client & trust_env=False
# ---------------------------------------------------------------------------


def test_vault_obs_srv_reuses_client_ignores_proxy_env_and_closes_cleanly(monkeypatch, tmp_path: Path):
    from tests.test_vault_obs_srv import Fake, TOKEN

    token_file = tmp_path / "token"
    token_file.write_text(f"{TOKEN}\n")
    server = Fake()
    server.respond = lambda route, body: (200, {"hits": [], "total": 0})
    try:
        # Poison proxy env vars so a client with trust_env=True would fail to reach localhost.
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)

        cfg = vault.check_config({
            "backend": "obs-srv",
            "obs_srv_scope": "whole_vault",
            "obs_srv_url": server.url,
            "obs_srv_token_file": str(token_file),
        })

        async def check():
            await vault_obs_srv.aclose()
            r1 = await vault_obs_srv.call(cfg, "/v1/search", {"query": "a", "limit": 1}, "search")
            first_client = vault_obs_srv._client
            assert first_client is not None
            assert isinstance(first_client, httpx.AsyncClient)
            assert first_client._trust_env is False

            r2 = await vault_obs_srv.call(cfg, "/v1/search", {"query": "b", "limit": 1}, "search")
            assert vault_obs_srv._client is first_client
            assert r1 == {"hits": [], "total": 0} and r2 == {"hits": [], "total": 0}

            await vault_obs_srv.aclose()
            assert first_client.is_closed is True
            assert vault_obs_srv._client is None

            # A call after close transparently opens a fresh client.
            await vault_obs_srv.call(cfg, "/v1/search", {"query": "c", "limit": 1}, "search")
            second_client = vault_obs_srv._client
            assert second_client is not None and second_client is not first_client
            await vault_obs_srv.aclose()

        asyncio.run(check())
        assert len(server.requests) == 3
    finally:
        server.server.shutdown()
        server.server.server_close()


@pytest.mark.parametrize("exc_cls", [TimeoutError, ConnectionError])
def test_memory_write_attempt_does_not_block_on_transient_db_error_in_still_writing(
    monkeypatch, tmp_path: Path, exc_cls: type[OSError],
):
    """Transient DB TimeoutError/ConnectionError (subclasses of OSError) in still_writing() propagate for reconcile."""
    from looper.agents import memory_model as model, memory_settings

    repo = tmp_path / "vault-repo"
    repo.mkdir()
    config = SimpleNamespace(backend="files", path=repo)
    settings = SimpleNamespace(branch="main")
    candidate_row = {
        "id": 7,
        "state": "writing",
        "attempts": 1,
        "revision": 1,
        "confirmed_hash": "hash-1",
        "confirmed_event_id": 99,
        "kind": "preference",
    }
    snapshot = {"candidate": candidate_row, "revision": {"changes": []}, "sources": []}

    class _TxConn:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def fetch(self, sql, *args):
            return []

        async def fetchrow(self, sql, *args):
            if "FROM memory_candidates WHERE id = $1 FOR UPDATE" in sql:
                return candidate_row
            if "FROM memory_candidate_events WHERE id = $1" in sql:
                return {"id": 99, "created_at": NOW, "via": "dashboard"}
            if "SELECT state, attempts, revision, confirmed_hash FROM memory_candidates" in sql:
                raise exc_cls("transient db outage")
            return None

    class _FakePool:
        @asynccontextmanager
        async def acquire(self):
            yield _TxConn()

    service = memory_write.MemoryWriteService(tmp_path / "runtime", db=_FakePool())
    service._reconciled.add(str(repo))
    failure_mock = AsyncMock()
    monkeypatch.setattr(service, "_failure", failure_mock)
    monkeypatch.setattr(memory_write.store, "get", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(vault, "load_any", AsyncMock(return_value=(config, None)))
    monkeypatch.setattr(memory_settings, "stored", AsyncMock(return_value={"enabled": True}))
    monkeypatch.setattr(model, "check_settings", lambda raw, cfg: settings)

    def fake_write(cfg, st, found, r, runtime_root, still_writing=None):
        assert still_writing is not None
        still_writing()
        return "deadbeef"

    monkeypatch.setattr(memory_write, "_write", fake_write)

    with pytest.raises(exc_cls, match="transient db outage"):
        asyncio.run(service._attempt(_FakePool(), config, settings, None, repo, 7))

    # Candidate was NOT permanently blocked as vault_problem, and repo was unmarked so next tick reconciles.
    failure_mock.assert_not_awaited()
    assert str(repo) not in service._reconciled
