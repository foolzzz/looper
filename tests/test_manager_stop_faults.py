"""A stop at each await of the Manager's turn preparation and start (``ManagerAgent._prepare_turn`` and
``_start_turn``): every await there is a ``token.step`` or ``token.keep``, so the turn ends stopped at once."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import dataclasses
import inspect
import json
import os
import signal
import tempfile
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from fake_claude import fake_claude
from looper.agents import proc_tree
from looper.agents.claude_cli import ResidentClaude, ResidentTurn, user_stop_result
from looper.agents.ops import Call, Risk, Tool
from looper.agents.ops.service import ManagerOps, Platform
from looper.agents.runtimes import StopMethod
from looper.agents.runtimes import cancel as cancel_module
from looper.agents.runtimes.cancel import TurnCancelled
from looper.agents.tiers import manager as manager_module
from looper.agents.tiers.manager import PREPARATION_STEPS, ManagerAgent, StopResult
from looper.agents.tiers.turn_token import TurnPhase
from tests.db_support import until
from tests.stop_faults import hold_at
from tests.stop_matrix_support import _alive
from tests.test_manager_new_session import _web
from tests.test_manager_stop import _manager, _replies, _Session, _stop_on, _with_ops  # noqa: F401


def _functions() -> list[ast.AsyncFunctionDef]:
    tree = ast.parse(textwrap.dedent(inspect.getsource(manager_module)))
    (cls,) = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == ManagerAgent.__name__]
    return [n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name in ("_prepare_turn", "_start_turn")]


def test_preparation_awaits_only_through_steps() -> None:
    functions = _functions()
    assert len(functions) == 2
    names: set[str] = set()
    for function in functions:
        for node in ast.walk(function):
            assert not isinstance(node, (ast.AsyncWith, ast.AsyncFor)), f"{function.name}:{node.lineno}"
            if not isinstance(node, ast.Await):
                continue
            call = node.value
            assert isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) \
                and call.func.attr in ("step", "keep") and isinstance(call.func.value, ast.Name) \
                and call.func.value.id == "token", f"{function.name}:{node.lineno} awaits outside token.step/keep"
            first = call.args[0]
            assert isinstance(first, ast.Constant) and isinstance(first.value, str)
            names.add(first.value)
    assert names == set(PREPARATION_STEPS)


class _Stale(_Session):
    def stale(self, signature: Any) -> bool:
        return self.started


def _setup(name: str, manager: ManagerAgent, session: _Session, agent_db: Any,
           monkeypatch: pytest.MonkeyPatch) -> _Session:
    """The state in which a turn reaches the step ``name``."""
    match name:
        case "resident_admission":  # only with session routing on
            from looper.agents import session_routing

            monkeypatch.setattr(session_routing, "_routing_enabled", True)
        case "tool_listing" | "outbound_review":  # a Manager without ops reads neither
            _with_ops(manager)
        case "shell_sandbox":  # only with the default Manager's shell sandbox on
            from looper.agents import chat_settings

            monkeypatch.setattr(chat_settings, "_shell_sandbox_enabled", True)
        case "switch_session":
            manager._session_loaded = True
            manager._sessions["main"].session_id, manager._sessions["main"].session_runtime = "old-session", "omp"
        case "claude_stop":
            session.started = True
            session.stale = lambda signature: True  # type: ignore[method-assign]
        case "recorder_finish":
            async def refuse() -> None:
                raise OSError("no such binary")
            session.on_start = refuse
        case "recorder_annotate":
            async def other_command() -> None:
                session.command = ["claude", "--other"]
            session.on_start = other_command
        case "publish_binding":
            session.shares_bridge = False
    return session


# Steps the generic main-session rig cannot reach: group_activity belongs to a scoped group session and has its own
# stop test in test_group_activity_db.py; restricted_profile is reached only by a non-main session whose runtime
# lacks the platform-tools mode, covered by tests/test_restricted_session_refusal_db.py.
_SCOPED_ONLY_STEPS = ("group_activity", "restricted_profile")


@pytest.mark.parametrize("name", [name for name in PREPARATION_STEPS if name not in _SCOPED_ONLY_STEPS])
def test_a_stop_at_each_preparation_step(name: str, agent_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = _Session(hold=False)
            manager, bus, queue = _manager(Path(tmp), session)
            _setup(name, manager, session, agent_db, monkeypatch)
            hold = hold_at(monkeypatch, name)
            envelope = _web("/todo" if name == "attention_enabled" else "你好")  # only /todo reads that setting
            if name == "read_quote":  # only a message that quotes another reads it
                envelope.payload["quote_ref"] = {"channel_id": "channel-lark", "chat_id": "oc_dm",
                                                 "message_id": "om_in", "kind": "forward"}
            if name == "cross_manager_handoff":  # only a cross-manager routed message reads handoff context
                envelope.metadata["handoff_context"] = {
                    "turns": 2,
                    "previous_manager_id": "manager-prev",
                    "bot_manager_id": "manager",
                }
            handling = asyncio.create_task(manager._handle(envelope))
            await asyncio.wait_for(hold.reached.wait(), 5)
            token = manager.turn_for(envelope.message_id)
            assert token is not None
            assert await manager.stop_turn(envelope.message_id, via="web") is StopResult.STOPPING
            assert token.phase is TurnPhase.STOPPING
            hold.release()
            await asyncio.wait_for(handling, 2)
            assert session.turns == []
            (reply,) = _replies(queue)
            assert reply["outcome"] == "stopped" and "error" not in reply
            assert not token.live and manager.turn_for(envelope.message_id) is None
            for call in agent_db.finish_record.await_args_list:
                assert call.kwargs["status"] != "completed"
            session.stale = lambda signature: False  # type: ignore[method-assign]
            session.on_start = None
            session.started = False
            session.shares_bridge = True
            manager._sessions["main"].session_id = None
            monkeypatch.setattr("looper.agents.tiers.turn_token.FAULTS", None)
            monkeypatch.setattr("looper.agents.chat_settings._shell_sandbox_enabled", False)
            await asyncio.wait_for(manager._handle(_web("再来一个", 1)), 5)
            (answer,) = _replies(queue)
            assert answer["text"] == "好的" and answer["outcome"] == "answered"
            await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("component, operation, phase", [
    ("llmrec", "attach", TurnPhase.PREPARING),
    ("manager_budget", "prepare", TurnPhase.PREPARING),
    ("manager_budget", "annotate", TurnPhase.STARTING),
])
def test_a_stop_while_turn_metadata_attaches_ends_preparation(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch, component: str, operation: str, phase: TurnPhase,
) -> None:
    async def run() -> None:
        session = _Session(hold=False)
        manager, bus, queue = _manager(tmp_path, session)
        attaching, cancelled = asyncio.Event(), asyncio.Event()

        async def attach(*args: Any, **kwargs: Any) -> Any:
            attaching.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(getattr(manager_module, component), operation, attach)
        envelope = _web("你好")
        handling = asyncio.create_task(manager._handle(envelope))
        try:
            await asyncio.wait_for(attaching.wait(), 5)
            token = manager.turn_for(envelope.message_id)
            assert token is not None and token.phase is phase
            assert await manager.stop_turn(envelope.message_id, via="web") is StopResult.STOPPING
            await asyncio.wait_for(asyncio.shield(handling), 2)
            assert cancelled.is_set()
            assert not session.started and session.turns == []
            (reply,) = _replies(queue)
            assert reply["outcome"] == "stopped" and "error" not in reply
            assert not token.live and manager.turn_for(envelope.message_id) is None
        finally:
            if not handling.done():
                handling.cancel()
            await asyncio.gather(handling, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_a_stop_after_a_resident_result_while_persistence_is_blocked_ends_the_turn_and_signals_nothing(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "STOP_HANDLING_SEC", 0.3, raising=False)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.2)
    claude = fake_claude(tmp_path / "claude", """
