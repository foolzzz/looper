"""A refused outbox row is tried again on the same key, with a new deadline, or it is left alone.

States 15, 16 and 17 of the outbound stop table. The table in
``docs/architecture/outbound-rejection-reopen.md`` is what this file checks.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from tests.db_support import run_db

DOC = Path(__file__).resolve().parents[1] / "docs" / "architecture" / "outbound-rejection-reopen.md"
_TEST_ID = re.compile(r"^`(?P<name>test_[a-z0-9_]+)`$")
_OWNED = {(state, stop) for state in ("15", "16", "17") for stop in ("G", "C", "K")}
_SCHEMA = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _declarations(text: str) -> list[tuple[str, str, str]]:
    """Every cells-table row, including ones outside this stage and repeated keys.

    The header and the rule row are not declarations. Filtering those out before this list
    used to hide an extra state and a duplicated cell.
    """
    rows = []
    for line in text.splitlines():
        if not line.startswith("| "):
            continue
        parts = [part.strip() for part in line.strip().strip("|").split("|")]
        if len(parts) != 3:
            continue
        state, stop, evidence = parts
        if stop not in {"G", "C", "K"} or not state.isdigit():
            continue
        rows.append((state, stop, evidence))
    return rows


def test_stop_table_names_a_collected_test_or_a_known_limit():
    """Every owned cell names a test this file collects, or a kill has a written limit."""
    text = DOC.read_text(encoding="utf-8")
    rows = _declarations(text)
    keys = [(state, stop) for state, stop, _evidence in rows]
    duplicates = sorted({key for key in keys if keys.count(key) > 1})
    assert not duplicates, duplicates
    outside = sorted(key for key in keys if key not in _OWNED)
    assert not outside, outside
    found = {(state, stop): evidence for state, stop, evidence in rows}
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
    # A shard run sets LOOPER_TEST_SHARD. The nested collection must not inherit it, or this
    # file is reassigned and every test is deselected.
    env = os.environ.copy()
    for key in ("LOOPER_TEST_SHARD", "LOOPER_TEST_SHARD_BY", "PYTEST_XDIST_WORKER",
                "PYTEST_XDIST_WORKER_COUNT", "PYTEST_XDIST_TESTRUNUID"):
        env.pop(key, None)
    collected = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:xdist",
         "tests/test_outbound_rejection_reopen.py"],
        cwd=root, capture_output=True, text=True, timeout=120, check=False, env=env)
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
    """Records the chat, the message body and the idempotency key of each platform call."""

    def __init__(self):
        self.calls = []

    async def send(self, **kwargs):
        body = {key: value for key, value in kwargs.items()
                if key not in {"idempotency_key", "return_id", "chat_id", "user_id"}}
        self.calls.append({
            "chat": kwargs.get("chat_id", kwargs.get("user_id")),
            "body": body,
            "idempotency_key": kwargs.get("idempotency_key"),
        })
        return "om_card"


def _expected(body, *, chat="chat", key="card-key"):
    return {"chat": chat, "body": body, "idempotency_key": key}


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


async def _start_idle(box):
    """Start the scanner and wait until it is blocked on its wake, with no worker in flight."""
    idle = asyncio.Event()
    wake = box._wake
    original = wake.wait

    async def wait():
        idle.set()
        return await original()

    wake.wait = wait
    await box.start()
    async with asyncio.timeout(2):
        await idle.wait()
    assert box._task is not None and not box._task.done()
    assert not box._workers


async def _until_delivered(db, row_id, transport, body, *, key="card-key", chat="chat"):
    async with asyncio.timeout(5):
        while not transport.calls or (await db.get(row_id))["state"] != "sent":
            await asyncio.sleep(0.02)
    assert transport.calls == [_expected(body, chat=chat, key=key)]
    assert (await db.get(row_id))["state"] == "sent"


def _bodies(*, same_body):
    from looper.agents.channels import outbound

    old = datetime.now(timezone.utc) - timedelta(seconds=outbound.DELIVERY_DEADLINE + 30)
    body = {"text": "card"}
    sent_body = body if same_body else {"text": "new"}
    pause_on = "reopen_rejected" if same_body else "replace_rejected_body"
    return old, body, sent_body, pause_on


async def _assert_committed(db, row_id, sent_body, old):
    current = await db.get(row_id)
    assert current["state"] == "pending" and current["created_at"] > old
    assert current["attempts"] == 0 and current["terminal_at"] is None
    assert current["first_possible_at"] is None
    assert current["body"] == sent_body and current["idempotency_key"] == "card-key"


def _graceful_stop(monkeypatch, *, same_body):
    """Stop a running scanner after the update commits. The next start sends once, with no second send."""
    from looper.db import channel_outbox as db

    outbound, clock = _clock()
    old, body, sent_body, pause_on = _bodies(same_body=same_body)

    async def check(pool):
        row_id = await _refuse(pool, db, key="card-key", body=body, created_at=old)
        transport = _Transport()
        box = _box(transport, outbound, clock)
        await _start_idle(box)
        entered, release = _pause_after(monkeypatch, db, pause_on)
        restarted = None
        task = asyncio.create_task(box.send(
            "send", "chat", sent_body, None, "card-key", "answer", retry_rejected=True))
        try:
            await _until_entered(task, entered)
            await _assert_committed(db, row_id, sent_body, old)
            assert transport.calls == []
            assert box._task is not None and not box._task.done()
            await box.stop()
            assert box._task is None
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert task.cancelled()
            assert transport.calls == []
            assert (await db.get(row_id))["state"] == "pending"
            release.set()
            restarted = _box(transport, outbound, clock)
            await restarted.start()
            await _until_delivered(db, row_id, transport, sent_body)
        finally:
            release.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await box.stop()
            if restarted is not None:
                await restarted.stop()

    run_db(check, monkeypatch, timeout=8)


def _cancel_idle(monkeypatch, *, same_body):
    """Cancel the caller after the commit. The scanner that was already idle delivers once."""
    from looper.db import channel_outbox as db

    outbound, clock = _clock()
    old, body, sent_body, pause_on = _bodies(same_body=same_body)

    async def check(pool):
        row_id = await _refuse(pool, db, key="card-key", body=body, created_at=old)
        transport = _Transport()
        box = _box(transport, outbound, clock)
        await _start_idle(box)
        entered, release = _pause_after(monkeypatch, db, pause_on)
        task = asyncio.create_task(box.send(
            "send", "chat", sent_body, None, "card-key", "answer", retry_rejected=True))
        try:
            await _until_entered(task, entered)
            await _assert_committed(db, row_id, sent_body, old)
            assert transport.calls == []
            assert box._task is not None and not box._task.done()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert task.cancelled()
            assert transport.calls == []
            assert (await db.get(row_id))["state"] == "pending"
            release.set()
            await _until_delivered(db, row_id, transport, sent_body)
        finally:
            release.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await box.stop()

    run_db(check, monkeypatch, timeout=8)


def test_reopen_graceful_stop_sends_the_refused_body_once(monkeypatch):
    _graceful_stop(monkeypatch, same_body=True)


def test_reopen_cancel_sends_the_refused_body_once(monkeypatch):
    _cancel_idle(monkeypatch, same_body=True)


def test_replace_graceful_stop_sends_the_new_body_once(monkeypatch):
    _graceful_stop(monkeypatch, same_body=False)


def test_replace_cancel_sends_the_new_body_once(monkeypatch):
    _cancel_idle(monkeypatch, same_body=False)


@pytest.mark.parametrize("form", ["reopen", "replace"])
def test_cancel_wakes_an_already_idle_outbox(monkeypatch, form):
    _cancel_idle(monkeypatch, same_body=form == "reopen")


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
            assert transport.calls == [_expected({"text": "card"})]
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
            assert transport.calls == [_expected({"text": "new"})]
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


class _ReadbackFails:
    """The insert reaches PostgreSQL. The following read of that row raises."""

    def __init__(self, pool):
        self._pool = pool

    def __getattr__(self, name):
        return getattr(self._pool, name)

    async def fetchrow(self, query, *args, **kwargs):
        if isinstance(query, str) and "idempotency_key=$2" in query:
            raise ConnectionError("readback failed")
        return await self._pool.fetchrow(query, *args, **kwargs)


def test_retry_readback_failure_keeps_sent_row_deduplicated(monkeypatch):
    """A sent row whose readback raises is not sent again through the direct gateway."""
    from looper.db import channel_outbox as db
    from looper.db import connection

    async def check(pool):
        outbound, clock = _clock()
        row = await db.insert_or_get(dict(
            channel_id="stage1", idempotency_key="sent-key", kind="send", chat="chat",
            body={"text": "sent"}, source="answer"))
        await db.mark_sent(row["id"], "om_sent")
        monkeypatch.setattr(connection, "_pool", _ReadbackFails(pool))
        transport = _Transport()
        box = _box(transport, outbound, clock)
        try:
            receipt = await asyncio.wait_for(box.send(
                "send", "chat", {"text": "sent"}, None, "sent-key", "answer", retry_rejected=True), 5)
            assert not receipt.success and receipt.result == outbound.PostOutcome.UNKNOWN
            assert receipt.error == "cannot verify rejected delivery"
            assert transport.calls == []
            assert box.gateway.counters.db_fallbacks == 0
        finally:
            monkeypatch.setattr(connection, "_pool", pool)
            await box.stop()
        kept = await db.get(row["id"])
        assert kept["state"] == "sent" and kept["external_id"] == "om_sent"
        assert kept["body"] == {"text": "sent"}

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
        transport = _Transport()
        box = _box(transport, outbound, clock)
        await _start_idle(box)
        entered, release = _pause_terminal(monkeypatch, db, "sent")
        restarted = None
        task = asyncio.create_task(box.send(
            "send", "chat", {"text": "sent"}, None, "sent-key", "answer", retry_rejected=True))
        try:
            await _until_entered(task, entered)
            assert box._task is not None and not box._task.done()
            await box.stop()
            assert box._task is None
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            release.set()
            assert transport.calls == []
            kept = await db.get(row["id"])
            assert kept["state"] == "sent" and kept["created_at"] == old and kept["external_id"] == "om_sent"
            restarted = _box(transport, outbound, clock)
            await _start_idle(restarted)
            assert transport.calls == []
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
        transport = _Transport()
        box = _box(transport, outbound, clock)
        await _start_idle(box)
        entered, release = _pause_terminal(monkeypatch, db, "uncertain")
        task = asyncio.create_task(box.send(
            "send", "chat", {"text": "maybe"}, None, "unsure-key", "answer", retry_rejected=True))
        try:
            await _until_entered(task, entered)
            assert box._task is not None and not box._task.done()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assert task.cancelled()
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


_EXIT_CHILD = """\
import asyncio
import json
import os
import sys

