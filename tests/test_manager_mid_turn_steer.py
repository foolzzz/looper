"""Per-message steer on the Manager bus: ON_DEMAND merges only what asks, and keeps the queue's order."""
from __future__ import annotations

import asyncio
import json

import pytest

from looper.agents import chat_settings, operator_identity, session_routing
from looper.agents.message import MessageType
from looper.agents.tiers.manager import channel_line
from tests.db_support import DSN, until
from tests.lark_cli_stand_in import OPEN_ID
from tests.test_manager_mid_turn_input import drained, run_case, start_turn
from tests.test_manager_session_routing_db import WEB, _replies, _web

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@pytest.fixture(params=["on_demand", "all"])
def switch(request, monkeypatch):
    monkeypatch.setattr(chat_settings, "_mid_turn_input_enabled", request.param == "all")
    monkeypatch.setattr(chat_settings, "_mid_turn_on_demand", request.param == "on_demand")
    monkeypatch.setattr(session_routing, "_routing_enabled", True)

    async def operator(channel_id):
        return OPEN_ID
    monkeypatch.setattr(operator_identity, "operator_sender_id", operator)
    monkeypatch.setattr(chat_settings, "_stop_enabled", False)
    return monkeypatch


@pytest.fixture
def on_demand(switch, request):
    if request.node.callspec.params["switch"] != "on_demand":
        pytest.skip("on-demand only")
    return switch


def message(text, delivery=None):
    envelope = _web(text)
    if delivery is not None:
        envelope.payload["delivery"] = delivery
    return envelope


def watch(rig):
    """Collect replies and the steer statuses the web channel would stream."""
    steer: dict[str, list[str]] = {}

    def collect():
        queue = rig.bus.get_queue(WEB.agent_id)
        while not queue.empty():
            envelope = queue.get_nowait()
            if envelope.message_type == MessageType.AGENT_REPLY:
                rig.replies.setdefault(envelope.reply_to or "", []).append(envelope)
            elif envelope.message_type == MessageType.STATUS_UPDATE and envelope.payload.get("steer"):
                steer.setdefault(envelope.reply_to or "", []).append(envelope.payload["steer"])
    rig.collect = collect
    return steer


async def settled(rig):
    await drained(rig)
    await until(lambda: not rig.manager._mid_turn._tasks)


def test_without_the_field_on_demand_does_not_merge_but_all_does(switch, tmp_path, request):
    mode = request.node.callspec.params["switch"]

    async def test(rig, pool):
        steer = watch(rig)
        first = await start_turn(rig)
        second = message("second")
        await rig.bus.publish(second)
        await settled(rig)
        merged = mode == "all"
        assert bool(rig.main.inputs) is merged
        rig.main.release.set()
        await rig.reply(first)
        await rig.reply(second)
        assert len(rig.main.turns) == (1 if merged else 2)
        assert not steer  # no field, no steer status, in either mode
        rows = await pool.fetch("SELECT metadata FROM llm_records WHERE agent_id='manager'")
        merged_meta = [item for row in rows for item in json.loads(row["metadata"]).get("merged", [])]
        assert all("delivery" not in item for item in merged_meta)
    run_case(test, switch, tmp_path)


def test_merged_text_is_byte_identical_in_both_modes(switch, tmp_path, request):
    async def test(rig, pool):
        await start_turn(rig)
        second = message("second", "steer")
        await rig.bus.publish(second)
        await until(lambda: bool(rig.main.inputs))
        assert rig.main.inputs == [
            f"[Looper] Another message from the user arrived while you were working ({channel_line(second)}). "
            "Answer it in this same reply.\nsecond"]
        rig.main.release.set()
    run_case(test, switch, tmp_path)


def test_steer_merges_reports_merged_and_records_delivery(switch, tmp_path):
    async def test(rig, pool):
        steer = watch(rig)
        first = await start_turn(rig)
        second = message("second", "steer")
        await rig.bus.publish(second)
        await until(lambda: bool(rig.main.inputs))
        rig.main.release.set()
        await rig.reply(first)
        assert await rig.reply(second) == "（已并入上一条的回复）"
        assert steer[second.message_id] == ["merged"] and first.message_id not in steer
        assert len(rig.main.turns) == 1
        rows = await pool.fetch("SELECT metadata FROM llm_records WHERE agent_id='manager'")
        (merged,) = json.loads(rows[0]["metadata"])["merged"]
        assert merged["delivery"] == "steer" and merged["message_id"] == second.message_id
    run_case(test, switch, tmp_path)


