"""File-based full-result delivery for long completed task notices.

When a completed task's full result exceeds ``INLINE_RESULT_THRESHOLD_CHARS`` (1,000 characters),
remote channels (Telegram, Lark Bot, Lark CLI) send a concise inline summary plus the complete,
unmodified UTF-8 Markdown report as a ``.md`` file attachment. Short results (``<= 1,000`` chars)
bypass this module entirely and remain byte-identical.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import shutil
import tempfile
import unicodedata
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..db.connection import PoolNotInitializedError
from . import file_io
from .delivery_state import TRIGGER_CHARS, FileDeliveryStatus
from .log_redaction import redact

logger = logging.getLogger(__name__)

INLINE_RESULT_THRESHOLD_CHARS = TRIGGER_CHARS  # 1,000 characters
MAX_RESULT_FILE_BYTES = 10 * 1024 * 1024  # 10 MiB (safely below Lark 30 MiB & Telegram 50 MiB)
MAX_FILENAME_SLUG_CHARS = 40
MAX_FILENAME_SLUG_BYTES = 80
RESULT_FILE_READ_SECONDS = 3.0

# Lark Open Platform error codes indicating missing bot permission / scope (e.g. im:resource).
LARK_PERMISSION_DENIED_CODES = frozenset({99991672, 99991668, 99991679})
_LARK_PERMISSION_MARKERS = ("im:resource", "missing scope", "permission denied", "no permission", "access denied")
_TELEGRAM_PERMISSION_MARKERS = ("forbidden", "have no rights", "not enough rights", "chat_write_forbidden")
_UNSAFE_FILENAME_RE = re.compile(r'(?:\.{2,}|[/\\\x00<>:"|?*]+)')
_SPACE_DASH_RE = re.compile(r"[\s_-]+")
_SHORT_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_LINK_LINE_RE = re.compile(r"^(?:https?://\S+|\[https?://[^\]]+\]\(https?://[^)]+\))$")


# Terminal states that must never be retried automatically on redelivery.
_NON_RETRYABLE_STATUSES = frozenset({
    FileDeliveryStatus.SENT,
    FileDeliveryStatus.PERMISSION_MISSING,
    FileDeliveryStatus.SKIPPED_TOO_LARGE,
})


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def result_filename(task_id: str, title: str = "") -> str:
    """Build a safe bare ``.md`` filename for a task's full result report.

    Format: ``task-<short_id>-<sanitized_title>.md`` when ``title`` yields a safe slug,
    otherwise ``task-<short_id>-result.md``. Never contains path separators or traversal.
    """
    raw_id = (task_id or "").strip()
    if raw_id.lower().startswith("task-"):
        raw_id = raw_id[5:]
    short_id = _SHORT_ID_RE.sub("", raw_id)[:12] or "unknown"

    cleaned_title = "".join(
        ch for ch in (title or "")
        if unicodedata.category(ch) not in ("Cc", "Cf")
    )
    cleaned_title = _UNSAFE_FILENAME_RE.sub(" ", cleaned_title)
    cleaned_title = _SPACE_DASH_RE.sub("-", cleaned_title).strip(".-_")
    if len(cleaned_title) > MAX_FILENAME_SLUG_CHARS:
        cleaned_title = cleaned_title[:MAX_FILENAME_SLUG_CHARS].rstrip(".-_")
    cleaned_title = _truncate_utf8(cleaned_title, MAX_FILENAME_SLUG_BYTES).rstrip(".-_")
    if not cleaned_title or cleaned_title in {".", ".."}:
        name = f"task-{short_id}-result.md"
    else:
        name = f"task-{short_id}-{cleaned_title}.md"
    return _validate_bare_filename(name)


def _validate_bare_filename(filename: str) -> str:
    if (
        not isinstance(filename, str)
        or not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or ".." in filename
        or not filename.endswith(".md")
    ):
        raise ValueError(f"invalid result filename: {filename!r}")
    return filename


def select_full_result(
    result_summary: str | None,
    stored_step_summary: str | None = None,
) -> tuple[str, str] | None:
    """Select the complete verbatim result text when it exceeds ``INLINE_RESULT_THRESHOLD_CHARS``.

    Returns ``(text, source)`` where ``source`` is ``"step_summary"`` or ``"result_summary"``,
    or ``None`` when neither exceeds the threshold (keeping short results byte-identical).
    Never mutates or fabricates result text.
    """
    step = stored_step_summary if isinstance(stored_step_summary, str) else ""
    summary = result_summary if isinstance(result_summary, str) else ""
    if len(step) > INLINE_RESULT_THRESHOLD_CHARS and len(step) >= len(summary):
        return step, "step_summary"
    if len(summary) > INLINE_RESULT_THRESHOLD_CHARS:
        return summary, "result_summary"
    return None


@dataclass(frozen=True)
class ResultFileSpec:
    """Lightweight metadata attached to a ``Notice`` when full result file delivery applies."""

    task_id: str
    run_no: int
    filename: str
    char_count: int
    byte_size: int
    sha256: str
    source: str = "result_summary"  # "result_summary" | "step_summary"
    inline_content: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id:
            raise ValueError("result_file task_id must be a nonempty string")
        if not isinstance(self.run_no, int) or isinstance(self.run_no, bool) or self.run_no < 0:
            raise ValueError("result_file run_no must be a non-negative int")
        _validate_bare_filename(self.filename)
        if self.source not in {"result_summary", "step_summary"}:
            raise ValueError(f"invalid result_file source: {self.source!r}")

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "task_id": self.task_id,
            "run_no": self.run_no,
            "filename": self.filename,
            "char_count": self.char_count,
            "byte_size": self.byte_size,
            "sha256": self.sha256,
            "source": self.source,
        }
        if self.inline_content is not None:
            payload["content"] = self.inline_content
        return payload

    @classmethod
    def from_payload(cls, raw: Any) -> ResultFileSpec | None:
        if not isinstance(raw, Mapping):
            return None
        try:
            task_id = raw["task_id"]
            run_no = raw["run_no"]
            filename = raw["filename"]
            char_count = int(raw["char_count"])
            byte_size = int(raw["byte_size"])
            sha256 = str(raw.get("sha256") or "")
            source = str(raw.get("source") or "result_summary")
            content = raw.get("content")
            if content is not None and not isinstance(content, str):
                content = None
            return cls(
                task_id=task_id,
                run_no=run_no,
                filename=filename,
                char_count=char_count,
                byte_size=byte_size,
                sha256=sha256,
                source=source,
                inline_content=content,
            )
        except (KeyError, TypeError, ValueError):
            return None


def build_result_file_spec(
    *,
    task_id: str,
    run_no: int,
    title: str = "",
    result_summary: str | None = None,
    stored_step_summary: str | None = None,
    inline_content: str | None = None,
) -> ResultFileSpec | None:
    """Create a ``ResultFileSpec`` if the task's full result exceeds ``INLINE_RESULT_THRESHOLD_CHARS``."""
    selected = select_full_result(result_summary, stored_step_summary)
    if selected is None:
        return None
    full_text, source = selected
    raw_bytes = full_text.encode("utf-8")
    return ResultFileSpec(
        task_id=task_id,
        run_no=run_no,
        filename=result_filename(task_id, title),
        char_count=len(full_text),
        byte_size=len(raw_bytes),
        sha256=hashlib.sha256(raw_bytes).hexdigest(),
        source=source,
        inline_content=inline_content,
    )


