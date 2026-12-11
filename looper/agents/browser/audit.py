"""PostgreSQL persistence and off-loop audit screenshot storage for managed browser Mode A."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...db.connection import get_pool
from .policy import WritePolicy, normalize_host

logger = logging.getLogger(__name__)

DEFAULT_PROFILE_ID = "profile-a"
DEFAULT_PROFILE_DIR = "browser/profile-a"
AUDIT_DIR_NAME = "browser-audit"
MAX_AUDIT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB (RFC D22)

_VALID_LOGIN_STATES = frozenset({"never", "logged_in", "login_required"})
_VALID_WRITE_POLICIES = frozenset(item.value for item in WritePolicy)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _profile_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "directory": str(row["directory"]),
        "login_state": str(row["login_state"]),
        "login_url": row.get("login_url"),
        "login_hosts": list(row.get("login_hosts") or ()),
        "allowed_hosts": list(row.get("allowed_hosts") or ()),
        "write_hosts": list(row.get("write_hosts") or ()),
        "write_policy": str(row["write_policy"]),
        "external_web": bool(row.get("external_web", False)),
        "logged_in_at": _iso(row.get("logged_in_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def _session_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "mode": str(row["mode"]),
        "profile_id": row.get("profile_id"),
        "initiator": str(row["initiator"]),
        "record_id": row.get("record_id"),
        "task_id": row.get("task_id"),
        "state": str(row["state"]),
        "end_reason": row.get("end_reason"),
        "actions": int(row.get("actions") or 0),
        "screenshots": int(row.get("screenshots") or 0),
        "snapshot_chars": int(row.get("snapshot_chars") or 0),
        "started_at": _iso(row.get("started_at")),
        "last_action_at": _iso(row.get("last_action_at")),
        "ended_at": _iso(row.get("ended_at")),
    }


def _decode_jsonb(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return {}
    return value


def _action_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "session_id": int(row["session_id"]),
        "seq": int(row["seq"]),
        "tool": str(row["tool"]),
        "arguments": _decode_jsonb(row.get("arguments")) or {},
        "url": row.get("url"),
        "target": _decode_jsonb(row.get("target")),
        "kind": str(row["kind"]),
        "effect": str(row["effect"]),
        "purpose": row.get("purpose"),
        "level": str(row["level"]),
        "decision": str(row["decision"]),
        "review_id": row.get("review_id"),
        "confirmation_id": row.get("confirmation_id"),
        "result": str(row["result"]),
        "screenshots": list(row.get("screenshots") or ()),
        "referenced_in": row.get("referenced_in"),
        "duration_ms": row.get("duration_ms"),
        "created_at": _iso(row.get("created_at")),
    }


def _clean_hosts(hosts: Sequence[str]) -> list[str]:
    seen: list[str] = []
    for raw in hosts:
        if not isinstance(raw, str):
            raise ValueError("host entries must be strings")
        host = normalize_host(raw)
        if not host:
            continue
        if any(ch.isspace() or "/" in ch for ch in host):
            raise ValueError(f"invalid host entry: {raw!r}")
        if host not in seen:
            seen.append(host)
    return seen


async def ensure_profile(
    profile_id: str = DEFAULT_PROFILE_ID,
    *,
    directory: str = DEFAULT_PROFILE_DIR,
    pool: Any = None,
) -> dict[str, Any]:
    """Ensure ``profile-a`` exists in ``browser_profiles`` and return its row."""
    db = pool or get_pool()
    await db.execute(
        "INSERT INTO browser_profiles (id, directory, login_state) "
        "VALUES ($1, $2, 'never') ON CONFLICT (id) DO NOTHING",
        profile_id,
        directory,
    )
    row = await db.fetchrow("SELECT * FROM browser_profiles WHERE id = $1", profile_id)
    assert row is not None
    return _profile_dict(row)


async def get_profile(profile_id: str = DEFAULT_PROFILE_ID, *, pool: Any = None) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow("SELECT * FROM browser_profiles WHERE id = $1", profile_id)
    return _profile_dict(row) if row is not None else None


async def update_browser_profile(
    changes: Mapping[str, Any],
    *,
    profile_id: str = DEFAULT_PROFILE_ID,
    pool: Any = None,
) -> dict[str, Any]:
    """Validate and update editable fields on ``browser_profiles``."""
    allowed = {"login_url", "login_hosts", "allowed_hosts", "write_hosts", "write_policy", "external_web"}
    unknown = [key for key in changes if key not in allowed]
    if unknown:
        raise ValueError(f"unknown profile field {unknown[0]!r}")
    if not changes:
        raise ValueError("give at least one profile field to update")

    await ensure_profile(profile_id, pool=pool)
    updates: dict[str, Any] = {}
    if "login_url" in changes:
        import urllib.parse

        val = changes["login_url"]
        if val is not None and not isinstance(val, str):
            raise ValueError("login_url must be a string or null")
        text = val.strip() if isinstance(val, str) else ""
        if text:
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
                raise ValueError("login_url must not contain control characters")
            parsed = urllib.parse.urlsplit(text)
            if parsed.scheme.lower() not in ("https", "http") or not parsed.hostname:
                raise ValueError("login_url must be a valid https:// or http:// URL with a hostname")
            if parsed.username is not None or parsed.password is not None:
                raise ValueError("login_url must not contain embedded credentials")
        updates["login_url"] = text or None
    for key in ("login_hosts", "allowed_hosts", "write_hosts"):
        if key in changes:
            val = changes[key]
            if not isinstance(val, list):
                raise ValueError(f"{key} must be a list of hostnames")
            updates[key] = _clean_hosts(val)
    if "write_policy" in changes:
        val = changes["write_policy"]
        if not isinstance(val, str) or val not in _VALID_WRITE_POLICIES:
            raise ValueError(f"write_policy must be one of: {', '.join(sorted(_VALID_WRITE_POLICIES))}")
        updates["write_policy"] = val
    if "external_web" in changes:
        val = changes["external_web"]
        if not isinstance(val, bool):
            raise ValueError("external_web must be a boolean")
        updates["external_web"] = val

    db = pool or get_pool()
    assignments = ", ".join(f"{col} = ${idx}" for idx, col in enumerate(updates, start=2))
    row = await db.fetchrow(
        f"UPDATE browser_profiles SET {assignments}, updated_at = now() WHERE id = $1 RETURNING *",
        profile_id,
        *updates.values(),
    )
    assert row is not None
    return _profile_dict(row)


async def set_login_state(
    login_state: str,
    *,
    profile_id: str = DEFAULT_PROFILE_ID,
    pool: Any = None,
) -> dict[str, Any]:
    """Update ``browser_profiles.login_state`` (and ``logged_in_at`` when transitioning to ``logged_in``)."""
    if login_state not in _VALID_LOGIN_STATES:
        raise ValueError(f"invalid login_state {login_state!r}")
    await ensure_profile(profile_id, pool=pool)
    db = pool or get_pool()
    if login_state == "logged_in":
        row = await db.fetchrow(
            "UPDATE browser_profiles SET login_state = $2, logged_in_at = now(), updated_at = now() "
            "WHERE id = $1 RETURNING *",
            profile_id,
            login_state,
        )
    else:
        row = await db.fetchrow(
            "UPDATE browser_profiles SET login_state = $2, updated_at = now() WHERE id = $1 RETURNING *",
            profile_id,
            login_state,
        )
    assert row is not None
    return _profile_dict(row)


async def create_session(
    *,
    mode: str = "profile",
    profile_id: str | None = DEFAULT_PROFILE_ID,
    initiator: str,
    record_id: int | None = None,
    task_id: str | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    db = pool or get_pool()
    row = await db.fetchrow(
        "INSERT INTO browser_sessions (mode, profile_id, initiator, record_id, task_id, state) "
        "VALUES ($1, $2, $3, $4, $5, 'open') RETURNING *",
        mode,
        profile_id,
        initiator,
        record_id,
        task_id,
    )
    assert row is not None
    return _session_dict(row)


async def update_session_counters(
    session_id: int,
    *,
    actions_delta: int = 0,
    screenshots_delta: int = 0,
    snapshot_chars_delta: int = 0,
    pool: Any = None,
) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        "UPDATE browser_sessions "
        "SET actions = actions + $2, screenshots = screenshots + $3, "
        "snapshot_chars = snapshot_chars + $4, last_action_at = now() "
        "WHERE id = $1 RETURNING *",
        session_id,
        actions_delta,
        screenshots_delta,
        snapshot_chars_delta,
    )
    return _session_dict(row) if row is not None else None


async def close_session(
    session_id: int,
    *,
    end_reason: str,
    pool: Any = None,
) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        "UPDATE browser_sessions SET state = 'closed', end_reason = $2, ended_at = COALESCE(ended_at, now()) "
        "WHERE id = $1 RETURNING *",
        session_id,
        end_reason,
    )
    return _session_dict(row) if row is not None else None


async def get_session(session_id: int, *, pool: Any = None) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow("SELECT * FROM browser_sessions WHERE id = $1", session_id)
    return _session_dict(row) if row is not None else None


async def list_sessions(
    *,
    task_id: str | None = None,
    state: str | None = None,
    limit: int = 50,
    pool: Any = None,
) -> list[dict[str, Any]]:
    db = pool or get_pool()
    capped = max(1, min(int(limit), 200))
    rows = await db.fetch(
        "SELECT * FROM browser_sessions "
        "WHERE ($1::text IS NULL OR task_id = $1) AND ($2::text IS NULL OR state = $2) "
        "ORDER BY started_at DESC, id DESC LIMIT $3",
        task_id,
        state,
        capped,
    )
    return [_session_dict(row) for row in rows]


async def insert_action(
    *,
    session_id: int,
    seq: int,
    tool: str,
    arguments: Mapping[str, Any],
    url: str | None,
    target: Mapping[str, Any] | None,
    kind: str,
    effect: str,
    purpose: str | None,
    level: str,
    decision: str,
    result: str,
    review_id: int | None = None,
    confirmation_id: str | None = None,
    screenshots: Sequence[str] = (),
    duration_ms: int | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    db = pool or get_pool()
    row = await db.fetchrow(
        "INSERT INTO browser_actions "
        "(session_id, seq, tool, arguments, url, target, kind, effect, purpose, level, "
        "decision, review_id, confirmation_id, result, screenshots, duration_ms) "
        "VALUES ($1, $2, $3, $4::jsonb, $5, $6::jsonb, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16) "
        "RETURNING *",
        session_id,
        seq,
        tool,
        json.dumps(dict(arguments), ensure_ascii=False, default=str),
        url,
        json.dumps(dict(target), ensure_ascii=False, default=str) if target is not None else None,
        kind,
        effect,
        purpose,
        level,
        decision,
        review_id,
        confirmation_id,
        result,
        list(screenshots),
        duration_ms,
    )
    assert row is not None
    return _action_dict(row)


async def update_action_result(
    action_id: int,
    *,
    decision: str | None = None,
    result: str,
    url: str | None = None,
    screenshots: Sequence[str] | None = None,
    duration_ms: int | None = None,
    pool: Any = None,
) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        "UPDATE browser_actions "
        "SET decision = COALESCE($2, decision), "
        "result = $3, "
        "url = COALESCE($4, url), "
        "screenshots = COALESCE($5, screenshots), "
        "duration_ms = COALESCE($6, duration_ms) "
        "WHERE id = $1 RETURNING *",
        action_id,
        decision,
        result,
        url,
        list(screenshots) if screenshots is not None else None,
        duration_ms,
    )
    return _action_dict(row) if row is not None else None


async def list_actions(
    *,
    session_id: int | None = None,
    task_id: str | None = None,
    limit: int = 100,
    pool: Any = None,
) -> list[dict[str, Any]]:
    db = pool or get_pool()
    capped = max(1, min(int(limit), 500))
    if session_id is not None:
        rows = await db.fetch(
            "SELECT * FROM browser_actions WHERE session_id = $1 ORDER BY seq ASC LIMIT $2",
            session_id,
            capped,
        )
    elif task_id is not None:
        rows = await db.fetch(
            "SELECT a.* FROM browser_actions a JOIN browser_sessions s ON s.id = a.session_id "
            "WHERE s.task_id = $1 ORDER BY a.created_at DESC, a.id DESC LIMIT $2",
            task_id,
            capped,
        )
    else:
        rows = await db.fetch(
            "SELECT * FROM browser_actions ORDER BY created_at DESC, id DESC LIMIT $1",
            capped,
        )
    return [_action_dict(row) for row in rows]


# --- Off-loop screenshot storage & retention helpers (sync helpers called via asyncio.to_thread) ---


def _write_screenshot_sync(
    runtime_root: Path,
    session_id: int,
    seq: int,
    phase: str,
    png_bytes: bytes,
) -> str:
    audit_root = runtime_root / AUDIT_DIR_NAME
    session_dir = audit_root / str(session_id)
    audit_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(audit_root, 0o700)
    session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(session_dir, 0o700)

    filename = f"{seq}-{phase}.png" if phase else f"{seq}.png"
    target = session_dir / filename
    tmp = session_dir / f".{filename}.{uuid.uuid4().hex}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, png_bytes)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    return f"{AUDIT_DIR_NAME}/{session_id}/{filename}"


async def write_audit_screenshot(
    runtime_root: Path,
    session_id: int,
    seq: int,
    phase: str,
    png_bytes: bytes,
) -> str:
    """Persist an audit PNG off the event loop with ``0o600`` permissions."""
    return await asyncio.to_thread(_write_screenshot_sync, runtime_root, session_id, seq, phase, png_bytes)


def _delete_session_dir_sync(runtime_root: Path, session_id: int) -> None:
    session_dir = runtime_root / AUDIT_DIR_NAME / str(session_id)
    if session_dir.exists():
        shutil.rmtree(session_dir, ignore_errors=True)


async def delete_session_screenshots(runtime_root: Path, session_id: int) -> None:
    await asyncio.to_thread(_delete_session_dir_sync, runtime_root, session_id)


def _cleanup_retention_sync(
    runtime_root: Path,
    *,
    retention_days: int,
    max_bytes: int = MAX_AUDIT_BYTES,
    now: float | None = None,
) -> dict[str, int]:
    audit_root = runtime_root / AUDIT_DIR_NAME
    if not audit_root.exists():
        return {"deleted_files": 0, "deleted_bytes": 0, "remaining_bytes": 0}

    cutoff = (time.time() if now is None else now) - max(1, retention_days) * 86400
    entries: list[tuple[float, int, Path]] = []
    for root_dir, _dirs, files in os.walk(audit_root):
        for fname in files:
            fpath = Path(root_dir) / fname
            try:
                st = fpath.stat()
            except OSError:
                continue
            entries.append((st.st_mtime, st.st_size, fpath))

    deleted_files = 0
    deleted_bytes = 0
    kept: list[tuple[float, int, Path]] = []
    for mtime, size, fpath in entries:
        if mtime < cutoff:
            try:
                fpath.unlink()
                deleted_files += 1
                deleted_bytes += size
            except OSError:
                kept.append((mtime, size, fpath))
        else:
            kept.append((mtime, size, fpath))

    # Enforce total byte cap by removing oldest files first.
    kept.sort(key=lambda item: item[0])
    total_bytes = sum(item[1] for item in kept)
    idx = 0
    while total_bytes > max_bytes and idx < len(kept):
        _mtime, size, fpath = kept[idx]
        idx += 1
        try:
            fpath.unlink()
            deleted_files += 1
            deleted_bytes += size
            total_bytes -= size
        except OSError:
            pass

    # Prune empty session subdirectories.
    for child in list(audit_root.iterdir()):
        if child.is_dir():
            try:
                child.rmdir()
            except OSError:
                pass

    return {
        "deleted_files": deleted_files,
        "deleted_bytes": deleted_bytes,
        "remaining_bytes": max(0, total_bytes),
    }


async def cleanup_retention(
    runtime_root: Path,
    *,
    retention_days: int,
    max_bytes: int = MAX_AUDIT_BYTES,
    now: float | None = None,
) -> dict[str, int]:
    """Delete audit screenshots older than ``retention_days`` or over ``max_bytes`` off-loop."""
    return await asyncio.to_thread(
        _cleanup_retention_sync,
        runtime_root,
        retention_days=retention_days,
        max_bytes=max_bytes,
        now=now,
    )
