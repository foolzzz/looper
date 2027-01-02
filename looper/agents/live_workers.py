"""Duplex LiveWorkerPool, Digital Employee task coordinator helpers, and async live reviewer."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import posixpath
import re
import shutil
import subprocess
import time
import uuid
import weakref
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .drain import DrainState

from ..db import bot_sessions as db_bot_sessions
from ..db import chat as db_chat
from ..db import live_workers as db_live_workers
from ..db import llm_records as db_llm_records
from ..db import profile_registry as db_profile_registry
from ..db import projects as db_projects
from ..db import room as db_room
from ..db import specialists as db_specialists
from ..db import system_settings as db_system_settings
from ..db import task_outcomes as db_task_outcomes
from ..db import tasks as db_tasks
from . import agent_settings, git_jail, git_safe, knowledge as project_knowledge
from .agent_settings import Access, AgentType, Launch, filter_supported_kwargs
from .broadcast import Broadcaster
from .knowledge import EMPTY_KNOWLEDGE
from .library import EMPTY_LIBRARY
from .managers_api import DEFAULT_MANAGER_ID
from .message import MessageEnvelope, MessageType, channel_address, manager_address
from .ops import ErrorCode, OpError
from .room import PLANNER, Member, MemberKind, Presence, RoomInput, Seat
from .runtimes import RuntimeUnsupported
from .runtimes.channel import DeliveryResult
from .runtimes.live_session import LiveChatSession, LiveTurnResult, build_live_session
from .session_routing import TASK_THREAD, task_key

logger = logging.getLogger(__name__)

COORDINATOR_MODE_KEY = "execution.default_coordinator_mode"
DEFAULT_COORDINATOR_MODE = "employee"
DEFAULT_COORDINATOR_MODE_ENV = "LOOPER_DEFAULT_COORDINATOR_MODE"
ENABLED_KEY = "live_workers.enabled"
REVIEW_ENABLED_KEY = "live_workers.review_enabled"
MAX_IDLE_TOTAL_KEY = "live_workers.max_idle_total"
DEFAULT_MAX_IDLE_TOTAL = 4
DEFAULT_IDLE_TTL_KEY = "live_workers.default_idle_ttl_seconds"
DEFAULT_IDLE_TTL_SECONDS = 900
DEFAULT_CONVERGENCE_TIMEOUT_SEC = 30.0
MAX_FAST_FIX_ROUNDS = 2
COLD_WAKE_WINDOW_SECONDS = 300.0
COLD_WAKE_MAX_PER_WINDOW = 3
EVENT_RING_SIZE = 200
MAX_SYSTEM_PROMPT_READ_BYTES = 256 * 1024
_SYSTEM_PROMPT_TRUNCATION_MARKER = "\n\n[... truncated at 256 KB ...]"
DELTA_COALESCE_SECONDS = 0.030
DELTA_COALESCE_MAX_CHARS = 256
_COALESCED_DELTA_KINDS = frozenset({"assistant", "thinking"})

_SEAT_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,79}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_CANONICAL_EVENT_KINDS = frozenset({
    "turn_start",
    "assistant",
    "tool",
    "steer",
    "interrupt",
    "room",
    "done",
    "error",
})


def _setting_truthy(raw: Any) -> bool:
    if raw is True:
        return True
    if not isinstance(raw, str):
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _runtime_default_coordinator_mode() -> str:
    env_val = str(os.environ.get(DEFAULT_COORDINATOR_MODE_ENV) or "").strip().lower()
    if env_val in ("planner", "employee"):
        return env_val
    return DEFAULT_COORDINATOR_MODE


async def default_coordinator_mode(*, pool: Any = None) -> str:
    fallback = _runtime_default_coordinator_mode()
    try:
        stored = await db_system_settings.get_settings((COORDINATOR_MODE_KEY,), pool=pool)
    except Exception:
        return fallback
    raw = str(stored.get(COORDINATOR_MODE_KEY) or "").strip().lower()
    return raw if raw in ("planner", "employee") else fallback


async def enabled(*, pool: Any = None) -> bool:
    """True when ``execution.default_coordinator_mode == 'employee'`` or ``live_workers.enabled`` is truthy."""
    fallback = _runtime_default_coordinator_mode()
    try:
        stored = await db_system_settings.get_settings((COORDINATOR_MODE_KEY, ENABLED_KEY), pool=pool)
    except Exception:
        logger.debug("could not read live worker settings; staying off", exc_info=True)
        return fallback == "employee"
    raw_mode = str(stored.get(COORDINATOR_MODE_KEY) or "").strip().lower()
    effective_mode = raw_mode if raw_mode in ("planner", "employee") else fallback
    if effective_mode == "employee":
        return True
    return _setting_truthy(stored.get(ENABLED_KEY))


async def global_review_enabled(*, pool: Any = None) -> bool:
    """Global default for async live reviewer (default ``False``)."""
    try:
        stored = await db_system_settings.get_settings((REVIEW_ENABLED_KEY,), pool=pool)
    except Exception:
        return False
    return _setting_truthy(stored.get(REVIEW_ENABLED_KEY))


def resolve_effective_review_enabled(task_override: bool | None, global_default: bool) -> bool:
    return bool(task_override) if task_override is not None else bool(global_default)


async def max_idle_total(*, pool: Any = None) -> int:
    try:
        stored = await db_system_settings.get_settings((MAX_IDLE_TOTAL_KEY,), pool=pool)
        val = int(stored.get(MAX_IDLE_TOTAL_KEY, DEFAULT_MAX_IDLE_TOTAL))
        return max(1, val)
    except Exception:
        return DEFAULT_MAX_IDLE_TOTAL


async def default_idle_ttl_seconds(*, pool: Any = None) -> int:
    try:
        stored = await db_system_settings.get_settings((DEFAULT_IDLE_TTL_KEY,), pool=pool)
        val = int(stored.get(DEFAULT_IDLE_TTL_KEY, DEFAULT_IDLE_TTL_SECONDS))
        return max(1, val)
    except Exception:
        return DEFAULT_IDLE_TTL_SECONDS


def _stamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


MAX_CURRENT_ACTIVITY_CHARS = 80
_ACTIVITY_KINDS = frozenset({"tool", "thinking", "assistant", "room", "idle"})


def _condense_activity_text(text: Any, *, max_chars: int = MAX_CURRENT_ACTIVITY_CHARS) -> str | None:
    """Collapse whitespace and trim to a clean 1-line summary (<= ``max_chars``)."""
    raw = str(text or "").strip()
    if not raw:
        return None
    first_nonempty = ""
    for line in raw.splitlines():
        cleaned = " ".join(line.split())
        if cleaned:
            first_nonempty = cleaned
            break
    if not first_nonempty:
        return None
    if len(first_nonempty) <= max_chars:
        return first_nonempty
    return first_nonempty[: max(1, max_chars - 1)].rstrip() + "…"


_TOOL_SUMMARY_MAX_CHARS = 240
_SENSITIVE_ARG_KEYS = frozenset({
    "token", "secret", "password", "passwd", "api_key", "apikey",
    "authorization", "auth", "cookie", "cookies", "credential",
    "credentials", "private_key", "access_token", "refresh_token",
})


def _redact_tool_arg_value(key: str, value: Any) -> Any:
    low = key.lower()
    if low in _SENSITIVE_ARG_KEYS or any(tok in low for tok in ("secret", "token", "password", "private_key", "api_key")):
        return "[redacted]"
    if isinstance(value, Mapping):
        return {str(k): _redact_tool_arg_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_tool_arg_value(key, item) for item in value[:8]]
    return value


def _summarize_tool_args(tool_name: str, raw_input: Any = None, label: str = "") -> str:
    """Return a single-line redacted summary of tool arguments capped at 240 chars."""
    if isinstance(raw_input, Mapping) and raw_input:
        redacted: dict[str, Any] = {}
        for k, v in raw_input.items():
            ks = str(k)
            if tool_name == "desktop_type" and ks == "text":
                redacted[ks] = "[redacted]"
            elif tool_name == "browser_fill" and ks == "fields" and isinstance(v, list):
                redacted[ks] = [
                    {**item, "value": "[redacted]"} if isinstance(item, Mapping) and "value" in item else item
                    for item in v[:6]
                ]
            else:
                redacted[ks] = _redact_tool_arg_value(ks, v)
        parts: list[str] = []
        for k, v in list(redacted.items())[:6]:
            vs = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, separators=(",", ":"))
            vs = " ".join(str(vs).split())
            if len(vs) > 80:
                vs = vs[:77] + "..."
            parts.append(f"{k}={vs}")
        summary = ", ".join(parts)
    else:
        summary = " ".join((label or "").split())
    if len(summary) > _TOOL_SUMMARY_MAX_CHARS:
        return summary[: _TOOL_SUMMARY_MAX_CHARS - 3] + "..."
    return summary


def _summarize_tool_result_preview(text: str) -> str:
    collapsed = " ".join((text or "").split())
    if len(collapsed) > _TOOL_SUMMARY_MAX_CHARS:
        return collapsed[: _TOOL_SUMMARY_MAX_CHARS - 3] + "..."
    return collapsed


def _extract_activity_update(
    kind: str,
    text: str,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None, str | None]:
    """Return ``(should_update, activity_summary, activity_kind)`` for a worker event or delta."""
    norm = str(kind or "").strip().lower()
    meta = metadata or {}
    if norm in ("done", "error", "idle", "standby"):
        return True, None, "idle"
    if norm in ("tool", "tool_start", "tool_end"):
        if norm == "tool_end" and meta.get("raw_type") == "tool_result":
            # Avoid overwriting a concise tool invocation label with raw stdout result blobs.
            tool_name = _condense_activity_text(meta.get("name"))
            if tool_name:
                return True, tool_name, "tool"
            return False, None, None
        label = (
            _condense_activity_text(meta.get("label"))
            or _condense_activity_text(text)
            or _condense_activity_text(meta.get("name"))
        )
        if not label:
            return False, None, None
        return True, label, "tool"
    if norm == "thinking":
        summary = _condense_activity_text(text) or "Thinking…"
        return True, summary, "thinking"
    if norm == "assistant":
        summary = _condense_activity_text(text)
        if not summary:
            return False, None, None
        return True, summary, "assistant"
    if norm == "room":
        summary = _condense_activity_text(text) or "Room sync"
        return True, summary, "room"
    return False, None, None


def serialize_worker(
    row: Mapping[str, Any],
    *,
    reused: bool | None = None,
    live_handle: Any = None,
) -> dict[str, Any]:
    """Serialize a ``live_worker_dispatches`` row to the wire shape (supports nullable ``task_id``)."""
    cached = int(row.get("cached_input_tokens") or 0)
    total = int(row.get("total_input_tokens") or 0)
    ratio = round(cached / total, 4) if total > 0 else 0.0
    raw_task_id = row.get("task_id")
    state_str = str(row["state"])
    current_activity: str | None = None
    current_activity_kind: str | None = None
    current_activity_started_at: str | None = None
    if state_str not in ("released", "failed"):
        if live_handle is not None:
            raw_act = getattr(live_handle, "current_activity", None)
            raw_kind = getattr(live_handle, "current_activity_kind", None)
            raw_started = getattr(live_handle, "current_activity_started_at", None)
            current_activity = _condense_activity_text(raw_act) if raw_act else None
            current_activity_kind = raw_kind if raw_kind in _ACTIVITY_KINDS else None
            current_activity_started_at = _stamp(raw_started)
        else:
            raw_act = row.get("current_activity")
            raw_kind = row.get("current_activity_kind")
            current_activity = _condense_activity_text(raw_act) if raw_act else None
            current_activity_kind = raw_kind if raw_kind in _ACTIVITY_KINDS else None
            current_activity_started_at = _stamp(row.get("current_activity_started_at"))
        if state_str == "idle" and current_activity is None and current_activity_kind is None:
            current_activity_kind = "idle"
    out: dict[str, Any] = {
        "dispatch_id": str(row["id"]),
        "task_id": str(raw_task_id) if raw_task_id is not None else None,
        "manager_id": str(row["manager_id"]),
        "seat_key": str(row["seat_key"]),
        "role_kind": str(row["role_kind"]),
        "role_key": str(row.get("role_key") or "worker"),
        "role_charter": str(row.get("role_charter") or ""),
        "title": str(row.get("title") or ""),
        "spec": str(row.get("spec") or ""),
        "state": state_str,
        "transport_mode": str(row.get("transport_mode") or "duplex_chat"),
        "worktree_mode": str(row.get("worktree_mode") or "shared"),
        "work_dir": str(row["work_dir"]),
        "owned_paths": list(row.get("owned_paths") or ()),
        "turn_count": int(row.get("turn_count") or 0),
        "cached_input_tokens": cached,
        "total_input_tokens": total,
        "cache_hit_ratio": ratio,
        "review_mode": str(row.get("review_mode") or "async"),
        "review_verdict": row.get("review_verdict"),
        "last_reviewed_sha": row.get("last_reviewed_sha"),
        "fast_fix_rounds": int(row.get("fast_fix_rounds") or 0),
        "last_outcome": row.get("last_outcome"),
        "last_summary": row.get("last_summary"),
        "files_modified": list(row.get("files_modified") or ()),
        "keep_open": bool(row.get("keep_open", False)),
        "idle_expires_at": _stamp(row.get("idle_expires_at")),
        "created_at": _stamp(row.get("created_at")),
        "updated_at": _stamp(row.get("updated_at")),
        "ended_at": _stamp(row.get("ended_at")),
        "dispatch_kind": str(row.get("dispatch_kind") or "task"),
        "specialist_id": str(row["specialist_id"]) if row.get("specialist_id") else None,
        "project_id": str(row["project_id"]) if row.get("project_id") else None,
        "parent_dispatch_id": str(row["parent_dispatch_id"]) if row.get("parent_dispatch_id") else None,
        "tree_depth": int(row.get("tree_depth") or 1),
        "chat_session_id": str(row["chat_session_id"]) if row.get("chat_session_id") else None,
        "memory_version_used": int(row["memory_version_used"]) if row.get("memory_version_used") is not None else None,
        "active_ms": int(row.get("active_ms") or 0),
        "cold_start_ms": int(row.get("cold_start_ms") or 0),
        "output_tokens": int(row.get("output_tokens") or 0),
        "cache_creation_tokens": int(row.get("cache_creation_tokens") or 0),
        "cost_usd": round(float(row.get("cost_usd") or 0.0), 6),
        "total_fast_fix_rounds": int(row.get("total_fast_fix_rounds") or 0),
        "review_rejections": int(row.get("review_rejections") or 0),
        "first_pass_approved": row.get("first_pass_approved"),
        "current_activity": current_activity,
        "current_activity_kind": current_activity_kind,
        "current_activity_started_at": current_activity_started_at,
    }
    if reused is not None:
        out["reused"] = bool(reused)
    return out


def validate_seat_key(seat_key: str) -> str:
    cleaned = seat_key.strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or _SEAT_KEY_RE.fullmatch(cleaned) is None
    ):
        raise OpError(
            ErrorCode.INVALID,
            f"invalid seat_key {seat_key!r}: must match [A-Za-z0-9][A-Za-z0-9._@-]{{0,79}} without '..' or path separators",
        )
    return cleaned


def _safe_slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-")
    if not slug or slug in (".", ".."):
        slug = "seat"
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    return f"{slug[:40]}-{digest}"


def _normalize_owned_path(raw: str) -> str:
    """Normalize a workspace-relative owned path; reject traversal, empty, or repo-root wildcards."""
    text = str(raw).strip().replace("\\", "/")
    if not text:
        raise OpError(ErrorCode.INVALID, "owned_paths entries must be non-empty")
    raw_parts = [p for p in text.split("/") if p not in ("", ".")]
    if any(p == ".." for p in raw_parts):
        raise OpError(ErrorCode.INVALID, f"owned_paths entry {raw!r} must not contain '..' traversal")
    # Collapse wildcard glob segments (e.g. 'src/*', 'src/**', 'src/foo*.py') to their parent directory prefix.
    collapsed: list[str] = []
    for part in raw_parts:
        if any(ch in part for ch in ("*", "?", "[")):
            break
        collapsed.append(part)
    if not collapsed:
        raise OpError(
            ErrorCode.INVALID,
            f"owned_paths entry {raw!r} must name a specific relative path (not root or bare wildcard)",
        )
    normalized = posixpath.normpath("/".join(collapsed)).lstrip("/")
    if not normalized or normalized in (".", "..") or normalized.startswith("../"):
        raise OpError(ErrorCode.INVALID, f"invalid owned_paths entry {raw!r}")
    return normalized


def _paths_overlap(a_norm: str, b_norm: str) -> bool:
    if a_norm == b_norm:
        return True
    return a_norm.startswith(b_norm + "/") or b_norm.startswith(a_norm + "/")


def _check_shared_owned_paths(seats: Sequence[tuple[str, Sequence[str]]]) -> None:
    """Enforce non-empty, disjoint normalized ``owned_paths`` when >= 2 concurrent ``shared`` work seats exist."""
    if len(seats) < 2:
        return
    normalized_seats: list[tuple[str, list[str]]] = []
    for seat_key, paths in seats:
        normalized = [_normalize_owned_path(p) for p in paths if str(p).strip()]
        if not normalized:
            raise OpError(
                ErrorCode.CONFLICT,
                f"concurrent shared work seat {seat_key!r} must declare non-empty owned_paths (or use worktree_mode='worktree')",
            )
        normalized_seats.append((seat_key, normalized))
    for idx, (seat_a, paths_a) in enumerate(normalized_seats):
        for seat_b, paths_b in normalized_seats[idx + 1:]:
            for pa in paths_a:
                for pb in paths_b:
                    if _paths_overlap(pa, pb):
                        raise OpError(
                            ErrorCode.CONFLICT,
                            f"shared work seats {seat_a!r} ({pa}) and {seat_b!r} ({pb}) have overlapping owned_paths; "
                            "assign disjoint owned_paths or use worktree_mode='worktree'",
                        )


def compute_prompt_signature(
    *,
    role_kind: str,
    role_key: str,
    role_charter: str = "",
    owned_paths: Sequence[str] = (),
    worktree_mode: str = "shared",
    mcp_tool_names: Sequence[str] = (),
    specialist_id: str | None = None,
    memory_version_used: int | None = None,
    knowledge_sha256: str | None = None,
) -> str:
    """Hash ONLY the invariant seat skeleton + frozen memory/knowledge snapshot so KV-Cache stays intact."""
    del role_charter, owned_paths
    payload: dict[str, Any] = {
        "v": 3,
        "role_kind": role_kind,
        "role_key": role_key,
        "worktree_mode": worktree_mode,
        "mcp_tools": sorted(mcp_tool_names),
        "specialist_id": specialist_id,
        "memory_version_used": memory_version_used,
        "knowledge_sha256": knowledge_sha256,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _assignment_update_prefix(
    *,
    prev_charter: str,
    new_charter: str,
    prev_paths: Sequence[str],
    new_paths: Sequence[str],
) -> str:
    """Build a concise ``<assignment_update>`` User-Prompt prefix when charter or owned_paths evolved."""
    old_c = (prev_charter or "").strip()
    cur_c = (new_charter or "").strip()
    charter_changed = bool(cur_c and cur_c != old_c)

    old_p = sorted(_normalize_owned_path(p) for p in (prev_paths or ()) if str(p).strip())
    cur_p = sorted(_normalize_owned_path(p) for p in (new_paths or ()) if str(p).strip())
    paths_changed = cur_p != old_p and bool(cur_p or old_p)

    if not charter_changed and not paths_changed:
        return ""

    lines = ["<assignment_update>"]
    if charter_changed:
        lines.append(f"Updated role charter: {cur_c}")
    if paths_changed:
        if cur_p:
            lines.append("Updated owned_paths (edit only within these paths): " + ", ".join(cur_p))
        else:
            lines.append("Updated owned_paths: (none)")
    lines.append("</assignment_update>")
    return "\n".join(lines)


def _render_team_roster(
    task_id: str,
    seats: Sequence[Mapping[str, Any]],
    *,
    current_seat: str,
) -> str:
    """Build a concise First-User-Prompt team roster for the single Task Room (never written into frozen prompt.md)."""
    lines = [
        f'<team_roster task_id="{task_id}" room="single_task_room" you="@{current_seat}">',
        "- @lead (coordinator): owns task goal, red-zone decisions, and final delivery.",
    ]
    for item in seats:
        seat = str(item.get("seat_key") or "")
        if not seat:
            continue
        rkind = str(item.get("role_kind") or "work")
        paths = [str(p) for p in (item.get("owned_paths") or ()) if str(p).strip()]
        path_note = f" owned_paths=[{', '.join(paths)}]" if paths else ""
        brief = " ".join(str(item.get("title") or item.get("role_charter") or "").split())[:100]
        me = " (you)" if seat == current_seat else ""
        lines.append(f"- @{seat}{me} ({rkind}){path_note}" + (f": {brief}" if brief else ""))
    lines.append(
        "Use `looper_room_post` with natural `@seat` mentions in body to align directly with peers; "
        "pass `resolved=true` once an open concern is settled."
    )
    lines.append("</team_roster>")
    return "\n".join(lines)


def format_room_message_payload(message: Mapping[str, Any]) -> str:
    """Format a room message as an inline Wake-on-Mention payload for a live worker seat."""
    msg_id = message.get("id")
    thread_id = message.get("thread_id") or msg_id
    round_no = int(message.get("round_no") or 1)
    sender = str(message.get("sender_seat") or "unknown")
    kind = str(message.get("kind") or "info")
    header = f"[ROOM #{msg_id} thread={thread_id} round={round_no} from=@{sender} kind={kind}]"
    parts = [header, str(message.get("body") or "").strip()]
    refs = message.get("refs") or ()
    files = [str(ref["file"]) for ref in refs if isinstance(ref, Mapping) and ref.get("file")]
    commits = [str(ref["commit"]) for ref in refs if isinstance(ref, Mapping) and ref.get("commit")]
    if files:
        parts.append("Files: " + ", ".join(files))
    if commits:
        parts.append("Commits: " + ", ".join(commits))
    if kind in ("info", "announce") or message.get("resolved_by"):
        parts.append(
            "Informational room update: do NOT send a polite acknowledgement or 'received/confirmed' reply. "
            f"Only post via `looper_room_post` (e.g. `@{sender}`, `reply_to={msg_id}`) if you have a genuine "
            "blocker, correction, or actionable follow-up."
        )
    else:
        parts.append(
            f"Reply directly in the room via `looper_room_post` (e.g. `@{sender}`, `reply_to={msg_id}`, "
            "and `resolved=true` when the issue is settled)."
        )
    if round_no >= 4 and not message.get("resolved_by") and kind not in ("notice", "escalation"):
        parts.append(
            f"Convergence reminder (round {round_no}): if aligned, conclude with `resolved=true` without "
            "re-mentioning idle peers, and do NOT reply to pure sign-off messages."
        )
    return "\n".join(parts)


def _split_worker_prompt_sections(content: str) -> list[dict[str, str]]:
    """Split a rendered Live Worker ``prompt.md`` into ordered source sections."""
    if not content.strip():
        return []
    sections: list[dict[str, str]] = []
    current_key = "base_persona"
    current_label = "Base Persona & Role Charter"
    buf: list[str] = []

    def _flush() -> None:
        text = "\n".join(buf).strip()
        if not text:
            return
        if sections and sections[-1]["key"] == current_key:
            sections[-1]["text"] = sections[-1]["text"] + "\n\n" + text
        else:
            sections.append({"key": current_key, "label": current_label, "text": text})

    for line in content.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip().lower()
            next_key, next_label = current_key, current_label
            if "role charter" in heading:
                next_key, next_label = "base_persona", "Base Persona & Role Charter"
            elif "owned paths" in heading:
                next_key, next_label = "owned_paths", "Owned Paths"
            elif "knowledge" in heading:
                next_key, next_label = "project_knowledge", "Project Knowledge"
            elif "vault" in heading:
                next_key, next_label = "vault_context", "Vault Context"
            elif "workspace" in heading:
                next_key, next_label = "workspace_context", "Workspace Context"
            elif "memory" in heading or "lesson" in heading:
                next_key, next_label = "bot_memory", "Bot Memory & Lessons"
            elif "protocol" in heading or "direct workbench" in heading or "collaboration" in heading:
                next_key, next_label = "tool_and_collab_rules", "Tool & Collaboration Rules"
            if next_key != current_key:
                _flush()
                buf.clear()
                current_key, current_label = next_key, next_label
        buf.append(line)
    _flush()
    return sections


def _render_system_prompt(
    *,
    seat_key: str,
    role_kind: str,
    role_key: str,
    role_charter: str,
    owned_paths: Sequence[str],
    worktree_mode: str,
    memory_markdown: str = "",
    knowledge_section: str = "",
    vault_section: str = "",
    direct_chat: bool = False,
) -> str:
    lines = [
        f"You are live seat `{seat_key}` (role={role_key}, kind={role_kind}, workspace={worktree_mode}).",
    ]
    if role_charter.strip():
        lines.extend(["", "## Role Charter", role_charter.strip()])
    if owned_paths:
        lines.extend(["", "## Owned Paths (edit only within these paths)", *[f"- {p}" for p in owned_paths]])
    if memory_markdown.strip():
        lines.extend(["", memory_markdown.strip()])
    if knowledge_section.strip():
        lines.extend(["", knowledge_section.strip()])
    if vault_section.strip():
        lines.extend(["", vault_section.strip()])
    if direct_chat:
        lines.extend([
            "",
            "## Direct Workbench Session",
            "- You are conversing directly with the operator in a resident workbench session.",
            "- Answer concisely, execute requested repository inspection or edits cleanly within your workspace, "
            "and summarize verified results clearly.",
        ])
    elif role_kind == "review":
        lines.extend([
            "",
            "## Peer Critic Protocol (Single Task Room)",
            "- You are a read-only **Peer Critic** inside the single Task Room — NOT an exit gatekeeper.",
            "- Continuously inspect diffs, tests, error handling, and cross-seat interface contracts.",
            "- Challenge or question any worker directly in the room via `looper_room_post(kind='question', body='@seat ...')` "
            "(all review exchanges automatically copy `@lead`).",
            "- Once a worker's fix or verified evidence resolves your concern, confirm it in the room with `resolved=true`.",
            "- When you have no remaining concerns, call `looper_worker_done(outcome='succeeded', verdict='approved', "
            "reviewed_sha=..., summary=...)` so the team reaches consensus.",
        ])
    else:
        lines.extend([
            "",
            "## Autonomous Peer Collaboration Protocol (Single Task Room)",
            "- Execute your assignment cleanly within `owned_paths`, run targeted verification, and report completion via "
            "`looper_worker_done(outcome, summary, files_modified)`.",
            "- **Green Zone (Peer Autonomy — do NOT interrupt `@lead`)**: directly `@mention` teammates in `looper_room_post` "
            "to align API fields, types, error codes, test fixtures/mocks, or boundary bug fixes, and land the matching edit "
            "inside your `owned_paths`. Respond promptly to Peer Critic (`@reviewer`) questions with concrete fixes/evidence "
            "and pass `resolved=true` when converged. After alignment, close with `resolved=true` without re-mentioning idle "
            "peers, and do NOT send thank-you, 'received', or 'confirmed/closed' replies to closing messages.",
            "- **Red Zone (Escalate to `@lead`)**: product/scope changes, destructive schema/auth/security changes, "
            "cross-`owned_paths` ownership disputes, or any thread paused by the 3-round ping-pong circuit breaker.",
        ])
    return "\n".join(lines) + "\n"


def _canonical_event_kind(raw_kind: str) -> str:
    if raw_kind in _CANONICAL_EVENT_KINDS:
        return raw_kind
    lower = raw_kind.lower()
    if lower in ("started", "resumed", "standby", "turn_started", "message_dispatched", "queued"):
        return "turn_start"
    if lower in ("tool_use", "tool_result"):
        return "tool"
    if lower in ("interrupt_send", "interrupted", "soft_preempt"):
        return "interrupt"
    if lower in ("turn_finished", "worker_done", "result"):
        return "done"
    if lower in ("failed",):
        return "error"
    return "assistant"


@dataclass(frozen=True)
class WorkerSessionSpec:
    """Parameters handed to ``session_factory`` (or the real runtime launcher)."""

    dispatch_id: str
    task_id: str | None
    seat_key: str
    role_kind: str
    role_key: str
    work_dir: str
    prompt_file: Path
    prompt_signature: str
    profile_id: str | None
    project_id: str | None
    resume_session_id: str | None
    mcp_token: str | None = None
    specialist_id: str | None = None
    memory_version_used: int | None = None
    knowledge: Any = None
    routing_text: str | None = None
    routing_phase: str | None = None
    routing_is_readonly: bool = False
    allow_smart_routing: bool = False


_READONLY_SEAT_EXACT = frozenset({"prep", "status", "status_lookup", "lookup", "read_code", "inspect"})
_READONLY_SEAT_PREFIXES = ("prep_", "prep-", "status_", "status-")


def _infer_live_worker_routing(spec: WorkerSessionSpec) -> tuple[str | None, str | None, bool]:
    """Derive bounded ``(routing_text, routing_phase, routing_is_readonly)`` when ``profile_id`` is unset or opted in."""
    if spec.profile_id is not None and not spec.allow_smart_routing:
        return None, None, False
    cleaned_text = (spec.routing_text or "").strip()[:1000]
    routing_text = cleaned_text if cleaned_text else f"{spec.role_key}\n{spec.seat_key}"
    is_review = spec.role_kind == "review"
    if is_review:
        return routing_text, spec.routing_phase or "final_review", True
    tokens = {spec.role_key.strip().lower(), spec.seat_key.strip().lower()}
    is_readonly_seat = any(
        tok in _READONLY_SEAT_EXACT or tok.startswith(_READONLY_SEAT_PREFIXES)
        for tok in tokens
        if tok
    )
    routing_phase = spec.routing_phase or ("read_code" if is_readonly_seat else None)
    routing_is_readonly = bool(spec.routing_is_readonly or is_readonly_seat)
    return routing_text, routing_phase, routing_is_readonly


_LIVE_LOGIN_RE = re.compile(
    r"accountpoolerror|credential file is missing|missing access_token|auth\.json is missing|"
    r"\b401\b|unauthorized|missing bearer|authentication required|authentication_error|"
    r"invalid[_\s]api[_\s]key|not logged in|token expired|re-?authenticate|signed[_\s]out",
    re.IGNORECASE,
)
_LIVE_RATE_LIMIT_RE = re.compile(
    r"\b429\b|rate[_\s-]?limit|ratelimitexceeded|too many requests|quota exceeded|usage[_\s-]?limit",
    re.IGNORECASE,
)


def _classify_live_auth_failure(error: str | None, summary: str | None = None) -> Any | None:
    """Classify a live worker failure text into ``Failure(LOGIN | RATE_LIMIT)`` for account/profile failover."""
    from .failures import Failure, FailureCause, Signal

    combined = "\n".join(part for part in (error or "", summary or "") if part).strip()
    if not combined:
        return None
    if _LIVE_LOGIN_RE.search(combined):
        return Failure(FailureCause.LOGIN, Signal.TEXT)
    if _LIVE_RATE_LIMIT_RE.search(combined):
        return Failure(FailureCause.RATE_LIMIT, Signal.TEXT)
    return None


@dataclass
class _QueuedTurn:
    prompt: str
    message_id: str | None = None
    sinks: list[Any] = field(default_factory=list)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return self.prompt == other
        if isinstance(other, _QueuedTurn):
            return (
                self.prompt == other.prompt
                and self.message_id == other.message_id
                and self.sinks == other.sinks
            )
        return NotImplemented


def _coerce_queued_turn(item: _QueuedTurn | str) -> _QueuedTurn:
    if isinstance(item, _QueuedTurn):
        return item
    return _QueuedTurn(prompt=str(item))


@dataclass
class _LiveHandle:
    dispatch_id: str
    task_id: str | None
    manager_id: str
    seat_key: str
    role_kind: str
    role_key: str
    session: LiveChatSession
    prompt_signature: str
    run_id: str
    work_dir: str
    dispatch_kind: str = "task"
    specialist_id: str | None = None
    project_id: str | None = None
    chat_session_id: str | None = None
    memory_version_used: int | None = None
    knowledge_sha256: str | None = None
    base_repo_dir: str | None = None
    worktree_mode: str = "shared"
    role_charter: str = ""
    owned_paths: list[str] = field(default_factory=list)
    keep_open: bool = False
    state: str = "starting"
    generation: int = 0
    task_run_no: int | None = None
    turn_seq: int = 0
    last_idle_at: float = field(default_factory=time.monotonic)
    idle_expires_at: datetime | None = None
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=EVENT_RING_SIZE))
    event_seq: int = 0
    active_turn: _QueuedTurn | None = None
    pending_prompts: deque[_QueuedTurn] = field(default_factory=deque)
    starting_task: asyncio.Task[Any] | None = None
    turn_task: asyncio.Task[None] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    chat_sinks: list[Any] = field(default_factory=list)
    persist_event_cb: Callable[[str, int, str, str, str, dict[str, Any]], None] | None = None
    session_spec: WorkerSessionSpec | None = None
    launch_settings: Any = None
    launch: Any = None
    fenced: bool = False
    cancel_reason: str | None = None
    current_activity: str | None = None
    current_activity_kind: str | None = None
    current_activity_started_at: str | None = None
    context_receipts: dict[str, Any] = field(default_factory=dict)
    pending_receipt_patch: dict[str, Any] = field(default_factory=dict)
    compaction_gen: int = 0
    last_bot_memory_markdown: str = ""
    pending_bot_memory_markdown: str = ""

    def __post_init__(self) -> None:
        alive_state = getattr(self.session, "_looper_broker_alive_state", None)
        if isinstance(alive_state, dict):
            alive_state["registered"] = True

    def record_activity(
        self,
        kind: str,
        text: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        ts: str | None = None,
    ) -> None:
        """Update in-memory micro-status fields from a live event or delta."""
        should_update, activity, activity_kind = _extract_activity_update(kind, text, metadata)
        if not should_update:
            return
        if activity_kind == "idle":
            self.current_activity = None
            self.current_activity_kind = "idle"
            self.current_activity_started_at = None
            return
        changed = (
            self.current_activity_kind != activity_kind
            or (activity_kind in ("tool", "room") and self.current_activity != activity)
            or self.current_activity_started_at is None
        )
        self.current_activity = activity
        self.current_activity_kind = activity_kind
        if changed:
            self.current_activity_started_at = ts or datetime.now(timezone.utc).isoformat()

    def append_event(
        self,
        kind: str,
        text: str,
        metadata: Mapping[str, Any] | None = None,
        *,
        actor: str = "worker",
        persist: bool = True,
    ) -> dict[str, Any]:
        self.event_seq += 1
        canonical = _canonical_event_kind(kind)
        meta = dict(metadata or {})
        if canonical != kind:
            meta.setdefault("stage", kind)
        now_iso = datetime.now(timezone.utc).isoformat()
        entry = {
            "seq": self.event_seq,
            "kind": canonical,
            "text": text,
            "created_at": now_iso,
            "metadata": meta,
        }
        self.events.append(entry)
        self.record_activity(kind, text, meta, ts=now_iso)
        if persist and self.persist_event_cb is not None and canonical in _CANONICAL_EVENT_KINDS:
            self.persist_event_cb(self.dispatch_id, self.event_seq, canonical, text, actor, meta)
        return entry


def _git_head_sha(work_dir: str) -> str | None:
    try:
        proc = git_safe.run(
            work_dir,
            "rev-parse",
            "HEAD",
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            return sha or None
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _git_incremental_diff(work_dir: str, since_sha: str | None) -> tuple[str, str | None]:
    head_sha = _git_head_sha(work_dir)
    clean_since = since_sha.strip() if isinstance(since_sha, str) else ""
    valid_since = clean_since if (clean_since and _GIT_SHA_RE.fullmatch(clean_since) is not None) else None
    diff_args = (
        ("diff", "--end-of-options", f"{valid_since}..HEAD")
        if (valid_since and head_sha and valid_since != head_sha)
        else ("diff",)
    )
    try:
        proc = git_safe.run(
            work_dir,
            *diff_args,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        diff_text = proc.stdout if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        diff_text = ""
    if not diff_text.strip() and head_sha:
        try:
            proc = git_safe.run(
                work_dir,
                "status",
                "--porcelain",
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                diff_text = f"(working tree changes)\n{proc.stdout.strip()}"
        except (OSError, subprocess.SubprocessError):
            pass
    return diff_text[:12000], head_sha


def _git_add_worktree(base_work_dir: str, wt_dir: Path, branch: str) -> None:
    try:
        check = git_safe.run(
            base_work_dir,
            "rev-parse",
            "--is-inside-work-tree",
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except git_safe.RepositoryRefused as exc:
        raise OpError(
            ErrorCode.INVALID,
            f"worktree_mode='worktree' refused repository ({exc.reason})",
        ) from None
    except (OSError, subprocess.SubprocessError):
        raise OpError(
            ErrorCode.INVALID,
            f"worktree_mode='worktree' requires a git repository work_dir (got {base_work_dir!r})",
        ) from None
    if check.returncode != 0 or check.stdout.strip() != "true":
        raise OpError(
            ErrorCode.INVALID,
            f"worktree_mode='worktree' requires a git repository work_dir (got {base_work_dir!r})",
        )
    if (wt_dir / ".git").exists():
        return
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        added = git_safe.run(
            base_work_dir,
            "worktree",
            "add",
            "-q",
            "-B",
            branch,
            str(wt_dir),
            "HEAD",
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except git_safe.RepositoryRefused as exc:
        raise OpError(
            ErrorCode.INVALID,
            f"could not create isolated git worktree: repository_refused:{exc.reason}",
        ) from None
    except (OSError, subprocess.SubprocessError):
        raise OpError(
            ErrorCode.INVALID,
            "could not create isolated git worktree: git_failed:worktree",
        ) from None
    if added.returncode != 0:
        failure = git_safe.GitFailure.of(("worktree", "add"), added.returncode)
        raise OpError(ErrorCode.INVALID, f"could not create isolated git worktree: {failure}")


def _git_remove_worktree(base_work_dir: str, wt_dir: Path) -> None:
    if not wt_dir.exists():
        return
    try:
        git_safe.run(
            base_work_dir,
            "worktree",
            "remove",
            "--force",
            str(wt_dir),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    if wt_dir.exists():
        shutil.rmtree(wt_dir, ignore_errors=True)
        try:
            git_safe.run(
                base_work_dir,
                "worktree",
                "remove",
                "--force",
                str(wt_dir),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def _is_existing_dir(path: str | Path) -> bool:
    return Path(path).resolve().is_dir()


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _read_prompt_file_bounded(path: Path) -> str | None:
    """Read a persisted startup ``prompt.md`` file safely with a 256 KiB cap."""
    try:
        if not path.is_file():
            return None
        with path.open("rb") as fh:
            raw = fh.read(MAX_SYSTEM_PROMPT_READ_BYTES + 1)
    except OSError:
        return None
    if not raw:
        return None
    truncated = len(raw) > MAX_SYSTEM_PROMPT_READ_BYTES
    chunk = raw[:MAX_SYSTEM_PROMPT_READ_BYTES] if truncated else raw
    text = chunk.decode("utf-8", errors="replace")
    if not text:
        return None
    return f"{text}{_SYSTEM_PROMPT_TRUNCATION_MARKER}" if truncated else text


def _remove_worktree_under(live_root: Path, base_repo: str, wt_path: str | Path) -> None:
    wt = Path(str(wt_path)).resolve()
    if wt.is_relative_to(live_root.resolve()):
        _git_remove_worktree(base_repo, wt)


def capture_worktree_git_snapshot(
    work_dir: str,
    base_repo: str | None = None,
    *,
    max_bytes: int = 256 * 1024,
) -> dict[str, Any] | None:
    """Capture bounded git status, branch/HEAD, and diff from a worktree before cleanup.

    Returns ``None`` when ``work_dir`` is missing, not a git checkout, or completely clean
    with no uncommitted changes or unmerged commits.
    """
    wt_path = Path(work_dir)
    if not wt_path.is_dir() or not (wt_path / ".git").exists():
        return None
    try:
        br = git_safe.run(
            work_dir, "rev-parse", "--abbrev-ref", "HEAD",
            capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
        )
        branch = br.stdout.strip() if br.returncode == 0 else ""
        hd = git_safe.run(
            work_dir, "rev-parse", "--short", "HEAD",
            capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
        )
        head = hd.stdout.strip() if hd.returncode == 0 else ""
        st = git_safe.run(
            work_dir, "status", "--porcelain",
            capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
        )
        status_lines = [line for line in (st.stdout or "").splitlines() if line.strip()] if st.returncode == 0 else []
        files_changed = [line[3:].strip() for line in status_lines[:80] if len(line) > 3]
        diff_res = git_safe.run(
            work_dir, "diff", "--no-ext-diff", "HEAD",
            capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
        )
        diff_body = diff_res.stdout if diff_res.returncode == 0 else ""
        log_lines: list[str] = []
        if base_repo and Path(base_repo).is_dir():
            base_hd = git_safe.run(
                base_repo, "rev-parse", "HEAD",
                capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
            )
            if base_hd.returncode == 0 and base_hd.stdout.strip():
                base_sha = base_hd.stdout.strip()
                lg = git_safe.run(
                    work_dir, "log", f"{base_sha}..HEAD", "--oneline", "-n", "10",
                    capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
                )
                if lg.returncode == 0:
                    log_lines = [line.strip() for line in lg.stdout.splitlines() if line.strip()]
                if not diff_body.strip() and log_lines:
                    bdiff = git_safe.run(
                        work_dir, "diff", "--no-ext-diff", f"{base_sha}...HEAD",
                        capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
                    )
                    if bdiff.returncode == 0:
                        diff_body = bdiff.stdout or ""
    except Exception:
        logger.debug("could not capture worktree git snapshot for %s", work_dir, exc_info=True)
        return None

    if not status_lines and not log_lines and not diff_body.strip():
        return None

    sections: list[str] = [f"branch={branch or 'unknown'} head={head or 'unknown'}"]
    if status_lines:
        sections.append("status:\n" + "\n".join(status_lines[:80]))
    if log_lines:
        sections.append("commits:\n" + "\n".join(log_lines[:10]))
    if diff_body.strip():
        sections.append("diff:\n" + diff_body.strip())
    combined = "\n\n".join(sections)
    encoded = combined.encode("utf-8", errors="replace")
    if len(encoded) > max_bytes:
        combined = encoded[:max_bytes].decode("utf-8", errors="ignore") + "\n[Looper: git diff truncated]"
    return {
        "branch": branch,
        "head": head,
        "status": "\n".join(status_lines[:80]),
        "commits": log_lines[:10],
        "files_changed": files_changed,
        "diff_text": combined,
    }


def inspect_worktree_dirty(work_dir: str, base_repo: str | None = None) -> dict[str, Any]:
    """Inspect a git worktree for uncommitted files or unmerged commits (Decision 2-A).

    Fails closed (``dirty=True``) whenever ``work_dir`` exists on disk and git status/log
    returns a non-zero exit code or raises an error, so uncommitted work is never silently deleted.
    """
    dirty_files: list[str] = []
    unmerged_commits: list[str] = []
    branch = ""
    error: str | None = None
    if not Path(work_dir).is_dir():
        return {"dirty": False, "branch": "", "dirty_files": [], "unmerged_commits": [], "error": None}
    try:
        br = git_safe.run(
            work_dir, "rev-parse", "--abbrev-ref", "HEAD",
            capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
        )
        if br.returncode == 0:
            branch = br.stdout.strip()
        st = git_safe.run(
            work_dir, "status", "--porcelain",
            capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
        )
        if st.returncode != 0:
            stderr = (st.stderr or "").strip()[:200]
            error = f"git status failed (exit {st.returncode}): {stderr}" if stderr else f"git status failed (exit {st.returncode})"
            dirty_files.append(f"[git_error] {error}")
        elif st.stdout.strip():
            dirty_files = [line.strip() for line in st.stdout.splitlines() if line.strip()]
        if base_repo and Path(base_repo).is_dir():
            base_head = _git_head_sha(base_repo)
            if base_head:
                log = git_safe.run(
                    work_dir, "log", "--oneline", f"{base_head}..HEAD",
                    capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
                )
                if log.returncode != 0:
                    stderr = (log.stderr or "").strip()[:200]
                    log_err = f"git log failed (exit {log.returncode}): {stderr}" if stderr else f"git log failed (exit {log.returncode})"
                    error = error or log_err
                    unmerged_commits.append(f"[git_error] {log_err}")
                elif log.stdout.strip():
                    unmerged_commits = [line.strip() for line in log.stdout.splitlines() if line.strip()]
    except (git_safe.RepositoryRefused, OSError, subprocess.SubprocessError) as exc:
        error = f"{type(exc).__name__}: {exc}"
        dirty_files.append(f"[git_error] {error}")
    return {
        "dirty": bool(dirty_files or unmerged_commits or error),
        "branch": branch,
        "dirty_files": dirty_files,
        "unmerged_commits": unmerged_commits,
        "error": error,
    }


def _is_git_repo(work_dir: str) -> bool:
    if not Path(work_dir).is_dir():
        return False
    try:
        proc = git_safe.run(
            work_dir,
            "rev-parse",
            "--is-inside-work-tree",
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "true"
    except (git_safe.RepositoryRefused, OSError, subprocess.SubprocessError):
        return False


def _git_diff_stat(work_dir: str) -> str:
    if not Path(work_dir).is_dir():
        return ""
    try:
        proc = git_safe.run(
            work_dir,
            "diff",
            "--stat",
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()[:4000]
    except (git_safe.RepositoryRefused, OSError, subprocess.SubprocessError):
        pass
    return ""


def _realpath_str(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def _owned_paths_conflict(paths_a: Sequence[str], paths_b: Sequence[str]) -> bool:
    """True when two writable dispatches sharing a repo have overlapping (or unrestricted empty) ``owned_paths``."""
    norm_a = [_normalize_owned_path(p) for p in paths_a if str(p).strip()]
    norm_b = [_normalize_owned_path(p) for p in paths_b if str(p).strip()]
    if not norm_a or not norm_b:
        return True
    return any(_paths_overlap(pa, pb) for pa in norm_a for pb in norm_b)


class LiveWorkerPool:
    """Manages resident duplex live worker & async live reviewer sessions per task."""

    def __init__(
        self,
        *,
        runtime_root: Path | None = None,
        bus: Any = None,
        room: Any = None,
        room_ops: Any = None,
        broadcaster: Broadcaster | None = None,
        session_factory: Callable[[WorkerSessionSpec], LiveChatSession | Awaitable[LiveChatSession]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        convergence_timeout_sec: float = DEFAULT_CONVERGENCE_TIMEOUT_SEC,
        idle_ttl_seconds: int | None = None,
        max_idle_override: int | None = None,
        memory_distill: Any = None,
    ) -> None:
        self._runtime_root = runtime_root or Path.cwd()
        git_jail.add_workspace_root(self._runtime_root)
        self._bus = bus
        self._room = room
        self._room_ops = room_ops
        self._broadcaster = broadcaster
        self._session_factory = session_factory
        self._clock = clock
        self._convergence_timeout_sec = convergence_timeout_sec
        self._idle_ttl_override = idle_ttl_seconds
        self._max_idle_override = max_idle_override
        self._memory_distill = memory_distill
        self._drain: DrainState | None = None
        self._starting_tokens: set[str] = set()
        self._starting_tasks: dict[str, asyncio.Task[Any]] = {}
        self._starting_by_seat: dict[tuple[str, str], str] = {}
        self._next_handle_gen: int = 0
        self._instance_id: str = f"pool-{uuid.uuid4().hex[:12]}"
        self._startup_recovery_attempted: bool = False
        self._startup_recovery_completed: bool = False
        self._handles: dict[str, _LiveHandle] = {}  # dispatch_id -> handle
        self._ended_tasks: OrderedDict[tuple[str, int | None], float] = OrderedDict()  # bounded (task_id, run_no) set
        self._task_run_nos: OrderedDict[str, int] = OrderedDict()  # latest active run_no per task_id
        self._archived_events: OrderedDict[str, deque[dict[str, Any]]] = OrderedDict()
        # Bounded idempotency receipt cache for operator direct-chat sends keyed by (dispatch_id, message_id).
        self._operator_message_receipts: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        self._fenced_dispatches: OrderedDict[str, str] = OrderedDict()  # dispatch_id -> abandon reason (bounded)
        self._fenced_run_ids: set[str] = set()
        self._abandon_tasks: set[asyncio.Task[None]] = set()
        self._by_seat: dict[tuple[str, str], str] = {}  # (task_id, seat_key) -> dispatch_id
        self._seat_locks: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = weakref.WeakValueDictionary()
        self._dispatch_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._direct_chat_locks: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = weakref.WeakValueDictionary()
        self._cold_wake_history: dict[tuple[str, str], deque[float]] = {}  # sliding-window cold-wake cap
        self._scheduler: Any = None
        self._coordinator_stopper: Callable[..., Awaitable[bool]] | None = None
        self._review_events: dict[str, asyncio.Event] = {}  # task_id -> review state change event
        self._review_tasks: dict[str, set[asyncio.Task[None]]] = {}  # task_id -> background async review tasks
        self._review_generation: dict[str, int] = {}  # task_id -> monotonic epoch invalidating stale async reviews
        self._event_persist_tasks: set[asyncio.Task[None]] = set()
        self._operator_wake_timers: dict[str, asyncio.TimerHandle] = {}
        self._operator_wake_notes: dict[str, list[str]] = {}
        self._operator_wake_reasons: dict[str, str] = {}
        self._unstarted_retry_timers: dict[str, asyncio.TimerHandle] = {}
        self._unstarted_retry_attempts: dict[str, int] = {}
        self._unstarted_retry_tasks: set[asyncio.Task[None]] = set()
        self._coordinator_retry_gen: dict[str, int] = {}
        self._coordinator_retry_full_req: dict[str, bool] = {}
        self._coordinator_retry_in_flight: dict[str, asyncio.Task[None]] = {}
        self.unstarted_retry_delays: tuple[float, ...] = (15.0, 45.0, 120.0)
        self._scheduled_reviews: set[tuple[str, int]] = set()  # (dispatch_id, turn_count) dedup
        self._message_seq: int = 0
        self._reaper_task: asyncio.Task[None] | None = None
        # 30ms token micro-batch coalescer keyed by (dispatch_id, kind).
        self._delta_buffers: dict[tuple[str, str], dict[str, Any]] = {}
        self._delta_timers: dict[tuple[str, str], asyncio.TimerHandle] = {}

    @property
    def broadcaster(self) -> Broadcaster | None:
        return self._broadcaster

    @broadcaster.setter
    def broadcaster(self, value: Broadcaster | None) -> None:
        self._broadcaster = value

    def set_drain_state(self, drain: DrainState | None) -> None:
        """Attach or clear the process-local ``DrainState`` used during planned restarts."""
        self._drain = drain

    def _is_draining(self) -> bool:
        return bool(self._drain is not None and self._drain.draining)

    def _require_not_draining(self, action: str = "dispatch live worker") -> None:
        if self._is_draining():
            raise OpError(ErrorCode.UNAVAILABLE, f"server is draining; cannot {action}")

    def _begin_starting_op(self, action: str = "dispatch live worker") -> str:
        """Synchronously check drain admission and reserve a ``starting`` placeholder before any await."""
        self._require_not_draining(action)
        token = uuid.uuid4().hex
        self._starting_tokens.add(token)
        return token

    def _end_starting_op(self, token: str) -> None:
        self._starting_tokens.discard(token)

    def _alloc_handle_generation(self) -> int:
        self._next_handle_gen += 1
        return self._next_handle_gen

    def drain_snapshot(self) -> dict[str, Any]:
        """Report active live workers and in-flight starts to ``DrainState.snapshot()``."""
        runs: list[dict[str, Any]] = []
        for h in list(self._handles.values()):
            is_active = (
                h.state in ("starting", "working")
                or bool(h.pending_prompts)
                or (h.turn_task is not None and not h.turn_task.done())
            )
            if is_active:
                runs.append({
                    "task_id": h.task_id,
                    "dispatch_id": h.dispatch_id,
                    "keepable": False,
                })
        return {
            "runs": runs,
            "starting": len(self._starting_tokens),
        }

    @staticmethod
    def _is_driver_alive(handle: _LiveHandle) -> bool:
        if handle.state != "working" or handle.fenced:
            return False
        if handle.turn_task is not None:
            return not handle.turn_task.done()
        return handle.turn_seq == 0

    @staticmethod
    def _collect_handle_sinks(handle: _LiveHandle, *, clear: bool = True) -> list[Any]:
        sinks: list[Any] = []
        if handle.active_turn is not None:
            sinks.extend(handle.active_turn.sinks)
            if clear:
                handle.active_turn.sinks.clear()
                handle.active_turn = None
        for queued in list(handle.pending_prompts):
            turn = _coerce_queued_turn(queued)
            sinks.extend(turn.sinks)
            if clear:
                turn.sinks.clear()
        if clear:
            handle.pending_prompts.clear()
        if handle.chat_sinks:
            sinks.extend(handle.chat_sinks)
            if clear:
                handle.chat_sinks.clear()
        return sinks

    @staticmethod
    async def _finalize_sinks(sinks: Sequence[Any], text: str, outcome: str) -> None:
        for sink in sinks:
            fn = getattr(sink, "on_final", None)
            if callable(fn):
                with contextlib.suppress(Exception):
                    await fn(text, outcome)

    @property
    def coordinator_stopper(self) -> Callable[..., Awaitable[bool]] | None:
        return self._coordinator_stopper

    @coordinator_stopper.setter
    def coordinator_stopper(self, value: Callable[..., Awaitable[bool]] | None) -> None:
        self._coordinator_stopper = value

    async def stop_coordinator(self, manager_id: str, session_key: str, *, via: str = "task_stop") -> bool:
        """Stop an employee coordinator's in-flight turn/process when the operator stops or cancels a task."""
        if self._coordinator_stopper is None:
            return False
        try:
            return bool(await self._coordinator_stopper(manager_id, session_key, via=via))
        except Exception:
            logger.warning("live_workers: coordinator_stopper failed for %s", session_key, exc_info=True)
            return False

    def clear_coordinator_retry(self, task_id: str) -> None:
        """Cancel any scheduled or in-flight coordinator wake retry and reset retry state for ``task_id``."""
        self._coordinator_retry_gen[task_id] = self._coordinator_retry_gen.get(task_id, 0) + 1
        retry_timer = self._unstarted_retry_timers.pop(task_id, None)
        if retry_timer is not None:
            retry_timer.cancel()
        self._unstarted_retry_attempts.pop(task_id, None)
        self._coordinator_retry_full_req.pop(task_id, None)
        in_flight = self._coordinator_retry_in_flight.pop(task_id, None)
        if in_flight is not None and not in_flight.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if in_flight is not current:
                in_flight.cancel()

    def cancel_pending_wakes(self, task_id: str) -> None:
        """Cancel any scheduled debounced coordinator wake or startup retry for ``task_id``."""
        timer = self._operator_wake_timers.pop(task_id, None)
        if timer is not None:
            timer.cancel()
        self._operator_wake_notes.pop(task_id, None)
        self._operator_wake_reasons.pop(task_id, None)
        self.clear_coordinator_retry(task_id)

    def active_worker_runs(self) -> list[dict[str, Any]]:
        """Snapshot currently active task live workers for dashboard overview projections."""
        out: list[dict[str, Any]] = []
        now_dt = datetime.now(timezone.utc)
        now_mono = self._clock()
        for h in list(self._handles.values()):
            if h.dispatch_kind != "task" or not h.task_id:
                continue
            if h.state not in ("starting", "working"):
                continue
            age = max(0.0, now_mono - h.last_idle_at) if h.last_idle_at else 0.0
            out.append({
                "agent_id": f"live-{h.dispatch_id}",
                "role": "reviewer" if h.role_kind == "review" else "worker",
                "task_id": h.task_id,
                "project_id": h.project_id,
                "step": h.seat_key,
                "instruction": (h.role_charter[:120] if h.role_charter else h.seat_key),
                "state": "running" if h.state == "working" else "waiting",
                "since": now_dt - timedelta(seconds=age),
            })
        return out

    async def _record_task_activity(
        self,
        task_id: str,
        *,
        worker: str,
        kind: str,
        category: Any,
        summary: str,
        detail: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int | None:
        """Persist a structured task activity row and push it via the SSE broadcaster."""
        from ..db import activity as db_activity

        seq: int | None = None
        try:
            seq = await db_activity.insert_activity(
                task_id=task_id,
                worker=worker,
                kind=kind,
                category=category,
                summary=summary,
                detail=detail,
                metadata=metadata,
            )
        except Exception:
            logger.debug("live_workers: failed to insert activity for task %s", task_id, exc_info=True)
            return None
        if self._broadcaster is not None and isinstance(seq, int) and seq > 0:
            published_event: dict[str, Any] = {
                "kind": kind,
                "summary": summary,
                "worker": worker,
            }
            activity_row: dict[str, Any] = {
                **published_event,
                "seq": seq,
                "task_id": task_id,
                "metadata": metadata,
                "input_tokens": None,
                "output_tokens": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if detail is not None:
                activity_row["detail"] = detail
            self._broadcaster.publish(task_id, published_event, activity_row=activity_row)
        return seq

    @staticmethod
    def _build_record_metadata(handle: _LiveHandle) -> dict[str, Any]:
        """Build structured ``llm_records.metadata`` for a live worker turn."""
        meta: dict[str, Any] = {
            "seat": handle.seat_key,
            "seat_key": handle.seat_key,
            "dispatch_id": handle.dispatch_id,
            "role_kind": handle.role_kind,
            "role_key": handle.role_key,
            "dispatch_kind": handle.dispatch_kind,
            "cwd": handle.work_dir,
        }
        if handle.specialist_id:
            meta["specialist_id"] = handle.specialist_id
        settings = handle.launch_settings
        launch = getattr(handle, "launch", None)
        if launch is not None and callable(getattr(launch, "record", None)):
            with contextlib.suppress(Exception):
                launch_rec = launch.record()
                for key in (
                    "llm_model",
                    "pricing",
                    "profile",
                    "model_choice",
                    "settings_sources",
                    "smart_routing",
                    "credential_broker",
                ):
                    if key in launch_rec and key not in meta:
                        meta[key] = launch_rec[key]
            prov = getattr(getattr(launch, "profile", None), "provider", None)
            prov_auth = getattr(getattr(prov, "auth", None), "value", None) or getattr(prov, "auth", None)
            if prov_auth == "oauth":
                meta["accounting_basis"] = "subscription_equivalent"
        if settings is not None:
            profile = getattr(settings, "profile", None)
            if "profile" not in meta and profile is not None and callable(getattr(profile, "record", None)):
                prof_source = getattr(getattr(settings, "profile_source", None), "value", None) or "builtin"
                meta["profile"] = {**profile.record(), "source": prof_source}
            prov = getattr(profile, "provider", None) if profile is not None else None
            prov_auth = getattr(getattr(prov, "auth", None), "value", None) or getattr(prov, "auth", None)
            if prov_auth == "oauth" and "accounting_basis" not in meta:
                meta["accounting_basis"] = "subscription_equivalent"
            model_name = getattr(settings, "model", None) or getattr(profile, "model", None)
            effort = getattr(profile, "effort", None) if profile is not None else None
            if "model_choice" not in meta and (model_name or effort):
                meta["model_choice"] = {
                    "model": model_name,
                    "source": getattr(getattr(settings, "profile_source", None), "value", None) or "profile",
                    "effort": effort or None,
                }
            if "settings_sources" not in meta and callable(getattr(settings, "sources", None)):
                with contextlib.suppress(Exception):
                    meta["settings_sources"] = settings.sources()
        elif "profile" not in meta and getattr(handle.session, "runtime_type", None):
            meta["profile"] = {
                "name": handle.role_key or handle.seat_key,
                "source": "builtin",
                "runtime": {"type": handle.session.runtime_type, "name": handle.session.runtime_type},
            }
        return meta

    async def _advance_task_phase(
        self,
        task_id: str,
        phase: str,
        *,
        only_from: tuple[str, ...] | None = None,
    ) -> None:
        """Advance ``tasks.phase`` safely without breaking worker execution on DB errors."""
        from ..db import connection as db_connection

        try:
            pool = db_connection.get_pool()
            if only_from:
                await pool.execute(
                    "UPDATE tasks SET phase = $2, updated_at = now() "
                    "WHERE id = $1 AND status NOT IN ('completed', 'failed', 'stopped', 'cancelled') "
                    "AND (phase IS NULL OR phase = '' OR phase = ANY($3::text[]))",
                    task_id, phase, list(only_from),
                )
            else:
                await db_tasks.update_task_phase(task_id, phase)
        except Exception:
            logger.debug("live_workers: failed to advance phase for task %s -> %s", task_id, phase, exc_info=True)

    async def _append_task_progress(
        self,
        task_id: str,
        *,
        done: str = "",
        now: str = "",
        next_step: str = "",
        risks: str = "",
        estimate: str = "",
    ) -> None:
        """Append a structured progress note to ``task_journal`` so ``task.progress`` stays up to date."""
        from ..db import connection as db_connection, journal as db_journal
        from .tiers.planner_protocol import ProgressNote

        try:
            note = ProgressNote(
                done=done[:500],
                now=now[:500],
                next=next_step[:500],
                risks=risks[:500],
                estimate=estimate[:500],
            )
            pool = db_connection.get_pool()
            async with pool.acquire() as conn:
                await db_journal.insert(
                    conn,
                    task_id,
                    [{"step_id": "", "kind": "progress", "summary": note.to_json()}],
                )
        except Exception:
            logger.debug("live_workers: failed to append progress note for task %s", task_id, exc_info=True)

    def _emit_delta_now(
        self,
        *,
        task_id: str,
        dispatch_id: str,
        seat_key: str,
        kind: str,
        text: str,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        if self._broadcaster is None:
            return
        payload = {
            "type": "live_worker.delta",
            "task_id": task_id,
            "dispatch_id": dispatch_id,
            "seat_key": seat_key,
            "kind": kind,
            "text": text,
            "meta": dict(meta or {}),
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        self._broadcaster.publish_topic("live_worker.delta", payload, task_id=task_id)

    def _flush_delta_key(self, key: tuple[str, str]) -> None:
        timer = self._delta_timers.pop(key, None)
        if timer is not None:
            timer.cancel()
        buf = self._delta_buffers.pop(key, None)
        if buf is None:
            return
        text = "".join(buf["chunks"])
        if not text:
            return
        self._emit_delta_now(
            task_id=buf["task_id"],
            dispatch_id=buf["dispatch_id"],
            seat_key=buf["seat_key"],
            kind=buf["kind"],
            text=text,
            meta=buf["meta"],
        )

    def _flush_dispatch_deltas(self, dispatch_id: str) -> None:
        for kind in ("thinking", "assistant"):
            key = (dispatch_id, kind)
            if key in self._delta_buffers or key in self._delta_timers:
                self._flush_delta_key(key)

    def live_handle_for(self, dispatch_id: str) -> _LiveHandle | None:
        return self._handles.get(dispatch_id)

    def live_activity_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return a lightweight snapshot of live in-memory micro-activity keyed by ``dispatch_id``."""
        snap: dict[str, dict[str, Any]] = {}
        for dispatch_id, handle in list(self._handles.items()):
            snap[dispatch_id] = {
                "dispatch_id": handle.dispatch_id,
                "task_id": handle.task_id,
                "manager_id": handle.manager_id,
                "seat_key": handle.seat_key,
                "role_kind": handle.role_kind,
                "role_key": handle.role_key,
                "state": handle.state,
                "work_dir": handle.work_dir,
                "worktree_mode": handle.worktree_mode,
                "project_id": handle.project_id,
                "chat_session_id": handle.chat_session_id,
                "current_activity": handle.current_activity,
                "current_activity_kind": handle.current_activity_kind,
                "current_activity_started_at": handle.current_activity_started_at,
            }
        return snap

    def _publish_delta(
        self,
        *,
        task_id: str,
        dispatch_id: str,
        seat_key: str,
        kind: str,
        text: str,
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        handle = self._handles.get(dispatch_id)
        if handle is not None:
            handle.record_activity(kind, text, meta)
        if self._broadcaster is None:
            return
        if kind not in _COALESCED_DELTA_KINDS:
            self._flush_dispatch_deltas(dispatch_id)
            self._emit_delta_now(
                task_id=task_id,
                dispatch_id=dispatch_id,
                seat_key=seat_key,
                kind=kind,
                text=text,
                meta=meta,
            )
            return
        if not text:
            return
        key = (dispatch_id, kind)
        buf = self._delta_buffers.get(key)
        if buf is None:
            buf = {
                "task_id": task_id,
                "dispatch_id": dispatch_id,
                "seat_key": seat_key,
                "kind": kind,
                "chunks": [],
                "length": 0,
                "meta": dict(meta or {}),
            }
            self._delta_buffers[key] = buf
        buf["chunks"].append(text)
        buf["length"] += len(text)
        if meta:
            buf["meta"].update(meta)
        if buf["length"] >= DELTA_COALESCE_MAX_CHARS:
            self._flush_delta_key(key)
            return
        if key not in self._delta_timers:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self._flush_delta_key(key)
                return
            self._delta_timers[key] = loop.call_later(DELTA_COALESCE_SECONDS, self._flush_delta_key, key)

    def _publish_state(
        self,
        row: Mapping[str, Any] | None = None,
        *,
        task_id: str | None = None,
        dispatch_id: str | None = None,
        seat_key: str | None = None,
        state: str | None = None,
        review_enabled: bool | None = None,
        review_verdict: str | None = None,
        reused: bool | None = None,
    ) -> None:
        if self._broadcaster is None:
            return
        tid = task_id or (str(row["task_id"]) if row is not None and row.get("task_id") else "*")
        did = dispatch_id or (str(row["id"]) if row is not None and row.get("id") else None)
        skey = seat_key or (str(row["seat_key"]) if row is not None and row.get("seat_key") else None)
        eff_state = state or (str(row["state"]) if row is not None and row.get("state") else None)
        eff_verdict = review_verdict if review_verdict is not None else (
            row.get("review_verdict") if row is not None else None
        )
        handle = self._handles.get(did) if did else None
        if handle is not None and eff_state in ("idle", "released", "failed"):
            handle.record_activity("idle", "")
        payload = {
            "type": "live_worker.state",
            "task_id": tid,
            "dispatch_id": did,
            "seat_key": skey,
            "state": eff_state,
            "review_enabled": review_enabled,
            "review_verdict": eff_verdict,
            "worker": serialize_worker(row, reused=reused, live_handle=handle) if row is not None else None,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        self._broadcaster.publish_topic("live_worker.state", payload, task_id=tid)

    @property
    def room(self) -> Any:
        return self._room

    @room.setter
    def room(self, value: Any) -> None:
        self._room = value

    @property
    def room_ops(self) -> Any:
        return self._room_ops

    @room_ops.setter
    def room_ops(self, value: Any) -> None:
        self._room_ops = value

    def _live_root(self) -> Path:
        git_jail.add_workspace_root(self._runtime_root)
        root = (self._runtime_root / ".local" / "live-workers").resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _safe_task_dir(self, task_id: str) -> Path:
        if not task_id or TASK_THREAD.fullmatch(task_id) is None:
            raise OpError(ErrorCode.INVALID, f"invalid task_id {task_id!r}")
        live_root = self._live_root()
        target = (live_root / task_id).resolve()
        if not target.is_relative_to(live_root):
            raise OpError(ErrorCode.INVALID, f"unsafe task_id path {task_id!r}")
        return target

    def _safe_seat_path(self, task_id: str, seat_key: str, *parts: str) -> Path:
        validate_seat_key(seat_key)
        live_root = self._live_root()
        task_dir = self._safe_task_dir(task_id)
        slug = _safe_slug(seat_key)
        target = (task_dir / slug / Path(*parts)).resolve() if parts else (task_dir / slug).resolve()
        if not target.is_relative_to(live_root):
            raise OpError(ErrorCode.INVALID, f"unsafe live worker path for {seat_key!r}")
        return target

    @property
    def memory_distill(self) -> Any:
        return self._memory_distill

    @memory_distill.setter
    def memory_distill(self, value: Any) -> None:
        self._memory_distill = value

    def _safe_direct_chat_path(self, dispatch_id: str, *parts: str) -> Path:
        if not dispatch_id or TASK_THREAD.fullmatch(dispatch_id) is None:
            raise OpError(ErrorCode.INVALID, f"invalid dispatch_id {dispatch_id!r}")
        live_root = self._live_root()
        base = (live_root / "direct" / dispatch_id).resolve()
        target = (base / Path(*parts)).resolve() if parts else base
        if not target.is_relative_to(live_root):
            raise OpError(ErrorCode.INVALID, f"unsafe direct-chat path for {dispatch_id!r}")
        return target

    def _dispatch_lock(self, dispatch_id: str) -> asyncio.Lock:
        lock = self._dispatch_locks.get(dispatch_id)
        if lock is None:
            lock = asyncio.Lock()
            self._dispatch_locks[dispatch_id] = lock
        return lock

    def _direct_chat_lock(self, specialist_id: str, project_id: str | None) -> asyncio.Lock:
        key = (specialist_id, str(project_id or ""))
        lock = self._direct_chat_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._direct_chat_locks[key] = lock
        return lock

    async def _safe_max_event_seq(self, dispatch_id: str) -> int:
        from ..db.connection import PoolNotInitializedError

        try:
            return await db_live_workers.max_event_seq(dispatch_id)
        except PoolNotInitializedError:
            return 0

    def _schedule_persist_event(
        self,
        dispatch_id: str,
        seq: int,
        kind: str,
        text: str,
        actor: str,
        metadata: dict[str, Any],
    ) -> None:
        async def _write() -> None:
            try:
                await db_live_workers.append_event(
                    dispatch_id,
                    seq,
                    kind,
                    text,
                    actor=actor,
                    metadata=metadata,
                )
            except Exception:
                logger.debug("could not persist coarse event %s/%s", dispatch_id, seq, exc_info=True)

        try:
            task = asyncio.create_task(_write(), name=f"live-event-persist:{dispatch_id}:{seq}")
        except RuntimeError:
            return
        self._event_persist_tasks.add(task)
        task.add_done_callback(self._event_persist_tasks.discard)

    def _schedule_operator_lead_wake(
        self,
        task_id: str,
        note: str,
        *,
        immediate: bool = False,
        reason: str = "operator_direct",
        delay_seconds: float = 15.0,
    ) -> None:
        notes = self._operator_wake_notes.setdefault(task_id, [])
        notes.append(note)
        prev_reason = self._operator_wake_reasons.get(task_id)
        if prev_reason is None or reason in ("worker_failed", "worker_completed", "worker_auth_offline"):
            self._operator_wake_reasons[task_id] = reason
        timer = self._operator_wake_timers.pop(task_id, None)
        if timer is not None:
            timer.cancel()

        def _fire() -> None:
            self._operator_wake_timers.pop(task_id, None)
            collected = self._operator_wake_notes.pop(task_id, [])
            wake_reason = self._operator_wake_reasons.pop(task_id, reason)
            if not collected:
                return
            summary = " | ".join(collected[-5:])
            try:
                asyncio.create_task(
                    self.wake_coordinator(task_id, reason=wake_reason, summary=summary),
                    name=f"live-coord-wake:{task_id}",
                )
            except RuntimeError:
                pass

        if immediate:
            _fire()
            return
        try:
            loop = asyncio.get_running_loop()
            self._operator_wake_timers[task_id] = loop.call_later(max(0.05, delay_seconds), _fire)
        except RuntimeError:
            pass

    def start_reaper(self, *, interval_seconds: float = 30.0) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
            return
        self._reaper_task = asyncio.create_task(self._reap_loop(interval_seconds), name="live-workers-reaper")

    async def stop_all(self) -> None:
        if self._reaper_task is not None and not self._reaper_task.done():
            self._reaper_task.cancel()
            await asyncio.gather(self._reaper_task, return_exceptions=True)
        self._reaper_task = None
        for timer in list(self._operator_wake_timers.values()):
            timer.cancel()
        self._operator_wake_timers.clear()
        self._operator_wake_notes.clear()
        self._operator_wake_reasons.clear()
        tracked_retry_tasks = (
            set(self._coordinator_retry_gen)
            | set(self._unstarted_retry_timers)
            | set(self._unstarted_retry_attempts)
            | set(self._coordinator_retry_full_req)
            | set(self._coordinator_retry_in_flight)
        )
        for tid in tracked_retry_tasks:
            self._coordinator_retry_gen[tid] = self._coordinator_retry_gen.get(tid, 0) + 1
        for timer in list(self._unstarted_retry_timers.values()):
            timer.cancel()
        self._unstarted_retry_timers.clear()
        self._unstarted_retry_attempts.clear()
        self._coordinator_retry_full_req.clear()
        self._coordinator_retry_in_flight.clear()
        for t in list(self._unstarted_retry_tasks):
            if not t.done():
                t.cancel()
        if self._unstarted_retry_tasks:
            await asyncio.gather(*list(self._unstarted_retry_tasks), return_exceptions=True)
        self._unstarted_retry_tasks.clear()
        for tasks in list(self._review_tasks.values()):
            for t in list(tasks):
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        self._review_tasks.clear()
        current = asyncio.current_task()
        for t in list(self._starting_tasks.values()):
            if not t.done() and t is not current:
                t.cancel()
        if self._starting_tasks:
            await asyncio.gather(
                *(t for t in list(self._starting_tasks.values()) if t is not current),
                return_exceptions=True,
            )
        self._starting_tasks.clear()
        self._starting_by_seat.clear()
        for dispatch_id in list(self._handles):
            await self._release_handle(dispatch_id, persist=False, reason="server_shutdown")
        for timer in list(self._delta_timers.values()):
            timer.cancel()
        self._delta_timers.clear()
        self._delta_buffers.clear()
        if self._event_persist_tasks:
            await asyncio.gather(*list(self._event_persist_tasks), return_exceptions=True)
            self._event_persist_tasks.clear()

    async def _reap_loop(self, interval_seconds: float) -> None:
        ticks = 0
        try:
            while True:
                await asyncio.sleep(interval_seconds)
                ticks += 1
                try:
                    await self.reconcile_orphaned_dispatches()
                except Exception:
                    logger.warning("live worker orphan reconciliation sweep failed", exc_info=True)
                try:
                    await self.reap_expired_idle()
                except Exception:
                    logger.warning("live worker idle reaper sweep failed", exc_info=True)
                if ticks % 10 == 0:
                    try:
                        await db_bot_sessions.reap_auto_archive_sessions()
                    except Exception:
                        logger.debug("bot session auto-archive reaper sweep failed", exc_info=True)
        except asyncio.CancelledError:
            raise

    @property
    def scheduler(self) -> Any:
        return self._scheduler

    @scheduler.setter
    def scheduler(self, value: Any) -> None:
        self._scheduler = value

    def _seat_lock(self, task_id: str, seat_key: str) -> asyncio.Lock:
        key = (task_id, seat_key)
        lock = self._seat_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._seat_locks[key] = lock
        return lock

    async def reap_expired_idle(self, *, now: datetime | None = None) -> list[str]:
        """Reap idle handles past TTL. Always preserves worktrees (Decision 2-A)."""
        cutoff = now or datetime.now(timezone.utc)
        expired = await db_live_workers.list_expired_idle(now=cutoff)
        released: list[str] = []
        for row in expired:
            did = str(row["id"])
            if await self._evict_idle_handle(
                did,
                now=cutoff,
                require_expired=True,
                reason="idle_ttl_expired",
            ):
                released.append(did)
        return released

    async def close_direct_chat_dispatch(
        self,
        dispatch_id: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Explicitly close a direct-chat dispatch, refusing dirty/unmerged worktrees unless ``force=True`` (Decision 2-A)."""
        row = await db_live_workers.get_dispatch(dispatch_id)
        if row is None:
            raise OpError(ErrorCode.NOT_FOUND, f"live worker dispatch {dispatch_id!r} not found")
        if row.get("dispatch_kind") != "direct_chat":
            raise OpError(
                ErrorCode.INVALID,
                f"dispatch {dispatch_id!r} is a {row.get('dispatch_kind')!r} dispatch, not a direct_chat dispatch",
            )
        if row.get("worktree_mode") == "worktree" and not force:
            info = await asyncio.to_thread(
                inspect_worktree_dirty,
                str(row["work_dir"]),
                row.get("workspace_id"),
            )
            if info["dirty"]:
                details = []
                if info["branch"]:
                    details.append(f"branch={info['branch']}")
                if info["dirty_files"]:
                    details.append(f"dirty_files={info['dirty_files'][:10]}")
                if info["unmerged_commits"]:
                    details.append(f"unmerged_commits={info['unmerged_commits'][:10]}")
                raise OpError(
                    ErrorCode.CONFLICT,
                    "direct-chat worktree has uncommitted changes or unmerged commits; "
                    f"pass force=true to discard ({', '.join(details)})",
                    details={
                        "reason": "worktree_dirty",
                        "branch": str(info["branch"] or ""),
                        "dirty_files": list(info["dirty_files"]),
                        "unmerged_commits": list(info["unmerged_commits"]),
                        "worktree_path": str(row["work_dir"]),
                    },
                )
        updated = await self._release_handle(dispatch_id, persist=True, cleanup_worktree=True)
        return {
            "dispatch_id": dispatch_id,
            "state": str((updated or {}).get("state") or "released"),
            "worktree_removed": bool(row.get("worktree_mode") == "worktree"),
        }

    async def recover_orphaned_on_startup(self) -> int:
        self._startup_recovery_attempted = True
        count = await db_live_workers.recover_orphaned_on_startup(
            exclude_lease_owner=self._instance_id,
        )
        self._startup_recovery_completed = True
        return count

    async def reconcile_orphaned_dispatches(self, *, task_id: str | None = None) -> int:
        """Retry releasing orphaned active rows from prior server instances without touching this instance's dispatches."""
        if not self._startup_recovery_attempted:
            return 0
        if self._startup_recovery_completed and task_id is None:
            return 0
        try:
            count = await db_live_workers.recover_orphaned_on_startup(
                exclude_lease_owner=self._instance_id,
                task_id=task_id if self._startup_recovery_completed else None,
            )
            if not self._startup_recovery_completed:
                self._startup_recovery_completed = True
            return count
        except Exception:
            logger.debug("live worker orphan reconciliation retry deferred", exc_info=True)
            return 0

    def _is_orphan_row(self, row: Mapping[str, Any]) -> bool:
        """True when a DB row reports an active state from a prior server instance with no local handle."""
        state = str(row.get("state") or "")
        if state not in ("starting", "working", "idle", "stopping"):
            return False
        did = str(row.get("id") or "")
        if did in self._handles or did in self._starting_tasks:
            return False
        owner = str(row.get("lease_owner") or "").strip()
        if owner:
            return owner != self._instance_id
        return self._startup_recovery_attempted and not self._startup_recovery_completed

    def _record_task_run_no(self, task_id: str, run_no: int | None) -> None:
        if not task_id or run_no is None:
            return
        r = int(run_no)
        prev = self._task_run_nos.get(task_id)
        if prev is None or r > prev:
            self._task_run_nos[task_id] = r
        self._task_run_nos.move_to_end(task_id)
        while len(self._task_run_nos) > 512:
            self._task_run_nos.popitem(last=False)

    def _mark_task_ended(self, task_id: str, *, run_no: int | None = None) -> None:
        key = (task_id, int(run_no) if run_no is not None else None)
        self._ended_tasks[key] = self._clock()
        self._ended_tasks.move_to_end(key)
        while len(self._ended_tasks) > 256:
            self._ended_tasks.popitem(last=False)

    def on_task_started(self, task_id: str, *, run_no: int | None = None) -> None:
        """Clear stale end markers when ``task_id`` starts or restarts on a new ``run_no``."""
        if not task_id:
            return
        self._ended_tasks.pop((task_id, None), None)
        if run_no is not None:
            r = int(run_no)
            self._record_task_run_no(task_id, r)
            self._ended_tasks.pop((task_id, r), None)
        else:
            for key in [k for k in self._ended_tasks if k[0] == task_id]:
                self._ended_tasks.pop(key, None)

    def _is_task_ended(self, task_id: str | None, *, run_no: int | None = None) -> bool:
        if not task_id:
            return False
        ended = getattr(self, "_ended_tasks", None)
        if not ended:
            return False
        if (task_id, None) in ended:
            return True
        run_nos = getattr(self, "_task_run_nos", None) or {}
        eff_run_no = int(run_no) if run_no is not None else run_nos.get(task_id)
        if eff_run_no is not None:
            return (task_id, eff_run_no) in ended
        return any(tid == task_id for tid, _ in ended)

    @staticmethod
    def _configured_model_for_record(handle: _LiveHandle, record_meta: Mapping[str, Any]) -> str | None:
        launch = getattr(handle, "launch", None)
        model = getattr(launch, "model", None) if launch is not None else None
        if model:
            return str(model)
        llm_model = record_meta.get("llm_model")
        if isinstance(llm_model, Mapping) and llm_model.get("name"):
            return str(llm_model["name"])
        model_choice = record_meta.get("model_choice")
        if isinstance(model_choice, Mapping) and model_choice.get("model"):
            return str(model_choice["model"])
        spec_model = getattr(handle.session_spec, "model", None) if handle.session_spec is not None else None
        return str(spec_model) if spec_model else None

    async def on_task_ended(
        self,
        task_id: str,
        *,
        include_keep_open: bool = False,
        run_no: int | None = None,
    ) -> None:
        self._mark_task_ended(task_id, run_no=run_no)
        active_run_no = self._task_run_nos.get(task_id)
        is_stale_run = (
            run_no is not None
            and active_run_no is not None
            and int(run_no) < active_run_no
        )
        if not is_stale_run:
            self.cancel_pending_wakes(task_id)
        dispatches = await db_live_workers.list_dispatches(task_id=task_id)
        seen_ids: set[str] = set()
        for row in dispatches:
            did = str(row["id"])
            seen_ids.add(did)
            handle = self._handles.get(did)
            if (
                run_no is not None
                and handle is not None
                and handle.task_run_no is not None
                and handle.task_run_no > int(run_no)
            ):
                continue
            if is_stale_run and handle is None:
                continue
            if not include_keep_open and row.get("keep_open"):
                continue
            if row["state"] in ("starting", "working", "idle", "stopping"):
                await self._release_handle(did, persist=True, cleanup_worktree=True, reason="task_ended")
            elif row.get("worktree_mode") == "worktree":
                await self._cleanup_dispatch_worktree(row)
        if include_keep_open or run_no is not None:
            for did, handle in list(self._handles.items()):
                if handle.task_id != task_id or did in seen_ids:
                    continue
                if (
                    run_no is not None
                    and handle.task_run_no is not None
                    and handle.task_run_no > int(run_no)
                ):
                    continue
                if not include_keep_open and handle.keep_open:
                    continue
                await self._release_handle(did, persist=False, cleanup_worktree=True, reason="task_ended")

    async def _archive_worktree_diff_before_cleanup(
        self,
        *,
        dispatch_id: str,
        work_dir: str,
        base_repo: str | None,
        manager_id: str | None = None,
        session_key: str | None = None,
    ) -> dict[str, Any] | None:
        """Persist a bounded pre-cleanup Git diff snapshot into ``session_journal_blobs`` (fail-open)."""
        try:
            snap = await asyncio.to_thread(capture_worktree_git_snapshot, work_dir, base_repo)
        except Exception:
            return None
        if snap is None:
            return None
        try:
            from ..db import session_journal as db_session_journal

            summary_lines = [
                f"Worktree cleanup archive for {dispatch_id} (branch={snap['branch'] or 'unknown'}, head={snap['head'] or 'unknown'})",
            ]
            if snap["files_changed"]:
                summary_lines.append("Files: " + ", ".join(snap["files_changed"][:30]))
            if snap["commits"]:
                summary_lines.append("Commits:\n" + "\n".join(snap["commits"][:5]))
            preview_head = "\n".join(summary_lines)
            async with asyncio.timeout(1.5):
                inserted = await db_session_journal.append_items(
                    db_session_journal.worker_scope(dispatch_id),
                    [
                        {
                            "item_kind": "git_diff",
                            "preview_text": preview_head,
                            "full_text": snap["diff_text"],
                            "payload_json": {
                                "dispatch_id": dispatch_id,
                                "branch": snap["branch"],
                                "head": snap["head"],
                                "files_changed": snap["files_changed"][:40],
                            },
                        }
                    ],
                )
                blob_sha = inserted[0].get("blob_sha256") if inserted else None
                if manager_id and session_key and blob_sha:
                    await db_session_journal.append_items(
                        db_session_journal.manager_scope(manager_id, session_key),
                        [
                            {
                                "item_kind": "git_diff",
                                "preview_text": preview_head,
                                "full_text": "",
                                "blob_sha256": blob_sha,
                                "payload_json": {
                                    "dispatch_id": dispatch_id,
                                    "branch": snap["branch"],
                                    "head": snap["head"],
                                    "files_changed": snap["files_changed"][:40],
                                },
                            }
                        ],
                    )
            return {"snapshot": snap, "blob_sha256": blob_sha}
        except Exception:
            logger.debug("could not archive pre-cleanup worktree git diff for %s", dispatch_id, exc_info=True)
            return None

    async def _cleanup_dispatch_worktree(self, row: Mapping[str, Any]) -> None:
        if row.get("worktree_mode") != "worktree":
            return
        base_repo = row.get("workspace_id")
        wt_path = row.get("work_dir")
        if not base_repo or not wt_path:
            return
        await self._archive_worktree_diff_before_cleanup(
            dispatch_id=str(row.get("id") or ""),
            work_dir=str(wt_path),
            base_repo=str(base_repo),
            manager_id=str(row.get("manager_id") or "") or None,
            session_key=str(row.get("coordinator_session_key") or "") or None,
        )
        await asyncio.to_thread(_remove_worktree_under, self._live_root(), str(base_repo), str(wt_path))

    # --- Real runtime launcher (RFC 0001 compliant, uses registered worker/reviewer uses) ---

    async def _resolve_settings(
        self,
        *,
        role_kind: str,
        project_id: str | None,
        task_id: str | None,
        profile_id: str | None,
        routing_text: str | None = None,
        routing_phase: str | None = None,
        routing_is_readonly: bool = False,
        allow_smart_routing: bool = False,
    ) -> agent_settings.AgentSettings:
        is_review = role_kind == "review"
        role = AgentType.REVIEWER if is_review else AgentType.WORKER
        if profile_id:
            row = await db_profile_registry.get_profile(profile_id)
            if row is None:
                raise OpError(ErrorCode.NOT_FOUND, f"unknown Agent Profile {profile_id!r}")
        try:
            settings = await agent_settings.load_agent_settings(
                role,
                project_id,
                task_id=task_id,
                profile_id=profile_id,
                use_id="reviewer" if is_review else "worker",
                wait=False,
                routing_phase=routing_phase or ("final_review" if is_review else None),
                routing_text=routing_text if (profile_id is None or allow_smart_routing) else None,
                routing_is_readonly=bool(routing_is_readonly or is_review),
                allow_smart_routing=allow_smart_routing,
            )
        except agent_settings.SettingsError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        if settings.profile_error:
            raise OpError(ErrorCode.INVALID, settings.profile_error)
        if settings.error:
            raise OpError(ErrorCode.INVALID, settings.error)
        return settings

    async def _load_project_knowledge(self, project_id: str | None, work_dir: str) -> Any:
        if not project_id:
            return EMPTY_KNOWLEDGE
        return await project_knowledge.for_project(project_id, self._runtime_root, work_dir=work_dir)

    async def _build_session(
        self,
        spec: WorkerSessionSpec,
        *,
        settings_override: Any = None,
    ) -> LiveChatSession:
        if self._session_factory is not None:
            created = self._session_factory(spec)
            if asyncio.iscoroutine(created) or isinstance(created, Awaitable):
                return await created  # type: ignore[return-value]
            return created  # type: ignore[return-value]
        r_text, r_phase, r_readonly = _infer_live_worker_routing(spec)
        settings = settings_override if settings_override is not None else await self._resolve_settings(
            role_kind=spec.role_kind,
            project_id=spec.project_id,
            task_id=spec.task_id,
            profile_id=spec.profile_id,
            routing_text=r_text,
            routing_phase=r_phase,
            routing_is_readonly=r_readonly,
            allow_smart_routing=spec.allow_smart_routing,
        )
        library = EMPTY_LIBRARY
        if self._room_ops is not None and spec.mcp_token:
            extra_kw = filter_supported_kwargs(
                self._room_ops.library_with_server,
                {"runtime_type": settings.profile.runtime.type},
            )
            library = await self._room_ops.library_with_server(
                library,
                self._runtime_root,
                spec.mcp_token,
                f"live-{spec.dispatch_id}",
                **extra_kw,
            )
        is_review = spec.role_kind == "review"
        resolved_knowledge = (
            spec.knowledge
            if spec.knowledge is not None
            else await self._load_project_knowledge(spec.project_id, spec.work_dir)
        )
        try:
            launch = Launch(
                settings=settings,
                library=library,
                knowledge=resolved_knowledge,
                role=AgentType.REVIEWER if is_review else AgentType.WORKER,
                access=Access.READ_ONLY if is_review else None,
                use_id="reviewer" if is_review else "worker",
            )
            from . import credential_broker

            dispatch_id = spec.dispatch_id
            session_alive_state: dict[str, bool] = {"registered": False, "released": False}
            attached_launch_box: list[Any] = [None]

            def _worker_alive() -> bool:
                if session_alive_state["released"]:
                    return False
                handle = self._handles.get(dispatch_id)
                if handle is None:
                    return dispatch_id in self._starting_tasks and dispatch_id not in self._archived_events
                if handle.state == "released":
                    return False
                expected_launch = attached_launch_box[0]
                if session_alive_state["registered"] and expected_launch is not None and handle.launch is not expected_launch:
                    return False
                return True

            launch = await credential_broker.attach_broker_route(
                launch,
                run_id=f"live-{dispatch_id}",
                session_key=spec.task_id or dispatch_id,
                is_alive=_worker_alive,
            )
            attached_launch_box[0] = launch
            from .llmrec import LlmrecRoute, control as llmrec_control

            agent_id = f"live-{dispatch_id}"
            ctrl = getattr(llmrec_control, "_control", None)
            resident_map = getattr(ctrl, "_resident", None)
            prev_route = resident_map.get(agent_id) if isinstance(resident_map, Mapping) else None
            prev_route_id = getattr(prev_route, "id", None) if prev_route is not None else None

            launch = await llmrec_control.attach(
                launch,
                agent_id=agent_id,
                task_id=spec.task_id,
                reuse=True,
                cwd=spec.work_dir,
            )
            llmrec_route = getattr(launch, "llmrec", None)
            created_llmrec_route_id = (
                llmrec_route.id
                if isinstance(llmrec_route, LlmrecRoute) and llmrec_route.id != prev_route_id
                else None
            )
            try:
                if spec.task_id is not None:
                    session_path = self._safe_seat_path(spec.task_id, spec.seat_key, "session")
                    label = f"live-{spec.task_id}-{_safe_slug(spec.seat_key)}"
                else:
                    session_path = self._safe_direct_chat_path(dispatch_id, "session")
                    label = f"live-direct-{dispatch_id}"
                session_dir = await asyncio.to_thread(_ensure_dir, session_path)
                session = await asyncio.to_thread(
                    build_live_session,
                    launch=launch,
                    work_dir=spec.work_dir,
                    prompt_file=spec.prompt_file,
                    label=label,
                    signature=spec.prompt_signature,
                    resume_session_id=spec.resume_session_id,
                    session_dir=session_dir,
                )
            except BaseException:
                session_alive_state["released"] = True
                if created_llmrec_route_id is not None:
                    llmrec_control.end_route(created_llmrec_route_id)
                await credential_broker.release_broker_route(launch, reason="session_start_failed")
                raise
            setattr(session, "_looper_launch_settings", settings)
            setattr(session, "_looper_launch", launch)
            setattr(session, "_looper_owned_llmrec_route_id", created_llmrec_route_id)
            setattr(session, "_looper_broker_alive_state", session_alive_state)
            return session
        except RuntimeUnsupported as exc:
            raise OpError(ErrorCode.UNAVAILABLE, str(exc)) from None

    async def _cleanup_unregistered_session(
        self,
        session: LiveChatSession,
        *,
        dispatch_id: str,
        run_id: str | None = None,
        reason: str = "session_start_failed",
    ) -> None:
        """Clean up a newly built session and any resources it owns when registration does not complete."""
        alive_state = getattr(session, "_looper_broker_alive_state", None)
        if isinstance(alive_state, dict):
            alive_state["released"] = True
        with contextlib.suppress(Exception):
            await session.stop()
        launch = getattr(session, "_looper_launch", None)
        if launch is not None:
            from . import credential_broker
            from .llmrec import LlmrecRoute, control as llmrec_control

            if hasattr(session, "_looper_owned_llmrec_route_id"):
                owned_route_id = getattr(session, "_looper_owned_llmrec_route_id", None)
            else:
                llmrec_route = getattr(launch, "llmrec", None)
                owned_route_id = llmrec_route.id if isinstance(llmrec_route, LlmrecRoute) else None
            if owned_route_id:
                in_use_elsewhere = any(
                    isinstance(getattr(h.launch, "llmrec", None), LlmrecRoute)
                    and getattr(h.launch, "llmrec").id == owned_route_id
                    for h in self._handles.values()
                )
                if not in_use_elsewhere:
                    llmrec_control.end_route(owned_route_id)
            with contextlib.suppress(Exception):
                await credential_broker.release_broker_route(launch, reason=reason)
        if run_id and self._room_ops is not None and dispatch_id not in self._handles:
            with contextlib.suppress(Exception):
                self._room_ops.revoke_run(run_id)

    def _write_frozen_prompt(
        self,
        *,
        task_id: str | None,
        seat_key: str,
        role_kind: str,
        role_key: str,
        role_charter: str,
        owned_paths: Sequence[str],
        worktree_mode: str,
        overwrite: bool = False,
        dispatch_id: str | None = None,
        memory_markdown: str = "",
        knowledge_section: str = "",
        vault_section: str = "",
        direct_chat: bool = False,
    ) -> Path:
        if task_id is not None:
            prompt_file = self._safe_seat_path(task_id, seat_key, "prompt.md")
        else:
            if not dispatch_id:
                raise OpError(ErrorCode.INVALID, "direct-chat prompt requires dispatch_id")
            prompt_file = self._safe_direct_chat_path(dispatch_id, "prompt.md")
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        if overwrite or not prompt_file.exists():
            content = _render_system_prompt(
                seat_key=seat_key,
                role_kind=role_kind,
                role_key=role_key,
                role_charter=role_charter,
                owned_paths=owned_paths,
                worktree_mode=worktree_mode,
                memory_markdown=memory_markdown,
                knowledge_section=knowledge_section,
                vault_section=vault_section,
                direct_chat=direct_chat,
            )
            prompt_file.write_text(content, encoding="utf-8")
        return prompt_file

    def _read_system_prompt_for_row(self, row: Mapping[str, Any]) -> str | None:
        """Read the persisted startup ``prompt.md`` for a worker dispatch (sync; call via ``asyncio.to_thread``)."""
        raw_task_id = row.get("task_id")
        dispatch_id = str(row.get("id") or "")
        try:
            live_root = (self._runtime_root / ".local" / "live-workers").resolve()
            if not live_root.is_dir():
                return None
            if raw_task_id is not None and str(raw_task_id).strip():
                tid = str(raw_task_id)
                if TASK_THREAD.fullmatch(tid) is None:
                    return None
                seat_key = validate_seat_key(str(row.get("seat_key") or ""))
                target = (live_root / tid / _safe_slug(seat_key) / "prompt.md").resolve()
            elif dispatch_id and TASK_THREAD.fullmatch(dispatch_id) is not None:
                target = (live_root / "direct" / dispatch_id / "prompt.md").resolve()
            else:
                return None
        except (OpError, OSError):
            return None
        if not target.is_relative_to(live_root):
            return None
        return _read_prompt_file_bounded(target)

    async def _has_cross_task_owned_path_conflict(
        self,
        *,
        base_work_dir: str,
        owned_paths: Sequence[str],
        exclude_task_id: str | None = None,
        exclude_dispatch_id: str | None = None,
    ) -> bool:
        """True when another active writable shared dispatch on the same repo overlaps ``owned_paths``."""
        from ..db.connection import PoolNotInitializedError

        target_real = await asyncio.to_thread(_realpath_str, base_work_dir)
        try:
            active_shared = await db_live_workers.list_active_shared_work_dispatches()
        except PoolNotInitializedError:
            return False
        for row in active_shared:
            if exclude_dispatch_id and str(row["id"]) == exclude_dispatch_id:
                continue
            if exclude_task_id is not None and row.get("task_id") == exclude_task_id:
                continue
            other_base = str(row.get("workspace_id") or row.get("work_dir") or "")
            if not other_base:
                continue
            other_real = await asyncio.to_thread(_realpath_str, other_base)
            if other_real != target_real:
                continue
            if _owned_paths_conflict(owned_paths, row.get("owned_paths") or ()):
                return True
        return False

    async def _resolve_specialist_payload(
        self,
        specialist_id: str,
        *,
        existing_dispatch: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], int | None, str]:
        """Load specialist + frozen memory version/markdown (preserving existing dispatch's frozen version)."""
        spec = await db_specialists.get_specialist(specialist_id)
        if spec is None:
            raise OpError(ErrorCode.NOT_FOUND, f"resident specialist {specialist_id!r} not found")
        if spec.get("archived_at") is not None and existing_dispatch is None:
            raise OpError(ErrorCode.CONFLICT, f"resident specialist {specialist_id!r} is archived")
        # Inherit parent charter when project specialist leaves charter blank.
        if not (spec.get("charter") or "").strip() and spec.get("parent_specialist_id"):
            parent = await db_specialists.get_specialist(str(spec["parent_specialist_id"]))
            if parent is not None and (parent.get("charter") or "").strip():
                spec = {**spec, "charter": parent["charter"]}

        frozen_ver = (
            int(existing_dispatch["memory_version_used"])
            if (existing_dispatch is not None and existing_dispatch.get("memory_version_used") is not None)
            else None
        )
        mem = await db_specialists.get_memory(specialist_id)
        if frozen_ver is not None:
            if mem is not None and int(mem["version"]) == frozen_ver:
                return spec, frozen_ver, str(mem.get("rendered_markdown") or "")
            rev = await db_specialists.get_memory_revision(specialist_id, frozen_ver)
            if rev is not None:
                from .specialist_memory_distill import render_module_memory_markdown

                rendered = render_module_memory_markdown(
                    rev.get("sections") or {},
                    version=frozen_ver,
                    display_name=str(spec.get("display_name") or ""),
                )
                return spec, frozen_ver, rendered
            return spec, frozen_ver, str((mem or {}).get("rendered_markdown") or "")
        if mem is not None:
            return spec, int(mem["version"]), str(mem.get("rendered_markdown") or "")
        return spec, None, ""

    async def _maybe_enqueue_specialist_distill(
        self,
        dispatch_row: Mapping[str, Any],
        *,
        outcome: str,
        interrupted: bool,
        summary: str,
    ) -> bool:
        """Enqueue post-turn module memory distillation when a resident specialist completes meaningful work."""
        if self._memory_distill is None or outcome != "succeeded" or interrupted:
            return False
        specialist_id = dispatch_row.get("specialist_id")
        if not specialist_id:
            return False
        files = list(dispatch_row.get("files_modified") or ())
        if not summary.strip() and not files:
            return False
        spec = await db_specialists.get_specialist(str(specialist_id))
        if spec is None or spec.get("archived_at") is not None:
            return False
        mode = str(spec.get("memory_distill_mode") or "off")
        if mode == "off":
            return False
        mem = await db_specialists.get_memory(str(specialist_id))
        prev_sections = dict(mem["sections"]) if mem is not None else {}
        base_version = int(mem["version"]) if mem is not None else 0
        work_dir = str(dispatch_row.get("work_dir") or "")
        diff_stat = await asyncio.to_thread(_git_diff_stat, work_dir) if work_dir else ""
        from .specialist_memory_distill import DistillInput, DistillJob

        did = str(dispatch_row["id"])
        turn_no = int(dispatch_row.get("turn_count") or 0)
        dedupe_key = f"{did}:t{turn_no}" if turn_no > 0 else did
        job = DistillJob(
            specialist_id=str(specialist_id),
            mode=mode,
            base_version=base_version,
            display_name=str(spec.get("display_name") or ""),
            dispatch_id=dedupe_key,
            input_payload=DistillInput(
                specialist_id=str(specialist_id),
                previous_sections=prev_sections,
                display_name=str(spec.get("display_name") or ""),
                spec=str(dispatch_row.get("spec") or ""),
                last_summary=summary,
                files_modified=files,
                diff_stat=diff_stat,
                work_dir=work_dir or None,
                source_dispatch_id=did,
                source_task_id=str(dispatch_row["task_id"]) if dispatch_row.get("task_id") else None,
                project_id=str(dispatch_row["project_id"]) if dispatch_row.get("project_id") else spec.get("project_id"),
            ),
        )
        return bool(self._memory_distill.enqueue(job))

    # --- Task bootstrapping & review settings ---

    async def effective_review_enabled(self, task_id: str) -> bool:
        task = await db_live_workers.get_task_coordinator(task_id)
        glob = await global_review_enabled()
        return resolve_effective_review_enabled(task.get("review_enabled") if task else None, glob)

    async def _ensure_employee_task(
        self,
        *,
        task_id: str | None,
        manager_id: str,
        title: str | None,
        project: str | None,
        work_dir: str | None,
        coordinator_session_key: str | None,
    ) -> dict[str, Any]:
        if task_id:
            if TASK_THREAD.fullmatch(task_id) is None:
                raise OpError(ErrorCode.INVALID, f"invalid task_id {task_id!r}")
            existing = await db_tasks.get_task(task_id)
            if existing is None:
                raise OpError(ErrorCode.NOT_FOUND, f"task {task_id!r} not found")
            coord_key = coordinator_session_key or existing.get("coordinator_session_key") or task_key(task_id).text
            if existing.get("coordinator_mode") != "employee" or not existing.get("coordinator_session_key"):
                await db_live_workers.set_task_coordinator(
                    task_id,
                    coordinator_mode="employee",
                    coordinator_session_key=coord_key,
                )
            if existing.get("status") in (db_tasks.READY, db_tasks.DRAFT, "pending"):
                await db_tasks.update_task_status(task_id, "executing", notify=False)
            refreshed = await db_tasks.get_task(task_id)
            assert refreshed is not None
            return refreshed

        resolved_project = await self._resolve_or_create_project(project=project, work_dir=work_dir)
        new_task_id = f"task-{uuid.uuid4().hex[:10]}"
        coord_key = coordinator_session_key or task_key(new_task_id).text
        effective_work_dir = work_dir or resolved_project.get("work_dir") or str(self._runtime_root)
        if not await asyncio.to_thread(_is_existing_dir, effective_work_dir):
            raise OpError(ErrorCode.INVALID_PATH, f"work_dir does not exist: {effective_work_dir}")
        task_title = (title or "Live employee task").strip()[:160]
        await db_tasks.create_task(
            task_id=new_task_id,
            project_id=str(resolved_project["id"]),
            requirement=task_title,
            work_dir=effective_work_dir,
            status="executing",
            title=task_title,
            manager_id=manager_id,
        )
        await db_live_workers.set_task_coordinator(
            new_task_id,
            coordinator_mode="employee",
            coordinator_session_key=coord_key,
        )
        created = await db_tasks.get_task(new_task_id)
        assert created is not None
        return created

    async def _resolve_or_create_project(self, *, project: str | None, work_dir: str | None) -> dict[str, Any]:
        if project:
            by_id = await db_projects.get_project(project)
            if by_id is not None:
                return by_id
            for row in await db_projects.list_projects():
                if row.get("name") == project:
                    return row
            raise OpError(ErrorCode.NOT_FOUND, f"project {project!r} not found")
        projects = await db_projects.list_projects()
        if work_dir:
            for row in projects:
                if row.get("work_dir") == work_dir:
                    return row
        if projects:
            return projects[0]
        effective_dir = work_dir or str(self._runtime_root)
        return await db_projects.create_project(name="default", work_dir=effective_dir)

    # --- Core Pool Operations ---

    async def start_workers(
        self,
        *,
        task_id: str | None = None,
        manager_id: str = DEFAULT_MANAGER_ID,
        title: str | None = None,
        project: str | None = None,
        work_dir: str | None = None,
        workers: Sequence[Mapping[str, Any]],
        coordinator_session_key: str | None = None,
        review_enabled: bool | None = None,
    ) -> dict[str, Any]:
        if not workers:
            raise OpError(ErrorCode.INVALID, "workers must contain at least one worker spec")
        start_token = self._begin_starting_op("start live workers")
        try:
            return await self._start_workers_impl(
                task_id=task_id,
                manager_id=manager_id,
                title=title,
                project=project,
                work_dir=work_dir,
                workers=workers,
                coordinator_session_key=coordinator_session_key,
                review_enabled=review_enabled,
            )
        finally:
            self._end_starting_op(start_token)

    async def _start_workers_impl(
        self,
        *,
        task_id: str | None = None,
        manager_id: str = DEFAULT_MANAGER_ID,
        title: str | None = None,
        project: str | None = None,
        work_dir: str | None = None,
        workers: Sequence[Mapping[str, Any]],
        coordinator_session_key: str | None = None,
        review_enabled: bool | None = None,
    ) -> dict[str, Any]:
        if work_dir is not None and not await asyncio.to_thread(_is_existing_dir, work_dir):
            raise OpError(ErrorCode.INVALID_PATH, f"work_dir does not exist: {work_dir}")
        task = await self._ensure_employee_task(
            task_id=task_id,
            manager_id=manager_id,
            title=title,
            project=project,
            work_dir=work_dir,
            coordinator_session_key=coordinator_session_key,
        )
        tid = str(task["id"])
        raw_run_no = task.get("run_no")
        if raw_run_no is not None:
            self.on_task_started(tid, run_no=int(raw_run_no))
        coord_key = str(task.get("coordinator_session_key") or task_key(tid).text)
        task_work_dir = work_dir or str(task.get("work_dir") or self._runtime_root)
        if not await asyncio.to_thread(_is_existing_dir, task_work_dir):
            raise OpError(ErrorCode.INVALID_PATH, f"work_dir does not exist: {task_work_dir}")

        if review_enabled is not None:
            await db_live_workers.set_task_review_enabled(tid, bool(review_enabled))
            task = {**task, "review_enabled": bool(review_enabled)}
        glob_rev = await global_review_enabled()
        eff_review = resolve_effective_review_enabled(task.get("review_enabled"), glob_rev)

        existing_rows = await db_live_workers.list_dispatches(task_id=tid)
        existing_by_seat = {str(r["seat_key"]): r for r in existing_rows}

        normalized_specs: list[dict[str, Any]] = []
        seen_seats: set[str] = set()
        for idx, raw in enumerate(workers):
            fresh_session = bool(raw.get("fresh_session", False))
            raw_specialist_id = str(raw.get("specialist_id") or "").strip() or None
            spec_row: dict[str, Any] | None = None
            if raw_specialist_id is not None:
                spec_row, _, _ = await self._resolve_specialist_payload(raw_specialist_id)
            raw_seat = str(raw.get("seat_key") or "").strip()
            existing_seat = existing_by_seat.get(raw_seat) if raw_seat else None
            raw_role_kind = str(raw.get("role_kind") or "").strip().lower()
            role_kind = (
                raw_role_kind
                or (str(spec_row.get("role_kind") or "").strip().lower() if spec_row else "")
                or (str(existing_seat.get("role_kind") or "").strip().lower() if existing_seat else "")
                or "work"
            )
            if role_kind not in ("work", "review"):
                raise OpError(ErrorCode.INVALID, f"workers[{idx}].role_kind must be 'work' or 'review'")
            raw_role_key = str(raw.get("role_key") or "").strip()
            role_key = (
                raw_role_key
                or (str(spec_row.get("role_key") or "").strip() if spec_row else "")
                or (str(existing_seat.get("role_key") or "").strip() if existing_seat else "")
                or ("reviewer" if role_kind == "review" else "worker")
            ) or "worker"
            raw_name = str(raw.get("name") or "").strip()
            if raw_seat:
                seat_key = validate_seat_key(raw_seat)
            elif raw_name:
                derived = raw_name if "@" in raw_name else f"{role_key}@{raw_name}"
                seat_key = validate_seat_key(derived)
            elif spec_row is not None:
                seat_key = validate_seat_key(str(spec_row["slug"]))
            else:
                seat_key = validate_seat_key(f"{role_key}@live-{idx + 1}")
            if seat_key in seen_seats:
                raise OpError(ErrorCode.CONFLICT, f"duplicate seat_key {seat_key!r} in start_workers batch")
            seen_seats.add(seat_key)
            if existing_seat is None:
                existing_seat = existing_by_seat.get(seat_key)
            spec_text = str(raw.get("spec") or "").strip()
            if not spec_text:
                raise OpError(ErrorCode.INVALID, f"workers[{idx}].spec must be non-empty")
            raw_wt_mode = str(raw.get("worktree_mode") or "").strip().lower()
            worktree_mode = (
                raw_wt_mode
                or (str(spec_row.get("worktree_mode") or "").strip().lower() if spec_row else "")
                or (str(existing_seat.get("worktree_mode") or "").strip().lower() if existing_seat else "")
                or "shared"
            )
            if worktree_mode not in ("shared", "worktree"):
                raise OpError(ErrorCode.INVALID, f"workers[{idx}].worktree_mode must be 'shared' or 'worktree'")
            review_mode = str(raw.get("review_mode") or "async").strip().lower()
            if review_mode not in ("async", "on_demand"):
                raise OpError(ErrorCode.INVALID, f"workers[{idx}].review_mode must be 'async' or 'on_demand'")
            raw_owned = raw.get("owned_paths")
            if raw_owned is None and spec_row is not None:
                raw_owned = spec_row.get("owned_paths") or ()
            owned_paths = [_normalize_owned_path(p) for p in (raw_owned or ()) if str(p).strip()]
            seat_base_dir = str(raw.get("work_dir") or task_work_dir)
            if not await asyncio.to_thread(_is_existing_dir, seat_base_dir):
                raise OpError(ErrorCode.INVALID_PATH, f"workers[{idx}].work_dir does not exist: {seat_base_dir}")
            eff_charter = str(raw.get("role_charter") or "").strip() or (
                str(spec_row.get("charter") or "").strip() if spec_row else ""
            )
            eff_profile = (
                str(raw["profile_id"]).strip()
                if raw.get("profile_id")
                else (str(spec_row["profile_id"]).strip() if (spec_row and spec_row.get("profile_id")) else None)
            )
            eff_title = str(
                raw.get("title")
                or raw_name
                or (spec_row.get("display_name") if spec_row else "")
                or seat_key
            ).strip()
            normalized_specs.append({
                "seat_key": seat_key,
                "specialist_id": raw_specialist_id or (
                    str(existing_seat["specialist_id"])
                    if (existing_seat and existing_seat.get("specialist_id"))
                    else None
                ),
                "role_kind": role_kind,
                "role_key": role_key,
                "role_charter": eff_charter,
                "title": eff_title,
                "spec": spec_text,
                "profile_id": eff_profile,
                "allow_smart_routing": bool(raw.get("allow_smart_routing", False)),
                "worktree_mode": worktree_mode,
                "work_dir": seat_base_dir,
                "owned_paths": owned_paths,
                "keep_open": bool(raw.get("keep_open", False)),
                "review_mode": review_mode,
                "reuse_existing": bool(raw.get("reuse_existing", True)),
                "fresh_session": fresh_session,
            })

        # Enforce shared owned_paths mutual exclusion across all concurrent shared work seats in this task.
        concurrent_shared: dict[str, Sequence[str]] = {}
        for row in existing_rows:
            if row["role_kind"] == "work" and row["worktree_mode"] == "shared" and row["state"] in ("starting", "working", "idle"):
                concurrent_shared[str(row["seat_key"])] = list(row.get("owned_paths") or ())
        for item in normalized_specs:
            if item["role_kind"] == "work" and item["worktree_mode"] == "shared":
                prev = existing_by_seat.get(item["seat_key"])
                eff_paths = item["owned_paths"] or (list(prev.get("owned_paths") or ()) if prev else [])
                item["owned_paths"] = eff_paths
                concurrent_shared[item["seat_key"]] = eff_paths
        _check_shared_owned_paths(list(concurrent_shared.items()))

        # Cross-task / direct-chat global owned_paths exclusion: automatically isolate into a dedicated git worktree
        # when another active writable shared dispatch occupies overlapping paths in the same repository.
        for item in normalized_specs:
            if item["role_kind"] != "work" or item["worktree_mode"] != "shared":
                continue
            prev = existing_by_seat.get(item["seat_key"])
            exclude_did = str(prev["id"]) if prev is not None else None
            if await self._has_cross_task_owned_path_conflict(
                base_work_dir=str(item["work_dir"]),
                owned_paths=item["owned_paths"],
                exclude_task_id=tid,
                exclude_dispatch_id=exclude_did,
            ):
                if await asyncio.to_thread(_is_git_repo, str(item["work_dir"])):
                    logger.info(
                        "task %s seat %s: overlapping owned_paths with active cross-task/direct-chat dispatch; "
                        "auto-isolating into dedicated git worktree",
                        tid,
                        item["seat_key"],
                    )
                    item["worktree_mode"] = "worktree"
                else:
                    raise OpError(
                        ErrorCode.CONFLICT,
                        f"work seat {item['seat_key']!r} overlaps an active cross-task or direct-chat dispatch "
                        f"in non-git directory {item['work_dir']!r}",
                    )

        # Build concise First-User-Prompt team roster across existing + batch seats (KV-Cache safe).
        roster_entries: list[dict[str, Any]] = []
        roster_seen: set[str] = set()
        for item in normalized_specs:
            roster_entries.append({
                "seat_key": item["seat_key"],
                "role_kind": item["role_kind"],
                "owned_paths": item["owned_paths"],
                "title": item["title"],
                "role_charter": item["role_charter"],
            })
            roster_seen.add(item["seat_key"])
        for row in existing_rows:
            skey = str(row["seat_key"])
            if skey not in roster_seen and row.get("state") in ("starting", "working", "idle"):
                roster_entries.append({
                    "seat_key": skey,
                    "role_kind": row["role_kind"],
                    "owned_paths": list(row.get("owned_paths") or ()),
                    "title": row.get("title") or skey,
                    "role_charter": row.get("role_charter") or "",
                })
                roster_seen.add(skey)
        has_review_seat = any(item["role_kind"] == "review" for item in normalized_specs) or any(
            r["role_kind"] == "review" and r["state"] in ("starting", "working", "idle") for r in existing_rows
        )
        if eff_review and not has_review_seat and "reviewer@review" not in roster_seen:
            roster_entries.append({
                "seat_key": "reviewer@review",
                "role_kind": "review",
                "owned_paths": [],
                "title": "Peer Critic Reviewer",
                "role_charter": "Read-only Peer Critic inside the single Task Room.",
            })

        with contextlib.suppress(Exception):
            await db_live_workers.mark_first_worker_started(tid)

        from ..db import activity as db_activity

        results: list[dict[str, Any]] = []
        for item in normalized_specs:
            roster_prefix = _render_team_roster(tid, roster_entries, current_seat=item["seat_key"])
            row, reused = await self._start_or_reuse_seat(
                task=task,
                manager_id=manager_id,
                coordinator_session_key=coord_key,
                item=item,
                existing=existing_by_seat.get(item["seat_key"]),
                roster_prefix=roster_prefix,
            )
            self.clear_coordinator_retry(tid)
            seat_label = str(item["seat_key"])
            title_label = str(item.get("title") or "").strip() or str(item.get("spec") or "").strip()[:120] or seat_label
            await self._record_task_activity(
                tid,
                worker=f"@{seat_label}",
                kind="phase",
                category=db_activity.ActivityCategory.PROGRESS,
                summary=f"Worker @{seat_label} dispatched: {title_label}"[:500],
                metadata={"dispatch_id": str(row["id"]), "seat_key": seat_label, "reused": reused},
            )
            results.append(serialize_worker(row, reused=reused, live_handle=self._handles.get(str(row["id"]))))

        if results:
            await self._advance_task_phase(tid, "working", only_from=("pending", "coordinating"))
            seat_names = ", ".join(f"@{w['seat_key']}" for w in results)
            await self._append_task_progress(
                tid,
                now=f"Workers running: {seat_names}",
                next_step="Await worker updates and verification",
            )

        if eff_review and not has_review_seat:
            rev_row = await self._ensure_shadow_reviewer(
                task=task,
                manager_id=manager_id,
                coordinator_session_key=coord_key,
                work_dir=task_work_dir,
            )
            results.append(serialize_worker(rev_row, reused=False, live_handle=self._handles.get(str(rev_row["id"]))))

        return {
            "task_id": tid,
            "coordinator_session_key": coord_key,
            "workers": results,
        }

    async def _ensure_shadow_reviewer(
        self,
        *,
        task: Mapping[str, Any],
        manager_id: str,
        coordinator_session_key: str,
        work_dir: str,
        trigger_diff_review: bool = False,
    ) -> dict[str, Any]:
        tid = str(task["id"])
        existing_reviewers = await db_live_workers.list_dispatches(task_id=tid, role_kind="review")
        active = next((r for r in existing_reviewers if r["state"] in ("starting", "working", "idle")), None)
        if active is not None:
            if trigger_diff_review:
                self._maybe_schedule_async_review_for_task(tid)
            return active

        seat_key = "reviewer@review"
        existing = await db_live_workers.get_dispatch_by_seat(tid, seat_key)
        dispatch_id = str(existing["id"]) if existing is not None else f"lw-{uuid.uuid4().hex[:12]}"
        mcp_tools = ("looper_room_roster", "looper_room_post", "looper_room_inbox", "looper_room_read", "looper_worker_done")
        charter = "Read-only asynchronous shadow reviewer monitoring incremental git diffs."
        sig = compute_prompt_signature(
            role_kind="review",
            role_key="reviewer",
            role_charter=charter,
            owned_paths=(),
            worktree_mode="shared",
            mcp_tool_names=mcp_tools,
        )
        run_id = f"live-{dispatch_id}"
        mcp_token: str | None = None
        if self._room_ops is not None:
            seat = Seat(
                key=seat_key,
                role="reviewer",
                kind=MemberKind.REVIEW,
                step_key=seat_key,
                run=run_id,
                work_dir=work_dir,
            )
            mcp_token = self._room_ops.issue(
                tid,
                seat,
                room=True,
                mode=RoomInput.PUSHED,
                live_worker=True,
            )
        resume_sid = (
            str(existing["provider_session_id"])
            if (existing is not None and existing.get("provider_session_id") and existing.get("prompt_signature") == sig)
            else None
        )
        prompt_file = await asyncio.to_thread(
            self._write_frozen_prompt,
            task_id=tid,
            seat_key=seat_key,
            role_kind="review",
            role_key="reviewer",
            role_charter=charter,
            owned_paths=(),
            worktree_mode="shared",
            overwrite=not bool(resume_sid),
            dispatch_id=dispatch_id,
        )
        session = await self._build_session(
            WorkerSessionSpec(
                dispatch_id=dispatch_id,
                task_id=tid,
                seat_key=seat_key,
                role_kind="review",
                role_key="reviewer",
                work_dir=work_dir,
                prompt_file=prompt_file,
                prompt_signature=sig,
                profile_id=existing.get("profile_id") if existing else None,
                project_id=str(task.get("project_id") or "") or None,
                resume_session_id=resume_sid,
                mcp_token=mcp_token,
                routing_text=charter[:1000] or None,
                routing_is_readonly=True,
                allow_smart_routing=bool(existing.get("allow_smart_routing", False)) if existing else False,
            )
        )
        registered = False
        try:
            ttl = self._idle_ttl_override if self._idle_ttl_override is not None else await default_idle_ttl_seconds()
            idle_expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)
            row = await db_live_workers.upsert_dispatch({
                "id": dispatch_id,
                "task_id": tid,
                "manager_id": manager_id,
                "coordinator_session_key": coordinator_session_key,
                "seat_key": seat_key,
                "role_kind": "review",
                "role_key": "reviewer",
                "role_charter": charter,
                "title": "Async Reviewer",
                "spec": "Standby read-only async shadow reviewer.",
                "profile_id": existing.get("profile_id") if existing else None,
                "worktree_mode": "shared",
                "work_dir": work_dir,
                "owned_paths": [],
                "state": "idle",
                "keep_open": False,
                "transport_mode": session.transport_mode,
                "prompt_signature": sig,
                "provider_session_id": resume_sid,
                "runtime_type": session.runtime_type,
                "turn_count": int(existing.get("turn_count") or 0) if existing else 0,
                "cached_input_tokens": int(existing.get("cached_input_tokens") or 0) if existing else 0,
                "total_input_tokens": int(existing.get("total_input_tokens") or 0) if existing else 0,
                "last_outcome": existing.get("last_outcome") if existing else None,
                "last_summary": existing.get("last_summary") if existing else None,
                "files_modified": [],
                "review_mode": "async",
                "review_verdict": "pending",
                "last_reviewed_sha": existing.get("last_reviewed_sha") if existing else None,
                "fast_fix_rounds": 0,
                "idle_expires_at": idle_expires_at,
                "ended_at": None,
                "lease_owner": self._instance_id,
            })
            initial_rev_seq = await self._safe_max_event_seq(dispatch_id)
            task_run_no = int(task["run_no"]) if task.get("run_no") is not None else self._task_run_nos.get(tid)
            handle = _LiveHandle(
                dispatch_id=dispatch_id,
                task_id=tid,
                manager_id=manager_id,
                seat_key=seat_key,
                role_kind="review",
                role_key="reviewer",
                session=session,
                prompt_signature=sig,
                run_id=run_id,
                work_dir=work_dir,
                role_charter=charter,
                owned_paths=[],
                keep_open=False,
                state="idle",
                generation=self._alloc_handle_generation(),
                task_run_no=task_run_no,
                last_idle_at=self._clock(),
                idle_expires_at=idle_expires_at,
                event_seq=initial_rev_seq,
                persist_event_cb=self._schedule_persist_event,
                launch_settings=getattr(session, "_looper_launch_settings", None),
                launch=getattr(session, "_looper_launch", None),
            )
            handle.append_event("standby", "Async shadow reviewer ready")
            self._handles[dispatch_id] = handle
            self._by_seat[(tid, seat_key)] = dispatch_id
            registered = True
        except BaseException:
            if not registered:
                await self._cleanup_unregistered_session(session, dispatch_id=dispatch_id, run_id=run_id)
            raise
        self._publish_state(row, reused=bool(resume_sid))
        if trigger_diff_review:
            self._maybe_schedule_async_review_for_task(tid)
        return row

    def _maybe_schedule_async_review_for_task(self, task_id: str) -> None:
        expected_gen = self._review_generation.get(task_id, 0)

        async def _trigger() -> None:
            work_rows = await db_live_workers.list_dispatches(task_id=task_id, role_kind="work")
            latest = next((w for w in reversed(work_rows) if w.get("files_modified") or w.get("turn_count")), None)
            if latest is not None:
                await self._dispatch_async_review_if_configured(
                    task_id,
                    str(latest["id"]),
                    expected_gen=expected_gen,
                )

        task = asyncio.create_task(_trigger(), name=f"live-async-review-toggle:{task_id}")
        bucket = self._review_tasks.setdefault(task_id, set())
        bucket.add(task)
        task.add_done_callback(lambda t: bucket.discard(t))

    async def set_review(
        self,
        *,
        enabled: bool,
        task_id: str | None = None,
        apply_globally: bool = False,
    ) -> dict[str, Any]:
        """Toggle async live reviewer On/Off per-task and/or globally at any time."""
        want = bool(enabled)
        if apply_globally or task_id is None:
            await db_system_settings.put_settings({REVIEW_ENABLED_KEY: "true" if want else "false"})

        glob_val = await global_review_enabled()
        reviewer_dispatch_id: str | None = None
        task_override: bool | None = None

        if task_id is not None:
            task = await db_live_workers.get_task_coordinator(task_id)
            if task is None:
                raise OpError(ErrorCode.NOT_FOUND, f"task {task_id!r} not found")
            await db_live_workers.set_task_review_enabled(task_id, want)
            task_override = want
            if not want:
                # Bump review generation and cancel any in-flight async review scheduling tasks first
                # so they cannot resurrect a reviewer.
                self._review_generation[task_id] = self._review_generation.get(task_id, 0) + 1
                in_flight = self._review_tasks.pop(task_id, set())
                for bg in list(in_flight):
                    if not bg.done():
                        bg.cancel()
                if in_flight:
                    await asyncio.gather(*in_flight, return_exceptions=True)
                reviewers = await db_live_workers.list_dispatches(
                    task_id=task_id,
                    role_kind="review",
                    states=("starting", "working", "idle", "stopping"),
                )
                for rev in reviewers:
                    await self._release_handle(str(rev["id"]), persist=True)
                self._signal_review_event(task_id)
            else:
                # Lazy provisioning: only eagerly attach shadow reviewer if work dispatches exist on this task.
                work_dispatches = await db_live_workers.list_dispatches(task_id=task_id, role_kind="work")
                if work_dispatches:
                    coord_key = str(task.get("coordinator_session_key") or task_key(task_id).text)
                    rev_row = await self._ensure_shadow_reviewer(
                        task=task,
                        manager_id=str(task.get("manager_id") or DEFAULT_MANAGER_ID),
                        coordinator_session_key=coord_key,
                        work_dir=str(task.get("work_dir") or self._runtime_root),
                        trigger_diff_review=True,
                    )
                    reviewer_dispatch_id = str(rev_row["id"])

        eff = resolve_effective_review_enabled(task_override, glob_val)
        self._publish_state(
            task_id=task_id or "*",
            dispatch_id=reviewer_dispatch_id,
            state="review_toggled",
            review_enabled=eff,
        )
        return {
            "task_id": task_id,
            "review_enabled": eff,
            "global_review_enabled": glob_val,
            "task_review_override": task_override,
            "reviewer_dispatch_id": reviewer_dispatch_id,
        }

    async def _start_or_reuse_seat(
        self,
        *,
        task: Mapping[str, Any],
        manager_id: str,
        coordinator_session_key: str,
        item: Mapping[str, Any],
        existing: Mapping[str, Any] | None,
        roster_prefix: str = "",
        chat_sink: Any = None,
        message_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        start_token = self._begin_starting_op("start live worker seat")
        try:
            tid = str(task["id"])
            seat_key = str(item["seat_key"])
            async with self._seat_lock(tid, seat_key):
                return await self._start_or_reuse_seat_locked(
                    task=task,
                    manager_id=manager_id,
                    coordinator_session_key=coordinator_session_key,
                    item=item,
                    existing=existing,
                    roster_prefix=roster_prefix,
                    chat_sink=chat_sink,
                    message_id=message_id,
                )
        finally:
            self._end_starting_op(start_token)

    async def _start_or_reuse_seat_locked(
        self,
        *,
        task: Mapping[str, Any],
        manager_id: str,
        coordinator_session_key: str,
        item: Mapping[str, Any],
        existing: Mapping[str, Any] | None,
        roster_prefix: str = "",
        chat_sink: Any = None,
        message_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        tid = str(task["id"])
        seat_key = str(item["seat_key"])
        task_run_no = int(task["run_no"]) if task.get("run_no") is not None else self._task_run_nos.get(tid)
        if task.get("run_no") is not None:
            self._record_task_run_no(tid, int(task["run_no"]))
        fresh_session = bool(item["fresh_session"])
        reuse_existing = bool(item["reuse_existing"]) and not fresh_session
        project_id = str(task.get("project_id") or "") or None
        specialist_id = item.get("specialist_id") or (
            str(existing["specialist_id"]) if (existing and existing.get("specialist_id") and reuse_existing) else None
        )
        memory_version_used: int | None = None
        memory_markdown = ""
        if specialist_id:
            spec_row, memory_version_used, memory_markdown = await self._resolve_specialist_payload(
                specialist_id,
                existing_dispatch=existing if reuse_existing else None,
            )
            exclude_did = str(existing["id"]) if (existing is not None and reuse_existing) else None
            active_count = await db_specialists.count_active_dispatches(
                specialist_id, exclude_dispatch_id=exclude_did,
            )
            max_conc = int(spec_row.get("max_concurrency") or 2)
            if active_count >= max_conc:
                raise OpError(
                    ErrorCode.CONFLICT,
                    f"resident specialist {specialist_id!r} reached max_concurrency ({max_conc})",
                )

        # Load project knowledge; keep launch knowledge_sha256 frozen in prompt_signature so mid-task
        # edits never break provider_session_id resume, while delivering updates via <context_update> ride-along.
        proj_knowledge = await self._load_project_knowledge(project_id, str(item["work_dir"]))
        latest_knowledge_sha = proj_knowledge.sha256
        if existing is not None and reuse_existing and existing.get("knowledge_sha256") is not None:
            knowledge_sha256: str | None = str(existing["knowledge_sha256"]) or None
        else:
            knowledge_sha256 = latest_knowledge_sha

        latest_memory_ver: int | None = memory_version_used
        latest_memory_md: str = memory_markdown
        if specialist_id and existing is not None and reuse_existing:
            try:
                latest_mem = await db_specialists.get_memory(specialist_id)
                if latest_mem is not None:
                    latest_memory_ver = int(latest_mem["version"])
                    latest_memory_md = str(latest_mem.get("rendered_markdown") or "")
            except Exception:
                pass

        vault_cfg = await self._resolve_worker_vault(project_id, str(item["role_kind"]))
        vault_section = ""
        vault_tools: tuple[str, ...] = ()
        if vault_cfg is not None:
            from .ops import vault as ops_vault

            vault_tools = tuple(t.name for t in ops_vault.tools_for(vault_cfg))
            vault_section = ops_vault.run_section(vault_cfg)

        base_mcp_tools = (
            ("looper_room_roster", "looper_room_post", "looper_room_inbox", "looper_room_read", "looper_room_watch", "looper_worker_done")
            if item["role_kind"] == "work"
            else ("looper_room_roster", "looper_room_post", "looper_room_inbox", "looper_room_read", "looper_worker_done")
        )
        mcp_tools = (*base_mcp_tools, *vault_tools)
        effective_charter = str(item["role_charter"] or ("" if fresh_session else (existing.get("role_charter") if existing else "") or ""))
        sig = compute_prompt_signature(
            role_kind=item["role_kind"],
            role_key=item["role_key"],
            role_charter=effective_charter,
            owned_paths=item["owned_paths"],
            worktree_mode=item["worktree_mode"],
            mcp_tool_names=mcp_tools,
            specialist_id=specialist_id,
            memory_version_used=memory_version_used,
            knowledge_sha256=knowledge_sha256,
        )

        # Case 1: Live in-memory handle exists and caller wants reuse (with matching invariant skeleton).
        existing_id = self._by_seat.get((tid, seat_key))
        handle = self._handles.get(existing_id) if existing_id else None
        if handle is not None and reuse_existing and handle.prompt_signature == sig:
            async with handle.lock:
                prev_charter = handle.role_charter or str((existing or {}).get("role_charter") or "")
                prev_paths = list(handle.owned_paths or (existing or {}).get("owned_paths") or ())
                new_charter = str(item["role_charter"] or "").strip() or prev_charter
                new_paths = list(item["owned_paths"]) if item["owned_paths"] else prev_paths
                delta_prefix = _assignment_update_prefix(
                    prev_charter=prev_charter,
                    new_charter=new_charter,
                    prev_paths=prev_paths,
                    new_paths=new_paths,
                )
                ctx_update, ctx_patch = self._build_worker_context_update(
                    handle.context_receipts,
                    prev_knowledge_sha=handle.knowledge_sha256,
                    latest_knowledge_sha=latest_knowledge_sha,
                    latest_knowledge_section=proj_knowledge.prompt_section,
                    prev_memory_ver=handle.memory_version_used,
                    latest_memory_ver=latest_memory_ver,
                    latest_memory_markdown=latest_memory_md,
                )
                pb_block, pb_versions = await self._matched_playbooks_for_worker(
                    manager_id,
                    f"{item['role_key']}\n{new_charter}\n{item['spec']}",
                    handle.context_receipts.get("playbooks"),
                )
                if pb_versions:
                    prior_pb = dict(handle.context_receipts.get("playbooks") or {})
                    prior_pb.update(pb_versions)
                    ctx_patch["playbooks"] = prior_pb
                if ctx_patch:
                    handle.pending_receipt_patch.update(ctx_patch)
                turn_parts = [p for p in (delta_prefix, ctx_update, pb_block, str(item["spec"])) if p]
                turn_prompt = "\n\n".join(turn_parts)
                if handle.state == "idle" and self._handles.get(handle.dispatch_id) is handle:
                    updated = await db_live_workers.update_dispatch(
                        handle.dispatch_id,
                        {
                            "spec": item["spec"],
                            "role_charter": new_charter,
                            "owned_paths": new_paths,
                            "state": "working",
                            "idle_expires_at": None,
                            "keep_open": item["keep_open"],
                            "lease_owner": self._instance_id,
                        },
                    )
                    handle.role_charter = new_charter
                    handle.owned_paths = new_paths
                    handle.keep_open = bool(item["keep_open"])
                    if task_run_no is not None:
                        handle.task_run_no = task_run_no
                    turn_item = _QueuedTurn(
                        prompt=turn_prompt,
                        message_id=message_id,
                        sinks=[chat_sink] if chat_sink is not None else [],
                    )
                    launched = self._launch_turn_locked(handle, turn_item)
                    if not launched and chat_sink is not None:
                        await self._finalize_sinks([chat_sink], "", "released")
                    row_out = updated or dict(existing or {})
                    if launched:
                        self._publish_state(row_out, reused=True)
                    return row_out, True
                if self._is_driver_alive(handle):
                    handle.role_charter = new_charter
                    handle.owned_paths = new_paths
                    handle.keep_open = bool(item["keep_open"])
                    if task_run_no is not None:
                        handle.task_run_no = task_run_no
                    steered = False
                    if handle.session.can_steer:
                        res = await handle.session.steer(turn_prompt)
                        if res is DeliveryResult.ACCEPTED:
                            steered = True
                            if chat_sink is not None and handle.active_turn is not None:
                                handle.active_turn.sinks.append(chat_sink)
                            handle.append_event("steer", turn_prompt, {"source": "start_workers_reuse"})
                            self._publish_delta(
                                task_id=tid,
                                dispatch_id=handle.dispatch_id,
                                seat_key=seat_key,
                                kind="steer",
                                text=turn_prompt,
                                meta={"source": "start_workers_reuse"},
                            )
                    if not steered:
                        handle.pending_prompts.append(
                            _QueuedTurn(
                                prompt=turn_prompt,
                                message_id=message_id,
                                sinks=[chat_sink] if chat_sink is not None else [],
                            )
                        )
                    updated = await db_live_workers.update_dispatch(
                        handle.dispatch_id,
                        {
                            "spec": item["spec"],
                            "role_charter": new_charter,
                            "owned_paths": new_paths,
                            "keep_open": item["keep_open"],
                            "lease_owner": self._instance_id,
                        },
                    )
                    row_out = updated or dict(existing or {})
                    self._publish_state(row_out, reused=True)
                    return row_out, True

        if handle is not None:
            await self._release_handle(handle.dispatch_id, persist=True)

        # Case 2: Released row exists with matching invariant prompt_signature & provider_session_id -> resume!
        resume_session_id: str | None = None
        reused = False
        delta_prefix = ""
        effective_paths = list(item["owned_paths"])
        dispatch_id = str(existing["id"]) if existing is not None else f"lw-{uuid.uuid4().hex[:12]}"
        if (
            existing is not None
            and reuse_existing
            and existing.get("provider_session_id")
            and (not existing.get("prompt_signature") or existing.get("prompt_signature") == sig)
        ):
            resume_session_id = str(existing["provider_session_id"])
            sig = str(existing.get("prompt_signature") or sig)
            reused = True
            prev_charter = str(existing.get("role_charter") or "")
            prev_paths = list(existing.get("owned_paths") or ())
            effective_paths = list(item["owned_paths"]) if item["owned_paths"] else prev_paths
            delta_prefix = _assignment_update_prefix(
                prev_charter=prev_charter,
                new_charter=effective_charter,
                prev_paths=prev_paths,
                new_paths=effective_paths,
            )

        # Provision isolated git worktree if worktree_mode == 'worktree'.
        base_work_dir = str(item["work_dir"])
        effective_work_dir = base_work_dir
        workspace_id: str | None = None
        if item["worktree_mode"] == "worktree":
            wt_dir = self._safe_seat_path(tid, seat_key, "worktree")
            branch = f"looper/live-{tid}-{_safe_slug(seat_key)}"
            await asyncio.to_thread(_git_add_worktree, base_work_dir, wt_dir, branch)
            effective_work_dir = str(wt_dir)
            workspace_id = base_work_dir

        run_id = f"live-{dispatch_id}"
        mcp_token: str | None = None
        if self._room_ops is not None:
            seat = Seat(
                key=seat_key,
                role=str(item["role_key"]),
                kind=MemberKind.REVIEW if item["role_kind"] == "review" else MemberKind.WORK,
                step_key=seat_key,
                run=run_id,
                work_dir=effective_work_dir,
            )
            mcp_token = self._room_ops.issue(
                tid,
                seat,
                room=True,
                vault=vault_cfg,
                mode=RoomInput.PUSHED,
                live_worker=True,
                manager_id=manager_id,
            )

        prompt_file = await asyncio.to_thread(
            self._write_frozen_prompt,
            task_id=tid,
            seat_key=seat_key,
            role_kind=str(item["role_kind"]),
            role_key=str(item["role_key"]),
            role_charter=effective_charter,
            owned_paths=item["owned_paths"],
            worktree_mode=str(item["worktree_mode"]),
            overwrite=fresh_session or not bool(resume_session_id),
            dispatch_id=dispatch_id,
            memory_markdown=memory_markdown,
            knowledge_section=proj_knowledge.prompt_section,
            vault_section=vault_section,
        )
        session_spec = WorkerSessionSpec(
            dispatch_id=dispatch_id,
            task_id=tid,
            seat_key=seat_key,
            role_kind=str(item["role_kind"]),
            role_key=str(item["role_key"]),
            work_dir=effective_work_dir,
            prompt_file=prompt_file,
            prompt_signature=sig,
            profile_id=item["profile_id"],
            project_id=project_id,
            resume_session_id=resume_session_id,
            mcp_token=mcp_token,
            specialist_id=specialist_id,
            memory_version_used=memory_version_used,
            knowledge=proj_knowledge,
            routing_text=str(item.get("spec") or "").strip()[:1000] or None,
            allow_smart_routing=bool(item.get("allow_smart_routing", False)),
        )
        current_task = asyncio.current_task()
        if current_task is not None:
            self._starting_tasks[dispatch_id] = current_task
            self._starting_by_seat[(tid, seat_key)] = dispatch_id

        new_handle: _LiveHandle | None = None
        try:
            session = await self._build_session(session_spec)
            registered = False
            try:
                row = await db_live_workers.upsert_dispatch({
                    "id": dispatch_id,
                    "task_id": tid,
                    "manager_id": manager_id,
                    "coordinator_session_key": coordinator_session_key,
                    "seat_key": seat_key,
                    "role_kind": item["role_kind"],
                    "role_key": item["role_key"],
                    "role_charter": effective_charter,
                    "title": item["title"],
                    "spec": item["spec"],
                    "profile_id": item["profile_id"],
                    "worktree_mode": item["worktree_mode"],
                    "work_dir": effective_work_dir,
                    "workspace_id": workspace_id,
                    "owned_paths": effective_paths,
                    "state": "starting",
                    "keep_open": bool(item["keep_open"]),
                    "transport_mode": session.transport_mode,
                    "prompt_signature": sig,
                    "provider_session_id": resume_session_id or (existing.get("provider_session_id") if (existing and reused) else None),
                    "runtime_type": session.runtime_type,
                    "turn_count": int(existing.get("turn_count") or 0) if (existing and reused) else 0,
                    "cached_input_tokens": int(existing.get("cached_input_tokens") or 0) if (existing and reused) else 0,
                    "total_input_tokens": int(existing.get("total_input_tokens") or 0) if (existing and reused) else 0,
                    "last_outcome": existing.get("last_outcome") if (existing and reused) else None,
                    "last_summary": existing.get("last_summary") if (existing and reused) else None,
                    "files_modified": list(existing.get("files_modified") or ()) if (existing and reused) else [],
                    "review_mode": item["review_mode"],
                    "review_verdict": (
                        existing.get("review_verdict")
                        if (existing and reused)
                        else ("pending" if item["role_kind"] == "review" else None)
                    ),
                    "last_reviewed_sha": existing.get("last_reviewed_sha") if (existing and reused) else None,
                    "fast_fix_rounds": int(existing.get("fast_fix_rounds") or 0) if (existing and reused) else 0,
                    "idle_expires_at": None,
                    "ended_at": None,
                    "specialist_id": specialist_id,
                    "project_id": project_id,
                    "chat_session_id": db_chat.worker_chat_thread(dispatch_id),
                    "memory_version_used": memory_version_used,
                    "knowledge_sha256": knowledge_sha256,
                    "lease_owner": self._instance_id,
                })

                initial_event_seq = await self._safe_max_event_seq(dispatch_id)
                new_handle = _LiveHandle(
                    dispatch_id=dispatch_id,
                    task_id=tid,
                    manager_id=manager_id,
                    seat_key=seat_key,
                    role_kind=str(item["role_kind"]),
                    role_key=str(item["role_key"]),
                    session=session,
                    prompt_signature=sig,
                    run_id=run_id,
                    work_dir=effective_work_dir,
                    dispatch_kind="task",
                    specialist_id=specialist_id,
                    project_id=project_id,
                    chat_session_id=db_chat.worker_chat_thread(dispatch_id),
                    memory_version_used=memory_version_used,
                    knowledge_sha256=knowledge_sha256,
                    base_repo_dir=workspace_id,
                    worktree_mode=str(item["worktree_mode"]),
                    role_charter=effective_charter,
                    owned_paths=list(effective_paths),
                    keep_open=bool(item["keep_open"]),
                    state="starting",
                    generation=self._alloc_handle_generation(),
                    task_run_no=task_run_no,
                    last_idle_at=self._clock(),
                    event_seq=initial_event_seq,
                    starting_task=current_task,
                    persist_event_cb=self._schedule_persist_event,
                    session_spec=session_spec,
                    launch_settings=getattr(session, "_looper_launch_settings", None),
                    launch=getattr(session, "_looper_launch", None),
                    context_receipts=dict((existing or {}).get("context_receipts") or {}) if reused else {},
                    compaction_gen=int((existing or {}).get("compaction_gen") or 0) if reused else 0,
                )
                new_handle.append_event(
                    "resumed" if reused else "started",
                    f"{seat_key} ({session.runtime_type}/{session.transport_mode})",
                    {"reused": reused, "prompt_signature": sig},
                )
                self._fenced_dispatches.pop(dispatch_id, None)
                self._handles[dispatch_id] = new_handle
                self._by_seat[(tid, seat_key)] = dispatch_id
                registered = True
            except BaseException:
                if not registered:
                    await self._cleanup_unregistered_session(session, dispatch_id=dispatch_id, run_id=run_id)
                raise

            self._publish_state(row, reused=reused)
            replacement_catchup = ""
            if (
                existing is not None
                and reuse_existing
                and not reused
                and int(existing.get("turn_count") or 0) > 0
            ):
                from . import session_continuation

                bundle = await session_continuation.build_live_worker_catchup(
                    existing,
                    exclude_latest_prompt=str(item["spec"]),
                    reason="worker prompt or profile changed",
                    runtime_root=self._runtime_root,
                    link_id=f"sig-{uuid.uuid4().hex[:8]}",
                )
                if bundle is not None:
                    replacement_catchup = bundle.prompt
            from . import bot_memory as _bot_memory

            bot_memory_md, bot_memory_ver = await _bot_memory.render_bot_memory_section(
                manager_id,
                project_id=project_id,
                max_chars=2400,
            )
            ctx_update = ""
            ctx_patch: dict[str, Any] = {}
            if reused:
                ctx_update, ctx_patch = self._build_worker_context_update(
                    new_handle.context_receipts,
                    prev_knowledge_sha=knowledge_sha256,
                    latest_knowledge_sha=latest_knowledge_sha,
                    latest_knowledge_section=proj_knowledge.prompt_section,
                    prev_memory_ver=memory_version_used,
                    latest_memory_ver=latest_memory_ver,
                    latest_memory_markdown=latest_memory_md,
                    latest_bot_memory_ver=bot_memory_ver,
                    latest_bot_memory_markdown=bot_memory_md,
                    prev_bot_memory_markdown=new_handle.last_bot_memory_markdown,
                    bot_id=manager_id,
                )
                if "bot_memory_ver" in ctx_patch and bot_memory_md:
                    new_handle.pending_bot_memory_markdown = bot_memory_md
            elif bot_memory_md:
                ctx_update = f"<context_update>\n{bot_memory_md}\n</context_update>"
                if bot_memory_ver > 0:
                    ctx_patch["bot_memory_ver"] = bot_memory_ver
                    new_handle.pending_bot_memory_markdown = bot_memory_md
            pb_block, pb_versions = await self._matched_playbooks_for_worker(
                manager_id,
                f"{item['role_key']}\n{effective_charter}\n{item['spec']}",
                new_handle.context_receipts.get("playbooks"),
            )
            if pb_versions:
                prior_pb = dict(new_handle.context_receipts.get("playbooks") or {})
                prior_pb.update(pb_versions)
                ctx_patch["playbooks"] = prior_pb
            if ctx_patch:
                new_handle.pending_receipt_patch.update(ctx_patch)
            prefixes = [
                p for p in (
                    replacement_catchup,
                    roster_prefix if not reused else "",
                    delta_prefix,
                    ctx_update,
                    pb_block,
                ) if p
            ]
            turn_prompt = "\n\n".join([*prefixes, str(item["spec"])]) if prefixes else str(item["spec"])
            first_turn = _QueuedTurn(
                prompt=turn_prompt,
                message_id=message_id,
                sinks=[chat_sink] if chat_sink is not None else [],
            )
            async with new_handle.lock:
                can_launch = (
                    not new_handle.fenced
                    and new_handle.state not in ("stopping", "released", "failed")
                    and self._handles.get(dispatch_id) is new_handle
                    and self._by_seat.get((tid, seat_key)) == dispatch_id
                )
                if can_launch:
                    with contextlib.suppress(Exception):
                        updated_working = await db_live_workers.update_dispatch(
                            dispatch_id,
                            {"state": "working", "lease_owner": self._instance_id},
                        )
                        if updated_working is not None:
                            row = updated_working
                    launched = self._launch_turn_locked(new_handle, first_turn)
                else:
                    launched = False
            if not launched:
                if chat_sink is not None:
                    await self._finalize_sinks([chat_sink], "", "released")
                return {**row, "state": new_handle.state}, reused
            self._publish_state(row, reused=reused)
            return row, reused
        finally:
            if new_handle is not None and new_handle.starting_task is current_task:
                new_handle.starting_task = None
            if current_task is not None and self._starting_tasks.get(dispatch_id) is current_task:
                self._starting_tasks.pop(dispatch_id, None)
            if self._starting_by_seat.get((tid, seat_key)) == dispatch_id:
                self._starting_by_seat.pop((tid, seat_key), None)

    async def _resolve_worker_vault(self, project_id: str | None, role_kind: str) -> Any:
        if not project_id:
            return None
        try:
            from dataclasses import replace as _dc_replace
            from ..db import projects as db_projects
            from . import vault as vault_mod

            project = await db_projects.get_project(project_id)
            if project is None:
                return None
            cfg = await vault_mod.for_project(project)
            if cfg is None:
                return None
            if role_kind != "work" and (cfg.writable or cfg.generated):
                cfg = _dc_replace(cfg, writable=(), generated=())
            return cfg
        except Exception:
            logger.debug("could not resolve project vault for live worker (project=%s)", project_id, exc_info=True)
            return None

    async def _matched_playbooks_for_worker(
        self,
        manager_id: str | None,
        query_text: str,
        receipted: Any,
    ) -> tuple[str, dict[str, int]]:
        if not manager_id:
            return "", {}
        try:
            from ..db import digital_employee_autonomy as db_de
            from . import playbooks as pb_mod

            async with asyncio.timeout(0.5):
                rows = await db_de.list_playbooks(manager_id, enabled_only=True)
        except Exception:
            return "", {}
        if not rows:
            return "", {}
        matched = pb_mod.select_relevant_playbooks(rows, query_text, max_playbooks=2, max_chars=3000)
        if not matched:
            return "", {}
        receipted_map = receipted if isinstance(receipted, Mapping) else {}
        fresh = [m for m in matched if receipted_map.get(m.playbook.slug) != m.playbook.version]
        if not fresh:
            return "", {}
        rendered = pb_mod.render_playbook_injection(fresh, max_chars=3000)
        if not rendered.strip():
            return "", {}
        return f"<matched_playbooks>\n{rendered.strip()}\n</matched_playbooks>", {
            m.playbook.slug: m.playbook.version for m in fresh
        }

    @staticmethod
    def _build_worker_context_update(
        receipts: Mapping[str, Any],
        *,
        prev_knowledge_sha: str | None,
        latest_knowledge_sha: str | None,
        latest_knowledge_section: str,
        prev_memory_ver: int | None,
        latest_memory_ver: int | None,
        latest_memory_markdown: str,
        latest_bot_memory_ver: int = 0,
        latest_bot_memory_markdown: str = "",
        prev_bot_memory_markdown: str = "",
        bot_id: str = "manager",
    ) -> tuple[str, dict[str, Any]]:
        parts: list[str] = []
        patch: dict[str, Any] = {}
        seen_ksha = receipts.get("knowledge_sha256") or prev_knowledge_sha
        if latest_knowledge_sha and latest_knowledge_sha != seen_ksha and latest_knowledge_section.strip():
            parts.append("### Updated Project Knowledge\n" + latest_knowledge_section.strip()[:2200])
            patch["knowledge_sha256"] = latest_knowledge_sha
        seen_mver = receipts.get("memory_version_used")
        if seen_mver is None:
            seen_mver = prev_memory_ver
        if latest_memory_ver is not None and latest_memory_ver != seen_mver and latest_memory_markdown.strip():
            parts.append(f"### Updated Module Memory (v{latest_memory_ver})\n" + latest_memory_markdown.strip()[:1600])
            patch["memory_version_used"] = latest_memory_ver
        seen_bmver = receipts.get("bot_memory_ver")
        if latest_bot_memory_ver > 0 and latest_bot_memory_ver != seen_bmver and latest_bot_memory_markdown.strip():
            if prev_bot_memory_markdown and isinstance(seen_bmver, int) and seen_bmver > 0:
                from . import bot_memory as _bot_memory

                rendered_bm = _bot_memory.render_bot_memory_line_diff(
                    bot_id,
                    prev_bot_memory_markdown,
                    latest_bot_memory_markdown,
                    prev_ver=seen_bmver,
                    current_ver=latest_bot_memory_ver,
                    max_chars=1800,
                )
            else:
                rendered_bm = latest_bot_memory_markdown.strip()[:1800]
            if rendered_bm:
                parts.append(rendered_bm)
                patch["bot_memory_ver"] = latest_bot_memory_ver
        if not parts:
            return "", {}
        return "<context_update>\n" + "\n\n".join(parts)[:4000] + "\n</context_update>", patch

    def _launch_turn_locked(self, handle: _LiveHandle, turn: _QueuedTurn | str) -> bool:
        """Start the turn driver for ``handle`` only if it is still the live, active owner of its dispatch."""
        if (
            handle.fenced
            or handle.state in ("stopping", "released", "failed")
            or self._handles.get(handle.dispatch_id) is not handle
        ):
            return False
        if (
            handle.dispatch_kind == "task"
            and handle.task_id is not None
            and self._by_seat.get((handle.task_id, handle.seat_key)) != handle.dispatch_id
        ):
            return False
        queued = _coerce_queued_turn(turn)
        if handle.chat_sinks:
            queued.sinks.extend(handle.chat_sinks)
            handle.chat_sinks.clear()
        handle.turn_seq += 1
        seq = handle.turn_seq
        handle.state = "working"
        handle.idle_expires_at = None
        handle.active_turn = queued
        handle.turn_task = asyncio.create_task(
            self._run_turn_loop(handle, queued, seq),
            name=f"live-worker-turn:{handle.task_id}:{handle.seat_key}:{seq}",
        )
        return True

    async def _try_auth_failover(
        self,
        handle: _LiveHandle,
        auth_failure: Any,
        *,
        tried_pool_accounts: set[str],
        tried_profiles: set[str],
        record_id: int | None,
    ) -> bool:
        """Tier 1: quarantine failed pooled account and rotate to a healthy sibling account.
        Tier 2: follow ``profile.fallback_profile_id`` respecting ``cross_runtime_fallback``.
        Returns ``True`` when the handle's session was rebuilt on a healthy target and the turn should retry.
        """
        from dataclasses import replace as dc_replace
        from ..db import activity as db_activity
        from . import account_pool, fallback_policy

        settings = handle.launch_settings
        spec = handle.session_spec
        if settings is None:
            return False

        # Tier 1: Same-provider account pool quarantine & rotation.
        pool_acct = getattr(settings, "pool_account", None)
        if pool_acct is not None and len(tried_pool_accounts) < account_pool.MAX_POOL_HOPS:
            tried_pool_accounts.add(pool_acct.account_id)
            next_acct = None
            try:
                next_acct = await account_pool.handle_account_failure_and_next(
                    pool_acct,
                    auth_failure,
                    model=getattr(settings, "model", None),
                    exclude=tried_pool_accounts,
                    record_id=record_id,
                    runtime_root=self._runtime_root,
                )
            except Exception:
                logger.warning("live worker %s: account pool failover error", handle.dispatch_id, exc_info=True)
            if next_acct is not None and spec is not None:
                try:
                    new_settings = dc_replace(settings, pool_account=next_acct)
                    new_spec = dc_replace(spec, resume_session_id=None)
                    with contextlib.suppress(Exception):
                        await handle.session.stop()
                    await self._release_replaced_launch(handle, reason="account_failover")
                    new_session = await self._build_session(new_spec, settings_override=new_settings)
                    self._attach_replaced_session(
                        handle,
                        new_session,
                        new_spec=new_spec,
                        new_settings=new_settings,
                    )
                    if handle.task_id and handle.dispatch_kind == "task":
                        await self._record_task_activity(
                            handle.task_id,
                            worker=f"@{handle.seat_key}",
                            kind="phase",
                            category=db_activity.ActivityCategory.PROGRESS,
                            summary=(
                                f"Worker @{handle.seat_key} account failover: "
                                f"{pool_acct.label} -> {next_acct.label} ({auth_failure.cause.value})"
                            )[:500],
                            metadata={
                                "event": "provider_pool_failover",
                                "from_account_id": pool_acct.account_id,
                                "to_account_id": next_acct.account_id,
                                "cause": auth_failure.cause.value,
                            },
                        )
                    return True
                except Exception:
                    logger.warning("live worker %s: failed to rebuild session after account rotation", handle.dispatch_id, exc_info=True)

        # Tier 2: Configured profile fallback chain.
        cur_profile = getattr(settings, "profile", None)
        fallback_target = getattr(cur_profile, "fallback_profile_id", None) if cur_profile is not None else None
        if cur_profile is not None and fallback_target and spec is not None and len(tried_profiles) < 3:
            tried_profiles.add(cur_profile.id)
            if fallback_target not in tried_profiles:
                role = AgentType.REVIEWER if handle.role_kind == "review" else AgentType.WORKER
                next_settings = None
                try:
                    next_settings = await agent_settings.fallback_settings(settings, role)
                except fallback_policy.CrossRuntimeFallbackRefused as exc:
                    if handle.task_id and handle.dispatch_kind == "task":
                        await self._record_task_activity(
                            handle.task_id,
                            worker=f"@{handle.seat_key}",
                            kind=fallback_policy.REFUSED_EVENT_KIND,
                            category=db_activity.ActivityCategory.PROGRESS,
                            summary=str(exc)[:500],
                        )
                except Exception:
                    logger.warning("live worker %s: profile fallback lookup failed", handle.dispatch_id, exc_info=True)
                if next_settings is not None and next_settings.profile.id not in tried_profiles:
                    try:
                        new_spec = dc_replace(spec, profile_id=next_settings.profile.id, resume_session_id=None)
                        with contextlib.suppress(Exception):
                            await handle.session.stop()
                        await self._release_replaced_launch(handle, reason="profile_fallback")
                        new_session = await self._build_session(new_spec, settings_override=next_settings)
                        self._attach_replaced_session(
                            handle,
                            new_session,
                            new_spec=new_spec,
                            new_settings=next_settings,
                        )
                        with contextlib.suppress(Exception):
                            await db_live_workers.update_dispatch(
                                handle.dispatch_id,
                                {
                                    "profile_id": next_settings.profile.id,
                                    "runtime_type": new_session.runtime_type,
                                },
                            )
                        if handle.task_id and handle.dispatch_kind == "task":
                            await self._record_task_activity(
                                handle.task_id,
                                worker=f"@{handle.seat_key}",
                                kind="phase",
                                category=db_activity.ActivityCategory.PROGRESS,
                                summary=(
                                    f"Worker @{handle.seat_key} profile fallback: "
                                    f"{cur_profile.name} -> {next_settings.profile.name} ({auth_failure.cause.value})"
                                )[:500],
                                metadata={
                                    "event": "profile_fallback",
                                    "from_profile_id": cur_profile.id,
                                    "to_profile_id": next_settings.profile.id,
                                    "cause": auth_failure.cause.value,
                                },
                            )
                        return True
                    except Exception:
                        logger.warning("live worker %s: failed to rebuild session on fallback profile", handle.dispatch_id, exc_info=True)
        return False

    async def _run_turn_loop(self, handle: _LiveHandle, first_turn: _QueuedTurn | str, turn_seq: int) -> None:
        current_turn = _coerce_queued_turn(first_turn)
        expected_gen = handle.generation
        current_task = asyncio.current_task()
        try:
            await self._run_turn_loop_body(handle, current_turn, turn_seq, expected_gen)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "live worker %s (%s) turn driver failed unexpectedly during settlement",
                handle.dispatch_id,
                handle.seat_key,
                exc_info=True,
            )
            await self._handle_turn_driver_failure(handle, expected_gen=expected_gen, exc=exc)
        finally:
            if handle.turn_task is current_task:
                handle.turn_task = None
            await self._converge_exited_turn_driver(handle, expected_gen=expected_gen)

    async def _handle_turn_driver_failure(
        self,
        handle: _LiveHandle,
        *,
        expected_gen: int,
        exc: Exception,
    ) -> None:
        sinks_to_fail: list[Any] = []
        evicted = False
        async with handle.lock:
            if self._handles.get(handle.dispatch_id) is handle and handle.generation == expected_gen:
                self._handles.pop(handle.dispatch_id, None)
                by_seat = getattr(self, "_by_seat", None)
                if by_seat is not None and handle.task_id is not None and by_seat.get((handle.task_id, handle.seat_key)) == handle.dispatch_id:
                    by_seat.pop((handle.task_id, handle.seat_key), None)
                handle.state = "failed"
                handle.idle_expires_at = None
                archived = getattr(self, "_archived_events", None)
                if archived is not None:
                    archived[handle.dispatch_id] = handle.events
                    archived.move_to_end(handle.dispatch_id)
                    while len(archived) > 64:
                        archived.popitem(last=False)
                sinks_to_fail = self._collect_handle_sinks(handle, clear=True)
                evicted = True
        if not evicted:
            return
        err_msg = f"Worker turn settlement failed: {type(exc).__name__}: {exc}"
        await self._finalize_sinks(sinks_to_fail, err_msg, "failed")
        updated_row: dict[str, Any] | None = None
        for attempt in range(2):
            if self._handles.get(handle.dispatch_id) is not None:
                break
            try:
                updated_row = await db_live_workers.update_dispatch(
                    handle.dispatch_id,
                    {
                        "state": "failed",
                        "last_outcome": "failed",
                        "last_summary": err_msg[:1000],
                        "idle_expires_at": None,
                        "ended_at": datetime.now(timezone.utc),
                    },
                )
                break
            except Exception:
                if attempt == 0:
                    await asyncio.sleep(0)
                else:
                    logger.warning(
                        "live worker %s: failed to persist failure state after turn driver crash",
                        handle.dispatch_id,
                        exc_info=True,
                    )
        if updated_row is not None:
            self._publish_state(updated_row)
        await self._stop_handle_resources(handle)

    async def _converge_exited_turn_driver(self, handle: _LiveHandle, *, expected_gen: int) -> None:
        """Final safety net ensuring an exited driver never leaves a handle stuck in ``working``."""
        sinks_to_fail: list[Any] = []
        evicted = False
        async with handle.lock:
            if (
                self._handles.get(handle.dispatch_id) is handle
                and handle.generation == expected_gen
                and handle.state == "working"
            ):
                self._handles.pop(handle.dispatch_id, None)
                by_seat = getattr(self, "_by_seat", None)
                if by_seat is not None and handle.task_id is not None and by_seat.get((handle.task_id, handle.seat_key)) == handle.dispatch_id:
                    by_seat.pop((handle.task_id, handle.seat_key), None)
                handle.state = "failed"
                handle.idle_expires_at = None
                sinks_to_fail = self._collect_handle_sinks(handle, clear=True)
                evicted = True
        if evicted:
            await self._finalize_sinks(sinks_to_fail, "Worker turn exited unexpectedly", "failed")
            await self._stop_handle_resources(handle)

    async def _release_replaced_launch(self, handle: _LiveHandle, *, reason: str = "session_replaced") -> None:
        """Mark the current session instance dead and release its broker lease before swapping."""
        old_state = getattr(handle.session, "_looper_broker_alive_state", None)
        if isinstance(old_state, dict):
            old_state["released"] = True
        old_launch = handle.launch
        if old_launch is not None:
            from . import credential_broker

            handle.launch = None
            with contextlib.suppress(Exception):
                await credential_broker.release_broker_route(old_launch, reason=reason)

    @staticmethod
    def _attach_replaced_session(
        handle: _LiveHandle,
        new_session: LiveChatSession,
        *,
        new_spec: WorkerSessionSpec,
        new_settings: Any,
    ) -> None:
        handle.session = new_session
        handle.session_spec = new_spec
        handle.launch_settings = new_settings
        handle.launch = getattr(new_session, "_looper_launch", None)
        new_state = getattr(new_session, "_looper_broker_alive_state", None)
        if isinstance(new_state, dict):
            new_state["registered"] = True

    async def _stop_handle_resources(self, handle: _LiveHandle) -> None:
        alive_state = getattr(handle.session, "_looper_broker_alive_state", None)
        if isinstance(alive_state, dict):
            alive_state["released"] = True
        try:
            await handle.session.stop()
        except Exception:
            logger.debug("error stopping live worker session %s", handle.dispatch_id, exc_info=True)
        if handle.launch is not None:
            from . import credential_broker
            from .llmrec import LlmrecRoute, control as llmrec_control

            llmrec_route = getattr(handle.launch, "llmrec", None)
            if isinstance(llmrec_route, LlmrecRoute):
                llmrec_control.end_route(llmrec_route.id)
            with contextlib.suppress(Exception):
                await credential_broker.release_broker_route(handle.launch, reason="session_stopped")
            handle.launch = None
        room_ops = getattr(self, "_room_ops", None)
        if room_ops is not None:
            with contextlib.suppress(Exception):
                room_ops.revoke_run(handle.run_id)

    async def _run_turn_loop_body(
        self,
        handle: _LiveHandle,
        first_turn: _QueuedTurn,
        turn_seq: int,
        expected_gen: int,
    ) -> None:
        del turn_seq
        current_turn: _QueuedTurn | None = first_turn
        tried_pool_accounts: set[str] = set()
        tried_profiles: set[str] = set()
        while current_turn is not None:
            if (
                handle.fenced
                or handle.state in ("stopping", "released", "failed")
                or self._handles.get(handle.dispatch_id) is not handle
                or handle.generation != expected_gen
            ):
                return
            current_prompt = current_turn.prompt
            handle.active_turn = current_turn
            delta_task_id = handle.task_id or f"direct:{handle.dispatch_id}"
            handle.append_event("turn_start", current_prompt[:500], {"turn_seq": handle.turn_seq})
            turn_started_mono = self._clock()
            run_kind = "reviewer" if handle.role_kind == "review" else "worker"
            llm_record_id: int | None = None
            trace_seq = 0
            trace_buf: list[tuple[int, dict[str, Any]]] = []
            last_trace_flush = turn_started_mono
            saw_result_event = False
            delta_text_chunks: list[str] = []
            delta_thinking_chunks: list[str] = []
            pending_tool_starts: dict[str, dict[str, Any]] = {}

            def _push_trace(ev: dict[str, Any]) -> None:
                nonlocal trace_seq
                if llm_record_id is None:
                    return
                trace_seq += 1
                trace_buf.append((trace_seq, ev))

            async def _flush_trace(*, force: bool = False) -> None:
                nonlocal last_trace_flush
                if llm_record_id is None or not trace_buf:
                    return
                now_m = self._clock()
                if not force and len(trace_buf) < 8 and (now_m - last_trace_flush) < 2.0:
                    return
                batch = list(trace_buf)
                trace_buf.clear()
                last_trace_flush = now_m
                with contextlib.suppress(Exception):
                    await db_llm_records.append_events(llm_record_id, batch)

            def _flush_pending_deltas_to_trace() -> None:
                blocks: list[dict[str, Any]] = []
                if delta_thinking_chunks:
                    blocks.append({"type": "thinking", "thinking": "".join(delta_thinking_chunks)})
                    delta_thinking_chunks.clear()
                if delta_text_chunks:
                    blocks.append({"type": "text", "text": "".join(delta_text_chunks)})
                    delta_text_chunks.clear()
                for pending in pending_tool_starts.values():
                    blocks.append(pending)
                pending_tool_starts.clear()
                if blocks:
                    _push_trace({"type": "assistant", "message": {"content": blocks}})

            streamed_text = False
            streamed_thinking = False
            tool_starts_announced: set[str] = set()
            tool_started_info: dict[str, tuple[float, str]] = {}
            last_tool_activity_at = 0.0
            last_tool_activity_name = ""
            journal_raw_events: list[dict[str, Any]] = []
            from . import session_continuation as _session_continuation

            def _tool_start_meta(tuid: str, tname: str, raw_input: Any = None, label: str = "") -> dict[str, Any]:
                started_iso = datetime.now(timezone.utc).isoformat()
                eff_id = tuid or f"tool-{len(tool_started_info) + 1}"
                tool_started_info[eff_id] = (self._clock(), tname)
                args_summary = _summarize_tool_args(tname, raw_input, label=label if label != tname else "")
                return {
                    "tool_call_id": eff_id,
                    "tool_name": tname,
                    "args_summary": args_summary,
                    "started_at": started_iso,
                    "tool_use_id": tuid,
                    "name": tname,
                    "label": label or tname,
                }

            def _tool_end_meta(tuid: str, tname: str, res_text: str, is_err: bool) -> dict[str, Any]:
                started = tool_started_info.pop(tuid, None) if tuid else None
                elapsed_ms = max(0, int((self._clock() - started[0]) * 1000)) if started is not None else 0
                eff_name = tname or (started[1] if started is not None else "")
                meta: dict[str, Any] = {
                    "tool_call_id": tuid,
                    "tool_name": eff_name,
                    "elapsed_ms": elapsed_ms,
                    "is_error": bool(is_err),
                    "result_preview": _summarize_tool_result_preview(res_text),
                    "tool_use_id": tuid,
                }
                if eff_name:
                    meta["name"] = eff_name
                return meta

            async def _maybe_record_tool_activity(tname: str, label: str) -> None:
                nonlocal last_tool_activity_at, last_tool_activity_name
                if not handle.task_id or handle.dispatch_kind != "task":
                    return
                now_m = self._clock()
                if tname == last_tool_activity_name and (now_m - last_tool_activity_at) < 1.5:
                    return
                last_tool_activity_at = now_m
                last_tool_activity_name = tname
                from ..db import activity as db_activity

                await self._record_task_activity(
                    handle.task_id,
                    worker=f"@{handle.seat_key}",
                    kind="tool",
                    category=db_activity.ActivityCategory.PROGRESS,
                    summary=(label or tname)[:240],
                    metadata={"dispatch_id": handle.dispatch_id, "seat_key": handle.seat_key, "tool": tname},
                )

            async def _sink_notify(method: str, *args: Any, **kwargs: Any) -> None:
                active = current_turn
                if active is None:
                    return
                for sink in list(active.sinks):
                    fn = getattr(sink, method, None)
                    if callable(fn):
                        with contextlib.suppress(Exception):
                            await fn(*args, **kwargs)

            async def _on_event(event: dict[str, Any]) -> None:
                nonlocal streamed_text, streamed_thinking, saw_result_event
                if _session_continuation.is_compaction_event(event):
                    handle.compaction_gen += 1
                    handle.context_receipts.clear()
                    with contextlib.suppress(Exception):
                        await db_live_workers.bump_compaction_gen(handle.dispatch_id)
                if len(journal_raw_events) < 120 and event.get("type") in ("assistant", "user"):
                    msg_raw = event.get("message")
                    if isinstance(msg_raw, Mapping) and isinstance(msg_raw.get("content"), list):
                        if any(
                            isinstance(b, Mapping) and b.get("type") in ("tool_use", "tool_result")
                            for b in msg_raw["content"]
                        ):
                            journal_raw_events.append(dict(event))
                etype = str(event.get("type") or "assistant")
                text = ""
                ev_kind = "assistant"
                if etype == "steer":
                    return
                if etype == "system":
                    if event.get("subtype") != "init":
                        _push_trace(dict(event))
                        await _flush_trace()
                    return
                if etype == "stream_event":
                    inner = event.get("event")
                    delta = inner.get("delta") if isinstance(inner, Mapping) else None
                    if isinstance(delta, Mapping):
                        dtype = str(delta.get("type") or "")
                        if dtype == "text_delta":
                            chunk = str(delta.get("text") or "")
                            if chunk:
                                streamed_text = True
                                delta_text_chunks.append(chunk)
                                self._publish_delta(
                                    task_id=delta_task_id,
                                    dispatch_id=handle.dispatch_id,
                                    seat_key=handle.seat_key,
                                    kind="assistant",
                                    text=chunk,
                                    meta={"raw_type": etype},
                                )
                                await _sink_notify("on_delta", chunk)
                            return
                        if dtype == "thinking_delta":
                            chunk = str(delta.get("thinking") or delta.get("text") or delta.get("delta") or "")
                            if chunk:
                                streamed_thinking = True
                                delta_thinking_chunks.append(chunk)
                                self._publish_delta(
                                    task_id=delta_task_id,
                                    dispatch_id=handle.dispatch_id,
                                    seat_key=handle.seat_key,
                                    kind="thinking",
                                    text=chunk,
                                    meta={"raw_type": etype},
                                )
                                await _sink_notify("on_thinking", chunk)
                            return
                    if isinstance(inner, Mapping) and inner.get("type") == "content_block_start":
                        block = inner.get("content_block")
                        if isinstance(block, Mapping) and block.get("type") == "tool_use":
                            tuid = str(block.get("id") or "")
                            tname = str(block.get("name") or "tool")
                            raw_in = block.get("input") if isinstance(block.get("input"), Mapping) else {}
                            if not tuid or tuid not in tool_starts_announced:
                                if tuid:
                                    tool_starts_announced.add(tuid)
                                start_meta = _tool_start_meta(tuid, tname, raw_in, tname)
                                self._publish_delta(
                                    task_id=delta_task_id,
                                    dispatch_id=handle.dispatch_id,
                                    seat_key=handle.seat_key,
                                    kind="tool_start",
                                    text=tname,
                                    meta=start_meta,
                                )
                                handle.append_event("tool", tname[:1000], {"raw_type": "tool_start", **start_meta})
                                await _sink_notify("on_tool_start", tuid, tname, tname)
                                await _maybe_record_tool_activity(tname, tname)
                            pending_tool_starts[tuid or f"tool-{len(pending_tool_starts)}"] = {
                                "type": "tool_use",
                                "id": tuid,
                                "name": tname,
                                "input": dict(raw_in),
                            }
                            return
                    if isinstance(inner, Mapping) and inner.get("type") == "tool_call_start":
                        tuid = str(inner.get("tool_use_id") or inner.get("id") or "")
                        tname = str(inner.get("name") or "tool")
                        label = str(inner.get("label") or tname)
                        raw_in = inner.get("input") if isinstance(inner.get("input"), Mapping) else ({"label": label} if label != tname else {})
                        start_meta = _tool_start_meta(tuid, tname, raw_in, label)
                        if not tuid or tuid not in tool_starts_announced:
                            if tuid:
                                tool_starts_announced.add(tuid)
                            self._publish_delta(
                                task_id=delta_task_id,
                                dispatch_id=handle.dispatch_id,
                                seat_key=handle.seat_key,
                                kind="tool_start",
                                text=label,
                                meta=start_meta,
                            )
                            await _sink_notify("on_tool_start", tuid, tname, label)
                            await _maybe_record_tool_activity(tname, label)
                        pending_tool_starts[tuid or f"tool-{len(pending_tool_starts)}"] = {
                            "type": "tool_use",
                            "id": tuid,
                            "name": tname,
                            "input": dict(raw_in),
                        }
                        handle.append_event("tool", label[:1000], {"raw_type": "tool_call_start", **start_meta})
                        return
                    return
                if etype == "thinking_delta":
                    chunk = str(event.get("delta") or event.get("thinking") or event.get("text") or "")
                    if chunk:
                        streamed_thinking = True
                        delta_thinking_chunks.append(chunk)
                        self._publish_delta(
                            task_id=delta_task_id,
                            dispatch_id=handle.dispatch_id,
                            seat_key=handle.seat_key,
                            kind="thinking",
                            text=chunk,
                            meta={"raw_type": etype},
                        )
                        await _sink_notify("on_thinking", chunk)
                    return
                if etype == "tool_call_start":
                    tuid = str(event.get("tool_use_id") or event.get("id") or "")
                    tname = str(event.get("name") or "tool")
                    label = str(event.get("label") or tname)
                    raw_in = event.get("input") if isinstance(event.get("input"), Mapping) else ({"label": label} if label != tname else {})
                    start_meta = _tool_start_meta(tuid, tname, raw_in, label)
                    if not tuid or tuid not in tool_starts_announced:
                        if tuid:
                            tool_starts_announced.add(tuid)
                        self._publish_delta(
                            task_id=delta_task_id,
                            dispatch_id=handle.dispatch_id,
                            seat_key=handle.seat_key,
                            kind="tool_start",
                            text=label,
                            meta=start_meta,
                        )
                        await _sink_notify("on_tool_start", tuid, tname, label)
                        await _maybe_record_tool_activity(tname, label)
                    pending_tool_starts[tuid or f"tool-{len(pending_tool_starts)}"] = {
                        "type": "tool_use",
                        "id": tuid,
                        "name": tname,
                        "input": dict(raw_in),
                    }
                    handle.append_event("tool", label[:1000], {"raw_type": etype, **start_meta})
                    return
                if etype == "user":
                    _flush_pending_deltas_to_trace()
                    _push_trace(dict(event))
                    await _flush_trace()
                    msg = event.get("message")
                    blocks = msg.get("content") if isinstance(msg, Mapping) else None
                    if isinstance(blocks, Sequence) and not isinstance(blocks, (str, bytes)):
                        for b in blocks:
                            if not isinstance(b, Mapping) or b.get("type") != "tool_result":
                                continue
                            tuid = str(b.get("tool_use_id") or "")
                            tname = str(b.get("name") or "")
                            is_err = bool(b.get("is_error", False))
                            raw_content = b.get("content")
                            if isinstance(raw_content, list):
                                res_text = "\n".join(
                                    str(part.get("text") or "")
                                    for part in raw_content
                                    if isinstance(part, Mapping) and part.get("text")
                                )
                            else:
                                res_text = str(raw_content or b.get("result") or "")
                            meta = _tool_end_meta(tuid, tname, res_text, is_err)
                            self._publish_delta(
                                task_id=delta_task_id,
                                dispatch_id=handle.dispatch_id,
                                seat_key=handle.seat_key,
                                kind="tool_end",
                                text=res_text[:1000],
                                meta=meta,
                            )
                            await _sink_notify("on_tool_end", tuid, meta.get("tool_name", tname), "", res_text[:1000], is_err)
                            handle.append_event("tool", res_text[:1000], {"raw_type": "tool_result", **meta})
                    return
                if etype == "assistant":
                    delta_text_chunks.clear()
                    delta_thinking_chunks.clear()
                    msg = event.get("message")
                    if isinstance(msg, Mapping):
                        parts = []
                        for b in msg.get("content") or ():
                            if not isinstance(b, Mapping):
                                continue
                            if b.get("type") == "text" and b.get("text"):
                                chunk = str(b["text"])
                                parts.append(chunk)
                                if not streamed_text:
                                    self._publish_delta(
                                        task_id=delta_task_id,
                                        dispatch_id=handle.dispatch_id,
                                        seat_key=handle.seat_key,
                                        kind="assistant",
                                        text=chunk,
                                        meta={"raw_type": etype},
                                    )
                                    await _sink_notify("on_delta", chunk)
                            elif b.get("type") == "thinking" and (b.get("thinking") or b.get("text")):
                                chunk = str(b.get("thinking") or b.get("text") or "")
                                if not streamed_thinking:
                                    self._publish_delta(
                                        task_id=delta_task_id,
                                        dispatch_id=handle.dispatch_id,
                                        seat_key=handle.seat_key,
                                        kind="thinking",
                                        text=chunk,
                                        meta={"raw_type": etype},
                                    )
                                    await _sink_notify("on_thinking", chunk)
                            elif b.get("type") == "tool_use":
                                ev_kind = "tool"
                                tuid = str(b.get("id") or "")
                                tname = str(b.get("name") or "tool")
                                raw_in = b.get("input") if isinstance(b.get("input"), Mapping) else {}
                                if tuid:
                                    pending_tool_starts.pop(tuid, None)
                                parts.append(tname)
                                if not tuid or tuid not in tool_starts_announced:
                                    if tuid:
                                        tool_starts_announced.add(tuid)
                                    start_meta = _tool_start_meta(tuid, tname, raw_in, tname)
                                    self._publish_delta(
                                        task_id=delta_task_id,
                                        dispatch_id=handle.dispatch_id,
                                        seat_key=handle.seat_key,
                                        kind="tool_start",
                                        text=tname,
                                        meta=start_meta,
                                    )
                                    handle.append_event("tool", tname[:1000], {"raw_type": "tool_use", **start_meta})
                                    await _sink_notify("on_tool_start", tuid, tname, tname)
                                    await _maybe_record_tool_activity(tname, tname)
                        text = "\n".join(parts)
                    _push_trace(dict(event))
                    await _flush_trace()
                    # Reset per-segment streaming trackers for multi-tool turns.
                    streamed_text = False
                    streamed_thinking = False
                elif etype == "result":
                    saw_result_event = True
                    _flush_pending_deltas_to_trace()
                    _push_trace(dict(event))
                    await _flush_trace(force=True)
                    ev_kind = "error" if event.get("is_error") else "done"
                    text = str(event.get("result") or "")
                    self._publish_delta(
                        task_id=delta_task_id,
                        dispatch_id=handle.dispatch_id,
                        seat_key=handle.seat_key,
                        kind=ev_kind,
                        text=text[:1000],
                        meta={"subtype": event.get("subtype"), "raw_type": etype},
                    )
                elif etype == "tool_use":
                    ev_kind = "tool"
                    tuid = str(event.get("id") or "")
                    tname = str(event.get("name") or "tool")
                    raw_in = event.get("input") if isinstance(event.get("input"), Mapping) else {}
                    text = tname
                    if tuid:
                        pending_tool_starts.pop(tuid, None)
                    _flush_pending_deltas_to_trace()
                    _push_trace({
                        "type": "assistant",
                        "message": {
                            "content": [{
                                "type": "tool_use",
                                "id": tuid,
                                "name": tname,
                                "input": dict(raw_in),
                            }],
                        },
                    })
                    await _flush_trace()
                    if not tuid or tuid not in tool_starts_announced:
                        if tuid:
                            tool_starts_announced.add(tuid)
                        start_meta = _tool_start_meta(tuid, tname, raw_in, tname)
                        self._publish_delta(
                            task_id=delta_task_id,
                            dispatch_id=handle.dispatch_id,
                            seat_key=handle.seat_key,
                            kind="tool_start",
                            text=tname,
                            meta=start_meta,
                        )
                        handle.append_event("tool", tname[:1000], {"raw_type": etype, **start_meta})
                        await _sink_notify("on_tool_start", tuid, tname, tname)
                        await _maybe_record_tool_activity(tname, tname)
                        return
                elif etype == "tool_result":
                    ev_kind = "tool"
                    text = str(event.get("content") or event.get("result") or "")
                    tuid = str(event.get("tool_use_id") or "")
                    tname = str(event.get("name") or "")
                    is_err = bool(event.get("is_error", False))
                    _flush_pending_deltas_to_trace()
                    _push_trace({
                        "type": "user",
                        "message": {
                            "content": [{
                                "type": "tool_result",
                                "tool_use_id": tuid,
                                "content": text,
                                "is_error": is_err,
                            }],
                        },
                    })
                    await _flush_trace()
                    end_meta = _tool_end_meta(tuid, tname, text, is_err)
                    self._publish_delta(
                        task_id=delta_task_id,
                        dispatch_id=handle.dispatch_id,
                        seat_key=handle.seat_key,
                        kind="tool_end",
                        text=text[:1000],
                        meta=end_meta,
                    )
                    await _sink_notify("on_tool_end", tuid, end_meta.get("tool_name", tname), "", text[:1000], is_err)
                    handle.append_event("tool", text[:1000], {"raw_type": etype, **end_meta})
                    return
                elif etype == "error":
                    ev_kind = "error"
                    text = str(event.get("message") or "")
                    _push_trace(dict(event))
                    await _flush_trace()
                    self._publish_delta(
                        task_id=delta_task_id,
                        dispatch_id=handle.dispatch_id,
                        seat_key=handle.seat_key,
                        kind="error",
                        text=text[:1000],
                        meta={"raw_type": etype},
                    )
                handle.append_event(ev_kind, text[:1000], {"subtype": event.get("subtype"), "raw_type": etype})

            def _zero_attempt_telemetry() -> dict[str, Any]:
                return {
                    "cache_read_delta": 0,
                    "total_in_delta": 0,
                    "out_tok_delta": 0,
                    "cache_create_delta": 0,
                    "cost_delta": 0.0,
                    "active_ms_delta": 0,
                    "cold_ms": 0,
                    "wasted_active_ms": 0,
                    "wasted_turns": 0,
                    "wasted_cost_usd": 0.0,
                }

            async def _execute_attempt(
                attempt_prompt: str,
                *,
                parent_record_id: int | None = None,
                extra_metadata: dict[str, Any] | None = None,
                record_prompt_snapshot: bool = False,
                notify_sinks_start: bool = False,
            ) -> tuple[LiveTurnResult, int | None, dict[str, Any], bool]:
                nonlocal llm_record_id, trace_seq, last_trace_flush, saw_result_event
                from . import cost_guard as _cost_guard
                from .llmrec import LlmrecRoute, control as llmrec_control
                from .run_usage import Usage as _RunUsage
                from .runtimes import CostSource as _CostSource

                attempt_started_mono = self._clock()
                llm_record_id = None
                trace_seq = 0
                trace_buf.clear()
                last_trace_flush = attempt_started_mono
                saw_result_event = False
                delta_text_chunks.clear()
                delta_thinking_chunks.clear()
                pending_tool_starts.clear()

                launch = getattr(handle, "launch", None)
                reservation = None
                if launch is not None:
                    try:
                        reservation = await _cost_guard.before_run(
                            launch=launch,
                            run_kind=run_kind,
                            task_id=handle.task_id,
                        )
                    except (_cost_guard.Denied, _cost_guard.Held) as exc:
                        err_text = getattr(exc, "reply", None) or str(exc) or "budget limit reached"
                        return (
                            LiveTurnResult(outcome="failed", summary=err_text, error=err_text),
                            None,
                            _zero_attempt_telemetry(),
                            True,
                        )

                record_meta = self._build_record_metadata(handle)
                if extra_metadata:
                    record_meta.update(extra_metadata)
                if reservation is not None:
                    record_meta.update(reservation.metadata())

                is_subscription = bool(
                    launch is not None
                    and getattr(getattr(getattr(launch, "profile", None), "provider", None), "auth", None) == "oauth"
                )
                reservation_bound = False
                bound_llmrec = False
                attempt_settled = False

                try:
                    try:
                        llm_record_id = await db_llm_records.start_record(
                            agent_id=handle.run_id,
                            task_id=handle.task_id,
                            session_id=handle.session.session_id,
                            input_text=attempt_prompt,
                            run_kind=run_kind,
                            parent_record_id=parent_record_id,
                            metadata=record_meta,
                        )
                    except Exception:
                        logger.debug("could not start llm_record for live worker %s", handle.dispatch_id, exc_info=True)
                        if reservation is not None:
                            await _cost_guard.abandon(reservation)
                            reservation = None

                    if llm_record_id is not None:
                        if reservation is not None:
                            await _cost_guard.bind(reservation, llm_record_id)
                            reservation_bound = True
                        if launch is not None:
                            llmrec_route = getattr(launch, "llmrec", None)
                            if isinstance(llmrec_route, LlmrecRoute):
                                llmrec_control.bind(llmrec_route.id, llm_record_id)
                                bound_llmrec = True

                    _snap_rt: str | None = None
                    _snap_model: str | None = None
                    _snap_sp_mode: Any = None
                    _snap_transport: str | None = getattr(handle.session, "transport_kind", None)
                    _snap_d_mode = "unknown"
                    _snap_sys_text: str | None = None
                    if record_prompt_snapshot:
                        try:
                            from . import session_prompts as _session_prompts

                            _prompt_path = handle.session_spec.prompt_file if handle.session_spec is not None else None
                            _snap_sys_text = (
                                await asyncio.to_thread(_read_prompt_file_bounded, _prompt_path)
                                if _prompt_path is not None
                                else None
                            )
                            _snap_rt = (
                                launch.runtime.type
                                if launch is not None
                                else str(record_meta.get("runtime_type") or "") or None
                            )
                            _snap_model = (
                                getattr(launch, "model", None)
                                if launch is not None
                                else record_meta.get("model")
                            )
                            _snap_sp_mode = getattr(launch, "system_prompt_mode", None) if launch is not None else None
                            _pre_native = getattr(
                                handle.session,
                                "native_system_prompt_sent",
                                getattr(handle.session, "_native_system_prompt_sent", None),
                            )
                            _snap_d_mode, _ = _session_prompts.resolve_prompt_delivery_mode(
                                _snap_rt,
                                system_prompt_mode=_snap_sp_mode,
                                transport=_snap_transport,
                                native_system_prompt_sent=_pre_native,
                            )
                            await _session_prompts.record_session_prompt_snapshot(
                                session_key=f"worker:{handle.dispatch_id}",
                                session_kind="worker",
                                task_id=handle.task_id,
                                bot_id=handle.role_key,
                                agent_id=f"live-worker-{handle.seat_key}",
                                runtime_type=_snap_rt,
                                model=str(_snap_model) if _snap_model else None,
                                delivery_mode=_snap_d_mode,
                                system_prompt=_snap_sys_text,
                                system_prompt_sections=_split_worker_prompt_sections(_snap_sys_text) if _snap_sys_text else None,
                                first_user_prompt=attempt_prompt if handle.turn_seq == 1 else None,
                            )
                        except Exception:
                            logger.debug("could not record session prompt snapshot for live worker %s", handle.dispatch_id, exc_info=True)

                    if llm_record_id is not None:
                        init_model = (
                            (record_meta.get("model_choice") or {}).get("model")
                            or (record_meta.get("profile") or {}).get("model")
                        )
                        _push_trace({
                            "type": "system",
                            "subtype": "init",
                            "model": init_model,
                            "session_id": handle.session.session_id,
                            "runtime": handle.session.runtime_type,
                            "cwd": handle.work_dir,
                            "seat_key": handle.seat_key,
                        })

                    if notify_sinks_start and current_turn is not None:
                        for sink in list(current_turn.sinks):
                            with contextlib.suppress(Exception):
                                await sink.on_turn_started(can_stop=True, can_steer=bool(handle.session.can_steer))

                    if (
                        handle.fenced
                        or handle.state in ("stopping", "released", "failed")
                        or self._handles.get(handle.dispatch_id) is not handle
                        or handle.generation != expected_gen
                    ):
                        return (
                            LiveTurnResult(outcome="failed", summary="worker released before turn started", interrupted=True),
                            llm_record_id,
                            _zero_attempt_telemetry(),
                            False,
                        )

                    try:
                        attempt_result = await handle.session.run_turn(attempt_prompt, _on_event)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("live worker %s (%s) turn failed", handle.dispatch_id, handle.seat_key, exc_info=True)
                        attempt_result = LiveTurnResult(
                            outcome="failed",
                            summary=f"{type(exc).__name__}: {exc}",
                            error=str(exc),
                        )

                    if record_prompt_snapshot and _snap_d_mode == "unknown":
                        try:
                            from . import session_prompts as _session_prompts

                            _post_native = getattr(attempt_result, "native_system_prompt_sent", None)
                            if _post_native is None:
                                _post_native = getattr(
                                    handle.session,
                                    "native_system_prompt_sent",
                                    getattr(handle.session, "_native_system_prompt_sent", None),
                                )
                            if _post_native is not None:
                                _post_d_mode, _ = _session_prompts.resolve_prompt_delivery_mode(
                                    _snap_rt,
                                    system_prompt_mode=_snap_sp_mode,
                                    transport=_snap_transport,
                                    native_system_prompt_sent=_post_native,
                                )
                                if _post_d_mode != "unknown":
                                    _post_model = attempt_result.model or _snap_model
                                    await _session_prompts.record_session_prompt_snapshot(
                                        session_key=f"worker:{handle.dispatch_id}",
                                        session_kind="worker",
                                        task_id=handle.task_id,
                                        bot_id=handle.role_key,
                                        agent_id=f"live-worker-{handle.seat_key}",
                                        runtime_type=_snap_rt,
                                        model=str(_post_model) if _post_model else None,
                                        delivery_mode=_post_d_mode,
                                        system_prompt=_snap_sys_text,
                                        system_prompt_sections=_split_worker_prompt_sections(_snap_sys_text) if _snap_sys_text else None,
                                        first_user_prompt=None,
                                    )
                        except Exception:
                            logger.debug("could not backfill session prompt delivery mode for live worker %s", handle.dispatch_id, exc_info=True)

                    if llm_record_id is not None:
                        _flush_pending_deltas_to_trace()
                        if not saw_result_event:
                            is_err_res = bool(attempt_result.outcome == "failed" or attempt_result.interrupted)
                            _push_trace({
                                "type": "result",
                                "subtype": "error" if is_err_res else "success",
                                "is_error": is_err_res,
                                "num_turns": 1,
                                "result": attempt_result.summary or attempt_result.error or "",
                            })
                        await _flush_trace(force=True)

                    wall_turn_ms = max(0, int((self._clock() - attempt_started_mono) * 1000))
                    turn_duration_ms = (
                        int(attempt_result.duration_ms)
                        if int(attempt_result.duration_ms or 0) > 0
                        else wall_turn_ms
                    )
                    cold_ms = max(0, int(attempt_result.cold_start_ms or 0))
                    active_ms_delta = (
                        max(0, turn_duration_ms - cold_ms)
                        if (cold_ms > 0 and turn_duration_ms >= cold_ms)
                        else max(0, turn_duration_ms)
                    )
                    cache_read_delta = max(
                        0,
                        int(attempt_result.cache_read_tokens or attempt_result.cached_input_tokens or 0),
                    )
                    cache_create_delta = max(0, int(attempt_result.cache_creation_tokens or 0))
                    cache_create_1h_raw = getattr(attempt_result, "cache_creation_1h_tokens", None)
                    cache_create_1h_delta = (
                        max(0, int(cache_create_1h_raw))
                        if isinstance(cache_create_1h_raw, int) and not isinstance(cache_create_1h_raw, bool)
                        else None
                    )
                    total_in_delta = max(0, int(attempt_result.total_input_tokens or 0))
                    raw_in_delta = (
                        max(0, int(attempt_result.input_tokens))
                        if int(attempt_result.input_tokens or 0) > 0
                        else max(0, total_in_delta - cache_read_delta - cache_create_delta)
                    )
                    if total_in_delta == 0 and (raw_in_delta or cache_read_delta or cache_create_delta):
                        total_in_delta = raw_in_delta + cache_read_delta + cache_create_delta
                    out_tok_delta = max(0, int(attempt_result.output_tokens or 0))

                    has_tokens = bool(raw_in_delta or out_tok_delta or cache_read_delta or cache_create_delta)
                    usage_reported = bool(getattr(attempt_result, "usage_reported", False)) or has_tokens
                    cost_reported = bool(getattr(attempt_result, "cost_reported", False)) or (
                        attempt_result.cost_usd is not None
                    )
                    runtime_cost: float | None = (
                        max(0.0, float(attempt_result.cost_usd))
                        if (cost_reported and attempt_result.cost_usd is not None)
                        else None
                    )
                    actual_model = attempt_result.model or (getattr(launch, "model", None) if launch is not None else None)
                    turn_usage = (
                        _RunUsage(
                            input_tokens=raw_in_delta,
                            output_tokens=out_tok_delta,
                            cache_read_tokens=cache_read_delta,
                            cache_creation_tokens=cache_create_delta,
                            cache_creation_1h_tokens=cache_create_1h_delta,
                        )
                        if usage_reported
                        else _RunUsage()
                    )
                    cost_source_enum = getattr(launch, "cost_source", None) if launch is not None else None
                    effective_cost_source = cost_source_enum.value if cost_source_enum is not None else None
                    price_fn = getattr(launch, "price", None) if launch is not None else None

                    priced_cost: float | None
                    if cost_source_enum is _CostSource.RUNTIME and runtime_cost is not None:
                        priced_cost = runtime_cost
                    elif usage_reported and price_fn is not None and actual_model:
                        priced_cost = price_fn(actual_model, turn_usage)
                    elif runtime_cost is not None and runtime_cost > 0:
                        priced_cost = runtime_cost
                    else:
                        priced_cost = None

                    cost_delta = max(0.0, float(priced_cost or 0.0))
                    is_wasted = bool(attempt_result.outcome == "failed" or attempt_result.interrupted)
                    is_fenced_attempt = bool(handle.fenced or self._handles.get(handle.dispatch_id) is not handle)

                    if llm_record_id is not None:
                        rec_status = (
                            "interrupted"
                            if (attempt_result.interrupted or is_fenced_attempt)
                            else ("failed" if attempt_result.outcome == "failed" else "completed")
                        )
                        finish_fields: dict[str, Any] = {
                            "status": rec_status,
                            "output_text": attempt_result.summary or "",
                            "session_id": attempt_result.session_id or handle.session.session_id,
                            "input_tokens": raw_in_delta if usage_reported else None,
                            "output_tokens": out_tok_delta if usage_reported else None,
                            "cache_read_tokens": cache_read_delta if usage_reported else None,
                            "cache_creation_tokens": cache_create_delta if usage_reported else None,
                            "cost_usd": priced_cost,
                            "cost_source": effective_cost_source,
                            "duration_ms": turn_duration_ms,
                            "model": actual_model,
                            "error": "abandoned and fenced" if is_fenced_attempt else attempt_result.error,
                        }
                        try:
                            await db_llm_records.finish_record(llm_record_id, **finish_fields)
                        except Exception:
                            logger.debug("could not finish llm_record %s for live worker %s", llm_record_id, handle.dispatch_id, exc_info=True)
                            _cost_guard.defer_finish(llm_record_id, finish_fields)
                        if reservation_bound:
                            with contextlib.suppress(Exception):
                                await _cost_guard.finish(
                                    llm_record_id,
                                    cost_usd=priced_cost,
                                    cost_source=effective_cost_source,
                                    model=actual_model,
                                    usage=turn_usage if usage_reported else None,
                                    price=price_fn,
                                    subscription=is_subscription,
                                )
                        if bound_llmrec:
                            llmrec_control.release(llm_record_id, end_route=False)
                        attempt_settled = True

                    attempt_telemetry = {
                        "cache_read_delta": cache_read_delta,
                        "total_in_delta": total_in_delta,
                        "out_tok_delta": out_tok_delta,
                        "cache_create_delta": cache_create_delta,
                        "cost_delta": cost_delta,
                        "active_ms_delta": active_ms_delta,
                        "cold_ms": cold_ms,
                        "wasted_active_ms": active_ms_delta if is_wasted else 0,
                        "wasted_turns": 1 if is_wasted else 0,
                        "wasted_cost_usd": cost_delta if is_wasted else 0.0,
                    }
                    return attempt_result, llm_record_id, attempt_telemetry, False

                except asyncio.CancelledError:
                    if llm_record_id is not None and not attempt_settled:
                        _flush_pending_deltas_to_trace()
                        cancel_reason = handle.cancel_reason or (
                            "task_ended" if self._is_task_ended(handle.task_id, run_no=handle.task_run_no) else "cancelled"
                        )
                        cancel_error = f"cancelled ({cancel_reason})" if cancel_reason != "cancelled" else "cancelled"
                        if not saw_result_event:
                            _push_trace({
                                "type": "result",
                                "subtype": "error",
                                "is_error": True,
                                "num_turns": 1,
                                "result": cancel_error,
                            })
                        with contextlib.suppress(Exception):
                            await _flush_trace(force=True)
                        cancel_model = self._configured_model_for_record(handle, record_meta)
                        cancel_fields: dict[str, Any] = {
                            "status": "interrupted",
                            "session_id": handle.session.session_id,
                            "duration_ms": max(0, int((self._clock() - attempt_started_mono) * 1000)),
                            "model": cancel_model,
                            "error": cancel_error,
                        }
                        try:
                            await db_llm_records.finish_record(llm_record_id, **cancel_fields)
                        except Exception:
                            _cost_guard.defer_finish(llm_record_id, cancel_fields)
                        if reservation_bound:
                            with contextlib.suppress(Exception):
                                await _cost_guard.finish(
                                    llm_record_id,
                                    cost_usd=None,
                                    model=cancel_model,
                                    usage=None,
                                    price=getattr(launch, "price", None) if launch is not None else None,
                                    subscription=is_subscription,
                                )
                        if bound_llmrec:
                            llmrec_control.release(llm_record_id, end_route=False)
                        attempt_settled = True
                    raise
                finally:
                    if reservation is not None and not reservation_bound:
                        with contextlib.suppress(Exception):
                            await _cost_guard.abandon(reservation)
                    if llm_record_id is not None and not attempt_settled:
                        fallback_model = self._configured_model_for_record(handle, record_meta)
                        fallback_fields: dict[str, Any] = {
                            "status": "failed",
                            "session_id": handle.session.session_id,
                            "duration_ms": max(0, int((self._clock() - attempt_started_mono) * 1000)),
                            "model": fallback_model,
                            "error": "attempt exited before settlement",
                        }
                        try:
                            await db_llm_records.finish_record(llm_record_id, **fallback_fields)
                        except Exception:
                            _cost_guard.defer_finish(llm_record_id, fallback_fields)
                        if reservation_bound:
                            with contextlib.suppress(Exception):
                                await _cost_guard.finish(
                                    llm_record_id,
                                    cost_usd=None,
                                    model=fallback_model,
                                    usage=None,
                                    price=getattr(launch, "price", None) if launch is not None else None,
                                    subscription=is_subscription,
                                )
                        if bound_llmrec:
                            llmrec_control.release(llm_record_id, end_route=False)
                        attempt_settled = True

            try:
                result, attempt1_record_id, turn_telemetry, budget_blocked = await _execute_attempt(
                    current_prompt,
                    record_prompt_snapshot=True,
                    notify_sinks_start=True,
                )
            except asyncio.CancelledError:
                return

            final_record_id = attempt1_record_id

            # Automatic one-shot recovery when resuming a saved worker provider session fails
            # OR when an active worker session hits a context-window overflow error.
            overflow_lost = bool(
                not budget_blocked
                and result.outcome == "failed"
                and not result.interrupted
                and _session_continuation.is_context_overflow_error(result.error or result.summary)
                and handle.session_spec is not None
                and (
                    bool(handle.session_spec.resume_session_id)
                    or handle.turn_seq > 1
                    or bool(getattr(handle.session, "session_id", None))
                )
            )
            resume_lost_worker = bool(
                not budget_blocked
                and getattr(result, "session_lost", False)
                and not result.interrupted
                and handle.session_spec is not None
                and handle.session_spec.resume_session_id
            )
            if (
                (resume_lost_worker or overflow_lost)
                and not handle.fenced
                and self._handles.get(handle.dispatch_id) is handle
                and handle.session_spec is not None
            ):
                lost_sid = handle.session_spec.resume_session_id or getattr(handle.session, "session_id", None)
                replace_reason = "context_overflow" if overflow_lost else "restore_failed"
                logger.warning(
                    "live worker %s (%s): %s on session %s; rebuilding with continuation catch-up",
                    handle.dispatch_id,
                    handle.seat_key,
                    replace_reason,
                    lost_sid,
                )
                try:
                    with contextlib.suppress(Exception):
                        await handle.session.stop()
                    await self._release_replaced_launch(handle, reason="session_rebuilt")
                    link_id = f"lnk-{uuid.uuid4().hex[:10]}"
                    with contextlib.suppress(Exception):
                        await db_live_workers.append_provider_handle_link(
                            handle.dispatch_id,
                            {
                                "link_id": link_id,
                                "runtime": handle.session.runtime_type,
                                "native_session_id": lost_sid,
                                "replace_reason": replace_reason,
                                "created_at": datetime.now(timezone.utc).isoformat(),
                            },
                        )
                    fresh_spec = replace(handle.session_spec, resume_session_id=None)
                    prev_profile_id = getattr(getattr(handle.launch_settings, "profile", None), "id", None)
                    existing_for_catchup = await db_live_workers.get_dispatch(handle.dispatch_id) or {"id": handle.dispatch_id}
                    why_reason = (
                        f"provider session {lost_sid} exceeded context window"
                        if overflow_lost
                        else f"saved provider session {lost_sid} could not be resumed"
                    )
                    bundle = await _session_continuation.build_live_worker_catchup(
                        existing_for_catchup,
                        exclude_latest_prompt=current_prompt,
                        reason=why_reason,
                        runtime_root=self._runtime_root,
                        link_id=link_id,
                    )
                    rebuilt_session = await self._build_session(fresh_spec)
                    self._attach_replaced_session(
                        handle,
                        rebuilt_session,
                        new_spec=fresh_spec,
                        new_settings=getattr(rebuilt_session, "_looper_launch_settings", None),
                    )
                    new_profile_id = getattr(getattr(handle.launch_settings, "profile", None), "id", None)
                    if prev_profile_id != new_profile_id:
                        logger.info(
                            "live worker %s (%s): rebuild profile changed %r -> %r (allow_smart_routing=%s)",
                            handle.dispatch_id,
                            handle.seat_key,
                            prev_profile_id,
                            new_profile_id,
                            fresh_spec.allow_smart_routing,
                        )
                    retry_prompt = f"{bundle.prompt}\n\n{current_prompt}" if bundle is not None else current_prompt
                    result, attempt2_record_id, retry_telemetry, retry_budget_blocked = await _execute_attempt(
                        retry_prompt,
                        parent_record_id=attempt1_record_id,
                        extra_metadata={
                            "retry_reason": replace_reason,
                            "replaced_session_id": lost_sid,
                            "continuation_link_id": link_id,
                        },
                        record_prompt_snapshot=False,
                        notify_sinks_start=False,
                    )
                    if attempt2_record_id is not None:
                        final_record_id = attempt2_record_id
                    if retry_budget_blocked:
                        budget_blocked = True
                    for k in (
                        "cache_read_delta",
                        "total_in_delta",
                        "out_tok_delta",
                        "cache_create_delta",
                        "active_ms_delta",
                        "cold_ms",
                        "wasted_active_ms",
                        "wasted_turns",
                    ):
                        turn_telemetry[k] += retry_telemetry[k]
                    turn_telemetry["cost_delta"] = round(
                        turn_telemetry["cost_delta"] + retry_telemetry["cost_delta"], 10
                    )
                    turn_telemetry["wasted_cost_usd"] = round(
                        turn_telemetry["wasted_cost_usd"] + retry_telemetry["wasted_cost_usd"], 10
                    )
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    logger.warning("live worker %s (%s) continuation retry failed", handle.dispatch_id, handle.seat_key, exc_info=True)
                    result = LiveTurnResult(outcome="failed", summary=f"{type(exc).__name__}: {exc}", error=str(exc))

            if result.outcome == "succeeded" or journal_raw_events:
                from ..db import session_journal as _db_session_journal

                await _db_session_journal.record_turn_to_journal(
                    _db_session_journal.worker_scope(handle.dispatch_id),
                    user_text=current_prompt,
                    assistant_text=result.summary or None,
                    raw_events=journal_raw_events,
                    record_id=final_record_id,
                )

            cache_read_delta = turn_telemetry["cache_read_delta"]
            total_in_delta = turn_telemetry["total_in_delta"]
            out_tok_delta = turn_telemetry["out_tok_delta"]
            cache_create_delta = turn_telemetry["cache_create_delta"]
            cost_delta = turn_telemetry["cost_delta"]
            active_ms_delta = turn_telemetry["active_ms_delta"]
            cold_ms = turn_telemetry["cold_ms"]
            wasted_active_ms_delta = turn_telemetry["wasted_active_ms"]
            wasted_turns_delta = turn_telemetry["wasted_turns"]
            wasted_cost_delta = turn_telemetry["wasted_cost_usd"]
            is_fenced = bool(handle.fenced or self._handles.get(handle.dispatch_id) is not handle)

            if is_fenced:
                return

            auth_failure = (
                _classify_live_auth_failure(result.error, result.summary)
                if (not budget_blocked and result.outcome == "failed" and not result.interrupted)
                else None
            )
            if auth_failure is not None:
                recovered = await self._try_auth_failover(
                    handle,
                    auth_failure,
                    tried_pool_accounts=tried_pool_accounts,
                    tried_profiles=tried_profiles,
                    record_id=final_record_id,
                )
                if recovered:
                    continue

            sinks_to_finalize: list[Any] = []
            cancelled_pending_sinks: list[Any] = []
            updated_row: dict[str, Any] | None = None
            async with handle.lock:
                if (
                    handle.fenced
                    or self._handles.get(handle.dispatch_id) is not handle
                    or handle.generation != expected_gen
                    or handle.state in ("stopping", "released")
                ):
                    return
                existing = await db_live_workers.get_dispatch(handle.dispatch_id)
                prev_turns = int((existing or {}).get("turn_count") or 0)
                new_turn_count = prev_turns + 1
                prev_cached = int((existing or {}).get("cached_input_tokens") or 0)
                prev_total = int((existing or {}).get("total_input_tokens") or 0)
                prev_out = int((existing or {}).get("output_tokens") or 0)
                prev_cc = int((existing or {}).get("cache_creation_tokens") or 0)
                prev_cost = float((existing or {}).get("cost_usd") or 0.0)
                prev_active = int((existing or {}).get("active_ms") or 0)
                prev_cold = int((existing or {}).get("cold_start_ms") or 0)
                prev_wasted_ms = int((existing or {}).get("wasted_active_ms") or 0)
                prev_wasted_turns = int((existing or {}).get("wasted_turns") or 0)
                prev_wasted_cost = float((existing or {}).get("wasted_cost_usd") or 0.0)
                sid = result.session_id or handle.session.session_id or (existing or {}).get("provider_session_id")
                summary = result.summary or (existing or {}).get("last_summary") or ""
                files = result.files_modified or list((existing or {}).get("files_modified") or ())

                pending_patch = dict(handle.pending_receipt_patch)
                handle.pending_receipt_patch = {}
                pending_bm = handle.pending_bot_memory_markdown
                handle.pending_bot_memory_markdown = ""
                if result.outcome == "succeeded" and not result.interrupted and pending_patch:
                    handle.context_receipts.update(pending_patch)
                    if pending_bm:
                        handle.last_bot_memory_markdown = pending_bm
                    with contextlib.suppress(Exception):
                        await db_live_workers.update_context_receipts(
                            handle.dispatch_id,
                            handle.context_receipts,
                            expected_compaction_gen=handle.compaction_gen,
                        )
                telemetry_updates: dict[str, Any] = {
                    "provider_session_id": sid,
                    "turn_count": new_turn_count,
                    "cached_input_tokens": prev_cached + cache_read_delta,
                    "total_input_tokens": prev_total + total_in_delta,
                    "output_tokens": prev_out + out_tok_delta,
                    "cache_creation_tokens": prev_cc + cache_create_delta,
                    "cost_usd": round(prev_cost + cost_delta, 6),
                    "active_ms": prev_active + active_ms_delta,
                    "cold_start_ms": prev_cold + cold_ms,
                    "wasted_active_ms": prev_wasted_ms + wasted_active_ms_delta,
                    "wasted_turns": prev_wasted_turns + wasted_turns_delta,
                    "wasted_cost_usd": round(prev_wasted_cost + wasted_cost_delta, 6),
                    "last_outcome": result.outcome,
                    "last_summary": summary,
                    "files_modified": files,
                    **(
                        {"lease_owner": self._instance_id}
                        if getattr(self, "_instance_id", None) is not None
                        else {}
                    ),
                }

                if handle.pending_prompts and (budget_blocked or self._is_task_ended(handle.task_id, run_no=handle.task_run_no)):
                    for dropped in list(handle.pending_prompts):
                        dropped_turn = _coerce_queued_turn(dropped)
                        cancelled_pending_sinks.extend(dropped_turn.sinks)
                        dropped_turn.sinks.clear()
                    handle.pending_prompts.clear()

                sinks_to_finalize = list(current_turn.sinks)
                current_turn.sinks.clear()

                if handle.pending_prompts:
                    updated_row = await db_live_workers.update_dispatch(
                        handle.dispatch_id,
                        {**telemetry_updates, "state": "working"},
                    )
                    self._flush_dispatch_deltas(handle.dispatch_id)
                    if updated_row is not None:
                        self._publish_state(updated_row)
                    handle.turn_seq += 1
                    next_turn = _coerce_queued_turn(handle.pending_prompts.popleft())
                    handle.active_turn = next_turn
                    current_turn = next_turn
                    for sink in sinks_to_finalize:
                        with contextlib.suppress(Exception):
                            await sink.on_final(summary, "answered" if result.outcome == "succeeded" else "failed")
                    continue

                ttl = self._idle_ttl_override if self._idle_ttl_override is not None else await default_idle_ttl_seconds()
                idle_expires_at = None if handle.keep_open else (datetime.now(timezone.utc) + timedelta(seconds=ttl))
                auth_offline = bool(auth_failure is not None and result.outcome == "failed" and not result.interrupted)
                if auth_offline:
                    next_state = "released"
                else:
                    next_state = "failed" if (result.outcome == "failed" and not result.interrupted) else "idle"
                handle.state = next_state
                handle.last_idle_at = self._clock()
                handle.idle_expires_at = idle_expires_at if next_state == "idle" else None
                handle.append_event(
                    "error" if (next_state == "failed" or auth_offline) else "done",
                    summary[:500],
                    {
                        "stage": "turn_finished",
                        "outcome": result.outcome,
                        "interrupted": result.interrupted,
                        "state": next_state,
                        **({"auth_offline": True, "failure_cause": auth_failure.cause.value} if auth_offline else {}),
                    },
                )
                self._publish_delta(
                    task_id=delta_task_id,
                    dispatch_id=handle.dispatch_id,
                    seat_key=handle.seat_key,
                    kind="error" if (next_state == "failed" or auth_offline) else "done",
                    text=summary[:500],
                    meta={
                        "stage": "turn_finished",
                        "outcome": result.outcome,
                        "interrupted": result.interrupted,
                        "state": next_state,
                        **({"auth_offline": True, "failure_cause": auth_failure.cause.value} if auth_offline else {}),
                    },
                )
                updated_row = await db_live_workers.update_dispatch(
                    handle.dispatch_id,
                    {
                        **telemetry_updates,
                        "state": next_state,
                        "idle_expires_at": idle_expires_at if next_state == "idle" else None,
                        "ended_at": datetime.now(timezone.utc) if (next_state in ("failed", "released")) else None,
                    },
                )
                if updated_row is not None:
                    self._publish_state(updated_row)
                handle.active_turn = None
                if handle.chat_sinks:
                    sinks_to_finalize.extend(handle.chat_sinks)
                    handle.chat_sinks.clear()
                current_turn = None

            for sink in sinks_to_finalize:
                with contextlib.suppress(Exception):
                    await sink.on_final(
                        result.summary or "",
                        "answered" if result.outcome == "succeeded" else ("interrupted" if result.interrupted else "failed"),
                    )
            if cancelled_pending_sinks:
                drop_reason = "budget limit reached" if budget_blocked else "task ended"
                await self._finalize_sinks(cancelled_pending_sinks, drop_reason, "failed")

            if handle.task_id is not None:
                if handle.role_kind == "review":
                    self._signal_review_event(handle.task_id)
                elif handle.role_kind == "work" and result.outcome == "succeeded" and not result.interrupted:
                    self._maybe_schedule_async_review(handle.task_id, handle.dispatch_id, turn_count=new_turn_count)

            if handle.specialist_id and updated_row is not None and updated_row.get("specialist_id"):
                try:
                    await self._maybe_enqueue_specialist_distill(
                        updated_row,
                        outcome=result.outcome,
                        interrupted=result.interrupted,
                        summary=result.summary or "",
                    )
                except Exception:
                    logger.warning(
                        "live worker %s: failed to enqueue specialist memory distillation",
                        handle.dispatch_id,
                        exc_info=True,
                    )

            if handle.task_id is not None and handle.dispatch_kind == "task":
                from ..db import activity as db_activity

                if auth_offline:
                    err_text = (result.error or result.summary or "account/auth unavailable").strip()
                    first_err = err_text.splitlines()[0][:350]
                    await self._record_task_activity(
                        handle.task_id,
                        worker=f"@{handle.seat_key}",
                        kind="error",
                        category=db_activity.ActivityCategory.STEP_FAILED,
                        summary=f"Worker @{handle.seat_key} taken offline (auth unavailable): {first_err}"[:500],
                        detail=err_text if len(err_text) > 350 else None,
                        metadata={
                            "dispatch_id": handle.dispatch_id,
                            "seat_key": handle.seat_key,
                            "auth_offline": True,
                            "failure_cause": auth_failure.cause.value if auth_failure is not None else "login",
                        },
                    )
                    await self._append_task_progress(
                        handle.task_id,
                        now=f"Worker @{handle.seat_key} offline (auth unavailable)",
                        risks=first_err,
                    )
                elif next_state == "failed":
                    err_text = (result.error or result.summary or "worker turn failed").strip()
                    first_err = err_text.splitlines()[0][:350]
                    await self._record_task_activity(
                        handle.task_id,
                        worker=f"@{handle.seat_key}",
                        kind="error",
                        category=db_activity.ActivityCategory.STEP_FAILED,
                        summary=f"Worker @{handle.seat_key} failed: {first_err}"[:500],
                        detail=err_text if len(err_text) > 350 else None,
                        metadata={"dispatch_id": handle.dispatch_id, "seat_key": handle.seat_key},
                    )
                    await self._append_task_progress(
                        handle.task_id,
                        now=f"Worker @{handle.seat_key} failed",
                        risks=first_err,
                    )
                elif not result.interrupted:
                    done_text = (result.summary or "").strip()
                    first_done = done_text.splitlines()[0][:350] if done_text else "completed"
                    await self._record_task_activity(
                        handle.task_id,
                        worker=f"@{handle.seat_key}",
                        kind="phase",
                        category=db_activity.ActivityCategory.PROGRESS,
                        summary=f"Worker @{handle.seat_key} finished: {first_done}"[:500],
                        detail=done_text if len(done_text) > 350 else None,
                        metadata={"dispatch_id": handle.dispatch_id, "seat_key": handle.seat_key},
                    )
                    await self._append_task_progress(
                        handle.task_id,
                        done=f"@{handle.seat_key}: {first_done}",
                        now="Coordinator reviewing worker result",
                    )

            if auth_offline:
                if handle.task_id is not None and handle.dispatch_kind == "task":
                    prof_name = getattr(getattr(handle.launch_settings, "profile", None), "id", None) or (
                        handle.session_spec.profile_id if handle.session_spec else "default"
                    )
                    err_snippet = (result.error or result.summary or "auth unavailable").strip().replace("\n", " ")[:200]
                    self._schedule_operator_lead_wake(
                        handle.task_id,
                        (
                            f"seat @{handle.seat_key} (profile {prof_name}) was taken offline because its account/auth "
                            f"is unavailable ({err_snippet}). Do NOT retry this profile; dispatch a replacement worker "
                            f"on a healthy available profile or proceed with the remaining healthy seats."
                        ),
                        immediate=True,
                        reason="worker_auth_offline",
                    )
                await self._release_handle(handle.dispatch_id, persist=False)
            elif next_state == "failed":
                if handle.task_id is not None and handle.dispatch_kind == "task":
                    self._schedule_operator_lead_wake(
                        handle.task_id,
                        f"seat @{handle.seat_key} failed: {(result.error or result.summary or 'worker turn failed')[:200]}",
                        immediate=True,
                        reason="worker_failed",
                    )
                await self._release_handle(handle.dispatch_id, persist=False)
            else:
                if (
                    handle.task_id is not None
                    and handle.dispatch_kind == "task"
                    and handle.role_kind == "work"
                    and not result.interrupted
                ):
                    all_task_rows: list[dict[str, Any]] = []
                    with contextlib.suppress(Exception):
                        all_task_rows = await db_live_workers.list_dispatches(task_id=handle.task_id)
                    active_unapproved_reviewer = any(
                        r.get("role_kind") == "review"
                        and r.get("state") != "released"
                        and r.get("review_verdict") != "approved"
                        for r in all_task_rows
                    )
                    if not active_unapproved_reviewer:
                        remaining_working = [
                            r for r in all_task_rows if r.get("state") in ("starting", "working")
                        ]
                        all_done = len(remaining_working) == 0
                        sum_snippet = (result.summary or "").strip().replace("\n", " ")[:200]
                        note = (
                            f"seat @{handle.seat_key} finished"
                            + (f": {sum_snippet}" if sum_snippet else "")
                            + (" (all workers idle/done)" if all_done else f" ({len(remaining_working)} still working)")
                        )
                        self._schedule_operator_lead_wake(
                            handle.task_id,
                            note,
                            immediate=all_done,
                            reason="worker_completed",
                            delay_seconds=2.0,
                        )
                elif (
                    handle.task_id is not None
                    and handle.dispatch_kind == "task"
                    and handle.role_kind == "review"
                    and not result.interrupted
                ):
                    refreshed = None
                    all_task_rows = []
                    with contextlib.suppress(Exception):
                        refreshed = await db_live_workers.get_dispatch(handle.dispatch_id)
                        all_task_rows = await db_live_workers.list_dispatches(task_id=handle.task_id)
                    if refreshed is not None and refreshed.get("review_verdict") == "approved":
                        remaining_working = [
                            r for r in all_task_rows
                            if r.get("id") != handle.dispatch_id and r.get("state") in ("starting", "working")
                        ]
                        other_unapproved = any(
                            r.get("role_kind") == "review"
                            and r.get("id") != handle.dispatch_id
                            and r.get("state") not in ("released", "failed")
                            and r.get("review_verdict") != "approved"
                            for r in all_task_rows
                        )
                        if not remaining_working and not other_unapproved:
                            self._schedule_operator_lead_wake(
                                handle.task_id,
                                f"reviewer @{handle.seat_key} turn finished (approved)",
                                immediate=True,
                                reason="review_approved",
                                delay_seconds=1.0,
                            )
                await self._enforce_idle_lru(exclude_dispatch_id=handle.dispatch_id)

    async def _enforce_idle_lru(self, *, exclude_dispatch_id: str | None = None) -> None:
        cap = self._max_idle_override if self._max_idle_override is not None else await max_idle_total()
        idle_handles = [h for h in self._handles.values() if h.state == "idle"]
        if len(idle_handles) <= cap:
            return
        # Snapshot candidate (handle, turn_seq) pairs before awaiting room queries so a woken handle is never evicted.
        snapshot_candidates = [
            (h, h.turn_seq)
            for h in idle_handles
            if not h.keep_open and h.dispatch_id != exclude_dispatch_id
        ]
        # Prioritize evicting direct_chat first, then task seats without open room threads, then oldest idle.
        open_thread_seats: set[tuple[str, str]] = set()
        task_ids = {h.task_id for h, _ in snapshot_candidates if h.task_id and h.dispatch_kind == "task"}
        for tid in task_ids:
            try:
                rows = await db_room.messages(tid)
                for row in rows:
                    if row.get("resolved_by") is not None:
                        continue
                    if row.get("kind") == "question":
                        open_thread_seats.add((tid, str(row.get("sender_seat") or "")))
                        for aud in row.get("audience") or ():
                            open_thread_seats.add((tid, str(aud)))
            except Exception:
                pass

        def _eviction_key(pair: tuple[_LiveHandle, int]) -> tuple[int, float]:
            h, _ = pair
            if h.dispatch_kind == "direct_chat" or h.task_id is None:
                tier = 0
            elif (h.task_id, h.seat_key) not in open_thread_seats and (h.task_id, h.role_key) not in open_thread_seats:
                tier = 1
            else:
                tier = 2
            return (tier, h.last_idle_at)

        candidates = sorted(snapshot_candidates, key=_eviction_key)
        over = len(idle_handles) - cap
        evicted = 0
        for victim, victim_seq in candidates:
            if evicted >= over:
                break
            logger.info("evicting LRU idle live worker %s (%s)", victim.dispatch_id, victim.seat_key)
            if await self._evict_idle_handle(
                victim.dispatch_id,
                expected_handle=victim,
                expected_turn_seq=victim_seq,
                require_expired=False,
                reason="slot_evicted",
            ):
                evicted += 1

    async def _evict_idle_handle(
        self,
        dispatch_id: str,
        *,
        expected_handle: _LiveHandle | None = None,
        expected_turn_seq: int | None = None,
        now: datetime | None = None,
        require_expired: bool = False,
        reason: str = "idle_reaped",
    ) -> bool:
        """Conditionally evict an idle handle only if it is still idle, non-keep-open, and matches snapshot."""
        cutoff = now or datetime.now(timezone.utc)
        handle = self._handles.get(dispatch_id)
        if handle is not None:
            if expected_handle is not None and handle is not expected_handle:
                return False
            sinks_to_finalize: list[Any] = []
            claimed = False
            async with handle.lock:
                if (
                    self._handles.get(dispatch_id) is handle
                    and handle.state == "idle"
                    and not handle.keep_open
                    and not handle.pending_prompts
                    and (handle.turn_task is None or handle.turn_task.done())
                    and (expected_turn_seq is None or handle.turn_seq == expected_turn_seq)
                    and (
                        not require_expired
                        or (handle.idle_expires_at is not None and handle.idle_expires_at <= cutoff)
                    )
                ):
                    self._flush_dispatch_deltas(dispatch_id)
                    self._handles.pop(dispatch_id, None)
                    if handle.task_id is not None and self._by_seat.get((handle.task_id, handle.seat_key)) == dispatch_id:
                        self._by_seat.pop((handle.task_id, handle.seat_key), None)
                    self._archived_events[dispatch_id] = handle.events
                    self._archived_events.move_to_end(dispatch_id)
                    while len(self._archived_events) > 64:
                        self._archived_events.popitem(last=False)
                    handle.state = "released"
                    handle.idle_expires_at = None
                    handle.cancel_reason = reason
                    sinks_to_finalize = self._collect_handle_sinks(handle, clear=True)
                    claimed = True
            if not claimed:
                return False
            await self._finalize_sinks(sinks_to_finalize, "", "released")
            await self._stop_handle_resources(handle)
            row = await db_live_workers.release_idle_dispatch_if_still_idle(
                dispatch_id,
                require_expired_before=cutoff if require_expired else None,
            )
            if row is not None:
                self._publish_state(row)
            return True

        if expected_handle is not None:
            return False
        row = await db_live_workers.release_idle_dispatch_if_still_idle(
            dispatch_id,
            require_expired_before=cutoff if require_expired else None,
        )
        if row is not None:
            self._publish_state(row)
            return True
        return False

    async def _release_handle(
        self,
        dispatch_id: str,
        *,
        persist: bool = True,
        cleanup_worktree: bool = False,
        reason: str | None = None,
    ) -> dict[str, Any] | None:
        self._flush_dispatch_deltas(dispatch_id)
        current = asyncio.current_task()
        starting_task = self._starting_tasks.get(dispatch_id)
        handle = self._handles.get(dispatch_id)
        sinks_to_finalize: list[Any] = []
        if handle is not None:
            async with handle.lock:
                if self._handles.get(dispatch_id) is handle:
                    self._handles.pop(dispatch_id, None)
                if handle.task_id is not None and self._by_seat.get((handle.task_id, handle.seat_key)) == dispatch_id:
                    self._by_seat.pop((handle.task_id, handle.seat_key), None)
                self._archived_events[dispatch_id] = handle.events
                self._archived_events.move_to_end(dispatch_id)
                while len(self._archived_events) > 64:
                    self._archived_events.popitem(last=False)
                handle.state = "released"
                handle.idle_expires_at = None
                handle.cancel_reason = reason or "cancelled"
                sinks_to_finalize = self._collect_handle_sinks(handle, clear=True)
                if handle.starting_task is not None and starting_task is None:
                    starting_task = handle.starting_task
        if starting_task is not None and not starting_task.done() and starting_task is not current:
            starting_task.cancel()
            await asyncio.gather(starting_task, return_exceptions=True)
        if handle is not None:
            await self._finalize_sinks(sinks_to_finalize, "", "released")
            if handle.turn_task is not None and not handle.turn_task.done() and handle.turn_task is not current:
                handle.cancel_reason = reason or "cancelled"
                handle.turn_task.cancel()
                await asyncio.gather(handle.turn_task, return_exceptions=True)
            await self._stop_handle_resources(handle)
            if cleanup_worktree and handle.worktree_mode == "worktree" and handle.base_repo_dir:
                await self._archive_worktree_diff_before_cleanup(
                    dispatch_id=handle.dispatch_id,
                    work_dir=handle.work_dir,
                    base_repo=handle.base_repo_dir,
                    manager_id=handle.manager_id,
                    session_key=None,
                )
                await asyncio.to_thread(
                    _remove_worktree_under, self._live_root(), handle.base_repo_dir, handle.work_dir
                )
        if persist:
            row = await db_live_workers.update_dispatch(
                dispatch_id,
                {"state": "released", "idle_expires_at": None, "ended_at": datetime.now(timezone.utc)},
            )
            if cleanup_worktree and row is not None and handle is None:
                await self._cleanup_dispatch_worktree(row)
            if row is not None:
                self._publish_state(row)
            return row
        return await db_live_workers.get_dispatch(dispatch_id)

    # --- List / Read / Send / Stop ---

    async def consensus_status(self, task_id: str) -> dict[str, Any]:
        """Compute All-Seats Consensus for ``task_id`` across active seats and unresolved room concern threads."""
        await self.reconcile_orphaned_dispatches(task_id=task_id)
        rows = await db_live_workers.list_dispatches(task_id=task_id)
        working_seats = [
            str(r["seat_key"])
            for r in rows
            if r["state"] in ("starting", "working") and not self._is_orphan_row(r)
        ]
        agreed_seats: list[str] = []
        for r in rows:
            if r["state"] not in ("idle", "released") or r.get("last_outcome") == "failed":
                continue
            if r["role_kind"] == "review":
                if r.get("review_verdict") == "approved":
                    agreed_seats.append(str(r["seat_key"]))
            elif int(r.get("turn_count") or 0) > 0 or r.get("last_outcome") == "succeeded":
                agreed_seats.append(str(r["seat_key"]))
        any_work_done = any(
            r["role_kind"] == "work"
            and r.get("last_outcome") != "failed"
            and (int(r.get("turn_count") or 0) > 0 or r.get("last_outcome") == "succeeded")
            for r in rows
        )
        unapproved_active_reviewer = any(
            r["role_kind"] == "review"
            and r["state"] not in ("released", "failed")
            and (
                r.get("review_verdict") == "changes_requested"
                or (any_work_done and r.get("review_verdict") != "approved")
            )
            for r in rows
        )
        any_failed_active_seat = any(r["role_kind"] == "work" and r["state"] == "failed" for r in rows)
        open_concerns: list[dict[str, Any]] = []
        try:
            msgs = await db_room.messages(task_id)
        except Exception:
            msgs = []
        answered_ids = {
            qid
            for m in msgs
            if m.get("kind") == "answer"
            for qid in (m.get("reply_to"), *(m.get("answers_ids") or ()))
            if qid is not None
        }
        by_thread: dict[int, list[dict[str, Any]]] = {}
        for msg in msgs:
            tid = int(msg.get("thread_id") or msg["id"])
            by_thread.setdefault(tid, []).append(msg)
        for tid, group in by_thread.items():
            unresolved = [m for m in group if m.get("resolved_by") is None]
            if not unresolved:
                continue
            latest_authority_id = max(
                (int(m["id"]) for m in group if m.get("resolved_by") in ("coordinator", "operator")),
                default=-1,
            )
            unresolved_questions = [
                m
                for m in unresolved
                if m.get("kind") == "question"
                and m.get("sender_kind") in ("work", "review")
                and int(m["id"]) > latest_authority_id
            ]
            unresolved_cb = [
                m
                for m in unresolved
                if (m.get("delivery_state") == "circuit_broken" or m.get("reason") == "ping_pong_circuit_break")
                and int(m["id"]) > latest_authority_id
            ]
            unanswered_q = [q for q in unresolved_questions if int(q["id"]) not in answered_ids]
            if unanswered_q or unresolved_cb:
                latest_q = (unanswered_q or unresolved_questions or unresolved_cb)[-1]
                open_concerns.append({
                    "thread_id": tid,
                    "message_id": int(latest_q["id"]),
                    "from": str(latest_q["sender_seat"]),
                    "to": list(latest_q.get("audience") or ()),
                    "body_preview": str(latest_q.get("body") or "").strip()[:200],
                })
        return {
            "ready": (
                len(working_seats) == 0
                and len(open_concerns) == 0
                and not unapproved_active_reviewer
                and not any_failed_active_seat
            ),
            "agreed_seats": agreed_seats,
            "working_seats": working_seats,
            "open_concerns": open_concerns,
        }

    async def list_workers(self, task_id: str) -> dict[str, Any]:
        task = await db_live_workers.get_task_coordinator(task_id)
        if task is None:
            raise OpError(ErrorCode.NOT_FOUND, f"task {task_id!r} not found")
        rows = await db_live_workers.list_dispatches(task_id=task_id)
        glob_rev = await global_review_enabled()
        task_override = task.get("review_enabled")
        eff_rev = resolve_effective_review_enabled(task_override, glob_rev)
        consensus = await self.consensus_status(task_id)
        recent_room_messages: list[dict[str, Any]] = []
        try:
            msgs = await db_room.messages(task_id, limit=20, newest_first=True)
            for msg in reversed(msgs):
                recent_room_messages.append({
                    "id": int(msg["id"]),
                    "thread_id": int(msg.get("thread_id") or msg["id"]),
                    "sender_seat": str(msg.get("sender_seat") or ""),
                    "sender_kind": str(msg.get("sender_kind") or ""),
                    "kind": str(msg.get("kind") or "info"),
                    "audience": list(msg.get("audience") or ()),
                    "audience_all": bool(msg.get("audience_all")),
                    "reply_to": msg.get("reply_to"),
                    "delivery_state": msg.get("delivery_state"),
                    "resolved_by": msg.get("resolved_by"),
                    "body": str(msg.get("body") or "")[:500],
                    "created_at": _stamp(msg.get("created_at")) or "",
                })
        except Exception:
            logger.debug("could not read recent room messages for task %s", task_id, exc_info=True)
        return {
            "task_id": task_id,
            "coordinator_mode": str(task.get("coordinator_mode") or DEFAULT_COORDINATOR_MODE),
            "coordinator_session_key": task.get("coordinator_session_key"),
            "review_enabled": eff_rev,
            "global_review_enabled": glob_rev,
            "task_review_override": task_override,
            "consensus": consensus,
            "recent_room_messages": recent_room_messages,
            "workers": [serialize_worker(row, live_handle=self._handles.get(str(row["id"]))) for row in rows],
        }

    async def read_worker(self, dispatch_id: str, *, limit: int = 50) -> dict[str, Any]:
        row = await db_live_workers.get_dispatch(dispatch_id)
        if row is None:
            raise OpError(ErrorCode.NOT_FOUND, f"live worker dispatch {dispatch_id!r} not found")
        capped = max(1, min(int(limit or 50), EVENT_RING_SIZE))
        handle = self._handles.get(dispatch_id)
        ring = handle.events if handle is not None else self._archived_events.get(dispatch_id)
        events = list(ring)[-capped:] if ring else []
        if not events:
            try:
                persisted = await db_live_workers.list_events(dispatch_id, limit=capped)
                events = [
                    {
                        "seq": ev["seq"],
                        "kind": _canonical_event_kind(ev["kind"]),
                        "text": ev["text"],
                        "created_at": ev["created_at"],
                        "metadata": ev["metadata"],
                    }
                    for ev in persisted
                ]
            except Exception:
                logger.debug("could not read persisted events for live worker %s", dispatch_id, exc_info=True)
        room_messages: list[dict[str, Any]] = []
        if row.get("task_id") is not None:
            try:
                msgs = await db_room.messages(str(row["task_id"]), limit=min(capped, 50), newest_first=True)
                seat_key = str(row["seat_key"])
                role_key = str(row.get("role_key") or "")
                for msg in reversed(msgs):
                    sender = str(msg.get("sender_seat") or "")
                    audience = list(msg.get("audience") or ())
                    if sender == seat_key or bool(msg.get("audience_all")) or seat_key in audience or (role_key and role_key in audience):
                        room_messages.append({
                            "id": int(msg["id"]),
                            "sender_seat": sender,
                            "kind": str(msg.get("kind") or "info"),
                            "body": str(msg.get("body") or ""),
                            "created_at": _stamp(msg.get("created_at")) or "",
                        })
            except Exception:
                logger.debug("could not read room messages for live worker %s", dispatch_id, exc_info=True)
        system_prompt = await asyncio.to_thread(self._read_system_prompt_for_row, row)
        worker_payload = serialize_worker(row, live_handle=handle)
        worker_payload["system_prompt"] = system_prompt
        return {
            "worker": worker_payload,
            "events": events,
            "room_messages": room_messages,
        }

    async def _resolve_targets(self, task_id: str, to: str) -> list[dict[str, Any]]:
        rows = await db_live_workers.list_dispatches(task_id=task_id)
        target = to.strip()
        if not target:
            raise OpError(ErrorCode.INVALID, "to must be non-empty")
        if target == "@all":
            return [r for r in rows if r["state"] in ("starting", "working", "idle")]
        if target == "@idle":
            return [r for r in rows if r["state"] == "idle"]
        if target.startswith("@"):
            role = target[1:]
            return [
                r for r in rows
                if r["state"] in ("starting", "working", "idle")
                and (r["seat_key"] == role or r["role_key"] == role or r["role_kind"] == role)
            ]
        for row in rows:
            if row["id"] == target or row["seat_key"] == target:
                return [row]
        return []

    async def send_to_worker(
        self,
        *,
        task_id: str,
        to: str,
        body: str,
        kind: str = "instruct",
        delivery: str = "steer",
        interrupt: bool = False,
        keep_open: bool | None = None,
        reply_to: int | None = None,
        resolved: bool | None = None,
    ) -> dict[str, Any]:
        text = body.strip()
        if not text:
            raise OpError(ErrorCode.INVALID, "body must be non-empty")
        if delivery == "interrupt":
            interrupt = True
        targets = await self._resolve_targets(task_id, to)

        if (kind == "room" or reply_to is not None) and self._room is not None:
            room_on = False
            with contextlib.suppress(Exception):
                room_on = await self._room.enabled(task_id)
            if room_on:
                target_str = to.strip()
                if target_str == "@all":
                    room_to = ["all"]
                    matched_ids = [str(r["id"]) for r in targets]
                elif targets:
                    room_to = [str(r["seat_key"]) for r in targets]
                    matched_ids = [str(r["id"]) for r in targets]
                else:
                    token = target_str.lstrip("@")
                    all_rows = await db_live_workers.list_dispatches(task_id=task_id)
                    historical = [
                        r for r in all_rows
                        if r["id"] == target_str
                        or r["seat_key"] == token
                        or r["role_key"] == token
                        or r["role_kind"] == token
                    ]
                    if not historical:
                        raise OpError(ErrorCode.NOT_FOUND, f"no live worker matching {to!r} in task {task_id!r}")
                    room_to = list(dict.fromkeys(str(r["seat_key"]) for r in historical))
                    matched_ids = [str(r["id"]) for r in historical]
                is_question_reply = False
                if reply_to is not None:
                    replied_msg: Mapping[str, Any] | None = None
                    try:
                        replied_msg = await db_room.get(task_id, int(reply_to))
                    except Exception:
                        replied_msg = {"kind": "question"}
                        with contextlib.suppress(Exception):
                            for m in await db_room.messages(task_id):
                                if int(m.get("id") or -1) == int(reply_to):
                                    replied_msg = m
                                    break
                    is_question_reply = replied_msg is not None and replied_msg.get("kind") == "question"
                room_kind = "answer" if is_question_reply else ("announce" if room_to == ["all"] else "info")
                room_post = await self._room.post(
                    task_id,
                    Seat(PLANNER, PLANNER, MemberKind.PLANNER),
                    kind=room_kind,
                    body=text,
                    to=room_to,
                    reply_to=int(reply_to) if reply_to is not None else None,
                    resolved=resolved,
                )
                return {
                    "task_id": task_id,
                    "matched_dispatches": matched_ids,
                    "delivery_mode": "room_posted",
                    "delivery_modes": ["room_posted" for _ in matched_ids],
                    "interrupt_statuses": ["room_posted" for _ in matched_ids],
                    "room_message": room_post,
                }
        if not targets:
            raise OpError(ErrorCode.NOT_FOUND, f"no live worker matching {to!r} in task {task_id!r}")
        start_token = self._begin_starting_op("send to live worker")
        try:
            return await self._send_to_worker_targets(
                task_id=task_id,
                to=to,
                targets=targets,
                text=text,
                kind=kind,
                delivery=delivery,
                interrupt=interrupt,
                keep_open=keep_open,
            )
        finally:
            self._end_starting_op(start_token)

    async def _send_to_worker_targets(
        self,
        *,
        task_id: str,
        to: str,
        targets: Sequence[Mapping[str, Any]],
        text: str,
        kind: str,
        delivery: str,
        interrupt: bool,
        keep_open: bool | None,
    ) -> dict[str, Any]:
        formatted = f"[{kind.upper()}] {text}" if kind and kind != "instruct" else text
        matched_ids: list[str] = []
        delivery_modes: list[str] = []
        interrupt_statuses: list[str] = []
        fallback_reasons: list[str | None] = []
        self._message_seq += 1
        message_id = self._message_seq

        for row in targets:
            did = str(row["id"])
            matched_ids.append(did)
            if keep_open is not None:
                await db_live_workers.update_dispatch(did, {"keep_open": bool(keep_open)})
            handle = self._handles.get(did)
            if handle is not None:
                async with handle.lock:
                    if keep_open is not None:
                        handle.keep_open = bool(keep_open)
                        if handle.keep_open:
                            handle.idle_expires_at = None

                    if handle.state == "idle" and self._handles.get(did) is handle:
                        updated_row = await db_live_workers.update_dispatch(
                            did,
                            {"state": "working", "idle_expires_at": None, "lease_owner": self._instance_id},
                        )
                        ev_kind = "room" if kind == "room" else "turn_start"
                        handle.append_event(ev_kind, formatted[:500], {"kind": kind, "message_id": message_id})
                        if self._launch_turn_locked(handle, _QueuedTurn(prompt=formatted, message_id=str(message_id))):
                            self.clear_coordinator_retry(task_id)
                            if updated_row is not None:
                                self._publish_state(updated_row)
                            delivery_modes.append("dispatched_idle")
                            interrupt_statuses.append("dispatched_idle")
                            fallback_reasons.append("worker_idle" if delivery == "steer" else None)
                            continue

                    if self._is_driver_alive(handle):
                        if interrupt:
                            expected_seq = handle.turn_seq
                            handle.pending_prompts.append(_QueuedTurn(prompt=formatted, message_id=str(message_id)))
                            interrupted = await handle.session.interrupt() if handle.turn_seq == expected_seq else False
                            handle.append_event("interrupt", formatted[:500], {"interrupted": interrupted, "message_id": message_id})
                            mode = "interrupted" if interrupted else "queued_after_turn"
                            delivery_modes.append(mode)
                            interrupt_statuses.append(mode)
                            fallback_reasons.append(None)
                            continue

                        if delivery == "steer" and handle.session.can_steer:
                            res = await handle.session.steer(formatted)
                            if res is DeliveryResult.ACCEPTED:
                                handle.append_event("steer", formatted[:500], {"kind": kind, "message_id": message_id})
                                self._publish_delta(
                                    task_id=task_id,
                                    dispatch_id=did,
                                    seat_key=handle.seat_key,
                                    kind="steer",
                                    text=formatted[:500],
                                    meta={"kind": kind, "message_id": message_id},
                                )
                                delivery_modes.append("steered")
                                interrupt_statuses.append("steered")
                                fallback_reasons.append(None)
                                continue
                            handle.pending_prompts.append(_QueuedTurn(prompt=formatted, message_id=str(message_id)))
                            handle.append_event("turn_start", formatted[:500], {"stage": "queued", "kind": kind, "message_id": message_id})
                            delivery_modes.append("queued_after_turn")
                            interrupt_statuses.append("queued_after_turn")
                            fallback_reasons.append("runtime_no_mid_turn_input")
                            continue

                        if delivery == "steer" and handle.session.transport_mode == "duplex_chat":
                            expected_seq = handle.turn_seq
                            handle.pending_prompts.append(_QueuedTurn(prompt=formatted, message_id=str(message_id)))
                            interrupted = await handle.session.interrupt() if handle.turn_seq == expected_seq else False
                            handle.append_event("interrupt", formatted[:500], {"stage": "soft_preempt", "interrupted": interrupted, "message_id": message_id})
                            delivery_modes.append("soft_preempted" if interrupted else "queued_after_turn")
                            interrupt_statuses.append("interrupted" if interrupted else "queued_after_turn")
                            fallback_reasons.append("runtime_no_mid_turn_input")
                            continue

                        handle.pending_prompts.append(_QueuedTurn(prompt=formatted, message_id=str(message_id)))
                        handle.append_event("turn_start", formatted[:500], {"stage": "queued", "kind": kind, "message_id": message_id})
                        delivery_modes.append("queued_after_turn")
                        interrupt_statuses.append("queued_after_turn")
                        fallback_reasons.append("runtime_no_mid_turn_input" if delivery == "steer" else None)
                        continue

                    if handle.state == "working" and self._handles.get(did) is handle:
                        # Driver already exited; evict dead handle before cold-resuming.
                        self._handles.pop(did, None)
                        if self._by_seat.get((task_id, handle.seat_key)) == did:
                            self._by_seat.pop((task_id, handle.seat_key), None)
                        handle.state = "failed"

            # Released or cold row: resume with stored provider_session_id!
            task = await db_tasks.get_task(task_id)
            if task is None:
                raise OpError(ErrorCode.NOT_FOUND, f"task {task_id!r} not found")
            item = {
                "seat_key": row["seat_key"],
                "role_kind": row["role_kind"],
                "role_key": row["role_key"],
                "role_charter": row.get("role_charter") or "",
                "title": row.get("title") or row["seat_key"],
                "spec": formatted,
                "profile_id": row.get("profile_id"),
                "worktree_mode": row.get("worktree_mode") or "shared",
                "work_dir": row.get("workspace_id") or row["work_dir"],
                "owned_paths": list(row.get("owned_paths") or ()),
                "keep_open": bool(row.get("keep_open") if keep_open is None else keep_open),
                "review_mode": row.get("review_mode") or "async",
                "reuse_existing": True,
                "fresh_session": False,
            }
            await self._start_or_reuse_seat(
                task=task,
                manager_id=str(row["manager_id"]),
                coordinator_session_key=str(row["coordinator_session_key"]),
                item=item,
                existing=row,
            )
            self.clear_coordinator_retry(task_id)
            delivery_modes.append("resumed")
            interrupt_statuses.append("resumed")
            fallback_reasons.append("worker_idle" if delivery == "steer" else None)

        unique_reasons = [r for r in fallback_reasons if r is not None]
        return {
            "task_id": task_id,
            "to": to,
            "matched_dispatches": matched_ids,
            "delivery_mode": delivery_modes[0] if len(set(delivery_modes)) == 1 else "mixed",
            "interrupt_status": interrupt_statuses[0] if len(set(interrupt_statuses)) == 1 else "mixed",
            "fallback_reason": unique_reasons[0] if unique_reasons else None,
            "message_id": message_id,
        }

    def is_dispatch_fenced(self, dispatch_id: str) -> bool:
        """True when ``dispatch_id`` was abandoned/fenced and its late mutations must be rejected."""
        return dispatch_id in self._fenced_dispatches

    def _record_fenced_dispatch(self, dispatch_id: str, reason: str, *, run_id: str | None = None) -> None:
        self._fenced_dispatches[dispatch_id] = reason
        self._fenced_dispatches.move_to_end(dispatch_id)
        while len(self._fenced_dispatches) > 2048:
            self._fenced_dispatches.popitem(last=False)
        if run_id:
            self._fenced_run_ids.add(run_id)
            if len(self._fenced_run_ids) > 4096:
                self._fenced_run_ids.clear()

    async def _abandon_dispatch(
        self,
        row: Mapping[str, Any],
        *,
        task_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Immediately fence an unresponsive dispatch so its seat can be re-dispatched without blocking."""
        did = str(row["id"])
        seat = str(row["seat_key"])
        clean_reason = (str(reason or "").strip() or "abandoned and fenced by coordinator")[:1000]
        handle = self._handles.pop(did, None)
        if self._by_seat.get((task_id, seat)) == did:
            self._by_seat.pop((task_id, seat), None)
        self._record_fenced_dispatch(did, clean_reason, run_id=handle.run_id if handle is not None else None)
        if handle is not None:
            handle.fenced = True
            handle.state = "failed"
            handle.idle_expires_at = None
            sinks_to_fail = self._collect_handle_sinks(handle, clear=True)
            handle.append_event("error", clean_reason, {"stage": "abandoned", "fenced": True})
            self._archived_events[did] = deque(handle.events, maxlen=EVENT_RING_SIZE)
            self._archived_events.move_to_end(did)
            while len(self._archived_events) > 256:
                self._archived_events.popitem(last=False)
            if sinks_to_fail:
                await self._finalize_sinks(sinks_to_fail, clean_reason, "failed")
            st = handle.starting_task or self._starting_tasks.get(did)
            if st is not None and not st.done() and st is not asyncio.current_task():
                st.cancel()

            async def _best_effort_stop() -> None:
                try:
                    async with asyncio.timeout(5.0):
                        with contextlib.suppress(Exception):
                            await handle.session.interrupt()
                        with contextlib.suppress(Exception):
                            await handle.session.stop()
                except TimeoutError:
                    logger.warning("abandoned live worker %s (%s) did not stop within 5s; left fenced", did, seat)
                finally:
                    t = handle.turn_task
                    if t is not None and not t.done():
                        t.cancel()

            bg = asyncio.create_task(_best_effort_stop(), name=f"live-abandon:{did}")
            self._abandon_tasks.add(bg)
            bg.add_done_callback(self._abandon_tasks.discard)

        updated = await db_live_workers.update_dispatch(
            did,
            {
                "state": "failed",
                "last_outcome": "failed",
                "last_summary": f"[abandoned] {clean_reason}"[:1000],
                "ended_at": datetime.now(timezone.utc),
                "idle_expires_at": None,
            },
        )
        if updated is not None:
            self._publish_state(updated)
        self._signal_review_event(task_id)
        return {"dispatch_id": did, "seat_key": seat, "state": "failed", "fenced": True}

    async def stop_workers(
        self,
        *,
        task_id: str,
        dispatch_id: str | None = None,
        action: str = "release",
        reason: str | None = None,
    ) -> dict[str, Any]:
        if action not in ("interrupt", "release", "kill", "abandon"):
            raise OpError(ErrorCode.INVALID, "action must be 'interrupt', 'release', 'kill', or 'abandon'")
        if dispatch_id:
            row = await db_live_workers.get_dispatch(dispatch_id)
            if row is None or str(row["task_id"]) != task_id:
                raise OpError(ErrorCode.NOT_FOUND, f"live worker dispatch {dispatch_id!r} not found in task {task_id!r}")
            descendants: list[dict[str, Any]] = []
            try:
                descendants = await db_bot_sessions.list_descendant_dispatches(
                    parent_dispatch_id=dispatch_id, active_only=True
                )
            except Exception:
                descendants = []
            active_descendants = [
                d for d in descendants if d.get("state") in ("starting", "working", "idle", "stopping")
            ]
            targets = [*active_descendants, row]
        else:
            targets = list(await db_live_workers.list_dispatches(
                task_id=task_id,
                states=("starting", "working", "idle", "stopping"),
            ))
            targets.sort(key=lambda r: int(r.get("tree_depth") or 1), reverse=True)
            seen_ids = {str(r["id"]) for r in targets}
            for h in list(self._handles.values()):
                if h.task_id == task_id and h.dispatch_id not in seen_ids:
                    targets.append({"id": h.dispatch_id, "seat_key": h.seat_key, "state": h.state})
                    seen_ids.add(h.dispatch_id)

        stopped: list[dict[str, Any]] = []
        for row in targets:
            did = str(row["id"])
            seat = str(row["seat_key"])
            handle = self._handles.get(did)
            if action == "abandon":
                stopped.append(await self._abandon_dispatch(row, task_id=task_id, reason=reason))
            elif action == "interrupt":
                if handle is not None:
                    async with handle.lock:
                        if handle.state == "working":
                            await handle.session.interrupt()
                            handle.append_event("interrupt", "interrupted by stop_workers")
                refreshed = await db_live_workers.get_dispatch(did)
                stopped.append({"dispatch_id": did, "seat_key": seat, "state": str((refreshed or row)["state"])})
            else:
                updated = await self._release_handle(
                    did,
                    persist=True,
                    cleanup_worktree=(action == "kill"),
                    reason=reason or "worker_stopped",
                )
                stopped.append({"dispatch_id": did, "seat_key": seat, "state": str((updated or {}).get("state") or "released")})

        return {"task_id": task_id, "stopped": stopped}

    # --- Optional + Async Non-Blocking Live Reviewer & Finish-Only Convergence ---

    def _signal_review_event(self, task_id: str) -> None:
        ev = self._review_events.get(task_id)
        if ev is not None:
            ev.set()

    def _maybe_schedule_async_review(self, task_id: str, work_dispatch_id: str, *, turn_count: int | None = None) -> None:
        if turn_count is not None:
            dedup_key = (work_dispatch_id, turn_count)
            if dedup_key in self._scheduled_reviews:
                return
            self._scheduled_reviews.add(dedup_key)
            if len(self._scheduled_reviews) > 1024:
                self._scheduled_reviews.clear()
        expected_gen = self._review_generation.get(task_id, 0)
        task = asyncio.create_task(
            self._dispatch_async_review_if_configured(task_id, work_dispatch_id, expected_gen=expected_gen),
            name=f"live-async-review:{task_id}:{work_dispatch_id}",
        )
        bucket = self._review_tasks.setdefault(task_id, set())
        bucket.add(task)
        task.add_done_callback(lambda t: bucket.discard(t))

    async def _dispatch_async_review_if_configured(
        self,
        task_id: str,
        work_dispatch_id: str,
        *,
        expected_gen: int | None = None,
    ) -> None:
        if self._is_draining():
            return
        if expected_gen is not None and self._review_generation.get(task_id, 0) != expected_gen:
            return
        task = await db_live_workers.get_task_coordinator(task_id)
        if task is not None and task.get("review_enabled") is False:
            return
        reviewers = await db_live_workers.list_dispatches(task_id=task_id, role_kind="review")
        async_reviewers = [r for r in reviewers if r.get("review_mode") == "async" and r.get("state") not in ("failed", "released")]
        if not async_reviewers:
            return
        work_row = await db_live_workers.get_dispatch(work_dispatch_id)
        if work_row is None:
            return
        for rev in async_reviewers:
            rev_id = str(rev["id"])
            diff_text, head_sha = await asyncio.to_thread(
                _git_incremental_diff,
                str(work_row["work_dir"]),
                rev.get("last_reviewed_sha"),
            )
            # Re-check generation, review_enabled, and reviewer state AFTER blocking diff I/O so stale
            # schedules never overwrite a newer approval or resurrect a toggled-off reviewer.
            if expected_gen is not None and self._review_generation.get(task_id, 0) != expected_gen:
                return
            refreshed_task = await db_live_workers.get_task_coordinator(task_id)
            if refreshed_task is not None and refreshed_task.get("review_enabled") is False:
                return
            refreshed_rev = await db_live_workers.get_dispatch(rev_id)
            if refreshed_rev is None or refreshed_rev["state"] in ("failed", "released"):
                continue
            await db_live_workers.update_dispatch(rev_id, {"review_verdict": "pending"})
            prompt_lines = [
                f"[ASYNC DELTA REVIEW] Work seat `{work_row['seat_key']}` reported progress.",
                f"Summary: {work_row.get('last_summary') or '(no summary)'}",
            ]
            if work_row.get("files_modified"):
                prompt_lines.append("Files modified: " + ", ".join(work_row["files_modified"]))
            if head_sha:
                prompt_lines.append(f"Current HEAD: {head_sha}")
            if diff_text:
                prompt_lines.extend(["", "Incremental diff:", "```diff", diff_text, "```"])
            prompt_lines.append(
                f"Call looper_worker_done(verdict='approved'|'changes_requested', target_seat='{work_row['seat_key']}', "
                f"reviewed_sha='{head_sha or ''}', summary=...) when done."
            )
            try:
                await self.send_to_worker(
                    task_id=task_id,
                    to=rev_id,
                    body="\n".join(prompt_lines),
                    kind="review",
                    delivery="steer",
                )
            except Exception:
                logger.warning("task %s: failed to dispatch async review to %s", task_id, rev["seat_key"], exc_info=True)

    async def record_worker_done(
        self,
        *,
        task_id: str,
        seat_key: str,
        outcome: str = "succeeded",
        summary: str = "",
        files_modified: Sequence[str] = (),
        verdict: str | None = None,
        reviewed_sha: str | None = None,
        target_seat: str | None = None,
    ) -> dict[str, Any]:
        row = await db_live_workers.get_dispatch_by_seat(task_id, seat_key)
        if row is None:
            raise OpError(ErrorCode.NOT_FOUND, f"live worker seat {seat_key!r} not found in task {task_id!r}")
        did = str(row["id"])
        if self.is_dispatch_fenced(did) or str(row.get("last_summary") or "").startswith("[abandoned]"):
            raise OpError(ErrorCode.CONFLICT, f"live worker dispatch {did!r} was abandoned and fenced")
        files = [str(f).strip() for f in files_modified if str(f).strip()]
        updates: dict[str, Any] = {
            "last_outcome": "failed" if outcome == "failed" else "succeeded",
            "last_summary": summary,
        }
        if files:
            updates["files_modified"] = files

        handle = self._handles.get(did)
        if handle is not None:
            handle.append_event("done", summary[:500], {"stage": "worker_done", "outcome": outcome, "verdict": verdict})

        result_extra: dict[str, Any] = {}
        if row["role_kind"] == "review":
            clean_reviewed_sha: str | None = None
            if reviewed_sha is not None and str(reviewed_sha).strip():
                cand = str(reviewed_sha).strip()
                if _GIT_SHA_RE.fullmatch(cand) is None:
                    raise OpError(
                        ErrorCode.INVALID,
                        f"reviewed_sha must be a 4-64 character hex git commit SHA (got {reviewed_sha!r})",
                    )
                clean_reviewed_sha = cand
            eff_verdict = verdict if verdict in ("approved", "changes_requested") else (
                "approved" if outcome == "succeeded" else "changes_requested"
            )
            updates["review_verdict"] = eff_verdict
            if eff_verdict == "approved":
                # Supersede any stale async review tasks queued before this explicit approval.
                self._review_generation[task_id] = self._review_generation.get(task_id, 0) + 1
                work_target = await self._pick_work_target(task_id, target_seat)
                sha_dir = str((work_target or row)["work_dir"])
                sha = clean_reviewed_sha or await asyncio.to_thread(_git_head_sha, sha_dir)
                if sha:
                    updates["last_reviewed_sha"] = sha
                # Reset per-cycle fast_fix_rounds WITHOUT resetting monotonic total_fast_fix_rounds!
                updates["fast_fix_rounds"] = 0
                if row.get("first_pass_approved") is None:
                    updates["first_pass_approved"] = (
                        int(row.get("total_fast_fix_rounds") or 0) == 0
                        and int(row.get("review_rejections") or 0) == 0
                    )
                updated = await db_live_workers.update_dispatch(did, updates)
                if work_target is not None and work_target.get("first_pass_approved") is None:
                    await db_live_workers.update_dispatch(
                        str(work_target["id"]),
                        {
                            "first_pass_approved": (
                                int(work_target.get("total_fast_fix_rounds") or 0) == 0
                                and int(work_target.get("review_rejections") or 0) == 0
                            )
                        },
                    )
                self._signal_review_event(task_id)
                result_extra["review_verdict"] = "approved"
                all_task_rows: list[dict[str, Any]] = []
                with contextlib.suppress(Exception):
                    all_task_rows = await db_live_workers.list_dispatches(task_id=task_id)
                other_working = any(
                    r.get("id") != did and r.get("state") in ("starting", "working")
                    for r in all_task_rows
                )
                other_unapproved = any(
                    r.get("role_kind") == "review"
                    and r.get("id") != did
                    and r.get("state") not in ("released", "failed")
                    and r.get("review_verdict") != "approved"
                    for r in all_task_rows
                )
                if not other_working and not other_unapproved:
                    self._schedule_operator_lead_wake(
                        task_id,
                        f"reviewer @{seat_key} approved: {(summary or 'approved').strip()[:180]}",
                        immediate=True,
                        reason="review_approved",
                    )
                await self._mirror_done_to_room(
                    task_id=task_id,
                    seat_key=seat_key,
                    role_kind="review",
                    outcome=outcome,
                    summary=summary,
                    files=files,
                    review_verdict="approved",
                )
            else:
                rounds = int(row.get("fast_fix_rounds") or 0)
                total_ff = int(row.get("total_fast_fix_rounds") or 0)
                rejections = int(row.get("review_rejections") or 0)
                updates["review_rejections"] = rejections + 1
                updates["first_pass_approved"] = False
                work_target = await self._pick_work_target(task_id, target_seat)
                if work_target is not None:
                    await db_live_workers.update_dispatch(
                        str(work_target["id"]),
                        {"first_pass_approved": False},
                    )
                if rounds < MAX_FAST_FIX_ROUNDS:
                    updates["fast_fix_rounds"] = rounds + 1
                    updates["total_fast_fix_rounds"] = total_ff + 1
                    updated = await db_live_workers.update_dispatch(did, updates)
                    self._signal_review_event(task_id)
                    if work_target is not None:
                        fast_fix_body = (
                            f"[REVIEW FAST-FIX round {rounds + 1}/{MAX_FAST_FIX_ROUNDS} from {seat_key}]\n"
                            f"{summary or 'Changes requested by reviewer.'}"
                        )
                        send_res = await self.send_to_worker(
                            task_id=task_id,
                            to=str(work_target["id"]),
                            body=fast_fix_body,
                            kind="fast_fix",
                            delivery="steer",
                        )
                        result_extra["fast_fix_dispatched"] = True
                        result_extra["fast_fix_round"] = rounds + 1
                        result_extra["fast_fix_target"] = work_target["seat_key"]
                        result_extra["fast_fix_delivery"] = send_res["delivery_mode"]
                    await self._mirror_done_to_room(
                        task_id=task_id,
                        seat_key=seat_key,
                        role_kind="review",
                        outcome=outcome,
                        summary=summary,
                        files=files,
                        review_verdict="changes_requested",
                        target_seat=str(work_target["seat_key"]) if work_target is not None else None,
                        fast_fix_round=rounds + 1,
                    )
                else:
                    updated = await db_live_workers.update_dispatch(did, updates)
                    self._signal_review_event(task_id)
                    woke = await self.wake_coordinator(
                        task_id,
                        reason="review_escalation",
                        summary=(
                            f"Reviewer {seat_key} requested changes after {rounds} fast-fix rounds "
                            f"(circuit breaker reached): {summary}"
                        ),
                    )
                    result_extra["escalated_to_coordinator"] = True
                    result_extra["coordinator_woken"] = woke
                    await self._mirror_done_to_room(
                        task_id=task_id,
                        seat_key=seat_key,
                        role_kind="review",
                        outcome=outcome,
                        summary=summary,
                        files=files,
                        review_verdict="changes_requested",
                        target_seat=str(work_target["seat_key"]) if work_target is not None else None,
                        fast_fix_round=rounds,
                    )
        else:
            if outcome == "failed" and row.get("first_pass_approved") is None:
                updates["first_pass_approved"] = False
            updated = await db_live_workers.update_dispatch(did, updates)
            if outcome == "succeeded":
                turn_no = int((updated or row).get("turn_count") or 0)
                # When called mid-turn (handle.state == "working"), DB turn_count has not yet been
                # incremented by _run_turn_loop, which will record turn_no + 1 upon turn completion.
                effective_turn = (turn_no + 1) if (handle is not None and handle.state == "working") else turn_no
                self._maybe_schedule_async_review(task_id, did, turn_count=effective_turn)
                result_extra["async_review_triggered"] = True
            await self._mirror_done_to_room(
                task_id=task_id,
                seat_key=seat_key,
                role_kind="work",
                outcome=outcome,
                summary=summary,
                files=files,
            )

        self._publish_state(updated or row)
        from ..db import activity as db_activity

        done_line = (summary or "").strip().splitlines()[0][:350] if (summary or "").strip() else outcome
        verdict_suffix = f" ({result_extra['review_verdict']})" if result_extra.get("review_verdict") else ""
        is_failed = outcome == "failed" or result_extra.get("review_verdict") == "changes_requested"
        await self._record_task_activity(
            task_id,
            worker=f"@{seat_key}",
            kind="error" if outcome == "failed" else "phase",
            category=db_activity.ActivityCategory.STEP_FAILED if outcome == "failed" else db_activity.ActivityCategory.PROGRESS,
            summary=f"Worker @{seat_key} reported done{verdict_suffix}: {done_line}"[:500],
            detail=summary if summary and len(summary) > 350 else None,
            metadata={"dispatch_id": did, "seat_key": seat_key, "outcome": outcome, **({"verdict": verdict} if verdict else {})},
        )
        await self._append_task_progress(
            task_id,
            done="" if is_failed else f"@{seat_key}{verdict_suffix}: {done_line}",
            now=f"@{seat_key} reported {outcome}{verdict_suffix}",
            risks=done_line if is_failed else "",
        )
        return {
            "task_id": task_id,
            "dispatch_id": did,
            "seat_key": seat_key,
            "recorded": True,
            "worker": serialize_worker(updated or row, live_handle=self._handles.get(str((updated or row)["id"]))),
            **result_extra,
        }

    async def _pick_work_target(self, task_id: str, target_seat: str | None) -> dict[str, Any] | None:
        if target_seat:
            exact = await db_live_workers.get_dispatch_by_seat(task_id, target_seat)
            if exact is not None and exact["role_kind"] == "work":
                return exact
        workers = await db_live_workers.list_dispatches(task_id=task_id, role_kind="work")
        if not workers:
            return None
        active = [w for w in workers if w["state"] in ("working", "idle", "starting")]
        pool = active or workers
        return sorted(pool, key=lambda r: str(r.get("updated_at") or ""), reverse=True)[0]

    async def finish_task(
        self,
        *,
        task_id: str,
        status: str,
        summary: str,
        release_workers: bool = True,
        skip_pending_review: bool = False,
        override_consensus: bool = False,
        convergence_timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        if status not in ("completed", "failed"):
            raise OpError(ErrorCode.INVALID, "status must be 'completed' or 'failed'")
        task = await db_live_workers.get_task_coordinator(task_id)
        if task is None:
            raise OpError(ErrorCode.NOT_FOUND, f"task {task_id!r} not found")

        consensus = await self.consensus_status(task_id)
        failed_work_seats = [
            str(r["seat_key"])
            for r in await db_live_workers.list_dispatches(task_id=task_id, role_kind="work")
            if r.get("state") == "failed"
        ]
        if status == "completed" and not override_consensus and (
            consensus["open_concerns"] or consensus["working_seats"] or failed_work_seats
        ):
            reasons: list[str] = []
            if consensus["working_seats"]:
                reasons.append(f"seats still running ({', '.join(consensus['working_seats'])})")
            if failed_work_seats:
                reasons.append(f"failed work seat(s) ({', '.join(failed_work_seats)})")
            if consensus["open_concerns"]:
                reasons.append(f"{len(consensus['open_concerns'])} open room concern(s)")
            return {
                "task_id": task_id,
                "status": "consensus_pending",
                "finish_blocked_by_review": False,
                "finish_blocked_by_consensus": True,
                "consensus": consensus,
                "summary": f"Cannot complete yet: {'; '.join(reasons)} need resolution (or pass override_consensus=True).",
            }

        if status == "completed" and not skip_pending_review and not override_consensus:
            if task.get("review_enabled") is not False:
                active_reviewers = [
                    r for r in await db_live_workers.list_dispatches(task_id=task_id, role_kind="review")
                    if r.get("state") != "released"
                ]
            else:
                active_reviewers = []

            if active_reviewers:
                timeout = self._convergence_timeout_sec if convergence_timeout_sec is None else convergence_timeout_sec
                pending_bg = list(self._review_tasks.get(task_id) or ())
                if pending_bg:
                    with contextlib.suppress(TimeoutError):
                        async with asyncio.timeout(min(timeout, 5.0)):
                            await asyncio.gather(*pending_bg, return_exceptions=True)

                ev = self._review_events.setdefault(task_id, asyncio.Event())
                deadline = self._clock() + timeout
                while self._clock() < deadline:
                    ev.clear()
                    current_revs = [
                        r for r in await db_live_workers.list_dispatches(task_id=task_id, role_kind="review")
                        if r.get("state") != "released"
                    ]
                    working_revs = [
                        r for r in current_revs
                        if r["state"] == "working" and r.get("review_verdict") not in ("approved", "changes_requested")
                    ]
                    if not working_revs or timeout <= 0:
                        break
                    rem = max(0.01, min(0.25, deadline - self._clock()))
                    wait_task = asyncio.create_task(ev.wait())
                    watch_tasks: set[asyncio.Task[Any]] = {wait_task}
                    for wr in working_revs:
                        h = self._handles.get(str(wr["id"]))
                        if h is not None and h.turn_task is not None and not h.turn_task.done():
                            watch_tasks.add(h.turn_task)
                    try:
                        done, _ = await asyncio.wait(watch_tasks, timeout=rem, return_when=asyncio.FIRST_COMPLETED)
                        for d in done:
                            with contextlib.suppress(Exception):
                                d.result()
                    finally:
                        if not wait_task.done():
                            wait_task.cancel()
                            await asyncio.gather(wait_task, return_exceptions=True)

                final_revs = [
                    r for r in await db_live_workers.list_dispatches(task_id=task_id, role_kind="review")
                    if r.get("state") != "released"
                ]
                primary_work = await self._pick_work_target(task_id, None)
                for rev in final_revs:
                    verdict = rev.get("review_verdict") or "pending"
                    head_dir = str((primary_work or rev)["work_dir"])
                    head_sha = await asyncio.to_thread(_git_head_sha, head_dir)
                    tail_unreviewed = bool(
                        verdict == "approved"
                        and rev.get("last_reviewed_sha")
                        and head_sha
                        and rev.get("last_reviewed_sha") != head_sha
                    )
                    if verdict != "approved" or tail_unreviewed:
                        return {
                            "task_id": task_id,
                            "status": "review_pending",
                            "finish_blocked_by_review": True,
                            "finish_blocked_by_consensus": False,
                            "consensus": consensus,
                            "review_verdict": "pending" if tail_unreviewed else verdict,
                            "reviewer_seat": rev["seat_key"],
                            "summary": rev.get("last_summary") or "Async review has not approved HEAD yet.",
                        }

        if status == "completed":
            with contextlib.suppress(Exception):
                await db_room.settle_open_threads_on_complete(task_id)

        await db_tasks.update_task_status(task_id, status, result_summary=summary, notify=False)
        self.cancel_pending_wakes(task_id)
        await self._advance_task_phase(task_id, "completed" if status == "completed" else "failed")
        from ..db import activity as db_activity

        first_summary = (summary or "").strip().splitlines()[0][:350] if (summary or "").strip() else status
        await self._record_task_activity(
            task_id,
            worker=str(task.get("manager_id") or "coordinator"),
            kind="error" if status == "failed" else "phase",
            category=(
                db_activity.ActivityCategory.STEP_FAILED
                if status == "failed"
                else db_activity.ActivityCategory.STEP_FINISHED
            ),
            summary=(f"Task failed: {first_summary}" if status == "failed" else f"Task finished: {first_summary}")[:500],
            detail=summary if summary and len(summary) > 350 else None,
        )
        await self._append_task_progress(
            task_id,
            done=first_summary if status == "completed" else "",
            now="Completed" if status == "completed" else "Failed",
            risks="" if status == "completed" else first_summary,
        )
        with contextlib.suppress(Exception):
            await db_task_outcomes.record_outcomes(
                [task_id],
                status,
                "employee_end",
                failure_kind="employee_failed" if status == "failed" else None,
            )
        released_ids: list[str] = []
        if release_workers:
            all_rows = await db_live_workers.list_dispatches(task_id=task_id)
            for row in all_rows:
                if row.get("keep_open"):
                    continue
                if row["state"] in ("starting", "working", "idle", "stopping"):
                    await self._release_handle(str(row["id"]), persist=True, cleanup_worktree=True)
                    released_ids.append(str(row["id"]))
                elif row.get("worktree_mode") == "worktree":
                    await self._cleanup_dispatch_worktree(row)
        self._review_events.pop(task_id, None)
        await db_tasks._task_ended(task_id)
        if self._scheduler is not None and hasattr(self._scheduler, "task_ended"):
            try:
                await self._scheduler.task_ended(task_id, status)
            except Exception:
                logger.warning("task %s: scheduler.task_ended failed", task_id, exc_info=True)
        final_consensus = await self.consensus_status(task_id)
        return {
            "task_id": task_id,
            "status": status,
            "summary": summary,
            "finish_blocked_by_review": False,
            "finish_blocked_by_consensus": False,
            "consensus": final_consensus,
            "released_workers": released_ids,
        }

    # --- RoomService & Coordinator Integration ---

    async def room_members(self, task_id: str) -> list[Member]:
        """Expose live worker seats as ``room.Member`` entries for ``RoomService``."""
        await self.reconcile_orphaned_dispatches(task_id=task_id)
        rows = await db_live_workers.list_dispatches(task_id=task_id)
        members: list[Member] = []
        for row in rows:
            state = str(row["state"])
            if self._is_orphan_row(row):
                presence = Presence.OFFLINE
                step_status = "recovering" if not self._startup_recovery_completed else "released"
            else:
                presence = Presence.ONLINE if state in ("starting", "working", "idle") else Presence.OFFLINE
                step_status = state
            kind = MemberKind.REVIEW if row["role_kind"] == "review" else MemberKind.WORK
            members.append(
                Member(
                    seat=str(row["seat_key"]),
                    role=str(row.get("role_key") or "worker"),
                    kind=kind,
                    step_key=str(row["seat_key"]),
                    step_status=step_status,
                    presence=presence,
                    run=f"live-{row['id']}" if presence is Presence.ONLINE else None,
                    since=row.get("updated_at"),
                )
            )
        return members

    async def deliver_room_message(
        self,
        task_id: str,
        seat_key: str,
        message: Mapping[str, Any],
        *,
        wake_idle: bool = True,
        run_no: int | None = None,
    ) -> str | None:
        """Deliver a full inline room payload to a Live Worker seat with concurrency safety and cold-wake throttling.

        Returns one of ``'steered'``, ``'queued'``, ``'woken'``, ``'resumed'``, ``'suppressed'``, ``'ignored'``,
        or ``None`` if ``(task_id, seat_key)`` is not a live worker dispatch.
        """
        if self._is_draining():
            return "ignored"

        did = self._by_seat.get((task_id, seat_key))
        row = None
        if did is None:
            row = await db_live_workers.get_dispatch_by_seat(task_id, seat_key)
            if row is None:
                return None
            did = str(row["id"])

        pre_handle = self._handles.get(did)
        eff_run_no = (
            int(run_no)
            if run_no is not None
            else (pre_handle.task_run_no if pre_handle is not None and pre_handle.task_run_no is not None else self._task_run_nos.get(task_id))
        )
        if self._is_task_ended(task_id, run_no=eff_run_no):
            return "ignored"

        inline_msg = format_room_message_payload(message)
        msg_id = int(message["id"]) if message.get("id") is not None else 0

        async with self._seat_lock(task_id, seat_key):
            if self._is_draining():
                return "ignored"
            # Re-check handle under per-seat lock to prevent double cold-resume races.
            did = self._by_seat.get((task_id, seat_key)) or did
            handle = self._handles.get(did)
            eff_run_no = (
                int(run_no)
                if run_no is not None
                else (handle.task_run_no if handle is not None and handle.task_run_no is not None else self._task_run_nos.get(task_id))
            )
            if self._is_task_ended(task_id, run_no=eff_run_no):
                return "ignored"
            if handle is not None:
                if run_no is not None and handle.task_run_no is not None and int(run_no) < handle.task_run_no:
                    return "ignored"
                async with handle.lock:
                    if self._is_driver_alive(handle):
                        if handle.session.can_steer:
                            res = await handle.session.steer(inline_msg)
                            if res is DeliveryResult.ACCEPTED:
                                handle.append_event("room", inline_msg[:500], {"message_id": msg_id, "delivery_state": "steered"})
                                self._publish_delta(
                                    task_id=task_id,
                                    dispatch_id=did,
                                    seat_key=seat_key,
                                    kind="steer",
                                    text=inline_msg[:500],
                                    meta={"kind": "room", "message_id": msg_id},
                                )
                                if msg_id:
                                    with contextlib.suppress(Exception):
                                        await db_room.mark_read(task_id, seat_key, msg_id)
                                return "steered"
                        if not wake_idle:
                            return "suppressed"
                        # NEVER interrupt an active turn for a room message; queue cleanly after current turn!
                        handle.pending_prompts.append(_QueuedTurn(prompt=inline_msg, message_id=str(msg_id) if msg_id else None))
                        handle.append_event("room", inline_msg[:500], {"message_id": msg_id, "delivery_state": "queued"})
                        if msg_id:
                            with contextlib.suppress(Exception):
                                await db_room.mark_read(task_id, seat_key, msg_id)
                        return "queued"

                    if handle.state == "idle" and self._handles.get(did) is handle:
                        if not wake_idle:
                            return "suppressed"
                        start_token = self._begin_starting_op("wake idle worker for room message")
                        try:
                            updated_row = await db_live_workers.update_dispatch(
                                did,
                                {"state": "working", "idle_expires_at": None, "lease_owner": self._instance_id},
                            )
                            handle.append_event("room", inline_msg[:500], {"message_id": msg_id, "delivery_state": "woken"})
                            launched = self._launch_turn_locked(
                                handle,
                                _QueuedTurn(prompt=inline_msg, message_id=str(msg_id) if msg_id else None),
                            )
                        finally:
                            self._end_starting_op(start_token)
                        if not launched:
                            return "ignored"
                        if updated_row is not None:
                            self._publish_state(updated_row)
                        if msg_id:
                            with contextlib.suppress(Exception):
                                await db_room.mark_read(task_id, seat_key, msg_id)
                        return "woken"

                    if handle.state == "working" and self._handles.get(did) is handle:
                        # Driver already exited; evict dead handle before considering cold resume.
                        self._handles.pop(did, None)
                        if self._by_seat.get((task_id, seat_key)) == did:
                            self._by_seat.pop((task_id, seat_key), None)
                        handle.state = "failed"

            if not wake_idle:
                return "suppressed"

            # Cold / released / failed dispatch: check resumability and sliding-window cold-wake cap.
            row = await db_live_workers.get_dispatch_by_seat(task_id, seat_key)
            if row is None or row["state"] == "failed" or not row.get("provider_session_id"):
                return "ignored"

            task = await db_tasks.get_task(task_id)
            if task is None or str(task.get("status") or "").lower() in ("completed", "failed", "cancelled", "stopped"):
                if task is not None:
                    self._mark_task_ended(
                        task_id,
                        run_no=int(task["run_no"]) if task.get("run_no") is not None else eff_run_no,
                    )
                return "ignored"
            task_run_no = int(task["run_no"]) if task.get("run_no") is not None else eff_run_no
            if self._is_task_ended(task_id, run_no=task_run_no):
                return "ignored"

            now = self._clock()
            hist = self._cold_wake_history.setdefault((task_id, seat_key), deque())
            while hist and now - hist[0] > COLD_WAKE_WINDOW_SECONDS:
                hist.popleft()
            if len(hist) >= COLD_WAKE_MAX_PER_WINDOW:
                logger.warning(
                    "task %s seat %s exceeded cold-wake cap (%d/%gs); ignoring room message %s",
                    task_id, seat_key, COLD_WAKE_MAX_PER_WINDOW, COLD_WAKE_WINDOW_SECONDS, msg_id,
                )
                return "ignored"
            hist.append(now)
            item = {
                "seat_key": row["seat_key"],
                "role_kind": row["role_kind"],
                "role_key": row["role_key"],
                "role_charter": row.get("role_charter") or "",
                "title": row.get("title") or row["seat_key"],
                "spec": inline_msg,
                "profile_id": row.get("profile_id"),
                "worktree_mode": row.get("worktree_mode") or "shared",
                "work_dir": row.get("workspace_id") or row["work_dir"],
                "owned_paths": list(row.get("owned_paths") or ()),
                "keep_open": bool(row.get("keep_open", False)),
                "review_mode": row.get("review_mode") or "async",
                "reuse_existing": True,
                "fresh_session": False,
            }
            try:
                await self._start_or_reuse_seat_locked(
                    task=task,
                    manager_id=str(row["manager_id"]),
                    coordinator_session_key=str(row.get("coordinator_session_key") or task_key(task_id).text),
                    item=item,
                    existing=row,
                )
            except Exception:
                logger.warning("cold-resume failed for %s/%s on room message %s", task_id, seat_key, msg_id, exc_info=True)
                return "ignored"
            if msg_id:
                with contextlib.suppress(Exception):
                    await db_room.mark_read(task_id, seat_key, msg_id)
            return "resumed"

    async def remind_seat(
        self,
        task_id: str,
        seat_key: str,
        *,
        run_id: str | None = None,
        body: str | None = None,
        message: Mapping[str, Any] | None = None,
    ) -> bool:
        """Direct inline steer/queue/wake when a room message targets this live seat (never interrupts)."""
        del run_id
        if message is not None:
            state = await self.deliver_room_message(task_id, seat_key, message)
            return state in ("steered", "queued", "woken", "resumed")
        did = self._by_seat.get((task_id, seat_key))
        if did is None:
            row = await db_live_workers.get_dispatch_by_seat(task_id, seat_key)
            if row is None or row["state"] == "failed":
                return False
            did = str(row["id"])
        msg = body or "New room message waiting in your inbox; read with looper_room_inbox."
        handle = self._handles.get(did)
        delivery_mode = "steer" if (handle is not None and handle.session.can_steer) else "queue"
        try:
            await self.send_to_worker(task_id=task_id, to=did, body=msg, kind="room", delivery=delivery_mode)
            return True
        except Exception:
            logger.debug("remind_seat failed for %s/%s", task_id, seat_key, exc_info=True)
            return False

    async def _mirror_done_to_room(
        self,
        *,
        task_id: str,
        seat_key: str,
        role_kind: str,
        outcome: str,
        summary: str,
        files: Sequence[str] = (),
        review_verdict: str | None = None,
        target_seat: str | None = None,
        fast_fix_round: int | None = None,
    ) -> None:
        """Mirror a seat's ``looper_worker_done`` report into Task Room so teammates and the Room tab stay in sync."""
        if self._room is None:
            return
        try:
            if not await self._room.enabled(task_id):
                return
            snippet = (summary or ("LGTM" if review_verdict == "approved" else "Turn completed.")).strip()[:900]
            if role_kind == "review":
                if review_verdict == "approved":
                    body = f"[REVIEW APPROVED] {snippet}"
                    kind = "announce"
                    audience: list[str] = []
                    audience_all = True
                    cc_planner = True
                else:
                    round_tag = f" · fast-fix {fast_fix_round}/{MAX_FAST_FIX_ROUNDS}" if fast_fix_round else ""
                    body = f"[CHANGES REQUESTED{round_tag}] {snippet}"
                    kind = "info"
                    audience = [target_seat] if target_seat else []
                    audience_all = not bool(audience)
                    cc_planner = True
                sender_kind = "review"
            else:
                file_line = f"\nFiles: {', '.join(files[:10])}" if files else ""
                body = f"[DONE · {outcome}] {snippet}{file_line}"
                kind = "announce"
                audience = []
                audience_all = True
                cc_planner = False
                sender_kind = "work"
            stored = await db_room.add(
                task_id,
                sender_seat=seat_key,
                sender_kind=sender_kind,
                kind=kind,
                body=body,
                audience=audience,
                audience_all=audience_all,
                cc_planner=cc_planner,
                via="agent",
                assign_self_thread=True,
            )
            if hasattr(self._room, "_publish_room_message"):
                self._room._publish_room_message(task_id, stored)
            if hasattr(self._room, "_wake_inboxes"):
                self._room._wake_inboxes(task_id)
        except Exception:
            logger.warning("task %s: failed to mirror worker_done to room", task_id, exc_info=True)

    async def wake_coordinator(
        self,
        task_id: str,
        *,
        reason: str = "room",
        summary: str = "",
    ) -> bool:
        """Wake the Digital Employee's ``task:web:<task_id>`` session directly without touching ``main``."""
        if self._bus is None:
            return False
        task = await db_live_workers.get_task_coordinator(task_id)
        if task is None or task.get("coordinator_mode") != "employee":
            return False
        task_status = task.get("status")
        if task_status is not None and task_status not in db_tasks.ACTIVE_STATUSES:
            return False
        if reason == "server_restart" and task_status in ("waiting_user", "awaiting_budget"):
            return False
        manager_id = str(task.get("manager_id") or DEFAULT_MANAGER_ID)
        coord_key = str(task.get("coordinator_session_key") or task_key(task_id).text)
        from ..db.chat import task_thread

        reply_id = f"emp-{uuid.uuid4().hex[:12]}:reply"
        text = f"[LIVE WORKER WAKE ({reason}) — Task {task_id}]\n{summary or 'Check live worker status or room updates.'}"
        if reason in ("worker_completed", "review_approved", "server_restart", "worker_failed", "coordinator_retry"):
            text += (
                f"\nWhen all work is verified complete (or unrecoverably failed) and no user input is needed, "
                f"call looper_task_finish(task_id='{task_id}', status='completed'|'failed', summary=...) before ending your turn."
            )
        envelope = MessageEnvelope.create(
            source=channel_address("web", "channel-web"),
            target=manager_address(manager_id),
            message_type=MessageType.USER_MESSAGE,
            payload={
                "text": text,
                "channel_context": {"session_id": coord_key, "task_id": task_id},
            },
            metadata={
                "origin_channel_id": "channel-web",
                "task_id": task_id,
                "target_session_key": coord_key,
                "reply_route": {"session_id": task_thread(task_id), "message_id": reply_id},
                "live_worker_wake": {"task_id": task_id, "reason": reason},
            },
        )
        await self._bus.publish(envelope)
        return True

    def _arm_coordinator_retry_timer(
        self,
        task_id: str,
        *,
        delay: float,
        expected_gen: int,
        task_name: str,
        coro_factory: Callable[[], Awaitable[None]],
    ) -> bool:
        """Synchronously arm the single per-task coordinator retry timer (zero awaits)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        existing_timer = self._unstarted_retry_timers.pop(task_id, None)
        if existing_timer is not None:
            existing_timer.cancel()

        def _fire() -> None:
            self._unstarted_retry_timers.pop(task_id, None)
            self._coordinator_retry_full_req.pop(task_id, None)
            if self._coordinator_retry_gen.get(task_id, 0) != expected_gen:
                return
            try:
                t = asyncio.create_task(coro_factory(), name=task_name)
                self._unstarted_retry_tasks.add(t)
                self._coordinator_retry_in_flight[task_id] = t

                def _cleanup(done_task: asyncio.Task[None]) -> None:
                    self._unstarted_retry_tasks.discard(done_task)
                    if self._coordinator_retry_in_flight.get(task_id) is done_task:
                        self._coordinator_retry_in_flight.pop(task_id, None)

                t.add_done_callback(_cleanup)
            except RuntimeError:
                pass

        self._unstarted_retry_timers[task_id] = loop.call_later(delay, _fire)
        return True

    async def handle_unstarted_coordinator_failure(self, task_id: str, *, error: str) -> str:
        """Retry an employee-mode task whose initial coordinator wake failed before dispatching any worker.

        Schedules bounded exponential-backoff retries carrying the full task requirement via
        ``projects._wake_employee_coordinator(..., reason="task_start_retry")``. If every retry still
        fails with zero worker dispatches, settles the task as ``failed`` so it never hangs in
        ``executing`` forever.
        """
        entry_gen = self._coordinator_retry_gen.get(task_id, 0)
        task = await db_tasks.get_task(task_id)
        if (
            task is None
            or task.get("coordinator_mode") != "employee"
            or task.get("status") not in ("pending", "executing")
        ):
            return "ignored"
        dispatches = await db_live_workers.list_dispatches(task_id=task_id)
        if dispatches:
            self.clear_coordinator_retry(task_id)
            return "has_dispatches"
        if self._coordinator_retry_gen.get(task_id, 0) != entry_gen:
            return "ignored"

        clean_error = (error or "Coordinator failed to start.").strip()
        delays = tuple(self.unstarted_retry_delays)
        if task_id in self._unstarted_retry_timers:
            if not self._coordinator_retry_full_req.get(task_id, False) and self._bus is not None and delays:
                cur_attempt = max(1, self._unstarted_retry_attempts.get(task_id, 1))
                delay = max(0.01, float(delays[min(cur_attempt - 1, len(delays) - 1)]))
                self._coordinator_retry_full_req[task_id] = True
                self._arm_coordinator_retry_timer(
                    task_id,
                    delay=delay,
                    expected_gen=entry_gen,
                    task_name=f"live-coord-start-retry:{task_id}:{cur_attempt}",
                    coro_factory=lambda: self._fire_unstarted_coordinator_retry(
                        task_id,
                        attempt=cur_attempt,
                        total_retries=len(delays),
                        last_error=clean_error,
                        expected_gen=entry_gen,
                    ),
                )
            return "retry_scheduled"

        attempt = self._unstarted_retry_attempts.get(task_id, 0)
        if attempt < len(delays) and self._bus is not None:
            delay = max(0.01, float(delays[attempt]))
            next_attempt = attempt + 1
            armed = self._arm_coordinator_retry_timer(
                task_id,
                delay=delay,
                expected_gen=entry_gen,
                task_name=f"live-coord-start-retry:{task_id}:{next_attempt}",
                coro_factory=lambda: self._fire_unstarted_coordinator_retry(
                    task_id,
                    attempt=next_attempt,
                    total_retries=len(delays),
                    last_error=clean_error,
                    expected_gen=entry_gen,
                ),
            )
            if armed:
                self._unstarted_retry_attempts[task_id] = next_attempt
                self._coordinator_retry_full_req[task_id] = True
                from ..db import activity as db_activity

                await self._record_task_activity(
                    task_id,
                    worker="coordinator",
                    kind="phase",
                    category=db_activity.ActivityCategory.PROGRESS,
                    summary=(
                        f"Coordinator startup failed ({clean_error[:200]}); "
                        f"scheduling automatic retry {next_attempt}/{len(delays)} in {delay:.0f}s"
                    )[:500],
                )
                return "retry_scheduled"

        self.clear_coordinator_retry(task_id)
        await self.finish_task(
            task_id=task_id,
            status="failed",
            summary=f"Coordinator failed to start after {len(delays) + 1} attempts: {clean_error[:900]}",
            skip_pending_review=True,
            override_consensus=True,
        )
        return "failed"

    async def _fire_unstarted_coordinator_retry(
        self,
        task_id: str,
        *,
        attempt: int,
        total_retries: int,
        last_error: str,
        expected_gen: int,
    ) -> None:
        if self._bus is None or self._coordinator_retry_gen.get(task_id, 0) != expected_gen:
            return
        try:
            task = await db_tasks.get_task(task_id)
            if self._coordinator_retry_gen.get(task_id, 0) != expected_gen:
                return
            if (
                task is None
                or task.get("coordinator_mode") != "employee"
                or task.get("status") not in ("pending", "executing")
            ):
                self.clear_coordinator_retry(task_id)
                return
            dispatches = await db_live_workers.list_dispatches(task_id=task_id)
            if self._coordinator_retry_gen.get(task_id, 0) != expected_gen:
                return
            if dispatches:
                self.clear_coordinator_retry(task_id)
                return
            from . import projects as projects_mod

            coord_key = str(task.get("coordinator_session_key") or task_key(task_id).text)
            await projects_mod._wake_employee_coordinator(
                self._bus,
                task,
                coord_key=coord_key,
                reason="task_start_retry",
                note=(
                    f"Automatic startup retry {attempt}/{total_retries} after previous coordinator "
                    f"startup error: {last_error[:300]}"
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("live_workers: unstarted coordinator retry failed for task %s", task_id, exc_info=True)
            if self._coordinator_retry_gen.get(task_id, 0) == expected_gen:
                try:
                    await self.handle_unstarted_coordinator_failure(
                        task_id,
                        error=str(exc) or type(exc).__name__,
                    )
                except Exception:
                    logger.warning(
                        "live_workers: failed to advance unstarted coordinator retry chain for task %s",
                        task_id,
                        exc_info=True,
                    )

    async def handle_coordinator_wake_failure(
        self,
        task_id: str,
        *,
        error: str,
        wake_reason: str | None = None,
    ) -> str:
        """Retry an employee-mode coordinator wake failure whenever no live worker is actively running.

        - When zero dispatches exist, delegates to ``handle_unstarted_coordinator_failure`` (preserving
          initial-startup retry semantics).
        - When any dispatch is ``starting`` or ``working``, clears any pending retry timer and returns
          ``"active_workers"`` because the running worker will wake the coordinator upon completion.
        - When dispatches exist but none are active (e.g. finished/idle workers awaiting finalization, or
          historical failed dispatches from before a restart), retries automated wakes with exponential
          backoff and settles the task as ``failed`` if all retries are exhausted. Manual human turns
          (``wake_reason is None``) are never auto-retried or auto-failed.
        """
        entry_gen = self._coordinator_retry_gen.get(task_id, 0)
        task = await db_tasks.get_task(task_id)
        if (
            task is None
            or task.get("coordinator_mode") != "employee"
            or task.get("status") not in ("pending", "executing")
        ):
            return "ignored"
        dispatches = await db_live_workers.list_dispatches(task_id=task_id)
        if self._coordinator_retry_gen.get(task_id, 0) != entry_gen:
            return "ignored"
        if not dispatches:
            return await self.handle_unstarted_coordinator_failure(task_id, error=error)
        if any(r.get("state") in ("starting", "working") for r in dispatches):
            self.clear_coordinator_retry(task_id)
            return "active_workers"
        reason_str = str(wake_reason).strip() if wake_reason is not None else ""
        if not reason_str:
            return "manual_turn"

        full_requirement = reason_str in (
            "task_start",
            "task_start_retry",
            "restart",
            "start_over",
            "restart_retry",
        )
        clean_error = (error or "Coordinator wake failed.").strip()
        delays = tuple(self.unstarted_retry_delays)
        if task_id in self._unstarted_retry_timers:
            if full_requirement and not self._coordinator_retry_full_req.get(task_id, False) and self._bus is not None and delays:
                cur_attempt = max(1, self._unstarted_retry_attempts.get(task_id, 1))
                delay = max(0.01, float(delays[min(cur_attempt - 1, len(delays) - 1)]))
                self._coordinator_retry_full_req[task_id] = True
                self._arm_coordinator_retry_timer(
                    task_id,
                    delay=delay,
                    expected_gen=entry_gen,
                    task_name=f"live-coord-wake-retry:{task_id}:{cur_attempt}",
                    coro_factory=lambda: self._fire_coordinator_wake_retry(
                        task_id,
                        attempt=cur_attempt,
                        total_retries=len(delays),
                        last_error=clean_error,
                        full_requirement=True,
                        original_reason=reason_str,
                        expected_gen=entry_gen,
                    ),
                )
            return "retry_scheduled"

        attempt = self._unstarted_retry_attempts.get(task_id, 0)
        if attempt < len(delays) and self._bus is not None:
            delay = max(0.01, float(delays[attempt]))
            next_attempt = attempt + 1
            armed = self._arm_coordinator_retry_timer(
                task_id,
                delay=delay,
                expected_gen=entry_gen,
                task_name=f"live-coord-wake-retry:{task_id}:{next_attempt}",
                coro_factory=lambda: self._fire_coordinator_wake_retry(
                    task_id,
                    attempt=next_attempt,
                    total_retries=len(delays),
                    last_error=clean_error,
                    full_requirement=full_requirement,
                    original_reason=reason_str,
                    expected_gen=entry_gen,
                ),
            )
            if armed:
                self._unstarted_retry_attempts[task_id] = next_attempt
                self._coordinator_retry_full_req[task_id] = full_requirement
                from ..db import activity as db_activity

                await self._record_task_activity(
                    task_id,
                    worker="coordinator",
                    kind="phase",
                    category=db_activity.ActivityCategory.PROGRESS,
                    summary=(
                        f"Coordinator wake ({reason_str}) failed ({clean_error[:200]}); "
                        f"scheduling automatic retry {next_attempt}/{len(delays)} in {delay:.0f}s"
                    )[:500],
                )
                return "retry_scheduled"

        self.clear_coordinator_retry(task_id)
        await self.finish_task(
            task_id=task_id,
            status="failed",
            summary=(
                f"Coordinator failed after {len(delays) + 1} attempts "
                f"(wake={reason_str}, no active workers): {clean_error[:850]}"
            ),
            skip_pending_review=True,
            override_consensus=True,
        )
        return "failed"

    async def _fire_coordinator_wake_retry(
        self,
        task_id: str,
        *,
        attempt: int,
        total_retries: int,
        last_error: str,
        full_requirement: bool,
        original_reason: str,
        expected_gen: int,
    ) -> None:
        if self._bus is None or self._coordinator_retry_gen.get(task_id, 0) != expected_gen:
            return
        try:
            task = await db_tasks.get_task(task_id)
            if self._coordinator_retry_gen.get(task_id, 0) != expected_gen:
                return
            if (
                task is None
                or task.get("coordinator_mode") != "employee"
                or task.get("status") not in ("pending", "executing")
            ):
                self.clear_coordinator_retry(task_id)
                return
            dispatches = await db_live_workers.list_dispatches(task_id=task_id)
            if self._coordinator_retry_gen.get(task_id, 0) != expected_gen:
                return
            if any(r.get("state") in ("starting", "working") for r in dispatches):
                self.clear_coordinator_retry(task_id)
                return
            if full_requirement:
                from . import projects as projects_mod

                coord_key = str(task.get("coordinator_session_key") or task_key(task_id).text)
                await projects_mod._wake_employee_coordinator(
                    self._bus,
                    task,
                    coord_key=coord_key,
                    reason="restart_retry",
                    note=(
                        f"Automatic restart retry {attempt}/{total_retries} after previous "
                        f"coordinator wake ({original_reason}) error: {last_error[:300]}"
                    ),
                )
            else:
                woke = await self.wake_coordinator(
                    task_id,
                    reason="coordinator_retry",
                    summary=(
                        f"Automatic retry {attempt}/{total_retries} after previous coordinator wake "
                        f"({original_reason}) failed ({last_error[:300]}). All live workers are "
                        "idle/finished — call looper_worker_list to verify outcomes and call "
                        "looper_task_finish when ready."
                    ),
                )
                if not woke:
                    self.clear_coordinator_retry(task_id)
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("live_workers: coordinator wake retry failed for task %s", task_id, exc_info=True)
            if self._coordinator_retry_gen.get(task_id, 0) == expected_gen:
                try:
                    await self.handle_coordinator_wake_failure(
                        task_id,
                        error=str(exc) or type(exc).__name__,
                        wake_reason="restart_retry" if full_requirement else "coordinator_retry",
                    )
                except Exception:
                    logger.warning(
                        "live_workers: failed to advance coordinator wake retry chain for task %s",
                        task_id,
                        exc_info=True,
                    )

    # --- Direct Workbench Worker Chat (live_worker & specialist targets) ---

    async def _ensure_direct_chat_dispatch(
        self,
        specialist_id: str,
        *,
        project_id: str | None = None,
        prompt_text: str,
        manager_id: str = DEFAULT_MANAGER_ID,
        chat_sink: Any = None,
        message_id: str | None = None,
        before_launch: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[dict[str, Any], _LiveHandle, str]:
        """Start or reuse a ``direct_chat`` dispatch (``task_id IS NULL``) for a resident specialist.

        Serialized under a per-``(specialist_id, project_id)`` lock BEFORE reading DB or creating
        worktrees so concurrent first-chat requests never race on ``idx_live_worker_direct_chat_active``
        or leak duplicate worktrees. Orphan active DB rows (no live in-memory handle) are safely
        reused in place.
        """
        start_token = self._begin_starting_op("start direct chat live worker")
        try:
            return await self._ensure_direct_chat_dispatch_impl(
                specialist_id,
                project_id=project_id,
                prompt_text=prompt_text,
                manager_id=manager_id,
                chat_sink=chat_sink,
                message_id=message_id,
                before_launch=before_launch,
            )
        finally:
            self._end_starting_op(start_token)

    async def _ensure_direct_chat_dispatch_impl(
        self,
        specialist_id: str,
        *,
        project_id: str | None = None,
        prompt_text: str,
        manager_id: str = DEFAULT_MANAGER_ID,
        chat_sink: Any = None,
        message_id: str | None = None,
        before_launch: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[dict[str, Any], _LiveHandle, str]:
        spec_row = await db_specialists.get_specialist(specialist_id)
        if spec_row is None:
            raise OpError(ErrorCode.NOT_FOUND, f"resident specialist {specialist_id!r} not found")
        if spec_row.get("archived_at") is not None:
            raise OpError(ErrorCode.CONFLICT, f"resident specialist {specialist_id!r} is archived")
        if not spec_row.get("direct_chat_enabled", True):
            raise OpError(ErrorCode.CONFLICT, f"direct chat is disabled for specialist {specialist_id!r}")

        eff_project_id = project_id or spec_row.get("project_id")
        if spec_row["scope"] == "project" and project_id and project_id != spec_row.get("project_id"):
            raise OpError(
                ErrorCode.INVALID,
                f"project specialist {specialist_id!r} belongs to project {spec_row.get('project_id')!r}, not {project_id!r}",
            )

        async with self._direct_chat_lock(specialist_id, eff_project_id):
            existing = await db_specialists.get_active_direct_chat_dispatch(specialist_id, eff_project_id)
            if existing is not None:
                did = str(existing["id"])
                handle = self._handles.get(did)
                if handle is not None:
                    return existing, handle, "reuse_live"
                # Orphan active DB row (e.g., server restarted before recovery ran):
                # reuse its exact dispatch_id in-place so upsert updates it cleanly without colliding
                # with idx_live_worker_direct_chat_active or leaking a new worktree.
                latest = existing
                reusable = bool(existing.get("provider_session_id"))
                dispatch_id = did
            else:
                latest = await db_specialists.get_latest_direct_chat_dispatch(specialist_id, eff_project_id)
                reusable = (
                    latest is not None
                    and latest.get("state") == "released"
                    and bool(latest.get("provider_session_id"))
                )
                dispatch_id = str(latest["id"]) if reusable else f"lw-{uuid.uuid4().hex[:12]}"

            chat_session_id = db_chat.worker_chat_thread(dispatch_id)

            async with self._dispatch_lock(dispatch_id):
                live = self._handles.get(dispatch_id)
                if live is not None:
                    row_now = await db_live_workers.get_dispatch(dispatch_id)
                    return row_now or latest or {}, live, "reuse_live"

                spec_resolved, memory_version_used, memory_markdown = await self._resolve_specialist_payload(
                    specialist_id,
                    existing_dispatch=latest if reusable else None,
                )
                active_count = await db_specialists.count_active_dispatches(
                    specialist_id,
                    exclude_dispatch_id=dispatch_id if (existing is not None or reusable) else None,
                )
                max_conc = int(spec_resolved.get("max_concurrency") or 2)
                if active_count >= max_conc:
                    raise OpError(
                        ErrorCode.CONFLICT,
                        f"resident specialist {specialist_id!r} reached max_concurrency ({max_conc})",
                    )

                # Determine safe working directory: project work_dir, or isolated empty sandbox (NEVER $HOME/runtime_root).
                base_work_dir: str | None = None
                if eff_project_id:
                    proj = await db_projects.get_project(str(eff_project_id))
                    if proj is None:
                        raise OpError(ErrorCode.NOT_FOUND, f"project {eff_project_id!r} not found")
                    if proj.get("work_dir"):
                        base_work_dir = str(proj["work_dir"])

                owned_paths = list(spec_resolved.get("owned_paths") or ())
                role_kind = str(spec_resolved.get("role_kind") or "work")
                role_key = str(spec_resolved.get("role_key") or "worker")
                seat_key = validate_seat_key(str(spec_resolved["slug"]))

                workspace_id: str | None = None
                if base_work_dir is None:
                    sandbox_dir = await asyncio.to_thread(
                        _ensure_dir, self._safe_direct_chat_path(dispatch_id, "sandbox")
                    )
                    effective_work_dir = str(sandbox_dir)
                    worktree_mode = "shared"
                else:
                    if not await asyncio.to_thread(_is_existing_dir, base_work_dir):
                        raise OpError(ErrorCode.INVALID_PATH, f"project work_dir does not exist: {base_work_dir}")
                    desired_mode = "shared" if role_kind == "review" else str(spec_resolved.get("worktree_mode") or "worktree")
                    is_git = await asyncio.to_thread(_is_git_repo, base_work_dir)
                    if role_kind == "work" and desired_mode == "shared":
                        if await self._has_cross_task_owned_path_conflict(
                            base_work_dir=base_work_dir,
                            owned_paths=owned_paths,
                            exclude_dispatch_id=dispatch_id,
                        ):
                            if is_git:
                                desired_mode = "worktree"
                            else:
                                raise OpError(
                                    ErrorCode.CONFLICT,
                                    f"specialist {specialist_id!r} direct chat overlaps active shared dispatch in non-git dir {base_work_dir!r}",
                                )
                    if desired_mode == "worktree" and is_git:
                        wt_dir = self._safe_direct_chat_path(dispatch_id, "worktree")
                        branch = f"looper/spec-{_safe_slug(seat_key)}-{dispatch_id}"
                        await asyncio.to_thread(_git_add_worktree, base_work_dir, wt_dir, branch)
                        effective_work_dir = str(wt_dir)
                        workspace_id = base_work_dir
                        worktree_mode = "worktree"
                    else:
                        effective_work_dir = base_work_dir
                        worktree_mode = "shared"

                proj_knowledge = await self._load_project_knowledge(eff_project_id, effective_work_dir)
                if reusable and latest is not None and latest.get("knowledge_sha256") is not None:
                    knowledge_sha256: str | None = str(latest["knowledge_sha256"]) or None
                else:
                    knowledge_sha256 = proj_knowledge.sha256

                sig = compute_prompt_signature(
                    role_kind=role_kind,
                    role_key=role_key,
                    role_charter=str(spec_resolved.get("charter") or ""),
                    owned_paths=owned_paths,
                    worktree_mode=worktree_mode,
                    mcp_tool_names=(),
                    specialist_id=specialist_id,
                    memory_version_used=memory_version_used,
                    knowledge_sha256=knowledge_sha256,
                )
                resume_sid = (
                    str(latest["provider_session_id"])
                    if (
                        reusable
                        and latest is not None
                        and latest.get("provider_session_id")
                        and (not latest.get("prompt_signature") or latest.get("prompt_signature") == sig)
                    )
                    else None
                )
                prompt_file = await asyncio.to_thread(
                    self._write_frozen_prompt,
                    task_id=None,
                    seat_key=seat_key,
                    role_kind=role_kind,
                    role_key=role_key,
                    role_charter=str(spec_resolved.get("charter") or ""),
                    owned_paths=owned_paths,
                    worktree_mode=worktree_mode,
                    overwrite=not bool(resume_sid),
                    dispatch_id=dispatch_id,
                    memory_markdown=memory_markdown,
                    knowledge_section=proj_knowledge.prompt_section,
                    direct_chat=True,
                )
                session = await self._build_session(
                    WorkerSessionSpec(
                        dispatch_id=dispatch_id,
                        task_id=None,
                        seat_key=seat_key,
                        role_kind=role_kind,
                        role_key=role_key,
                        work_dir=effective_work_dir,
                        prompt_file=prompt_file,
                        prompt_signature=sig,
                        profile_id=spec_resolved.get("profile_id"),
                        project_id=eff_project_id,
                        resume_session_id=resume_sid,
                        mcp_token=None,
                        specialist_id=specialist_id,
                        memory_version_used=memory_version_used,
                        knowledge=proj_knowledge,
                        routing_text=str(prompt_text or "").strip()[:1000] or None,
                        allow_smart_routing=bool(spec_resolved.get("allow_smart_routing", False)),
                    )
                )
                registered = False
                try:
                    row = await db_live_workers.upsert_direct_chat_dispatch({
                        "id": dispatch_id,
                        "manager_id": manager_id,
                        "coordinator_session_key": None,
                        "seat_key": seat_key,
                        "role_kind": role_kind,
                        "role_key": role_key,
                        "role_charter": str(spec_resolved.get("charter") or ""),
                        "title": str(spec_resolved.get("display_name") or seat_key),
                        "spec": prompt_text,
                        "profile_id": spec_resolved.get("profile_id"),
                        "worktree_mode": worktree_mode,
                        "work_dir": effective_work_dir,
                        "workspace_id": workspace_id,
                        "owned_paths": owned_paths,
                        "state": "working",
                        "keep_open": False,
                        "transport_mode": session.transport_mode,
                        "prompt_signature": sig,
                        "provider_session_id": resume_sid,
                        "runtime_type": session.runtime_type,
                        "turn_count": int(latest.get("turn_count") or 0) if (reusable and latest) else 0,
                        "cached_input_tokens": int(latest.get("cached_input_tokens") or 0) if (reusable and latest) else 0,
                        "total_input_tokens": int(latest.get("total_input_tokens") or 0) if (reusable and latest) else 0,
                        "last_outcome": latest.get("last_outcome") if (reusable and latest) else None,
                        "last_summary": latest.get("last_summary") if (reusable and latest) else None,
                        "files_modified": list(latest.get("files_modified") or ()) if (reusable and latest) else [],
                        "review_mode": "on_demand",
                        "idle_expires_at": None,
                        "ended_at": None,
                        "specialist_id": specialist_id,
                        "project_id": eff_project_id,
                        "chat_session_id": chat_session_id,
                        "memory_version_used": memory_version_used,
                        "knowledge_sha256": knowledge_sha256,
                        "lease_owner": self._instance_id,
                    })
                    initial_seq = await self._safe_max_event_seq(dispatch_id)
                    new_handle = _LiveHandle(
                        dispatch_id=dispatch_id,
                        task_id=None,
                        manager_id=manager_id,
                        seat_key=seat_key,
                        role_kind=role_kind,
                        role_key=role_key,
                        session=session,
                        prompt_signature=sig,
                        run_id=f"live-{dispatch_id}",
                        work_dir=effective_work_dir,
                        dispatch_kind="direct_chat",
                        specialist_id=specialist_id,
                        project_id=eff_project_id,
                        chat_session_id=chat_session_id,
                        memory_version_used=memory_version_used,
                        knowledge_sha256=knowledge_sha256,
                        base_repo_dir=workspace_id,
                        worktree_mode=worktree_mode,
                        role_charter=str(spec_resolved.get("charter") or ""),
                        owned_paths=list(owned_paths),
                        keep_open=False,
                        state="starting",
                        generation=self._alloc_handle_generation(),
                        last_idle_at=self._clock(),
                        event_seq=initial_seq,
                        persist_event_cb=self._schedule_persist_event,
                        launch_settings=getattr(session, "_looper_launch_settings", None),
                        launch=getattr(session, "_looper_launch", None),
                    )
                    if before_launch is not None:
                        await before_launch(chat_session_id)
                    if chat_sink is not None and hasattr(chat_sink, "set_session_id"):
                        chat_sink.set_session_id(chat_session_id)
                    new_handle.append_event(
                        "resumed" if resume_sid else "started",
                        f"direct chat with {seat_key} ({session.runtime_type}/{session.transport_mode})",
                        {"specialist_id": specialist_id, "reused": bool(resume_sid)},
                        actor="operator",
                    )
                    self._handles[dispatch_id] = new_handle
                    registered = True
                except BaseException:
                    if not registered:
                        await self._cleanup_unregistered_session(session, dispatch_id=dispatch_id)
                    raise
                self._publish_state(row, reused=bool(resume_sid))
                first_turn = _QueuedTurn(
                    prompt=prompt_text,
                    message_id=message_id,
                    sinks=[chat_sink] if chat_sink is not None else [],
                )
                async with new_handle.lock:
                    launched = self._launch_turn_locked(new_handle, first_turn)
                if not launched and chat_sink is not None:
                    await self._finalize_sinks([chat_sink], "", "released")
                return row, new_handle, ("resumed" if resume_sid else "started")

    async def _deliver_to_live_handle(
        self,
        handle: _LiveHandle,
        *,
        did: str,
        thread_id: str,
        task_id: str | None,
        seat_key: str,
        prompt: str,
        eff_delivery: str,
        chat_sink: Any = None,
        message_id: str | None = None,
        before_launch: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any] | None:
        """Deliver an operator workbench prompt to an already-live handle (idle -> wake, working -> steer/queue)."""
        async with handle.lock:
            if self._handles.get(did) is not handle or handle.state not in ("idle", "working"):
                return None
            if handle.state == "idle":
                start_token = self._begin_starting_op("wake live worker for operator chat")
                try:
                    if before_launch is not None:
                        await before_launch(thread_id)
                    if chat_sink is not None and hasattr(chat_sink, "set_session_id"):
                        chat_sink.set_session_id(thread_id)
                    updated_row = await db_live_workers.update_dispatch(
                        did,
                        {
                            "state": "working",
                            "idle_expires_at": None,
                            "chat_session_id": thread_id,
                            "lease_owner": self._instance_id,
                        },
                    )
                    handle.append_event("turn_start", prompt[:500], {"source": "operator_chat"}, actor="operator")
                    launched = self._launch_turn_locked(
                        handle,
                        _QueuedTurn(
                            prompt=prompt,
                            message_id=message_id,
                            sinks=[chat_sink] if chat_sink is not None else [],
                        ),
                    )
                finally:
                    self._end_starting_op(start_token)
                if not launched:
                    return None
                if updated_row is not None:
                    self._publish_state(updated_row)
                return {"dispatch_id": did, "session_id": thread_id, "delivery_mode": "woken"}

            if not self._is_driver_alive(handle):
                # Driver already exited; evict stale handle so caller cold-resumes instead of queuing onto a dead task.
                self._handles.pop(did, None)
                if handle.task_id is not None and self._by_seat.get((handle.task_id, handle.seat_key)) == did:
                    self._by_seat.pop((handle.task_id, handle.seat_key), None)
                handle.state = "failed"
                return None

            self._require_not_draining("deliver operator chat to live worker")
            if before_launch is not None:
                await before_launch(thread_id)
            if chat_sink is not None and hasattr(chat_sink, "set_session_id"):
                chat_sink.set_session_id(thread_id)

            if eff_delivery == "steer" and handle.session.can_steer:
                res = await handle.session.steer(prompt)
                if res is DeliveryResult.ACCEPTED:
                    if chat_sink is not None and handle.active_turn is not None:
                        handle.active_turn.sinks.append(chat_sink)
                    handle.append_event("steer", prompt[:500], {"source": "operator_chat"}, actor="operator")
                    self._publish_delta(
                        task_id=task_id or f"direct:{did}",
                        dispatch_id=did,
                        seat_key=seat_key,
                        kind="steer",
                        text=prompt[:500],
                        meta={"source": "operator_chat"},
                    )
                    return {"dispatch_id": did, "session_id": thread_id, "delivery_mode": "steered"}
            handle.pending_prompts.append(
                _QueuedTurn(
                    prompt=prompt,
                    message_id=message_id,
                    sinks=[chat_sink] if chat_sink is not None else [],
                )
            )
            handle.append_event("turn_start", prompt[:500], {"stage": "queued", "source": "operator_chat"}, actor="operator")
            return {
                "dispatch_id": did,
                "session_id": thread_id,
                "delivery_mode": "queued",
                **({"fallback_reason": "runtime_no_mid_turn_input"} if eff_delivery == "steer" else {}),
            }

    async def operator_send(
        self,
        *,
        target_kind: str,
        text: str,
        dispatch_id: str | None = None,
        specialist_id: str | None = None,
        project_id: str | None = None,
        delivery: str | None = None,
        message_id: str | None = None,
        chat_sink: Any = None,
        before_launch: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Deliver an operator workbench direct-chat message to a ``live_worker`` or ``specialist``.

        - For active task workers (``dispatch_kind == 'task'``), mirrors a concise audit entry into
          the Task Room (``sender_kind='operator'``, ``via='operator_direct'``), increments
          ``tasks.human_interventions``, and schedules a debounced/immediate ``@lead`` wakeup.
        - Supports ``delivery='steer'`` (or default ``queue``) and attaches ``chat_sink`` for live SSE.
        - Invokes ``before_launch(thread_id)`` BEFORE launching/steering/queuing a turn so user messages
          are always persisted before assistant replies on the exact resolved thread.
        """
        prompt = text.strip()
        if not prompt:
            raise OpError(ErrorCode.INVALID, "text is required")
        self._require_not_draining("deliver operator chat to live worker")
        eff_delivery = delivery or "queue"

        if target_kind == "specialist":
            if not specialist_id:
                raise OpError(ErrorCode.INVALID, "specialist_id is required for target.kind='specialist'")
            row, handle, mode = await self._ensure_direct_chat_dispatch(
                specialist_id,
                project_id=project_id,
                prompt_text=prompt,
                chat_sink=chat_sink,
                message_id=message_id,
                before_launch=before_launch,
            )
            did = str(row["id"])
            if mode in ("started", "resumed"):
                return {
                    "dispatch_id": did,
                    "session_id": db_chat.worker_chat_thread(did),
                    "delivery_mode": mode,
                }
            # Existing live handle for this specialist: deliver into it below.
            dispatch_id = did
        elif target_kind == "live_worker":
            if not dispatch_id:
                raise OpError(ErrorCode.INVALID, "dispatch_id is required for target.kind='live_worker'")
            row = await db_live_workers.get_dispatch(dispatch_id)
            if row is None:
                raise OpError(ErrorCode.NOT_FOUND, f"live worker dispatch {dispatch_id!r} not found")
        else:
            raise OpError(ErrorCode.INVALID, f"unsupported operator_send target_kind {target_kind!r}")

        did = str(row["id"])
        thread_id = db_chat.worker_chat_thread(did)
        task_id = str(row["task_id"]) if row.get("task_id") is not None else None
        seat_key = str(row["seat_key"])

        receipt_key = (did, str(message_id)) if message_id else None
        receipts = getattr(self, "_operator_message_receipts", None)
        if receipt_key is not None and receipts is not None and receipt_key in receipts:
            receipts.move_to_end(receipt_key)
            existing_receipt = dict(receipts[receipt_key])
            existing_receipt["duplicate"] = True
            return existing_receipt

        def _record_operator_receipt(result: dict[str, Any]) -> dict[str, Any]:
            if receipt_key is not None and receipts is not None:
                receipts[receipt_key] = dict(result)
                receipts.move_to_end(receipt_key)
                while len(receipts) > 2048:
                    receipts.popitem(last=False)
            return result

        # Audit mirror + human_interventions increment when operator directly intervenes on a task worker.
        if task_id is not None and row.get("dispatch_kind", "task") == "task":
            with contextlib.suppress(Exception):
                await db_room.add(
                    task_id,
                    sender_seat="operator",
                    sender_kind="operator",
                    via="operator_direct",
                    kind="info",
                    audience=[seat_key, "lead"],
                    cc_planner=True,
                    body=f"[Direct to @{seat_key}] {prompt[:500]}",
                    delivery_state="steered" if eff_delivery == "steer" else "queued",
                    assign_self_thread=True,
                )
            with contextlib.suppress(Exception):
                await db_live_workers.increment_human_interventions(task_id, 1)
            self._schedule_operator_lead_wake(
                task_id,
                f"Operator sent direct message to @{seat_key}: {prompt[:160]}",
                immediate=False,
            )

        handle = self._handles.get(did)
        if handle is not None:
            delivered = await self._deliver_to_live_handle(
                handle,
                did=did,
                thread_id=thread_id,
                task_id=task_id,
                seat_key=seat_key,
                prompt=prompt,
                eff_delivery=eff_delivery,
                chat_sink=chat_sink,
                message_id=message_id,
                before_launch=before_launch,
            )
            if delivered is not None:
                return _record_operator_receipt(delivered)

        # Cold / released dispatch: resume task seat or direct_chat specialist.
        if task_id is not None:
            task = await db_tasks.get_task(task_id)
            if task is None:
                raise OpError(ErrorCode.NOT_FOUND, f"task {task_id!r} not found")
            item = {
                "seat_key": seat_key,
                "specialist_id": row.get("specialist_id"),
                "role_kind": row["role_kind"],
                "role_key": row["role_key"],
                "role_charter": row.get("role_charter") or "",
                "title": row.get("title") or seat_key,
                "spec": prompt,
                "profile_id": row.get("profile_id"),
                "worktree_mode": row.get("worktree_mode") or "shared",
                "work_dir": row.get("workspace_id") or row["work_dir"],
                "owned_paths": list(row.get("owned_paths") or ()),
                "keep_open": bool(row.get("keep_open", False)),
                "review_mode": row.get("review_mode") or "async",
                "reuse_existing": True,
                "fresh_session": False,
            }
            if before_launch is not None:
                await before_launch(thread_id)
            if chat_sink is not None and hasattr(chat_sink, "set_session_id"):
                chat_sink.set_session_id(thread_id)
            await self._start_or_reuse_seat(
                task=task,
                manager_id=str(row["manager_id"]),
                coordinator_session_key=str(row.get("coordinator_session_key") or task_key(task_id).text),
                item=item,
                existing=row,
                chat_sink=chat_sink,
                message_id=message_id,
            )
            return _record_operator_receipt({"dispatch_id": did, "session_id": thread_id, "delivery_mode": "resumed"})

        # Cold direct_chat dispatch backed by a specialist: always propagate resolved dispatch_id & thread_id
        # and deliver the prompt if an active live handle was reused.
        if row.get("specialist_id"):
            dc_row, dc_handle, mode = await self._ensure_direct_chat_dispatch(
                str(row["specialist_id"]),
                project_id=row.get("project_id"),
                prompt_text=prompt,
                chat_sink=chat_sink,
                message_id=message_id,
                before_launch=before_launch,
            )
            eff_did = str(dc_row["id"])
            eff_thread = db_chat.worker_chat_thread(eff_did)
            if mode == "reuse_live":
                delivered = await self._deliver_to_live_handle(
                    dc_handle,
                    did=eff_did,
                    thread_id=eff_thread,
                    task_id=None,
                    seat_key=str(dc_row.get("seat_key") or seat_key),
                    prompt=prompt,
                    eff_delivery=eff_delivery,
                    chat_sink=chat_sink,
                    message_id=message_id,
                    before_launch=before_launch,
                )
                if delivered is not None:
                    return delivered
            return {"dispatch_id": eff_did, "session_id": eff_thread, "delivery_mode": mode}

        if row.get("dispatch_kind") == "session":
            resumed = await self._resume_session_dispatch(
                row,
                prompt_text=prompt,
                chat_sink=chat_sink,
                message_id=message_id,
                before_launch=before_launch,
            )
            return resumed

        raise OpError(ErrorCode.CONFLICT, f"live worker dispatch {did!r} cannot be resumed")

    async def start_session_workers(
        self,
        *,
        manager_id: str,
        session_key: str,
        workers: Sequence[Mapping[str, Any]],
        work_dir: str | None = None,
        project_id: str | None = None,
        parent_dispatch_id: str | None = None,
    ) -> dict[str, Any]:
        """Spawn 1..N Bot-owned ``Worker Sessions`` (``dispatch_kind='session'``) under a Bot Session.

        Supports optional ``parent_dispatch_id`` recursion up to ``MAX_WORKER_TREE_DEPTH`` (4),
        nullable per-worker ``project_id`` resolved from ``work_dir`` without forcing a default project,
        and auto-populates the root Bot Session's ``project_id`` only when it is currently ``NULL``.
        """
        if not workers:
            raise OpError(ErrorCode.INVALID, "workers must contain at least one worker spec")
        start_token = self._begin_starting_op("start session live workers")
        try:
            return await self._start_session_workers_impl(
                manager_id=manager_id,
                session_key=session_key,
                workers=workers,
                work_dir=work_dir,
                project_id=project_id,
                parent_dispatch_id=parent_dispatch_id,
            )
        finally:
            self._end_starting_op(start_token)

    async def _start_session_workers_impl(
        self,
        *,
        manager_id: str,
        session_key: str,
        workers: Sequence[Mapping[str, Any]],
        work_dir: str | None = None,
        project_id: str | None = None,
        parent_dispatch_id: str | None = None,
    ) -> dict[str, Any]:
        session_row = await db_bot_sessions.get_session(bot_id=manager_id, session_key=session_key)
        if session_row is None:
            raise OpError(
                ErrorCode.NOT_FOUND,
                f"bot session ({manager_id!r}, {session_key!r}) not found",
            )
        legacy_task_id = str(session_row["legacy_task_id"]) if session_row.get("legacy_task_id") else None
        root_project_id = str(session_row["project_id"]) if session_row.get("project_id") else None

        if work_dir is not None and not await asyncio.to_thread(_is_existing_dir, work_dir):
            raise OpError(ErrorCode.INVALID_PATH, f"work_dir does not exist: {work_dir}")

        started: list[dict[str, Any]] = []
        seen_seats: set[str] = set()
        for idx, raw in enumerate(workers):
            spec_text = str(raw.get("spec") or "").strip()
            if not spec_text:
                raise OpError(ErrorCode.INVALID, f"workers[{idx}].spec must be non-empty")

            raw_parent = str(raw.get("parent_dispatch_id") or parent_dispatch_id or "").strip() or None
            tree_depth = 1
            if raw_parent is not None:
                parent_row = await db_live_workers.get_dispatch(raw_parent)
                if parent_row is None:
                    raise OpError(ErrorCode.NOT_FOUND, f"parent worker dispatch {raw_parent!r} not found")
                same_owner = str(parent_row.get("manager_id") or "") == manager_id and (
                    str(parent_row.get("coordinator_session_key") or "") == session_key
                    or (legacy_task_id is not None and str(parent_row.get("task_id") or "") == legacy_task_id)
                )
                if not same_owner:
                    raise OpError(
                        ErrorCode.INVALID,
                        f"parent worker dispatch {raw_parent!r} does not belong to session ({manager_id!r}, {session_key!r})",
                    )
                tree_depth = int(parent_row.get("tree_depth") or 1) + 1
                if tree_depth > db_bot_sessions.MAX_WORKER_TREE_DEPTH:
                    raise OpError(
                        ErrorCode.INVALID,
                        f"worker nesting depth {tree_depth} exceeds maximum allowed depth {db_bot_sessions.MAX_WORKER_TREE_DEPTH}",
                        details={
                            "reason": "worker_depth_limit_exceeded",
                            "max_depth": db_bot_sessions.MAX_WORKER_TREE_DEPTH,
                            "parent_dispatch_id": raw_parent,
                        },
                    )

            role_kind = str(raw.get("role_kind") or "work").strip().lower()
            if role_kind not in ("work", "review"):
                raise OpError(ErrorCode.INVALID, f"workers[{idx}].role_kind must be 'work' or 'review'")
            role_key = str(raw.get("role_key") or ("reviewer" if role_kind == "review" else "worker")).strip() or "worker"
            raw_seat = str(raw.get("seat_key") or "").strip()
            raw_name = str(raw.get("name") or "").strip()
            if raw_seat:
                seat_key = validate_seat_key(raw_seat)
            elif raw_name:
                seat_key = validate_seat_key(raw_name if "@" in raw_name else f"{role_key}@{raw_name}")
            else:
                seat_key = validate_seat_key(f"{role_key}@s-{uuid.uuid4().hex[:6]}")
            if seat_key in seen_seats:
                raise OpError(ErrorCode.CONFLICT, f"duplicate seat_key {seat_key!r} in spawn_workers batch")
            seen_seats.add(seat_key)

            explicit_pid = str(raw.get("project_id") or project_id or "").strip() or None
            explicit_proj: dict[str, Any] | None = None
            if explicit_pid is not None:
                explicit_proj = await db_projects.get_project(explicit_pid)
                if explicit_proj is None:
                    raise OpError(ErrorCode.NOT_FOUND, f"project {explicit_pid!r} not found")

            seat_base_dir: str | None = (
                str(raw.get("work_dir") or "").strip()
                or (work_dir.strip() if work_dir else "")
                or (str(explicit_proj.get("work_dir") or "").strip() if explicit_proj else "")
                or str(session_row.get("primary_work_dir") or "").strip()
                or None
            )
            if seat_base_dir is None and root_project_id:
                root_proj = await db_projects.get_project(root_project_id)
                if root_proj and root_proj.get("work_dir"):
                    seat_base_dir = str(root_proj["work_dir"])

            if seat_base_dir is not None and not await asyncio.to_thread(_is_existing_dir, seat_base_dir):
                raise OpError(ErrorCode.INVALID_PATH, f"workers[{idx}].work_dir does not exist: {seat_base_dir}")

            eff_project_id = explicit_pid
            if eff_project_id is None and seat_base_dir is not None:
                eff_project_id = await db_bot_sessions.match_project_for_work_dir(seat_base_dir)
            if eff_project_id is None:
                eff_project_id = root_project_id

            if eff_project_id is not None and not root_project_id:
                populated = await db_bot_sessions.maybe_populate_session_project(
                    manager_id,
                    session_key,
                    seat_base_dir,
                    project_id=eff_project_id,
                )
                if populated:
                    root_project_id = eff_project_id

            dispatch_id = f"lw-{uuid.uuid4().hex[:12]}"
            chat_session_id = db_chat.worker_chat_thread(dispatch_id)
            owned_paths = [_normalize_owned_path(p) for p in (raw.get("owned_paths") or ()) if str(p).strip()]
            desired_mode = str(raw.get("worktree_mode") or "shared").strip().lower()
            if desired_mode not in ("shared", "worktree"):
                raise OpError(ErrorCode.INVALID, f"workers[{idx}].worktree_mode must be 'shared' or 'worktree'")

            workspace_id: str | None = None
            if seat_base_dir is None:
                sandbox_dir = await asyncio.to_thread(
                    _ensure_dir, self._safe_direct_chat_path(dispatch_id, "sandbox")
                )
                effective_work_dir = str(sandbox_dir)
                worktree_mode = "shared"
            else:
                is_git = await asyncio.to_thread(_is_git_repo, seat_base_dir)
                if desired_mode == "worktree" and is_git:
                    wt_dir = self._safe_direct_chat_path(dispatch_id, "worktree")
                    branch = f"looper/session-{_safe_slug(seat_key)}-{dispatch_id}"
                    await asyncio.to_thread(_git_add_worktree, seat_base_dir, wt_dir, branch)
                    effective_work_dir = str(wt_dir)
                    workspace_id = seat_base_dir
                    worktree_mode = "worktree"
                else:
                    effective_work_dir = seat_base_dir
                    worktree_mode = "shared"

            role_charter = str(raw.get("role_charter") or "").strip()
            eff_title = str(raw.get("title") or raw_name or seat_key).strip()
            eff_profile = str(raw["profile_id"]).strip() if raw.get("profile_id") else None
            proj_knowledge = await self._load_project_knowledge(eff_project_id, effective_work_dir)
            vault_cfg = await self._resolve_worker_vault(eff_project_id, role_kind)
            vault_section = ""
            if vault_cfg is not None:
                from .ops import vault as ops_vault

                vault_section = ops_vault.run_section(vault_cfg)
            sig = compute_prompt_signature(
                role_kind=role_kind,
                role_key=role_key,
                role_charter=role_charter,
                owned_paths=owned_paths,
                worktree_mode=worktree_mode,
                mcp_tool_names=(),
                knowledge_sha256=proj_knowledge.sha256,
            )
            prompt_file = await asyncio.to_thread(
                self._write_frozen_prompt,
                task_id=legacy_task_id,
                seat_key=seat_key,
                role_kind=role_kind,
                role_key=role_key,
                role_charter=role_charter,
                owned_paths=owned_paths,
                worktree_mode=worktree_mode,
                overwrite=True,
                dispatch_id=dispatch_id,
                knowledge_section=proj_knowledge.prompt_section,
                vault_section=vault_section,
                direct_chat=True,
            )
            session = await self._build_session(
                WorkerSessionSpec(
                    dispatch_id=dispatch_id,
                    task_id=legacy_task_id,
                    seat_key=seat_key,
                    role_kind=role_kind,
                    role_key=role_key,
                    work_dir=effective_work_dir,
                    prompt_file=prompt_file,
                    prompt_signature=sig,
                    profile_id=eff_profile,
                    project_id=eff_project_id,
                    resume_session_id=None,
                    mcp_token=None,
                    knowledge=proj_knowledge,
                    routing_text=str(spec_text or "").strip()[:1000] or None,
                    allow_smart_routing=bool(raw.get("allow_smart_routing", False)),
                )
            )
            registered = False
            try:
                row = await db_live_workers.upsert_session_dispatch({
                    "id": dispatch_id,
                    "task_id": legacy_task_id,
                    "manager_id": manager_id,
                    "coordinator_session_key": session_key,
                    "seat_key": seat_key,
                    "role_kind": role_kind,
                    "role_key": role_key,
                    "role_charter": role_charter,
                    "title": eff_title,
                    "spec": spec_text,
                    "profile_id": eff_profile,
                    "allow_smart_routing": bool(raw.get("allow_smart_routing", False)),
                    "worktree_mode": worktree_mode,
                    "work_dir": effective_work_dir,
                    "workspace_id": workspace_id,
                    "owned_paths": owned_paths,
                    "state": "working",
                    "keep_open": bool(raw.get("keep_open", False)),
                    "transport_mode": session.transport_mode,
                    "prompt_signature": sig,
                    "provider_session_id": None,
                    "runtime_type": session.runtime_type,
                    "review_mode": str(raw.get("review_mode") or "on_demand"),
                    "project_id": eff_project_id,
                    "chat_session_id": chat_session_id,
                    "knowledge_sha256": proj_knowledge.sha256,
                    "lease_owner": self._instance_id,
                    "parent_dispatch_id": raw_parent,
                    "tree_depth": tree_depth,
                })
                initial_seq = await self._safe_max_event_seq(dispatch_id)
                new_handle = _LiveHandle(
                    dispatch_id=dispatch_id,
                    task_id=legacy_task_id,
                    manager_id=manager_id,
                    seat_key=seat_key,
                    role_kind=role_kind,
                    role_key=role_key,
                    session=session,
                    prompt_signature=sig,
                    run_id=f"live-{dispatch_id}",
                    work_dir=effective_work_dir,
                    dispatch_kind="session",
                    project_id=eff_project_id,
                    chat_session_id=chat_session_id,
                    knowledge_sha256=proj_knowledge.sha256,
                    base_repo_dir=workspace_id,
                    worktree_mode=worktree_mode,
                    role_charter=role_charter,
                    owned_paths=list(owned_paths),
                    keep_open=bool(raw.get("keep_open", False)),
                    state="starting",
                    generation=self._alloc_handle_generation(),
                    last_idle_at=self._clock(),
                    event_seq=initial_seq,
                    persist_event_cb=self._schedule_persist_event,
                    launch_settings=getattr(session, "_looper_launch_settings", None),
                    launch=getattr(session, "_looper_launch", None),
                )
                new_handle.append_event(
                    "turn_start",
                    spec_text[:500],
                    {"session_key": session_key, "tree_depth": tree_depth, "parent_dispatch_id": raw_parent},
                    actor="coordinator",
                )
                pb_block, pb_versions = await self._matched_playbooks_for_worker(
                    manager_id,
                    f"{role_key}\n{role_charter}\n{spec_text}",
                    {},
                )
                if pb_versions:
                    new_handle.pending_receipt_patch["playbooks"] = dict(pb_versions)
                initial_prompt = f"{pb_block}\n\n{spec_text}" if pb_block else spec_text
                self._handles[dispatch_id] = new_handle
                registered = True
            except BaseException:
                if not registered:
                    await self._cleanup_unregistered_session(session, dispatch_id=dispatch_id)
                raise
            self._publish_state(row, reused=False)
            async with new_handle.lock:
                self._launch_turn_locked(new_handle, _QueuedTurn(prompt=initial_prompt))
            started.append(serialize_worker(row, reused=False, live_handle=new_handle))

        return {
            "bot_id": manager_id,
            "session_key": session_key,
            "workers": started,
        }

    async def _resume_session_dispatch(
        self,
        row: Mapping[str, Any],
        *,
        prompt_text: str,
        chat_sink: Any = None,
        message_id: str | None = None,
        before_launch: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Cold-resume a released/stopped ``dispatch_kind='session'`` worker dispatch."""
        start_token = self._begin_starting_op("resume session live worker")
        try:
            return await self._resume_session_dispatch_impl(
                row,
                prompt_text=prompt_text,
                chat_sink=chat_sink,
                message_id=message_id,
                before_launch=before_launch,
            )
        finally:
            self._end_starting_op(start_token)

    async def _resume_session_dispatch_impl(
        self,
        row: Mapping[str, Any],
        *,
        prompt_text: str,
        chat_sink: Any = None,
        message_id: str | None = None,
        before_launch: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        dispatch_id = str(row["id"])
        thread_id = db_chat.worker_chat_thread(dispatch_id)
        manager_id = str(row["manager_id"])
        session_key = str(row.get("coordinator_session_key") or "")
        seat_key = str(row["seat_key"])
        role_kind = str(row.get("role_kind") or "work")
        role_key = str(row.get("role_key") or "worker")
        role_charter = str(row.get("role_charter") or "")
        owned_paths = list(row.get("owned_paths") or ())
        eff_project_id = str(row["project_id"]) if row.get("project_id") else None
        legacy_task_id = str(row["task_id"]) if row.get("task_id") else None
        workspace_id = str(row["workspace_id"]) if row.get("workspace_id") else None
        worktree_mode = str(row.get("worktree_mode") or "shared")

        effective_work_dir = str(row.get("work_dir") or "")
        if not effective_work_dir or not await asyncio.to_thread(_is_existing_dir, effective_work_dir):
            if workspace_id and await asyncio.to_thread(_is_existing_dir, workspace_id):
                effective_work_dir = workspace_id
                worktree_mode = "shared"
            else:
                sandbox_dir = await asyncio.to_thread(
                    _ensure_dir, self._safe_direct_chat_path(dispatch_id, "sandbox")
                )
                effective_work_dir = str(sandbox_dir)
                worktree_mode = "shared"

        async with self._dispatch_lock(dispatch_id):
            live = self._handles.get(dispatch_id)
            if live is not None:
                delivered = await self._deliver_to_live_handle(
                    live,
                    did=dispatch_id,
                    thread_id=thread_id,
                    task_id=legacy_task_id,
                    seat_key=seat_key,
                    prompt=prompt_text,
                    eff_delivery="queue",
                    chat_sink=chat_sink,
                    before_launch=before_launch,
                )
                if delivered is not None:
                    return delivered

            proj_knowledge = await self._load_project_knowledge(eff_project_id, effective_work_dir)
            knowledge_sha256 = (
                str(row["knowledge_sha256"]) if row.get("knowledge_sha256") is not None else proj_knowledge.sha256
            )
            sig = compute_prompt_signature(
                role_kind=role_kind,
                role_key=role_key,
                role_charter=role_charter,
                owned_paths=owned_paths,
                worktree_mode=worktree_mode,
                mcp_tool_names=(),
                knowledge_sha256=knowledge_sha256,
            )
            resume_sid = (
                str(row["provider_session_id"])
                if (
                    row.get("provider_session_id")
                    and (not row.get("prompt_signature") or row.get("prompt_signature") == sig)
                )
                else None
            )
            prompt_file = await asyncio.to_thread(
                self._write_frozen_prompt,
                task_id=legacy_task_id,
                seat_key=seat_key,
                role_kind=role_kind,
                role_key=role_key,
                role_charter=role_charter,
                owned_paths=owned_paths,
                worktree_mode=worktree_mode,
                overwrite=not bool(resume_sid),
                dispatch_id=dispatch_id,
                knowledge_section=proj_knowledge.prompt_section,
                direct_chat=True,
            )
            session = await self._build_session(
                WorkerSessionSpec(
                    dispatch_id=dispatch_id,
                    task_id=legacy_task_id,
                    seat_key=seat_key,
                    role_kind=role_kind,
                    role_key=role_key,
                    work_dir=effective_work_dir,
                    prompt_file=prompt_file,
                    prompt_signature=sig,
                    profile_id=row.get("profile_id"),
                    project_id=eff_project_id,
                    resume_session_id=resume_sid,
                    mcp_token=None,
                    knowledge=proj_knowledge,
                    routing_text=str(row.get("spec") or "").strip()[:1000] or None,
                    allow_smart_routing=bool(row.get("allow_smart_routing", False)),
                )
            )
            registered = False
            try:
                updated = await db_live_workers.upsert_session_dispatch({
                    **dict(row),
                    "work_dir": effective_work_dir,
                    "worktree_mode": worktree_mode,
                    "state": "working",
                    "transport_mode": session.transport_mode,
                    "prompt_signature": sig,
                    "provider_session_id": resume_sid,
                    "runtime_type": session.runtime_type,
                    "idle_expires_at": None,
                    "ended_at": None,
                    "chat_session_id": thread_id,
                    "knowledge_sha256": knowledge_sha256,
                    "lease_owner": self._instance_id,
                })
                initial_seq = await self._safe_max_event_seq(dispatch_id)
                new_handle = _LiveHandle(
                    dispatch_id=dispatch_id,
                    task_id=legacy_task_id,
                    manager_id=manager_id,
                    seat_key=seat_key,
                    role_kind=role_kind,
                    role_key=role_key,
                    session=session,
                    prompt_signature=sig,
                    run_id=f"live-{dispatch_id}",
                    work_dir=effective_work_dir,
                    dispatch_kind="session",
                    project_id=eff_project_id,
                    chat_session_id=thread_id,
                    knowledge_sha256=knowledge_sha256,
                    base_repo_dir=workspace_id,
                    worktree_mode=worktree_mode,
                    role_charter=role_charter,
                    owned_paths=list(owned_paths),
                    keep_open=bool(row.get("keep_open", False)),
                    state="starting",
                    generation=self._alloc_handle_generation(),
                    last_idle_at=self._clock(),
                    event_seq=initial_seq,
                    persist_event_cb=self._schedule_persist_event,
                    launch_settings=getattr(session, "_looper_launch_settings", None),
                    launch=getattr(session, "_looper_launch", None),
                )
                if before_launch is not None:
                    await before_launch(thread_id)
                if chat_sink is not None and hasattr(chat_sink, "set_session_id"):
                    chat_sink.set_session_id(thread_id)
                new_handle.append_event(
                    "turn_start",
                    prompt_text[:500],
                    {"session_key": session_key, "reused": bool(resume_sid), "source": "operator_chat"},
                    actor="operator",
                )
                self._handles[dispatch_id] = new_handle
                registered = True
            except BaseException:
                if not registered:
                    await self._cleanup_unregistered_session(session, dispatch_id=dispatch_id)
                raise
            self._publish_state(updated, reused=bool(resume_sid))
            first_turn = _QueuedTurn(
                prompt=prompt_text,
                message_id=message_id,
                sinks=[chat_sink] if chat_sink is not None else [],
            )
            async with new_handle.lock:
                launched = self._launch_turn_locked(new_handle, first_turn)
            if not launched and chat_sink is not None:
                await self._finalize_sinks([chat_sink], "", "released")
            return {"dispatch_id": dispatch_id, "session_id": thread_id, "delivery_mode": "resumed"}

    async def stop_session_tree(
        self,
        *,
        bot_id: str,
        session_key: str,
        legacy_task_id: str | None = None,
        parent_dispatch_id: str | None = None,
        cleanup_worktrees: bool = False,
    ) -> list[dict[str, Any]]:
        """Bottom-up cascade stop for all worker dispatches under a Bot Session (or a sub-tree root)."""
        if parent_dispatch_id is not None:
            descendants = await db_bot_sessions.list_descendant_dispatches(
                parent_dispatch_id=parent_dispatch_id, active_only=False
            )
            root_row = await db_live_workers.get_dispatch(parent_dispatch_id)
            targets = [*descendants, *([root_row] if root_row is not None else [])]
        else:
            seen: dict[str, dict[str, Any]] = {}
            by_session = await db_live_workers.list_dispatches(
                manager_id=bot_id,
                coordinator_session_key=session_key,
            )
            for row in by_session:
                seen[str(row["id"])] = row
            if legacy_task_id:
                by_task = await db_live_workers.list_dispatches(task_id=legacy_task_id)
                for row in by_task:
                    seen[str(row["id"])] = row
            targets = sorted(
                seen.values(),
                key=lambda r: (int(r.get("tree_depth") or 1), str(r.get("created_at") or "")),
                reverse=True,
            )

        stopped: list[dict[str, Any]] = []
        for row in targets:
            did = str(row["id"])
            seat = str(row.get("seat_key") or "")
            depth = int(row.get("tree_depth") or 1)
            is_active = did in self._handles or row.get("state") in ("starting", "working", "idle", "stopping")
            if is_active:
                updated = await self._release_handle(did, persist=True, cleanup_worktree=cleanup_worktrees)
                stopped.append({
                    "dispatch_id": did,
                    "seat_key": seat,
                    "tree_depth": depth,
                    "state": str((updated or {}).get("state") or "released"),
                })
            elif cleanup_worktrees and row.get("worktree_mode") == "worktree":
                await self._cleanup_dispatch_worktree(row)
        return stopped