import json, os, subprocess, sys, time
sys.stdin.readline()
print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-1'}), flush=True)
print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'ok'}), flush=True)
while not os.path.exists('spawn'):
    time.sleep(0.01)
child = subprocess.Popen(['/bin/sleep', '60'], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
# Renamed into place: the test reads the file as soon as it exists.
with open('child.pid.tmp', 'w') as pending:
    pending.write(str(child.pid))
os.replace('child.pid.tmp', 'child.pid')
sys.stdin.read()
""")

    async def run() -> None:
        session = ResidentClaude(label="manager")
        manager, bus, queue = _manager(tmp_path, session)  # type: ignore[arg-type]
        manager._config.claude_bin = claude
        persisting, release, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_run = session.run_turn

        async def run_turn(*args: Any, **kwargs: Any) -> Any:
            turn = await original_run(*args, **kwargs)
            returned.set()
            return turn

        async def blocked() -> None:
            if not persisting.is_set():
                persisting.set()
                await release.wait()

        monkeypatch.setattr(session, "run_turn", run_turn)
        monkeypatch.setattr(manager, "_save_session_state", blocked)
        signalled: list[int] = []
        real_signal = proc_tree._signal

        def signal_(process: Any, tree: Any, sig: int) -> None:
            signalled.append(sig)
            real_signal(process, tree, sig)

        monkeypatch.setattr(proc_tree, "_signal", signal_)
        (tmp_path / "spawn").touch()
        envelope = _web("你好")
        handling = asyncio.create_task(manager._handle(envelope))
        child = None
        try:
            await asyncio.wait_for(persisting.wait(), 8)
            await asyncio.wait_for(returned.wait(), 8)  # the real runtime dropped its cancellation callback
            await until(lambda: (tmp_path / "child.pid").exists(), timeout=2)
            child = int((tmp_path / "child.pid").read_text())
            assert _alive(child)
            assert session.started
            assert await manager.stop_turn(envelope.message_id, via="web") is StopResult.STOPPING
            await asyncio.wait_for(asyncio.shield(handling), 5)
            assert not release.is_set()  # the stop does not wait for the database
            (reply,) = _replies(queue)
            assert reply["outcome"] == "stopped" and "error" not in reply
            assert session.started and _alive(child)  # the turn is over; Claude and what it started are its own
            assert signalled == []
        finally:
            release.set()
            if not handling.done():
                handling.cancel()
            await asyncio.gather(handling, return_exceptions=True)
            await session.stop(kill=True)
            if child is not None and _alive(child):
                os.kill(child, signal.SIGKILL)
            await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("ending", ["answer", "stop", "error", "close_cancel"])
def test_a_bridge_write_during_event_drain_keeps_the_user_turn_until_finalization(
    ending: str, tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        session = _Session(hold=False)
        manager, bus, queue = _manager(tmp_path, session)
        turn_file = tmp_path / "turn.json"
        ran: list[Call] = []

        async def write(call: Call) -> dict[str, Any]:
            ran.append(call)
            return {"written": True}

        tool = Tool("t_write", "write", {"type": "object", "properties": {}}, Risk.WRITE, write)
        ops = ManagerOps(Platform(bus=bus, task_router=None, manager=manager), url="http://127.0.0.1:1",
                         tools=(tool,), turn_file=turn_file)
        ops._working_at = ops._clock()
        manager.ops = ops
        records = AsyncMock()
        monkeypatch.setattr("looper.agents.ops.service.db_actions.record", records)
        persisting, release, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()
        closing = asyncio.Event()
        original_run = session.run_turn
        original_close = manager_module.ClaudeRunRecorder.end_left_open

        async def close(self: Any, failure: BaseException | None = None) -> None:
            await original_close(self, failure)
            if ending == "close_cancel":
                closing.set()
                await asyncio.Event().wait()

        async def run_turn(text: str, on_event: Any, **kwargs: Any) -> Any:
            await on_event({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "write-1", "name": "mcp__looper__t_write", "input": {}},
            ]}})
            turn = await original_run(text, on_event, **kwargs)
            returned.set()
            if ending == "error":
                await persisting.wait()
                raise OSError("resident read failed")
            return turn

        async def persist(self: Any, payload: dict[str, Any]) -> None:
            persisting.set()
            await release.wait()

        monkeypatch.setattr(session, "run_turn", run_turn)
        monkeypatch.setattr(manager_module.ClaudeRunRecorder, "persist", persist)
        monkeypatch.setattr(manager_module.ClaudeRunRecorder, "end_left_open", close)
        envelope = _web("write this")
        handling = asyncio.create_task(manager._handle(envelope))
        try:
            await asyncio.wait_for(returned.wait(), 5)
            await asyncio.wait_for(persisting.wait(), 5)
            if ending != "error":
                binding = json.loads(turn_file.read_text())["turn"]  # exactly what the MCP bridge reads
                result = await ops.call("t_write", {}, binding=binding, call_id="write-1")
                assert result["status"] == "ok", result
                assert ran[0].turn.message_id == envelope.message_id
                assert records.call_args.kwargs["message_id"] == envelope.message_id
                if ending == "stop":
                    assert await manager.stop_turn(envelope.message_id, via="web") is StopResult.STOPPING
            release.set()
            if ending == "close_cancel":
                await asyncio.wait_for(closing.wait(), 5)
                assert json.loads(turn_file.read_text())["turn"] == binding
                handling.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await handling
            else:
                await asyncio.wait_for(handling, 5)
            assert json.loads(turn_file.read_text())["turn"] is None
            if ending != "close_cancel":
                (reply,) = _replies(queue)
                assert reply["outcome"] == {"answer": "answered", "stop": "stopped", "error": "failed"}[ending]
            assert session.started is (ending != "error")
        finally:
            release.set()
            handling.cancel()
            await asyncio.gather(handling, return_exceptions=True)
            await session.stop()
            await bus.shutdown()

    asyncio.run(run())


def test_a_stop_while_the_init_event_is_persisted_keeps_its_session(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The database holds the persistence of the turn's first event (init, naming the session) until the stop has
    # given up on the handling: the session it names is still saved, so the next process resumes it.
    monkeypatch.setattr(manager_module, "STOP_HANDLING_SEC", 0.3, raising=False)

    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = _Session()
            manager, bus, queue = _manager(Path(tmp), session)
            envelope = _web("你好")
            persisting, release = asyncio.Event(), asyncio.Event()
            saved: list[str | None] = []

            async def blocked(self: Any, payload: dict[str, Any]) -> None:
                if not persisting.is_set():
                    persisting.set()
                    await release.wait()

            async def save() -> None:
                saved.append(manager._sessions["main"].session_id)

            monkeypatch.setattr(manager_module.ClaudeRunRecorder, "persist", blocked)
            manager._save_session_state = save  # type: ignore[method-assign]
            handling = asyncio.create_task(manager._handle(envelope))
            try:
                await asyncio.wait_for(persisting.wait(), 5)
                await asyncio.wait_for(session.running.wait(), 5)
                assert await manager.stop_turn(envelope.message_id, via="web") is StopResult.STOPPING
                await asyncio.wait_for(asyncio.shield(handling), 5)
                assert not release.is_set()  # the handling was given up on
                (reply,) = _replies(queue)
                assert reply["outcome"] == "stopped"
                assert manager._sessions["main"].session_id == "sess-1"
                assert saved and saved[-1] == "sess-1"
            finally:
                release.set()
                await asyncio.gather(handling, return_exceptions=True)
                await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(("streamed", "release_persist"), [(False, True), (True, True), (True, False)])
@pytest.mark.parametrize("cancel_escapes", [False, True])
def test_a_stopped_reply_keeps_assistant_text_or_falls_back_to_streamed_text(
    streamed: bool, release_persist: bool, cancel_escapes: bool,
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "STOP_HANDLING_SEC", 0.3)

    async def run() -> None:
        session = _Session()
        manager, bus, queue = _manager(tmp_path, session)
        persisting, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
        prefix, suffix = "半截回复", "，完整答案"
        original_persist = manager_module.ClaudeRunRecorder.persist

        async def persist(self: Any, payload: dict[str, Any]) -> None:
            # Without deltas the entire assistant event queues behind init; with deltas it is its own write
            # that lags, after the streamed prefix has already reached the chat.
            if payload["type"] == ("assistant" if streamed else "system"):
                persisting.set()
                await release.wait()
            await original_persist(self, payload)

        async def run_turn(text: str, on_event: Any, *, cancel: Any, **kwargs: Any) -> ResidentTurn:
            cancel.on_request(stopped.set)
            await on_event({"type": "system", "subtype": "init", "session_id": "sess-1"})
            if streamed:
                await on_event({"type": "stream_event", "event": {
                    "delta": {"type": "text_delta", "text": prefix}}})
            await on_event({"type": "assistant", "message": {"content": [
                {"type": "text", "text": prefix}, {"type": "text", "text": suffix}]}})
            await stopped.wait()
            if cancel_escapes:
                raise TurnCancelled()
            return ResidentTurn(user_stop_result(), stopped=StopMethod.KILL, prompt_sent=True)

        monkeypatch.setattr(manager_module.ClaudeRunRecorder, "persist", persist)
        monkeypatch.setattr(session, "run_turn", run_turn)
        envelope = _web("你好")
        handling = asyncio.create_task(manager._handle(envelope))
        try:
            await asyncio.wait_for(persisting.wait(), 5)
            token = manager.turn_for(envelope.message_id)
            assert token is not None and token.partial == (prefix if streamed else "")
            assert await manager.stop_turn(envelope.message_id, via="web") is StopResult.STOPPING
            if release_persist:
                release.set()
            await asyncio.wait_for(asyncio.shield(handling), 5)
            expected = prefix + suffix if release_persist else prefix
            (reply,) = _replies(queue)
            assert reply["outcome"] == "stopped" and "error" not in reply
            assert reply["text"] == f"{expected}\n\n（已停止）"
            (finish,) = agent_db.finish_record.await_args_list
            assert finish.kwargs["output_text"] == expected
            assert finish.kwargs["status"] == "interrupted"
        finally:
            release.set()
            if not handling.done():
                handling.cancel()
            await asyncio.gather(handling, return_exceptions=True)
            await session.stop(kill=True)
            await bus.shutdown()

    asyncio.run(run())


def test_a_stop_during_the_user_message_persist_still_stores_it(agent_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = _Session(hold=False)
            manager, bus, queue = _manager(Path(tmp), session)
            stored: list[str] = []

            async def persist(env: Any, role: str, content: str, message_id: str) -> None:
                stored.append(content)

            manager._persist_chat = persist  # type: ignore[method-assign]
            hold = hold_at(monkeypatch, "persist_user_message")
            envelope = _web("别丢了我")
            handling = asyncio.create_task(manager._handle(envelope))
            await asyncio.wait_for(hold.reached.wait(), 5)
            await manager.stop_turn(envelope.message_id, via="web")
            hold.release()
            await asyncio.wait_for(handling, 2)
            assert stored == ["别丢了我"]
            (reply,) = _replies(queue)
            assert reply["outcome"] == "stopped"
            assert session.turns == []
            await bus.shutdown()

    asyncio.run(run())


def test_a_stop_while_the_events_are_handled_waits_for_the_handling_within_a_bound(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The database holds the handling of the turn's events (persisting the session) after the runtime answered: the
    # stop is taken (no 409), and the turn ends stopped once the handling has had its time.
    monkeypatch.setattr(manager_module, "STOP_HANDLING_SEC", 0.3, raising=False)

    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = _Session(hold=False)
            manager, bus, queue = _manager(Path(tmp), session)
            envelope = _web("你好")
            persisting, release = asyncio.Event(), asyncio.Event()

            async def blocked() -> None:
                if not persisting.is_set():  # the first write, while the events are handled
                    persisting.set()
                    await release.wait()

            manager._save_session_state = blocked  # type: ignore[method-assign]
            handling = asyncio.create_task(manager._handle(envelope))
            try:
                await asyncio.wait_for(persisting.wait(), 5)
                assert await manager.stop_turn(envelope.message_id, via="web") is StopResult.STOPPING
                await asyncio.wait_for(asyncio.shield(handling), 5)
                assert not release.is_set()
                (reply,) = _replies(queue)
                assert reply["outcome"] == "stopped"
            finally:
                release.set()
                await asyncio.gather(handling, return_exceptions=True)
                await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(("held", "held_writes"), [
    ((manager_module.db_agent_sessions, "save_session"), 2),  # the handling's, then the stopped turn's
    ((manager_module.db_llm_records, "add_metadata"), 1),  # the stopped turn's annotation
], ids=["session", "record"])
def test_a_stop_while_the_database_holds_every_write_still_replies_and_frees_the_lock(
    held: tuple[Any, str], held_writes: int, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A row lock held elsewhere and never released holds every write to its table, the handling's and the stopped
    # turn's own: the turn still ends stopped within a bound, replies, and leaves the Manager's lock free.
    monkeypatch.setattr(manager_module, "STOP_HANDLING_SEC", 0.3, raising=False)
    monkeypatch.setattr(manager_module, "STOP_FINISH_SEC", 0.3, raising=False)

    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = _Session()
            manager, bus, queue = _manager(Path(tmp), session)
            envelope = _web("你好")
            unlocked = asyncio.Event()
            writes: list[Any] = []

            async def locked(*args: Any, **kwargs: Any) -> None:
                writes.append(args)
                await unlocked.wait()

            monkeypatch.setattr(*held, locked)
            handling = asyncio.create_task(manager._handle(envelope))
            try:
                await asyncio.wait_for(session.running.wait(), 5)
                assert await manager.stop_turn(envelope.message_id, via="web") is StopResult.STOPPING
                await asyncio.wait_for(asyncio.shield(handling), 5)
                assert not unlocked.is_set() and len(writes) == held_writes  # the stopped turn's own was given up on
                (reply,) = _replies(queue)
                assert reply["outcome"] == "stopped" and "error" not in reply
                assert not manager.busy and manager._lock_owner is None
                assert manager.turn_for(envelope.message_id) is None
                (finish,) = agent_db.finish_record.await_args_list
                assert finish.kwargs["status"] == "interrupted"
            finally:
                unlocked.set()
                if not handling.done():
                    handling.cancel()
                await asyncio.gather(handling, return_exceptions=True)
                await bus.shutdown()

    asyncio.run(run())


class _Unreachable:
    """A database call once the network to the server drops: it never returns, and once cancelled it never ends
    either (asyncpg hands the connection back to its pool behind a shield, and resetting it waits on the server);
    here not even a second cancel ends it, until ``restore()``."""

    def __init__(self) -> None:
        self.calls = 0
        self.cancelled = 0  # cancelled, and still cleaning up
        self.reached = asyncio.Event()
        self._back = asyncio.Event()

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls += 1
        self.reached.set()
        try:
            await self._back.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            while not self._back.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await self._back.wait()
            raise

    def restore(self) -> None:
        self._back.set()


def test_a_stop_while_the_database_is_unreachable_still_replies_and_frees_the_lock(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The database drops off the network while the turn's events are handled: the session's write never returns, and
    # the handling the stop gives up on and cancels never ends either. Waiting for it is bounded all the same: the
    # turn ends stopped, replies, and leaves the Manager's lock free.
    monkeypatch.setattr(manager_module, "STOP_HANDLING_SEC", 0.3, raising=False)
    monkeypatch.setattr(manager_module, "STOP_FINISH_SEC", 0.3, raising=False)
    monkeypatch.setattr(cancel_module, "ABANDON_SEC", 0.3)

    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = _Session()
            manager, bus, queue = _manager(Path(tmp), session)
            envelope = _web("你好")
            database = _Unreachable()
            monkeypatch.setattr(manager_module.db_agent_sessions, "save_session", database)
            handling = asyncio.create_task(manager._handle(envelope))
            try:
                await asyncio.wait_for(session.running.wait(), 5)
                await asyncio.wait_for(database.reached.wait(), 5)
                assert await manager.stop_turn(envelope.message_id, via="web") is StopResult.STOPPING
                await asyncio.wait_for(asyncio.shield(handling), 5)
                assert database.calls == database.cancelled == 2  # the handling's write, then the stopped turn's
                (reply,) = _replies(queue)
                assert reply["outcome"] == "stopped" and "error" not in reply
                assert not manager.busy and manager._lock_owner is None
                assert manager.turn_for(envelope.message_id) is None
            finally:
                database.restore()
                if not handling.done():
                    handling.cancel()
                await asyncio.gather(handling, return_exceptions=True)
                await bus.shutdown()

    asyncio.run(run())


def test_a_stop_while_a_preparation_read_finds_the_database_unreachable_still_replies_and_frees_the_lock(
    agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The same outage while the turn reads its saved session, a step the stop abandons with the Manager's lock held:
    # the cancelled read never ends, and the stop waits for it only within a bound.
    monkeypatch.setattr(cancel_module, "ABANDON_SEC", 0.3)

    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = _Session(hold=False)
            manager, bus, queue = _manager(Path(tmp), session)
            envelope = _web("你好")
            database = _Unreachable()
            monkeypatch.setattr(manager_module.db_agent_sessions, "get_session", database)
            handling = asyncio.create_task(manager._handle(envelope))
            try:
                await asyncio.wait_for(database.reached.wait(), 5)
                assert manager._lock_owner is not None
                assert await manager.stop_turn(envelope.message_id, via="web") is StopResult.STOPPING
                await asyncio.wait_for(asyncio.shield(handling), 5)
                assert database.calls == database.cancelled == 1
                (reply,) = _replies(queue)
                assert reply["outcome"] == "stopped" and "error" not in reply
                assert not manager.busy and manager._lock_owner is None
                assert manager.turn_for(envelope.message_id) is None and session.turns == []
            finally:
                database.restore()
                if not handling.done():
                    handling.cancel()
                await asyncio.gather(handling, return_exceptions=True)
                await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("closure", ["disable", "shutdown"])
@pytest.mark.parametrize("runtime_exit", ["running", "result", "cancelled", "read_error"])
def test_closing_the_manager_while_events_drain_ends_the_handling(
    closure: str, runtime_exit: str, tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents import chat_settings
    from looper.agents.managers import ManagerFleet
    from looper.agents.supervisor import AgentSupervisor, cancel_and_wait

    monkeypatch.setattr(chat_settings, "_stop_enabled", False)
    monkeypatch.setattr(cancel_module, "ABANDON_SEC", 0.1)
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.1)
    monkeypatch.setattr("looper.agents.claude_cli.STOP_GRACE_SEC", 0.02)
    claude = fake_claude(tmp_path / "claude", f"emit_result = {runtime_exit != 'running'}\n" + """
import json, sys, time
sys.stdin.readline()
print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-1'}), flush=True)
if emit_result:
    print(json.dumps({'type': 'assistant', 'message': {'content': [
        {'type': 'text', 'text': 'handled before read failure'}]}}), flush=True)
    print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'ok'}), flush=True)
