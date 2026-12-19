"""Durable Telegram updates, saved before the polling client acknowledges its offset."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from .sqlite_inbox import SQLiteInbox, serialized

PROCESSED_KEPT = 20_000
_PERSISTED_CACHE_MAX = 4_096


class TelegramInbox(SQLiteInbox, asyncio.Queue):
    """SQLite commits precede Queue.put; processed ids survive journal compaction and restart.

    A planned stop drains Application's handlers. Pending rows additionally protect
    updates acknowledged by polling before their handler started. A clean polling
    stop also saves the boundary after which offline messages bypass the age cap.
    """

    def __init__(self) -> None:
        super().__init__()
        self._persisted_lock = threading.Lock()
        self._persisted_ids: OrderedDict[int, None] = OrderedDict()

    def _remember_persisted(self, *update_ids: int) -> None:
        if not update_ids:
            return
        with self._persisted_lock:
            for uid in update_ids:
                self._persisted_ids[uid] = None
                self._persisted_ids.move_to_end(uid)
            while len(self._persisted_ids) > _PERSISTED_CACHE_MAX:
                self._persisted_ids.popitem(last=False)

    def is_persisted(self, update_id: int) -> bool:
        """Whether ``update_id`` is already known to be durably persisted in SQLite."""
        with self._persisted_lock:
            return update_id in self._persisted_ids

    def _open(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path)
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.execute("CREATE TABLE IF NOT EXISTS updates ("
                         "update_id INTEGER PRIMARY KEY, payload TEXT, processed INTEGER NOT NULL DEFAULT 0)")
        if "age_at_stop" not in {row[1] for row in self._db.execute("PRAGMA table_info(updates)")}:
            self._db.execute("ALTER TABLE updates ADD COLUMN age_at_stop REAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS polling ("
                         "id INTEGER PRIMARY KEY CHECK (id = 1), stopped_at INTEGER NOT NULL)")
        self._db.commit()
        row = self._db.execute("SELECT stopped_at FROM polling WHERE id = 1").fetchone()
        self.previous_polling_stopped_at: int | None = row[0] if row else None
        self.polling_resumed_at: int | None = None
        self._stopping = False

    @serialized
    def polling_started(self, resumed_at: int | None = None) -> None:
        self.polling_resumed_at = int(time.time()) if resumed_at is None else resumed_at
        # Snapshot pending rows from an older inbox before the recovery boundary retires.
        if self.previous_polling_stopped_at is not None:
            with self._db:
                for update_id, payload in self._db.execute(
                        "SELECT update_id, payload FROM updates WHERE processed = 0 AND age_at_stop IS NULL").fetchall():
                    self._db.execute("UPDATE updates SET age_at_stop = ? WHERE update_id = ?",
                                     (self._recovery_age(payload), update_id))

    def _recovery_age(self, payload: str) -> float | None:
        stopped_at, resumed_at = self.previous_polling_stopped_at, self.polling_resumed_at
        if stopped_at is None or resumed_at is None:
            return None
        from telegram import Update

        message = Update.de_json(json.loads(payload), None).effective_message
        date = getattr(message, "date", None)
        if date is not None and date.timestamp() < resumed_at:
            # Downtime does not age an update, including one sent just before the stop.
            return max(0, stopped_at - date.timestamp())
        return None

    def _save(self, update_id: int, payload: str) -> None:
        self._db.execute("INSERT OR IGNORE INTO updates (update_id, payload, age_at_stop) VALUES (?, ?, ?)",
                         (update_id, payload, self._recovery_age(payload)))

    @serialized
    def age_at_stop(self, update_id: int) -> float | None:
        row = self._db.execute("SELECT age_at_stop FROM updates WHERE update_id = ?", (update_id,)).fetchone()
        return row[0] if row else None

    @serialized
    def inspect_update(self, update_id: int) -> tuple[bool, float | None]:
        """Return ``(processed, age_at_stop)`` in a single SQLite lookup."""
        row = self._db.execute(
            "SELECT processed, age_at_stop FROM updates WHERE update_id = ?", (update_id,)
        ).fetchone()
        if row is None:
            return False, None
        return bool(row[0]), row[1]

    @serialized
    def polling_received(self, updates: list[dict[str, Any]]) -> None:
        """Commit the response before PTB sees it; retire the old boundary after the last page."""
        persisted_ids: list[int] = []
        with self._db:
            for update in updates:
                uid = int(update["update_id"])
                self._save(uid, json.dumps(update))
                persisted_ids.append(uid)
            # PTB requests the default maximum of 100. A full page can leave old
            # updates at Telegram; a shutdown's final getUpdates must keep its stop.
            if len(updates) < 100 and not self._stopping:
                self._db.execute("DELETE FROM polling")
        self._remember_persisted(*persisted_ids)

    @serialized
    def polling_stopped(self, stopped_at: int) -> None:
        self._stopping = True
        with self._db:
            # A failed recovery or repeated shutdown must not shorten the window.
            self._db.execute("INSERT OR IGNORE INTO polling (id, stopped_at) VALUES (1, ?)", (stopped_at,))

    async def put(self, update: Any) -> None:
        # Application's private stop sentinel is not a Telegram update.
        if hasattr(update, "update_id"):
            uid = int(update.update_id)
            # PollingRequest already persisted polled updates; skip the redundant second write.
            if not self.is_persisted(uid):
                await self._put_update(uid, update.to_json())
        await super().put(update)

    @serialized
    def _put_update(self, update_id: int, payload: str) -> None:
        if self._db.execute("SELECT 1 FROM updates WHERE update_id = ?", (update_id,)).fetchone() is not None:
            self._remember_persisted(update_id)
            return
        with self._db:
            self._save(update_id, payload)
        self._remember_persisted(update_id)

    @serialized
    def processed(self, update_id: int) -> bool:
        row = self._db.execute("SELECT processed FROM updates WHERE update_id = ?", (update_id,)).fetchone()
        return row is not None and bool(row[0])

    @serialized
    def finish(self, update_id: int) -> None:
        with self._db:
            # Keep only the dedupe key once delivered; no retained message contents.
            self._db.execute("UPDATE updates SET processed = 1, payload = NULL, age_at_stop = NULL WHERE update_id = ?",
                             (update_id,))
            self._db.execute(
                "DELETE FROM updates WHERE processed = 1 AND update_id <= ("
                "SELECT update_id FROM updates WHERE processed = 1 ORDER BY update_id DESC LIMIT 1 OFFSET ?)",
                (PROCESSED_KEPT,))
        self._remember_persisted(update_id)

    async def replay(self, bot: Any) -> None:
        from telegram import Update

        for (payload,) in await self._pending():
            await super().put(Update.de_json(json.loads(payload), bot))

    @serialized
    def _pending(self) -> list[tuple[str]]:
        rows = self._db.execute("SELECT update_id, payload FROM updates WHERE processed = 0 ORDER BY update_id").fetchall()
        self._remember_persisted(*(int(uid) for uid, _ in rows))
        return [(payload,) for _, payload in rows]
