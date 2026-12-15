"""Confined task workspace multimodal attachments under ``.looper-attachments/``.

Materializes operator-uploaded base64 images, PDFs, and log/text bundles as
read-only (``0o444``) files inside a task's local workspace so Planner, Worker,
and Reviewer CLIs can inspect them directly as local files. All path operations
enforce ``Path.resolve()`` confinement and ``O_NOFOLLOW`` against symlink and
``..`` traversal escapes.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import errno
import hashlib
import json
import mimetypes
import os
import re
import secrets
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import task_files
from .ops import ErrorCode, OpError

ATTACHMENTS_DIR_NAME = ".looper-attachments"
INDEX_FILENAME = "index.json"
INDEX_VERSION = 1
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MiB decoded cap
MAX_ENCODED_CHARS = ((MAX_ATTACHMENT_BYTES + 2) // 3) * 4 + 1024
MAX_ATTACHMENTS_PER_TASK = 100
MAX_FILENAME_LENGTH = 120
ATTACHMENT_FILE_MODE = 0o444

_ATTACHMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_CHAR_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DATA_URI_RE = re.compile(r"^data:([^;,]+);base64,(.*)$", re.DOTALL | re.IGNORECASE)

_EXTRA_MIME_TYPES: dict[str, str] = {
    ".log": "text/plain",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".ndjson": "application/x-ndjson",
    ".csv": "text/csv",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".diff": "text/plain",
    ".patch": "text/plain",
    ".out": "text/plain",
    ".err": "text/plain",
    ".trace": "text/plain",
    ".stacktrace": "text/plain",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sanitize_filename(raw: str) -> str:
    """Validate and sanitize an attachment filename, refusing traversal attempts."""
    if not isinstance(raw, str):
        raise OpError(ErrorCode.INVALID, "filename must be a string", field="filename")
    stripped = raw.strip()
    if not stripped:
        raise OpError(ErrorCode.INVALID, "filename must not be empty", field="filename")
    if "\x00" in stripped or "/" in stripped or "\\" in stripped or ".." in stripped:
        raise OpError(ErrorCode.INVALID, "filename must not contain path separators or traversal segments",
                      field="filename")
    if stripped in (".", "..") or stripped.lower() == INDEX_FILENAME:
        raise OpError(ErrorCode.INVALID, "filename is reserved", field="filename")

    cleaned = _SAFE_CHAR_RE.sub("_", stripped)
    cleaned = cleaned.lstrip(".")
    if not cleaned or cleaned.lower() == INDEX_FILENAME:
        raise OpError(ErrorCode.INVALID, "filename contains no usable characters", field="filename")

    if len(cleaned) > MAX_FILENAME_LENGTH:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and 1 <= len(ext) <= 16 and stem:
            keep = MAX_FILENAME_LENGTH - len(ext) - 1
            cleaned = f"{stem[:keep]}.{ext}"
        else:
            cleaned = cleaned[:MAX_FILENAME_LENGTH]

    cleaned = cleaned.rstrip("._") or "attachment"
    if cleaned.lower() == INDEX_FILENAME:
        raise OpError(ErrorCode.INVALID, "filename is reserved", field="filename")
    return cleaned


def _resolve_mime_type(filename: str, provided: str | None) -> str:
    if provided is not None:
        cleaned = provided.strip().lower()
        if cleaned:
            if "/" not in cleaned or len(cleaned) > 128 or any(ch.isspace() for ch in cleaned):
                raise OpError(ErrorCode.INVALID, "invalid mime_type", field="mime_type")
            return cleaned
    ext = Path(filename).suffix.lower()
    if ext in _EXTRA_MIME_TYPES:
        return _EXTRA_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def decode_base64_payload(content_base64: str) -> tuple[bytes, str | None]:
    """Decode and size-check a base64 attachment payload (max 10 MiB decoded)."""
    if not isinstance(content_base64, str) or not content_base64:
        raise OpError(ErrorCode.INVALID, "content_base64 must be a non-empty string", field="content_base64")

    inferred_mime: str | None = None
    payload = content_base64
    match = _DATA_URI_RE.match(payload)
    if match:
        inferred_mime = match.group(1).strip().lower() or None
        payload = match.group(2)

    compact = payload.replace("\r", "").replace("\n", "")
    if not compact:
        raise OpError(ErrorCode.INVALID, "attachment content must not be empty", field="content_base64")
    if len(compact) > MAX_ENCODED_CHARS:
        raise OpError(
            ErrorCode.INVALID,
            f"attachment exceeds maximum size of {MAX_ATTACHMENT_BYTES} bytes (10 MiB)",
            field="content_base64",
        )

    try:
        decoded = base64.b64decode(compact.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise OpError(ErrorCode.INVALID, "invalid base64 attachment content", field="content_base64") from None

    if not decoded:
        raise OpError(ErrorCode.INVALID, "attachment content must not be empty", field="content_base64")
    if len(decoded) > MAX_ATTACHMENT_BYTES:
        raise OpError(
            ErrorCode.INVALID,
            f"attachment exceeds maximum size of {MAX_ATTACHMENT_BYTES} bytes (10 MiB)",
            field="content_base64",
        )
    return decoded, inferred_mime


def _open_attachments_dir_fd(root: Path, *, create: bool) -> tuple[int | None, Path | None]:
    """Open ``<root>/.looper-attachments`` with ``O_NOFOLLOW`` and strict ``Path.resolve()`` confinement."""
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    resolved_root = root.resolve(strict=True)
    root_fd = os.open(resolved_root, os.O_RDONLY | o_directory)
    try:
        try:
            st = os.lstat(ATTACHMENTS_DIR_NAME, dir_fd=root_fd)
        except FileNotFoundError:
            if not create:
                return None, None
            os.mkdir(ATTACHMENTS_DIR_NAME, 0o755, dir_fd=root_fd)
        else:
            if stat.S_ISLNK(st.st_mode):
                raise OpError(ErrorCode.INVALID, "attachments directory must not be a symlink")
            if not stat.S_ISDIR(st.st_mode):
                raise OpError(ErrorCode.INVALID, "attachments path is not a directory")

        try:
            att_fd = os.open(ATTACHMENTS_DIR_NAME, os.O_RDONLY | o_directory | o_nofollow, dir_fd=root_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise OpError(ErrorCode.INVALID, "attachments directory must not be a symlink") from None
            raise

        try:
            resolved_att_dir = (resolved_root / ATTACHMENTS_DIR_NAME).resolve(strict=True)
            if not resolved_att_dir.is_relative_to(resolved_root) or resolved_att_dir == resolved_root:
                raise OpError(ErrorCode.INVALID, "attachments directory escapes task workspace")
        except Exception:
            os.close(att_fd)
            raise
        return att_fd, resolved_att_dir
    finally:
        os.close(root_fd)


def _read_index_sync(att_fd: int) -> list[dict[str, Any]]:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(INDEX_FILENAME, os.O_RDONLY | o_nofollow, dir_fd=att_fd)
    except FileNotFoundError:
        return []
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise OpError(ErrorCode.INVALID, "attachment index must not be a symlink") from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OpError(ErrorCode.INVALID, "attachment index is not a regular file")
        raw = os.read(fd, 2 * 1024 * 1024)
    finally:
        os.close(fd)
    if not raw:
        return []
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    items = parsed.get("attachments") if isinstance(parsed, dict) else None
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, dict)]


def _write_index_sync(att_fd: int, entries: list[dict[str, Any]]) -> None:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    payload = json.dumps(
        {"version": INDEX_VERSION, "attachments": entries},
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ).encode("utf-8") + b"\n"
    tmp_name = f".{INDEX_FILENAME}.{secrets.token_hex(6)}.tmp"
    fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o644, dir_fd=att_fd)
    try:
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            os.unlink(tmp_name, dir_fd=att_fd)
        except OSError:
            pass
        raise
    else:
        os.close(fd)

    try:
        st = os.lstat(INDEX_FILENAME, dir_fd=att_fd)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(st.st_mode):
            try:
                os.unlink(tmp_name, dir_fd=att_fd)
            except OSError:
                pass
            raise OpError(ErrorCode.INVALID, "attachment index must not be a symlink")

    os.replace(tmp_name, INDEX_FILENAME, src_dir_fd=att_fd, dst_dir_fd=att_fd)


def _validate_stored_name(name: Any) -> str | None:
    if not isinstance(name, str) or not name:
        return None
    if "/" in name or "\\" in name or "\x00" in name or ".." in name or name in (".", "..", INDEX_FILENAME):
        return None
    return name


def _list_attachments_sync(task_id: str, root: Path) -> dict[str, Any]:
    att_fd, att_dir = _open_attachments_dir_fd(root, create=False)
    if att_fd is None or att_dir is None:
        return {
            "task_id": task_id,
            "kind": "ok",
            "directory": ATTACHMENTS_DIR_NAME,
            "attachments": [],
            "reason": None,
        }
    try:
        raw_entries = _read_index_sync(att_fd)
        verified: list[dict[str, Any]] = []
        for entry in raw_entries:
            stored = _validate_stored_name(entry.get("stored_name"))
            att_id = entry.get("attachment_id")
            if not stored or not isinstance(att_id, str) or not _ATTACHMENT_ID_RE.fullmatch(att_id):
                continue
            try:
                st = os.lstat(stored, dir_fd=att_fd)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            try:
                resolved_file = (att_dir / stored).resolve(strict=True)
            except OSError:
                continue
            if not resolved_file.is_relative_to(att_dir):
                continue
            verified.append({
                "attachment_id": att_id,
                "filename": str(entry.get("filename") or stored),
                "stored_name": stored,
                "relative_path": f"{ATTACHMENTS_DIR_NAME}/{stored}",
                "mime_type": str(entry.get("mime_type") or "application/octet-stream"),
                "size_bytes": int(entry.get("size_bytes", st.st_size)),
                "sha256": str(entry.get("sha256") or ""),
                "created_at": str(entry.get("created_at") or ""),
            })
        return {
            "task_id": task_id,
            "kind": "ok",
            "directory": ATTACHMENTS_DIR_NAME,
            "attachments": verified,
            "reason": None,
        }
    finally:
        os.close(att_fd)


def _upload_attachment_sync(
    task_id: str,
    root: Path,
    *,
    safe_name: str,
    decoded: bytes,
    mime_type: str,
) -> dict[str, Any]:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    att_fd, att_dir = _open_attachments_dir_fd(root, create=True)
    assert att_fd is not None and att_dir is not None
    try:
        entries = _read_index_sync(att_fd)
        if len(entries) >= MAX_ATTACHMENTS_PER_TASK:
            raise OpError(
                ErrorCode.CONFLICT,
                f"task already has the maximum of {MAX_ATTACHMENTS_PER_TASK} attachments",
            )

        attachment_id = f"att_{secrets.token_hex(6)}"
        stored_name = f"{attachment_id}-{safe_name}"
        candidate = (att_dir / stored_name).resolve(strict=False)
        if not candidate.is_relative_to(att_dir) or candidate.parent != att_dir:
            raise OpError(ErrorCode.INVALID, "attachment path escapes attachments directory")

        try:
            fd = os.open(stored_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600, dir_fd=att_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise OpError(ErrorCode.INVALID, "attachment target must not be a symlink") from None
            raise

        try:
            view = memoryview(decoded)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
            os.fchmod(fd, ATTACHMENT_FILE_MODE)
        except Exception:
            os.close(fd)
            try:
                os.unlink(stored_name, dir_fd=att_fd)
            except OSError:
                pass
            raise
        else:
            os.close(fd)

        record = {
            "attachment_id": attachment_id,
            "filename": safe_name,
            "stored_name": stored_name,
            "relative_path": f"{ATTACHMENTS_DIR_NAME}/{stored_name}",
            "mime_type": mime_type,
            "size_bytes": len(decoded),
            "sha256": hashlib.sha256(decoded).hexdigest(),
            "created_at": _now_iso(),
        }
        entries.append(record)
        _write_index_sync(att_fd, entries)
        return {
            "task_id": task_id,
            "attachment": record,
        }
    finally:
        os.close(att_fd)


def _delete_attachment_sync(task_id: str, root: Path, *, attachment_id: str) -> dict[str, Any]:
    att_fd, att_dir = _open_attachments_dir_fd(root, create=False)
    if att_fd is None or att_dir is None:
        raise OpError(ErrorCode.NOT_FOUND, f"attachment {attachment_id!r} not found")
    try:
        entries = _read_index_sync(att_fd)
        target: dict[str, Any] | None = None
        remaining: list[dict[str, Any]] = []
        for entry in entries:
            if entry.get("attachment_id") == attachment_id and target is None:
                target = entry
            else:
                remaining.append(entry)
        if target is None:
            raise OpError(ErrorCode.NOT_FOUND, f"attachment {attachment_id!r} not found")

        stored = _validate_stored_name(target.get("stored_name"))
        if stored is None:
            raise OpError(ErrorCode.INVALID, "stored attachment name is invalid")

        try:
            st = os.lstat(stored, dir_fd=att_fd)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(st.st_mode):
                raise OpError(ErrorCode.INVALID, "attachment file must not be a symlink")
            if not stat.S_ISREG(st.st_mode):
                raise OpError(ErrorCode.INVALID, "attachment target is not a regular file")
            resolved_file = (att_dir / stored).resolve(strict=True)
            if not resolved_file.is_relative_to(att_dir) or resolved_file.parent != att_dir:
                raise OpError(ErrorCode.INVALID, "attachment path escapes attachments directory")
            os.unlink(stored, dir_fd=att_fd)

        _write_index_sync(att_fd, remaining)
        return {
            "task_id": task_id,
            "attachment_id": attachment_id,
            "deleted": True,
        }
    finally:
        os.close(att_fd)


async def list_attachments(task_id: str) -> dict[str, Any]:
    """List confined multimodal attachments materialized in a task's workspace."""
    root, reason = await task_files._resolve_task_root(task_id)
    if root is None:
        return {
            "task_id": task_id,
            "kind": "unavailable",
            "directory": ATTACHMENTS_DIR_NAME,
            "attachments": [],
            "reason": reason or "workspace_missing",
        }
    return await asyncio.to_thread(_list_attachments_sync, task_id, root)


