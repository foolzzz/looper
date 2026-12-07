"""Closing a runner joins started tool calls for a bounded time, then reports an unknown outcome."""
import asyncio
import logging
import threading

import pytest

from looper.agents.runtimes.api.loop import ToolOutcome
from looper.agents.runtimes.runner import protocol as p
from looper.agents.runtimes.runner import turn as turn_module
from looper.agents.runtimes.runner.turn import unknown_outcome_text
from test_runner_bridge import NEW, accept, connection, open_peer, open_turn, run, send, update
from test_runner_turn import settled, turn

def hard(exercise, bound=8.0):
    """Run `exercise()` on its own loop in a watchdog thread; a hang fails this test within `bound` seconds.

    asyncio.wait_for cannot stop code that shields or swallows cancellation, so every test here is bounded
    from outside the event loop instead."""
    box = {}

    def target():
        try:
            asyncio.run(exercise())
        except BaseException as error:  # reported to the test thread
            box["error"] = error

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(bound)
    if thread.is_alive():
        pytest.fail(f"hard bound of {bound:g} s exceeded: the close did not finish")
    if "error" in box:
        raise box["error"]


CALL = {"session_id": "s", "trace_id": "t", "call_id": "c", "name": "looper_write", "arguments": {}}
UNKNOWN = ("tool looper_write did not return before the runner closed; its result is unknown; "
           "it was not retried")


class Never:
    """A tool call that does not return until released (and then returns a value)."""

    def __init__(self, *, swallow_cancel=False):
        self.started, self.release, self.swallow = asyncio.Event(), asyncio.Event(), swallow_cancel
        self.returned = []

    async def call(self, call):
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            if not self.swallow:
                raise
            await self.release.wait()
        self.returned.append(call.call_id)
        return ToolOutcome("written", False, True)


def test_default_bounds_are_30_seconds_and_a_shorter_shutdown_bound():
    assert turn_module.TOOL_JOIN_SECONDS == 30.0
    assert 0 < turn_module.SHUTDOWN_TOOL_JOIN_SECONDS < turn_module.TOOL_JOIN_SECONDS


def test_unreturned_tool_is_abandoned_and_every_record_says_unknown():
    async def exercise():
        tool = Never()
        t = turn(tools=tool)
        calling = asyncio.create_task(t.call_tool(CALL))
        await tool.started.wait()
        t.stop()
        await asyncio.wait_for(t.drain_tools(0.05), 1)
        reply = await asyncio.wait_for(calling, 1)
        assert reply["is_error"] and reply["ran"] and reply["text"] == UNKNOWN == unknown_outcome_text("looper_write")
        summary = await t.finish(settled(requests=0, outcome="completed"))
        assert summary.outcome == "failed" and summary.abandoned_tools == ("looper_write",)
        assert not any(w for w in t._work if not w.done())
    hard(exercise)


def test_normal_finish_is_bounded_by_the_normal_deadline(monkeypatch):
    monkeypatch.setattr(turn_module, "TOOL_JOIN_SECONDS", 0.05)

    async def exercise():
        tool = Never()
        t = turn(tools=tool)
        asyncio.create_task(t.call_tool(CALL))
        await tool.started.wait()
        summary = await asyncio.wait_for(t.finish(settled(requests=0, outcome="cancelled")), 1)
        assert summary.outcome == "failed" and summary.abandoned_tools == ("looper_write",)
    hard(exercise)


def test_late_result_is_discarded_logged_once_and_never_written_back(caplog):
    caplog.set_level(logging.INFO, logger=turn_module.logger.name)

    async def exercise():
        tool = Never(swallow_cancel=True)
        t = turn(tools=tool)
        calling = asyncio.create_task(t.call_tool(CALL))
        await tool.started.wait()
        await t.drain_tools(0.05)
        reply = await asyncio.wait_for(calling, 1)  # the cancelled call ignores cancellation but is no longer awaited
        assert reply["text"] == UNKNOWN
        summary = await t.finish(settled(requests=0, outcome="completed"))
        usage_before, requests_before = t.usage, dict(t._requests)
        tool.release.set()
        await asyncio.sleep(0.05)
        assert tool.returned == ["c"]  # the tool did finish late
        assert reply["text"] == UNKNOWN and reply["is_error"]
        assert t._summary is summary and summary.outcome == "failed" and t.abandoned_tools == ["looper_write"]
        assert t.usage == usage_before and t._requests == requests_before
        late = [r for r in caplog.records if "discarded" in r.getMessage()]
        assert len(late) == 1 and "looper_write" in late[0].getMessage() and "call_id=c" in late[0].getMessage()
    hard(exercise)


