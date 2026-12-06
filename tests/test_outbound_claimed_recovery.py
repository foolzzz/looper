"""A claimed outbox row that has not reached the platform is sent once, or stays visible.

State 2 and missing stops 3 and 4 of the outbound stop table. The table in
``docs/architecture/outbound-claimed-recovery.md`` is what this file checks.
Cells 3 and 4 are those missing stops, not states 3 and 4.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess
import sys

from tests.db_support import run_db

DOC = Path(__file__).resolve().parents[1] / "docs" / "architecture" / "outbound-claimed-recovery.md"
_TEST_ID = re.compile(r"^`(?P<name>test_[a-z0-9_]+)`$")
_OWNED = {(cell, stop) for cell in ("2", "3", "4") for stop in ("G", "C", "K")}


def _cells(text: str) -> dict[tuple[str, str], str]:
    found = {}
    for line in text.splitlines():
        if not line.startswith("| "):
            continue
        parts = [part.strip() for part in line.strip().strip("|").split("|")]
        if len(parts) != 3:
            continue
        cell, stop, evidence = parts
        if (cell, stop) not in _OWNED:
            continue
        found[cell, stop] = evidence
    return found


def test_stop_table_names_a_collected_test_or_a_known_limit():
    """Every owned cell names a test this file collects, or a kill has a written limit."""
    text = DOC.read_text(encoding="utf-8")
    found = _cells(text)
    assert set(found) == _OWNED
    assert "see #2199" in text and "see #2200" in text
    required = []
    for (cell, stop), evidence in sorted(found.items()):
        match = _TEST_ID.match(evidence)
        if stop in {"G", "C"}:
            assert match, f"cell {cell} {stop} needs its own test id"
            required.append(match.group("name"))
        elif match:
            required.append(match.group("name"))
        else:
            assert evidence.startswith("known-limit: ") and len(evidence) > len("known-limit: ") + 40, (
                f"cell {cell} K needs a test id or a known-limit reason")
    root = DOC.parents[2]
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q",
         "tests/test_outbound_claimed_recovery.py"],
        cwd=root, capture_output=True, text=True, timeout=120, check=False)
    assert collected.returncode == 0, collected.stderr[-2000:]
    names = set()
    for line in collected.stdout.splitlines():
        if "::" not in line:
            continue
        names.add(line.strip().split("::")[-1].split("[")[0])
    missing = [name for name in required if name not in names]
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


def _payload(calls):
    return [(call.get("text"), call.get("idempotency_key")) for call in calls]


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
            assert _payload(transport.calls) == [("hello", "s2-g")]
            replay = await asyncio.wait_for(restarted.send(
                "send", "chat", {"text": "hello"}, None, "s2-g", "answer"), 5)
            assert replay.success and _payload(transport.calls) == [("hello", "s2-g")]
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
            assert _payload(transport.calls) == [("hello", "s2-c")]
            assert (await db.get(row_id))["state"] == "sent"
        finally:
            await _finish(task, box, release)

    run_db(check, monkeypatch, timeout=8)


def test_state2_kill_sends_once_when_no_attempt_was_stored(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        row = await db.insert_or_get(dict(
            channel_id="stage2", idempotency_key="s2-k", kind="send", chat="chat",
            body={"text": "hello"}, source="answer"))
        await db.mark_sending(row["id"])
        assert (await db.get(row["id"]))["first_possible_at"] is None
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        try:
            await box.start()

            async def left_claim():
                while (await db.get(row["id"]))["state"] == "sending":
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(left_claim(), 5)
            assert (await db.get(row["id"]))["state"] in {"pending", "sent"}

            async def once():
                while len(transport.calls) < 1:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(once(), 5)
            assert _payload(transport.calls) == [("hello", "s2-k")]
            receipt = await asyncio.wait_for(box.send(
                "send", "chat", {"text": "hello"}, None, "s2-k", "answer"), 5)
            assert receipt.success and receipt.external_ids == ("om-1",)
            assert _payload(transport.calls) == [("hello", "s2-k")]
            assert (await db.get(row["id"]))["state"] == "sent"
        finally:
            await box.stop()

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
            assert held["attempts"] == 1
            await db.recover("stage2", _clock()(), 0)
            recovered = await db.get(row_id)
            assert recovered["state"] == "pending" and recovered["first_possible_at"] is None
            assert recovered["attempts"] == 0 and recovered["claim_token"] is None
            assert recovered["terminal_at"] is None
            assert transport.calls == []
            restarted = _box(transport, outbound.OutboundProtocol.TELEGRAM)
            receipt = await asyncio.wait_for(restarted.send(
                "send", "chat", {"text": "hello"}, None, "s3-g", "answer"), 5)
            assert receipt.success and _payload(transport.calls) == [("hello", "s3-g")]
            assert (await db.get(row_id))["state"] == "sent"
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
            assert receipt.success and _payload(transport.calls) == [("hello", "s3-c")]
            sent = await db.get(row_id)
            assert sent["state"] == "sent" and sent["attempts"] == 1
        finally:
            await _finish(task, box, release)

    run_db(check, monkeypatch, timeout=8)


def test_stop3_kill_returns_an_unattempted_claim_to_pending(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        claimed = await db.insert_or_get(dict(
            channel_id="stage2", idempotency_key="s3-k", kind="send", chat="claimed",
            body={"text": "hello"}, source="answer"))
        await db.mark_sending(claimed["id"])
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
        other = await db.insert_or_get(dict(
            channel_id="other", idempotency_key="other-claim", kind="send", chat="chat",
            body={"text": "other"}, source="answer"))
        await db.mark_sending(other["id"])
        now = _clock()()
        await db.recover("stage2", now, 0)
        recovered = await db.get(claimed["id"])
        assert recovered["state"] == "pending" and recovered["first_possible_at"] is None
        assert recovered["attempts"] == 0 and recovered["claim_token"] is None
        assert recovered["terminal_at"] is None
        assert (await db.get(sent["id"]))["state"] == "sent"
        assert (await db.get(failed["id"]))["state"] == "failed"
        assert (await db.get(fresh["id"]))["state"] == "pending"
        assert (await db.get(fresh["id"]))["error"] is None
        assert (await db.get(other["id"]))["state"] == "sending"
        await pool.execute("UPDATE channel_outbox SET next_attempt_at=$1 WHERE id=$2",
                           now + timedelta(days=1), fresh["id"])
        transport = _Transport()
        box = _box(transport, outbound.OutboundProtocol.TELEGRAM)
        try:
            receipt = await asyncio.wait_for(box.send(
                "send", "claimed", {"text": "hello"}, None, "s3-k", "answer"), 5)
            assert receipt.success and _payload(transport.calls) == [("hello", "s3-k")]
            assert (await db.get(claimed["id"]))["state"] == "sent"
            assert (await db.get(fresh["id"]))["state"] == "pending"
            assert (await db.get(other["id"]))["state"] == "sending"
        finally:
            await box.stop()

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
            assert receipt.success and _payload(transport.calls) == [("hello", "s4-g")]
            assert (await db.get(row_id))["state"] == "sent"
        finally:
            await _finish(task, box, release, restarted)

    run_db(check, monkeypatch, timeout=8)


def test_stop4_cancel_sends_once_before_the_platform(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        entered, release = _pause_after(monkeypatch, db, "mark_attempted")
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
            assert worker.done() and not box._task.done()
            released = await db.get(row_id)
            assert released["state"] == "pending" and released["first_possible_at"] is None
            assert released["attempts"] == 0
            release.set()
            receipt = await asyncio.wait_for(task, 5)
            assert receipt.success and _payload(transport.calls) == [("hello", "s4-c")]
            assert (await db.get(row_id))["state"] == "sent"
        finally:
            await _finish(task, box, release)

    run_db(check, monkeypatch, timeout=8)


def test_stop4_kill_is_uncertain_for_telegram_and_keyed_for_lark(monkeypatch):
    from looper.agents.channels import outbound
    from looper.db import channel_outbox as db

    async def check(pool):
        now = _clock()()
        telegram = await db.insert_or_get(dict(
            channel_id="stage2", idempotency_key="s4-tg", kind="send", chat="tg",
            body={"text": "maybe"}, source="answer"))
        await db.mark_sending(telegram["id"])
        await db.mark_attempted(telegram["id"], now)
        fresh = await db.insert_or_get(dict(
            channel_id="stage2", idempotency_key="s4-fresh", kind="send", chat="fresh",
            body={"text": "fresh"}, source="answer"))
        lark = await db.insert_or_get(dict(
            channel_id="lark-in", idempotency_key="s4-lark", kind="send", chat="lk",
            body={"text": "keyed"}, source="answer"))
        await db.mark_sending(lark["id"])
        await db.mark_attempted(lark["id"], now)
        expired = await db.insert_or_get(dict(
            channel_id="lark-out", idempotency_key="s4-old", kind="send", chat="old",
            body={"text": "old"}, source="answer"))
        await db.mark_sending(expired["id"])
        await db.mark_attempted(expired["id"], now - timedelta(seconds=outbound.KEYED_DEDUPE_WINDOW + 1))
        tg_transport, lk_transport, old_transport = _Transport(), _Transport(), _Transport()
        tg = outbound.Outbox("stage2", tg_transport, outbound.Gateway("stage2"),
                             protocol=outbound.OutboundProtocol.TELEGRAM, clock=_clock())
        lk = outbound.Outbox("lark-in", lk_transport, outbound.Gateway("lark-in"),
                             protocol=outbound.OutboundProtocol.LARK, clock=_clock())
        old = outbound.Outbox("lark-out", old_transport, outbound.Gateway("lark-out"),
                              protocol=outbound.OutboundProtocol.LARK, clock=_clock())
        try:
            await tg.start()
            uncertain = await db.get(telegram["id"])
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
                while len(lk_transport.calls) < 1 and (await db.get(lark["id"]))["state"] != "sent":
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(lark_once(), 5)
            assert _payload(lk_transport.calls) == [("keyed", "s4-lark")]
            again = await asyncio.wait_for(lk.send(
                "send", "lk", {"text": "keyed"}, None, "s4-lark", "answer"), 5)
            assert again.success and _payload(lk_transport.calls) == [("keyed", "s4-lark")]
            await old.start()
            aged = await db.get(expired["id"])
            assert aged["state"] == "uncertain" and aged["terminal_at"] is not None
            missed = await asyncio.wait_for(old.send(
                "send", "old", {"text": "old"}, None, "s4-old", "answer"), 5)
            assert not missed.success and old_transport.calls == []
        finally:
            await tg.stop()
            await lk.stop()
            await old.stop()

    run_db(check, monkeypatch, timeout=8)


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
            assert receipt.success and _payload(transport.calls) == [("keyed", "older")]
            assert (await db.get(row["id"]))["first_possible_at"] == stamped
        finally:
            await _finish(task, box, release)

    run_db(check, monkeypatch, timeout=8)