def file_delivery_dedupe_key(task_id: str, run_no: int, channel_id: str, chat_id: str) -> str:
    """Deterministic idempotency key for a task run's result file delivery to one channel target."""
    return f"result_file:{task_id}:{run_no}:{channel_id}:{chat_id}"


@dataclass(frozen=True)
class FileDeliveryResult:
    """Typed outcome of attempting to deliver a task's full result file."""

    status: FileDeliveryStatus
    filename: str
    byte_size: int
    channel_id: str
    external_id: str | None = None
    file_key: str | None = None
    error_code: int | None = None
    error: str | None = None
    operator_note: str | None = None
    sha256: str = ""
    dedupe_key: str = ""
    recorded_at: str | None = None

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status.value,
            "filename": self.filename,
            "byte_size": self.byte_size,
            "channel_id": self.channel_id,
        }
        if self.external_id:
            payload["external_id"] = self.external_id
        if self.file_key:
            payload["file_key"] = self.file_key
        if self.error_code is not None:
            payload["error_code"] = self.error_code
        if self.error:
            payload["error"] = redact(self.error)[:500]
        if self.operator_note:
            payload["operator_note"] = self.operator_note
        if self.sha256:
            payload["sha256"] = self.sha256
        if self.dedupe_key:
            payload["dedupe_key"] = self.dedupe_key
        if self.recorded_at:
            payload["recorded_at"] = self.recorded_at
        return payload

    @classmethod
    def from_json(cls, raw: Any) -> FileDeliveryResult | None:
        if not isinstance(raw, Mapping):
            return None
        try:
            status = FileDeliveryStatus(raw["status"])
            filename = str(raw["filename"])
            byte_size = int(raw["byte_size"])
            channel_id = str(raw.get("channel_id") or "")
            error_code = raw.get("error_code")
            return cls(
                status=status,
                filename=filename,
                byte_size=byte_size,
                channel_id=channel_id,
                external_id=str(raw["external_id"]) if raw.get("external_id") else None,
                file_key=str(raw["file_key"]) if raw.get("file_key") else None,
                error_code=int(error_code) if isinstance(error_code, int) and not isinstance(error_code, bool) else None,
                error=str(raw["error"]) if raw.get("error") else None,
                operator_note=str(raw["operator_note"]) if raw.get("operator_note") else None,
                sha256=str(raw.get("sha256") or ""),
                dedupe_key=str(raw.get("dedupe_key") or ""),
                recorded_at=str(raw["recorded_at"]) if raw.get("recorded_at") else None,
            )
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True)
class PreparedFileDelivery:
    """Result of pre-flight idempotency, size-cap, and content loading checks."""

    spec: ResultFileSpec
    dedupe_key: str
    already_handled: bool = False
    content: str | None = None
    pre_result: FileDeliveryResult | None = None