import asyncpg

from looper.agents.channels import outbound
from looper.db import channel_outbox, connection

_KEYS = ("exit-sent", "exit-unsure", "exit-other")


class _Quiet:
    async def send(self, **_kwargs):
        raise AssertionError("terminal row reached the platform")


class _TerminalRead:
    # The replay read. The ready signal is published here and the process stays here.

    def __init__(self, marker):
        self.marker = marker
        self.box = None
        self.seen = {}

    def __getattr__(self, name):
        return getattr(channel_outbox, name)

    async def insert_or_get(self, row, *, pool=None):
        result = await channel_outbox.insert_or_get(row, pool=pool)
        box = self.box
        key = result["idempotency_key"]
        scanner_running = box is not None and box._task is not None and not box._task.done()
        if scanner_running and key in _KEYS and result["state"] in {"sent", "failed", "uncertain"}:
            self.seen[key] = result["state"]
            if set(self.seen) == set(_KEYS):
                temporary = self.marker + ".tmp"
                with open(temporary, "w", encoding="utf-8") as handle:
                    json.dump({"scanner": True, "states": self.seen}, handle)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, self.marker)
            # The row is in hand. Do not return it: send() would act on it next.
            await asyncio.Event().wait()
        return result


async def main() -> None:
    schema, marker = sys.argv[1], sys.argv[2]
    pool = await asyncpg.create_pool(
        os.environ["LOOPER_TEST_DATABASE_URL"], min_size=1, max_size=4,
        server_settings={"search_path": schema})
    connection._pool = pool
    reader = _TerminalRead(marker)
    box = outbound.Outbox(
        "stage1", _Quiet(), outbound.Gateway("stage1"), db=reader,
        protocol=outbound.OutboundProtocol.TELEGRAM)
    reader.box = box
    await box.start()
    await asyncio.gather(*(box.send(
        "send", "chat", {"text": key}, None, key, "answer", retry_rejected=True) for key in _KEYS))
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
"""


def test_terminal_rows_survive_process_exit(monkeypatch, tmp_path):
    """17 K is a killed process, not a known limit.

    The terminal rows are committed first. A child starts a scanner and is killed inside the
    replay read of those rows, before the read returns. A new scanner does not call the platform,
    and the same key returns the stored receipt.
    """
    from looper.db import channel_outbox as db

    async def check(pool):
        outbound, clock = _clock()
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        made = {}
        for key, body, marker in (
            ("exit-sent", {"text": "sent"}, "sent"),
            ("exit-unsure", {"text": "maybe"}, "uncertain"),
            ("exit-other", {"text": "other"}, "unknown"),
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
            made[key] = row["id"]
        schema = await pool.fetchval("SELECT current_schema()")
        assert _SCHEMA.fullmatch(schema), schema
        script = tmp_path / "exit_child.py"
        marker = tmp_path / "seen.json"
        script.write_text(_EXIT_CHILD, encoding="utf-8")
        root = DOC.parents[2]
        err_path = tmp_path / "child.err"
        err_handle = err_path.open("w", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, str(script), schema, str(marker)],
            cwd=root, stdout=subprocess.DEVNULL, stderr=err_handle)
        transport = _Transport()
        box = None
        try:
            try:
                async with asyncio.timeout(20):
                    while not marker.exists():
                        if proc.poll() is not None:
                            raise AssertionError(f"child exited {proc.returncode} before the terminal read")
                        await asyncio.sleep(0.05)
            except TimeoutError as exc:
                raise AssertionError("ready signal did not arrive before the bounded timeout") from exc
            seen = json.loads(marker.read_text(encoding="utf-8"))
            assert seen["scanner"] is True
            assert seen["states"] == {
                "exit-sent": "sent", "exit-unsure": "uncertain", "exit-other": "failed"}
            if proc.poll() is not None:
                raise AssertionError(f"child exited {proc.returncode} after the terminal read")
            proc.kill()
            proc.wait(timeout=5)
            box = _box(transport, outbound, clock)
            await _start_idle(box)
            assert transport.calls == []
            for key, row_id in made.items():
                kept = await db.get(row_id)
                assert kept["created_at"] == old and kept["attempts"] == 3
                assert kept["state"] != "pending"
                assert kept["body"]["text"] != "replacement"
                receipt = await asyncio.wait_for(box.send(
                    "send", "chat", {"text": "replacement"}, None, key, "answer", retry_rejected=True), 5)
                assert transport.calls == []
                if key == "exit-sent":
                    assert receipt.success and receipt.external_ids == ("om_sent",)
                else:
                    assert not receipt.success and receipt.result == outbound.PostOutcome.UNKNOWN
                assert (await db.get(row_id))["created_at"] == old
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            err_handle.close()
            if box is not None:
                await box.stop()

    run_db(check, monkeypatch, timeout=40)
