"""In-process async message bus with JSONL journal for crash recovery.

No external dependencies (no Redis/RabbitMQ). Looper is a single-machine
developer tool — an in-process asyncio bus is the right fit.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Sequence, TypeVar

from . import file_io
from .message import BOT_CHANNEL_TYPES, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType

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

JOURNAL_FLUSH_INTERVAL_SECONDS = 0.1
JOURNAL_FLUSH_BATCH_THRESHOLD = 64
JOURNAL_COMPACT_MIN_LINES = 2000
JOURNAL_COMPACT_LIVE_RATIO = 0.4
_DELTA_OPS = frozenset({"claim_notice", "checkpoint_answer", "mark_consumed", "reply_parts"})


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
        self._delivered_fd: int | None = None
        self._journal_fd: int | None = None
        self._journal_io_lock = threading.Lock()
        self._dirty_writes = 0
        self._total_lines = 0
        self._live_meta: dict[str, dict[str, Any]] = {}
        self._index_loaded = False
        self._compact_min_lines = JOURNAL_COMPACT_MIN_LINES
        self._compact_live_ratio = JOURNAL_COMPACT_LIVE_RATIO
        self._load_delivered()

    def _delivered_path(self) -> Path:
        return self._dir / "delivered.txt"

    def close_delivered(self) -> None:
        """Close the kept append descriptor for ``delivered.txt`` (called before unlink or on shutdown)."""
        fd = self._delivered_fd
        self._delivered_fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def close_journal(self, *, flush: bool = True) -> None:
        """Optionally fsync pending writes and close the kept append descriptor for ``journal.jsonl``."""
        with self._journal_io_lock:
            fd = self._journal_fd
            dirty = self._dirty_writes
            self._journal_fd = None
            self._dirty_writes = 0
            if fd is not None:
                try:
                    if flush and dirty > 0:
                        os.fsync(fd)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass

    def flush_journal(self) -> None:
        """Group-commit any buffered journal writes with a single ``os.fsync``."""
        with self._journal_io_lock:
            fd = self._journal_fd
            if fd is not None and self._dirty_writes > 0:
                os.fsync(fd)
                self._dirty_writes = 0

    def has_pending_flush(self) -> bool:
        return self._dirty_writes > 0

    def maybe_needs_compaction(self) -> bool:
        """Lock-free integer fast-path check safe to call from the event loop thread."""
        return self._total_lines >= self._compact_min_lines

    def needs_compaction(self) -> bool:
        """Check whether the journal should be compacted (run off-loop serialized with journal mutations)."""
        if self._total_lines < self._compact_min_lines:
            return False
        live = sum(1 for mid in self._live_meta if mid not in self._delivered)
        return (live / self._total_lines) < self._compact_live_ratio

    def __del__(self) -> None:
        self.close_delivered()
        self.close_journal(flush=False)

    def _append_journal(self, data: bytes, *, sync: bool = False) -> None:
        """Append ``data`` to ``journal.jsonl`` via a kept ``O_APPEND`` descriptor.

        When ``sync=True`` (used by ``append`` and WAL group-commit ``append_batch``), durability is
        committed with ``os.fsync()`` before returning. Metadata deltas use ``sync=False`` so bytes
        land in the OS page cache immediately and are group-flushed periodically or on shutdown.
        """
        with self._journal_io_lock:
            fd = self._journal_fd
            if fd is None:
                fd = self._journal_fd = os.open(
                    self._journal_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            view = memoryview(data)
            written = 0
            try:
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError("short write to journal.jsonl")
                    written += n
                if sync:
                    os.fsync(fd)
                    self._dirty_writes = 0
                else:
                    self._dirty_writes += 1
                    if self._dirty_writes >= JOURNAL_FLUSH_BATCH_THRESHOLD:
                        os.fsync(fd)
                        self._dirty_writes = 0
            except OSError:
                self._journal_fd = None
                self._dirty_writes = 0
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise

    def _append_delivered(self, data: bytes) -> None:
        """Append ``data`` to ``delivered.txt`` via a kept ``O_APPEND`` descriptor so each batch avoids a per-call
        ``open``/``close`` syscall while remaining immediately readable to a fresh process on ``SIGKILL``."""
        fd = self._delivered_fd
        if fd is None:
            fd = self._delivered_fd = os.open(
                self._delivered_path(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        view = memoryview(data)
        written = 0
        try:
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to delivered.txt")
                written += n
        except OSError:
            self.close_delivered()
            raise

    def _load_delivered(self) -> None:
        path = self._delivered_path()
        if path.exists():
            self._delivered = set(path.read_text().splitlines())

    def append(self, envelope: MessageEnvelope) -> None:
        line = json.dumps(envelope.to_dict(), ensure_ascii=False)
        self._append_journal((line + "\n").encode("utf-8"), sync=True)
        self._live_meta[envelope.message_id] = copy.deepcopy(envelope.metadata)
        self._total_lines += 1
        WRITES.record("append")

    def append_batch(self, envelopes: Sequence[MessageEnvelope]) -> None:
        """WAL group-commit several envelopes in one ``os.write`` + one ``os.fsync``."""
        if not envelopes:
            return
        payload = "".join(
            json.dumps(envelope.to_dict(), ensure_ascii=False) + "\n" for envelope in envelopes
        ).encode("utf-8")
        self._append_journal(payload, sync=True)
        for envelope in envelopes:
            self._live_meta[envelope.message_id] = copy.deepcopy(envelope.metadata)
            WRITES.record("append")
        self._total_lines += len(envelopes)

    def mark_delivered(self, message_id: str) -> None:
        """Blocking: durable first, visible second. Code on the event loop uses ``mark_delivered_async``."""
        self._append_delivered((message_id + "\n").encode("utf-8"))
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
        """``mark_delivered`` for several ids with one write."""
        if not message_ids:
            return
        self._append_delivered("".join(message_id + "\n" for message_id in message_ids).encode("utf-8"))
        self._delivered.update(message_ids)
        WRITES.record("delivered")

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

    @staticmethod
    def _apply_delta(metadata: dict[str, Any], delta: dict[str, Any]) -> None:
        op = delta["_delta"]
        if op == "claim_notice":
            notice = delta["notice"]
            claims = list(metadata.get("notice_claims", []))
            if notice not in claims:
                claims.append(notice)
                metadata["notice_claims"] = claims
        elif op == "checkpoint_answer":
            state = delta["state"]
            previous = metadata.get("answer_delivery", {})
            position = (state.get("card_index", -1), state.get("next_part", 0))
            stored = (previous.get("card_index", -1), previous.get("next_part", 0))
            if position >= stored:
                metadata["answer_delivery"] = copy.deepcopy(state)
        elif op == "mark_consumed":
            metadata[CONSUMED_INTO] = delta["turn_id"]
        elif op == "reply_parts":
            sent = set(delta.get("sent") or ())
            updates = delta.get("stages") or {}
            completed = sent.union(metadata.get("delivered_reply_parts", ()))
            if completed:
                metadata["delivered_reply_parts"] = sorted(completed)
            progress = {**metadata.get("reply_part_stages", {}), **updates}
            for part in sent:
                progress.pop(part, None)
            if progress:
                metadata["reply_part_stages"] = progress
            else:
                metadata.pop("reply_part_stages", None)

    def _entries(self) -> list[tuple[int, dict[str, Any]]]:
        if not self._journal_path.exists():
            self._live_meta = {}
            self._total_lines = 0
            self._index_loaded = True
            return []
        folded: OrderedDict[str, tuple[int, dict[str, Any]]] = OrderedDict()
        line_count = 0
        for number, line in enumerate(self._journal_path.read_text(encoding="utf-8").split("\n"), 1):
            if not line.strip():
                continue
            line_count += 1
            try:
                raw = json.loads(line)
                if isinstance(raw, dict) and "_delta" in raw:
                    op = raw.get("_delta")
                    message_id = raw.get("message_id")
                    if op not in _DELTA_OPS or not isinstance(message_id, str) or not message_id:
                        raise ValueError("malformed journal delta record")
                    if op == "claim_notice" and not isinstance(raw.get("notice"), str):
                        raise ValueError("claim_notice delta requires string notice")
                    if op == "checkpoint_answer" and not isinstance(raw.get("state"), dict):
                        raise ValueError("checkpoint_answer delta requires dict state")
                    if op == "mark_consumed" and not isinstance(raw.get("turn_id"), str):
                        raise ValueError("mark_consumed delta requires string turn_id")
                    if op == "reply_parts" and (
                        not isinstance(raw.get("sent", []), list) or not isinstance(raw.get("stages", {}), dict)
                    ):
                        raise ValueError("reply_parts delta requires list sent and dict stages")
                    existing = folded.get(message_id)
                    if existing is not None:
                        self._apply_delta(existing[1]["metadata"], raw)
                    continue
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
            folded[envelope.message_id] = (number, raw)
        self._live_meta = {mid: copy.deepcopy(raw["metadata"]) for mid, (_, raw) in folded.items()}
        self._total_lines = line_count
        self._index_loaded = True
        return list(folded.values())

    def _ensure_index(self) -> None:
        if not self._index_loaded:
            self._entries()

    def _replace(self, path: Path, text: str) -> None:
        if path == self._journal_path:
            self.close_journal(flush=False)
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
        self._total_lines = len(kept)
        self._replace(marker, "complete\n")

    def undelivered(self) -> list[MessageEnvelope]:
        return [MessageEnvelope.from_dict(raw) for _, raw in self._entries() if raw["message_id"] not in self._delivered]

    def claim_notice(self, envelope: MessageEnvelope, notice: str) -> bool:
        """Checkpoint an at-most-once notice with the held message via an append-only delta."""
        self._ensure_index()
        stored_meta = self._live_meta.get(envelope.message_id)
        claims = list((stored_meta if stored_meta is not None else envelope.metadata).get("notice_claims", []))
        if notice in claims:
            return False
        claims.append(notice)
        if stored_meta is not None:
            delta = json.dumps({"_delta": "claim_notice", "message_id": envelope.message_id, "notice": notice},
                               ensure_ascii=False)
            self._append_journal((delta + "\n").encode("utf-8"), sync=True)
            stored_meta["notice_claims"] = list(claims)
            self._total_lines += 1
        envelope.metadata["notice_claims"] = claims
        return True

    def checkpoint_answer(self, envelope: MessageEnvelope, state: dict) -> None:
        """Checkpoint answer delivery progress via an append-only delta."""
        self._ensure_index()
        stored_meta = self._live_meta.get(envelope.message_id)
        if stored_meta is not None:
            previous = stored_meta.get("answer_delivery", {})
            # A new card starts its text parts at zero. Within the same body or card,
            # a snapshot taken before a receipt cannot replace the accepted progress.
            position = (state.get("card_index", -1), state.get("next_part", 0))
            stored = (previous.get("card_index", -1), previous.get("next_part", 0))
            if position < stored:
                state = previous
            else:
                delta = json.dumps({"_delta": "checkpoint_answer", "message_id": envelope.message_id, "state": state},
                                   ensure_ascii=False)
                self._append_journal((delta + "\n").encode("utf-8"), sync=True)
                stored_meta["answer_delivery"] = copy.deepcopy(state)
                self._total_lines += 1
        envelope.metadata["answer_delivery"] = state

    def mark_consumed(self, message_id: str, turn_id: str) -> bool:
        """Record that ``message_id`` was consumed natively into turn ``turn_id``; False when it is not stored."""
        self._ensure_index()
        stored_meta = self._live_meta.get(message_id)
        if stored_meta is None:
            return False
        delta = json.dumps({"_delta": "mark_consumed", "message_id": message_id, "turn_id": turn_id},
                           ensure_ascii=False)
        self._append_journal((delta + "\n").encode("utf-8"), sync=True)
        stored_meta[CONSUMED_INTO] = turn_id
        self._total_lines += 1
        return True

    def mark_consumed_many(self, message_ids: Sequence[str], turn_id: str) -> int:
        """Record in one journal write that every stored id in ``message_ids`` was consumed into ``turn_id``."""
        self._ensure_index()
        targets = [mid for mid in dict.fromkeys(message_ids) if mid in self._live_meta]
        if not targets:
            return 0
        payload = "".join(
            json.dumps({"_delta": "mark_consumed", "message_id": mid, "turn_id": turn_id}, ensure_ascii=False) + "\n"
            for mid in targets
        ).encode("utf-8")
        self._append_journal(payload, sync=True)
        for mid in targets:
            self._live_meta[mid][CONSUMED_INTO] = turn_id
        self._total_lines += len(targets)
        return len(targets)

    def compact(self) -> None:
        """Remove delivered entries and fold append-only deltas after validating the complete journal."""
        if not self._journal_path.exists():
            return
        entries = self._entries()
        kept_rows = [raw for _, raw in entries if raw["message_id"] not in self._delivered]
        kept = [json.dumps(raw, ensure_ascii=False) + "\n" for raw in kept_rows]
        self._replace(self._journal_path, "".join(kept))
        self._delivered.clear()
        self.close_delivered()
        self._delivered_path().unlink(missing_ok=True)
        self._live_meta = {raw["message_id"]: copy.deepcopy(raw["metadata"]) for raw in kept_rows}
        self._total_lines = len(kept_rows)
        self._index_loaded = True

    def save_reply_parts(self, parts: dict[str, set[str]], stages: dict[str, dict[str, str]]) -> None:
        """Keep receipts and interrupted send stages on the remaining envelopes via append-only deltas."""
        self._ensure_index()
        lines: list[str] = []
        for message_id, metadata in self._live_meta.items():
            sent = parts.get(message_id, set())
            updates = stages.get(message_id, {})
            if sent or updates:
                delta = {
                    "_delta": "reply_parts",
                    "message_id": message_id,
                    "sent": sorted(sent),
                    "stages": dict(updates),
                }
                self._apply_delta(metadata, delta)
                lines.append(json.dumps(delta, ensure_ascii=False) + "\n")
        if lines:
            self._append_journal("".join(lines).encode("utf-8"), sync=True)
            self._total_lines += len(lines)


class Settlement:
    """Awaitable handle for a bus-owned write-through settlement batch.

    Registered synchronously so caller cancellation from the first await onward does not drop the
    journal write. Awaiting it returns ``True`` once ``delivered.txt`` is flushed (or for an empty
    batch), and ``False`` if writing the marker failed.
    """

    def __init__(self, message_ids: tuple[str, ...], task: asyncio.Task[bool] | None) -> None:
        self.message_ids = message_ids
        self._task = task

    @property
    def done(self) -> bool:
        return True if self._task is None else self._task.done()

    @property
    def ok(self) -> bool:
        if self._task is None:
            return True
        if not self._task.done() or self._task.cancelled() or self._task.exception() is not None:
            return False
        return bool(self._task.result())

    async def wait(self) -> bool:
        if self._task is None:
            return True
        if self._task.done():
            return self.ok
        return await asyncio.shield(self._task)

    def __await__(self):
        return self.wait().__await__()


class MessageBus:
    """In-process async message bus with filesystem durability."""

    def __init__(self, runtime_root: Path) -> None:
        self.runtime_root = runtime_root
        self._queues: dict[str, asyncio.Queue[MessageEnvelope]] = {}
        self._pending_task_starts: dict[str, str] = {}
        self._topic_subscribers: dict[str, list[Callable[[MessageEnvelope], Any]]] = {}
        self._topic_consumers: dict[str, list[Callable[[MessageEnvelope], bool]]] = {}
        self._journal = MessageJournal(runtime_root / ".local" / "agent-bus")
        self._reply_futures: dict[str, asyncio.Future[MessageEnvelope]] = {}
        self._started = False
        self._journal_executor: ThreadPoolExecutor | None = None
        self._journal_lock = asyncio.Lock()
        self._queued_before_start: set[str] = set()
        self._settling: set[asyncio.Task[bool]] = set()
        self._failed_settlements: set[str] = set()
        self._batch_settled_skip: set[str] = set()
        self._answer_checkpoints: set[asyncio.Task[None]] = set()
        # A channel send has returned and the outbound loop has not settled yet. A stop during that gap moves the
        # ids into ``_sent_during_shutdown``, so shutdown retries them if the queued write fails.
        self._send_returned: set[str] = set()
        self._sent_during_shutdown: set[str] = set()
        self._reply_parts: dict[str, set[str]] = {}
        self._reply_part_stages: dict[str, dict[str, str]] = {}
        self._save_reply_parts = False
        self._flush_task: asyncio.Task[None] | None = None
        self._pending_publishes: list[tuple[MessageEnvelope, asyncio.Future[None]]] = []
        self._publish_leader_active = False
        self._publish_drainer: asyncio.Task[None] | None = None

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

    def _clear_settled_state(self, message_ids: Sequence[str]) -> None:
        for message_id in message_ids:
            self._send_returned.discard(message_id)
            self._sent_during_shutdown.discard(message_id)
            self._failed_settlements.discard(message_id)
            self._reply_parts.pop(message_id, None)
            self._reply_part_stages.pop(message_id, None)

    def settle_soon(self, message_ids: Sequence[str]) -> Settlement:
        """Synchronously register a write-through settlement batch and return an awaitable ``Settlement``.

        Does not yield before registering, so callers that must act synchronously (channel return, stop
        handling, signal handlers) cannot lose the write to cancellation on their first await. The ids join
        the journal's delivered set only after ``delivered.txt`` is flushed; failed writes keep per-id
        progress intact and are retried by ``shutdown``.
        """
        ids = tuple(dict.fromkeys(message_ids))
        if not ids:
            return Settlement((), None)

        async def mark() -> bool:
            try:
                await self._journal.mark_delivered_many_async(ids)
            except Exception:
                self._failed_settlements.update(ids)
                logger.warning("could not mark %d messages delivered; a restart may replay them", len(ids),
                               exc_info=True)
                return False
            self._clear_settled_state(ids)
            return True

        task = asyncio.get_running_loop().create_task(mark())
        self._settling.add(task)
        task.add_done_callback(self._settling.discard)
        return Settlement(ids, task)

    def note_send_returned(self, message_id: str) -> None:
        """The channel's send has returned. A stop before ``settle_sent`` still counts this id as delivered."""
        self._send_returned.add(message_id)

    def note_reply_part(self, message_id: str, part: str) -> None:
        self._reply_parts.setdefault(message_id, set()).add(part)

    def note_reply_part_stage(self, message_id: str, part: str, stage: str) -> None:
        self._reply_part_stages.setdefault(message_id, {})[part] = stage

    def mark_send_returned(self) -> None:
        """Settle every send that has returned and not yet been settled. No await: a signal handler can call it.

        The ids stay in ``_sent_during_shutdown`` until the write-through batch flushes (``_clear_settled_state``
        clears them on success); if that write fails, ``shutdown`` retries them before compacting.
        """
        self._save_reply_parts = True
        if not self._send_returned:
            return
        ids = tuple(self._send_returned)
        self._send_returned.clear()
        self._sent_during_shutdown.update(ids)
        self.settle_soon(ids)

    async def settle_handled_many(self, envelopes: Sequence[MessageEnvelope]) -> None:
        """``settle_handled`` for several messages in one journal write."""
        journaled = tuple(e for e in envelopes if _journaled(e))
        ids = tuple(dict.fromkeys(e.message_id for e in journaled))
        if not ids:
            return
        combined = tuple(dict.fromkeys((*self._failed_settlements, *ids)))
        try:
            await self._journal.mark_delivered_many_async(combined)
        except Exception:
            self._failed_settlements.update(ids)
            raise
        self._clear_settled_state(combined)
        # If a subclass or test spy overrides ``settle_handled`` without overriding ``settle_handled_many``,
        # notify it for each settled envelope while skipping duplicate disk writes in ``MessageBus.settle_handled``.
        has_custom_single = (
            type(self).settle_handled is not MessageBus.settle_handled
            or "settle_handled" in self.__dict__
        )
        if has_custom_single and type(self).settle_handled_many is MessageBus.settle_handled_many:
            self._batch_settled_skip.update(ids)
            try:
                for env in journaled:
                    await self.settle_handled(env)
            finally:
                self._batch_settled_skip.difference_update(ids)

    async def settle_handled(self, envelope: MessageEnvelope) -> None:
        """A message from a ``settle=False`` subscription has been handled: marked delivered as ``subscribe`` would
        have marked it (a transient one never is)."""
        if not _journaled(envelope):
            return
        if envelope.message_id in self._batch_settled_skip:
            self._batch_settled_skip.discard(envelope.message_id)
            return
        if self._failed_settlements:
            await self.settle_handled_many((envelope,))
            return
        try:
            await self._journal.mark_delivered_async(envelope.message_id)
        except Exception:
            self._failed_settlements.add(envelope.message_id)
            raise
        self._clear_settled_state((envelope.message_id,))

    async def retry_failed_settlements(self) -> bool:
        """Retry marking any previously failed settlement ids in one journal write."""
        pending = tuple(dict.fromkeys(self._failed_settlements))
        if not pending:
            return True
        try:
            await self._journal.mark_delivered_many_async(pending)
        except Exception:
            logger.warning("could not retry %d failed settlement marks", len(pending), exc_info=True)
            return False
        self._clear_settled_state(pending)
        return True

    async def _drain_settling(self) -> None:
        while pending := tuple(task for task in self._settling if not task.done()):
            await asyncio.gather(*(asyncio.shield(task) for task in pending), return_exceptions=True)
        self._settling.difference_update(task for task in tuple(self._settling) if task.done())

    async def wait_for_delivered(self) -> None:
        """Barrier for a reader of ``undelivered``: return once every delivered mark queued so far has run, including
        ``settle_soon`` write-through batches and ``settle_handled`` writes."""
        await self._drain_settling()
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
        if self._started:
            return
        journal = self._journal
        await journal.run_exclusive(journal.transition)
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
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._journal_flush_loop(), name="bus-journal-flush")

    async def _journal_flush_loop(self) -> None:
        """Periodically group-commit buffered journal writes and run bounded compaction."""
        try:
            while True:
                await asyncio.sleep(JOURNAL_FLUSH_INTERVAL_SECONDS)
                if self._journal.has_pending_flush():
                    try:
                        await self._journal_io(self._journal.flush_journal)
                    except Exception:
                        logger.warning("periodic journal flush failed", exc_info=True)
                if self._journal.maybe_needs_compaction():
                    try:
                        async with self._journal_lock:
                            if await self._journal.run_exclusive(self._journal.needs_compaction):
                                await self._journal.run_exclusive(self._journal.compact)
                    except Exception:
                        logger.warning("periodic journal compaction failed", exc_info=True)
        except asyncio.CancelledError:
            pass

    async def claim_message_notice(self, envelope: MessageEnvelope, notice: str) -> bool:
        """Durably claim a notice before sending it, serialized with journal append and compaction."""
        async with self._journal_lock:
            return await self._journal_io(self._journal.claim_notice, envelope, notice)

    async def checkpoint_answer(self, envelope: MessageEnvelope, state: dict) -> None:
        # Save progress without moving the answer in the journal.
        async with self._journal_lock:
            await self._journal_io(self._journal.checkpoint_answer, envelope, state)

    def checkpoint_answer_receipt(self, envelope: MessageEnvelope, state: dict) -> asyncio.Task[None]:
        """Queue an accepted part independently of the sending task's cancellation."""
        task = asyncio.create_task(self.checkpoint_answer(envelope, state))
        self._answer_checkpoints.add(task)

        def finished(checkpoint: asyncio.Task[None]) -> None:
            self._answer_checkpoints.discard(checkpoint)
            if not checkpoint.cancelled() and (error := checkpoint.exception()) is not None:
                logger.warning("could not checkpoint accepted answer %s", envelope.message_id, exc_info=error)

        task.add_done_callback(finished)
        return task

    async def mark_consumed(self, envelope: MessageEnvelope, turn_id: str) -> None:
        """Durably record that a running turn took this message as input, serialized with append and compaction."""
        envelope.metadata[CONSUMED_INTO] = turn_id
        async with self._journal_lock:
            await self._journal_io(self._journal.mark_consumed, envelope.message_id, turn_id)

    async def mark_consumed_many(self, envelopes: Sequence[MessageEnvelope], turn_id: str) -> None:
        """Durably record in one journal write that a running turn consumed every journaled message in ``envelopes``."""
        ids: list[str] = []
        for envelope in envelopes:
            envelope.metadata[CONSUMED_INTO] = turn_id
            if _journaled(envelope):
                ids.append(envelope.message_id)
        if not ids:
            return
        async with self._journal_lock:
            await self._journal_io(self._journal.mark_consumed_many, tuple(ids), turn_id)

    def _pop_live_pending_publishes(self) -> list[tuple[MessageEnvelope, asyncio.Future[None]]]:
        if not self._pending_publishes:
            return []
        queued = self._pending_publishes
        self._pending_publishes = []
        return [(env, fut) for env, fut in queued if not fut.cancelled()]

    async def _commit_envelopes(self, envelopes: Sequence[MessageEnvelope]) -> None:
        if len(envelopes) == 1:
            await self._journal_io(self._journal.append, envelopes[0])
        elif "append" in self._journal.__dict__:
            for env in envelopes:
                await self._journal_io(self._journal.append, env)
        else:
            await self._journal_io(self._journal.append_batch, envelopes)

    async def _deliver_followers(self, followers: Sequence[tuple[MessageEnvelope, asyncio.Future[None]]]) -> None:
        for env, fut in followers:
            if fut.cancelled():
                continue
            try:
                await self._deliver(
                    env,
                    journaled=True,
                    on_delivered=lambda f=fut: (None if f.done() else f.set_result(None)),
                )
            except Exception as exc:
                if not fut.done():
                    fut.set_exception(exc)
            else:
                if not fut.done():
                    fut.set_result(None)

    async def _drain_pending_publishes(self) -> None:
        """Bus-owned WAL group-commit drainer for queued follower publishes.

        Because this task is owned by the bus rather than any caller coroutine, cancelling a
        leader publisher can never strand queued followers or leave their futures unresolved.
        """
        try:
            while self._pending_publishes:
                async with self._journal_lock:
                    batch = self._pop_live_pending_publishes()
                    if not batch:
                        continue
                    try:
                        await self._commit_envelopes([env for env, _ in batch])
                    except Exception as exc:
                        for _, fut in batch:
                            if not fut.done():
                                fut.set_exception(exc)
                        continue
                    await self._deliver_followers(batch)
        finally:
            if self._publish_drainer is asyncio.current_task():
                self._publish_drainer = None
            if self._pending_publishes and self._publish_drainer is None:
                # Keep _publish_leader_active=True across the handoff so no concurrent publish
                # enters as a second leader before the new drainer starts.
                self._publish_drainer = asyncio.create_task(
                    self._drain_pending_publishes(), name="bus-publish-commit")
            else:
                self._publish_leader_active = False

    async def publish(self, envelope: MessageEnvelope) -> None:
        """Publish a message with inline leader-follower WAL group-commit (a status is not journaled: ``_TRANSIENT``)."""
        if not _journaled(envelope):
            await self._deliver(envelope)
            return
        if self._publish_leader_active:
            committed: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._pending_publishes.append((envelope, committed))
            await committed
            return
        self._publish_leader_active = True
        try:
            # Uncontended publishes commit and deliver inline in the caller's coroutine (zero
            # extra event-loop ticks). Followers arriving while fsync is in flight stay in
            # _pending_publishes and are handed off cleanly to the bus-owned drainer on exit,
            # so cancelling the leader can never strand any follower future.
            async with self._journal_lock:
                await self._journal_io(self._journal.append, envelope)
                await self._deliver(envelope, journaled=True)
        finally:
            if self._pending_publishes:
                # Keep _publish_leader_active=True across the handoff into the drainer task.
                if self._publish_drainer is None or self._publish_drainer.done():
                    self._publish_drainer = asyncio.create_task(
                        self._drain_pending_publishes(), name="bus-publish-commit")
            else:
                self._publish_leader_active = False

    async def _deliver(
        self,
        envelope: MessageEnvelope,
        *,
        journaled: bool = False,
        on_delivered: Callable[[], None] | None = None,
    ) -> None:
        msg_type = envelope.message_type.value if isinstance(envelope.message_type, MessageType) else envelope.message_type
        consumed = self._hand_to_consumer(envelope, msg_type)
        if not consumed:
            if envelope.target == TASK_ROUTER_ADDRESS and msg_type == MessageType.TASK_START.value:
                self._pending_task_starts[envelope.message_id] = envelope.payload.get("task_id", "")
            await self.get_queue(envelope.target.agent_id).put(envelope)
            if journaled and not self._started:
                self._queued_before_start.add(envelope.message_id)

        # Pop any pending request-reply future now; resolve it after ``on_delivered`` so the publisher's
        # wakeup runs on the event loop before the waiter (matching inline publish->_deliver tick order).
        reply_future = (
            self._reply_futures.pop(envelope.reply_to, None)
            if envelope.reply_to and envelope.reply_to in self._reply_futures
            else None
        )

        # Notify topic subscribers
        for callback in self._topic_subscribers.get(msg_type, []):
            try:
                callback(envelope)
            except Exception:
                logger.exception("topic subscriber error for %s", msg_type)

        # Last, so the reply future and observers never wait on (or are skipped by a cancellation during) the write.
        if consumed and journaled:
            await self._journal.mark_delivered_async(envelope.message_id)

        if on_delivered is not None:
            on_delivered()
        if reply_future is not None and not reply_future.done():
            reply_future.set_result(envelope)

    def has_pending_task_start(self, task_id: str) -> bool:
        """Whether the router still has a queued or in-flight start for the task."""
        return task_id in self._pending_task_starts.values()

    def finish_task_start(self, message_id: str) -> None:
        self._pending_task_starts.pop(message_id, None)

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

    def reply(self, envelope: MessageEnvelope) -> bool:
        """Resolve a pending ``request()`` future directly without journaling or enqueueing into any agent inbox."""
        if not envelope.reply_to:
            return False
        future = self._reply_futures.pop(envelope.reply_to, None)
        if future is None or future.done():
            return False
        future.set_result(envelope)
        return True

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
                envelope = q.get_nowait()
            except asyncio.QueueEmpty:
                break
            self.finish_task_start(envelope.message_id)
            result.append(envelope)
        await self._journal.mark_delivered_many_async([envelope.message_id for envelope in result])
        return result

    def take_queue(self, agent_id: str) -> list[MessageEnvelope]:
        """Remove every queued message for an agent and return them, not marked delivered: the caller settles
        each one (``settle``) once it is dealt with, so a crash in between replays it."""
        q = self._queues.get(agent_id)
        result: list[MessageEnvelope] = []
        while q is not None and not q.empty():
            try:
                envelope = q.get_nowait()
            except asyncio.QueueEmpty:
                break
            self.finish_task_start(envelope.message_id)
            result.append(envelope)
        return result

    def queue_ids(self) -> list[str]:
        """The ids of the agents that have a queue."""
        return list(self._queues)

    def pending_count(self, agent_id: str) -> int:
        q = self._queues.get(agent_id)
        return q.qsize() if q else 0

    async def shutdown(self) -> None:
        """Graceful shutdown: compact journal."""
        if self._flush_task is not None:
            task, self._flush_task = self._flush_task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        # Wait for any queued WAL group-commit publishes to finish before compacting/closing.
        while self._publish_drainer is not None:
            drainer = self._publish_drainer
            await asyncio.gather(asyncio.shield(drainer), return_exceptions=True)
        # Receipt tasks need the journal lock, even when their sender has already been cancelled.
        if self._answer_checkpoints:
            await asyncio.gather(*(asyncio.shield(task) for task in self._answer_checkpoints), return_exceptions=True)
        async with self._journal_lock:
            try:
                # A barrier is required even before start: channels can publish
                # during startup, and cancelled publishers may still be writing.
                await self._journal_io(lambda: None)
                await self._drain_settling()
                # Retry any settlement batch or returned-send sweep whose earlier mark failed; batches that
                # already flushed were cleared from both sets and are not rewritten.
                pending = tuple(dict.fromkeys((*self._failed_settlements, *self._sent_during_shutdown)))
                if pending:
                    try:
                        await self._journal.mark_delivered_many_async(pending)
                    except Exception:
                        logger.warning("could not mark %d pending messages delivered during shutdown", len(pending),
                                       exc_info=True)
                    else:
                        self._clear_settled_state(pending)
                if self._started or self._save_reply_parts:
                    await self._journal.run_exclusive(self._journal.compact)
                if self._save_reply_parts and (self._reply_parts or self._reply_part_stages):
                    await self._journal.run_exclusive(
                        self._journal.save_reply_parts, self._reply_parts, self._reply_part_stages)
                await self._journal.wait_for_writes()
                self._started = False
                self._sent_during_shutdown.clear()
                self._failed_settlements.clear()
                self._pending_task_starts.clear()
                self._save_reply_parts = False
                self._reply_parts.clear()
                self._reply_part_stages.clear()
                await self._journal.run_exclusive(self._journal.close_delivered)
                await self._journal.run_exclusive(self._journal.close_journal)
            finally:
                if self._journal_executor is not None:
                    executor = self._journal_executor
                    self._journal_executor = None
                    try:
                        await asyncio.to_thread(executor.shutdown, wait=True)
                    except asyncio.CancelledError:
                        executor.shutdown(wait=False)
                        raise