async def upload_attachment(
    task_id: str,
    *,
    filename: str,
    content_base64: str,
    mime_type: str | None = None,
) -> dict[str, Any]:
    """Decode and materialize a read-only attachment under ``<workspace>/.looper-attachments/``."""
    safe_name = sanitize_filename(filename)
    decoded, inferred_mime = decode_base64_payload(content_base64)
    resolved_mime = _resolve_mime_type(safe_name, mime_type or inferred_mime)
    root, _reason = await task_files._resolve_task_root(task_id)
    if root is None:
        raise OpError(ErrorCode.CONFLICT, "task workspace is not available")
    return await asyncio.to_thread(
        _upload_attachment_sync,
        task_id,
        root,
        safe_name=safe_name,
        decoded=decoded,
        mime_type=resolved_mime,
    )


async def delete_attachment(task_id: str, *, attachment_id: str) -> dict[str, Any]:
    """Remove a materialized attachment and its index entry from ``<workspace>/.looper-attachments/``."""
    if (
        not isinstance(attachment_id, str)
        or not _ATTACHMENT_ID_RE.fullmatch(attachment_id)
        or ".." in attachment_id
    ):
        raise OpError(ErrorCode.INVALID, "invalid attachment_id", field="attachment_id")
    root, _reason = await task_files._resolve_task_root(task_id)
    if root is None:
        raise OpError(ErrorCode.CONFLICT, "task workspace is not available")
    return await asyncio.to_thread(_delete_attachment_sync, task_id, root, attachment_id=attachment_id)
