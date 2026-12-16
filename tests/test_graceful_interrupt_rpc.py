"""Tests for graceful turn/interrupt (Codex) and abort (RunnerSession) RPC with 1.5s asyncio.timeout."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents.runtimes import ApiProtocol, StopMethod
from looper.agents.runtimes.api.adapter import KEY_ENV
from looper.agents.runtimes.api.loop import ToolSpec
from looper.agents.runtimes.codex import (
    GRACEFUL_INTERRUPT_TIMEOUT_SEC,
    ResidentCodex,
    send_turn_interrupt,
)
from looper.agents.runtimes.codex_steer import CodexChannel
from looper.agents.runtimes.runner import protocol as p
from looper.agents.runtimes.runner.bridge import ConnectionLost
from looper.agents.runtimes.runner.session import (
    GRACEFUL_ABORT_TIMEOUT,
    Descriptor,
    RunnerSession,
)
from runner_pipe_support import connection, send


class _FakeWriter:
    def __init__(self, *, closing: bool = False, stall_drain: bool = False, fail_write: bool = False) -> None:
        self._closing = closing
        self._stall_drain = stall_drain
        self._fail_write = fail_write
        self.chunks: list[bytes] = []
        self.drain_gate = asyncio.Event()

    def is_closing(self) -> bool:
        return self._closing

    def write(self, data: bytes) -> None:
        if self._fail_write:
            raise BrokenPipeError("pipe closed")
        self.chunks.append(data)

    async def drain(self) -> None:
        if self._stall_drain:
            await self.drain_gate.wait()

    def close(self) -> None:
        self._closing = True

    def messages(self) -> list[dict[str, Any]]:
        raw = b"".join(self.chunks).decode("utf-8")
        return [json.loads(line) for line in raw.splitlines() if line.strip()]


# --- Codex graceful turn/interrupt ---


def test_codex_graceful_interrupt_timeout_constant_is_1_5s() -> None:
    assert GRACEFUL_INTERRUPT_TIMEOUT_SEC == 1.5
    assert GRACEFUL_ABORT_TIMEOUT == 1.5


def test_codex_send_turn_interrupt_success_and_timeout_and_closed() -> None:
    async def main() -> None:
        # 1) Success with response acknowledgement.
        writer = _FakeWriter()
        loop = asyncio.get_running_loop()
        ack: asyncio.Future[dict[str, Any]] = loop.create_future()
        ack.set_result({"id": "interrupt-1", "result": {}})
        ok = await send_turn_interrupt(
            writer,  # type: ignore[arg-type]
            thread_id="thread-1",
            turn_id="turn-1",
            wait_response=ack,
            timeout=1.5,
        )
        assert ok is True
        msgs = writer.messages()
        assert len(msgs) == 1
        assert msgs[0]["method"] == "turn/interrupt"
        assert msgs[0]["params"] == {"threadId": "thread-1", "turnId": "turn-1"}

        # 2) Timeout fallback when response stalls (uses asyncio.timeout, never raises).
        writer_timeout = _FakeWriter()
        never_ack: asyncio.Future[dict[str, Any]] = loop.create_future()
        ok_timeout = await send_turn_interrupt(
            writer_timeout,  # type: ignore[arg-type]
            thread_id="thread-1",
            turn_id="turn-1",
            wait_response=never_ack,
            timeout=0.05,
        )
        assert ok_timeout is False
        assert writer_timeout.messages()[0]["method"] == "turn/interrupt"

        # 3) Closed transport or broken pipe returns False cleanly.
        closed = _FakeWriter(closing=True)
        assert await send_turn_interrupt(closed, thread_id="t", turn_id="u") is False  # type: ignore[arg-type]
        broken = _FakeWriter(fail_write=True)
        assert await send_turn_interrupt(broken, thread_id="t", turn_id="u") is False  # type: ignore[arg-type]

    asyncio.run(main())


def test_codex_channel_interrupt_success_and_timeout_fallback() -> None:
    async def main() -> None:
        # 1) Success path: app-server acknowledges turn/interrupt.
        stdin = _FakeWriter()
        stdout = asyncio.StreamReader()
        proc = SimpleNamespace(stdin=stdin, stdout=stdout)
        channel = CodexChannel(proc, model="test-model", effort="", cwd="/tmp", keep_session=False)  # type: ignore[arg-type]
        channel._thread_id = "thread-42"
        channel._turn_id = "turn-7"

        async def _reply_ack() -> None:
            while not stdin.chunks:
                await asyncio.sleep(0.005)
            req = stdin.messages()[0]
            assert req["method"] == "turn/interrupt"
            assert req["params"] == {"threadId": "thread-42", "turnId": "turn-7"}
            fut = channel._pending[req["id"]]
            fut.set_result({"id": req["id"], "result": {}})

        replier = asyncio.create_task(_reply_ack())
        ok = await channel.interrupt(timeout=1.5)
        await replier
        assert ok is True
        assert channel._pending == {}

        # 2) Timeout fallback: app-server never replies -> returns False cleanly, clears pending.
        stdin2 = _FakeWriter()
        proc2 = SimpleNamespace(stdin=stdin2, stdout=asyncio.StreamReader())
        channel2 = CodexChannel(proc2, model="test-model", effort="", cwd="/tmp", keep_session=False)  # type: ignore[arg-type]
        channel2._thread_id = "thread-99"
        channel2._turn_id = "turn-9"
        ok2 = await channel2.interrupt(timeout=0.05)
        assert ok2 is False
        assert stdin2.messages()[0]["method"] == "turn/interrupt"
        assert channel2._pending == {}

    asyncio.run(main())


def test_resident_codex_stop_sends_graceful_interrupt_before_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    async def main() -> None:
        order: list[str] = []
        writer = _FakeWriter()
        fake_proc = SimpleNamespace(stdin=writer, pid=12345, returncode=None)

        async def fake_end(proc: Any, *, label: str = "") -> None:
            order.append("kill")

        monkeypatch.setattr("looper.agents.runtimes.per_turn.proc_tree.end", fake_end)

        session = ResidentCodex(label="manager")
        session._process = fake_proc  # type: ignore[assignment]
        session._active_thread_id = "thread-1"
        session._active_turn_id = "turn-1"

        orig_write = writer.write

        def tracked_write(data: bytes) -> None:
            order.append("turn/interrupt")
            orig_write(data)

        writer.write = tracked_write  # type: ignore[method-assign]

        await session.stop(kill=True)
        assert order == ["turn/interrupt", "kill"]
        assert writer.messages()[0]["method"] == "turn/interrupt"

    asyncio.run(main())


# --- RunnerSession graceful abort RPC ---


class _Tools:
    async def specs(self) -> list[ToolSpec]:
        return [ToolSpec("looper_tasks", "Tasks", {"type": "object"})]


async def _limits() -> dict[str, Any]:
    return {"run_cap": 1, "task_cap": None, "task_spent": 0}


async def _open_runner_session(
    tmp_path: Path,
    bridge: Any,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    invalidated: list[tuple[Any, Exception]],
) -> RunnerSession:
    prompt = tmp_path / "prompt.md"
    prompt.write_text("prompt")

    async def release() -> None:
        lease.valid = False
        if not bridge._error and lease.session_id in bridge.sessions:
            await bridge.close_session(lease.session_id)

    lease = SimpleNamespace(
        bridge=bridge,
        runner_id="fake-1",
        valid=True,
        session_id="s",
        release=release,
        wake_tree=Mock(),
    )

    async def open_session(params: dict[str, Any]) -> str:
        return await bridge.open_session(
            {**params, "session_key": "private", "home": str(tmp_path), "state_dir": str(tmp_path)}
        )

    lease.open_session = open_session

    async def acquire(kind: str, *, owner: Any = None, state_dir: Any = None) -> Any:
        return lease

    async def invalidate(bad_lease: Any, error: Exception) -> None:
        invalidated.append((bad_lease, error))
        bridge._fail(ConnectionLost(str(error)))

    supervisor = SimpleNamespace(acquire=acquire, invalidate=invalidate)
    session = RunnerSession("manager", supervisor, "fake")  # type: ignore[arg-type]
    descriptor = Descriptor(
        "fake",
        "manager",
        "account",
        ApiProtocol.OPENAI_RESPONSES,
        "https://example.invalid",
        "model",
        None,
        200000,
        str(prompt),
        read_only=True,
    )
    starting = asyncio.create_task(
        session.start(descriptor.to_argv(), cwd=str(tmp_path), signature=1, env={KEY_ENV: "key-sentinel"})
    )
    req = await p.read_frame(reader)
    await send(writer, p.Response(req.id, result={"session_id": "s"}))
    await starting
    return session


def test_runner_session_graceful_abort_rpc_success(tmp_path: Path) -> None:
    async def main() -> None:
        invalidated: list[tuple[Any, Exception]] = []
        async with connection() as (bridge, reader, writer, _):
            session = await _open_runner_session(tmp_path, bridge, reader, writer, invalidated=invalidated)
            session.set_turn_tools(_Tools())
            session.set_turn_budget(provider_id="account", model="model", price=lambda m, u: 0.01, limits=_limits)
            events: list[dict[str, Any]] = []
            task = asyncio.create_task(session.run_turn("hello", events.append))
            prompt_req = await p.read_frame(reader)
            turn = {k: prompt_req.params[k] for k in ("session_id", "trace_id")}
            await send(writer, p.Response(prompt_req.id, result={**turn, "accepted": True}))

            stopping = asyncio.create_task(session.interrupt())
            cancel_req = await p.read_frame(reader)
            assert cancel_req.method == "session/cancel"
            await send(writer, p.Response(cancel_req.id, result=turn))
            await send(
                writer,
                p.Notification(
                    "session/update",
                    {**turn, "kind": "settled", "outcome": "cancelled", "final_text": "", "requests": 0, "usage_complete": True},
                ),
            )
            assert await stopping == StopMethod.CANCEL
            result = await task
            assert result.stopped == StopMethod.CANCEL
            assert invalidated == []

            close_task = asyncio.create_task(session.stop())
            close_req = await p.read_frame(reader)
            assert close_req.method == "session/close"
            await send(writer, p.Response(close_req.id, result={}))
            await close_task

    asyncio.run(main())


def test_runner_session_graceful_abort_uses_abort_method_when_present_and_falls_back_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def main() -> None:
        # 1) When bridge exposes an explicit abort() RPC and it times out, cleanly falls back to invalidate without raising.
        invalidated: list[tuple[Any, Exception]] = []
        monkeypatch.setattr("looper.agents.runtimes.runner.session.GRACEFUL_ABORT_TIMEOUT", 0.05)

        async with connection() as (bridge, reader, writer, _):
            session = await _open_runner_session(tmp_path, bridge, reader, writer, invalidated=invalidated)
            abort_calls: list[tuple[str, str]] = []
            stall = asyncio.Event()

            async def hanging_abort(sid: str, trace_id: str) -> None:
                abort_calls.append((sid, trace_id))
                await stall.wait()

            bridge.abort = hanging_abort
            session.set_turn_tools(_Tools())
            session.set_turn_budget(provider_id="account", model="model", price=lambda m, u: 0.01, limits=_limits)
            task = asyncio.create_task(session.run_turn("hello", [].append))
            prompt_req = await p.read_frame(reader)
            turn = {k: prompt_req.params[k] for k in ("session_id", "trace_id")}
            await send(writer, p.Response(prompt_req.id, result={**turn, "accepted": True}))

            method = await session.interrupt()
            result = await task
            assert method == StopMethod.CANCEL
            assert result.stopped == StopMethod.CANCEL
            assert abort_calls == [(turn["session_id"], turn["trace_id"])]
            assert len(invalidated) == 1

            # Closed/errored transport: _graceful_abort returns False cleanly without raising.
            assert await session._graceful_abort(session._lease, SimpleNamespace(session_id="s", trace_id="t")) is False
            await session.stop()

    asyncio.run(main())


def test_no_asyncio_wait_for_in_new_graceful_interrupt_or_single_card_code() -> None:
    import ast

    root = Path(__file__).resolve().parents[1]
    for rel in (
        "looper/agents/channels/lark_single_card.py",
        "looper/agents/runtimes/codex.py",
        "looper/agents/runtimes/codex_steer.py",
        "looper/agents/runtimes/runner/session.py",
    ):
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Attribute) and func.attr == "wait_for":
                    pytest.fail(f"asyncio.wait_for call found in {rel}:{node.lineno}")
                if isinstance(func, ast.Name) and func.id == "wait_for":
                    pytest.fail(f"wait_for call found in {rel}:{node.lineno}")
