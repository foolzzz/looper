"""A refused outbox row is tried again on the same key, with a new deadline, or it is left alone.

States 15, 16 and 17 of the outbound stop table. The table in
``docs/architecture/outbound-rejection-reopen.md`` is what this file checks.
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

DOC = Path(__file__).resolve().parents[1] / "docs" / "architecture" / "outbound-rejection-reopen.md"
_TEST_ID = re.compile(r"^`(?P<name>test_[a-z0-9_]+)`$")
_OWNED = {(state, stop) for state in ("15", "16", "17") for stop in ("G", "C", "K")}


def _cells(text: str) -> dict[tuple[str, str], str]:
    found = {}
    for line in text.splitlines():
        if not line.startswith("| "):
            continue
        parts = [part.strip() for part in line.strip().strip("|").split("|")]
        if len(parts) != 3:
            continue
        state, stop, evidence = parts
        if (state, stop) not in _OWNED:
            continue
        found[state, stop] = evidence
    return found


def test_stop_table_names_a_collected_test_or_a_known_limit():
    """Every owned cell names a test this file collects, or a kill has a written limit."""
    text = DOC.read_text(encoding="utf-8")
    found = _cells(text)
    assert set(found) == _OWNED
    assert "see #2199" in text and "see #2200" in text
    required = []
    for (state, stop), evidence in sorted(found.items()):
        match = _TEST_ID.match(evidence)
        if stop in {"G", "C"}:
            assert match, f"state {state} {stop} needs its own test id"
            required.append(match.group("name"))
        elif match:
            required.append(match.group("name"))
        else:
            assert evidence.startswith("known-limit: ") and len(evidence) > len("known-limit: ") + 40, (
                f"state {state} K needs a test id or a known-limit reason")
    root = DOC.parents[2]
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q",
         "tests/test_outbound_rejection_reopen.py"],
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
    from looper.agents.channels import outbound

    # Stay ahead of the database clock, including schema setup before the send.
    return outbound, (lambda: datetime.now(timezone.utc) + timedelta(seconds=2))


def _box(transport, outbound, clock):
    return outbound.Outbox("stage1", transport, outbound.Gateway("stage1"),
                           protocol=outbound.OutboundProtocol.TELEGRAM, clock=clock)


class _Transport:
    def __init__(self):
        self.calls = []

    async def send(self, **kwargs):
        self.calls.append(kwargs.get("text"))
        return "om_card"


async def _refuse(pool, db, *, key, body, created_at):
    row = await db.insert_or_get(dict(
        channel_id="stage1", idempotency_key=key, kind="send", chat="chat", body=body, source="answer"))
    await db.mark_failed(row["id"], "rejected", "refused")
    await pool.execute(
        "UPDATE channel_outbox SET created_at=$1, attempts=4, first_possible_at=$1 WHERE id=$2",
        created_at, row["id"])
    return row["id"]


async def _until_entered(task, entered):
    started = asyncio.create_task(entered.wait())
    done, _pending = await asyncio.wait(
        {task, started}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
    if not entered.is_set():
        started.cancel()
        if task in done:
            task.result()
    assert entered.is_set()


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


def _stop_gap(monkeypatch, *, same_body, graceful):
    from looper.db import channel_outbox as db

    outbound, clock = _clock()
    old = datetime.now(timezone.utc) - timedelta(seconds=outbound.DELIVERY_DEADLINE + 30)
    body = {"text": "card"}
    sent_body = body if same_body else {"text": "new"}
    pause_on = "reopen_rejected" if same_body else "replace_rejected_body"

    async def check(pool):
        row_id = await _refuse(pool, db, key="card-key", body=body, created_at=old)
        entered, release = _pause_after(monkeypatch, db, pause_on)
        transport = _Transport()
        box = _box(transport, outbound, clock)
        restarted = None
        task = asyncio.create_task(box.send(
            "send", "chat", sent_body, None, "card-key", "answer", retry_rejected=True))
        try:
            await _until_entered(task, entered)
            current = await db.get(row_id)
            assert current["state"] == "pending" and current["created_at"] > old
            assert current["attempts"] == 0 and current["terminal_at"] is None
            assert current["first_possible_at"] is None
            assert current["body"] == sent_body and current["idempotency_key"] == "card-key"
            assert transport.calls == []
            if graceful:
                await box.stop()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert transport.calls == []
            assert (await db.get(row_id))["state"] == "pending"
            follow = _box(transport, outbound, clock) if graceful else box
            if graceful:
                restarted = follow
            receipt = await asyncio.wait_for(follow.send(
                "send", "chat", sent_body, None, "card-key", "answer"), 5)
            assert receipt.success and receipt.external_ids == ("om_card",)
            assert transport.calls == [sent_body["text"]]
            assert (await db.get(row_id))["state"] == "sent"
        finally:
            release.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await box.stop()
            if restarted is not None:
                await restarted.stop()

    run_db(check, monkeypatch, timeout=8)


def test_reopen_graceful_stop_sends_the_refused_body_once(monkeypatch):
    _stop_gap(monkeypatch, same_body=True, graceful=True)


def test_reopen_cancel_sends_the_refused_body_once(monkeypatch):
    _stop_gap(monkeypatch, same_body=True, graceful=False)


def test_replace_graceful_stop_sends_the_new_body_once(monkeypatch):
    _stop_gap(monkeypatch, same_body=False, graceful=True)


def test_replace_cancel_sends_the_new_body_once(monkeypatch):
    _stop_gap(monkeypatch, same_body=False, graceful=False)


def test_reopening_an_expired_rejection_sends_once_on_the_same_key(monkeypatch):
    from looper.db import channel_outbox as db

    async def check(pool):
        outbound, clock = _clock()
        old = datetime.now(timezone.utc) - timedelta(seconds=outbound.DELIVERY_DEADLINE + 30)
        row_id = await _refuse(pool, db, key="card-key", body={"text": "card"}, created_at=old)
        transport = _Transport()
        box = _box(transport, outbound, clock)
        try:
            receipt = await asyncio.wait_for(box.send(
                "send", "chat", {"text": "card"}, None, "card-key", "answer", retry_rejected=True), 5)
            assert receipt.success and receipt.external_ids == ("om_card",)
            assert transport.calls == ["card"]
            current = await db.get(row_id)
            assert current["state"] == "sent" and current["idempotency_key"] == "card-key"
            assert current["created_at"] > old and current["attempts"] == 1
        finally:
            await box.stop()

    run_db(check, monkeypatch, timeout=8)


def test_replacing_an_expired_rejected_body_refreshes_the_deadline(monkeypatch):
    from looper.db import channel_outbox as db

    async def check(pool):
        outbound, clock = _clock()
        old = datetime.now(timezone.utc) - timedelta(seconds=outbound.DELIVERY_DEADLINE + 30)
        row_id = await _refuse(pool, db, key="card-key", body={"text": "old"}, created_at=old)
        transport = _Transport()
        box = _box(transport, outbound, clock)
        try:
            receipt = await asyncio.wait_for(box.send(
                "send", "chat", {"text": "new"}, None, "card-key", "answer", retry_rejected=True), 5)
            assert receipt.success and receipt.external_ids == ("om_card",)
            assert transport.calls == ["new"]
            current = await db.get(row_id)
            assert current["state"] == "sent" and current["body"] == {"text": "new"}
            assert current["created_at"] > old and current["attempts"] == 1
        finally:
            await box.stop()

    run_db(check, monkeypatch, timeout=8)


def test_reopen_failure_does_not_send(monkeypatch):
    from looper.db import channel_outbox as db

    async def check(pool):
        outbound, clock = _clock()
        old = datetime.now(timezone.utc) - timedelta(seconds=outbound.DELIVERY_DEADLINE + 30)
        row_id = await _refuse(pool, db, key="card-key", body={"text": "card"}, created_at=old)

        async def unavailable(*_args, **_kwargs):
            raise ConnectionError("unavailable")

        monkeypatch.setattr(db, "reopen_rejected", unavailable)
        transport = _Transport()
        box = _box(transport, outbound, clock)
        try:
            receipt = await asyncio.wait_for(box.send(
                "send", "chat", {"text": "card"}, None, "card-key", "answer", retry_rejected=True), 5)
            assert not receipt.success and receipt.result == outbound.PostOutcome.UNKNOWN
            assert receipt.error == "cannot verify rejected delivery"
            assert transport.calls == []
            current = await db.get(row_id)
            assert current["state"] == "failed" and current["error_class"] == "rejected"
            assert current["created_at"] == old
        finally:
            await box.stop()

    run_db(check, monkeypatch, timeout=8)


def _pause_terminal(monkeypatch, module, state):
    original = module.insert_or_get
    entered, release = asyncio.Event(), asyncio.Event()

    async def wrapped(row, *, pool=None):
        result = await original(row, pool=pool)
        if result["state"] == state and not entered.is_set():
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(module, "insert_or_get", wrapped)
    return entered, release


def test_sent_row_graceful_stop_does_not_send_again(monkeypatch):
    from looper.db import channel_outbox as db

    async def check(pool):
        outbound, clock = _clock()
        old = datetime.now(timezone.utc) - timedelta(seconds=outbound.DELIVERY_DEADLINE + 30)
        row = await db.insert_or_get(dict(
            channel_id="stage1", idempotency_key="sent-key", kind="send", chat="chat",
            body={"text": "sent"}, source="answer"))
        await db.mark_sent(row["id"], "om_sent")
        await pool.execute("UPDATE channel_outbox SET created_at=$1 WHERE id=$2", old, row["id"])
        entered, release = _pause_terminal(monkeypatch, db, "sent")
        transport = _Transport()
        box = _box(transport, outbound, clock)
        restarted = None
        task = asyncio.create_task(box.send(
            "send", "chat", {"text": "sent"}, None, "sent-key", "answer", retry_rejected=True))
        try:
            await _until_entered(task, entered)
            await box.stop()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert transport.calls == []
            kept = await db.get(row["id"])
            assert kept["state"] == "sent" and kept["created_at"] == old and kept["external_id"] == "om_sent"
            restarted = _box(transport, outbound, clock)
            receipt = await asyncio.wait_for(restarted.send(
                "send", "chat", {"text": "sent"}, None, "sent-key", "answer", retry_rejected=True), 5)
            assert receipt.success and receipt.external_ids == ("om_sent",)
            assert transport.calls == []
            assert (await db.get(row["id"]))["created_at"] == old
        finally:
            release.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await box.stop()
            if restarted is not None:
                await restarted.stop()

    run_db(check, monkeypatch, timeout=8)


def test_uncertain_row_cancel_does_not_send_again(monkeypatch):
    from looper.db import channel_outbox as db

    async def check(pool):
        outbound, clock = _clock()
        old = datetime.now(timezone.utc) - timedelta(seconds=outbound.DELIVERY_DEADLINE + 30)
        row = await db.insert_or_get(dict(
            channel_id="stage1", idempotency_key="unsure-key", kind="send", chat="chat",
            body={"text": "maybe"}, source="answer"))
        await db.mark_uncertain(row["id"], "lost")
        await pool.execute("UPDATE channel_outbox SET created_at=$1 WHERE id=$2", old, row["id"])
        entered, release = _pause_terminal(monkeypatch, db, "uncertain")
        transport = _Transport()
        box = _box(transport, outbound, clock)
        task = asyncio.create_task(box.send(
            "send", "chat", {"text": "maybe"}, None, "unsure-key", "answer", retry_rejected=True))
        try:
            await _until_entered(task, entered)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert transport.calls == []
            kept = await db.get(row["id"])
            assert kept["state"] == "uncertain" and kept["created_at"] == old
            receipt = await asyncio.wait_for(box.send(
                "send", "chat", {"text": "maybe"}, None, "unsure-key", "answer", retry_rejected=True), 5)
            assert not receipt.success and receipt.result == outbound.PostOutcome.UNKNOWN
            assert transport.calls == []
            assert (await db.get(row["id"]))["state"] == "uncertain"
        finally:
            release.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await box.stop()

    run_db(check, monkeypatch, timeout=8)


def test_terminal_rows_keep_their_body_and_deadline(monkeypatch):
    """The update's condition is the guard. A sent, uncertain, or other failure stays as it was."""
    from looper.db import channel_outbox as db

    async def check(pool):
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        made = []
        for key, body, marker in (
            ("sent-key", {"text": "sent"}, "sent"),
            ("unsure-key", {"text": "maybe"}, "uncertain"),
            ("other-key", {"text": "other"}, "unknown"),
        ):
            row = await db.insert_or_get(dict(
                channel_id="stage1", idempotency_key=key, kind="send", chat="chat", body=body, source="answer"))
            if marker == "sent":
                await db.mark_sent(row["id"], "om_sent")
            elif marker == "uncertain":
                await db.mark_uncertain(row["id"], "lost")
            else:
                await db.mark_failed(row["id"], "unknown", "lost")
            await pool.execute("UPDATE channel_outbox SET created_at=$1, attempts=3 WHERE id=$2", old, row["id"])
            made.append(row["id"])
        for row_id in made:
            await db.replace_rejected_body(row_id, {"text": "replacement"})
            await db.reopen_rejected(row_id)
            kept = await db.get(row_id)
            assert kept["created_at"] == old and kept["attempts"] == 3
            assert kept["body"]["text"] != "replacement"
            assert kept["state"] != "pending"

    run_db(check, monkeypatch, timeout=8)
