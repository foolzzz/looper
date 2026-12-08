"""A Manager's first turn gives runner initialization its own startup budget."""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from unittest.mock import AsyncMock

import pytest

from looper.agents.agent_settings import AgentSettings
from looper.agents.claude_cli import ResidentTurn
from looper.agents.profile_registry import RuntimeSpec
from looper.agents.runtimes import ADAPTERS, ApiProtocol
from looper.agents.runtimes.dsh_runner import DshRunnerRuntime
from looper.agents.runtimes.pi_runner import PiRunnerRuntime
from looper.agents.tiers import manager as m
from looper.agents.tiers import turn_token
from tests.pi_runtime_support import provider
from tests.runtime_model_helpers import resolved_profile
from tests.test_manager_new_session import _web
from tests.test_manager_stop import _manager, _replies, _Session
from tests.test_runner_supervisor import runners as runners  # shared subprocess fixture
from tests.time_scale_support import time_scale


class _GateTimeout:
    """Stand-in for ``asyncio.timeout`` that expires when an event is set.

    The production start budget still receives its delay. The test sets the
    event only after initialize is held, so the timeout branch does not race
    process spawn and does not sit on the wall clock for the whole budget.
    """

    def __init__(self, event: asyncio.Event):
        self._event = event
        self._task: asyncio.Task | None = None
        self._waiting: asyncio.Task | None = None
        self._expired = False

    async def __aenter__(self):
        self._task = asyncio.current_task()
        self._waiting = asyncio.create_task(self._arm())
        return self

    async def _arm(self) -> None:
        await self._event.wait()
        task = self._task
        if task is not None and not task.done():
            self._expired = True
            task.cancel()

    async def __aexit__(self, exc_type, exc, tb):
        waiting = self._waiting
        if waiting is not None:
            waiting.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiting
        # Same conversion as asyncio.timeout: one scheduled cancel becomes TimeoutError,
        # and the task must leave the cancelled state so the turn can record it.
        if (self._expired and exc_type is asyncio.CancelledError and self._task is not None
                and self._task.uncancel() <= 1):
            raise TimeoutError from exc
        return False


class _BudgetClock:
    """Route only the runner start budget's timeout through ``_GateTimeout``."""

    def __init__(self, runner_budget: float, event: asyncio.Event, armed: list[float]):
        self._runner_budget = runner_budget
        self._event = event
        self._armed = armed

    def timeout(self, delay: float):
        if delay == self._runner_budget and not self._armed:
            self._armed.append(delay)
            return _GateTimeout(self._event)
        return asyncio.timeout(delay)

    def __getattr__(self, name: str):
        return getattr(asyncio, name)


