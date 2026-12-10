"""A follow-up already consumed natively is not replayed after a restart; stopping one that waits is not an error."""
from __future__ import annotations

import asyncio
import logging
import uuid
from pathlib import Path
from typing import Any

import pytest

from looper.agents import chat_settings, claude_cli, completion_events, lanes_settings, session_routing
from looper.agents.bus import MessageBus
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS
from looper.agents.ops import Risk, Tool
from looper.agents.ops.service import ManagerOps, Platform
from looper.db import manager_events, projects, tasks
from tests.db_support import DSN, run_db, until
from tests.test_manager_mid_turn_input import enabled  # noqa: F401
from tests.test_manager_mid_turn_reservations import SCRIPT_UNFOLDED, SERVE_REST, _manager_rig
from tests.test_manager_session_routing_db import _web

# B is consumed natively (echoed and run, with a tool effect) while an earlier completion waits behind it.
NATIVE_B = SCRIPT_UNFOLDED.split("print(json.dumps({'type':'result','subtype':'success','is_error':False,"
                                 "'session_id':'synthetic-session',"
                                 "'result':'native B answer'")[0] + r"""
import select
with open('transcript.jsonl', 'a') as log: log.write(json.dumps(second) + '\n')
with open('effects', 'a') as log: log.write('B\n')
print(json.dumps({'type':'assistant','message':{'content':[
    {'type':'tool_use','id':'b-write','name':'mcp__looper__looper_native_write','input':{}}]}}), flush=True)
pathlib.Path('native-running').touch()
while not pathlib.Path('finish-native').exists():
    if not select.select([sys.stdin], [], [], 0.01)[0]: continue
    item = json.loads(sys.stdin.readline())
    assert item['type'] == 'control_request'
    print(json.dumps({'type':'control_response','response':{'subtype':'success','request_id':item['request_id'],
          'response':{'cancelled':False}}}), flush=True)
    if item['request']['subtype'] == 'interrupt': break
print(json.dumps({'type':'result','subtype':'success','is_error':False,'session_id':'synthetic-session',
      'result':'native B answer','user_message_uuids':[second['uuid']]}), flush=True)
for line in sys.stdin:
    item = json.loads(line)
    assert item['type'] == 'user'
    with open('transcript.jsonl', 'a') as log: log.write(line)
    if 'second' in item['message']['content']:
        with open('effects', 'a') as log: log.write('B\n')
    print(json.dumps(dict(item, isReplay=True)), flush=True)
    print(json.dumps({'type':'result','subtype':'success','is_error':False,'session_id':'synthetic-session',
          'result':'later answer','user_message_uuids':[item['uuid']]}), flush=True)
"""


async def _waiting_completion(pool: Any, rig: Any, resident: Any, tmp_path: Path, monkeypatch: Any) -> tuple[Any, Any, Any]:
    """A runs, B is consumed natively, then a completion queues behind B and waits for it. Returns (A, B, event)."""
    writes: list[str] = []

    async def write(call: Any) -> dict[str, bool]:
        writes.append(call.turn.message_id)
        return {"written": True}

    ops = ManagerOps(Platform(bus=rig.bus, task_router=None), url="http://127.0.0.1:9",
                     tools=[Tool("looper_native_write", "Record a synthetic effect", {"type": "object"},
                                 Risk.WRITE, write)])
    ops._working_at = ops._clock()  # synthetic tools; no HTTP bridge to probe
    rig.manager.ops = ops
    project = await projects.create_project(name="synthetic", work_dir=str(tmp_path), pool=pool)
    await tasks.create_task(task_id="synthetic-completed", requirement="synthetic", project_id=project["id"],
                            title="Synthetic task", status="completed", work_dir=str(tmp_path), pool=pool)
    settling = asyncio.Event()
    settle = resident.settle_reserved_inputs

    async def observed_settlement(**kwargs: Any) -> None:
        if resident._output is not None and resident._output.queued:
            settling.set()
        await settle(**kwargs)

    monkeypatch.setattr(resident, "settle_reserved_inputs", observed_settlement)
    await rig.start()
    first, second = _web("first"), _web("second")
    await rig.bus.publish(first)
    await until(lambda: (tmp_path / "ready").exists() and resident._user_turn is not None
                and resident._user_turn.started)
    await rig.bus.publish(second)
    await until(lambda: (tmp_path / "got-second").exists())
    ended = MessageEnvelope.create(source=TASK_ROUTER_ADDRESS, target=MANAGER_ADDRESS,
                                   message_type=MessageType.GOAL_STATUS,
                                   payload={"task_id": "synthetic-completed", "status": "completed",
                                            "summary": "Synthetic result"})
    recorded = await completion_events.record_web_end("manager", ended, "web-chat-1", "Synthetic fallback")
    batch = uuid.uuid4()
    rows = await manager_events.claim("manager", "channel-web", "web-chat-1", batch)
    assert len(rows) == 1
    rig.manager._router.dispatch_completion(completion_events.wake(rig.manager.agent_address,
        completion_events.Target("manager", "channel-web", "web-chat-1")), rows, batch, None)
    (tmp_path / "go").touch()
    await until(lambda: (tmp_path / "native-running").exists())
    await asyncio.wait_for(settling.wait(), 5)
    return first, second, recorded


