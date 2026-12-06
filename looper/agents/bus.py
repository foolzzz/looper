"""In-process async message bus with JSONL journal for crash recovery.

No external dependencies (no Redis/RabbitMQ). Looper is a single-machine
developer tool — an in-process asyncio bus is the right fit.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Sequence, TypeVar

from . import file_io
from .message import BOT_CHANNEL_TYPES, MessageEnvelope, MessageType

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Planners and Workers exist per task and never survive a restart; the server
# stops their tasks at startup, so their journaled messages are not replayed.
_PER_TASK_AGENT_TYPES = frozenset({"planner", "worker"})
# A status (a streamed delta, a phase) is progress of a turn a restart ends: it is not journaled, so it is never
# replayed as a stale line, and a streamed reply costs no fsync on the event loop per delta.
_TRANSIENT = frozenset({MessageType.STATUS_UPDATE.value})


# Metadata key on a stored message: the id of the turn whose running Claude process already took the message
# as input. A restart does not replay such a message; it would be answered and its tools run a second time.
CONSUMED_INTO = "consumed_into_turn"


class _WriteRate:
    """Journal writes per minute, for the live log: one INFO line per minute that saw any write."""

    WINDOW = 60.0

    def __init__(self) -> None:
        self._mu = threading.Lock()
        self._counts = {"append": 0, "delivered": 0}
        self._since = time.monotonic()

    def record(self, kind: str) -> None:
        with self._mu:
            self._counts[kind] += 1
            now = time.monotonic()
            if now - self._since < self.WINDOW:
                return
            counts, window = dict(self._counts), now - self._since
            self._counts = {"append": 0, "delivered": 0}
            self._since = now
        logger.info("message journal writes in the last %.0fs: %d appended, %d marked delivered", window,
                    counts["append"], counts["delivered"])


WRITES = _WriteRate()


def _journaled(envelope: MessageEnvelope) -> bool:
    kind = envelope.message_type
    return (kind.value if isinstance(kind, MessageType) else kind) not in _TRANSIENT


class MessageJournal:
    """Append-only JSONL journal for crash recovery.

    Messages are written before delivery and marked delivered after.
    On restart, undelivered messages are replayed.
    """

    def __init__(self, journal_dir: Path) -> None:
        self._dir = journal_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._journal_path = self._dir / "journal.jsonl"
        self._delivered: set[str] = set()
        self._load_delivered()

    def _delivered_path(self) -> Path:
        return self._dir / "delivered.txt"

    def _load_delivered(self) -> None:
        path = self._delivered_path()
        if path.exists():
            self._delivered = set(path.read_text().splitlines())

    def append(self, envelope: MessageEnvelope) -> None:
        line = json.dumps(envelope.to_dict(), ensure_ascii=False)
        with open(self._journal_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        WRITES.record("append")

    def mark_delivered(self, message_id: str) -> None:
        """Blocking: durable first, visible second. Code on the event loop uses ``mark_delivered_async``."""
        with open(self._delivered_path(), "a", encoding="utf-8") as f:
            f.write(message_id + "\n")
            f.flush()
        self._delivered.add(message_id)
        WRITES.record("delivered")

    async def mark_delivered_async(self, message_id: str) -> None:
        """``mark_delivered`` on the file-IO pool. Every journal mutation that must not interleave with it
        (this, ``compact``, the startup rewrite) runs through ``run_exclusive``, one at a time per journal, so a
        mark is never lost to a compaction. The id joins the in-memory set inside the same exclusive run, after
        the line is on disk. A failed write leaves the id out of the set and the entry in the journal, so the message
        replays after a restart; a crash after the write is already marked and does not replay."""
        await self.run_exclusive(self.mark_delivered, message_id)

    def mark_delivered_many(self, message_ids: Sequence[str]) -> None:
        """``mark_delivered`` for several ids with one open and one write."""
        if not message_ids:
            return
        with open(self._delivered_path(), "a", encoding="utf-8") as f:
            f.write("".join(message_id + "\n" for message_id in message_ids))
            f.flush()
        self._delivered.update(message_ids)
        WRITES.record("delivered")

    def note_delivered(self, message_ids: Sequence[str]) -> None:
        """Count ids as delivered in memory only; the caller queues the durable write."""
        self._delivered.update(message_ids)

    async def mark_delivered_many_async(self, message_ids: Sequence[str]) -> None:
        if not message_ids:
            return  # nothing to write: no hop to the pool, so the caller does not yield the event loop
        await self.run_exclusive(self.mark_delivered_many, tuple(message_ids))

    async def run_exclusive(self, operation: Callable[..., _T], *args: Any) -> _T:
        """Run a blocking journal operation on the file-IO pool, in call order with every other exclusive one."""
        return await file_io.run_ordered(self._delivered_path(), operation, *args)

    async def wait_for_writes(self) -> None:
        """Barrier: return once every exclusive journal operation queued before it (a delivered mark, a compaction)
        has run. The per-path lock is FIFO, so the no-op takes its turn behind them; a following ``undelivered``
        read cannot observe a mark whose write is still queued."""
        await self.run_exclusive(lambda: None)

    def _entries(self) -> list[tuple[int, dict[str, Any]]]:
        if not self._journal_path.exists():
            return []
        result = []
        for number, line in enumerate(self._journal_path.read_text(encoding="utf-8").split("\n"), 1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                envelope = MessageEnvelope.from_dict(raw)
                for value in (envelope.message_id, envelope.correlation_id, envelope.timestamp,
                              envelope.source.agent_type, envelope.source.agent_id,
                              envelope.target.agent_type, envelope.target.agent_id):
                    if not isinstance(value, str) or not value:
                        raise ValueError("identity fields must be nonempty strings")
                for address in (envelope.source, envelope.target):
                    if address.channel is not None and address.channel not in ("web", "api", *BOT_CHANNEL_TYPES):
                        raise ValueError("unknown or malformed address channel")
                if not isinstance(envelope.payload, dict) or not isinstance(envelope.metadata, dict):
                    raise ValueError("payload and metadata must be objects")
                if envelope.reply_to is not None and not isinstance(envelope.reply_to, str):
                    raise ValueError("reply_to must be a string or null")
            except (TypeError, AttributeError, json.JSONDecodeError, KeyError, ValueError) as exc:
                raise ValueError(f"invalid journal envelope at {self._journal_path}:{number}: {exc}") from exc
            result.append((number, raw))
        return result

    def _replace(self, path: Path, text: str) -> None:
        temporary = path.with_name(path.name + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            directory = os.open(self._dir, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

    def transition(self) -> None:
        """Once per runtime, seal bridge journal identities before any message can replay.

        The startup owner is single-server. Validate the complete input before either
        replacement; repeating after a crash between journal and marker is harmless.
        """
        from .message import builtin_channel_id
        from .task_notice import Notice, NotifyChannel

        marker = self._dir / "notice-identities-v1"
        if marker.exists():
            return
        kept = []
        for number, raw in self._entries():
            if raw["message_id"] not in self._delivered:
                if raw["message_type"] in _TRANSIENT:
                    continue  # Historical progress ended with its turn, exactly as before.
                payload = raw["payload"]
                notice = payload if raw["message_type"] == MessageType.CHAT_NOTICE.value else payload.get("notice")
                if notice is not None or "notice" in payload:
                    try:
                        if isinstance(notice, dict) and "channel_id" not in notice:
                            notice["channel_id"] = builtin_channel_id(NotifyChannel(notice.get("channel")).value)
                        parsed = Notice.from_payload(notice)
                        if parsed is None:
                            raise ValueError("missing or mismatched notice channel identity")
                        target = raw["target"]
                        if raw["message_type"] == MessageType.CHAT_NOTICE.value and (
                                target["agent_type"] != "channel" or target["agent_id"] != parsed.channel_id
                                or target.get("channel") != parsed.channel.value):
                            raise ValueError("notice target does not match its channel identity")
                    except (TypeError, ValueError) as exc:
                        raise ValueError(f"invalid journal notice at {self._journal_path}:{number}: {exc}") from exc
            kept.append(json.dumps(raw, ensure_ascii=False) + "\n")
        self._replace(self._journal_path, "".join(kept))
        self._replace(marker, "complete\n")

    def undelivered(self) -> list[MessageEnvelope]:
        return [MessageEnvelope.from_dict(raw) for _, raw in self._entries() if raw["message_id"] not in self._delivered]

    def claim_notice(self, envelope: MessageEnvelope, notice: str) -> bool:
        """Checkpoint an at-most-once notice with the held message; compaction retains its claim on replay."""
        entries = self._entries()
        claims = list(envelope.metadata.get("notice_claims", []))
        for _, raw in entries:
            if raw["message_id"] == envelope.message_id:
                claims = list(raw["metadata"].get("notice_claims", []))
                break
        if notice in claims:
            return False
        claims.append(notice)
        found = False
        for _, raw in entries:
            if raw["message_id"] == envelope.message_id:
                raw["metadata"]["notice_claims"] = claims
                found = True
        if found:
            self._replace(self._journal_path, "".join(json.dumps(raw, ensure_ascii=False) + "\n"
                                                     for _, raw in entries))
        envelope.metadata["notice_claims"] = claims
        return True

    def mark_consumed(self, message_id: str, turn_id: str) -> bool:
        """Record that ``message_id`` was consumed natively into turn ``turn_id``; False when it is not stored."""
        entries = self._entries()
        found = False
        for _, raw in entries:
            if raw["message_id"] == message_id:
                raw["metadata"][CONSUMED_INTO] = turn_id
                found = True
        if found:
            self._replace(self._journal_path, "".join(json.dumps(raw, ensure_ascii=False) + "\n"
                                                     for _, raw in entries))
        return found

    def _sent_with_cards_dir(self) -> Path:
        return self._dir / "sent-with-cards"

    def _card_accepted_dir(self) -> Path:
        return self._dir / "card-accepted"

    def repair_partial_card_append(self) -> None:
        """Drop a torn trailing line left by a crash during a card append, before the journal is validated.

        The intent still names every card. A torn line is removed only when that intent still owes a card that is
        not a complete line, so an unrelated corrupt line is left for validation to refuse. A trailing envelope that
        is already valid JSON keeps its missing newline.
        """
        path = self._journal_path
        if not path.exists():
            return
        raw = path.read_bytes()
        if not raw or raw.endswith(b"\n"):
            return
        directory = self._sent_with_cards_dir()
        if not directory.is_dir():
            return
        owed: set[str] = set()
        for intent in sorted(directory.glob("*.json")):
            try:
                payload = json.loads(intent.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            cards = payload.get("cards") if isinstance(payload, dict) else None
            if not isinstance(cards, list):
                continue
            for card in cards:
                if isinstance(card, dict) and isinstance(card.get("message_id"), str):
                    owed.add(card["message_id"])
        if not owed:
            return
        head, separator, tail = raw.rpartition(b"\n")
        complete = head + separator if separator else b""
        present: set[str] = set()
        if complete:
            try:
                text = complete.decode("utf-8")
            except UnicodeError:
                return
            for line in text.split("\n"):
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    return
                if isinstance(item, dict) and isinstance(item.get("message_id"), str):
                    present.add(item["message_id"])
        if owed <= present:
            return
        try:
            tail_text = tail.decode("utf-8")
            parsed = json.loads(tail_text)
        except (UnicodeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("message_id"), str):
            self._replace(path, (complete.decode("utf-8") if complete else "") + tail_text + "\n")
            return
        self._replace(path, complete.decode("utf-8") if complete else "")

    def stage_card_accepted(self, message_id: str, evidence: dict[str, Any]) -> None:
        """Durably record acceptance before the journal lock is taken.

        The file is the commit point. A stop while the journal line is still waiting for the lock leaves it for
        shutdown or the next start, so the card is not sent again.
        """
        if not isinstance(message_id, str) or not message_id:
            raise ValueError("card acceptance needs a message id")
        if not isinstance(evidence, dict):
            raise TypeError("card acceptance evidence must be an object")
        directory = self._card_accepted_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{hashlib.sha256(message_id.encode()).hexdigest()}.json"
        self._replace(path, json.dumps({"message_id": message_id, "accepted": dict(evidence)}, ensure_ascii=False))
        self._fsync_dir(directory)

    def apply_card_accepted(self) -> None:
        """Copy staged acceptance onto the journal line, then drop the stage. Repeating it does not send the card."""
        directory = self._card_accepted_dir()
        if not directory.is_dir():
            return
        for path in sorted(directory.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"invalid card acceptance at {path}") from exc
            if not isinstance(payload, dict):
                raise ValueError(f"invalid card acceptance at {path}")
            message_id, evidence = payload.get("message_id"), payload.get("accepted")
            if not isinstance(message_id, str) or not isinstance(evidence, dict):
                raise ValueError(f"invalid card acceptance at {path}")
            if self.note_card_accepted(message_id, evidence) or message_id in self._delivered:
                path.unlink()
        self._fsync_dir(directory)

    def stage_sent_with_cards(self, parent_id: str, cards: Sequence[dict[str, Any]]) -> None:
        """Write the answer's delivered mark and its card units before taking the journal lock.

        The file is the commit point. A crash while the apply is still waiting for the lock leaves it for the next
        start, so the answer is not sent again and the cards are not lost.
        """
        directory = self._sent_with_cards_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{hashlib.sha256(parent_id.encode()).hexdigest()}.json"
        self._replace(path, json.dumps({"settle": [parent_id], "cards": list(cards)}, ensure_ascii=False))
        self._fsync_dir(directory)

    def _append_complete(self, envelopes: Sequence[MessageEnvelope]) -> None:
        """Append complete envelopes in one replace, so a crash cannot leave a torn journal line."""
        if not envelopes:
            return
        existing = self._journal_path.read_text(encoding="utf-8") if self._journal_path.exists() else ""
        if existing and not existing.endswith("\n"):
            existing += "\n"
        self._replace(self._journal_path, existing + "".join(
            json.dumps(envelope.to_dict(), ensure_ascii=False) + "\n" for envelope in envelopes))
        for _envelope in envelopes:
            WRITES.record("append")

    def apply_sent_with_cards(self) -> None:
        """Append any card units the intent names that are not in the journal yet, fsync the parent's delivered mark,
        then drop the intent. Repeating it does not append a card twice.

        A torn trailing line from a crash during an earlier append is removed first, and only when this intent still
        owes a card. The cards that are missing are then written together, so this apply itself cannot tear a line.
        """
        self.repair_partial_card_append()
        directory = self._sent_with_cards_dir()
        if not directory.is_dir():
            return
        present = {raw["message_id"] for _, raw in self._entries()} if self._journal_path.exists() else set()
        for path in sorted(directory.glob("*.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError(f"invalid sent-with-cards intent at {path}")
            cards, settle = payload.get("cards"), payload.get("settle")
            if not isinstance(cards, list) or not isinstance(settle, list):
                raise ValueError(f"invalid sent-with-cards intent at {path}")
            missing: list[MessageEnvelope] = []
            for card in cards:
                if not isinstance(card, dict) or not isinstance(card.get("message_id"), str):
                    raise ValueError(f"invalid sent-with-cards card at {path}")
                if card["message_id"] in present:
                    continue
                missing.append(MessageEnvelope.from_dict(card))
                present.add(card["message_id"])
            self._append_complete(missing)
            self._mark_durable([item for item in settle if isinstance(item, str) and item])
            path.unlink()
        self._fsync_dir(directory)

    def _mark_durable(self, message_ids: Sequence[str]) -> None:
        """Append ids to delivered.txt and fsync before they count as delivered. ``mark_delivered_many`` does not."""
        pending = [message_id for message_id in message_ids if message_id not in self._delivered]
        if not pending:
            return
        fd = os.open(self._delivered_path(), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            for message_id in pending:
                os.write(fd, (message_id + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        self._delivered.update(pending)
        WRITES.record("delivered")

    def _fsync_dir(self, directory: Path) -> None:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def note_card_accepted(self, message_id: str, evidence: dict[str, Any]) -> bool:
        """Record that the platform accepted this card unit, on its journal line. False when the unit is not stored."""
        if not isinstance(evidence, dict):
            raise TypeError("card acceptance evidence must be an object")
        entries = self._entries()
        found = False
        for _, raw in entries:
            if raw["message_id"] != message_id:
                continue
            follow = raw.get("metadata", {}).get("card_follow_up")
            if isinstance(follow, dict):
                follow["accepted"] = dict(evidence)
                found = True
        if found:
            self._replace(self._journal_path, "".join(json.dumps(raw, ensure_ascii=False) + "\n"
                                                     for _, raw in entries))
        return found

    def compact(self) -> None:
        """Remove delivered entries only after validating the complete journal."""
        if not self._journal_path.exists():
            return
        kept = [json.dumps(raw, ensure_ascii=False) + "\n" for _, raw in self._entries()
                if raw["message_id"] not in self._delivered]
        self._replace(self._journal_path, "".join(kept))
        self._delivered.clear()
        self._delivered_path().unlink(missing_ok=True)


class MessageBus:
    """In-process async message bus with filesystem durability."""

    def __init__(self, runtime_root: Path) -> None:
        self.runtime_root = runtime_root
        self._queues: dict[str, asyncio.Queue[MessageEnvelope]] = {}
        self._topic_subscribers: dict[str, list[Callable[[MessageEnvelope], Any]]] = {}
        self._topic_consumers: dict[str, list[Callable[[MessageEnvelope], bool]]] = {}
        self._journal = MessageJournal(runtime_root / ".local" / "agent-bus")
        self._reply_futures: dict[str, asyncio.Future[MessageEnvelope]] = {}
        self._started = False
        self._journal_executor: ThreadPoolExecutor | None = None
        self._journal_lock = asyncio.Lock()
        self._queued_before_start: set[str] = set()
        self._settling: set[asyncio.Task[None]] = set()

    @property
    def journal(self) -> MessageJournal:
        return self._journal

    async def settle(self, message_id: str) -> None:
        """Mark a message delivered although it is still queued (the user stopped it): a restart does not replay it.
        Returns once the mark is on disk."""
        await self._journal.mark_delivered_async(message_id)

    async def settle_many(self, message_ids: Sequence[str]) -> None:
        """``settle`` for several messages in one journal write."""
        await self._journal.mark_delivered_many_async(message_ids)

    def settle_soon(self, message_ids: Sequence[str]) -> None:
        """``settle_many`` without waiting, for a caller that must not yield (the stop path: the turn has to be told
        to stop and the replies queued before anything else runs). The ids count as delivered at once; the mark is
        written in call order among ``settle_soon`` calls, and ``shutdown`` waits for it. A failed or not yet landed
        write replays only after a crash; a graceful shutdown's compaction drops the entry by the in-memory set."""
        async def mark() -> None:
            try:
                await self._journal.mark_delivered_many_async(ids)
            except Exception:
                logger.warning("could not mark %d stopped messages delivered; a restart may replay them", len(ids),
                               exc_info=True)

        ids = tuple(message_ids)
        # Counts as delivered in this process at once, so a shutdown compaction does not depend on the write having
        # finished; the queued write is what a restart after a crash sees.
        self._journal.note_delivered(ids)
        task = asyncio.get_running_loop().create_task(mark())
        self._settling.add(task)
        task.add_done_callback(self._settling.discard)

    async def settle_handled_many(self, envelopes: Sequence[MessageEnvelope]) -> None:
        """``settle_handled`` for several messages in one journal write."""
        await self._journal.mark_delivered_many_async([e.message_id for e in envelopes if _journaled(e)])

    async def settle_handled(self, envelope: MessageEnvelope) -> None:
        """A message from a ``settle=False`` subscription has been handled: marked delivered as ``subscribe`` would
        have marked it (a transient one never is)."""
        if _journaled(envelope):
            await self._journal.mark_delivered_async(envelope.message_id)

    async def wait_for_delivered(self) -> None:
        """Barrier for a reader of ``undelivered``: return once every delivered mark queued so far has run, including
        the stop path's fire-and-forget ``settle_soon`` writes and the off-loop ``settle_handled`` ones."""
        if self._settling:
            await asyncio.gather(*self._settling, return_exceptions=True)
        await self._journal.wait_for_writes()

    async def _journal_io(self, operation: Callable[..., _T], *args: Any) -> _T:
        if self._journal_executor is None:
            self._journal_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="message-journal")
        return await asyncio.get_running_loop().run_in_executor(self._journal_executor, operation, *args)

    async def start(self) -> None:
        async with self._journal_lock:
            # Finish any pre-start or cancelled append before reading/replacing it.
            await self._journal_io(lambda: None)
            await self._start()

    async def _start(self) -> None:
        """Replay undelivered messages from the journal, then compact it.

        Messages for per-task agents are dropped instead: replaying them would
        re-run work for tasks that were stopped when the server restarted.
        """
        journal = self._journal
        # A torn card line must be repaired before transition validates the journal, or startup never reaches the
        # intent and the outbound queue does not open.
        await self._journal_io(journal.repair_partial_card_append)
        await journal.run_exclusive(journal.transition)
        # An intent staged before a crash has the answer's mark and its card units. Apply it before the scan, so the
        # answer is not queued again and the cards are. Staged acceptance is applied after the card lines exist.
        await self._journal_io(journal.apply_sent_with_cards)
        await self._journal_io(journal.apply_card_accepted)
        replay: list[MessageEnvelope] = []
        dropped = 0
        for envelope in await journal.run_exclusive(journal.undelivered):
            # Channels can receive during startup checks, before journal replay.
            # Keep their queued messages durable without delivering them a second time.
            if envelope.message_id in self._queued_before_start:
                continue
            if envelope.target.agent_type in _PER_TASK_AGENT_TYPES:
                await journal.mark_delivered_async(envelope.message_id)
                dropped += 1
            elif envelope.metadata.get(CONSUMED_INTO):
                await journal.mark_delivered_async(envelope.message_id)
                logger.info("not replaying message %s: already consumed into turn %s", envelope.message_id,
                            envelope.metadata[CONSUMED_INTO])
            else:
                replay.append(envelope)
        if dropped:
            logger.info("dropped %d undelivered messages for per-task agents of a previous run", dropped)
        if replay:
            logger.info("replaying %d undelivered messages from journal", len(replay))
            for envelope in replay:
                await self._deliver(envelope, journaled=True)
        await journal.run_exclusive(journal.compact)
        self._started = True
        self._queued_before_start.clear()

    async def claim_message_notice(self, envelope: MessageEnvelope, notice: str) -> bool:
        """Durably claim a notice before sending it, serialized with journal append and compaction."""
        async with self._journal_lock:
            return await self._journal_io(self._journal.claim_notice, envelope, notice)

    async def mark_consumed(self, envelope: MessageEnvelope, turn_id: str) -> None:
        """Durably record that a running turn took this message as input, serialized with append and compaction."""
        envelope.metadata[CONSUMED_INTO] = turn_id
        async with self._journal_lock:
            await self._journal_io(self._journal.mark_consumed, envelope.message_id, turn_id)

    async def publish(self, envelope: MessageEnvelope) -> None:
        """Publish a message. Journaled before delivery for crash recovery (a status is not: ``_TRANSIENT``)."""
        journaled = _journaled(envelope)
        if journaled:
            # The lock also keeps replay/compaction from racing a write, including
            # a write whose publisher was cancelled while fsync was in flight.
            async with self._journal_lock:
                await self._journal_io(self._journal.append, envelope)
                await self._deliver(envelope, journaled=True)
        else:
            await self._deliver(envelope)

    async def remember_for_replay(self, envelopes: Sequence[MessageEnvelope]) -> None:
        """Append envelopes the next start replays, without queueing them for this process.

        An empty list returns without waiting. The appends share one journal lock so a compaction cannot drop a line
        that is still being written; they do not take the delivered-mark lock.
        """
        kept = [envelope for envelope in envelopes if _journaled(envelope)]
        if not kept:
            return
        async with self._journal_lock:
            for envelope in kept:
                await self._journal_io(self._journal.append, envelope)

    async def commit_sent_with_cards(self, parent_id: str, cards: Sequence[MessageEnvelope]) -> None:
        """Make the answer's delivered mark and its card units durable together.

        The intent is staged before the journal lock. A stop while the apply waits does not cancel that apply, and a
        crash at the same wait leaves the intent for the next start. A stage that fails leaves the answer unmarked.
        """
        payloads = [envelope.to_dict() for envelope in cards if _journaled(envelope)]
        if not payloads:
            self.settle_soon([parent_id])
            return

        async def commit() -> None:
            try:
                await self._journal_io(self._journal.stage_sent_with_cards, parent_id, payloads)
                async with self._journal_lock:
                    await self._journal_io(self._journal.apply_sent_with_cards)
            except Exception:
                logger.warning("could not commit a delivered answer with its cards; a restart sends the answer again",
                               exc_info=True)
                raise

        task = asyncio.get_running_loop().create_task(commit())
        self._settling.add(task)
        task.add_done_callback(self._settling.discard)
        await asyncio.shield(task)

    async def note_card_accepted(self, message_id: str, evidence: dict[str, Any]) -> None:
        """Durably record that a card unit was accepted, serialized with append and compaction.

        The acceptance file is written before the journal lock, and that write is not cancelled with the caller.
        The lock wait after it is cancellable. A stop there leaves the file; shutdown or the next start copies it
        onto the journal line, and the card is not sent again. The plain-text fallback uses this same wait.
        """
        async def stage() -> None:
            await self._journal_io(self._journal.stage_card_accepted, message_id, evidence)

        task = asyncio.get_running_loop().create_task(stage())
        self._settling.add(task)
        task.add_done_callback(self._settling.discard)
        await asyncio.shield(task)
        async with self._journal_lock:
            await self._journal_io(self._journal.apply_card_accepted)

    async def _deliver(self, envelope: MessageEnvelope, *, journaled: bool = False) -> None:
        msg_type = envelope.message_type.value if isinstance(envelope.message_type, MessageType) else envelope.message_type
        consumed = self._hand_to_consumer(envelope, msg_type)
        if not consumed:
            await self.get_queue(envelope.target.agent_id).put(envelope)
            if journaled and not self._started:
                self._queued_before_start.add(envelope.message_id)

        # Resolve any pending request-reply futures
        if envelope.reply_to and envelope.reply_to in self._reply_futures:
            future = self._reply_futures.pop(envelope.reply_to)
            if not future.done():
                future.set_result(envelope)

        # Notify topic subscribers
        for callback in self._topic_subscribers.get(msg_type, []):
            try:
                callback(envelope)
            except Exception:
                logger.exception("topic subscriber error for %s", msg_type)

        # Last, so the reply future and observers never wait on (or are skipped by a cancellation during) the write.
        if consumed and journaled:
            await self._journal.mark_delivered_async(envelope.message_id)

    def _hand_to_consumer(self, envelope: MessageEnvelope, msg_type: str) -> bool:
        for callback in self._topic_consumers.get(msg_type, []):
            try:
                if callback(envelope):
                    return True
            except Exception:
                logger.exception("topic consumer error for %s", msg_type)
        return False

    def get_queue(self, agent_id: str) -> asyncio.Queue[MessageEnvelope]:
        """Get or create the message queue for an agent."""
        if agent_id not in self._queues:
            self._queues[agent_id] = asyncio.Queue()
        return self._queues[agent_id]

    async def subscribe(self, agent_id: str, *, settle: bool = True) -> AsyncIterator[MessageEnvelope]:
        """Yield messages for the given agent. Marks each as delivered after yield; with ``settle=False`` the caller
        settles each one (``settle``) once it has handled it, so one handed on and not finished replays at restart."""
        q = self.get_queue(agent_id)
        while True:
            envelope = await q.get()
            yield envelope
            if settle and _journaled(envelope):
                await self._journal.mark_delivered_async(envelope.message_id)

    async def request(
        self,
        envelope: MessageEnvelope,
        timeout: float = 300.0,
    ) -> MessageEnvelope:
        """Send a message and wait for a reply (matched by reply_to == message_id)."""
        future: asyncio.Future[MessageEnvelope] = asyncio.get_event_loop().create_future()
        self._reply_futures[envelope.message_id] = future
        try:
            await self.publish(envelope)
            # Not asyncio.wait_for: in Python 3.11 it returns the reply when a cancellation (a stop) arrives with
            # it, and the stop's cancellation is lost.
            async with asyncio.timeout(timeout):
                return await future
        finally:
            self._reply_futures.pop(envelope.message_id, None)

    def subscribe_topic(
        self,
        message_type: str | MessageType,
        callback: Callable[[MessageEnvelope], Any],
        *,
        consumes: bool = False,
    ) -> None:
        """Register a topic subscriber.

        An observer (the default) sees each message while it is still queued
        for its target. A consumer takes delivery: when its callback returns
        True, the message is marked delivered and is not queued for its target.
        """
        key = message_type.value if isinstance(message_type, MessageType) else message_type
        subscribers = self._topic_consumers if consumes else self._topic_subscribers
        subscribers.setdefault(key, []).append(callback)

    def unsubscribe_topic(
        self,
        message_type: str | MessageType,
        callback: Callable[[MessageEnvelope], Any],
    ) -> None:
        key = message_type.value if isinstance(message_type, MessageType) else message_type
        for subscribers in (self._topic_subscribers, self._topic_consumers):
            subs = subscribers.get(key, [])
            if callback in subs:
                subs.remove(callback)

    async def drain_queue(self, agent_id: str) -> list[MessageEnvelope]:
        """Non-blocking drain of all queued messages for an agent."""
        q = self.get_queue(agent_id)
        result: list[MessageEnvelope] = []
        while not q.empty():
            try:
                result.append(q.get_nowait())
            except asyncio.QueueEmpty:
                break
        await self._journal.mark_delivered_many_async([envelope.message_id for envelope in result])
        return result

    def take_queue(self, agent_id: str) -> list[MessageEnvelope]:
        """Remove every queued message for an agent and return them, not marked delivered: the caller settles
        each one (``settle``) once it is dealt with, so a crash in between replays it."""
        q = self._queues.get(agent_id)
        result: list[MessageEnvelope] = []
        while q is not None and not q.empty():
            try:
                result.append(q.get_nowait())
            except asyncio.QueueEmpty:
                break
        return result

    def queue_ids(self) -> list[str]:
        """The ids of the agents that have a queue."""
        return list(self._queues)

    def pending_count(self, agent_id: str) -> int:
        q = self._queues.get(agent_id)
        return q.qsize() if q else 0

    async def shutdown(self) -> None:
        """Graceful shutdown: finish delivered marks, apply any staged card commit, then compact the journal.

        The waits run before the journal lock. A commit task takes that lock to apply, so waiting for it while the
        lock is held would deadlock.
        """
        pending = tuple(task for task in tuple(self._settling) if not task.done())
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        async with self._journal_lock:
            try:
                # A barrier is required even before start: channels can publish
                # during startup, and cancelled publishers may still be writing.
                await self._journal_io(lambda: None)
                await self._journal_io(self._journal.repair_partial_card_append)
                await self._journal_io(self._journal.apply_sent_with_cards)
                await self._journal_io(self._journal.apply_card_accepted)
                if self._started:
                    await self._journal.run_exclusive(self._journal.compact)
                self._started = False
            finally:
                if self._journal_executor is not None:
                    self._journal_executor.shutdown(wait=False)
                    self._journal_executor = None