def test_tool_returning_in_time_is_joined_as_before():
    async def exercise():
        tool = Never()
        t = turn(tools=tool)
        calling = asyncio.create_task(t.call_tool(CALL))
        await tool.started.wait()
        t.stop()
        draining = asyncio.create_task(t.drain_tools(5))
        await asyncio.sleep(0.02)
        assert not draining.done()
        tool.release.set()
        await asyncio.wait_for(draining, 1)
        reply = await calling
        assert reply == {"session_id": "s", "trace_id": "t", "text": "written", "is_error": False, "ran": True}
        summary = await t.finish(settled(requests=0, outcome="cancelled"))
        assert summary.outcome == "cancelled" and summary.abandoned_tools == ()
    hard(exercise)


def test_bridge_close_abandons_a_never_returning_tool_and_the_result_says_unknown(monkeypatch):
    monkeypatch.setattr(turn_module, "TOOL_JOIN_SECONDS", 0.1)

    async def exercise():
        tool, events = Never(), []
        async with connection(control_timeout=0.5) as (bridge, reader, writer, failures):
            real = turn(tools=tool)
            _, _, beginning, prompt = await open_turn(bridge, reader, writer, real, events)
            await accept(writer, prompt)
            await beginning
            await send(writer, p.Request("r-1", "tools/call", dict(CALL)))
            await tool.started.wait()
            writer.close()  # the runner's connection is lost while the call is in flight
            summary = await asyncio.wait_for(bridge.wait_settled("s", "t"), 3)
            await asyncio.wait_for(bridge.close(), 3)
        # Connection loss stays the terminal cause; the record keeps it and adds that the call's outcome is unknown.
        assert summary.outcome == "lost" and summary.abandoned_tools == ("looper_write",)
        result = [e for e in events if e["type"] == "result"]
        assert len(result) == 1 and result[0]["is_error"] and result[0]["errors"][0].endswith("; " + UNKNOWN)
    hard(exercise)


def test_runner_settling_while_a_tool_never_returns_closes_the_turn_failed_with_unknown(monkeypatch):
    monkeypatch.setattr(turn_module, "TOOL_JOIN_SECONDS", 0.1)

    async def exercise():
        tool, events = Never(), []
        async with connection(control_timeout=0.5) as (bridge, reader, writer, failures):
            _, _, beginning, prompt = await open_turn(bridge, reader, writer, turn(tools=tool), events)
            await accept(writer, prompt)
            await beginning
            await send(writer, p.Request("r-1", "tools/call", dict(CALL)))
            await tool.started.wait()
            await update(writer, "settled", outcome="completed", final_text="done", requests=0, usage_complete=True)
            summary = await asyncio.wait_for(bridge.wait_settled("s", "t"), 3)
            assert summary.outcome == "failed" and summary.abandoned_tools == ("looper_write",)
            result = [e for e in events if e["type"] == "result"]
            assert len(result) == 1 and result[0]["is_error"] and result[0]["errors"][0].endswith("; " + UNKNOWN)
            assert result[0]["subtype"] == "error_during_execution" and result[0]["result"] == ""
    hard(exercise)


def test_bridge_close_cancels_stuck_reverse_callbacks_within_one_bound(monkeypatch):
    # A turn whose call_tool never returns (not the production adapter): the bridge cancels the callback itself,
    # and the drain plus the callback wait share one deadline.
    monkeypatch.setattr(turn_module, "TOOL_JOIN_SECONDS", 0.3)

    class Stuck:
        def __init__(self):
            self.entered = asyncio.Event()
            self.cancelled = False

        def stop(self):
            pass

        async def drain_tools(self, timeout=None):
            await asyncio.sleep(timeout)  # a drain that uses its whole bound

        async def call_tool(self, params):
            self.entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

    async def exercise():
        stuck = Stuck()
        async with connection(control_timeout=0.5) as (bridge, reader, writer, failures):
            _, _, beginning, prompt = await open_turn(bridge, reader, writer, stuck)
            await accept(writer, prompt)
            await beginning
            await send(writer, p.Request("r-1", "tools/call", dict(CALL)))
            await stuck.entered.wait()
            started = asyncio.get_running_loop().time()
            await asyncio.wait_for(bridge.close(), 3)
            assert asyncio.get_running_loop().time() - started < 0.55  # one bound (0.3 s), not two
        assert stuck.cancelled
    hard(exercise)