def test_queue_delivery_never_merges_even_in_all(switch, tmp_path):
    async def test(rig, pool):
        steer = watch(rig)
        first = await start_turn(rig)
        second = message("second", "queue")
        await rig.bus.publish(second)
        await settled(rig)
        assert rig.main.inputs == []
        rig.main.release.set()
        await rig.reply(first)
        await rig.reply(second)
        assert len(rig.main.turns) == 2 and not steer
    run_case(test, switch, tmp_path)


def test_steer_with_everything_off_is_not_merged(switch, tmp_path):
    async def test(rig, pool):
        steer = watch(rig)
        first = await start_turn(rig)
        chat_settings._mid_turn_input_enabled = False
        chat_settings._mid_turn_on_demand = False
        second = message("second", "steer")
        await rig.bus.publish(second)
        await drained(rig)
        assert rig.main.inputs == [] and not steer
        rig.main.release.set()
        await rig.reply(first)
        await rig.reply(second)
        assert len(rig.main.turns) == 2
    run_case(test, switch, tmp_path)


def test_steer_then_queue_merges_the_first_and_the_second_has_its_own_turn(on_demand, tmp_path):
    async def test(rig, pool):
        steer = watch(rig)
        first = await start_turn(rig)
        merged, later = message("steered", "steer"), message("later", "queue")
        await rig.bus.publish(merged)
        await until(lambda: bool(rig.main.inputs))
        await rig.bus.publish(later)
        await settled(rig)
        rig.main.release.set()
        await rig.reply(first)
        assert await rig.reply(merged) == "（已并入上一条的回复）"
        await rig.reply(later)
        assert len(rig.main.turns) == 2 and "later" in rig.main.turns[1] and "steered" not in rig.main.turns[1]
        assert steer == {merged.message_id: ["merged"]}
    run_case(test, on_demand, tmp_path)


def test_queue_then_steer_keeps_server_queue_order_and_reports_queued(on_demand, tmp_path):
    async def test(rig, pool):
        steer = watch(rig)
        first = await start_turn(rig)
        queued = message("queued", "queue")
        await rig.bus.publish(queued)
        await settled(rig)
        late = message("late steer", "steer")
        await rig.bus.publish(late)
        await settled(rig)
        assert rig.main.inputs == []  # the FIFO gate keeps it behind the queued message
        rig.main.release.set()
        await rig.reply(first)
        await rig.reply(queued)
        await rig.reply(late)
        assert len(rig.main.turns) == 3
        assert "queued" in rig.main.turns[1] and "late steer" in rig.main.turns[2]
        assert steer == {late.message_id: ["queued"]}
    run_case(test, on_demand, tmp_path)


def test_queue_arriving_while_a_steer_is_unconfirmed_waits_and_the_steer_stays_first(on_demand, tmp_path):
    async def test(rig, pool):
        steer = watch(rig)
        first = await start_turn(rig)
        entered, release = asyncio.Event(), asyncio.Event()

        async def pending(text, **kwargs):
            entered.set()
            await release.wait()
            return False  # the CLI did not take it: it goes back to the queue

        on_demand.setattr(rig.main, "write_mid_turn", pending)
        steered, queued = message("steered", "steer"), message("queued", "queue")
        try:
            await rig.bus.publish(steered)
            await asyncio.wait_for(entered.wait(), 5)
            await rig.bus.publish(queued)
            await drained(rig)
            assert not rig.main.turns[1:]  # nothing was dispatched ahead of the unsettled steer
            release.set()
            await until(lambda: not rig.manager._mid_turn._tasks)
            rig.main.release.set()
            await rig.reply(first)
            await rig.reply(steered)
            await rig.reply(queued)
        finally:
            release.set()
        assert len(rig.main.turns) == 3
        assert "steered" in rig.main.turns[1] and "queued" in rig.main.turns[2]
        assert steer == {steered.message_id: ["queued"]}
    run_case(test, on_demand, tmp_path)