def _settings(monkeypatch: Any, *, stop: bool) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(chat_settings, "_stop_enabled", stop)
    monkeypatch.setattr(lanes_settings, "_enabled", False)
    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)
    monkeypatch.setattr(claude_cli, "RESERVED_INPUT_WAIT_SEC", 1, raising=False)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_restart_while_completion_waits_does_not_replay_consumed_followup(enabled, tmp_path):  # noqa: F811
    _settings(enabled, stop=False)

    async def test(pool):
        rig, resident, _ = _manager_rig(tmp_path, NATIVE_B)
        try:
            _, second, _ = await _waiting_completion(pool, rig, resident, tmp_path, enabled)
        finally:
            await rig.close()  # a restart while the completion waits for B's native turn
        assert (tmp_path / "effects").read_text().splitlines() == ["B"]
        rig2, _, _ = _manager_rig(tmp_path, "import pathlib\n" + SERVE_REST)
        await rig2.start()
        try:
            third = _web("third")  # positive control: this incarnation is serving, and replay came first
            await rig2.bus.publish(third)
            assert (await rig2.reply(third)).startswith("answer ")
            sent = (tmp_path / "later-inputs.jsonl").read_text()
            assert "third" in sent and "second" not in sent, sent
            assert (tmp_path / "transcript.jsonl").read_text().count("second") == 1
        finally:
            await rig2.close()

    run_db(test, enabled, timeout=90)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_restart_still_replays_a_followup_that_was_not_consumed(enabled, tmp_path):  # noqa: F811
    async def test(pool):
        bus = MessageBus(runtime_root=tmp_path)
        await bus.start()
        queued = _web("never consumed")
        await bus.publish(queued)  # journaled, not handled before the "crash"
        rig = _manager_rig(tmp_path, "import pathlib\n" + SERVE_REST)[0]
        await rig.start()
        try:
            assert (await rig.reply(queued)).startswith("answer ")
            assert "never consumed" in (tmp_path / "later-inputs.jsonl").read_text()
        finally:
            await rig.close()

    run_db(test, enabled, timeout=60)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_stopping_a_followup_that_waits_is_answered_stopped_without_an_error(enabled, tmp_path, caplog):  # noqa: F811
    _settings(enabled, stop=True)
    caplog.set_level(logging.INFO)

    async def test(pool):
        rig, resident, _ = _manager_rig(tmp_path, NATIVE_B)
        try:
            first, second, recorded = await _waiting_completion(pool, rig, resident, tmp_path, enabled)
            assert (await rig.manager.stop_turn(second.message_id, via="web")).name == "STOPPING"
            reply = await rig.reply(second, timeout=20)
            (tmp_path / "finish-native").touch()
            assert reply.startswith("已停止"), reply
            errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
            assert not [e for e in errors if "TurnStopped" in e or "error handling message" in e], errors
            stopped = [r for r in caplog.records if "stopped" in r.getMessage().lower() and "TurnStopped" in r.getMessage()]
            assert all(r.levelno < logging.ERROR for r in stopped)
            row = await pool.fetchrow("SELECT state FROM manager_events WHERE id=$1", recorded.row["id"])
            assert row["state"] == "fallback", dict(row)
        finally:
            (tmp_path / "finish-native").touch()
            await rig.close()

    run_db(test, enabled, timeout=90)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_hard_restart_after_confirmed_stop_does_not_replay_started_or_queued_inputs(enabled, tmp_path):  # noqa: F811
    """After stop_turn confirms, a fresh Manager on the same disk (no bus.shutdown) replays neither a started
    un-consumed parent, an un-consumed queued input, nor a consumed control."""
    _settings(enabled, stop=True)

    async def test(pool):
        # Part 1: started un-consumed parent + queued un-consumed child, stopped and hard-restarted without shutdown.
        dir_a = tmp_path / "unconsumed"
        dir_a.mkdir()
        rig_a, resident_a, _ = _manager_rig(dir_a, NATIVE_B)
        await rig_a.start()
        try:
            started = _web("started-unconsumed")
            await rig_a.bus.publish(started)
            await until(lambda: (dir_a / "ready").exists() and resident_a._user_turn is not None
                        and resident_a._user_turn.started)
            queued_a = _web("queued-unconsumed")
            await rig_a.bus.publish(queued_a)
            await until(lambda: rig_a.manager.turn_for(queued_a.message_id) is not None)
            assert (await rig_a.manager.stop_turn(started.message_id, via="web")).name == "STOPPING"
            if rig_a.manager.turn_for(queued_a.message_id) is not None:
                res = await rig_a.manager.stop_turn(queued_a.message_id, via="web")
                assert res.name in ("STOPPING", "ALREADY_STOPPING")
            # Hard restart directly from disk without calling rig_a.bus.shutdown() first.
            rig_a2, _, _ = _manager_rig(dir_a, "import pathlib\n" + SERVE_REST)
            await rig_a2.start()
            try:
                control = _web("fresh-after-restart-a")
                await rig_a2.bus.publish(control)
                assert (await rig_a2.reply(control)).startswith("answer ")
                sent = (dir_a / "later-inputs.jsonl").read_text()
                assert "fresh-after-restart-a" in sent
                assert "started-unconsumed" not in sent
                assert "queued-unconsumed" not in sent
            finally:
                await rig_a2.close()
        finally:
            (dir_a / "go").touch()
            (dir_a / "finish-native").touch()
            await rig_a.close()

        # Part 2: consumed control (second) + un-consumed queued follow-up, stopped and hard-restarted without shutdown.
        dir_b = tmp_path / "consumed"
        dir_b.mkdir()
        rig_b, resident_b, _ = _manager_rig(dir_b, NATIVE_B)
        try:
            _, second, _ = await _waiting_completion(pool, rig_b, resident_b, dir_b, enabled)
            queued_b = _web("queued-behind-consumed")
            await rig_b.bus.publish(queued_b)
            await until(lambda: rig_b.manager.turn_for(queued_b.message_id) is not None)
            assert (await rig_b.manager.stop_turn(second.message_id, via="web")).name == "STOPPING"
            assert (await rig_b.manager.stop_turn(queued_b.message_id, via="web")).name == "STOPPING"
            rig_b2, _, _ = _manager_rig(dir_b, "import pathlib\n" + SERVE_REST)
            await rig_b2.start()
            try:
                control = _web("fresh-after-restart-b")
                await rig_b2.bus.publish(control)
                assert (await rig_b2.reply(control)).startswith("answer ")
                sent = (dir_b / "later-inputs.jsonl").read_text()
                assert "fresh-after-restart-b" in sent
                assert "second" not in sent
                assert "queued-behind-consumed" not in sent
            finally:
                await rig_b2.close()
        finally:
            (dir_b / "finish-native").touch()
            await rig_b.close()

    run_db(test, enabled, timeout=90)
