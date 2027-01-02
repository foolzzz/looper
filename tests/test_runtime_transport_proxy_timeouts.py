"""Regression tests for runtime transport timeouts, cancellation safety, and recording proxy bounds."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from looper.agents.llmrec import ROUTES_DIR, STATE_FILE, RouteFile
from looper.agents.llmrec import __main__ as llmrec_main
from looper.agents.llmrec.control import ProxyControl
from looper.agents.llmrec.proxy import (
    DEFAULT_READ_IDLE_S,
    DEFAULT_WRITE_IDLE_S,
    PROXY_SHUTDOWN_CLEANUP_SECONDS,
    Proxy,
    _ClientWriteTimeout,
)
from looper.agents.runtimes.channel import DeliveryResult
from looper.agents.runtimes.acp_resident import AcpResidentSession, AcpResidentSpec
from looper.agents.runtimes.codex_steer import CodexAppServerSession
from looper.agents.runtimes.live_session import CodexLiveSession
from looper.agents.runtimes.warm_pool import WarmAcpPool, WarmInitializedHandle, WarmProcessKey


# ---------------------------------------------------------------------------
# 1. Codex dedicated app-server premature EOF handling
# ---------------------------------------------------------------------------


class _FakeStreamWriter:
    def __init__(self, *, drain_hook=None) -> None:
        self.writes: list[bytes] = []
        self._closing = False
        self._drain_hook = drain_hook

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        if self._drain_hook is not None:
            await self._drain_hook()

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        self._closing = True


class _FakeDedicatedProcess:
    def __init__(self, stdout: asyncio.StreamReader, *, drain_hook=None) -> None:
        self.pid = 42424
        self.stdout = stdout
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_eof()
        self.stdin = _FakeStreamWriter(drain_hook=drain_hook)
        self.returncode: int | None = None

    async def wait(self) -> int:
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode


def _make_dedicated_codex_session(stdout: asyncio.StreamReader) -> CodexAppServerSession:
    session = CodexAppServerSession(["codex", "app-server"], cwd="/tmp", model="gpt-5-codex")
    proc = _FakeDedicatedProcess(stdout)
    session._process = proc  # type: ignore[assignment]
    session._started = True
    session._thread_id = "thr_dedicated_1"
    session._reader_task = asyncio.create_task(session._read_loop())
    return session


def test_codex_dedicated_empty_eof_fails() -> None:
    async def run() -> None:
        stdout = asyncio.StreamReader()
        session = _make_dedicated_codex_session(stdout)
        live = CodexLiveSession(session)

        async def drive() -> None:
            while not session._pending:
                await asyncio.sleep(0.005)
            req_id = next(iter(session._pending))
            stdout.feed_data(
                (json.dumps({"id": req_id, "result": {"turn": {"id": "turn_1"}}}) + "\n").encode()
            )
            await asyncio.sleep(0.01)
            stdout.feed_eof()

        driver = asyncio.create_task(drive())
        events: list[dict[str, Any]] = []
        result = await live.run_turn("hello", lambda ev: _noop_async(events.append(ev)))
        await driver
        assert result.outcome == "failed"
        assert result.summary == ""
        assert result.error is not None and "exited" in result.error.lower()

    asyncio.run(run())


def test_codex_dedicated_partial_output_then_eof_fails_and_preserves_text() -> None:
    async def run() -> None:
        stdout = asyncio.StreamReader()
        session = _make_dedicated_codex_session(stdout)
        live = CodexLiveSession(session)

        async def drive() -> None:
            while not session._pending:
                await asyncio.sleep(0.005)
            req_id = next(iter(session._pending))
            stdout.feed_data(
                (json.dumps({"id": req_id, "result": {"turn": {"id": "turn_2"}}}) + "\n").encode()
            )
            await asyncio.sleep(0.01)
            stdout.feed_data(
                (
                    json.dumps(
                        {
                            "method": "item/completed",
                            "params": {
                                "item": {
                                    "id": "item_1",
                                    "type": "agentMessage",
                                    "text": "partial progress before crash",
                                }
                            },
                        }
                    )
                    + "\n"
                ).encode()
            )
            await asyncio.sleep(0.01)
            stdout.feed_eof()

        driver = asyncio.create_task(drive())
        result = await live.run_turn("hello", lambda _ev: _noop_async(None))
        await driver
        assert result.outcome == "failed"
        assert result.summary == "partial progress before crash"
        assert result.error is not None

    asyncio.run(run())


def test_codex_dedicated_completed_turn_then_eof_succeeds() -> None:
    async def run() -> None:
        stdout = asyncio.StreamReader()
        session = _make_dedicated_codex_session(stdout)
        live = CodexLiveSession(session)

        async def drive() -> None:
            while not session._pending:
                await asyncio.sleep(0.005)
            req_id = next(iter(session._pending))
            stdout.feed_data(
                (json.dumps({"id": req_id, "result": {"turn": {"id": "turn_3"}}}) + "\n").encode()
            )
            await asyncio.sleep(0.01)
            stdout.feed_data(
                (
                    json.dumps(
                        {
                            "method": "item/completed",
                            "params": {
                                "item": {
                                    "id": "item_2",
                                    "type": "agentMessage",
                                    "text": "all done",
                                }
                            },
                        }
                    )
                    + "\n"
                ).encode()
            )
            stdout.feed_data(
                (
                    json.dumps(
                        {
                            "method": "turn/completed",
                            "params": {"turn": {"id": "turn_3", "status": "completed"}},
                        }
                    )
                    + "\n"
                ).encode()
            )
            await asyncio.sleep(0.01)
            stdout.feed_eof()

        driver = asyncio.create_task(drive())
        result = await live.run_turn("hello", lambda _ev: _noop_async(None))
        await driver
        assert result.outcome == "succeeded"
        assert result.summary == "all done"
        assert result.error is None

    asyncio.run(run())


def test_codex_live_session_fails_when_underlying_stream_omits_result_event() -> None:
    class _TruncatedAppSession:
        session_id = "thr_truncated"

        async def start(self) -> None:
            return None

        async def run_turn(self, _prompt: str):
            yield {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "halfway answer"}]},
            }

        async def steer(self, _text: str) -> DeliveryResult:
            return DeliveryResult.REJECTED

        async def interrupt(self) -> bool:
            return False

        async def stop(self) -> None:
            return None

    async def run() -> None:
        live = CodexLiveSession(_TruncatedAppSession())  # type: ignore[arg-type]
        result = await live.run_turn("hello", lambda _ev: _noop_async(None))
        assert result.outcome == "failed"
        assert result.summary == "halfway answer"
        assert result.error is not None and "turn/completed" in result.error

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. ACP steer cancellation and setup request timeouts
# ---------------------------------------------------------------------------


def _make_acp_session(*, drain_hook=None) -> tuple[AcpResidentSession, _FakeDedicatedProcess]:
    spec = AcpResidentSpec(
        runtime_name="agy",
        argv=("agy", "acp"),
        prompt_steers=True,
    )
    session = AcpResidentSession(
        label="test-acp",
        runtime_label="Agy",
        parse_resident=lambda *_args, **_kw: spec,
        use_warm_pool=False,
    )
    stdout = asyncio.StreamReader()
    proc = _FakeDedicatedProcess(stdout, drain_hook=drain_hook)
    session._spec = spec
    session._process = proc  # type: ignore[assignment]
    session._session = "sess_1"
    session._active = True
    session._requests = 1
    session._prompt_ids = deque([1])
    session._prompt_id = 1
    return session, proc


def test_acp_steer_cancelled_while_waiting_lock_leaves_no_orphan_id() -> None:
    async def run() -> None:
        session, proc = _make_acp_session()
        await session._write_lock.acquire()
        steer_task = asyncio.create_task(session.steer("follow up"))
        await asyncio.sleep(0.01)
        steer_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await steer_task
        session._write_lock.release()

        assert proc.stdin.writes == []
        assert list(session._prompt_ids) == [1]
        assert session._uncertain_steer_ids == set()

    asyncio.run(run())


def test_acp_steer_cancelled_during_drain_marks_uncertain_and_drains_on_turn_end() -> None:
    async def run() -> None:
        drain_entered = asyncio.Event()
        release_drain = asyncio.Event()
        drain_calls = 0

        async def drain_hook() -> None:
            nonlocal drain_calls
            drain_calls += 1
            if drain_calls == 1:
                drain_entered.set()
                await release_drain.wait()

        session, proc = _make_acp_session(drain_hook=drain_hook)
        steer_task = asyncio.create_task(session.steer("mid-turn steer"))
        await drain_entered.wait()
        steer_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await steer_task

        assert len(proc.stdin.writes) == 1
        assert list(session._prompt_ids) == [1, 2]
        assert session._uncertain_steer_ids == {2}

        # Simulate original prompt completing (id=1) while uncertain steer (id=2)
        # is answered after session/cancel.
        session._prompt_ids.popleft()
        session._prompt_id = session._prompt_ids[0]
        assert all(pid in session._uncertain_steer_ids for pid in session._prompt_ids)

        async def reply_cancel() -> None:
            await asyncio.sleep(0.01)
            session._inbox.put_nowait({"jsonrpc": "2.0", "id": 2, "result": {"stopReason": "cancelled"}})

        replier = asyncio.create_task(reply_cancel())
        await session._drain_uncertain_steers("sess_1")
        await replier

        assert list(session._prompt_ids) == []
        assert session._uncertain_steer_ids == set()
        assert any(b'"session/cancel"' in w for w in proc.stdin.writes)
        assert session._process is proc

    asyncio.run(run())


def test_acp_request_timeout_covers_blocked_drain_and_discards_process() -> None:
    async def run() -> None:
        never = asyncio.Event()

        async def blocked_drain() -> None:
            await never.wait()

        session, _proc = _make_acp_session(drain_hook=blocked_drain)
        ended = False

        async def fake_end() -> None:
            nonlocal ended
            ended = True
            session._process = None

        session._end_process = fake_end  # type: ignore[method-assign]

        with pytest.raises(TimeoutError):
            await session._request("initialize", {}, timeout=0.02)

        assert session._pending == {}
        assert ended is True

    asyncio.run(run())


def test_acp_request_timeout_covers_write_lock_wait_and_discards_process() -> None:
    async def run() -> None:
        session, _proc = _make_acp_session()
        ended = False

        async def fake_end() -> None:
            nonlocal ended
            ended = True
            session._process = None

        session._end_process = fake_end  # type: ignore[method-assign]
        await session._write_lock.acquire()
        try:
            with pytest.raises(TimeoutError):
                await session._request("session/new", {}, timeout=0.02)
        finally:
            session._write_lock.release()

        assert session._pending == {}
        assert ended is True

    asyncio.run(run())


def test_acp_request_response_only_timeout_preserves_process_and_clears_pending() -> None:
    async def run() -> None:
        session, proc = _make_acp_session()
        ended = False

        async def fake_end() -> None:
            nonlocal ended
            ended = True

        session._end_process = fake_end  # type: ignore[method-assign]

        with pytest.raises(TimeoutError):
            await session._request("session/new", {}, timeout=0.02)

        assert session._pending == {}
        assert ended is False
        assert session._process is proc

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Warm pool adopt_initialized cancellation safety
# ---------------------------------------------------------------------------


@dataclass
class _DummyProc:
    pid: int
    returncode: int | None = None
    stdin: Any = None
    stdout: Any = None


def test_warm_pool_adopt_initialized_delivers_healthy_without_awaiting_stale(monkeypatch) -> None:
    from looper.agents.runtimes import warm_pool as wp

    now = [100.0]
    pool = WarmAcpPool(max_total=4, idle_ttl_seconds=30.0, clock=lambda: now[0])
    key = WarmProcessKey("agy", "/bin/agy", ("acp",), "acct-1", "default", None)

    release_cleanup = asyncio.Event()
    terminated: list[int] = []

    async def slow_terminate(handle: Any) -> None:
        await release_cleanup.wait()
        terminated.append(handle.process.pid)

    monkeypatch.setattr(wp, "_terminate_handle", slow_terminate)

    async def run() -> None:
        stale_proc = _DummyProc(pid=1001, stdin=_FakeStreamWriter(), stdout=asyncio.StreamReader())
        healthy_proc = _DummyProc(pid=1002, stdin=_FakeStreamWriter(), stdout=asyncio.StreamReader())
        stale_handle = WarmInitializedHandle(
            process=stale_proc,  # type: ignore[arg-type]
            reader=None,
            writer=None,
            key=key,
            capabilities={},
            created_at=10.0,  # expired (age 90s > 30s)
        )
        healthy_handle = WarmInitializedHandle(
            process=healthy_proc,  # type: ignore[arg-type]
            reader=None,
            writer=None,
            key=key,
            capabilities={},
            created_at=95.0,  # fresh
        )
        pool._initialized = [stale_handle, healthy_handle]

        # Must return healthy handle immediately without blocking on slow stale teardown.
        async with asyncio.timeout(0.1):
            adopted = await pool.adopt_initialized(key, replenish=False)
        assert adopted is healthy_handle
        assert pool.hits == 1
        assert pool.evicted == 1
        assert pool.initialized_size == 0

        # Pool owns the stale cleanup task and joins it on shutdown().
        shutdown_task = asyncio.create_task(pool.shutdown())
        await asyncio.sleep(0.01)
        assert not shutdown_task.done()
        release_cleanup.set()
        await shutdown_task
        assert terminated == [1001]

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Recording proxy upstream idle read & downstream write deadlines
# ---------------------------------------------------------------------------


class _MemorySink:
    def __init__(self) -> None:
        self.captures: list[Any] = []
        self.healthy = True
        self.recorded = 0
        self.gaps = 0
        self.gap_reasons: dict[str, int] = {}
        self.write_errors = 0
        self.pending = 0
        self.pool = None

    def offer(self, capture: Any) -> bool:
        self.captures.append(capture)
        self.recorded += 1
        return True


def _write_route(root: Path, route_id: str, upstream: str) -> None:
    route_dir = root / ROUTES_DIR
    route_dir.mkdir(parents=True, exist_ok=True)
    RouteFile(
        id=route_id,
        upstream=upstream,
        agent_id="worker-test",
        kind="record",
        record=True,
        created_at="2027-01-01T00:00:00+00:00",
        record_id=17,
    ).write(route_dir / f"{route_id}.json")


def test_llmrec_proxy_defaults_write_timeout_and_cli_configures_read_idle(tmp_path: Path, monkeypatch) -> None:
    sink = _MemorySink()
    proxy = Proxy(tmp_path, sink=sink)
    assert proxy.write_idle_s == DEFAULT_WRITE_IDLE_S
    configured = Proxy(tmp_path, sink=sink, read_idle_s=12.5, write_idle_s=7.5)
    assert configured.read_idle_s == 12.5
    assert configured.write_idle_s == 7.5

    captured_kwargs: dict[str, Any] = {}

    class _RecordingProxy:
        stats = {"requests": 0}

        def __init__(self, *args, **kwargs) -> None:
            captured_kwargs.update(kwargs)

        async def start(self) -> int:
            return 12345

        async def close(self, grace_s: float = 30) -> None:
            return None

    class _NoopSink:
        def __init__(self, _pool) -> None:
            self.pool = None
            self.pool_ready = asyncio.Event()
            self.write_errors = 0

        async def run(self, recover: bool = True) -> None:
            await asyncio.Event().wait()

        async def close(self, timeout: float = 10) -> None:
            return None

    monkeypatch.setattr(llmrec_main.proxy, "Proxy", _RecordingProxy)
    monkeypatch.setattr(llmrec_main.writer, "DbSink", _NoopSink)
    monkeypatch.setattr(llmrec_main, "init_pool", AsyncMock(side_effect=OSError("no db")))

    async def run() -> None:
        loop = asyncio.get_running_loop()
        sig_handlers: dict[int, Any] = {}
        monkeypatch.setattr(loop, "add_signal_handler", lambda sig, cb: sig_handlers.setdefault(sig, cb))

        class _Args:
            runtime_root = tmp_path
            port = 0
            check_interval = 60.0

        (tmp_path / STATE_FILE).parent.mkdir(parents=True, exist_ok=True)
        serve_task = asyncio.create_task(llmrec_main._serve(_Args(), ""))
        for _ in range(100):
            if sig_handlers or serve_task.done():
                break
            await asyncio.sleep(0.01)
        assert sig_handlers
        next(iter(sig_handlers.values()))()
        await serve_task

    asyncio.run(run())
    assert captured_kwargs["read_idle_s"] == DEFAULT_READ_IDLE_S
    assert captured_kwargs["write_idle_s"] == DEFAULT_WRITE_IDLE_S


def test_llmrec_passthrough_upstream_idle_read_timeout_and_progressing_stream(tmp_path: Path) -> None:
    async def run() -> None:
        async def handle_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                first_line = head.split(b"\r\n", 1)[0].decode("ascii")
                path = first_line.split(" ")[1]
                if "case=stall" in path:
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nTransfer-Encoding: chunked\r\n\r\n"
                        b"5\r\nhello\r\n"
                    )
                    await writer.drain()
                    await asyncio.sleep(2.0)
                elif "case=steady" in path:
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nTransfer-Encoding: chunked\r\n\r\n"
                    )
                    await writer.drain()
                    # Total duration ~0.24s (> read_idle_s=0.15s), but each gap is 0.06s (< 0.15s).
                    for idx in range(4):
                        await asyncio.sleep(0.06)
                        chunk = f"p{idx}".encode()
                        writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                        await writer.drain()
                    writer.write(b"0\r\n\r\n")
                    await writer.drain()
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.close()

        upstream = await asyncio.start_server(handle_upstream, "127.0.0.1", 0)
        up_port = upstream.sockets[0].getsockname()[1]
        sink = _MemorySink()
        route_id = "r_timeout_test_0123456"
        _write_route(tmp_path, route_id, f"http://127.0.0.1:{up_port}")
        proxy = Proxy(tmp_path, sink=sink, read_idle_s=0.15, write_idle_s=1.0)
        port = await proxy.start()
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
                # 1. Steady stream longer than read_idle_s succeeds.
                resp = await client.post(
                    f"http://127.0.0.1:{port}/r/{route_id}/v1/messages?case=steady",
                    json={"model": "m", "messages": []},
                )
                assert resp.status_code == 200
                assert resp.text == "p0p1p2p3"

                # 2. Stalled upstream triggers ReadTimeout and aborts cleanly.
                with pytest.raises(httpx.HTTPError):
                    await client.post(
                        f"http://127.0.0.1:{port}/r/{route_id}/v1/messages?case=stall",
                        json={"model": "m", "messages": []},
                    )

            for _ in range(50):
                if len(sink.captures) >= 2:
                    break
                await asyncio.sleep(0.02)
            outcomes = [(c.path, c.outcome, c.error) for c in sink.captures]
            assert any("case=steady" in p and o == "completed" and e is None for p, o, e in outcomes)
            assert any("case=stall" in p and o == "upstream_error" and e == "ReadTimeout" for p, o, e in outcomes)
        finally:
            await proxy.close(grace_s=0.2)
            upstream.close()
            await upstream.wait_closed()

    asyncio.run(run())


def test_llmrec_downstream_write_timeout_aborts_and_releases_upstream(tmp_path: Path) -> None:
    async def run() -> None:
        sink = _MemorySink()
        proxy = Proxy(tmp_path, sink=sink, read_idle_s=1.0, write_idle_s=0.03)

        class _BlockedWriter:
            async def drain(self) -> None:
                await asyncio.Event().wait()

        with pytest.raises(_ClientWriteTimeout):
            await proxy._drain_client(_BlockedWriter())

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. Recording proxy graceful drain vs orphan watchdog alignment
# ---------------------------------------------------------------------------


def test_llmrec_shutdown_timeouts_distinguish_graceful_and_orphan() -> None:
    graceful = llmrec_main.shutdown_timeouts("signal")
    min_graceful = (
        graceful.server_grace_s
        + PROXY_SHUTDOWN_CLEANUP_SECONDS
        + graceful.sink_close_s
        + graceful.pool_close_s
    )
    assert graceful.backstop_s > min_graceful
    assert ProxyControl.DEFAULT_STOP_GRACE_S >= graceful.backstop_s

    orphan = llmrec_main.shutdown_timeouts("owner_disappeared")
    assert orphan.backstop_s == 5.0
    assert orphan.server_grace_s + orphan.sink_close_s + orphan.pool_close_s <= orphan.backstop_s


def test_llmrec_serve_graceful_shutdown_does_not_trip_5s_watchdog(tmp_path: Path, monkeypatch) -> None:
    scheduled_delays: list[float] = []
    cancelled_handles: list[bool] = []
    forced_exits: list[int] = []
    sink_closed = False

    class _FakeServer:
        stats = {"requests": 0}

        def __init__(self, *_a, **_kw) -> None:
            pass

        async def start(self) -> int:
            return 12345

        async def close(self, grace_s: float = 30) -> None:
            assert grace_s == llmrec_main.NORMAL_SERVER_GRACE_S
            await asyncio.sleep(0.02)

    class _FakeSink:
        def __init__(self, _pool) -> None:
            self.pool = None
            self.pool_ready = asyncio.Event()
            self.write_errors = 0

        async def run(self, recover: bool = True) -> None:
            await asyncio.Event().wait()

        async def close(self, timeout: float = 10) -> None:
            nonlocal sink_closed
            assert timeout == llmrec_main.NORMAL_SINK_CLOSE_S
            sink_closed = True

    monkeypatch.setattr(llmrec_main.proxy, "Proxy", _FakeServer)
    monkeypatch.setattr(llmrec_main.writer, "DbSink", _FakeSink)
    monkeypatch.setattr(llmrec_main, "init_pool", AsyncMock(side_effect=OSError("no db")))
    monkeypatch.setattr(llmrec_main.os, "_exit", lambda code: forced_exits.append(code))

    async def run() -> None:
        loop = asyncio.get_running_loop()
        orig_call_later = loop.call_later
        orig_add_sig = loop.add_signal_handler
        sig_handlers: dict[int, Any] = {}

        def fake_add_sig(sig, cb):
            sig_handlers[sig] = cb

        def tracking_call_later(delay, cb, *args):
            scheduled_delays.append(delay)
            handle = orig_call_later(delay, cb, *args)

            class _Wrap:
                def cancel(self) -> None:
                    cancelled_handles.append(True)
                    handle.cancel()

            return _Wrap()

        monkeypatch.setattr(loop, "add_signal_handler", fake_add_sig)
        monkeypatch.setattr(loop, "call_later", tracking_call_later)

        class _Args:
            runtime_root = tmp_path
            port = 0
            check_interval = 60.0
            read_idle_s = DEFAULT_READ_IDLE_S
            write_idle_s = DEFAULT_WRITE_IDLE_S

        (tmp_path / STATE_FILE).parent.mkdir(parents=True, exist_ok=True)
        serve_task = asyncio.create_task(llmrec_main._serve(_Args(), ""))
        for _ in range(100):
            if sig_handlers or serve_task.done():
                break
            await asyncio.sleep(0.01)
        assert not serve_task.done(), serve_task.exception()
        assert sig_handlers
        next(iter(sig_handlers.values()))()
        await serve_task

        assert sink_closed is True
        assert forced_exits == []
        assert any(d > 5.0 for d in scheduled_delays)
        assert cancelled_handles

    asyncio.run(run())


async def _noop_async(_val: Any) -> None:
    return None
