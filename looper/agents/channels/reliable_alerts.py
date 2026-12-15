"""Reliable bounded outbound alert delivery with exponential backoff retry.

Wraps outbound alert/recovery/run_notice sends so transient transport failures
are persisted to ``outbound_alert_retries`` instead of silently dropped. When a
``recovery`` notice is sent while prior ``alert`` rows for the same
``(source_kind, source_id)`` are still ``pending``, it prepends a clipped
summary of those undelivered alerts and marks them ``superseded`` upon
successful delivery.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ...db import alert_retries
from ...db.connection import PoolFencedError, PoolNotInitializedError

logger = logging.getLogger(__name__)

BACKOFF_SECONDS: tuple[int, ...] = (15, 60, 240, 600, 1800)
DEFAULT_MAX_ATTEMPTS = len(BACKOFF_SECONDS)
SUMMARY_MAX_CHARS = 240
RECOVERY_SUMMARY_PREFIX = "[补发此前未送达告警摘要]"

SendFn = Callable[[str, str, str], Awaitable[Any]]


@dataclass(frozen=True)
class DeliveryOutcome:
    """Result of one ``deliver_with_retry_queue`` call."""

    delivered: bool
    queued: bool
    retry_id: str | None = None
    superseded_count: int = 0
    error: str = ""
    message_text: str = ""


@dataclass(frozen=True)
class DrainSummary:
    """Counts produced by one ``drain_due_retries`` pass."""

    processed: int = 0
    delivered: int = 0
    rescheduled: int = 0
    expired: int = 0
    superseded: int = 0


def next_backoff_seconds(attempt_count: int) -> int:
    """Return the exponential backoff delay in seconds for ``attempt_count``."""
    idx = min(max(int(attempt_count), 0), len(BACKOFF_SECONDS) - 1)
    return BACKOFF_SECONDS[idx]


def _utcnow(now: datetime | None = None) -> datetime:
    return now if now is not None else datetime.now(timezone.utc)


def _interpret_send_result(result: Any) -> tuple[bool, str]:
    if isinstance(result, bool):
        return (result, "" if result else "send returned False")
    if isinstance(result, tuple) and len(result) >= 1:
        ok = bool(result[0])
        if ok:
            return (True, "")
        err = str(result[1] or "") if len(result) >= 2 else ""
        return (False, err or "send failed")
    ok = bool(result)
    return (ok, "" if ok else "send failed")


def _clip_undelivered_summary(pending_alerts: Sequence[dict[str, Any]]) -> str:
    snippets: list[str] = []
    for row in pending_alerts:
        flat = " ".join(str(row.get("message_text") or "").split())
        if flat and flat not in snippets:
            snippets.append(flat)
    joined = "；".join(snippets) if snippets else "此前存在未送达告警"
    if len(joined) > SUMMARY_MAX_CHARS:
        return joined[: SUMMARY_MAX_CHARS - 1] + "…"
    return joined


async def _invoke_send(send_fn: SendFn, channel_id: str, chat_id: str, text: str) -> tuple[bool, str]:
    try:
        raw = await send_fn(channel_id, chat_id, text)
        return _interpret_send_result(raw)
    except Exception as exc:
        return (False, f"{type(exc).__name__}: {exc}")


async def deliver_with_retry_queue(
    send_fn: SendFn,
    *,
    source_kind: str,
    source_id: str,
    alert_kind: str,
    dedupe_key: str,
    channel_id: str,
    chat_id: str,
    message_text: str,
    now: datetime | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    max_pending: int = alert_retries.MAX_ACTIVE_PENDING_ROWS,
    pool: Any = None,
) -> DeliveryOutcome:
    """Deliver an outbound alert, enqueueing to ``outbound_alert_retries`` on failure.

    If ``alert_kind == "recovery"`` and prior ``pending`` ``alert`` rows exist
    for ``(source_kind, source_id)``, prepends
    ``[补发此前未送达告警摘要] <clipped_summary>\\n\\n`` to ``message_text`` and
    marks those prior alerts ``superseded`` once delivered.
    """
    ts = _utcnow(now)
    pending_alerts: list[dict[str, Any]] = []
    effective_text = message_text

    if alert_kind == "recovery":
        try:
            pending_alerts = await alert_retries.list_pending_alerts(
                source_kind=source_kind,
                source_id=source_id,
                pool=pool,
            )
        except (PoolNotInitializedError, PoolFencedError):
            logger.debug("alert retry queue unavailable while checking pending alerts for %s/%s", source_kind, source_id)
        if pending_alerts:
            summary = _clip_undelivered_summary(pending_alerts)
            effective_text = f"{RECOVERY_SUMMARY_PREFIX} {summary}\n\n{message_text}"

    delivered, error = await _invoke_send(send_fn, channel_id, chat_id, effective_text)
    if delivered:
        superseded = 0
        if alert_kind == "recovery" and pending_alerts:
            try:
                superseded = await alert_retries.supersede_pending_alerts(
                    source_kind=source_kind,
                    source_id=source_id,
                    retry_ids=[row["retry_id"] for row in pending_alerts],
                    now=ts,
                    pool=pool,
                )
            except (PoolNotInitializedError, PoolFencedError):
                logger.debug("alert retry queue unavailable while superseding alerts for %s/%s", source_kind, source_id)
        return DeliveryOutcome(
            delivered=True,
            queued=False,
            superseded_count=superseded,
            message_text=effective_text,
        )

    try:
        row = await alert_retries.enqueue_or_dedupe(
            source_kind=source_kind,
            source_id=source_id,
            alert_kind=alert_kind,
            dedupe_key=dedupe_key,
            channel_id=channel_id,
            chat_id=chat_id,
            message_text=effective_text,
            next_retry_at=ts + timedelta(seconds=next_backoff_seconds(0)),
            max_attempts=max_attempts,
            last_error=error,
            attempt_count=0,
            now=ts,
            max_pending=max_pending,
            pool=pool,
        )
    except (PoolNotInitializedError, PoolFencedError):
        logger.warning(
            "outbound alert %s/%s (%s) failed and DB pool is unavailable; dropping retry: %s",
            source_kind,
            source_id,
            alert_kind,
            error,
        )
        return DeliveryOutcome(
            delivered=False,
            queued=False,
            error=error,
            message_text=effective_text,
        )

    logger.warning(
        "outbound alert %s/%s (%s) delivery failed; queued retry_id=%s next_retry_at=%s error=%s",
        source_kind,
        source_id,
        alert_kind,
        row["retry_id"],
        row["next_retry_at"].isoformat() if isinstance(row.get("next_retry_at"), datetime) else row.get("next_retry_at"),
        error,
    )
    return DeliveryOutcome(
        delivered=False,
        queued=True,
        retry_id=row["retry_id"],
        error=error,
        message_text=effective_text,
    )


async def drain_due_retries(
    send_fn: SendFn,
    *,
    now: datetime | None = None,
    limit: int = 20,
    source_kind: str | None = None,
    pool: Any = None,
) -> DrainSummary:
    """Deliver due pending alerts using exponential backoff and bounded attempts."""
    ts = _utcnow(now)
    try:
        due_rows = await alert_retries.list_due(
            now=ts,
            limit=limit,
            source_kind=source_kind,
            pool=pool,
        )
    except (PoolNotInitializedError, PoolFencedError):
        return DrainSummary()

    processed = 0
    delivered_count = 0
    rescheduled_count = 0
    expired_count = 0
    superseded_count = 0
    superseded_sources: set[tuple[str, str]] = set()

    for row in due_rows:
        source_key = (row["source_kind"], row["source_id"])
        if row["alert_kind"] == "alert" and source_key in superseded_sources:
            continue

        processed += 1
        ok, error = await _invoke_send(
            send_fn,
            row["channel_id"],
            row["chat_id"],
            row["message_text"],
        )
        if ok:
            updated = await alert_retries.mark_delivered(row["retry_id"], now=ts, pool=pool)
            if updated is not None:
                delivered_count += 1
                if row["alert_kind"] == "recovery":
                    sup = await alert_retries.supersede_pending_alerts(
                        source_kind=row["source_kind"],
                        source_id=row["source_id"],
                        now=ts,
                        pool=pool,
                    )
                    superseded_count += sup
                    superseded_sources.add(source_key)
            continue

        next_attempt = int(row["attempt_count"]) + 1
        max_attempts = int(row["max_attempts"])
        if next_attempt >= max_attempts:
            await alert_retries.mark_retry_failed(
                row["retry_id"],
                error=error,
                next_retry_at=None,
                expire=True,
                now=ts,
                pool=pool,
            )
            expired_count += 1
        else:
            delay = next_backoff_seconds(next_attempt)
            await alert_retries.mark_retry_failed(
                row["retry_id"],
                error=error,
                next_retry_at=ts + timedelta(seconds=delay),
                expire=False,
                now=ts,
                pool=pool,
            )
            rescheduled_count += 1

    return DrainSummary(
        processed=processed,
        delivered=delivered_count,
        rescheduled=rescheduled_count,
        expired=expired_count,
        superseded=superseded_count,
    )


class ReliableAlertQueue:
    """Facade binding a ``send_fn`` and ``clock`` to the durable alert retry queue."""

    def __init__(
        self,
        send_fn: SendFn,
        *,
        clock: Callable[[], datetime] | None = None,
        pool: Any = None,
    ) -> None:
        self._send_fn = send_fn
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._pool = pool

    async def deliver(
        self,
        *,
        source_kind: str,
        source_id: str,
        alert_kind: str,
        dedupe_key: str,
        channel_id: str,
        chat_id: str,
        message_text: str,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        max_pending: int = alert_retries.MAX_ACTIVE_PENDING_ROWS,
    ) -> DeliveryOutcome:
        return await deliver_with_retry_queue(
            self._send_fn,
            source_kind=source_kind,
            source_id=source_id,
            alert_kind=alert_kind,
            dedupe_key=dedupe_key,
            channel_id=channel_id,
            chat_id=chat_id,
            message_text=message_text,
            now=self._clock(),
            max_attempts=max_attempts,
            max_pending=max_pending,
            pool=self._pool,
        )

    async def drain(
        self,
        *,
        limit: int = 20,
        source_kind: str | None = None,
    ) -> DrainSummary:
        return await drain_due_retries(
            self._send_fn,
            now=self._clock(),
            limit=limit,
            source_kind=source_kind,
            pool=self._pool,
        )
