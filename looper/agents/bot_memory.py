"""Per-Bot 4-tier operational memory service: PG authority, local Markdown mirror,
idempotent legacy memory convergence, and bounded prompt rendering.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..db import bot_memories as db_bot_memories
from ..db import intelligence_loop as db_intelligence_loop
from . import bot_memory_guardrails as guardrails

logger = logging.getLogger(__name__)

PROMPT_MAX_CHARS = 4_000
MEMORY_SLICE_MAX_CHARS = 3_200
TOPIC_INDEX_MAX_CHARS = 800
PROMPT_QUERY_TIMEOUT_SEC = 0.5
_ENV_MIRROR_DIR = "LOOPER_BOT_MEMORY_DIR"
_PROJECT_TAG_RE = re.compile(r"\[project:([^\]]+)\]", re.IGNORECASE)


async def _emit_telemetry_fail_open(
    bot_id: str,
    event_kind: str,
    *,
    doc_key: str = "",
    tier: str = "",
    session_key: str | None = None,
    guardrail_code: str | None = None,
    outcome: str = "ok",
    injected_chars: int = 0,
    batch_id: str | None = None,
    meta: Mapping[str, Any] | None = None,
    created_at: datetime | None = None,
    pool: Any = None,
) -> None:
    """Best-effort bounded telemetry write that never blocks or fails the primary memory path."""
    try:
        async with asyncio.timeout(PROMPT_QUERY_TIMEOUT_SEC):
            await db_intelligence_loop.record_bot_memory_telemetry(
                bot_id,
                event_kind,
                doc_key=doc_key,
                tier=tier,
                session_key=session_key,
                guardrail_code=guardrail_code,
                outcome=outcome,
                injected_chars=injected_chars,
                batch_id=batch_id,
                meta=meta,
                created_at=created_at,
                pool=pool,
            )
    except Exception:
        logger.debug("bot_memory: fail-open telemetry skipped (%s/%s)", bot_id, event_kind, exc_info=True)


def resolve_bot_memory_root(runtime_root: Path | None = None) -> Path:
    """Resolve the base directory for Bot local Markdown mirrors.

    - Production host (``runtime_root`` is ``None`` or ``~/.looper``): ``~/looper-managers``.
    - Isolated test/throwaway ``runtime_root``: ``<runtime_root>/looper-managers`` so tests
      never touch the operator's live ``~/looper-managers`` directory.
    - Explicit override: ``LOOPER_BOT_MEMORY_DIR``.
    """
    env_override = (os.environ.get(_ENV_MIRROR_DIR) or "").strip()
    if env_override:
        return Path(env_override).expanduser().resolve()
    if runtime_root is not None:
        try:
            default_root = (Path.home() / ".looper").resolve()
            if runtime_root.resolve() != default_root:
                return (runtime_root / "looper-managers").resolve()
        except OSError:
            return runtime_root / "looper-managers"
    return Path.home() / "looper-managers"


def bot_mirror_dir(bot_id: str, *, runtime_root: Path | None = None) -> Path:
    clean_bot = guardrails.validate_bot_id(bot_id)
    return resolve_bot_memory_root(runtime_root) / clean_bot


def _mirror_file_path(bot_id: str, doc_key: str, *, runtime_root: Path | None = None) -> Path:
    clean_key = guardrails.validate_doc_key(doc_key)
    base = bot_mirror_dir(bot_id, runtime_root=runtime_root)
    return base / clean_key


def _write_mirror_file_sync(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_mirror_file_sync(path: Path) -> tuple[str, float] | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        raw = path.read_bytes()
        if len(raw) > guardrails.MAX_DOC_CHARS * 4:
            return None
        return raw.decode("utf-8"), path.stat().st_mtime
    except (OSError, UnicodeDecodeError):
        return None


def _list_mirror_keys_sync(base: Path) -> list[str]:
    if not base.is_dir():
        return []
    keys: list[str] = []
    for top in (guardrails.SOUL_DOC, guardrails.MEMORY_DOC):
        p = base / top
        if p.is_file() and not p.is_symlink():
            keys.append(top)
    mem_dir = base / "memory"
    if mem_dir.is_dir() and not mem_dir.is_symlink():
        for entry in sorted(mem_dir.iterdir()):
            if entry.is_file() and not entry.is_symlink() and entry.suffix == ".md":
                rel = f"memory/{entry.name}"
                try:
                    keys.append(guardrails.validate_doc_key(rel))
                except guardrails.BotMemoryValidationError:
                    continue
    return keys


async def write_mirror_file(
    bot_id: str,
    doc_key: str,
    content: str,
    *,
    runtime_root: Path | None = None,
) -> Path:
    path = _mirror_file_path(bot_id, doc_key, runtime_root=runtime_root)
    await asyncio.to_thread(_write_mirror_file_sync, path, content)
    return path


async def reconcile_bot_mirror(
    bot_id: str,
    *,
    runtime_root: Path | None = None,
    pool: Any = None,
) -> list[dict[str, Any]]:
    """Bidirectionally reconcile PG ``bot_memories`` with ``<mirror_root>/<bot_id>/*.md``.

    External operator edits on disk (newer mtime + different sha256) are ingested into PG as a new
    ``actor='mirror_sync'`` revision (clearing tombstones for lines the operator added). Missing
    local mirror files are materialized from PG.
    """
    clean_bot = guardrails.validate_bot_id(bot_id)
    base = bot_mirror_dir(clean_bot, runtime_root=runtime_root)
    db_docs = {doc["doc_key"]: doc for doc in await db_bot_memories.list_memories(clean_bot, pool=pool)}
    disk_keys = await asyncio.to_thread(_list_mirror_keys_sync, base)
    all_keys = sorted(set(db_docs) | set(disk_keys))
    now = datetime.now(timezone.utc)

    for key in all_keys:
        if key == guardrails.SOUL_DOC and key not in db_docs:
            # SOUL.md is a synthesized identity mirror; only reconcile when explicitly tracked.
            continue
        doc = db_docs.get(key)
        disk = await asyncio.to_thread(_read_mirror_file_sync, base / key)
        if disk is None and doc is not None:
            await write_mirror_file(clean_bot, key, doc["content"], runtime_root=runtime_root)
            continue
        if disk is not None:
            disk_text, disk_mtime = disk
            disk_sha = db_bot_memories.sha256_text(disk_text)
            if doc is None:
                try:
                    guardrails.check_no_secrets(disk_text)
                except guardrails.BotMemoryGuardrailError:
                    logger.warning("bot_memory: skipped external mirror %s/%s containing secret", clean_bot, key)
                    continue
                created = await db_bot_memories.put_memory_cas(
                    clean_bot,
                    key,
                    disk_text[: guardrails.MAX_DOC_CHARS],
                    actor="mirror_sync",
                    reason="imported external local markdown mirror",
                    now=now,
                    pool=pool,
                )
                db_docs[key] = created
            elif disk_sha != doc["sha256"]:
                pg_mtime = 0.0
                if doc.get("updated_at"):
                    try:
                        pg_mtime = datetime.fromisoformat(doc["updated_at"].replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        pg_mtime = 0.0
                if disk_mtime > pg_mtime + 0.5:
                    try:
                        guardrails.check_no_secrets(disk_text)
                    except guardrails.BotMemoryGuardrailError:
                        logger.warning("bot_memory: refused secret in external edit %s/%s", clean_bot, key)
                        continue
                    removed = guardrails.collect_removed_tombstones(
                        doc["content"], disk_text, now=now, reason="operator_mirror_edit"
                    )
                    tombstones = guardrails.merge_tombstones(doc.get("tombstones") or (), removed)
                    tombstones = guardrails.purge_matching_tombstones(tombstones, disk_text)
                    updated = await db_bot_memories.put_memory_cas(
                        clean_bot,
                        key,
                        disk_text[: guardrails.MAX_DOC_CHARS],
                        actor="mirror_sync",
                        reason="reconciled external local markdown edit",
                        expected_version=doc["version"],
                        tombstones=tombstones,
                        now=now,
                        pool=pool,
                    )
                    db_docs[key] = updated
                else:
                    await write_mirror_file(clean_bot, key, doc["content"], runtime_root=runtime_root)

    return [db_docs[k] for k in sorted(db_docs)]


async def write_bot_memory(
    bot_id: str,
    doc_key: str,
    content: str,
    *,
    actor: str = "operator",
    source_session: str | None = None,
    reason: str = "",
    expected_version: int | None = None,
    expected_sha256: str | None = None,
    retire_line_hashes: Sequence[str] = (),
    work_dir: Path | None = None,
    user_turn_text: str = "",
    runtime_root: Path | None = None,
    now: datetime | None = None,
    pool: Any = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run all deterministic host guardrails, commit via PG CAS, and mirror to disk."""
    clean_bot = guardrails.validate_bot_id(bot_id)
    clean_key = guardrails.validate_doc_key(doc_key)
    ts = now or datetime.now(timezone.utc)

    max_len = guardrails.MAX_MEMORY_MD_CHARS if clean_key == guardrails.MEMORY_DOC else guardrails.MAX_DOC_CHARS
    if len(content or "") > max_len:
        raise guardrails.BotMemoryValidationError(
            f"{clean_key} exceeds maximum length ({len(content)} > {max_len} chars)"
        )

    # Guardrail 1a: secret rejection before any mutation.
    try:
        guardrails.check_no_secrets(content)
    except guardrails.BotMemoryGuardrailError:
        await _emit_telemetry_fail_open(
            clean_bot,
            "guardrail_event",
            doc_key=clean_key,
            tier=guardrails.doc_tier(clean_key),
            session_key=source_session,
            guardrail_code="secret_detected",
            outcome="blocked",
            created_at=ts,
            pool=pool,
        )
        raise

    existing = await db_bot_memories.get_memory(clean_bot, clean_key, pool=pool)

    # Guardrail 5: fail-closed concurrent write & 2s sibling burst barrier.
    try:
        guardrails.check_concurrent_write_guard(
            existing,
            actor=actor,
            source_session=source_session,
            expected_version=expected_version,
            expected_sha256=expected_sha256,
            now=ts,
        )
    except db_bot_memories.BotMemoryConflict as exc:
        code = "burst_barrier_blocked" if exc.code == "sibling_burst_barrier" else "concurrent_conflict"
        await _emit_telemetry_fail_open(
            clean_bot,
            "guardrail_event",
            doc_key=clean_key,
            tier=guardrails.doc_tier(clean_key),
            session_key=source_session,
            guardrail_code=code,
            outcome="blocked",
            meta={"conflict_code": exc.code},
            created_at=ts,
            pool=pool,
        )
        raise

    old_content = str(existing["content"]) if existing is not None else ""
    existing_tombstones = list(existing.get("tombstones") or ()) if existing is not None else []
    events: list[dict[str, Any]] = []
    processed = content

    # Guardrail 3: zero-LLM disk path existence verification when work_dir is bound.
    if work_dir is not None and clean_key != guardrails.ARCHIVE_DOC:
        processed, path_events = guardrails.verify_architecture_paths(processed, work_dir=work_dir)
        events.extend(path_events)

    # Guardrail 1b: provenance attribution on new agent bullets.
    if clean_key in (guardrails.MEMORY_DOC,) or clean_key.startswith("memory/"):
        if clean_key != guardrails.ARCHIVE_DOC:
            processed, prov_events = guardrails.stamp_provenance(
                old_content,
                processed,
                actor=actor,
                source_session=source_session,
                now=ts,
            )
            events.extend(prov_events)

    # Guardrail 2: anti-accidental-deletion auto-restore & [protected]/protected_tokens gate.
    if clean_key != guardrails.ARCHIVE_DOC:
        processed, del_events = guardrails.guard_accidental_deletions(
            old_content,
            processed,
            actor=actor,
            retire_line_hashes=retire_line_hashes,
        )
        events.extend(del_events)

    # Guardrail 4: dual-layer anti-resurrection against tombstones.
    intercepted_resurrections: list[str] = []
    if clean_key == guardrails.MEMORY_DOC:
        processed, intercepted_resurrections, res_events = guardrails.filter_resurrected_lines(
            old_content,
            processed,
            tombstones=existing_tombstones,
            actor=actor,
            user_turn_text=user_turn_text,
            now=ts,
        )
        events.extend(res_events)

    # Update tombstones for operator/mirror edits.
    next_tombstones = existing_tombstones
    if clean_key == guardrails.MEMORY_DOC and actor in {"operator", "mirror_sync"}:
        removed = guardrails.collect_removed_tombstones(
            old_content, processed, now=ts, reason=f"{actor}_edit"
        )
        next_tombstones = guardrails.merge_tombstones(existing_tombstones, removed)
        next_tombstones = guardrails.purge_matching_tombstones(next_tombstones, processed)

    if intercepted_resurrections:
        # Preserve intercepted resurrected details into memory/archive.md so no detail is lost.
        archive_doc = await db_bot_memories.get_memory(clean_bot, guardrails.ARCHIVE_DOC, pool=pool)
        archive_prev = str(archive_doc["content"]) if archive_doc is not None else "# Memory Archive\n"
        archive_header = f"\n## Intercepted Resurrections ({ts.strftime('%Y-%m-%d')})\n"
        archive_addition = archive_header + "\n".join(intercepted_resurrections) + "\n"
        archive_next = (archive_prev.rstrip("\n") + "\n" + archive_addition)[-guardrails.MAX_DOC_CHARS :]
        written_archive = await db_bot_memories.put_memory_cas(
            clean_bot,
            guardrails.ARCHIVE_DOC,
            archive_next,
            actor="system",
            source_session=source_session,
            reason="diverted resurrected memory lines to archive",
            now=ts,
            pool=pool,
        )
        try:
            await write_mirror_file(clean_bot, guardrails.ARCHIVE_DOC, written_archive["content"], runtime_root=runtime_root)
        except OSError:
            logger.debug("bot_memory: failed to mirror %s/%s", clean_bot, guardrails.ARCHIVE_DOC, exc_info=True)

    saved = await db_bot_memories.put_memory_cas(
        clean_bot,
        clean_key,
        processed,
        actor=actor,
        source_session=source_session,
        reason=reason,
        expected_version=expected_version,
        expected_sha256=expected_sha256,
        tombstones=next_tombstones,
        guardrail_events=events,
        now=ts,
        pool=pool,
    )
    try:
        await write_mirror_file(clean_bot, clean_key, saved["content"], runtime_root=runtime_root)
    except OSError:
        logger.debug("bot_memory: failed to mirror %s/%s", clean_bot, clean_key, exc_info=True)

    # Fail-open telemetry: record deterministic guardrail events and operator overrides within 24h.
    doc_tier_val = guardrails.doc_tier(clean_key)
    for ev in events:
        raw_code = str(ev.get("guardrail") or "")
        if not raw_code:
            continue
        outcome_val = "restored" if "restored" in raw_code else ("blocked" if "blocked" in raw_code else "ok")
        await _emit_telemetry_fail_open(
            clean_bot,
            "guardrail_event",
            doc_key=clean_key,
            tier=doc_tier_val,
            session_key=source_session,
            guardrail_code=raw_code,
            outcome=outcome_val,
            meta=ev,
            created_at=ts,
            pool=pool,
        )
    if actor == "operator" and not events:
        try:
            async with asyncio.timeout(PROMPT_QUERY_TIMEOUT_SEC):
                recent_gr = await db_intelligence_loop.recent_guardrail_event_for_doc(
                    clean_bot, clean_key, within_hours=24, now=ts, pool=pool
                )
            if recent_gr is not None:
                await _emit_telemetry_fail_open(
                    clean_bot,
                    "false_positive_override",
                    doc_key=clean_key,
                    tier=doc_tier_val,
                    guardrail_code=recent_gr.get("guardrail_code"),
                    outcome="ok",
                    meta={"overridden_event_id": recent_gr.get("event_id"), "reason": reason},
                    created_at=ts,
                    pool=pool,
                )
        except Exception:
            logger.debug("bot_memory: fail-open override check skipped for %s/%s", clean_bot, clean_key, exc_info=True)
    return saved, events


async def undo_bot_memory(
    bot_id: str,
    *,
    doc_key: str | None = None,
    target_version: int | None = None,
    batch_id: str | None = None,
    actor: str = "operator",
    reason: str = "undo",
    runtime_root: Path | None = None,
    pool: Any = None,
) -> tuple[list[dict[str, Any]], str | None]:
    clean_bot = guardrails.validate_bot_id(bot_id)
    clean_key = guardrails.validate_doc_key(doc_key) if doc_key else None
    restored, undone_batch = await db_bot_memories.undo_memory(
        clean_bot,
        doc_key=clean_key,
        target_version=target_version,
        batch_id=batch_id,
        actor=actor,
        reason=reason,
        pool=pool,
    )
    for doc in restored:
        try:
            await write_mirror_file(clean_bot, doc["doc_key"], doc["content"], runtime_root=runtime_root)
        except OSError:
            logger.debug("bot_memory: failed to mirror undone %s/%s", clean_bot, doc["doc_key"], exc_info=True)
    effective_batch = undone_batch or batch_id
    if effective_batch:
        await _emit_telemetry_fail_open(
            clean_bot,
            "tidy_undo",
            doc_key=clean_key or guardrails.MEMORY_DOC,
            tier=guardrails.doc_tier(clean_key or guardrails.MEMORY_DOC),
            outcome="undone",
            batch_id=effective_batch,
            meta={"restored_count": len(restored), "actor": actor, "reason": reason},
            pool=pool,
        )
    elif actor == "operator" and restored:
        target_key = clean_key or restored[0]["doc_key"]
        try:
            async with asyncio.timeout(PROMPT_QUERY_TIMEOUT_SEC):
                recent_gr = await db_intelligence_loop.recent_guardrail_event_for_doc(
                    clean_bot, target_key, within_hours=24, pool=pool
                )
            if recent_gr is not None:
                await _emit_telemetry_fail_open(
                    clean_bot,
                    "false_positive_override",
                    doc_key=target_key,
                    tier=guardrails.doc_tier(target_key),
                    guardrail_code=recent_gr.get("guardrail_code"),
                    outcome="undone",
                    meta={"overridden_event_id": recent_gr.get("event_id"), "reason": reason},
                    pool=pool,
                )
        except Exception:
            logger.debug("bot_memory: fail-open undo override check skipped", exc_info=True)
    return restored, undone_batch


# ---------------------------------------------------------------------------
# Idempotent Legacy Convergence (specialist_memories + memory_lessons + scratchpad)
# ---------------------------------------------------------------------------


def _slugify(raw: str, *, fallback: str = "general") -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-_")[:48]
    return slug or fallback


def _append_dedup_lines(existing: str, header: str, new_lines: Sequence[str]) -> tuple[str, int]:
    """Append bullet lines not already present by normalized hash; return (updated_text, added_count)."""
    present = {guardrails.line_hash_16(line) for line in (existing or "").splitlines() if line.strip()}
    to_add: list[str] = []
    for line in new_lines:
        clean = line.strip()
        if not clean:
            continue
        if not clean.startswith(("-", "*", "#")):
            clean = f"- {clean}"
        h = guardrails.line_hash_16(clean)
        if h not in present:
            present.add(h)
            to_add.append(clean)
    if not to_add:
        return existing, 0
    base = (existing or "").rstrip("\n")
    block = f"{header}\n" + "\n".join(to_add) + "\n"
    if not base:
        return block, len(to_add)
    return f"{base}\n\n{block}", len(to_add)


async def converge_legacy_memories(
    bot_id: str | None = None,
    *,
    runtime_root: Path | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Non-destructively and idempotently converge legacy memory tables into Bot 4-tier memory."""
    from ..db.connection import get_pool

    db = pool or get_pool()
    target_bot = guardrails.validate_bot_id(bot_id) if bot_id else None
    bots_updated: set[str] = set()
    migrated_scratchpads = 0
    migrated_specialists = 0
    migrated_lessons = 0

    # Map project_id -> owning Bot id (falling back to 'manager').
    project_owner: dict[str, str] = {}
    try:
        mgr_rows = await db.fetch(
            "SELECT id, scope_project_ids FROM managers WHERE deleted_at IS NULL AND enabled = TRUE"
        )
        for row in mgr_rows:
            mid = str(row["id"])
            for pid in row["scope_project_ids"] or ():
                if str(pid) not in project_owner and mid != "manager":
                    project_owner[str(pid)] = mid
    except Exception:
        logger.debug("bot_memory: managers table unavailable during convergence", exc_info=True)

    # 1. Active manager_scratchpad_entries -> <manager_id>/MEMORY.md
    try:
        if target_bot:
            sp_rows = await db.fetch(
                "SELECT manager_id, content, created_at FROM manager_scratchpad_entries "
                "WHERE archived_at IS NULL AND manager_id = $1 ORDER BY created_at ASC",
                target_bot,
            )
        else:
            sp_rows = await db.fetch(
                "SELECT manager_id, content, created_at FROM manager_scratchpad_entries "
                "WHERE archived_at IS NULL ORDER BY manager_id, created_at ASC"
            )
        by_mgr: dict[str, list[str]] = {}
        for r in sp_rows:
            mid = str(r["manager_id"] or "manager")
            text = " ".join(str(r["content"] or "").split())
            if text:
                created = r.get("created_at")
                day = created.strftime("%Y-%m-%d") if isinstance(created, datetime) else ""
                suffix = f" · from:scratchpad@{day}" if day else " · from:scratchpad"
                by_mgr.setdefault(mid, []).append(f"- {text}{suffix}")
        for mid, lines in by_mgr.items():
            cur = await db_bot_memories.get_memory(mid, guardrails.MEMORY_DOC, pool=db)
            cur_text = str(cur["content"]) if cur else f"# {mid} Operational Memory\n"
            merged, added = _append_dedup_lines(cur_text, "## Converged Scratchpad", lines)
            if added:
                try:
                    guardrails.check_no_secrets(merged)
                except guardrails.BotMemoryGuardrailError:
                    continue
                saved = await db_bot_memories.put_memory_cas(
                    mid,
                    guardrails.MEMORY_DOC,
                    merged[: guardrails.MAX_MEMORY_MD_CHARS],
                    actor="backfill",
                    reason=f"converged {added} active scratchpad entries",
                    pool=db,
                )
                await write_mirror_file(mid, guardrails.MEMORY_DOC, saved["content"], runtime_root=runtime_root)
                migrated_scratchpads += added
                bots_updated.add(mid)
    except Exception:
        logger.debug("bot_memory: scratchpad convergence skipped", exc_info=True)

    # 2. Active specialist_memories -> owning Bot memory/specialist-<slug>.md + MEMORY.md pointer
    try:
        spec_rows = await db.fetch(
            "SELECT ws.slug, ws.display_name, ws.project_id, sm.rendered_markdown, sm.version "
            "FROM specialist_memories sm JOIN worker_specialists ws ON ws.id = sm.specialist_id "
            "WHERE ws.archived_at IS NULL AND COALESCE(sm.rendered_markdown, '') <> ''"
        )
        for r in spec_rows:
            pid = str(r["project_id"]) if r.get("project_id") else None
            owner = project_owner.get(pid, "manager") if pid else "manager"
            if target_bot and owner != target_bot:
                continue
            slug = _slugify(str(r["slug"] or "specialist"), fallback="specialist")
            doc_key = guardrails.validate_doc_key(f"memory/specialist-{slug}.md")
            proj_tag = f" [project:{pid}]" if pid else ""
            body = f"# Specialist Memory: {r['display_name'] or slug}{proj_tag}\n\n{r['rendered_markdown']}\n"
            try:
                guardrails.check_no_secrets(body)
            except guardrails.BotMemoryGuardrailError:
                continue
            cur_topic = await db_bot_memories.get_memory(owner, doc_key, pool=db)
            if cur_topic is None or cur_topic["sha256"] != db_bot_memories.sha256_text(body[: guardrails.MAX_DOC_CHARS]):
                saved_topic = await db_bot_memories.put_memory_cas(
                    owner,
                    doc_key,
                    body[: guardrails.MAX_DOC_CHARS],
                    actor="backfill",
                    reason=f"converged specialist memory {slug} v{r['version']}",
                    pool=db,
                )
                await write_mirror_file(owner, doc_key, saved_topic["content"], runtime_root=runtime_root)
                migrated_specialists += 1
                bots_updated.add(owner)
                cur_mem = await db_bot_memories.get_memory(owner, guardrails.MEMORY_DOC, pool=db)
                cur_mem_text = str(cur_mem["content"]) if cur_mem else f"# {owner} Operational Memory\n"
                pointer = f"- Specialist `{slug}` module memory synced in `{doc_key}`{proj_tag} · from:backfill"
                merged_mem, added = _append_dedup_lines(cur_mem_text, "## Linked Topic Memories", [pointer])
                if added:
                    saved_mem = await db_bot_memories.put_memory_cas(
                        owner,
                        guardrails.MEMORY_DOC,
                        merged_mem[: guardrails.MAX_MEMORY_MD_CHARS],
                        actor="backfill",
                        reason=f"linked specialist memory {doc_key}",
                        pool=db,
                    )
                    await write_mirror_file(owner, guardrails.MEMORY_DOC, saved_mem["content"], runtime_root=runtime_root)
    except Exception:
        logger.debug("bot_memory: specialist_memories convergence skipped", exc_info=True)

    # 3. Active in_effect memory_lessons -> owning Bot memory/lessons-<project>.md
    try:
        lesson_rows = await db.fetch(
            "SELECT project_id, statement, why, created_at FROM memory_candidates "
            "WHERE destination = 'looper' AND state = 'in_effect' ORDER BY id ASC"
        )
        by_owner_proj: dict[tuple[str, str], list[str]] = {}
        for r in lesson_rows:
            pid = str(r["project_id"] or "global")
            owner = project_owner.get(pid, "manager")
            if target_bot and owner != target_bot:
                continue
            stmt = " ".join(str(r["statement"] or "").split())
            if not stmt:
                continue
            why = " ".join(str(r.get("why") or "").split())
            created = r.get("created_at")
            day = created.strftime("%Y-%m-%d") if isinstance(created, datetime) else ""
            detail = f"{stmt} ({why})" if why else stmt
            tag = f" [project:{pid}]" if pid != "global" else ""
            stamp = f" · from:lesson@{day}" if day else " · from:lesson"
            by_owner_proj.setdefault((owner, pid), []).append(f"- {detail}{tag}{stamp}")
        for (owner, pid), lines in by_owner_proj.items():
            doc_key = guardrails.validate_doc_key(f"memory/lessons-{_slugify(pid, fallback='global')}.md")
            cur_doc = await db_bot_memories.get_memory(owner, doc_key, pool=db)
            cur_text = str(cur_doc["content"]) if cur_doc else f"# Project Lessons: {pid}\n"
            merged, added = _append_dedup_lines(cur_text, "## Active Lessons", lines)
            if added:
                try:
                    guardrails.check_no_secrets(merged)
                except guardrails.BotMemoryGuardrailError:
                    continue
                saved = await db_bot_memories.put_memory_cas(
                    owner,
                    doc_key,
                    merged[: guardrails.MAX_DOC_CHARS],
                    actor="backfill",
                    reason=f"converged {added} active project lessons for {pid}",
                    pool=db,
                )
                await write_mirror_file(owner, doc_key, saved["content"], runtime_root=runtime_root)
                migrated_lessons += added
                bots_updated.add(owner)
    except Exception:
        logger.debug("bot_memory: memory_lessons convergence skipped", exc_info=True)

    return {
        "migrated_specialists": migrated_specialists,
        "migrated_lessons": migrated_lessons,
        "migrated_scratchpads": migrated_scratchpads,
        "bots_updated": sorted(bots_updated),
    }


# ---------------------------------------------------------------------------
# Bounded Prompt Rendering (<= 4,000 chars, fail-open 0.5s timeout)
# ---------------------------------------------------------------------------


def _select_memory_slice(content: str, *, project_id: str | None, max_chars: int) -> str:
    """Keep [protected] lines, matching [project:<slug>] lines, and recent entries within budget."""
    lines = (content or "").splitlines()
    if len(content or "") <= max_chars:
        return (content or "").strip()

    proj_lower = (project_id or "").strip().lower()
    priority: list[str] = []
    regular: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        tags = [m.group(1).strip().lower() for m in _PROJECT_TAG_RE.finditer(line)]
        if guardrails.is_protected_line(line) or stripped.startswith("#"):
            priority.append(line)
        elif proj_lower and proj_lower in tags:
            priority.append(line)
        elif not tags:
            regular.append(line)

    out: list[str] = []
    used = 0
    for line in priority:
        if used + len(line) + 1 > max_chars:
            break
        out.append(line)
        used += len(line) + 1
    # Fill remaining budget with newest regular lines, then restore chronological order.
    tail: list[str] = []
    for line in reversed(regular):
        if used + len(line) + 1 > max_chars:
            break
        tail.append(line)
        used += len(line) + 1
    out.extend(reversed(tail))
    return "\n".join(out).strip()


async def render_bot_memory_section(
    bot_id: str,
    *,
    project_id: str | None = None,
    max_chars: int = PROMPT_MAX_CHARS,
    pool: Any = None,
) -> tuple[str, int]:
    """Render bounded Bot MEMORY.md + topic index for prompt injection; returns ``(markdown, memory_version)``."""
    try:
        clean_bot = guardrails.validate_bot_id(bot_id)
    except guardrails.BotMemoryValidationError:
        return "", 0

    try:
        async with asyncio.timeout(PROMPT_QUERY_TIMEOUT_SEC):
            docs = await db_bot_memories.list_memories(clean_bot, pool=pool)
    except Exception:
        logger.debug("bot_memory: fail-open prompt read for %s", clean_bot, exc_info=True)
        return "", 0

    if not docs:
        await _emit_telemetry_fail_open(
            clean_bot,
            "prompt_inject",
            doc_key=guardrails.MEMORY_DOC,
            tier="tier2_hot_memory",
            outcome="miss",
            injected_chars=0,
            pool=pool,
        )
        return "", 0

    by_key = {d["doc_key"]: d for d in docs}
    mem_doc = by_key.get(guardrails.MEMORY_DOC)
    mem_version = int(mem_doc["version"]) if mem_doc else 0
    mem_body = _select_memory_slice(
        str(mem_doc["content"]) if mem_doc else "",
        project_id=project_id,
        max_chars=min(MEMORY_SLICE_MAX_CHARS, max(400, max_chars - TOPIC_INDEX_MAX_CHARS)),
    )

    topic_docs = [
        d for d in docs
        if d["doc_key"].startswith("memory/") and d["doc_key"] != guardrails.ARCHIVE_DOC and d["chars"] > 0
    ]
    parts: list[str] = []
    active_tiers: list[str] = []
    soul_doc = by_key.get(guardrails.SOUL_DOC)
    if soul_doc and int(soul_doc.get("chars") or 0) > 0:
        active_tiers.append("tier1_soul")
    if mem_body:
        parts.append(mem_body)
        active_tiers.append("tier2_hot_memory")
    if topic_docs:
        topic_lines = [
            f"- `{d['doc_key']}` (v{d['version']}, {d['chars']} chars)"
            for d in topic_docs[:16]
        ]
        topic_block = (
            "### Topic Memory Files (read on demand via `looper_bot_memory_read`)\n"
            + "\n".join(topic_lines)
        )[:TOPIC_INDEX_MAX_CHARS]
        parts.append(topic_block)
        active_tiers.append("tier3_topic")
    archive_doc = by_key.get(guardrails.ARCHIVE_DOC)
    if archive_doc and int(archive_doc.get("chars") or 0) > 0:
        active_tiers.append("tier4_archive")

    combined = "\n\n".join(parts).strip()
    if not combined:
        await _emit_telemetry_fail_open(
            clean_bot,
            "prompt_inject",
            doc_key=guardrails.MEMORY_DOC,
            tier="tier2_hot_memory",
            outcome="miss",
            injected_chars=0,
            pool=pool,
        )
        return "", mem_version
    rendered = guardrails.frame_untrusted_bot_memory(clean_bot, combined)[:max_chars]
    await _emit_telemetry_fail_open(
        clean_bot,
        "prompt_inject",
        doc_key=guardrails.MEMORY_DOC,
        tier=active_tiers[0] if active_tiers else "tier2_hot_memory",
        outcome="hit",
        injected_chars=len(rendered),
        meta={"tiers": active_tiers, "memory_version": mem_version},
        pool=pool,
    )
    return rendered, mem_version


def _strip_memory_fence_body(rendered: str) -> list[str]:
    """Extract inner content lines from a ``frame_untrusted_bot_memory`` block."""
    lines = (rendered or "").strip().splitlines()
    if len(lines) >= 4 and lines[0].startswith("### Bot Operational Memory") and lines[-1].startswith("`"):
        # Skip header line, intro sentence, opening fence, and closing fence.
        for idx, line in enumerate(lines):
            if line.startswith("```"):
                return lines[idx + 1 : -1]
    return lines


def render_bot_memory_line_diff(
    bot_id: str,
    prev_rendered: str,
    current_rendered: str,
    *,
    prev_ver: int,
    current_ver: int,
    max_chars: int = 1800,
) -> str:
    """Render a compact intra-session line-level Added/Removed diff for Bot memory updates.

    Falls back to ``current_rendered[:max_chars]`` when no prior snapshot exists or when the
    diff is no smaller than sending the full bounded slice.
    """
    cur_clean = (current_rendered or "").strip()
    if not cur_clean:
        return ""
    prev_clean = (prev_rendered or "").strip()
    if not prev_clean:
        return cur_clean[:max_chars]

    prev_lines = [line for line in _strip_memory_fence_body(prev_clean) if line.strip()]
    cur_lines = [line for line in _strip_memory_fence_body(cur_clean) if line.strip()]
    prev_set = set(prev_lines)
    cur_set = set(cur_lines)
    added = [line for line in cur_lines if line not in prev_set]
    removed = [line for line in prev_lines if line not in cur_set]
    if not added and not removed:
        return ""

    diff_parts = [f"Bot operational memory updated (v{prev_ver} -> v{current_ver}):"]
    if added:
        diff_parts.append("Added:")
        diff_parts.extend(f"+ {line}" for line in added[:24])
    if removed:
        diff_parts.append("Removed:")
        diff_parts.extend(f"- {line}" for line in removed[:24])
    framed = guardrails.frame_untrusted_bot_memory(bot_id, "\n".join(diff_parts))
    if len(framed) >= len(cur_clean) or (len(added) + len(removed) > 24):
        return cur_clean[:max_chars]
    return framed[:max_chars]
