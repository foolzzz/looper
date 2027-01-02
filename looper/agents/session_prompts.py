"""Service layer for universal per-session prompt snapshot recording and inspection."""

from __future__ import annotations

import asyncio
import difflib
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import asyncpg

from looper.db import session_prompts as db_session_prompts
from looper.db.connection import PoolNotInitializedError

from .llmrec.capture import redact_secret_text
from .system_prompt_mode import SystemPromptMode

logger = logging.getLogger(__name__)

DELIVERY_MODE_NOTES: dict[str, str] = {
    "native_system_prompt": "Delivered through the runtime's native system prompt channel (--system-prompt / API system / native ACP systemPrompt).",
    "append_system_prompt": "Appended after the runtime's default system prompt via --append-system-prompt(-file).",
    "developer_instructions": "Delivered via developer_instructions / AGENTS.md on top of the runtime's base prompt.",
    "acp_patch_or_rules_file": "Delivered via runtime --patch config or private rules/instructions file.",
    "first_user_prompt_prepend": "Prepended as the first text part of Turn 1 user prompt (runtime has no native system prompt flag on this transport).",
    "unknown": "Prompt delivery channel was not recorded for this session.",
}


def resolve_prompt_delivery_mode(
    runtime_type: str | None,
    *,
    system_prompt_mode: SystemPromptMode | str | None = None,
    native_system_prompt_sent: bool | None = None,
    transport: str | None = None,
) -> tuple[str, str]:
    """Return honest ``(delivery_mode, delivery_note)`` for how Looper delivers prompts to a runtime."""
    rt = (runtime_type or "").strip().lower()
    mode_str = (
        system_prompt_mode.value
        if isinstance(system_prompt_mode, SystemPromptMode)
        else str(system_prompt_mode or "").strip().lower()
    )
    is_replace = mode_str == "replace"
    tr = (transport or "").strip().lower()

    if not rt:
        mode = "unknown"
    elif rt == "api":
        mode = "native_system_prompt"
    elif rt in ("claude-code", "claude", "grok", "omp", "pi"):
        if tr == "acp" and rt == "grok":
            if native_system_prompt_sent is True:
                mode = "native_system_prompt"
            elif native_system_prompt_sent is False:
                mode = "first_user_prompt_prepend"
            else:
                mode = "unknown"
        else:
            mode = "native_system_prompt" if is_replace else "append_system_prompt"
    elif rt in ("codex", "ttadk-codex"):
        mode = "native_system_prompt" if is_replace else "developer_instructions"
    elif rt in ("dsh", "ttadk-dsh", "coco"):
        if tr == "acp":
            if native_system_prompt_sent is True:
                mode = "native_system_prompt"
            elif native_system_prompt_sent is False:
                mode = "first_user_prompt_prepend"
            else:
                mode = "unknown"
        else:
            mode = "acp_patch_or_rules_file"
    elif rt in ("dsh-acp", "grok-acp"):
        if native_system_prompt_sent is True:
            mode = "native_system_prompt"
        elif native_system_prompt_sent is False:
            mode = "first_user_prompt_prepend"
        else:
            mode = "unknown"
    elif rt in ("agy", "antigravity"):
        if native_system_prompt_sent is True:
            mode = "native_system_prompt"
        elif native_system_prompt_sent is False:
            mode = "first_user_prompt_prepend"
        else:
            mode = "unknown"
    elif rt in ("cursor-agent", "ttadk-cursor-agent", "cursor"):
        mode = "acp_patch_or_rules_file"
    else:
        mode = "unknown"
    return mode, DELIVERY_MODE_NOTES.get(mode, DELIVERY_MODE_NOTES["unknown"])


def canonical_bot_session_key(bot_id: str, raw_session_key: str) -> str:
    """Ensure bot session keys like ``main`` do not collide across distinct bots."""
    clean_bot = (bot_id or "manager").strip() or "manager"
    clean_key = (raw_session_key or "main").strip() or "main"
    prefix = f"{clean_bot}:"
    if clean_key.startswith(prefix):
        return clean_key
    return f"{prefix}{clean_key}"


