"""Per-channel restart boundary and bounded message receipts in the runtime root."""

from __future__ import annotations

import json
import sqlite3
import uuid
from enum import Enum
from pathlib import Path
from time import time
from typing import Any

from .lark_cli import RECEIVE_EVENT
from .sqlite_inbox import SQLiteInbox, serialized

PROCESSED_KEPT = 20_000
THREADS_KEPT = 1_000
THREAD_MAX_AGE = 7 * 24 * 60 * 60
PENDING_SENT_THREAD_MAX_AGE = 7 * 24 * 60 * 60
BOT_ACTIVITY_MAX_AGE = 7 * 24 * 60 * 60


_RECORD_COLUMNS = ("record_id, pass_id, chat_id, chat_name, message_count, oldest, newest, reason, detail, "
                   "window_keys, recorded_at, notified_at")


class CatchupState(str, Enum):
    PENDING = "pending"
    DROPPED = "dropped"


class CatchupDropReason(str, Enum):
    RETRY_EXHAUSTED = "retry_exhausted"
    STALE = "stale"
    BOUNDARY_EXPIRED = "boundary_expired"
    PAGE_CAP = "page_cap"
    PAGINATION = "pagination"
    PERMISSION = "permission"
    TOO_LARGE = "too_large"  # one message whose fetched body still exceeded the event-size cap
    FETCH_FAILED = "fetch_failed"  # one over-cap event whose body could not be fetched by id


class UnhandledReason(str, Enum):
    """Why a catch-up pass did not handle messages (``catchup_unhandled.reason``)."""

    TOO_OLD = "too_old"
    BOUNDARY_EXPIRED = "boundary_expired"
    FAILURE = "failure"


def window_key(chat_id: str, thread_id: str, start: float, end: float, reason: str) -> str:
    return f"{chat_id}|{thread_id}|{start!r}|{end!r}|{reason}"