def concise_notice_text(text: str, *, max_chars: int = INLINE_RESULT_THRESHOLD_CHARS) -> str:
    """Shorten an oversized notice body into a concise inline summary, preserving header and trailing task link.

    Notices at or below ``max_chars`` are returned unchanged.
    """
    if len(text) <= max_chars:
        return text
    lines = text.split("\n")
    head = lines[0]
    tail_link = ""
    body_lines = lines[1:]
    if body_lines and _LINK_LINE_RE.match(body_lines[-1].strip()):
        tail_link = body_lines.pop()
    body = "\n".join(body_lines).strip()
    overhead = len(head) + (1 + len(tail_link) if tail_link else 0) + 2  # newline + ellipsis
    budget = max(80, max_chars - overhead)
    if len(body) > budget:
        clipped = body[:budget].rstrip()
        if "\n" in clipped and len(clipped) > budget // 2:
            clipped = clipped.rsplit("\n", 1)[0].rstrip() or clipped
        body = f"{clipped}…"
    parts = [head]
    if body:
        parts.append(body)
    if tail_link:
        parts.append(tail_link)
    return "\n".join(parts)


def degradation_note(
    status: FileDeliveryStatus,
    *,
    filename: str,
    channel: str = "",
    task_id: str = "",
) -> str:
    """Return a concise, operator-actionable note for non-sent file delivery states."""
    if status is FileDeliveryStatus.PERMISSION_MISSING:
        if channel in {"lark", "lark_bot"}:
            return (
                f"注：完整结果文件（{filename}）未发送 — 机器人缺少飞书文件上传权限（im:resource），"
                "请在飞书开放平台为机器人应用开通 im:resource 权限，或在 Looper 任务页查看/下载完整结果。"
            )
        return (
            f"注：完整结果文件（{filename}）未发送 — 机器人缺少发送文件权限，请检查频道机器人权限或在 Looper 任务页查看完整结果。"
        )
    if status is FileDeliveryStatus.SKIPPED_TOO_LARGE:
        limit_mb = MAX_RESULT_FILE_BYTES // (1024 * 1024)
        return (
            f"注：完整结果文件（{filename}）超过 {limit_mb} MiB 上限，已跳过文件发送，请在 Looper 任务页查看或下载完整结果。"
        )
    if status is FileDeliveryStatus.FAILED:
        return (
            f"注：完整结果文件（{filename}）发送失败，以上为摘要；请在 Looper 任务页查看或下载完整结果。"
        )
    return ""