time.sleep(30)
""")

    async def run() -> None:
        session = ResidentClaude(label="manager")
        manager, bus, queue = _manager(tmp_path, session)  # type: ignore[arg-type]
        manager._config.claude_bin = claude
        manager._definition = dataclasses.replace(manager._definition, id="manager-review",
                                                  system_prompt=manager._system_prompt)
        row = dataclasses.asdict(manager._definition)
        agent_db.get_manager.return_value = row
        supervisor = AgentSupervisor(bus, tmp_path)
        supervisor.register(manager)
        fleet = ManagerFleet(platform=Platform(bus=bus, task_router=None, supervisor=supervisor,
                                              runtime_root=tmp_path), supervisor=supervisor, runtime_root=tmp_path,
                             url="http://127.0.0.1:1", config=manager._config, broadcaster=None)
        fleet._agents[manager.agent_id] = manager
        turn_file = tmp_path / "turn.json"
        manager.ops = ManagerOps(Platform(bus=bus, task_router=None, manager=manager),
                                 url="http://127.0.0.1:1", tools=(), turn_file=turn_file)
        manager.ops._working_at = manager.ops._clock()
        persisting, release, returned, cleaned, ending, end_release = (asyncio.Event() for _ in range(6))
        event_task: asyncio.Task[Any] | None = None
        original_run = session.run_turn

        async def run_turn(*args: Any, **kwargs: Any) -> Any:
            turn = await original_run(*args, **kwargs)
            if runtime_exit == "read_error":
                await returned.wait()
                raise OSError("resident read failed")
            returned.set()
            if runtime_exit == "cancelled":
                kwargs["cancel"].request()
                raise TurnCancelled()
            return turn

        async def persist(self: Any, payload: dict[str, Any]) -> None:
            nonlocal event_task
            event_task = asyncio.current_task()
            if runtime_exit == "read_error" and payload["type"] != "result":
                return
            persisting.set()
            await release.wait()

        async def cancel_again(task: asyncio.Task[Any]) -> None:
            await cancel_and_wait(task, again_after=0.05)

        monkeypatch.setattr(session, "run_turn", run_turn)
        monkeypatch.setattr(manager_module.ClaudeRunRecorder, "persist", persist)
        monkeypatch.setattr(manager_module, "cancel_and_wait", cancel_again)
        await manager.start(bus)
        envelope = dataclasses.replace(_web("hello"), target=manager.agent_address)
        process = closing = None
        try:
            await bus.publish(envelope)
            await asyncio.wait_for(persisting.wait(), 5)
            if runtime_exit not in ("read_error", "running"):
                await asyncio.wait_for(returned.wait(), 5)
            process, tree = session._process, session._tree
            assert process is not None and tree is not None
            real_end = tree.end

            async def slow_end() -> None:
                # The resident forgets _process before this await; its owner must survive the recancel interval.
                ending.set()
                await end_release.wait()
                await real_end()
                cleaned.set()

            monkeypatch.setattr(tree, "end", slow_end)
            returned.set()
            if runtime_exit == "read_error":
                await asyncio.wait_for(ending.wait(), 5)
            await asyncio.sleep(0)
            message_task = manager._task
            if closure == "disable":
                row["enabled"] = False
                closing = asyncio.create_task(fleet.apply(manager.agent_id))
            else:
                closing = asyncio.create_task(supervisor.stop_all())
            await asyncio.wait_for(ending.wait(), 5)
            if runtime_exit in ("read_error", "running"):
                # Disable/shutdown cancels the message owner repeatedly while tree.end is held.
                assert message_task is not None
                await until(lambda: message_task.cancelling() >= 3 or message_task.done(), timeout=2)
            assert not closing.done(), "closure must join resident teardown"
            end_release.set()
            await asyncio.wait_for(closing, 5)
            if closure == "disable":
                assert fleet.get(manager.agent_id) is None
            assert cleaned.is_set() and process.returncode is not None
            assert not _alive(process.pid) and not session.started and not session._ending
            assert event_task is not None and event_task.done()
            assert manager._task is None and not manager.busy and manager._lock_owner is None
            assert manager.turn_for(envelope.message_id) is None
            if runtime_exit == "read_error":
                (finish,) = agent_db.finish_record.await_args_list
                assert finish.kwargs["status"] == "interrupted"
                assert finish.kwargs["output_text"] == "handled before read failure"
            assert manager.ops._turn is None and json.loads(turn_file.read_text())["turn"] is None
            writes, sent = agent_db.save_session.await_count, queue.qsize()
            release.set()
            await asyncio.sleep(0)
            assert agent_db.save_session.await_count == writes and queue.qsize() == sent
        finally:
            returned.set()
            release.set()
            end_release.set()
            if closing is not None:
                await asyncio.gather(closing, return_exceptions=True)
            await manager.stop()
            # Also reap the test-owned process when the regression interrupts the resident after forgetting it.
            if process is not None and process.returncode is None:
                await proc_tree.end(process, label="test cleanup")
            if event_task is not None:
                await asyncio.gather(event_task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_a_resident_read_failure_still_ends_the_process(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.1)
    claude = fake_claude(tmp_path / "claude", """