class LarkInbox(SQLiteInbox):
    def _open(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path)
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.execute("BEGIN")
        self._db.execute("CREATE TABLE IF NOT EXISTS boundary (id INTEGER PRIMARY KEY CHECK (id = 1), at REAL NOT NULL)")
        self._db.execute("CREATE TABLE IF NOT EXISTS processed (seq INTEGER PRIMARY KEY, message_id TEXT UNIQUE NOT NULL)")
        self._db.execute("CREATE TABLE IF NOT EXISTS catchup_debt (chat_id TEXT PRIMARY KEY, start REAL NOT NULL, end REAL NOT NULL)")
        self._db.execute("CREATE TABLE IF NOT EXISTS discovery (id INTEGER PRIMARY KEY CHECK (id = 1), start REAL NOT NULL, end REAL NOT NULL)")
        self._db.execute("CREATE TABLE IF NOT EXISTS thread_activity (chat_id TEXT NOT NULL, thread_id TEXT NOT NULL, "
                         "at REAL NOT NULL, PRIMARY KEY (chat_id, thread_id))")
        self._db.execute("CREATE TABLE IF NOT EXISTS pending_sent_threads (message_id TEXT PRIMARY KEY, "
                         "chat_id TEXT NOT NULL, parent_id TEXT NOT NULL, created_at REAL NOT NULL DEFAULT 0)")
        pending_columns = {row[1] for row in self._db.execute("PRAGMA table_info(pending_sent_threads)")}
        if "created_at" not in pending_columns:
            self._db.execute("ALTER TABLE pending_sent_threads ADD COLUMN created_at REAL NOT NULL DEFAULT 0")
            self._db.execute("UPDATE pending_sent_threads SET created_at = ?", (time(),))
        self._prune_pending_sent_threads(time())
        self._db.execute("CREATE TABLE IF NOT EXISTS bot_activity (chat_id TEXT PRIMARY KEY, at REAL NOT NULL)")
        for table in ("catchup_debt", "discovery"):
            columns = {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}
            if "attempts" not in columns:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        self._db.execute("CREATE TABLE IF NOT EXISTS catchup_dropped (chat_id TEXT NOT NULL, start REAL NOT NULL, "
                         "end REAL NOT NULL, attempts INTEGER NOT NULL, reason TEXT NOT NULL, "
                         "PRIMARY KEY (chat_id, start, end))")
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(catchup_dropped)")}
        if "recorded_at" not in columns:
            self._db.execute("ALTER TABLE catchup_dropped ADD COLUMN recorded_at REAL NOT NULL DEFAULT 0")
            self._db.execute("UPDATE catchup_dropped SET recorded_at = ?", (time(),))
        if "thread_id" not in columns:
            self._db.execute("ALTER TABLE catchup_dropped RENAME TO catchup_dropped_legacy")
            self._db.execute("CREATE TABLE catchup_dropped (chat_id TEXT NOT NULL, start REAL NOT NULL, "
                             "end REAL NOT NULL, attempts INTEGER NOT NULL, reason TEXT NOT NULL, "
                             "recorded_at REAL NOT NULL, thread_id TEXT NOT NULL DEFAULT '', "
                             "PRIMARY KEY (chat_id, thread_id, start, end, reason))")
            self._db.execute("INSERT INTO catchup_dropped SELECT *, '' FROM catchup_dropped_legacy")
            self._db.execute("DROP TABLE catchup_dropped_legacy")
        if "note" not in {row[1] for row in self._db.execute("PRAGMA table_info(catchup_dropped)")}:
            self._db.execute("ALTER TABLE catchup_dropped ADD COLUMN note TEXT NOT NULL DEFAULT ''")
        self._db.execute("CREATE TABLE IF NOT EXISTS catchup_thread_debt (thread_id TEXT PRIMARY KEY, "
                         "chat_id TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)")
        # What one catch-up pass could not handle, per chat; the operator notice and the self-check read it.
        self._db.execute("CREATE TABLE IF NOT EXISTS catchup_unhandled (record_id TEXT PRIMARY KEY, pass_id TEXT NOT NULL, "
                         "chat_id TEXT NOT NULL, chat_name TEXT NOT NULL, message_count INTEGER, oldest REAL NOT NULL, "
                         "newest REAL NOT NULL, reason TEXT NOT NULL, detail TEXT NOT NULL, window_keys TEXT NOT NULL, "
                         "recorded_at REAL NOT NULL, notified_at REAL)")
        # Message ids and window keys already recorded: a later pass over the same loss adds nothing.
        self._db.execute("CREATE TABLE IF NOT EXISTS catchup_unhandled_seen (key TEXT PRIMARY KEY, at REAL NOT NULL)")
        # Accepted inbound events persisted before returning 200 ACK; deleted atomically in finish().
        self._db.execute("CREATE TABLE IF NOT EXISTS pending_events (seq INTEGER PRIMARY KEY, "
                         "message_id TEXT UNIQUE NOT NULL, event_json TEXT NOT NULL, received_at REAL NOT NULL)")
        self._db.commit()
        row = self._db.execute("SELECT at FROM boundary WHERE id = 1").fetchone()
        self.boundary: float | None = row[0] if row else None
        self._pending_sent_threads: int = self._count_pending_sent_threads()

    @serialized
    def checkpoint(self, at: float) -> None:
        with self._db:
            self._db.execute("INSERT INTO boundary VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET at = excluded.at", (at,))
        self.boundary = at

    @serialized
    def discovery(self) -> tuple[float, float] | None:
        return self._db.execute("SELECT start, end FROM discovery WHERE id = 1").fetchone()

    @serialized
    def defer_discovery(self, start: float, end: float) -> None:
        with self._db:
            self._db.execute("INSERT INTO discovery (id, start, end) VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                             "start = min(start, excluded.start), end = max(end, excluded.end)", (start, end))

    @serialized
    def complete_discovery(self) -> None:
        with self._db:
            self._db.execute("DELETE FROM discovery")

    @serialized
    def clamp_catchup(self, cutoff: float, discovery_reason: CatchupDropReason) -> None:
        """Expire owed prefixes and advance their cursors in the same transaction."""
        stale: dict[tuple[str, CatchupDropReason], tuple[float, float]] = {}
        with self._db:
            for table, key, chat_column in (("discovery", "id", "''"),
                                           ("catchup_debt", "chat_id", "chat_id"),
                                           ("catchup_thread_debt", "thread_id", "chat_id")):
                rows = self._db.execute(
                    f"SELECT {key}, {chat_column}, start, end FROM {table} WHERE start < ?", (cutoff,)).fetchall()
                for identity, chat, start, end in rows:
                    clamped = min(cutoff, end)
                    reason = discovery_reason if table == "discovery" else CatchupDropReason.STALE
                    previous = stale.get((chat, reason), (start, clamped))
                    stale[chat, reason] = (min(start, previous[0]), max(clamped, previous[1]))
                    if clamped == end:
                        self._db.execute(f"DELETE FROM {table} WHERE {key} = ?", (identity,))
                    else:
                        self._db.execute(f"UPDATE {table} SET start = ? WHERE {key} = ?", (clamped, identity))
            for (chat, reason), (start, end) in stale.items():
                self._drop(chat, start, end, 0, reason)

    @serialized
    def debts(self) -> dict[str, tuple[float, float]]:
        return {chat: (start, end) for chat, start, end in
                self._db.execute("SELECT chat_id, start, end FROM catchup_debt ORDER BY start, end, chat_id")}

    @serialized
    def defer(self, chat_id: str, start: float, end: float) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO catchup_debt (chat_id, start, end) VALUES (?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET "
                "start = excluded.start, end = excluded.end", (chat_id, start, end))

    @serialized
    def advance_debt(self, chat_id: str, new_start: float, end: float) -> None:
        """Advance a chat's owed catch-up cursor forward and reset its retry count."""
        if new_start >= end:
            with self._db:
                self._db.execute("DELETE FROM catchup_debt WHERE chat_id = ?", (chat_id,))
            return
        with self._db:
            self._db.execute(
                "INSERT INTO catchup_debt (chat_id, start, end, attempts) VALUES (?, ?, ?, 0) "
                "ON CONFLICT(chat_id) DO UPDATE SET start = excluded.start, end = max(end, excluded.end), attempts = 0",
                (chat_id, new_start, end),
            )

    @serialized
    def complete(self, chat_id: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM catchup_debt WHERE chat_id = ?", (chat_id,))

    @serialized
    def fail_catchup(self, chat_id: str | None, max_attempts: int,
                     reason: CatchupDropReason | None = None) -> None:
        """Count failed passes only; atomically retain exhausted windows for the operator."""
        table, key, value = ("discovery", "id", 1) if chat_id is None else ("catchup_debt", "chat_id", chat_id)
        with self._db:
            self._db.execute(f"UPDATE {table} SET attempts = attempts + 1 WHERE {key} = ?", (value,))
            row = self._db.execute(f"SELECT start, end, attempts FROM {table} WHERE {key} = ?", (value,)).fetchone()
            if row is not None and (reason is not None or row[2] >= max_attempts):
                self._drop(chat_id or "", *row, reason or CatchupDropReason.RETRY_EXHAUSTED)
                self._db.execute(f"DELETE FROM {table} WHERE {key} = ?", (value,))

    def _drop(self, chat_id: str, start: float, end: float, attempts: int, reason: CatchupDropReason,
              thread_id: str = "", note: str = "") -> None:
        # Keep one continuous loss per scope, including prefixes cut off by later retries.
        while True:
            rows = self._db.execute(
                "SELECT rowid, start, end, attempts FROM catchup_dropped WHERE chat_id = ? AND thread_id = ? "
                "AND reason = ? AND start <= ? AND end >= ?", (chat_id, thread_id, reason.value, end, start)).fetchall()
            if not rows:
                break
            for _, previous_start, previous_end, previous_attempts in rows:
                start, end = min(start, previous_start), max(end, previous_end)
                attempts = max(attempts, previous_attempts)
            self._db.executemany("DELETE FROM catchup_dropped WHERE rowid = ?", [(row[0],) for row in rows])
        self._db.execute("INSERT OR REPLACE INTO catchup_dropped (chat_id, start, end, attempts, reason, recorded_at, "
                         "thread_id, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (chat_id, start, end, attempts, reason.value, time(), thread_id, note))

    @serialized
    def drop_window(self, chat_id: str, start: float, end: float, reason: CatchupDropReason, note: str = "") -> None:
        with self._db:
            self._drop(chat_id, start, end, 0, reason, note=note)

    @serialized
    def thread_debts(self) -> list[tuple[str, str, float, float]]:
        return self._db.execute("SELECT thread_id, chat_id, start, end FROM catchup_thread_debt").fetchall()

    @serialized
    def defer_thread(self, thread_id: str, chat_id: str, start: float, end: float) -> None:
        with self._db:
            self._db.execute("INSERT INTO catchup_thread_debt (thread_id, chat_id, start, end) VALUES (?, ?, ?, ?) "
                             "ON CONFLICT(thread_id) DO UPDATE SET start = min(start, excluded.start), "
                             "end = max(end, excluded.end)", (thread_id, chat_id, start, end))

    @serialized
    def settle_thread(self, thread_id: str, max_attempts: int, reason: CatchupDropReason | None = None, *,
                      failed: bool = False) -> None:
        with self._db:
            if failed:
                self._db.execute("UPDATE catchup_thread_debt SET attempts = attempts + 1 WHERE thread_id = ?", (thread_id,))
                row = self._db.execute("SELECT chat_id, start, end, attempts FROM catchup_thread_debt WHERE thread_id = ?",
                                       (thread_id,)).fetchone()
                if row is None or (reason is None and row[3] < max_attempts):
                    return
                self._drop(*row, reason or CatchupDropReason.RETRY_EXHAUSTED, thread_id)
            self._db.execute("DELETE FROM catchup_thread_debt WHERE thread_id = ?", (thread_id,))

    @serialized
    def catchup_status(self) -> dict[str, Any]:
        windows = [{"chat_id": chat, "start": start, "end": end, "attempts": attempts,
                    "state": CatchupState.PENDING.value, "reason": None, **({"thread_id": thread_id} if thread_id else {})}
                   for chat, start, end, attempts, thread_id in self._db.execute(
                       "SELECT chat_id, start, end, attempts, '' AS thread_id FROM catchup_debt UNION ALL "
                       "SELECT '', start, end, attempts, '' FROM discovery UNION ALL "
                       "SELECT chat_id, start, end, attempts, thread_id FROM catchup_thread_debt ORDER BY start, end, chat_id")]
        from ..attention import DELIVERY_WINDOW

        now = time()
        cutoff = now - DELIVERY_WINDOW.total_seconds()
        with self._db:
            self._db.execute("DELETE FROM catchup_dropped WHERE recorded_at < ?", (cutoff,))
            self._db.execute("DELETE FROM catchup_unhandled WHERE recorded_at < ?", (cutoff,))
            self._db.execute("DELETE FROM catchup_unhandled_seen WHERE at < ?", (cutoff,))
            self._prune_pending_sent_threads(now)
        self._pending_sent_threads = self._count_pending_sent_threads()
        records = [self._record(row) for row in self._db.execute(f"SELECT {_RECORD_COLUMNS} FROM catchup_unhandled "
                                                                  "ORDER BY oldest, record_id")]
        covered = {key: record["record_id"] for record in records for key in record["window_keys"]}
        pending = len(windows)
        windows.extend({"chat_id": chat, "start": start, "end": end, "attempts": attempts,
                        "state": CatchupState.DROPPED.value, "reason": reason, "recorded_at": recorded_at,
                        **({"thread_id": thread_id} if thread_id else {}), **({"note": note} if note else {}),
                        # A window a record reports is listed in the self-check through that record.
                        **({"record_id": covered[key]} if (key := window_key(chat, thread_id, start, end, reason)) in covered else {})}
                       for chat, start, end, attempts, reason, recorded_at, thread_id, note in self._db.execute(
                           "SELECT chat_id, start, end, attempts, reason, recorded_at, thread_id, note FROM catchup_dropped ORDER BY start, end, chat_id"))
        dropped = len(windows) - pending + sum(not record["window_keys"] for record in records)
        return {"pending": pending, "dropped": dropped, "windows": windows, **({"unhandled": records} if records else {})}

    @staticmethod
    def _record(row: tuple[Any, ...]) -> dict[str, Any]:
        (record_id, pass_id, chat_id, chat_name, count, oldest, newest, reason, detail, keys, recorded_at,
         notified_at) = row
        return {"record_id": record_id, "pass_id": pass_id, "chat_id": chat_id, "chat_name": chat_name,
                "message_count": count, "oldest": oldest, "newest": newest, "reason": reason, "detail": detail,
                "window_keys": json.loads(keys), "recorded_at": recorded_at, "notified_at": notified_at}

    @serialized
    def begin_pass(self) -> float:
        """The store's own clock at the start of a pass: the records compare it with their drop times."""
        return time()

    @serialized
    def record_unhandled(self, pass_id: str, pass_started: float, messages: dict[str, dict[str, float]],
                         names: dict[str, str], *, expired: bool) -> list[dict[str, Any]]:
        """Write what one pass did not handle: the messages it counted (``chat id -> {message id: sent at}``) and
        the windows it dropped since ``pass_started``. Anything an earlier pass already recorded is left out, so
        replaying the same loss after a restart adds nothing. Returns the records written."""
        now = time()
        created: list[dict[str, Any]] = []

        def seen(key: str) -> bool:
            return self._db.execute("SELECT 1 FROM catchup_unhandled_seen WHERE key = ?", (key,)).fetchone() is not None

        def write(chat: str, count: int | None, oldest: float, newest: float, reason: UnhandledReason,
                  detail: str, keys: list[str], marks: list[str]) -> None:
            record_id = uuid.uuid4().hex[:12]
            self._db.execute("INSERT INTO catchup_unhandled (record_id, pass_id, chat_id, chat_name, message_count, "
                             "oldest, newest, reason, detail, window_keys, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                             (record_id, pass_id, chat, names.get(chat, ""), count, oldest, newest, reason.value,
                              detail, json.dumps(keys), now))
            self._db.executemany("INSERT OR IGNORE INTO catchup_unhandled_seen (key, at) VALUES (?, ?)",
                                 [(mark, now) for mark in [*marks, *keys]])
            created.append(self._record(self._db.execute(f"SELECT {_RECORD_COLUMNS} FROM catchup_unhandled "
                                                         "WHERE record_id = ?", (record_id,)).fetchone()))

        with self._db:
            windows: dict[str, list[tuple[str, float, float, str, str]]] = {}
            for chat, start, end, reason, thread_id in self._db.execute(
                    "SELECT chat_id, start, end, reason, thread_id FROM catchup_dropped WHERE recorded_at >= ?",
                    (pass_started,)).fetchall():
                key = window_key(chat, thread_id, start, end, reason)
                if not seen(key):
                    windows.setdefault(chat, []).append((key, start, end, reason, thread_id))
            message_reason = UnhandledReason.BOUNDARY_EXPIRED if expired else UnhandledReason.TOO_OLD
            for chat, found in messages.items():
                fresh = {message_id: at for message_id, at in found.items() if not seen(f"message:{message_id}")}
                if not fresh:
                    continue
                absorbed = [item for item in windows.pop(chat, [])
                            if item[3] in (CatchupDropReason.STALE.value, CatchupDropReason.BOUNDARY_EXPIRED.value)]
                write(chat, len(fresh), min(fresh.values()), max(fresh.values()), message_reason, message_reason.value,
                      [item[0] for item in absorbed], [f"message:{message_id}" for message_id in fresh])
            for chat, items in windows.items():
                groups: dict[UnhandledReason, list[tuple[str, float, float, str, str]]] = {}
                for item in items:
                    category = (UnhandledReason.BOUNDARY_EXPIRED if item[3] == CatchupDropReason.BOUNDARY_EXPIRED.value
                                else UnhandledReason.TOO_OLD if item[3] == CatchupDropReason.STALE.value
                                else UnhandledReason.FAILURE)
                    groups.setdefault(category, []).append(item)
                for category, group in groups.items():
                    write(chat, None, min(item[1] for item in group), max(item[2] for item in group), category,
                          ",".join(sorted({item[3] for item in group})), [item[0] for item in group], [])
        return created

    @serialized
    def has_unnoticed(self) -> bool:
        """Whether any record still waits for an operator notice (read only; nothing is claimed)."""
        return self._db.execute("SELECT 1 FROM catchup_unhandled WHERE notified_at IS NULL LIMIT 1").fetchone() is not None

    @serialized
    def claim_notice(self) -> list[dict[str, Any]]:
        """Records no operator notice covers yet, now marked as noticed: a restart cannot send them again."""
        with self._db:
            rows = self._db.execute(f"SELECT {_RECORD_COLUMNS} FROM catchup_unhandled WHERE notified_at IS NULL "
                                    "ORDER BY oldest, record_id").fetchall()
            self._db.executemany("UPDATE catchup_unhandled SET notified_at = ? WHERE record_id = ?",
                                 [(time(), row[0]) for row in rows])
        return [self._record(row) for row in rows]

    @serialized
    def accept(self, event: dict[str, Any]) -> bool:
        """Persist an accepted inbound event before acknowledging it; False when already processed or pending."""
        message_id = event.get("message_id")
        if not isinstance(message_id, str) or not message_id:
            return True
        payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with self._db:
            if self._db.execute("SELECT 1 FROM processed WHERE message_id = ?", (message_id,)).fetchone() is not None:
                return False
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO pending_events (message_id, event_json, received_at) VALUES (?, ?, ?)",
                (message_id, payload, time()),
            )
            return cursor.rowcount > 0

    @serialized
    def pending_events(self) -> list[dict[str, Any]]:
        """Persisted inbound events not yet finished, oldest first."""
        rows = self._db.execute("SELECT event_json FROM pending_events ORDER BY seq ASC").fetchall()
        events: list[dict[str, Any]] = []
        for (raw,) in rows:
            try:
                parsed = json.loads(raw)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
        return events

    @serialized
    def processed(self, message_id: str) -> bool:
        return self._db.execute("SELECT 1 FROM processed WHERE message_id = ?", (message_id,)).fetchone() is not None

    @serialized
    def finish(self, message_id: str, *, chat_id: str = "", thread_id: str = "", at: float | None = None) -> None:
        with self._db:
            self._db.execute("INSERT OR IGNORE INTO processed(message_id) VALUES (?)", (message_id,))
            self._db.execute("DELETE FROM pending_events WHERE message_id = ?", (message_id,))
            self._db.execute("DELETE FROM processed WHERE seq <= (SELECT max(seq) FROM processed) - ?", (PROCESSED_KEPT,))
            if chat_id and thread_id and at is not None:
                self._store_thread(chat_id, thread_id, at)

    @serialized
    def remember_thread(self, chat_id: str, thread_id: str, at: float) -> None:
        with self._db:
            self._store_thread(chat_id, thread_id, at)

    @property
    def pending_sent_threads(self) -> int:
        return self._pending_sent_threads

    def _prune_pending_sent_threads(self, at: float) -> None:
        self._db.execute("DELETE FROM pending_sent_threads WHERE created_at < ?",
                         (at - PENDING_SENT_THREAD_MAX_AGE,))

    def _count_pending_sent_threads(self) -> int:
        row = self._db.execute("SELECT count(*) FROM pending_sent_threads").fetchone()
        return int(row[0]) if row else 0

    @serialized
    def defer_sent_thread(self, message_id: str, chat_id: str, parent_id: str, *, at: float | None = None) -> None:
        # Pending sends are pruned only by age (no count cap), so any recent receipt can still resolve its route.
        now = time() if at is None else at
        with self._db:
            self._prune_pending_sent_threads(now)
            self._db.execute(
                "INSERT INTO pending_sent_threads (message_id, chat_id, parent_id, created_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(message_id) "
                "DO UPDATE SET chat_id = coalesce(nullif(excluded.chat_id, ''), chat_id)",
                (message_id, chat_id, parent_id, now))
        self._pending_sent_threads = self._count_pending_sent_threads()

    @serialized
    def pending_sent_thread_count(self, *, at: float | None = None) -> int:
        now = time() if at is None else at
        with self._db:
            self._prune_pending_sent_threads(now)
        self._pending_sent_threads = self._count_pending_sent_threads()
        return self._pending_sent_threads

    @serialized
    def pending_sent_route(self, message_id: str) -> tuple[str, str] | None:
        return self._db.execute("SELECT chat_id, parent_id FROM pending_sent_threads WHERE message_id = ?",
                                (message_id,)).fetchone()

    @serialized
    def finish_sent_thread(self, message_id: str | None, chat_id: str, thread_id: str, at: float) -> None:
        with self._db:
            self._store_thread(chat_id, thread_id, at)
            self._db.execute("DELETE FROM pending_sent_threads WHERE message_id = ?", (message_id,))
            self._prune_pending_sent_threads(at)
        self._pending_sent_threads = self._count_pending_sent_threads()

    def _store_thread(self, chat_id: str, thread_id: str, at: float) -> None:
        self._db.execute("INSERT INTO thread_activity VALUES (?, ?, ?) ON CONFLICT(chat_id, thread_id) "
                         "DO UPDATE SET at = max(at, excluded.at)", (chat_id, thread_id, at))
        self._prune_threads(at)

    def _prune_threads(self, at: float) -> None:
        self._db.execute("DELETE FROM thread_activity WHERE at < ?", (at - THREAD_MAX_AGE,))
        self._db.execute("DELETE FROM thread_activity WHERE rowid IN (SELECT rowid FROM thread_activity "
                         "ORDER BY at DESC, rowid DESC LIMIT -1 OFFSET ?)", (THREADS_KEPT,))

    @serialized
    def recent_threads(self, chat_id: str, at: float) -> list[str]:
        with self._db:
            self._prune_threads(at)
        return [row[0] for row in self._db.execute("SELECT thread_id FROM thread_activity WHERE chat_id = ? "
                                                 "ORDER BY at DESC, rowid DESC", (chat_id,))]

    @serialized
    def has_thread_activity(self, chat_id: str, since: float) -> bool:
        return self._db.execute("SELECT 1 FROM thread_activity WHERE chat_id = ? AND at >= ? LIMIT 1",
                                (chat_id, since)).fetchone() is not None

    @serialized
    def remember_bot(self, chat_id: str, at: float) -> None:
        with self._db:
            self._db.execute("INSERT INTO bot_activity VALUES (?, ?) ON CONFLICT(chat_id) "
                             "DO UPDATE SET at = max(at, excluded.at)", (chat_id, at))

    @serialized
    def recent_bot_chats(self, at: float) -> set[str]:
        with self._db:
            self._db.execute("DELETE FROM bot_activity WHERE at < ?", (at - BOT_ACTIVITY_MAX_AGE,))
        return {row[0] for row in self._db.execute("SELECT chat_id FROM bot_activity")}

def history_event(message: dict[str, Any], chat_id: str, chat_type: str) -> dict[str, Any]:
    """The transport normalizes raw history content and mentions like the live consumer."""
    sender = message.get("sender") or {}
    sender_id = sender.get("open_bot_id") or sender.get("id") or ""
    if isinstance(sender_id, dict):
        sender_id = sender_id.get("open_id") or ""
    mentions = []
    for item in message.get("mentions") or []:
        identity = item.get("id") or ""
        if isinstance(identity, dict):
            identity = identity.get("open_id") or ""
        mentions.append({"id": identity, "key": item.get("key") or "", "name": item.get("name") or ""})
    return {"type": RECEIVE_EVENT, "chat_id": chat_id, "chat_type": chat_type,
            "message_id": message["message_id"], "message_type": message["msg_type"],
            "sender_id": sender_id, "sender_app_id": sender.get("id") if isinstance(sender.get("id"), str) else "",
            "sender_type": sender.get("sender_type") or sender.get("type") or "",
            "mentions": mentions, "content": message.get("content") or "",
            "reply_to": message.get("reply_to") or message.get("parent_id") or "",
            "root_id": message.get("root_id") or "", "thread_id": message.get("thread_id") or ""}