def append_note(text: str, note: str | None) -> str:
    """Append a concise operator-actionable note once to an inline notice."""
    if not note or note in text:
        return text
    return f"{text.rstrip()}\n\n{note}"


def classify_lark_file_error(exc: Exception) -> tuple[FileDeliveryStatus, int | None]:
    """Classify a Lark file upload/send error into a typed ``FileDeliveryStatus`` and optional error code."""
    code = getattr(exc, "code", None)
    if not isinstance(code, int) or isinstance(code, bool):
        code = None
    http_status = getattr(exc, "http_status", None)
    message = str(exc).lower()
    if (
        code in LARK_PERMISSION_DENIED_CODES
        or http_status == 403
        or any(marker in message for marker in _LARK_PERMISSION_MARKERS)
    ):
        return FileDeliveryStatus.PERMISSION_MISSING, code
    return FileDeliveryStatus.FAILED, code


def classify_telegram_file_error(exc: Exception) -> FileDeliveryStatus:
    """Classify a Telegram ``send_document`` error into a typed ``FileDeliveryStatus``."""
    name = type(exc).__name__.lower()
    message = str(exc).lower()
    if name == "forbidden" or any(marker in message for marker in _TELEGRAM_PERMISSION_MARKERS):
        return FileDeliveryStatus.PERMISSION_MISSING
    return FileDeliveryStatus.FAILED


