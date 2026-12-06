"""A cancellation that lands while a mid-turn input waits for its journal mark must not skip the cleanup."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from looper.agents.mid_turn_input import MidTurnInputs, RunningInput


class _HangingBus:
    """A bus whose marks never finish, so the caller is always cancelled while it waits for one."""

    async def settle(self, message_id: str) -> None:
        await asyncio.Event().wait()

    async def settle_many(self, message_ids: Any) -> None:
        await asyncio.Event().wait()

    async def settle_handled(self, envelope: Any) -> None:
        await asyncio.Event().wait()

    async def settle_handled_many(self, envelopes: Any) -> None:
        await asyncio.Event().wait()


def _inputs(*addition_ids: str) -> tuple[MidTurnInputs, dict[str, list[str]]]:
    calls: dict[str, list[str]] = {"stopped": [], "settled": [], "persisted": list(addition_ids)}
    turns = SimpleNamespace(find=lambda message_id: SimpleNamespace(
        request_stop=lambda via: calls["stopped"].append(message_id)))
    persisted = SimpleNamespace(discard=lambda message_id: calls["persisted"].remove(message_id))
    agent = SimpleNamespace(_bus=_HangingBus(), _turns=turns, _persisted=persisted, _metrics_started_at=None)
    inputs = MidTurnInputs(agent)  # type: ignore[arg-type]
    for message_id in addition_ids:
        inputs._parents[message_id] = "parent"
    return inputs, calls


async def _cancel_midway(coro: Any) -> None:
    task = asyncio.ensure_future(coro)
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()  # it is waiting on a mark
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def test_stop_withdraws_every_addition_without_awaiting() -> None:
    """A stop takes effect before anything else runs: it is a plain call that returns the ids to settle."""
    inputs, calls = _inputs("a", "b", "c")
    assert inputs.stop(SimpleNamespace(message_id="parent", stop=None)) == ["a", "b", "c"]
    assert calls["stopped"] == ["a", "b", "c"]


def test_finish_settles_every_input_even_if_cancelled_while_marking() -> None:
    async def run() -> None:
        inputs, calls = _inputs("a", "b", "c")

        def merged(message_id: str) -> Any:
            return SimpleNamespace(
                envelope=SimpleNamespace(message_id=message_id), delivered=True,
                token=SimpleNamespace(settle=lambda outcome: calls["settled"].append(message_id)),
                metadata=lambda **kwargs: {})

        async def annotate(value: Any) -> None:
            return None

        prepared = SimpleNamespace(run=SimpleNamespace(recorder=SimpleNamespace(annotate=annotate)))
        token = SimpleNamespace(message_id="parent", outcome="done", metrics_delivery=None)
        inputs._turns["parent"] = RunningInput(token=token, prepared=prepared, session=None,  # type: ignore[arg-type]
                                               inputs=[merged("a"), merged("b"), merged("c")])
        await _cancel_midway(inputs.finish(token))  # type: ignore[arg-type]
        assert calls["settled"] == ["a", "b", "c"]
        assert calls["persisted"] == []
        assert inputs._parents == {}

    asyncio.run(run())
