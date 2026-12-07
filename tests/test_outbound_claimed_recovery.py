"""A claimed outbox row that has not reached the platform is sent once, or stays visible.

State 2 and missing stops 3 and 4 of the outbound stop table. The table in
``docs/architecture/outbound-claimed-recovery.md`` is what this file checks.
Cells 3 and 4 are those missing stops, not states 3 and 4.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from tests.db_support import run_db

DOC = Path(__file__).resolve().parents[1] / "docs" / "architecture" / "outbound-claimed-recovery.md"
_TEST_ID = re.compile(r"^`(?P<name>test_[a-z0-9_]+)`$")
_RULE_CELL = re.compile(r"^:?-+:?$")
_STATES = {"2", "3", "4"}
_STOPS = {"G", "C", "K"}
_OWNED = {(cell, stop) for cell in _STATES for stop in _STOPS}


def _cells_table(text: str) -> list[str]:
    """Lines of the Cells table only, from its header through the line that ends it.

    A later heading, a blank line or prose ends the table. Other sections are not read.
    """
    lines = text.splitlines()
    start = next((index for index, line in enumerate(lines) if line.strip() == "## Cells"), None)
    assert start is not None, "row '## Cells' is missing"
    table = []
    for line in lines[start + 1:]:
        stripped = line.strip()
        if stripped.startswith("#"):
            break
        if not stripped.startswith("|"):
            if table:
                break
            continue
        table.append(stripped)
    assert table, "row '## Cells' has no table"
    return table


def _row_cells(line: str) -> list[str]:
    return [part.strip() for part in line.strip().strip("|").split("|")]


def _declarations(text: str) -> list[tuple[str, list[str]]]:
    """Every data row of the Cells table, as ``(line, cells)``.

    The header and the rule row are not declarations. A short row, an unknown
    stop and a state outside 2, 3 and 4 stay in this list. Skipping them here
    used to leave the table test green. No mapping is built.
    """
    table = _cells_table(text)
    header = _row_cells(table[0])
    assert header == ["Cell", "Stop", "Evidence"], f"row {table[0]!r} is not the Cells header"
    rows = []
    for line in table[1:]:
        cells = _row_cells(line)
        if len(cells) == 3 and all(_RULE_CELL.fullmatch(cell) for cell in cells):
            continue
        rows.append((line, cells))
    return rows


def test_stop_table_names_a_collected_test_or_a_known_limit():
    """Every Cells-table row names a collected test, or a kill has a written limit."""
    text = DOC.read_text(encoding="utf-8")
    rows = []
    for line, cells in _declarations(text):
        assert len(cells) == 3, f"row {line!r} needs three columns"
        cell, stop, evidence = cells
        assert cell and stop, f"row {line!r} needs both coordinates"
        assert cell in _STATES, f"row {line!r} has state {cell} outside 2, 3, 4"
        assert stop in _STOPS, f"row {line!r} has unknown stop {stop}"
        rows.append((cell, stop, evidence, line))
    keys = [(cell, stop) for cell, stop, _evidence, _line in rows]
    duplicates = [line for cell, stop, _evidence, line in rows if keys.count((cell, stop)) > 1]
    assert not duplicates, f"duplicate row {duplicates}"
    found = {(cell, stop): evidence for cell, stop, evidence, _line in rows}
    assert set(found) == _OWNED, sorted(set(found) ^ _OWNED)
    assert "see #2199" in text and "see #2200" in text
    required = []
    for (cell, stop), evidence in sorted(found.items()):
        match = _TEST_ID.match(evidence)
        if stop in {"G", "C"}:
            assert match, f"row {cell} {stop} needs its own test id"
            required.append((cell, stop, match.group("name")))
        elif match:
            required.append((cell, stop, match.group("name")))
        else:
            assert evidence.startswith("known-limit: ") and len(evidence) > len("known-limit: ") + 40, (
                f"row {cell} {stop} needs a test id or a known-limit reason")
    root = DOC.parents[2]
    # A shard run sets LOOPER_TEST_SHARD. The nested collection must not inherit it, or this
    # file is reassigned and every test is deselected.
    env = os.environ.copy()
    for key in ("LOOPER_TEST_SHARD", "LOOPER_TEST_SHARD_BY", "PYTEST_XDIST_WORKER",
                "PYTEST_XDIST_WORKER_COUNT", "PYTEST_XDIST_TESTRUNUID"):
        env.pop(key, None)
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:xdist",
         "tests/test_outbound_claimed_recovery.py"],
        cwd=root, capture_output=True, text=True, timeout=120, check=False, env=env)
    assert collected.returncode == 0, collected.stderr[-2000:]
    names = set()
    for line in collected.stdout.splitlines():
        if "::" not in line:
            continue
        names.add(line.strip().split("::")[-1].split("[")[0])
    missing = [
        f"row {cell} {stop} names uncollected {name}"
        for cell, stop, name in required if name not in names]
    assert not missing, missing


def _clock():
    # Stay ahead of the database clock, including schema setup before the send.
    return lambda: datetime.now(timezone.utc) + timedelta(seconds=2)


def _box(transport, protocol):
    from looper.agents.channels import outbound

    return outbound.Outbox("stage2", transport, outbound.Gateway("stage2"), protocol=protocol, clock=_clock())


class _Transport:
    def __init__(self):
        self.calls = []

    async def send(self, **kwargs):
        self.calls.append(kwargs)
        return "om-1"


def _pause_after(monkeypatch, module, name):
    original = getattr(module, name)
    entered, release = asyncio.Event(), asyncio.Event()

    async def wrapped(*args, **kwargs):
        result = await original(*args, **kwargs)
        if not entered.is_set():
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(module, name, wrapped)
    return entered, release


def _pause_before_write(monkeypatch, gateway):
    original = gateway.write
    entered, release = asyncio.Event(), asyncio.Event()

    async def wrapped(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(gateway, "write", wrapped)
    return entered, release


async def _until_entered(task, entered):
    started = asyncio.create_task(entered.wait())
    done, _pending = await asyncio.wait({task, started}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
    if not entered.is_set():
        started.cancel()
        if task in done:
            task.result()
    assert entered.is_set()


async def _only_row(pool):
    rows = await pool.fetch("SELECT id FROM channel_outbox WHERE channel_id='stage2'")
    assert len(rows) == 1
    return rows[0]["id"]


async def _finish(task, box, release, *extra):
    release.set()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    await box.stop()
    for other in extra:
        if other is not None:
            await other.stop()


def _pause_before(monkeypatch, module, name):
    original = getattr(module, name)
    entered, release = asyncio.Event(), asyncio.Event()

    async def wrapped(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapped)
    return entered, release


# Kept alive so a dropped outbox is not closed or cancelled when the test ends.
_ABANDONED: list = []


def _release_killed_connections(pool):
    """A suspended kill still owns any connection it had checked out.

    ``Pool.close`` waits for that connection. Ending it here does not run the
    delivery handler, and the next test opens its own pool.
    """
    pool.terminate()


def _abandon_outbox(box):
    """Drop a live outbox the way a process kill would.

    ``stop`` and ``cancel`` run handlers that release a claim. A kill does not.
    The tasks are unscheduled and left suspended, so those handlers never run
    and the database stays at the blocked checkpoint.
    """
    from asyncio import tasks as asyncio_tasks

    pending = []
    if box._recovery_task is not None:
        pending.append(box._recovery_task)
    if box._task is not None:
        pending.append(box._task)
    pending.extend(box._workers)
    for task in pending:
        if task.done():
            continue
        waiter = task._fut_waiter
        if waiter is not None and not waiter.done():
            for callback, _context in list(waiter._callbacks or []):
                waiter.remove_done_callback(callback)
        task._log_destroy_pending = False
        asyncio_tasks._unregister_task(task)
        _ABANDONED.append(task)
    box.gateway._outbox_wakes.discard(box._wake)
    box._task = None
    box._recovery_task = None
    box._workers.clear()
    box._waiters.clear()


async def _row_id(pool, key, channel="stage2"):
    rows = await pool.fetch(
        "SELECT id FROM channel_outbox WHERE channel_id=$1 AND idempotency_key=$2", channel, key)
    assert len(rows) == 1
    return rows[0]["id"]


def _payload(calls):
    """Chat, body and idempotency key. A send to the wrong chat must not match."""
    return [(call.get("chat_id"), call.get("text"), call.get("idempotency_key")) for call in calls]


def test_state2_graceful_stop_sends_the_claimed_body_once(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        entered, release = _pause_after(monkeypatch, db, "mark_sending")
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        restarted = None
        task = asyncio.create_task(box.send("send", "chat", {"text": "hello"}, None, "s2-g", "answer"))
        try:
            await _until_entered(task, entered)
            row_id = await _only_row(pool)
            claimed = await db.get(row_id)
            assert claimed["state"] == "sending" and claimed["first_possible_at"] is None
            assert transport.calls == []
            await box.stop()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert (await db.get(row_id))["state"] == "sending"
            assert transport.calls == []
            restarted = _box(transport, outbound.OutboundProtocol.TELEGRAM)
            receipt = await asyncio.wait_for(restarted.send(
                "send", "chat", {"text": "hello"}, None, "s2-g", "answer"), 5)
            assert receipt.success and receipt.external_ids == ("om-1",)
            assert _payload(transport.calls) == [("chat", "hello", "s2-g")]
            replay = await asyncio.wait_for(restarted.send(
                "send", "chat", {"text": "hello"}, None, "s2-g", "answer"), 5)
            assert replay.success and _payload(transport.calls) == [("chat", "hello", "s2-g")]
            assert (await db.get(row_id))["state"] == "sent"
        finally:
            await _finish(task, box, release, restarted)

    run_db(check, monkeypatch, timeout=8)


def test_state2_cancel_sends_the_claimed_body_once(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        entered, release = _pause_before_write(monkeypatch, box.gateway)
        task = asyncio.create_task(box.send("send", "chat", {"text": "hello"}, None, "s2-c", "answer"))
        try:
            await _until_entered(task, entered)
            row_id = await _only_row(pool)
            assert (await db.get(row_id))["first_possible_at"] is None
            assert len(box._workers) == 1 and box._task is not None and not box._task.done()
            worker = next(iter(box._workers))
            worker.cancel()
            await asyncio.wait({worker}, timeout=2)
            assert worker.done()
            assert not box._task.done()
            released = await db.get(row_id)
            assert released["state"] == "pending" and released["first_possible_at"] is None
            assert released["attempts"] == 0 and released["claim_token"] is None
            release.set()
            receipt = await asyncio.wait_for(task, 5)
            assert receipt.success and receipt.external_ids == ("om-1",)
            assert _payload(transport.calls) == [("chat", "hello", "s2-c")]
            assert (await db.get(row_id))["state"] == "sent"
        finally:
            await _finish(task, box, release)

    run_db(check, monkeypatch, timeout=8)


def test_state2_kill_sends_once_when_no_attempt_was_stored(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        entered, release = _pause_after(monkeypatch, db, "mark_sending")
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        fresh = None
        task = asyncio.create_task(box.send("send", "chat", {"text": "hello"}, None, "s2-k", "answer"))
        try:
            await _until_entered(task, entered)
            row_id = await _only_row(pool)
            claimed = await db.get(row_id)
            assert claimed["state"] == "sending" and claimed["first_possible_at"] is None
            assert claimed["attempts"] == 1 and transport.calls == []
            assert box._task is not None and not box._task.done() and not box._workers
            _abandon_outbox(box)
            await asyncio.sleep(0)
            left = await db.get(row_id)
            assert left["state"] == "sending" and left["first_possible_at"] is None
            assert left["attempts"] == 1 and transport.calls == []
            fresh = _box(transport, outbound.OutboundProtocol.TELEGRAM)
            receipt = await asyncio.wait_for(fresh.send(
                "send", "chat", {"text": "hello"}, None, "s2-k", "answer"), 5)
            assert receipt.success and receipt.external_ids == ("om-1",)
            assert _payload(transport.calls) == [("chat", "hello", "s2-k")]
            replay = await asyncio.wait_for(fresh.send(
                "send", "chat", {"text": "hello"}, None, "s2-k", "answer"), 5)
            assert replay.success and _payload(transport.calls) == [("chat", "hello", "s2-k")]
            assert (await db.get(row_id))["state"] == "sent"
        finally:
            release.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if fresh is not None:
                await fresh.stop()
            _release_killed_connections(pool)

    run_db(check, monkeypatch, timeout=8)


def test_stop3_graceful_stop_returns_the_claim_and_sends_once(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        entered, release = _pause_after(monkeypatch, db, "mark_sending")
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        restarted = None
        task = asyncio.create_task(box.send("send", "chat", {"text": "hello"}, None, "s3-g", "answer"))
        try:
            await _until_entered(task, entered)
            row_id = await _only_row(pool)
            await box.stop()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            held = await db.get(row_id)
            assert held["state"] == "sending" and held["first_possible_at"] is None
            assert held["attempts"] == 1 and held["claim_token"] is not None
            gate, open_gate = _pause_before(monkeypatch, db, "next_due")
            restarted = _box(transport, outbound.OutboundProtocol.TELEGRAM)
            await restarted.start()
            async with asyncio.timeout(2):
                await gate.wait()
            recovered = await db.get(row_id)
            assert recovered["state"] == "pending" and recovered["first_possible_at"] is None
            assert recovered["attempts"] == 0 and recovered["claim_token"] is None
            assert recovered["terminal_at"] is None
            assert transport.calls == []
            open_gate.set()
            receipt = await asyncio.wait_for(restarted.send(
                "send", "chat", {"text": "hello"}, None, "s3-g", "answer"), 5)
            assert receipt.success and _payload(transport.calls) == [("chat", "hello", "s3-g")]
            sent = await db.get(row_id)
            assert sent["state"] == "sent" and sent["attempts"] == 1
        finally:
            await _finish(task, box, release, restarted)

    run_db(check, monkeypatch, timeout=8)


def test_stop3_cancel_returns_the_claim_and_sends_once(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        entered, release = _pause_before_write(monkeypatch, box.gateway)
        task = asyncio.create_task(box.send("send", "chat", {"text": "hello"}, None, "s3-c", "answer"))
        try:
            await _until_entered(task, entered)
            row_id = await _only_row(pool)
            worker = next(iter(box._workers))
            worker.cancel()
            await asyncio.wait({worker}, timeout=2)
            assert worker.done() and not box._task.done()
            released = await db.get(row_id)
            assert released["state"] == "pending" and released["first_possible_at"] is None
            assert released["attempts"] == 0 and released["claim_token"] is None
            release.set()
            receipt = await asyncio.wait_for(task, 5)
            assert receipt.success and _payload(transport.calls) == [("chat", "hello", "s3-c")]
            sent = await db.get(row_id)
            assert sent["state"] == "sent" and sent["attempts"] == 1
        finally:
            await _finish(task, box, release)

    run_db(check, monkeypatch, timeout=8)


def test_stop3_kill_returns_an_unattempted_claim_to_pending(monkeypatch):
    """The crashed claim comes from a worker blocked before the timestamp, not from a helper."""
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        sent = await db.insert_or_get(dict(
            channel_id="stage2", idempotency_key="kept-sent", kind="send", chat="other",
            body={"text": "sent"}, source="answer"))
        await db.mark_sent(sent["id"], "om-sent")
        failed = await db.insert_or_get(dict(
            channel_id="stage2", idempotency_key="kept-failed", kind="send", chat="failed",
            body={"text": "failed"}, source="answer"))
        await db.mark_failed(failed["id"], "rejected", "refused")
        fresh = await db.insert_or_get(dict(
            channel_id="stage2", idempotency_key="kept-fresh", kind="send", chat="fresh",
            body={"text": "fresh"}, source="answer"))
        now = _clock()()
        await pool.execute("UPDATE channel_outbox SET next_attempt_at=$1 WHERE id=$2",
                           now + timedelta(days=1), fresh["id"])
        other = await db.insert_or_get(dict(
            channel_id="other", idempotency_key="other-claim", kind="send", chat="chat",
            body={"text": "other"}, source="answer"))
        await db.mark_sending(other["id"])
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        entered, release = _pause_before_write(monkeypatch, box.gateway)
        restarted = None
        open_gate = None
        task = asyncio.create_task(box.send(
            "send", "claimed", {"text": "hello"}, None, "s3-k", "answer"))
        try:
            await _until_entered(task, entered)
            row_id = await _row_id(pool, "s3-k")
            claimed = await db.get(row_id)
            assert claimed["state"] == "sending" and claimed["first_possible_at"] is None
            assert claimed["attempts"] == 1 and transport.calls == []
            assert box._workers and box._task is not None and not box._task.done()
            _abandon_outbox(box)
            await asyncio.sleep(0)
            left = await db.get(row_id)
            assert left["state"] == "sending" and left["first_possible_at"] is None
            assert left["attempts"] == 1
            gate, open_gate = _pause_before(monkeypatch, db, "next_due")
            restarted = _box(transport, outbound.OutboundProtocol.TELEGRAM)
            await restarted.start()
            async with asyncio.timeout(2):
                await gate.wait()
            recovered = await db.get(row_id)
            assert recovered["state"] == "pending" and recovered["first_possible_at"] is None
            assert recovered["attempts"] == 0 and recovered["claim_token"] is None
            assert recovered["terminal_at"] is None
            assert (await db.get(sent["id"]))["state"] == "sent"
            assert (await db.get(failed["id"]))["state"] == "failed"
            assert (await db.get(fresh["id"]))["state"] == "pending"
            assert (await db.get(fresh["id"]))["error"] is None
            assert (await db.get(other["id"]))["state"] == "sending"
            assert transport.calls == []
            open_gate.set()
            receipt = await asyncio.wait_for(restarted.send(
                "send", "claimed", {"text": "hello"}, None, "s3-k", "answer"), 5)
            assert receipt.success and _payload(transport.calls) == [("claimed", "hello", "s3-k")]
            assert (await db.get(row_id))["state"] == "sent"
            assert (await db.get(fresh["id"]))["state"] == "pending"
            assert (await db.get(other["id"]))["state"] == "sending"
        finally:
            if open_gate is not None:
                open_gate.set()
            release.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if restarted is not None:
                await restarted.stop()
            _release_killed_connections(pool)

    run_db(check, monkeypatch, timeout=8)


def test_stop4_graceful_stop_sends_once_before_the_platform(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        entered, release = _pause_after(monkeypatch, db, "mark_attempted")
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        restarted = None
        task = asyncio.create_task(box.send("send", "chat", {"text": "hello"}, None, "s4-g", "answer"))
        try:
            await _until_entered(task, entered)
            row_id = await _only_row(pool)
            stamped = await db.get(row_id)
            assert stamped["state"] == "sending" and stamped["first_possible_at"] is not None
            assert transport.calls == []
            await box.stop()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            released = await db.get(row_id)
            assert released["state"] == "pending" and released["first_possible_at"] is None
            assert released["attempts"] == 0 and released["terminal_at"] is None
            assert transport.calls == []
            restarted = _box(transport, outbound.OutboundProtocol.TELEGRAM)
            receipt = await asyncio.wait_for(restarted.send(
                "send", "chat", {"text": "hello"}, None, "s4-g", "answer"), 5)
            assert receipt.success and _payload(transport.calls) == [("chat", "hello", "s4-g")]
            assert (await db.get(row_id))["state"] == "sent"
        finally:
            await _finish(task, box, release, restarted)

    run_db(check, monkeypatch, timeout=8)


def test_stop4_cancel_sends_once_before_the_platform(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        entered, release = _pause_after(monkeypatch, db, "mark_attempted")
        mark_sending = db.mark_sending

        async def claim_after_release_check(*args, **kwargs):
            # Hold the next claim so the scanner cannot overwrite pending before we read it.
            if entered.is_set():
                await release.wait()
            return await mark_sending(*args, **kwargs)

        monkeypatch.setattr(db, "mark_sending", claim_after_release_check)
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        task = asyncio.create_task(box.send("send", "chat", {"text": "hello"}, None, "s4-c", "answer"))
        try:
            await _until_entered(task, entered)
            row_id = await _only_row(pool)
            assert (await db.get(row_id))["first_possible_at"] is not None
            worker = next(iter(box._workers))
            worker.cancel()
            await asyncio.wait({worker}, timeout=2)
            assert worker.cancelled() and not box._task.done()
            released = await db.get(row_id)
            assert released["state"] == "pending" and released["first_possible_at"] is None
            assert released["attempts"] == 0
            release.set()
            receipt = await asyncio.wait_for(task, 5)
            assert receipt.success and _payload(transport.calls) == [("chat", "hello", "s4-c")]
            assert (await db.get(row_id))["state"] == "sent"
        finally:
            await _finish(task, box, release)

    run_db(check, monkeypatch, timeout=8)


def test_stop4_kill_is_uncertain_for_telegram_and_keyed_for_lark(monkeypatch):
    """Each stamped row is a worker blocked after the timestamp, then dropped without its handlers."""
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        async def kill_at_stamp(*, channel, protocol, chat, text, key, clock):
            entered, release = _pause_after(monkeypatch, db, "mark_attempted")
            transport = _Transport()
            box = outbound.Outbox(channel, transport, outbound.Gateway(channel),
                                  protocol=protocol, clock=clock)
            sender = asyncio.create_task(box.send("send", chat, {"text": text}, None, key, "answer"))
            try:
                await _until_entered(sender, entered)
                row_id = await _row_id(pool, key, channel)
                stamped = await db.get(row_id)
                assert stamped["state"] == "sending" and stamped["first_possible_at"] is not None
                assert transport.calls == []
                assert box._workers and box._task is not None and not box._task.done()
                _abandon_outbox(box)
                await asyncio.sleep(0)
                left = await db.get(row_id)
                assert left["state"] == "sending"
                assert left["first_possible_at"] == stamped["first_possible_at"]
                return row_id, transport
            finally:
                release.set()
                sender.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sender

        def ahead(seconds):
            base = _clock()
            return lambda: base() + timedelta(seconds=seconds)

        telegram_id, tg_transport = await kill_at_stamp(
            channel="stage2", protocol=outbound.OutboundProtocol.TELEGRAM,
            chat="tg", text="maybe", key="s4-tg", clock=_clock())
        lark_id, lk_transport = await kill_at_stamp(
            channel="lark-in", protocol=outbound.OutboundProtocol.LARK,
            chat="lk", text="keyed", key="s4-lark", clock=_clock())
        # The worker stamps with the present clock. The restart clock is one
        # second past the key window, which is how a later process start sees it.
        expired_id, old_transport = await kill_at_stamp(
            channel="lark-out", protocol=outbound.OutboundProtocol.LARK,
            chat="old", text="old", key="s4-old", clock=_clock())
        fresh = await db.insert_or_get(dict(
            channel_id="stage2", idempotency_key="s4-fresh", kind="send", chat="fresh",
            body={"text": "fresh"}, source="answer"))
        await pool.execute("UPDATE channel_outbox SET next_attempt_at=$1 WHERE id=$2",
                           _clock()() + timedelta(days=1), fresh["id"])
        tg = outbound.Outbox("stage2", tg_transport, outbound.Gateway("stage2"),
                             protocol=outbound.OutboundProtocol.TELEGRAM, clock=_clock())
        lk = outbound.Outbox("lark-in", lk_transport, outbound.Gateway("lark-in"),
                             protocol=outbound.OutboundProtocol.LARK, clock=_clock())
        old = outbound.Outbox("lark-out", old_transport, outbound.Gateway("lark-out"),
                              protocol=outbound.OutboundProtocol.LARK,
                              clock=ahead(outbound.KEYED_DEDUPE_WINDOW + 1))
        try:
            await tg.start()
            uncertain = await db.get(telegram_id)
            assert uncertain["state"] == "uncertain" and uncertain["terminal_at"] is not None
            assert uncertain["error_class"] == "unknown" and uncertain["error"] == "interrupted while sending"
            assert uncertain["first_possible_at"] is not None
            counts = await db.metric_counts(uncertain["terminal_at"])
            assert counts["stage2"]["uncertain_24h"] >= 1
            receipt = await asyncio.wait_for(tg.send(
                "send", "tg", {"text": "maybe"}, None, "s4-tg", "answer"), 5)
            assert not receipt.success and receipt.result == outbound.PostOutcome.UNKNOWN
            assert tg_transport.calls == []
            assert (await db.get(fresh["id"]))["state"] == "pending"
            await lk.start()

            async def lark_once():
                while len(lk_transport.calls) < 1 and (await db.get(lark_id))["state"] != "sent":
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(lark_once(), 5)
            assert _payload(lk_transport.calls) == [("lk", "keyed", "s4-lark")]
            again = await asyncio.wait_for(lk.send(
                "send", "lk", {"text": "keyed"}, None, "s4-lark", "answer"), 5)
            assert again.success and _payload(lk_transport.calls) == [("lk", "keyed", "s4-lark")]
            await old.start()
            aged = await db.get(expired_id)
            assert aged["state"] == "uncertain" and aged["terminal_at"] is not None
            assert aged["error"] == "interrupted while sending"
            missed = await asyncio.wait_for(old.send(
                "send", "old", {"text": "old"}, None, "s4-old", "answer"), 5)
            assert not missed.success and old_transport.calls == []
        finally:
            await tg.stop()
            await lk.stop()
            await old.stop()
            _release_killed_connections(pool)

    run_db(check, monkeypatch, timeout=12)


def test_cancel_keeps_a_timestamp_from_an_earlier_attempt(monkeypatch):
    """A cancel before this call must not erase a timestamp a previous attempt already stored."""
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        row = await db.insert_or_get(dict(
            channel_id="stage2", idempotency_key="older", kind="send", chat="chat",
            body={"text": "keyed"}, source="answer"))
        await db.mark_sending(row["id"])
        stamped = _clock()()
        await db.mark_attempted(row["id"], stamped)
        await db.retry_later(row["id"], _clock()(), "transient", "again")
        assert (await db.get(row["id"]))["first_possible_at"] == stamped
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.LARK)
        entered, release = _pause_before_write(monkeypatch, box.gateway)
        task = asyncio.create_task(box.send("send", "chat", {"text": "keyed"}, None, "older", "answer"))
        try:
            await _until_entered(task, entered)
            assert (await db.get(row["id"]))["first_possible_at"] == stamped
            worker = next(iter(box._workers))
            worker.cancel()
            await asyncio.wait({worker}, timeout=2)
            kept = await db.get(row["id"])
            assert kept["state"] == "pending" and kept["first_possible_at"] == stamped
            release.set()
            receipt = await asyncio.wait_for(task, 5)
            assert receipt.success and _payload(transport.calls) == [("chat", "keyed", "older")]
            assert (await db.get(row["id"]))["first_possible_at"] == stamped
        finally:
            await _finish(task, box, release)

    run_db(check, monkeypatch, timeout=8)


@pytest.mark.parametrize("release_fails", [False, True])
def test_a_cancel_before_the_worker_starts_sends_and_unblocks_the_chat(monkeypatch, release_fails):
    """A committed claim whose delivery task is cancelled before it runs must not stay sending.

    The scanner is still up. It releases that claim and sends the row, then the same chat's
    next row. Cancelling inside ``_deliver`` cannot see this boundary: the coroutine never starts.
    """
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        original_create_task = asyncio.create_task
        cancelled = asyncio.Event()

        def create_task(coro, *args, **kwargs):
            task = original_create_task(coro, *args, **kwargs)
            if coro.cr_code is outbound.Outbox._deliver.__code__ and not cancelled.is_set():
                task.cancel()
                task.add_done_callback(lambda _task: cancelled.set())
            return task

        original_release = db.release_before_transport
        release_calls = 0

        async def release_claim(*args, **kwargs):
            nonlocal release_calls
            release_calls += 1
            if release_fails and release_calls == 1:
                raise ConnectionError("release failed")
            return await original_release(*args, **kwargs)

        monkeypatch.setattr(db, "release_before_transport", release_claim)
        monkeypatch.setattr(asyncio, "create_task", create_task)
        try:
            async with asyncio.timeout(5):
                receipt = await box.send(
                    "send", "destination", {"text": "hello"}, None, "before-start", "answer")
            assert release_calls == (2 if release_fails else 1)
            assert cancelled.is_set()
            assert box._task is not None and not box._task.done()
            row = await db.get(await _only_row(pool))
            assert receipt.success and receipt.external_ids == ("om-1",)
            assert row["state"] == "sent"
            assert _payload(transport.calls) == [("destination", "hello", "before-start")]
            nxt = await asyncio.wait_for(box.send(
                "send", "destination", {"text": "next"}, None, "before-start-next", "answer"), 5)
            assert nxt.success and nxt.external_ids == ("om-1",)
            assert _payload(transport.calls) == [
                ("destination", "hello", "before-start"),
                ("destination", "next", "before-start-next"),
            ]
        finally:
            await box.stop()

    run_db(check, monkeypatch, timeout=8)


def test_a_cancel_after_the_platform_accepts_keeps_the_attempt(monkeypatch):
    """A cancel after the transport has accepted the call must not release a possible delivery."""
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        accepted = asyncio.Event()

        class Transport(_Transport):
            async def send(self, **kwargs):
                self.calls.append(kwargs)
                accepted.set()
                await asyncio.Event().wait()

        transport = Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        submission = asyncio.create_task(
            box.send("send", "destination", {"text": "hello"}, None, "accepted", "answer"))
        try:
            async with asyncio.timeout(2):
                await accepted.wait()
            await box.stop()
            await asyncio.gather(submission, return_exceptions=True)
            row = await db.get(await _only_row(pool))
            assert row["state"] == "sending" and row["first_possible_at"] is not None
            restarted = _box(transport, outbound.OutboundProtocol.TELEGRAM)
            try:
                await restarted.start()
                receipt = await restarted.send(
                    "send", "destination", {"text": "hello"}, None, "accepted", "answer")
                assert receipt.result is outbound.PostOutcome.UNKNOWN
                assert _payload(transport.calls) == [("destination", "hello", "accepted")]
            finally:
                await restarted.stop()
        finally:
            await box.stop()
            submission.cancel()
            await asyncio.gather(submission, return_exceptions=True)

    run_db(check, monkeypatch, timeout=8)


def test_lark_key_window_boundary_is_one_hour(monkeypatch):
    """A fixed clock: 3599s is still inside the Lark key window; 3600s and 3601s are not."""
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        made = []
        for age in (3599, 3600, 3601):
            row = await db.insert_or_get(dict(
                channel_id="boundary", idempotency_key=str(age), kind="send", chat=f"target-{age}",
                body={"text": "hello"}, source="answer"))
            assert await db.mark_sending(row["id"])
            assert await db.mark_attempted(row["id"], now - timedelta(seconds=age)) == now - timedelta(seconds=age)
            made.append(row["id"])
        await db.recover("boundary", now, outbound.KEYED_DEDUPE_WINDOW)
        states = [(await db.get(row_id))["state"] for row_id in made]
        assert states == ["pending", "uncertain", "uncertain"]
        inside = await db.get(made[0])
        assert inside["terminal_at"] is None and inside["first_possible_at"] == now - timedelta(seconds=3599)
        outside = await db.get(made[1])
        assert outside["terminal_at"] == now and outside["error"] == "interrupted while sending"

    run_db(check, monkeypatch, timeout=8)


def _submit(box, key):
    return box.send("send", "chat", {"text": key}, None, key, "answer")


@pytest.mark.parametrize("protocol", ["lark", "telegram"])
def test_cancel_retries_failed_release_without_restarting(monkeypatch, protocol):
    import asyncpg

    from looper.db import channel_outbox as db

    async def check(pool):
        stamp, resume_stamp = _pause_after(monkeypatch, db, "mark_attempted")
        original = db.release_before_transport
        failed = asyncio.Event()

        async def fail_once(*args, **kwargs):
            if not failed.is_set():
                failed.set()
                raise asyncpg.ConnectionDoesNotExistError("release connection lost")
            return await original(*args, **kwargs)

        monkeypatch.setattr(db, "release_before_transport", fail_once)
        transport = _Transport()
        box = _box(transport, protocol)
        async with asyncio.TaskGroup() as submissions:
            claimed = submissions.create_task(_submit(box, "claimed"))
            try:
                await _until_entered(claimed, stamp)
                row_id = await _row_id(pool, "claimed")
                assert (await db.get(row_id))["first_possible_at"] is not None
                scanner = box._task
                next_send = submissions.create_task(_submit(box, "next"))
                next(iter(box._workers)).cancel()
                async with asyncio.timeout(4):
                    await failed.wait()
                    assert transport.calls == []
                    assert (await db.get(row_id))["state"] == "sending"
                    _, pending = await asyncio.wait({claimed, next_send}, timeout=3)
                    assert not pending, f"claim remained {(await db.get(row_id))['state']}"
                    assert claimed.result().success and next_send.result().success
                    assert box._task is scanner
                    for key in ("claimed", "next"):
                        assert (await db.get(await _row_id(pool, key)))["state"] == "sent"
                        assert (await _submit(box, key)).success
                    assert _payload(transport.calls) == [
                        ("chat", "claimed", "claimed"), ("chat", "next", "next")]
            finally:
                resume_stamp.set()
                await box.stop()

    run_db(check, monkeypatch, timeout=8)


@pytest.mark.parametrize("protocol", ["lark", "telegram"])
def test_cancel_retries_timed_out_release_without_restarting(monkeypatch, caplog, protocol):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        stamp, resume_stamp = _pause_after(monkeypatch, db, "mark_attempted")
        original = db.release_before_transport
        transport = _Transport()
        box = _box(transport, protocol)
        release_states = []
        calls = 0

        async def slow_first_release(row_id, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                await asyncio.Event().wait()
            # Read the released row before the scanner can see the commit.
            async with pool.acquire() as connection, connection.transaction():
                await original(row_id, *args, pool=connection, **kwargs)
                row = await db.get(row_id, pool=connection)
                release_states.append((row["state"], list(transport.calls)))

        monkeypatch.setattr(outbound, "STATE_WRITE_TIMEOUT", 0.1)
        monkeypatch.setattr(db, "release_before_transport", slow_first_release)
        async with asyncio.TaskGroup() as submissions:
            claimed = submissions.create_task(_submit(box, "claimed"))
            try:
                await _until_entered(claimed, stamp)
                row_id = await _row_id(pool, "claimed")
                assert (await db.get(row_id))["state"] == "sending"
                scanner = box._task
                next_send = submissions.create_task(_submit(box, "next"))
                worker = next(iter(box._workers))
                worker.cancel()
                _, pending = await asyncio.wait({claimed, next_send}, timeout=3)
                assert not pending, f"claim remained {(await db.get(row_id))['state']}"
                assert worker.cancelled()
                assert claimed.result().success and next_send.result().success
                assert box._task is scanner
                assert calls == 2
                assert release_states == [("pending", [])]
                assert _payload(transport.calls) == [
                    ("chat", "claimed", "claimed"), ("chat", "next", "next")]
                retries = [
                    record for record in caplog.records
                    if record.name == outbound.__name__ and record.levelname == "WARNING"
                    and "retrying without resending" in record.getMessage()
                ]
                assert len(retries) == 1
                assert retries[0].exc_info[0] is TimeoutError
            finally:
                resume_stamp.set()
                await box.stop()

    run_db(check, monkeypatch, timeout=8)


@pytest.mark.parametrize("worker_entered", [False, True])
def test_cancel_release_stops_on_programming_error(monkeypatch, caplog, worker_entered):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        stamp, resume_stamp = _pause_after(monkeypatch, db, "mark_attempted")
        transport = _Transport()
        box = _box(transport, "telegram")
        error = TypeError("invalid release arguments")
        calls = 0
        attempted = asyncio.Event()

        async def fail_release(*args, **kwargs):
            nonlocal calls
            calls += 1
            attempted.set()
            raise error

        monkeypatch.setattr(db, "release_before_transport", fail_release)
        if not worker_entered:
            async def cancel_before_delivery(row):
                raise asyncio.CancelledError

            monkeypatch.setattr(box, "_deliver", cancel_before_delivery)
        task = asyncio.create_task(_submit(box, "claimed"))
        try:
            async with asyncio.timeout(2):
                if worker_entered:
                    await _until_entered(task, stamp)
                    next(iter(box._workers)).cancel()
                await attempted.wait()
            row_id = await _row_id(pool, "claimed")
            async with asyncio.timeout(0.5):
                await box.stop()
            assert calls == 1
            assert transport.calls == []
            assert (await db.get(row_id))["state"] == "sending"
            records = [record for record in caplog.records if record.name == outbound.__name__]
            assert [record.levelname for record in records] == ["ERROR"]
            assert str(row_id) in records[0].getMessage()
            assert records[0].exc_info[1] is error
        finally:
            await _finish(task, box, resume_stamp)

    run_db(check, monkeypatch, timeout=8)


@pytest.mark.parametrize("protocol", ["lark", "telegram"])
def test_graceful_stop_joins_release_across_repeated_cancel(monkeypatch, protocol):
    from looper.agents.supervisor import SERVICE_STOP_AGAIN_SEC
    from looper.db import channel_outbox as db

    async def check(pool):
        transport = _Transport()
        box = _box(transport, protocol)
        restarted = None
        assert (await _submit(box, "already-sent")).success
        stamp, resume_stamp = _pause_after(monkeypatch, db, "mark_attempted")
        original = db.release_before_transport
        release_started = asyncio.Event()

        async def slow_release(*args, **kwargs):
            release_started.set()
            await asyncio.sleep(SERVICE_STOP_AGAIN_SEC + 0.2)
            assert worker.cancelling() >= 2
            return await original(*args, **kwargs)

        monkeypatch.setattr(db, "release_before_transport", slow_release)
        claimed = asyncio.create_task(_submit(box, "claimed"))
        try:
            await _until_entered(claimed, stamp)
            row_id = await _row_id(pool, "claimed")
            assert (await db.get(row_id))["first_possible_at"] is not None
            worker = next(iter(box._workers))
            await box.stop()
            assert release_started.is_set()
            assert _payload(transport.calls) == [("chat", "already-sent", "already-sent")]
            released = await db.get(row_id)
            assert released["state"] == "pending" and released["first_possible_at"] is None
            assert released["claim_token"] is None and released["attempts"] == 0

            restarted = _box(transport, protocol)
            async with asyncio.timeout(4):
                for key in ("already-sent", "next", "claimed"):
                    assert (await _submit(restarted, key)).success
                    assert (await db.get(await _row_id(pool, key)))["state"] == "sent"
            assert _payload(transport.calls) == [
                ("chat", "already-sent", "already-sent"),
                ("chat", "claimed", "claimed"),
                ("chat", "next", "next"),
            ]
        finally:
            await _finish(claimed, box, resume_stamp, restarted)

    run_db(check, monkeypatch, timeout=8)


def test_web_delivers_same_chat_messages_without_an_outbox_claim(monkeypatch):
    from looper.agents.task_notice import NotifyTarget, TargetKind
    from looper.agents.channels.web import WebChannelAdapter

    async def check(pool):
        web = WebChannelAdapter()
        events = web.iter_chat_events("chat")
        target = NotifyTarget(TargetKind.WEB_SESSION, "chat")
        try:
            async with asyncio.timeout(3):
                for key in ("first", "next"):
                    receipt = await web.post(target, key, idempotency_key=key)
                    assert receipt.success and receipt.external_ids == (key,)
                    event = await anext(events)
                    assert event["kind"] == "chat.message"
                    assert event["payload"]["message_id"] == key and event["payload"]["content"] == key
            rows = await pool.fetch("SELECT message_id, content FROM chat_messages WHERE session_id='chat'")
            assert {(r["message_id"], r["content"]) for r in rows} == {("first", "first"), ("next", "next")}
            assert not await pool.fetchval("SELECT count(*) FROM channel_outbox")
        finally:
            await events.aclose()

    run_db(check, monkeypatch, timeout=5)


def test_cancel_release_retry_does_not_clear_a_new_claim(monkeypatch):
    import asyncpg

    from looper.db import channel_outbox as db

    async def check(pool):
        original_stamp = db.mark_attempted
        original_release = db.release_before_transport
        first_stamp, new_stamp, released, retried, resume = (asyncio.Event() for _ in range(5))

        async def pause_stamps(*args, **kwargs):
            result = await original_stamp(*args, **kwargs)
            if not first_stamp.is_set():
                first_stamp.set()
            elif not new_stamp.is_set():
                new_stamp.set()
            await resume.wait()
            return result

        async def lose_ack_once(*args, **kwargs):
            await original_release(*args, **kwargs)
            if not released.is_set():
                released.set()
                await new_stamp.wait()
                raise asyncpg.ConnectionDoesNotExistError("release committed before connection loss")
            retried.set()

        monkeypatch.setattr(db, "mark_attempted", pause_stamps)
        monkeypatch.setattr(db, "release_before_transport", lose_ack_once)
        transport = _Transport()
        box = _box(transport, "telegram")
        async with asyncio.TaskGroup() as submissions:
            first = submissions.create_task(_submit(box, "claimed"))
            try:
                await _until_entered(first, first_stamp)
                row_id = await _row_id(pool, "claimed")
                stale_token = (await db.get(row_id))["claim_token"]
                next(iter(box._workers)).cancel()
                async with asyncio.timeout(4):
                    await released.wait()
                    nxt = submissions.create_task(_submit(box, "next"))
                    await new_stamp.wait()
                    current = await db.get(row_id)
                    assert current["claim_token"] != stale_token
                    await retried.wait()
                    assert await db.get(row_id) == current
                    assert transport.calls == []
                    resume.set()
                    assert (await first).success and (await nxt).success
                    assert _payload(transport.calls) == [
                        ("chat", "claimed", "claimed"), ("chat", "next", "next")]
            finally:
                resume.set()
                await box.stop()

    run_db(check, monkeypatch, timeout=8)


def test_graceful_stop_bounds_retries_when_database_stays_unavailable(monkeypatch, caplog):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        transport = _Transport()
        box = _box(transport, "telegram")
        stamp, resume_stamp = _pause_after(monkeypatch, db, "mark_attempted")
        attempted_release = asyncio.Event()

        async def fail_release(*args, **kwargs):
            attempted_release.set()
            raise ConnectionError("database still unavailable")

        monkeypatch.setattr(db, "release_before_transport", fail_release)
        task = asyncio.create_task(_submit(box, "claimed"))
        try:
            await _until_entered(task, stamp)
            next(iter(box._workers)).cancel()
            async with asyncio.timeout(3):
                await attempted_release.wait()
                # The service gives a release a bounded chance to finish even during a sustained outage.
                monkeypatch.setattr(outbound, "STATE_WRITE_TIMEOUT", 0.1)
                await box.stop()
            assert transport.calls == []
            row_id = await _row_id(pool, "claimed")
            assert (await db.get(row_id))["state"] == "sending"
            abandoned = [record for record in caplog.records
                         if record.name == outbound.__name__ and "abandon" in record.getMessage()]
            assert len(abandoned) == 1
            assert abandoned[0].levelname == "WARNING"
            assert abandoned[0].args == (1, [row_id])
        finally:
            await _finish(task, box, resume_stamp)

    run_db(check, monkeypatch, timeout=6)