async def record_session_prompt_snapshot(
    *,
    session_key: str,
    session_kind: str,
    task_id: str | None = None,
    bot_id: str | None = None,
    agent_id: str | None = None,
    runtime_type: str | None = None,
    model: str | None = None,
    delivery_mode: str = "unknown",
    system_prompt: str | None = None,
    system_prompt_sections: Sequence[Mapping[str, Any]] | None = None,
    first_user_prompt: str | None = None,
    turn_index: int | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Fail-open wrapper around ``db.session_prompts.record_snapshot``.

    Never raises or blocks a Bot, Coordinator, or Live Worker turn if persistence fails.
    """
    try:
        return await db_session_prompts.record_snapshot(
            session_key=session_key,
            session_kind=session_kind,
            task_id=task_id,
            bot_id=bot_id,
            agent_id=agent_id,
            runtime_type=runtime_type,
            model=model,
            delivery_mode=delivery_mode,
            system_prompt=system_prompt,
            system_prompt_sections=system_prompt_sections,
            first_user_prompt=first_user_prompt,
            turn_index=turn_index,
            pool=pool,
        )
    except PoolNotInitializedError:
        return None
    except Exception:
        logger.warning(
            "failed to record session prompt snapshot for session_key=%s",
            session_key,
            exc_info=True,
        )
        return None


def _session_label(row: Mapping[str, Any]) -> str:
    kind = str(row.get("session_kind") or "bot")
    key = str(row.get("session_key") or "")
    agent_id = str(row.get("agent_id") or "")
    bot_id = str(row.get("bot_id") or "")
    if kind == "coordinator":
        if bot_id and bot_id != "manager":
            return f"Coordinator ({bot_id})"
        return "Coordinator"
    if kind == "worker":
        if agent_id.startswith("live-worker-"):
            return f"Worker @{agent_id.removeprefix('live-worker-')}"
        return f"Worker ({key.removeprefix('worker:')[:12]})"
    if bot_id:
        short_key = key.removeprefix(f"{bot_id}:")
        return f"{bot_id} · {short_key}"
    return key


def _blob_availability(blob_hash: str | None, blob_map: Mapping[str, str]) -> tuple[str, str, bool]:
    """Classify a blob reference as ``available``, ``missing``, or ``empty``."""
    if not blob_hash:
        return "", "empty", False
    key = str(blob_hash)
    if key in blob_map:
        return blob_map[key], "available", False
    return "", "missing", True


def _build_diff(
    from_rev: int,
    to_rev: int,
    from_text: str,
    to_text: str,
    from_sections: Sequence[Mapping[str, Any]],
    to_sections: Sequence[Mapping[str, Any]],
    *,
    missing_blob_hashes: Sequence[str] = (),
) -> dict[str, Any]:
    missing_list = sorted({str(h) for h in missing_blob_hashes if h})
    diff_unavailable = bool(missing_list)
    if diff_unavailable:
        diff_lines: list[str] = []
    else:
        diff_lines = list(
            difflib.unified_diff(
                from_text.splitlines(),
                to_text.splitlines(),
                fromfile=f"revision-{from_rev}",
                tofile=f"revision-{to_rev}",
                lineterm="",
            )
        )
    def _index_sections(
        sections: Sequence[Mapping[str, Any]],
    ) -> list[tuple[tuple[str, int], Mapping[str, Any]]]:
        seen: dict[str, int] = {}
        indexed: list[tuple[tuple[str, int], Mapping[str, Any]]] = []
        for s in sections:
            k = str(s.get("key") or "")
            if not k:
                continue
            occ = seen.get(k, 0)
            seen[k] = occ + 1
            indexed.append(((k, occ), s))
        return indexed

    from_indexed = _index_sections(from_sections)
    to_indexed = _index_sections(to_sections)
    from_map = dict(from_indexed)
    to_map = dict(to_indexed)
    ordered_slots: list[tuple[str, int]] = []
    for slot, _ in [*from_indexed, *to_indexed]:
        if slot not in ordered_slots:
            ordered_slots.append(slot)
    section_changes: list[dict[str, Any]] = []
    for k, occ in ordered_slots:
        a = from_map.get((k, occ))
        b = to_map.get((k, occ))
        a_chars = int((a or {}).get("char_count") or 0)
        b_chars = int((b or {}).get("char_count") or 0)
        a_hash = (a or {}).get("blob_hash")
        b_hash = (b or {}).get("blob_hash")
        label = str((b or a or {}).get("label") or k)
        if a is None:
            status = "added"
        elif b is None:
            status = "removed"
        elif a_hash != b_hash:
            status = "modified"
        else:
            status = "unchanged"
        section_changes.append({
            "key": k,
            "label": label,
            "status": status,
            "from_chars": a_chars,
            "to_chars": b_chars,
            "delta_chars": b_chars - a_chars,
        })
    return {
        "from_revision": from_rev,
        "to_revision": to_rev,
        "unified_diff": "\n".join(diff_lines),
        "section_changes": section_changes,
        "diff_unavailable": diff_unavailable,
        "blob_missing": diff_unavailable,
        "unavailable_reason": "blob_missing" if diff_unavailable else None,
        "missing_blob_hashes": missing_list,
    }


def _read_legacy_worker_prompt_sync(
    runtime_root: Path,
    raw_tid: Any,
    did: str,
    seat_key: str,
) -> str | None:
    """Sync helper for legacy Live Worker ``prompt.md`` fallback (call via ``asyncio.to_thread``)."""
    from .live_workers import _read_prompt_file_bounded, _safe_slug, validate_seat_key

    live_root = (runtime_root / ".local" / "live-workers").resolve()
    if not live_root.is_dir():
        return None
    try:
        if raw_tid:
            target = (live_root / str(raw_tid) / _safe_slug(validate_seat_key(seat_key)) / "prompt.md").resolve()
        else:
            target = (live_root / "direct" / did / "prompt.md").resolve()
        if target.is_relative_to(live_root):
            return _read_prompt_file_bounded(target)
    except Exception:
        return None
    return None


async def _legacy_fallback(
    *,
    session_key: str | None,
    task_id: str | None,
    worker_id: str | None,
    bot_id: str | None,
    runtime_root: Path | None,
    pool: asyncpg.Pool | None,
) -> dict[str, Any] | None:
    """Graceful read-only fallback for pre-Migration-2980 Live Workers and Bots."""
    # 1. Live Worker fallback: read persisted startup prompt.md safely
    resolved_worker_id = worker_id
    if not resolved_worker_id and session_key and session_key.startswith("worker:"):
        resolved_worker_id = session_key.removeprefix("worker:")
    if resolved_worker_id or task_id:
        try:
            from looper.db import live_workers as db_live_workers

            dispatch_row = None
            if resolved_worker_id:
                dispatch_row = await db_live_workers.get_dispatch(resolved_worker_id, pool=pool)
            elif task_id:
                rows = await db_live_workers.list_dispatches(task_id=task_id, limit=20, pool=pool)
                if rows:
                    dispatch_row = rows[0]
            if dispatch_row is not None and runtime_root is not None:
                raw_tid = dispatch_row.get("task_id")
                did = str(dispatch_row.get("id") or "")
                seat_key = str(dispatch_row.get("seat_key") or "")
                prompt_text = await asyncio.to_thread(
                    _read_legacy_worker_prompt_sync, runtime_root, raw_tid, did, seat_key
                )
                if prompt_text:
                    sanitized, _ = redact_secret_text(prompt_text)
                    chars = len(sanitized)
                    tokens = db_session_prompts.estimate_tokens(sanitized)
                    rt = str(dispatch_row.get("runtime_type") or "") or None
                    d_mode, d_note = resolve_prompt_delivery_mode(rt)
                    return {
                        "source": "legacy_fallback",
                        "session": {
                            "snapshot_id": None,
                            "session_key": f"worker:{did}",
                            "session_kind": "worker",
                            "task_id": raw_tid,
                            "bot_id": dispatch_row.get("role_key"),
                            "agent_id": f"live-worker-{seat_key}" if seat_key else did,
                            "runtime_type": rt,
                            "model": dispatch_row.get("model"),
                            "delivery_mode": d_mode,
                            "delivery_note": d_note,
                            "revision": 1,
                            "created_at": str(dispatch_row.get("created_at") or "") or None,
                        },
                        "system_prompt": {
                            "text": sanitized,
                            "blob_hash": None,
                            "char_count": chars,
                            "est_tokens": tokens,
                            "sections": [
                                {
                                    "key": "legacy_prompt_md",
                                    "label": "Startup prompt.md (Legacy)",
                                    "text": sanitized,
                                    "blob_hash": None,
                                    "char_count": chars,
                                    "est_tokens": tokens,
                                    "pct": 100.0,
                                }
                            ],
                        },
                        "first_user_prompt": {
                            "text": "",
                            "blob_hash": None,
                            "char_count": 0,
                            "est_tokens": 0,
                            "captured": False,
                        },
                        "available_sessions": [],
                        "revisions": [],
                        "diff": None,
                        "llmrec": await db_session_prompts.llmrec_summary(
                            task_id=str(raw_tid) if raw_tid else None,
                            pool=pool,
                        ),
                    }
        except Exception:
            logger.debug("legacy worker fallback failed", exc_info=True)

    # 2. Bot fallback: read base system_prompt from manager_definitions / role_configs
    resolved_bot_id = bot_id
    if not resolved_bot_id and session_key and ":" in session_key:
        candidate = session_key.split(":", 1)[0]
        if candidate not in ("worker", "task", "workspace", "operator"):
            resolved_bot_id = candidate
    if resolved_bot_id:
        try:
            prompt_text = await _read_bot_base_prompt(resolved_bot_id, pool=pool)
            if prompt_text:
                sanitized, _ = redact_secret_text(prompt_text)
                chars = len(sanitized)
                tokens = db_session_prompts.estimate_tokens(sanitized)
                return {
                    "source": "legacy_fallback",
                    "session": {
                        "snapshot_id": None,
                        "session_key": session_key or canonical_bot_session_key(resolved_bot_id, "main"),
                        "session_kind": "bot",
                        "task_id": task_id,
                        "bot_id": resolved_bot_id,
                        "agent_id": resolved_bot_id,
                        "runtime_type": None,
                        "model": None,
                        "delivery_mode": "unknown",
                        "delivery_note": DELIVERY_MODE_NOTES["unknown"],
                        "revision": 1,
                        "created_at": None,
                    },
                    "system_prompt": {
                        "text": sanitized,
                        "blob_hash": None,
                        "char_count": chars,
                        "est_tokens": tokens,
                        "sections": [
                            {
                                "key": "base_persona",
                                "label": "Base System Prompt (Legacy Fallback)",
                                "text": sanitized,
                                "blob_hash": None,
                                "char_count": chars,
                                "est_tokens": tokens,
                                "pct": 100.0,
                            }
                        ],
                    },
                    "first_user_prompt": {
                        "text": "",
                        "blob_hash": None,
                        "char_count": 0,
                        "est_tokens": 0,
                        "captured": False,
                    },
                    "available_sessions": [],
                    "revisions": [],
                    "diff": None,
                    "llmrec": await db_session_prompts.llmrec_summary(
                        agent_id=resolved_bot_id,
                        pool=pool,
                    ),
                }
        except Exception:
            logger.debug("legacy bot fallback failed", exc_info=True)
    return None


async def _read_bot_base_prompt(bot_id: str, *, pool: asyncpg.Pool | None = None) -> str | None:
    pool = pool or db_session_prompts.get_pool()
    async with pool.acquire() as conn:
        if bot_id == "manager":
            row = await conn.fetchrow(
                "SELECT system_prompt, default_prompt FROM role_configs WHERE id = 'manager' LIMIT 1"
            )
            if row:
                return str(row["system_prompt"] or row["default_prompt"] or "") or None
        row = await conn.fetchrow(
            "SELECT system_prompt FROM manager_definitions WHERE id = $1 LIMIT 1",
            bot_id,
        )
        if row and row["system_prompt"]:
            return str(row["system_prompt"])
        row = await conn.fetchrow(
            "SELECT system_prompt, default_prompt FROM role_configs WHERE id = $1 LIMIT 1",
            bot_id,
        )
        if row:
            return str(row["system_prompt"] or row["default_prompt"] or "") or None
    return None


async def inspect_session_prompt(
    *,
    session_key: str | None = None,
    task_id: str | None = None,
    worker_id: str | None = None,
    bot_id: str | None = None,
    revision: int | None = None,
    compare_revision: int | None = None,
    runtime_root: Path | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Inspect effective system prompt, Turn-1 user prompt, revisions, diff and llmrec link."""
    available_rows: list[dict[str, Any]] = []
    if task_id:
        available_rows = await db_session_prompts.list_sessions_for_scope(task_id=task_id, pool=pool)
    elif bot_id:
        available_rows = await db_session_prompts.list_sessions_for_scope(bot_id=bot_id, pool=pool)

    # Resolve candidate session_key(s)
    candidate_keys: list[str] = []
    if worker_id:
        candidate_keys.append(f"worker:{worker_id}")
    if session_key:
        clean_sk = session_key.strip()
        if bot_id and not clean_sk.startswith(f"{bot_id}:"):
            candidate_keys.append(canonical_bot_session_key(bot_id, clean_sk))
        candidate_keys.append(clean_sk)
    if not candidate_keys and available_rows:
        candidate_keys.append(available_rows[0]["session_key"])

    target_snapshot: dict[str, Any] | None = None
    resolved_key: str | None = None
    for cand in candidate_keys:
        snap = await db_session_prompts.get_snapshot(cand, revision=revision, pool=pool)
        if snap is not None:
            target_snapshot = snap
            resolved_key = cand
            break

    if target_snapshot is None:
        fallback = await _legacy_fallback(
            session_key=session_key,
            task_id=task_id,
            worker_id=worker_id,
            bot_id=bot_id,
            runtime_root=runtime_root,
            pool=pool,
        )
        if fallback is not None:
            return fallback
        return {
            "source": "empty",
            "session": None,
            "system_prompt": {
                "text": "",
                "blob_hash": None,
                "char_count": 0,
                "est_tokens": 0,
                "sections": [],
            },
            "first_user_prompt": {
                "text": "",
                "blob_hash": None,
                "char_count": 0,
                "est_tokens": 0,
                "captured": False,
            },
            "available_sessions": [
                {
                    "session_key": r["session_key"],
                    "session_kind": r["session_kind"],
                    "label": _session_label(r),
                    "bot_id": r["bot_id"],
                    "agent_id": r["agent_id"],
                    "worker_id": r["session_key"].removeprefix("worker:") if r["session_kind"] == "worker" else None,
                    "runtime_type": r["runtime_type"],
                    "model": r["model"],
                    "delivery_mode": r["delivery_mode"],
                    "latest_revision": r["revision"],
                    "updated_at": r["created_at"],
                }
                for r in available_rows
            ],
            "revisions": [],
            "diff": None,
            "llmrec": await db_session_prompts.llmrec_summary(
                task_id=task_id,
                agent_id=bot_id,
                pool=pool,
            ),
        }

    assert resolved_key is not None
    # Load all revisions for this session_key
    revisions_rows = await db_session_prompts.list_revisions(resolved_key, pool=pool)
    if not available_rows and target_snapshot.get("task_id"):
        available_rows = await db_session_prompts.list_sessions_for_scope(
            task_id=str(target_snapshot["task_id"]), pool=pool
        )
    elif not available_rows and target_snapshot.get("bot_id"):
        available_rows = await db_session_prompts.list_sessions_for_scope(
            bot_id=str(target_snapshot["bot_id"]), pool=pool
        )

    compare_snap: dict[str, Any] | None = None
    if compare_revision is not None:
        compare_snap = next((r for r in revisions_rows if r["revision"] == int(compare_revision)), None)

    # Batch-fetch all needed blobs in a single query
    blob_hashes: list[str] = []
    for snap in (target_snapshot, compare_snap):
        if snap is None:
            continue
        if snap.get("system_prompt_blob_hash"):
            blob_hashes.append(str(snap["system_prompt_blob_hash"]))
        if snap.get("first_user_prompt_blob_hash"):
            blob_hashes.append(str(snap["first_user_prompt_blob_hash"]))
        for sec in snap.get("system_prompt_sections") or ():
            if sec.get("blob_hash"):
                blob_hashes.append(str(sec["blob_hash"]))

    blob_map = await db_session_prompts.fetch_blob_texts(blob_hashes, pool=pool)
    missing_hashes: list[str] = []

    sys_hash = target_snapshot.get("system_prompt_blob_hash")
    sys_text, sys_availability, sys_missing = _blob_availability(sys_hash, blob_map)
    if sys_missing and sys_hash:
        missing_hashes.append(str(sys_hash))
    sys_chars = int(target_snapshot.get("system_prompt_char_count") or len(sys_text))
    sys_tokens = int(target_snapshot.get("system_prompt_est_tokens") or db_session_prompts.estimate_tokens(sys_text))

    raw_sections = target_snapshot.get("system_prompt_sections") or []
    section_total_chars = sum(int(s.get("char_count") or 0) for s in raw_sections) or sys_chars or 1
    hydrated_sections: list[dict[str, Any]] = []
    for sec in raw_sections:
        sec_hash = sec.get("blob_hash")
        sec_text, sec_availability, sec_missing = _blob_availability(sec_hash, blob_map)
        if sec_missing and sec_hash:
            missing_hashes.append(str(sec_hash))
        sec_chars = int(sec.get("char_count") or len(sec_text))
        sec_tokens = int(sec.get("est_tokens") or db_session_prompts.estimate_tokens(sec_text))
        hydrated_sections.append({
            "key": str(sec.get("key") or "section"),
            "label": str(sec.get("label") or sec.get("key") or "Section"),
            "text": sec_text,
            "blob_hash": sec_hash,
            "availability": sec_availability,
            "blob_missing": sec_missing,
            "char_count": sec_chars,
            "est_tokens": sec_tokens,
            "pct": round((sec_chars / section_total_chars) * 100.0, 1) if section_total_chars > 0 else 0.0,
        })
    if not hydrated_sections and (sys_text or sys_missing):
        hydrated_sections.append({
            "key": "effective_system_prompt",
            "label": "Effective System Prompt",
            "text": sys_text,
            "blob_hash": sys_hash,
            "availability": sys_availability,
            "blob_missing": sys_missing,
            "char_count": sys_chars,
            "est_tokens": sys_tokens,
            "pct": 100.0,
        })

    fup_hash = target_snapshot.get("first_user_prompt_blob_hash")
    fup_text, fup_availability, fup_missing = _blob_availability(fup_hash, blob_map)
    if fup_missing and fup_hash:
        missing_hashes.append(str(fup_hash))
    fup_chars = int(target_snapshot.get("first_user_prompt_char_count") or len(fup_text))
    fup_tokens = int(target_snapshot.get("first_user_prompt_est_tokens") or db_session_prompts.estimate_tokens(fup_text))

    diff_payload: dict[str, Any] | None = None
    if compare_snap is not None:
        comp_hash = compare_snap.get("system_prompt_blob_hash")
        comp_text, _comp_availability, comp_missing = _blob_availability(comp_hash, blob_map)
        diff_missing: list[str] = []
        if comp_missing and comp_hash:
            diff_missing.append(str(comp_hash))
        if sys_missing and sys_hash:
            diff_missing.append(str(sys_hash))
        diff_payload = _build_diff(
            from_rev=int(compare_snap["revision"]),
            to_rev=int(target_snapshot["revision"]),
            from_text=comp_text,
            to_text=sys_text,
            from_sections=compare_snap.get("system_prompt_sections") or (),
            to_sections=raw_sections,
            missing_blob_hashes=diff_missing,
        )

    d_mode = str(target_snapshot.get("delivery_mode") or "unknown")
    d_note = DELIVERY_MODE_NOTES.get(d_mode, DELIVERY_MODE_NOTES["unknown"])

    snap_kind = str(target_snapshot.get("session_kind") or "")
    snap_key = str(target_snapshot.get("session_key") or "")
    llmrec_agent_id = target_snapshot.get("agent_id") or target_snapshot.get("bot_id")
    if snap_kind == "worker" and snap_key.startswith("worker:"):
        dispatch_id = snap_key.removeprefix("worker:").strip()
        if dispatch_id:
            llmrec_agent_id = f"live-{dispatch_id}"

    llmrec_info = await db_session_prompts.llmrec_summary(
        task_id=target_snapshot.get("task_id") or task_id,
        agent_id=llmrec_agent_id,
        pool=pool,
    )

    return {
        "source": "snapshot",
        "session": {
            "snapshot_id": target_snapshot["snapshot_id"],
            "session_key": target_snapshot["session_key"],
            "session_kind": target_snapshot["session_kind"],
            "task_id": target_snapshot["task_id"],
            "bot_id": target_snapshot["bot_id"],
            "agent_id": target_snapshot["agent_id"],
            "runtime_type": target_snapshot["runtime_type"],
            "model": target_snapshot["model"],
            "delivery_mode": d_mode,
            "delivery_note": d_note,
            "revision": int(target_snapshot["revision"]),
            "created_at": target_snapshot["created_at"],
        },
        "system_prompt": {
            "text": sys_text,
            "blob_hash": sys_hash,
            "availability": sys_availability,
            "blob_missing": sys_missing,
            "missing_blob_hashes": sorted(set(missing_hashes)),
            "char_count": sys_chars,
            "est_tokens": sys_tokens,
            "sections": hydrated_sections,
        },
        "first_user_prompt": {
            "text": fup_text,
            "blob_hash": fup_hash,
            "availability": fup_availability,
            "blob_missing": fup_missing,
            "char_count": fup_chars,
            "est_tokens": fup_tokens,
            "captured": bool(fup_hash) and not fup_missing,
        },
        "available_sessions": [
            {
                "session_key": r["session_key"],
                "session_kind": r["session_kind"],
                "label": _session_label(r),
                "bot_id": r["bot_id"],
                "agent_id": r["agent_id"],
                "worker_id": r["session_key"].removeprefix("worker:") if r["session_kind"] == "worker" else None,
                "runtime_type": r["runtime_type"],
                "model": r["model"],
                "delivery_mode": r["delivery_mode"],
                "latest_revision": int(r["revision"]),
                "updated_at": r["created_at"],
            }
            for r in available_rows
        ],
        "revisions": [
            {
                "revision": int(r["revision"]),
                "snapshot_id": r["snapshot_id"],
                "system_prompt_char_count": int(r["system_prompt_char_count"]),
                "system_prompt_est_tokens": int(r["system_prompt_est_tokens"]),
                "delivery_mode": str(r["delivery_mode"]),
                "created_at": r["created_at"],
            }
            for r in revisions_rows
        ],
        "diff": diff_payload,
        "llmrec": llmrec_info,
    }