def test_service_stop_shortens_every_later_wait(monkeypatch):
    monkeypatch.setattr(turn_module, "TOOL_JOIN_SECONDS", 60)
    monkeypatch.setattr(turn_module, "SHUTDOWN_TOOL_JOIN_SECONDS", 0.1)
    assert turn_module.join_seconds() == 60
    turn_module.begin_service_shutdown()
    assert turn_module.join_seconds() == 0.1
    turn_module.reset_service_shutdown()
    assert turn_module.join_seconds() == 60


@pytest.mark.parametrize("path", ["drain", "finish"])
def test_turn_default_wait_uses_the_bound_in_force_after_a_service_stop(monkeypatch, path):
    # The session's end-of-turn drain and the settlement call the turn with no explicit bound: they must
    # pick up the service-stop bound that was set before they started waiting.
    monkeypatch.setattr(turn_module, "TOOL_JOIN_SECONDS", 60)
    monkeypatch.setattr(turn_module, "SHUTDOWN_TOOL_JOIN_SECONDS", 0.1)

    async def exercise():
        tool = Never()
        t = turn(tools=tool)
        calling = asyncio.create_task(t.call_tool(CALL))
        await tool.started.wait()
        turn_module.begin_service_shutdown()
        started = asyncio.get_running_loop().time()
        if path == "drain":
            await t.drain_tools()
        else:
            summary = await t.finish(settled(requests=0, outcome="completed"))
            assert summary.outcome == "failed" and summary.abandoned_tools == ("looper_write",)
        assert asyncio.get_running_loop().time() - started < 2
        assert (await calling)["text"] == UNKNOWN
    hard(exercise)


def test_service_stop_with_a_stuck_tool_ends_the_session_turn_within_the_short_bound(monkeypatch):
    # Real shutdown order: the service stop begins first, the agent then closes its own runner turn, and the
    # bridge closes the connection with no per-bridge override. Nothing may fall back to the 30 s default.
    monkeypatch.setattr(turn_module, "TOOL_JOIN_SECONDS", 60)
    monkeypatch.setattr(turn_module, "SHUTDOWN_TOOL_JOIN_SECONDS", 0.2)

    async def exercise():
        tool, events = Never(), []
        async with connection(control_timeout=0.5) as (bridge, reader, writer, failures):
            _, _, beginning, prompt = await open_turn(bridge, reader, writer, turn(tools=tool), events)
            await accept(writer, prompt)
            await beginning
            await send(writer, p.Request("r-1", "tools/call", dict(CALL)))
            await tool.started.wait()
            turn_module.begin_service_shutdown()
            started = asyncio.get_running_loop().time()
            await update(writer, "settled", outcome="completed", final_text="done", requests=0, usage_complete=True)
            summary = await asyncio.wait_for(bridge.wait_settled("s", "t"), 3)
            await asyncio.wait_for(bridge.close(), 3)
            assert asyncio.get_running_loop().time() - started < 2
            assert summary.outcome == "failed" and summary.abandoned_tools == ("looper_write",)
    hard(exercise)


def test_unknown_outcome_is_added_to_the_capped_reason_not_substituted(monkeypatch):
    monkeypatch.setattr(turn_module, "TOOL_JOIN_SECONDS", 0.1)

    async def exercise():
        tool, events = Never(), []
        async with connection(control_timeout=0.5) as (bridge, reader, writer, failures):
            real = turn(tools=tool)
            _, _, beginning, prompt = await open_turn(bridge, reader, writer, real, events)
            await accept(writer, prompt)
            await beginning
            await send(writer, p.Request("r-1", "tools/call", dict(CALL)))
            await tool.started.wait()
            real.cap_reason = "run_cap"
            await update(writer, "settled", outcome="completed", final_text="done", requests=0, usage_complete=True)
            await asyncio.wait_for(bridge.wait_settled("s", "t"), 3)
            result = [e for e in events if e["type"] == "result"]
            assert len(result) == 1 and result[0]["errors"] == ["runner authorization stopped: run_cap; " + UNKNOWN]
    hard(exercise)


def test_concurrent_drains_both_return_once_one_abandons():
    async def exercise():
        tool = Never()
        t = turn(tools=tool)
        asyncio.create_task(t.call_tool(CALL))
        await tool.started.wait()
        short, long = asyncio.create_task(t.drain_tools(0.05)), asyncio.create_task(t.drain_tools(60))
        await asyncio.wait_for(asyncio.gather(short, long), 2)
        assert t.abandoned_tools == ["looper_write"]
    hard(exercise)