@pytest.mark.parametrize("kind", ["pi", "dsh"])
@pytest.mark.parametrize("times_out", [False, True], ids=["cold-start", "timeout"])
def test_runner_first_turn_start_budget(agent_db, runners, tmp_path, monkeypatch, caplog, kind, times_out):
    scale = time_scale()
    # The value under test. A slower machine must not stretch it: the cold start has to
    # outlast this budget itself, or the case no longer separates the two constants.
    runtime_budget = 0.5
    # Delivering the runtime timeout takes a loop turn. That slack is machine speed;
    # the budget it has to clear is not.
    hold_after_held = runtime_budget + 0.5 * scale
    # Spawn finishes before the held marker and is the part that varies by machine.
    runner_budget = hold_after_held + 12 * scale
    control_timeout = runner_budget + scale
    assert control_timeout > runner_budget > hold_after_held > runtime_budget
    monkeypatch.setattr(m, "RUNTIME_START_SECONDS", runtime_budget, raising=False)
    monkeypatch.setattr(m, "RUNNER_START_SECONDS", runner_budget, raising=False)
    # The timeout case expires from this event, after initialize is held. The cold-start
    # case keeps the real clock so a hold past the runtime budget is a real timeout.
    expire = asyncio.Event()
    armed: list[float] = []
    if times_out:
        monkeypatch.setattr(turn_token, "asyncio", _BudgetClock(runner_budget, expire, armed))

    async def exercise():
        async with runners(kinds=(kind,), initialize_gate=True,
                           control_timeouts=(control_timeout,)) as (owner, processes):
            runtime = (PiRunnerRuntime(owner, pi=None) if kind == "pi"
                       else DshRunnerRuntime(owner, dsh=None))
            monkeypatch.setitem(ADAPTERS, kind, runtime)
            monkeypatch.setattr(runtime, "_check_executable", lambda executable: None)
            account = provider(protocols=frozenset({ApiProtocol.OPENAI_RESPONSES if kind == "pi"
                                                   else ApiProtocol.ANTHROPIC_MESSAGES}))
            profile = resolved_profile("test-profile", "test", RuntimeSpec("test-runtime", kind, kind),
                                       account, "test-model" if kind == "pi" else "deepseek-flash", None)
            session = runtime.resident_session("manager")
            manager, bus, queue = _manager(tmp_path, session)
            manager._claude_runtime = runtime
            monkeypatch.setattr(manager, "_load_agent_settings", AsyncMock(return_value=AgentSettings(profile=profile)))

            async def answer(*args, **kwargs):
                return ResidentTurn({"type": "result", "subtype": "success", "is_error": False,
                                     "result": "ready", "session_id": session._lease.session_id})

            # Only model inference is replaced; spawn, initialize and session/new use the real bridge.
            monkeypatch.setattr(session, "run_turn", answer)
            handling = asyncio.create_task(manager._handle(_web("hello")))

            async def wait_until(found):
                # A turn that already finished must not spin until this deadline: the timeout
                # branch's predicate stays false on purpose, and this is what ends that wait.
                async with asyncio.timeout(15 * scale):
                    while not found():
                        if handling.done():
                            return
                        await asyncio.sleep(0.01)

            try:
                # The marker exists only after the process spawned and its initialize RPC arrived.
                await wait_until(lambda: list(tmp_path.glob("runners/*/initialize-held")))
                if handling.done():
                    await handling
                    pytest.fail(f"turn finished before initialize was held: {_replies(queue)!r}")
                assert len(processes) == 1
                held = next(tmp_path.glob("runners/*/initialize-held"))
                if times_out:
                    # Shut gate: the budget expires because this event is set, not because the
                    # clock caught the spawn. The wait below ends when the turn task does.
                    expire.set()
                    await wait_until(lambda: (held.parent / "initialize-go").exists())
                    assert handling.done()
                    assert armed == [runner_budget]
                else:
                    # Held is already observed, so this wait cannot race process spawn.
                    # Staying closed for the whole runtime budget fails a start that used
                    # RUNTIME_START_SECONDS; RUNNER_START_SECONDS still covers the same hold.
                    held_at = time.monotonic()
                    await wait_until(lambda: time.monotonic() >= held_at + hold_after_held)
                    assert time.monotonic() - held_at >= runtime_budget
                    if not handling.done():
                        (held.parent / "initialize-go").write_text("1")
                await handling
                (reply,) = _replies(queue)
                if times_out:
                    cause = f"{runtime.label} did not start within {runner_budget:g} s"
                    opt_out = f'[runtimes] {kind} = "cli" in the ops file; restart Looper'
                    assert cause in reply["error"] and opt_out in reply["error"]
                    assert f"{kind} runner" in reply["error"].lower()
                    assert cause in caplog.text and opt_out in caplog.text
                    (finished,) = agent_db.finish_record.await_args_list
                    assert finished.kwargs["error"] == reply["error"]
                else:
                    assert reply["text"] == "ready" and "error" not in reply
                    requests = [json.loads(line) for line in
                                (session._lease._generation.directory / "requests.jsonl").read_text().splitlines()]
                    assert [request["method"] for request in requests] == ["initialize", "session/new"]
            finally:
                # Release every blocked runner so teardown never waits on a live gate.
                for held in tmp_path.glob("runners/*/initialize-held"):
                    go = held.parent / "initialize-go"
                    if not go.exists():
                        go.write_text("1")
                if not handling.done():
                    handling.cancel()
                    await asyncio.gather(handling, return_exceptions=True)
                await manager.stop()
                await bus.shutdown()

    async def bounded():
        async with asyncio.timeout(45 * scale):
            await exercise()

    asyncio.run(bounded())


def test_cli_first_turn_keeps_its_start_budget(agent_db, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(m, "RUNTIME_START_SECONDS", 1, raising=False)
    monkeypatch.setattr(m, "RUNNER_START_SECONDS", 5, raising=False)

    async def exercise():
        session = _Session(hold=False, on_start=lambda: asyncio.sleep(2))
        manager, bus, queue = _manager(tmp_path, session)
        try:
            await manager._handle(_web("hello"))
            (reply,) = _replies(queue)
            assert "Claude Code did not start within 1 s" in reply["error"]
            assert "Claude Code did not start within 1 s" in caplog.text
            assert "[runtimes]" not in reply["error"]
            assert not session.started and not session.turns
        finally:
            await manager.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(exercise(), 10 * time_scale()))


def test_runtime_hosted_session_uses_runner_budget(agent_db, tmp_path, monkeypatch):
    monkeypatch.setattr(m, "RUNTIME_START_SECONDS", 1)
    monkeypatch.setattr(m, "RUNNER_START_SECONDS", 5)
    monkeypatch.setattr(m.CLAUDE_CODE, "hosts_runs", True)

    async def exercise():
        # An adapter may host runs without returning the concrete RunnerSession class.
        session = _Session(hold=False, on_start=lambda: asyncio.sleep(2))
        manager, bus, queue = _manager(tmp_path, session)
        try:
            await manager._handle(_web("hello"))
            (reply,) = _replies(queue)
            assert "error" not in reply and session.turns
        finally:
            await manager.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(exercise(), 10 * time_scale()))


@pytest.mark.parametrize("exception", [OSError(), RuntimeError()])
def test_empty_start_exception_has_a_cause(agent_db, tmp_path, caplog, exception):
    async def exercise():
        async def fail():
            raise exception

        session = _Session(hold=False, on_start=fail)
        manager, bus, queue = _manager(tmp_path, session)
        try:
            await manager._handle(_web("hello"))
            (reply,) = _replies(queue)
            assert type(exception).__name__ in reply["error"]
            assert type(exception).__name__ in caplog.text
        finally:
            await manager.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(exercise(), 10 * time_scale()))