def _file_size_sync(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


async def file_size_bytes(path: Path) -> int:
    """Read ``path``'s byte size off the event loop, returning 0 if missing/unreadable."""
    return await file_io.run(_file_size_sync, path)


@contextlib.contextmanager
def temp_result_file(content: str, filename: str) -> Iterator[Path]:
    """Atomically write verbatim UTF-8 Markdown to an isolated temp directory and clean up in ``finally``."""
    safe_name = _validate_bare_filename(filename)
    tmp_dir = Path(tempfile.mkdtemp(prefix="looper-result-"))
    try:
        os.chmod(tmp_dir, 0o700)
        staging = tmp_dir / f".{safe_name}.tmp"
        target = tmp_dir / safe_name
        data = content.encode("utf-8")
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                staging.unlink(missing_ok=True)
            raise
        os.replace(staging, target)
        yield target
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def prepare_result_file(
    spec: ResultFileSpec,
    *,
    channel_id: str,
    chat_id: str,
    channel_type: str = "",
    resumed: bool = False,
) -> PreparedFileDelivery:
    """Check idempotency, enforce the 10 MiB cap, and load verbatim full result content."""
    from ..db import task_delivery

    dedupe_key = file_delivery_dedupe_key(spec.task_id, spec.run_no, channel_id, chat_id)
    if resumed:
        return PreparedFileDelivery(spec=spec, dedupe_key=dedupe_key, already_handled=True)

    # Check durable DB state to avoid duplicate sends or infinite retries across replays.
    try:
        async with asyncio.timeout(RESULT_FILE_READ_SECONDS):
            existing = await task_delivery.read_file_delivery(spec.task_id, spec.run_no)
    except (PoolNotInitializedError, TimeoutError):
        existing = None
    except Exception:
        logger.debug("task %s: cannot read prior file delivery state", spec.task_id, exc_info=True)
        existing = None

    prior = FileDeliveryResult.from_json(existing)
    if prior is not None and prior.dedupe_key == dedupe_key and (
        prior.status in _NON_RETRYABLE_STATUSES or prior.status is FileDeliveryStatus.FAILED
    ):
        return PreparedFileDelivery(spec=spec, dedupe_key=dedupe_key, already_handled=True)

    now_iso = datetime.now(timezone.utc).isoformat()
    if spec.byte_size > MAX_RESULT_FILE_BYTES:
        note = degradation_note(
            FileDeliveryStatus.SKIPPED_TOO_LARGE,
            filename=spec.filename,
            channel=channel_type,
            task_id=spec.task_id,
        )
        return PreparedFileDelivery(
            spec=spec,
            dedupe_key=dedupe_key,
            pre_result=FileDeliveryResult(
                status=FileDeliveryStatus.SKIPPED_TOO_LARGE,
                filename=spec.filename,
                byte_size=spec.byte_size,
                channel_id=channel_id,
                error=f"result file size {spec.byte_size} bytes exceeds {MAX_RESULT_FILE_BYTES} bytes limit",
                operator_note=note,
                sha256=spec.sha256,
                dedupe_key=dedupe_key,
                recorded_at=now_iso,
            ),
        )

    content = spec.inline_content
    if content is None:
        try:
            async with asyncio.timeout(RESULT_FILE_READ_SECONDS):
                content = await task_delivery.load_result_file_text(spec.task_id, spec.run_no, spec.source)
        except (PoolNotInitializedError, TimeoutError):
            content = None
        except Exception:
            logger.warning("task %s: failed to load result file content from db", spec.task_id, exc_info=True)
            content = None

    if not isinstance(content, str) or not content:
        note = degradation_note(
            FileDeliveryStatus.FAILED,
            filename=spec.filename,
            channel=channel_type,
            task_id=spec.task_id,
        )
        return PreparedFileDelivery(
            spec=spec,
            dedupe_key=dedupe_key,
            pre_result=FileDeliveryResult(
                status=FileDeliveryStatus.FAILED,
                filename=spec.filename,
                byte_size=spec.byte_size,
                channel_id=channel_id,
                error="full result content unavailable for file delivery",
                operator_note=note,
                sha256=spec.sha256,
                dedupe_key=dedupe_key,
                recorded_at=now_iso,
            ),
        )

    actual_bytes = len(content.encode("utf-8"))
    if actual_bytes > MAX_RESULT_FILE_BYTES:
        note = degradation_note(
            FileDeliveryStatus.SKIPPED_TOO_LARGE,
            filename=spec.filename,
            channel=channel_type,
            task_id=spec.task_id,
        )
        return PreparedFileDelivery(
            spec=spec,
            dedupe_key=dedupe_key,
            pre_result=FileDeliveryResult(
                status=FileDeliveryStatus.SKIPPED_TOO_LARGE,
                filename=spec.filename,
                byte_size=actual_bytes,
                channel_id=channel_id,
                error=f"result file size {actual_bytes} bytes exceeds {MAX_RESULT_FILE_BYTES} bytes limit",
                operator_note=note,
                sha256=spec.sha256,
                dedupe_key=dedupe_key,
                recorded_at=now_iso,
            ),
        )

    return PreparedFileDelivery(spec=spec, dedupe_key=dedupe_key, content=content)


def log_file_delivery(spec: ResultFileSpec, result: FileDeliveryResult) -> None:
    """Emit a structured, credential-redacted diagnostic log entry for a result file delivery attempt."""
    error_text = redact(result.error) if result.error else None
    if result.status is FileDeliveryStatus.SENT:
        logger.info(
            "result_file_delivery status=%s task_id=%s run_no=%s channel_id=%s filename=%s byte_size=%s external_id=%s",
            result.status.value,
            spec.task_id,
            spec.run_no,
            result.channel_id,
            result.filename,
            result.byte_size,
            result.external_id or "",
        )
    else:
        logger.warning(
            "result_file_delivery status=%s task_id=%s run_no=%s channel_id=%s filename=%s byte_size=%s error_code=%s error=%s",
            result.status.value,
            spec.task_id,
            spec.run_no,
            result.channel_id,
            result.filename,
            result.byte_size,
            result.error_code if result.error_code is not None else "",
            error_text or "",
        )


async def record_file_delivery_safe(spec: ResultFileSpec, result: FileDeliveryResult) -> bool:
    """Persist typed file delivery state on ``tasks.delivery``; never breaks notice delivery if DB is unavailable."""
    from ..db import task_delivery

    log_file_delivery(spec, result)
    try:
        async with asyncio.timeout(RESULT_FILE_READ_SECONDS):
            return await task_delivery.record_file_delivery(
                spec.task_id,
                spec.run_no,
                result.to_json(),
                body_sha256=spec.sha256,
                char_count=spec.char_count,
            )
    except (PoolNotInitializedError, TimeoutError):
        return False
    except Exception:
        logger.warning("task %s: failed to persist file delivery state", spec.task_id, exc_info=True)
        return False
