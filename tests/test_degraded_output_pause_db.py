"""MUST-TEST: every event a child writes while the lease is degraded is stored after recovery, in order.

The child keeps writing numbered events for the whole degraded period; the consumer is the production path
(``iter_lines`` into ``ClaudeRunRecorder.persist``, which logs and drops a failed write). While degraded the pool's
writes are refused (as ``connection.set_read_only`` does for the real pool). The 120 s case runs only when selected
with ``-k degraded_120`` (the review pool does that); the short one always runs.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time

import pytest

from looper.agents import claude_cli, control_plane as control, output_gate, proc_tree
from looper.db import connection, llm_records
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

_CHILD = """
import json, sys, time
end = time.time() + float(sys.argv[1])
n = 0
while time.time() < end:
    n += 1
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"event-{n}"}]}}),
          flush=True)
    time.sleep(0.02)
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "last"}]}}), flush=True)
"""


def _scenario(monkeypatch, tmp_path, degraded_seconds: float, *, pause: bool = True):
    async def check(pool):
        monkeypatch.setattr(proc_tree, "_lease_uncertain", False)
        monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
        monkeypatch.setattr(connection, "_read_only", False)
        output_gate.reset()
        if not pause:  # the mutation: the old behaviour, with no pause
            monkeypatch.setattr(output_gate, "pause", lambda: None)
        real_append = llm_records.append_events

        async def append(record_id, events, **kwargs):
            if connection._read_only:  # what the real pool does to a transaction while degraded
                raise RuntimeError("cannot execute INSERT in a read-only transaction")
            await real_append(record_id, events, pool=pool, **kwargs)

        monkeypatch.setattr(llm_records, "append_events", append)
        recorder = claude_cli.ClaudeRunRecorder(agent_id="worker-degraded", task_id=None, command=["claude"],
                                                cwd=str(tmp_path), input_text="synthetic")
        await recorder.start()

        # The lease: its lock connection does not answer for ``degraded_seconds``, then answers held=True.
        slow_until = [0.0]
        stalled = asyncio.Event()

        async def fetchval(*args):
            if time.monotonic() < slow_until[0]:
                stalled.set()
                await asyncio.sleep(3600)
            return True

        from unittest.mock import AsyncMock, Mock
        conn = Mock(fetchval=fetchval, close=AsyncMock(), is_closed=Mock(return_value=False),
                    get_server_pid=Mock(return_value=4242))
        monkeypatch.setattr(control, "HEALTH_INTERVAL_SECONDS", 0.05)
        monkeypatch.setattr(control, "RECHECK_INTERVAL_SECONDS", 0.5)
        monkeypatch.setattr(control, "HEALTH_TIMEOUT_SECONDS", 0.5)
        monkeypatch.setattr(control, "RECHECK_TIMEOUT_SECONDS", 1.0)
        monkeypatch.setattr(control, "MAX_UNCERTAIN_SECONDS", degraded_seconds + 3600)
        monkeypatch.setattr(control, "RECHECK_WINDOW_SECONDS", degraded_seconds + 3600)
        reasons: list[str] = []
        lease = control.ControlPlaneLease(conn, reasons.append)

        child = await asyncio.create_subprocess_exec(sys.executable, "-c", _CHILD, str(degraded_seconds + 4),
                                                     stdout=asyncio.subprocess.PIPE)
        sent_by_child: list[str] = []

        async def consume():
            async for raw in claude_cli.iter_lines(child.stdout):
                event = json.loads(raw)
                sent_by_child.append(event["message"]["content"][0]["text"])
                await recorder.persist(event)

        consumer = asyncio.create_task(consume())
        await asyncio.sleep(1.0)  # healthy: some events are stored before the degradation
        slow_until[0] = time.monotonic() + degraded_seconds
        lease._health_task = asyncio.create_task(lease._health())
        await asyncio.wait_for(stalled.wait(), 30)
        await asyncio.sleep(0.5)
        assert lease.state is control.LeaseState.UNCERTAIN
        await asyncio.wait_for(consumer, degraded_seconds + 60)
        await child.wait()
        await asyncio.wait_for(_until_held(lease), 30)
        await lease.release()

        rows = await pool.fetch("SELECT event FROM llm_record_events WHERE record_id = $1 ORDER BY seq",
                                recorder.record_id)
        stored = [json.loads(row["event"]) if isinstance(row["event"], str) else row["event"] for row in rows]
        texts = [event["message"]["content"][0]["text"] for event in stored]
        assert len(sent_by_child) > degraded_seconds * 5  # the child kept writing through the degraded period (it blocks once the pipe is full)
        assert texts == sent_by_child, f"stored {len(texts)} of {len(sent_by_child)} events"
        assert output_gate.paused_seconds() >= degraded_seconds * 0.8

    try:
        run_db(check, monkeypatch, timeout=degraded_seconds + 120)
    finally:
        output_gate.reset()
        connection.set_read_only(False)


async def _until_held(lease):
    while lease.state is not control.LeaseState.HELD:
        await asyncio.sleep(0.05)


def test_events_written_during_a_short_degraded_period_are_all_stored_in_order(monkeypatch, tmp_path):
    _scenario(monkeypatch, tmp_path, 8.0)


def test_events_written_during_a_short_degraded_period_are_dropped_without_the_pause(monkeypatch, tmp_path):
    with pytest.raises(AssertionError, match="stored"):
        _scenario(monkeypatch, tmp_path, 8.0, pause=False)


def test_degraded_120_events_written_during_a_two_minute_degraded_period_are_all_stored_in_order(
        request, monkeypatch, tmp_path):
    if "degraded_120" not in (request.config.getoption("keyword") or ""):
        pytest.skip("the 120 s case runs only when selected with -k degraded_120")
    _scenario(monkeypatch, tmp_path, 120.0)