import json, sys, time
sys.stdin.readline()
print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-1'}), flush=True)
print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'ok'}), flush=True)
time.sleep(30)
""")

    async def run() -> None:
        session = ResidentClaude(label="manager")
        manager, bus, queue = _manager(tmp_path, session)  # type: ignore[arg-type]
        manager._config.claude_bin = claude
        original_run = session.run_turn
        process = None

        async def broken(*args: Any, **kwargs: Any) -> Any:
            nonlocal process
            await original_run(*args, **kwargs)
            process = session._process
            raise OSError("resident read failed")

        monkeypatch.setattr(session, "run_turn", broken)
        try:
            await asyncio.wait_for(manager._handle(_web("hello")), 5)
            assert process is not None and process.returncode is not None and not _alive(process.pid)
            assert not session.started and not manager.busy
            (reply,) = _replies(queue)
            assert reply["outcome"] == "failed" and "resident read failed" in reply["error"]
            (finish,) = agent_db.finish_record.await_args_list
            assert finish.kwargs["status"] == "failed"
        finally:
            await session.stop(kill=True)
            if process is not None and process.returncode is None:
                await proc_tree.end(process, label="test cleanup")
            await bus.shutdown()

    asyncio.run(run())


def test_a_stopped_reply_keeps_the_deltas_shown_before_persistence_blocked(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(manager_module, "STOP_HANDLING_SEC", 0.1)

    async def run() -> None:
        session = _Session()
        manager, bus, queue = _manager(tmp_path, session)
        persisting, release = asyncio.Event(), asyncio.Event()
        original_persist = manager_module.ClaudeRunRecorder.persist

        async def persist(self: Any, payload: dict[str, Any]) -> None:
            if payload.get("type") == "assistant":
                persisting.set()
                await release.wait()
            await original_persist(self, payload)

        monkeypatch.setattr(manager_module.ClaudeRunRecorder, "persist", persist)
        envelope = _web("hello")
        handling = asyncio.create_task(manager._handle(envelope))
        try:
            await asyncio.wait_for(persisting.wait(), 5)
            shown = "".join(e.payload["text"] for e in queue._queue if e.payload.get("delta"))
            assert shown == "半截回复"
            await manager.stop_turn(envelope.message_id, via="web")
            await asyncio.wait_for(asyncio.shield(handling), 2)
            (reply,) = _replies(queue)
            assert reply["outcome"] == "stopped" and reply["text"].startswith(shown)
            assert reply["text"].count(shown) == 1
        finally:
            release.set()
            handling.cancel()
            await asyncio.gather(handling, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("closure", ["disable", "shutdown"])
@pytest.mark.parametrize("phase", ["running", "persisting", "unreachable", "recording"])
def test_closing_a_manager_keeps_the_text_it_already_handled_or_showed(
    closure: str, phase: str, tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents import chat_settings
    from looper.agents.managers import ManagerFleet
    from looper.agents.ops.service import Platform
    from looper.agents.supervisor import AgentSupervisor, cancel_and_wait

    monkeypatch.setattr(chat_settings, "_stop_enabled", False)

    monkeypatch.setattr(cancel_module, "ABANDON_SEC", 0.1)

    async def cancel_again(task: asyncio.Task[Any]) -> None:
        await cancel_and_wait(task, again_after=0.02)

    monkeypatch.setattr(manager_module, "cancel_and_wait", cancel_again)

    async def run() -> None:
        session = _Session(hold=phase != "recording")
        manager, bus, queue = _manager(tmp_path, session)
        manager._definition = dataclasses.replace(manager._definition, id="manager-review",
                                                  system_prompt=manager._system_prompt)
        row = dataclasses.asdict(manager._definition)
        agent_db.get_manager.return_value = row
        supervisor = AgentSupervisor(bus, tmp_path)
        supervisor.register(manager)
        platform = Platform(bus=bus, task_router=None, supervisor=supervisor, runtime_root=tmp_path)
        fleet = ManagerFleet(platform=platform, supervisor=supervisor, runtime_root=tmp_path,
                             url="http://127.0.0.1:1", config=manager._config, broadcaster=None)
        fleet._agents[manager.agent_id] = manager
        recording, release, handled, persisting = (asyncio.Event() for _ in range(4))
        stored: dict[str, Any] = {}
        database = _Unreachable()
        original_run, original_persist = session.run_turn, manager_module.ClaudeRunRecorder.persist
        event_task: asyncio.Task[Any] | None = None
        prefix, answer = "半截回复", "半截回复，已处理的答案"

        async def run_turn(text: str, on_event: Any, **kwargs: Any) -> Any:
            async def event(payload: dict[str, Any]) -> None:
                if payload["type"] == "assistant":
                    payload["message"]["content"] = [{"type": "text", "text": answer}]
                await on_event(payload)
                if payload["type"] == "assistant":
                    await on_event({"type": "system", "subtype": "handled"})
            return await original_run(text, event, **kwargs)

        async def persist(self: Any, payload: dict[str, Any]) -> None:
            nonlocal event_task
            event_task = asyncio.current_task()
            if phase in ("persisting", "unreachable") and payload["type"] == "assistant":
                persisting.set()
                if phase == "unreachable":
                    await database()
                else:
                    await release.wait()
            await original_persist(self, payload)
            if payload.get("subtype") == "handled":
                handled.set()

        monkeypatch.setattr(session, "run_turn", run_turn)
        monkeypatch.setattr(manager_module.ClaudeRunRecorder, "persist", persist)

        async def finish(*args: Any, **kwargs: Any) -> None:
            if phase == "recording":
                recording.set()
                await release.wait()
            stored.update(kwargs)

        agent_db.finish_record.side_effect = finish
        await manager.start(bus)
        envelope = dataclasses.replace(_web("hello"), target=manager.agent_address)
        try:
            await bus.publish(envelope)
            await until(lambda: any(e.payload.get("delta") for e in queue._queue), timeout=5)
            if phase == "recording":
                await asyncio.wait_for(recording.wait(), 5)
                assert manager.turn_for(envelope.message_id) is None  # already settled, still writing its record
            else:
                await asyncio.wait_for((handled if phase == "running" else persisting).wait(), 5)
            message_task = manager._task
            if closure == "disable":
                row["enabled"] = False
                await asyncio.wait_for(fleet.apply(manager.agent_id), 2)
                assert fleet.get(manager.agent_id) is None
            else:
                await asyncio.wait_for(supervisor.stop_all(), 2)
            replies = _replies(queue)
            if closure == "disable":
                (reply,) = replies
                assert reply["outcome"] == "stopped" and reply["text"] == f"{prefix}\n\n（已停止）"
            else:
                assert replies == []  # The supervisor alone sends no final channel reply.
            if phase != "recording":
                assert stored["status"] == "interrupted"
                assert stored["output_text"] == (answer if phase == "running" else prefix)
            assert event_task is not None
            if phase == "unreachable":
                assert message_task is not None and message_task.cancelling() >= 3
                assert database.cancelled >= 1 and not event_task.done()
                database.restore()
                await asyncio.gather(event_task, return_exceptions=True)
            assert event_task.done()
            assert not manager.busy and manager._lock_owner is None
        finally:
            database.restore()
            release.set()
            await manager.stop()
            if event_task is not None:
                await asyncio.gather(event_task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("channel", ["telegram", "lark"])
def test_a_queued_stopped_message_replies_when_its_save_never_finishes(
    channel: str, tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address

    monkeypatch.setattr(manager_module, "STOP_FINISH_SEC", 0.1)
    monkeypatch.setattr(cancel_module, "ABANDON_SEC", 0.1)

    async def run() -> None:
        session = _Session(hold=False)
        manager, bus, _ = _manager(tmp_path, session)
        source = channel_address(channel)
        queue = bus.get_queue(source.agent_id)
        envelope = MessageEnvelope.create(
            source=source, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
            payload={"text": "withdraw this", "channel_context": {
                "chat_id": "99" if channel == "telegram" else "oc_99", "user_id": "7",
            }},
        )
        database = _Unreachable()
        original_save = manager_module.db_chat.save_channel_message

        async def save(**kwargs: Any) -> None:
            if kwargs["message_id"] == envelope.message_id:
                await database(**kwargs)
            else:
                await original_save(**kwargs)

        monkeypatch.setattr(manager_module.db_chat, "save_channel_message", save)
        token = manager._register_turn(envelope)
        assert await manager.stop_turn(token.message_id, via=channel) is StopResult.STOPPING
        handling = asyncio.create_task(manager._handle(envelope))
        try:
            await asyncio.wait_for(database.reached.wait(), 5)
            await asyncio.wait_for(asyncio.shield(handling), 1)
            assert not manager.busy and session.turns == []
            (reply,) = _replies(queue)
            assert reply["outcome"] == "stopped"
            assert "not written within" in caplog.text
            next_message = dataclasses.replace(envelope, message_id="next", correlation_id="next",
                                                payload={**envelope.payload, "text": "next"})
            await asyncio.wait_for(manager._handle(next_message), 2)
            assert len(session.turns) == 1
            (answer,) = _replies(queue)
            assert answer["outcome"] == "answered"
        finally:
            database.restore()
            handling.cancel()
            await asyncio.gather(handling, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_prepare_turn_offloads_system_prompt_write_file_and_preserves_oserror(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from looper.agents.system_prompt import SystemPrompt

    async def run() -> None:
        loop_thread = threading.get_ident()
        seen_threads: list[int] = []
        original_write = SystemPrompt.write_file

        def tracking_write(self: SystemPrompt, runtime_root: Path) -> Path:
            seen_threads.append(threading.get_ident())
            return original_write(self, runtime_root)

        monkeypatch.setattr(SystemPrompt, "write_file", tracking_write)
        session = _Session(hold=False)
        manager, bus, queue = _manager(tmp_path, session)
        try:
            await asyncio.wait_for(manager._handle(_web("你好")), 5)
            assert seen_threads and all(tid != loop_thread for tid in seen_threads)
            (reply,) = _replies(queue)
            assert reply["outcome"] == "answered"

            def failing_write(self: SystemPrompt, runtime_root: Path) -> Path:
                raise OSError("disk full")

            monkeypatch.setattr(SystemPrompt, "write_file", failing_write)
            await asyncio.wait_for(manager._handle(_web("再问一次", 1)), 5)
            (err_reply,) = _replies(queue)
            assert err_reply["outcome"] == "failed"
            assert "无法写入 system prompt 文件：disk full" in (err_reply.get("error") or err_reply.get("text") or "")
        finally:
            await bus.shutdown()

    asyncio.run(run())


def test_background_turn_end_late_swaps_runtime_before_releasing_lock(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """end_late must install the fresh runtime and clear _process before releasing _turn_lock."""
    from looper.agents import completion_events
    from looper.agents.ops import TurnOrigin
    from looper.agents.tiers import background_turn
    from looper.agents.tiers.turn_token import TurnToken

    monkeypatch.setattr(completion_events, "END_SECONDS", 0.02)

    async def run() -> None:
        late = _Session(hold=False)
        fresh = _Session(hold=False)
        manager, bus, _queue = _manager(tmp_path, late)
        turn_file = tmp_path / "turn.json"
        ops = ManagerOps(Platform(bus=bus, task_router=None, manager=manager),
                         url="http://127.0.0.1:1", tools=(), turn_file=turn_file)
        ops.publish_binding("stale-turn")
        manager.ops = ops
        monkeypatch.setattr(manager._claude_runtime, "resident_session", lambda label: fresh)

        publish_started = asyncio.Event()
        release_publish = asyncio.Event()
        real_publish_async = ops.publish_binding_async

        async def slow_publish_async(binding: str | None, *, session_key: str = "main") -> None:
            publish_started.set()
            await release_publish.wait()
            await real_publish_async(binding, session_key=session_key)

        monkeypatch.setattr(ops, "publish_binding_async", slow_publish_async)

        release_hung = asyncio.Event()

        async def hung_turn() -> str:
            while not release_hung.is_set():
                try:
                    await release_hung.wait()
                except asyncio.CancelledError:
                    pass
            return "late"

        token = TurnToken(
            message_id="bg-late-1", client_message_id=None, channel="web", chat="c1",
            received_at=0.0, binding="stale-turn",
        )
        await manager._turn_lock.acquire()
        manager._lock_owner = token
        manager._running_token = token
        manager._process = object()  # type: ignore[assignment]
        late_task = asyncio.create_task(hung_turn())

        waiter_acquired = asyncio.Event()
        waiter_seen_claude: list[Any] = []

        async def waiting_user_turn() -> None:
            async with manager._turn_lock:
                waiter_seen_claude.append(manager._claude)
                waiter_acquired.set()

        end_task = asyncio.create_task(
            background_turn.end_late(
                manager, late_task, "batch-1", {"token": token, "turn": None},
                origin=TurnOrigin.COMPLETION, stop_reason="timeout",
            )
        )
        waiter_task: asyncio.Task[None] | None = None
        try:
            await asyncio.wait_for(publish_started.wait(), 5)
            # While publish_binding_async is still awaiting, _turn_lock must stay locked and fresh must already be active.
            assert manager._turn_lock.locked()
            assert manager._claude is fresh
            assert manager._process is None

            waiter_task = asyncio.create_task(waiting_user_turn())
            await asyncio.sleep(0.02)
            assert not waiter_acquired.is_set()

            release_publish.set()
            await asyncio.wait_for(end_task, 5)
            await asyncio.wait_for(waiter_task, 5)
            assert waiter_seen_claude == [fresh]
            assert json.loads(turn_file.read_text())["turn"] is None
        finally:
            release_publish.set()
            release_hung.set()
            if waiter_task is not None and not waiter_task.done():
                waiter_task.cancel()
            await asyncio.gather(end_task, late_task, *(t for t in (waiter_task,) if t is not None),
                                 return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_converse_publishes_binding_before_state_generation_check(
    tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A _state_generation bump occurring during publish_binding_async triggers a re-render before prompt send."""
    async def run() -> None:
        session = _Session(hold=False)
        manager, bus, queue = _manager(tmp_path, session)
        turn_file = tmp_path / "turn.json"
        ops = ManagerOps(Platform(bus=bus, task_router=None, manager=manager),
                         url="http://127.0.0.1:1", tools=(), turn_file=turn_file)
        ops._working_at = ops._clock()
        manager.ops = ops

        bumped = False
        real_publish_async = ops.publish_binding_async

        async def bump_during_publish(binding: str | None, *, session_key: str = "main") -> None:
            nonlocal bumped
            await real_publish_async(binding, session_key=session_key)
            if binding is not None and not bumped:
                bumped = True
                manager._state_generation += 1

        render_calls = 0
        real_render = manager._render_state

        def count_render(*args: Any, **kwargs: Any) -> Any:
            nonlocal render_calls
            render_calls += 1
            return real_render(*args, **kwargs)

        monkeypatch.setattr(manager_module.state_view, "enabled", AsyncMock(return_value=True))
        monkeypatch.setattr(ops, "publish_binding_async", bump_during_publish)
        monkeypatch.setattr(manager, "_render_state", count_render)
        try:
            await asyncio.wait_for(manager._handle(_web("你好")), 5)
            assert bumped
            # Rendered once during preparation and re-rendered after _state_generation bumped during publish_binding_async.
            assert render_calls >= 2
            (reply,) = _replies(queue)
            assert reply["outcome"] == "answered"
        finally:
            await bus.shutdown()

    asyncio.run(run())
