"""Schema setup and teardown in ``run_db`` do not spend the test body's deadline.

The slow phases below are an awaited event that stands in for that many seconds.
Nothing in this file sleeps for the simulated duration.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from looper.db import connection
from tests import db_support
from tests.db_support import run_db


class _Stall:
    """One phase's simulated delay. The deadline helper releases it, or the budget cancels it."""

    def __init__(self) -> None:
        self.seconds = 0.0
        self.waiting: asyncio.Future[None] | None = None

    async def for_seconds(self, seconds: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.seconds = seconds
        self.waiting = future
        try:
            await future
        finally:
            if self.waiting is future:
                self.waiting = None

    def release(self) -> None:
        waiting = self.waiting
        self.waiting = None
        if waiting is not None and not waiting.done():
            waiting.set_result(None)


def _install_clock(monkeypatch: pytest.MonkeyPatch, stall: _Stall) -> None:
    async def deadline(timeout: float) -> None:
        for _ in range(200):
            if stall.waiting is not None:
                break
            await asyncio.sleep(0)
        else:
            await asyncio.Event().wait()
            return
        if stall.seconds > timeout:
            return
        stall.release()
        await asyncio.Event().wait()

    monkeypatch.setattr(db_support, "_phase_deadline", deadline)


def _run(monkeypatch: pytest.MonkeyPatch, *, setup_seconds: float, body_seconds: float,
         teardown_seconds: float, events: list[str]) -> None:
    stall = _Stall()
    _install_clock(monkeypatch, stall)
    monkeypatch.setattr(db_support, "DSN", "postgresql://postgres@example.invalid/budget")

    @asynccontextmanager
    async def schema(*, max_size: int = 3):
        events.append(f"open:{max_size}")
        yield object()
        events.append("teardown")
        if teardown_seconds:
            await stall.for_seconds(teardown_seconds)

    async def ensure(_pool) -> None:
        events.append("ensure")
        if setup_seconds:
            await stall.for_seconds(setup_seconds)

    async def body(_pool) -> None:
        events.append("body")
        if body_seconds:
            await stall.for_seconds(body_seconds)

    monkeypatch.setattr(db_support, "fresh_schema", schema)
    monkeypatch.setattr(connection, "ensure_schema", ensure)
    run_db(body, timeout=5)


@pytest.mark.parametrize(
    ("setup_seconds", "body_seconds", "teardown_seconds", "expected"),
    [
        pytest.param(6, 0, 0, None, id="schema-setup-6s"),
        pytest.param(0, 6, 0, "test body exceeded 5s", id="body-6s"),
        pytest.param(31, 0, 0, "schema setup exceeded 30s", id="schema-setup-31s"),
        pytest.param(0, 0, 6, None, id="teardown-6s"),
        pytest.param(0, 0, 31, "schema teardown exceeded 30s", id="teardown-31s"),
    ],
)
def test_schema_phases_keep_their_own_budget(monkeypatch, setup_seconds, body_seconds, teardown_seconds,
                                             expected) -> None:
    """6s of schema work finishes under the 30s schema budget; a body over 5s still fails as the test."""
    monkeypatch.delenv("LOOPER_TEST_TIME_SCALE", raising=False)
    events: list[str] = []
    if expected is None:
        _run(monkeypatch, setup_seconds=setup_seconds, body_seconds=body_seconds,
             teardown_seconds=teardown_seconds, events=events)
    else:
        with pytest.raises(TimeoutError, match="^" + expected + "$"):
            _run(monkeypatch, setup_seconds=setup_seconds, body_seconds=body_seconds,
                 teardown_seconds=teardown_seconds, events=events)
    assert events[0] == "open:3"
    assert "ensure" in events
    if expected == "schema setup exceeded 30s":
        assert "body" not in events
    else:
        assert "body" in events
    assert "teardown" in events


def test_a_timeout_from_the_body_keeps_its_own_message(monkeypatch) -> None:
    """A TimeoutError the test raises is the test's, not a schema-setup failure."""
    stall = _Stall()
    _install_clock(monkeypatch, stall)
    monkeypatch.setattr(db_support, "DSN", "postgresql://postgres@example.invalid/budget")

    @asynccontextmanager
    async def schema(*, max_size: int = 3):
        yield object()

    async def ensure(_pool) -> None:
        return None

    async def body(_pool) -> None:
        raise TimeoutError("outbound delivery is still pending")

    monkeypatch.setattr(db_support, "fresh_schema", schema)
    monkeypatch.setattr(connection, "ensure_schema", ensure)
    with pytest.raises(TimeoutError, match="^outbound delivery is still pending$"):
        run_db(body, timeout=5)


@pytest.mark.parametrize(
    ("env_scale", "factor"),
    [
        pytest.param(None, 1.0, id="default-unset"),
        pytest.param("2", 2.0, id="scale-2"),
    ],
)
def test_schema_phase_bounds_scale_with_time_scale(monkeypatch, env_scale, factor) -> None:
    """Schema setup, test body and schema teardown budgets all scale with LOOPER_TEST_TIME_SCALE."""
    if env_scale is None:
        monkeypatch.delenv("LOOPER_TEST_TIME_SCALE", raising=False)
    else:
        monkeypatch.setenv("LOOPER_TEST_TIME_SCALE", env_scale)
    monkeypatch.setattr(db_support, "DSN", "postgresql://postgres@example.invalid/budget")
    seen: list[tuple[str, float | None]] = []
    real_bounded = db_support._bounded

    async def capture_bounded(awaitable, timeout, *, phase):
        seen.append((phase, timeout))
        return await real_bounded(awaitable, timeout, phase=phase)

    @asynccontextmanager
    async def schema(*, max_size: int = 3):
        yield object()

    async def ensure(_pool) -> None:
        return None

    async def body(_pool) -> None:
        return None

    monkeypatch.setattr(db_support, "_bounded", capture_bounded)
    monkeypatch.setattr(db_support, "fresh_schema", schema)
    monkeypatch.setattr(connection, "ensure_schema", ensure)
    run_db(body, timeout=5)
    assert seen == [
        ("schema setup", db_support.SCHEMA_PHASE_TIMEOUT * factor),
        ("test body", 5 * factor),
        ("schema teardown", db_support.SCHEMA_PHASE_TIMEOUT * factor),
    ]


async def _assert_until_deadline(
    monkeypatch: pytest.MonkeyPatch,
    *,
    expected_timeout: float,
    until_timeout: float | None = None,
) -> None:
    loop = asyncio.get_running_loop()
    real_sleep = asyncio.sleep
    start = 100.0
    expected_deadline = start + expected_timeout
    now = [start]

    async def yield_once(_delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(loop, "time", lambda: now[0])
    monkeypatch.setattr(db_support.asyncio, "sleep", yield_once)
    until_kwargs = {} if until_timeout is None else {"timeout": until_timeout}

    checks = 0

    def ready_just_before_deadline() -> bool:
        nonlocal checks
        checks += 1
        if checks == 1:
            now[0] = expected_deadline - 0.1
            return False
        return True

    await db_support.until(ready_just_before_deadline, "before deadline", **until_kwargs)
    assert checks == 2

    now[0] = start
    at_deadline = 0

    def never_ready() -> bool:
        nonlocal at_deadline
        at_deadline += 1
        if at_deadline == 1:
            now[0] = expected_deadline
            return False
        # Fail on the second poll rather than stepping the clock so any deadline overshoot fails in O(1) without spinning.
        raise RuntimeError(
            f"until did not time out at expected deadline {expected_deadline:g}s (polled again at {now[0]:g}s)"
        )

    with pytest.raises(AssertionError, match="timed out waiting for past deadline"):
        await db_support.until(never_ready, "past deadline", **until_kwargs)
    assert at_deadline == 1


@pytest.mark.parametrize(
    ("env_scale", "factor"),
    [
        pytest.param(None, 1.0, id="default-unset"),
        pytest.param("2", 2.0, id="scale-2"),
    ],
)
def test_db_support_helper_bounds_scale_with_time_scale(monkeypatch, tmp_path, env_scale, factor) -> None:
    """Machine-speed connection, wait and HTTP helper bounds scale with LOOPER_TEST_TIME_SCALE."""
    from contextlib import contextmanager

    import asyncpg
    import httpx

    from evals.prompt_regression import runner
    from looper.agents.http_server import AgentHTTPServer
    from looper.db import api_clients

    if env_scale is None:
        monkeypatch.delenv("LOOPER_TEST_TIME_SCALE", raising=False)
    else:
        monkeypatch.setenv("LOOPER_TEST_TIME_SCALE", env_scale)
    monkeypatch.setattr(db_support, "DSN", "postgresql://postgres@example.invalid/budget")

    connect_kwargs: list[dict[str, object]] = []

    class _FakeConn:
        async def execute(self, *_args, **_kwargs) -> None:
            return None

        async def close(self) -> None:
            return None

    async def fake_connect(_dsn: str, **kwargs: object) -> _FakeConn:
        connect_kwargs.append(kwargs)
        return _FakeConn()

    @contextmanager
    def fake_fresh_database(_admin_url: str):
        yield ("postgresql://postgres@example.invalid/fresh", 0.0)

    async def noop(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(asyncpg, "connect", fake_connect)
    monkeypatch.setattr(runner, "fresh_database", fake_fresh_database)
    monkeypatch.setattr(connection, "ensure_schema", noop)

    with db_support.fresh_database_without_recording("postgresql://postgres@example.invalid/admin"):
        pass
    assert connect_kwargs == [{"timeout": 10 * factor, "command_timeout": 30 * factor}]

    connect_kwargs.clear()

    async def check_fresh_connection() -> None:
        async with db_support.fresh_connection():
            pass
        async with db_support.fresh_connection(command_timeout=60):
            pass

    asyncio.run(check_fresh_connection())
    assert connect_kwargs == [
        {"command_timeout": 15 * factor},
        {"command_timeout": 60 * factor},
    ]

    asyncio.run(_assert_until_deadline(monkeypatch, expected_timeout=15.0 * factor))

    http_timeouts: list[object] = []

    class _FakeAsyncClient:
        def __init__(self, **kwargs: object) -> None:
            http_timeouts.append(kwargs.get("timeout"))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> None:
            return None

    async def fake_create_client(*_args, **_kwargs):
        return ("id", "token")

    monkeypatch.setattr(api_clients, "create", fake_create_client)
    monkeypatch.setattr(AgentHTTPServer, "start", noop)
    monkeypatch.setattr(AgentHTTPServer, "stop", noop)
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    async def check_v1_api() -> None:
        async with db_support.v1_api(tmp_path, object()):
            pass

    asyncio.run(check_v1_api())
    assert http_timeouts == [10 * factor]


def test_until_deadline_check_fails_fast_when_deadline_exceeds_expected(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deadline larger than expected must fail loudly on the second poll instead of spinning forever."""
    monkeypatch.delenv("LOOPER_TEST_TIME_SCALE", raising=False)
    with pytest.raises(RuntimeError, match="did not time out at expected deadline"):
        asyncio.run(_assert_until_deadline(monkeypatch, expected_timeout=15.0, until_timeout=16.0))
