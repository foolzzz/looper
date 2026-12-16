"""Operator-only local CLI session discovery and import (``/api/v1/session_import/*``)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...db import (
    chat as db_chat,
    manager_sessions as db_manager_sessions,
    managers as db_managers,
    operator_sessions as db_operator_sessions,
    projects as db_projects,
    system_settings as db_system_settings,
)
from ...db.connection import PoolNotInitializedError
from .. import file_io, session_importer, session_visibility
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..operator_sessions import MAX_ACTIVE_OPERATOR_SESSIONS, MAX_NAME_LENGTH, InvalidName, normalize_name
from ..ops import ErrorCode, OpError
from ..ops.service import _plain
from ..session_routing import OPERATOR_THREAD, new_operator_thread_id, operator_key

logger = logging.getLogger(__name__)

IMPORTED_SESSIONS_KEY = "chat.imported_sessions"
MAX_PROVENANCE_ENTRIES = 500
_PROVENANCE_LOCK = asyncio.Lock()

_PROVIDER_ENUM = {"type": "string", "enum": list(session_importer.SUPPORTED_PROVIDERS)}
_NULL_PROVIDER_ENUM = {"type": ["string", "null"], "enum": [*session_importer.SUPPORTED_PROVIDERS, None]}

IMPORTABLE_SESSION = _object(
    {
        "provider": _PROVIDER_ENUM,
        "provider_label": _STR,
        "external_id": _STR,
        "title": _STR,
        "first_prompt_preview": _STR,
        "last_prompt_preview": _STR,
        "cwd": _STR,
        "cwd_exists": _BOOL,
        "git_branch": _STR,
        "matched_project_id": _NULL_STR,
        "matched_project_name": _NULL_STR,
        "estimated_messages": _INT,
        "last_activity_at": _STR,
        "file_size_bytes": _INT,
        "imported_session_id": _NULL_STR,
    },
    closed=True,
)

RESULTS: dict[str, dict[str, Any]] = {}

OPERATIONS = (
    Operation(
        "session_import.list",
        "POST",
        "/api/v1/session_import/list",
        "Discover importable local CLI sessions across Claude Code, Codex, Agy, Pi, and Grok. Operator only.",
        "Discover importable local CLI sessions across Claude Code, Codex, Agy, Pi, and Grok. Operator only.",
        _object(
            {
                "providers": _array(_PROVIDER_ENUM),
                "project_id": _NULL_STR,
                "cwd": _NULL_STR,
                "query": _NULL_STR,
                "include_ephemeral": _BOOL,
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            [],
            closed=True,
        ),
        _object(
            {
                "sessions": _array(IMPORTABLE_SESSION),
                "provider_counts": {"type": "object", "additionalProperties": _INT},
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "session_import.import_session",
        "POST",
        "/api/v1/session_import/import_session",
        "Import a local CLI session into a Looper Manager session with chat history and handoff context. Operator only.",
        "Import a local CLI session into a Looper Manager session with chat history and handoff context. Operator only.",
        _object(
            {
                "provider": _PROVIDER_ENUM,
                "external_id": {"type": "string", "minLength": 4, "maxLength": 128},
                "manager": _STR,
                "title": _NULL_STR,
                "profile_id": _NULL_STR,
                "force_new": _BOOL,
            },
            ["provider", "external_id"],
            closed=True,
        ),
        _object(
            {
                "session_id": _STR,
                "manager": _STR,
                "title": _STR,
                "imported_count": _INT,
                "already_imported": _BOOL,
                "cwd": _STR,
                "cwd_exists": _BOOL,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "session_import.get_session_link",
        "POST",
        "/api/v1/session_import/get_session_link",
        "Inspect a Looper session's linked local CLI transcript and upstream updates. Operator only.",
        "Inspect a Looper session's linked local CLI transcript and upstream updates. Operator only. Counts upstream messages and builds the native CLI resume command.",
        _object(
            {
                "session_id": {**_STR, "minLength": 1},
            },
            ["session_id"],
            closed=True,
        ),
        _object(
            {
                "linked": _BOOL,
                "session_id": _STR,
                "provider": _NULL_PROVIDER_ENUM,
                "provider_label": _NULL_STR,
                "external_id": _NULL_STR,
                "cwd": _NULL_STR,
                "cwd_exists": _BOOL,
                "imported_count": _INT,
                "upstream_total_count": _INT,
                "has_upstream_updates": _BOOL,
                "resume_command": _NULL_STR,
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "session_import.sync_session",
        "POST",
        "/api/v1/session_import/sync_session",
        "Sync newly appended turns from a linked local CLI transcript into a Looper session. Operator only.",
        "Sync newly appended turns from a linked local CLI transcript into a Looper session. Operator only. Appends only turns beyond imported_count and refreshes pending_handoff.",
        _object(
            {
                "session_id": {**_STR, "minLength": 1},
            },
            ["session_id"],
            closed=True,
        ),
        _object(
            {
                "session_id": _STR,
                "provider": _PROVIDER_ENUM,
                "external_id": _STR,
                "appended_count": _INT,
                "total_count": _INT,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        level=ActionLevel.INSIDE,
    ),
    Operation(
        "session_import.prepare_cli_handoff",
        "POST",
        "/api/v1/session_import/prepare_cli_handoff",
        "Write a confined Markdown handoff brief and return a local CLI continuation command. Operator only.",
        "Write a confined Markdown handoff brief and return a local CLI continuation command. Operator only. Generates a native resume or fresh CLI launch command with a ready-to-paste handoff prompt.",
        _object(
            {
                "session_id": {**_STR, "minLength": 1},
                "provider": _PROVIDER_ENUM,
                "cwd": _NULL_STR,
                "project_id": _NULL_STR,
            },
            ["session_id", "provider"],
            closed=True,
        ),
        _object(
            {
                "session_id": _STR,
                "provider": _PROVIDER_ENUM,
                "provider_label": _STR,
                "cwd": _STR,
                "cwd_exists": _BOOL,
                "command": _STR,
                "handoff_path": _STR,
                "handoff_prompt": _STR,
                "is_native_resume": _BOOL,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        # Writes a confined handoff Markdown file under the local runtime root.
        level=ActionLevel.MACHINE,
    ),
)


def _parse_provenance(raw: str | None) -> dict[str, dict[str, Any]]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(k): dict(v)
        for k, v in parsed.items()
        if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("session_id"), str)
    }


async def _load_provenance() -> dict[str, dict[str, Any]]:
    try:
        rows = await db_system_settings.get_settings([IMPORTED_SESSIONS_KEY])
    except PoolNotInitializedError:
        return {}
    except Exception:
        logger.debug("could not read %s", IMPORTED_SESSIONS_KEY, exc_info=True)
        return {}
    return _parse_provenance(rows.get(IMPORTED_SESSIONS_KEY))


async def _record_provenance(
    key: str,
    *,
    session_id: str,
    manager_id: str,
    title: str,
    cwd: str,
    imported_count: int | None = None,
) -> None:
    async with _PROVENANCE_LOCK:
        current = await _load_provenance()
        prev = current.get(key) or {}
        next_count = (
            int(imported_count)
            if imported_count is not None
            else int(prev.get("imported_count") or 0)
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        current[key] = {
            "session_id": session_id,
            "manager": manager_id,
            "title": title,
            "cwd": cwd,
            "imported_count": next_count,
            "imported_at": str(prev.get("imported_at") or now_iso),
            "synced_at": now_iso,
        }
        if len(current) > MAX_PROVENANCE_ENTRIES:
            ordered = sorted(
                current.items(),
                key=lambda item: str(item[1].get("imported_at") or ""),
                reverse=True,
            )[:MAX_PROVENANCE_ENTRIES]
            current = dict(ordered)
        try:
            await db_system_settings.put_settings(
                {IMPORTED_SESSIONS_KEY: json.dumps(current, ensure_ascii=False, separators=(",", ":"))}
            )
        except PoolNotInitializedError:
            pass


def _find_provenance_by_session_id(
    provenance: dict[str, dict[str, Any]],
    session_id: str,
) -> tuple[str, str, str, dict[str, Any]] | None:
    for key, entry in provenance.items():
        if entry.get("session_id") != session_id:
            continue
        if ":" not in key:
            continue
        provider, external_id = key.split(":", 1)
        try:
            clean_provider = session_importer.validate_provider(provider)
            clean_external_id = session_importer.validate_external_id(external_id)
        except session_importer.SessionImportError:
            continue
        return key, clean_provider, clean_external_id, entry
    return None


def _resolve_and_check_cwd_sync(raw_cwd: str) -> tuple[str, bool]:
    expanded = os.path.normpath(os.path.expanduser(raw_cwd))
    return expanded, os.path.isdir(expanded)


def _prepare_confined_handoff_path_sync(runtime_root: Path, sanitized_session_id: str) -> Path:
    resolved_root = runtime_root.resolve()
    local_dir = resolved_root / ".local"
    if local_dir.is_symlink():
        raise OpError(ErrorCode.INVALID_PATH, "handoff directory must not traverse symlinks")
    handoffs_dir = local_dir / "cli-handoffs"
    if handoffs_dir.is_symlink():
        raise OpError(ErrorCode.INVALID_PATH, "handoff directory must not traverse symlinks")
    handoffs_dir.mkdir(parents=True, exist_ok=True)
    resolved_dir = handoffs_dir.resolve(strict=True)
    if not resolved_dir.is_relative_to(resolved_root):
        raise OpError(ErrorCode.INVALID_PATH, "handoff directory escapes runtime root")
    target = resolved_dir / f"{sanitized_session_id}.md"
    if target.is_symlink():
        raise OpError(ErrorCode.INVALID_PATH, "handoff target file must not be a symlink")
    if not target.resolve(strict=False).is_relative_to(resolved_dir):
        raise OpError(ErrorCode.INVALID_PATH, "handoff target path escapes handoffs directory")
    return target


def _build_import_title(raw_title: str | None, parsed: session_importer.ParsedSession) -> tuple[str, str]:
    candidate = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else parsed.title
    trimmed = candidate[:MAX_NAME_LENGTH].strip()
    try:
        return normalize_name(trimmed)
    except InvalidName:
        fallback = f"{session_importer.PROVIDER_LABELS.get(parsed.provider, parsed.provider)} {parsed.external_id[:8]}"
        return normalize_name(fallback[:MAX_NAME_LENGTH])


def _with_unique_suffix(name: str) -> tuple[str, str]:
    suffix = f" {uuid.uuid4().hex[:4]}"
    stem = name[: MAX_NAME_LENGTH - len(suffix)].rstrip()
    return normalize_name(f"{stem}{suffix}")


async def _active_session_exists(manager_id: str, session_id: str) -> dict[str, Any] | None:
    try:
        if manager_id == "manager":
            row = await db_operator_sessions.get(manager_id, session_id)
            if row is not None:
                return row
        if await db_chat.has_messages(session_id):
            return {"thread_id": session_id, "name": session_id}
        return None
    except Exception:
        return None


async def run(server, operation, arguments, principal, headers):
    _ = (server, principal, headers)
    op_id = operation.operation_id

    if op_id == "session_import.list":
        projects: list[dict[str, Any]] = []
        try:
            projects = await db_projects.list_projects()
        except Exception:
            logger.debug("projects unavailable while listing importable sessions", exc_info=True)

        cwd_filter = (arguments.get("cwd") or "").strip() or None
        project_id = (arguments.get("project_id") or "").strip() or None
        if project_id and not cwd_filter:
            matched_proj = next((p for p in projects if p.get("id") == project_id), None)
            if matched_proj and matched_proj.get("work_dir"):
                cwd_filter = str(matched_proj["work_dir"]).strip()

        provenance = await _load_provenance()
        # Keep only entries whose target operator session still exists.
        verified_provenance: dict[str, dict[str, Any]] = {}
        for key, entry in provenance.items():
            sid = entry.get("session_id")
            mgr = str(entry.get("manager") or "manager")
            if isinstance(sid, str) and await _active_session_exists(mgr, sid) is not None:
                verified_provenance[key] = entry

        try:
            result = await asyncio.to_thread(
                session_importer.scan_importable_sessions,
                providers=arguments.get("providers"),
                cwd_filter=cwd_filter,
                query=arguments.get("query"),
                include_ephemeral=bool(arguments.get("include_ephemeral", False)),
                limit=int(arguments.get("limit", 50)),
                projects=projects,
                imported_map=verified_provenance,
            )
        except session_importer.SessionImportError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        return _plain(result)

    if op_id == "session_import.import_session":
        provider = arguments["provider"]
        external_id = arguments["external_id"]
        manager_id = (arguments.get("manager") or "manager").strip() or "manager"
        profile_id = (arguments.get("profile_id") or "").strip() or None
        force_new = bool(arguments.get("force_new", False))

        if manager_id != "manager" and await db_managers.get_manager(manager_id) is None:
            raise OpError(ErrorCode.NOT_FOUND, f"no Manager '{manager_id}'")

        try:
            clean_provider = session_importer.validate_provider(provider)
            clean_ext_id = session_importer.validate_external_id(external_id)
        except session_importer.SessionImportError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None

        prov_key = f"{clean_provider}:{clean_ext_id}"
        if not force_new:
            existing_map = await _load_provenance()
            existing = existing_map.get(prov_key)
            if existing and str(existing.get("manager") or "manager") == manager_id:
                existing_sid = str(existing["session_id"])
                row = await _active_session_exists(manager_id, existing_sid)
                if row is not None:
                    cwd_val = str(existing.get("cwd") or "")
                    cwd_ok = bool(cwd_val and await asyncio.to_thread(session_importer.os.path.isdir, cwd_val))
                    return _plain(
                        {
                            "session_id": existing_sid,
                            "manager": manager_id,
                            "title": str(row.get("name") or existing.get("title") or existing_sid),
                            "imported_count": 0,
                            "already_imported": True,
                            "cwd": cwd_val,
                            "cwd_exists": cwd_ok,
                        }
                    )

        try:
            parsed = await asyncio.to_thread(
                session_importer.parse_session_for_import,
                clean_provider,
                clean_ext_id,
            )
        except session_importer.SessionImportError as exc:
            raise OpError(ErrorCode.NOT_FOUND if "not found" in str(exc) else ErrorCode.INVALID, str(exc)) from None

        title, title_key = _build_import_title(arguments.get("title"), parsed)

        if manager_id == "manager":
            new_session_id = new_operator_thread_id()
            try:
                created = await db_operator_sessions.create(
                    manager_id,
                    new_session_id,
                    title,
                    title_key,
                    profile_id,
                    limit=MAX_ACTIVE_OPERATOR_SESSIONS,
                )
                new_session_id = created["thread_id"]
                title = created["name"]
            except db_operator_sessions.NameTaken:
                title, title_key = _with_unique_suffix(title)
                try:
                    created = await db_operator_sessions.create(
                        manager_id,
                        new_session_id,
                        title,
                        title_key,
                        profile_id,
                        limit=MAX_ACTIVE_OPERATOR_SESSIONS,
                    )
                    new_session_id = created["thread_id"]
                    title = created["name"]
                except db_operator_sessions.ActiveLimitReached:
                    new_session_id = f"imp-{uuid.uuid4().hex[:12]}"
                    await db_chat.claim_thread(new_session_id, manager_id)
            except db_operator_sessions.ActiveLimitReached:
                new_session_id = f"imp-{uuid.uuid4().hex[:12]}"
                await db_chat.claim_thread(new_session_id, manager_id)
            except db_operator_sessions.ProfileNotFound:
                raise OpError(ErrorCode.NOT_FOUND, f"Agent Profile '{profile_id}' not found", field="profile_id") from None
        else:
            new_session_id = f"imp-{uuid.uuid4().hex[:12]}"
            await db_chat.claim_thread(new_session_id, manager_id)

        imported_count = await db_chat.insert_imported_messages(
            new_session_id,
            [
                {"role": m.role, "content": m.content, "created_at": m.created_at}
                for m in parsed.messages
            ],
            channel="web",
        )

        # Persist pending_handoff with matching context_policy_version so ManagerAgent
        # loads the brief intact on the first follow-up turn on ANY Agent Profile.
        if manager_id == "manager" and OPERATOR_THREAD.fullmatch(new_session_id) is not None:
            route = operator_key(new_session_id)
            policy = session_visibility.for_session(route, manager_id=manager_id)
            await db_manager_sessions.save(
                {
                    "manager_id": manager_id,
                    "session_key": route.text,
                    "kind": route.kind.value,
                    "channel_id": route.channel_id,
                    "chat": route.chat,
                    "session_id": None,
                    "session_totals": {},
                    "runtime_type": None,
                    "profile_id": profile_id,
                    "provider_id": None,
                    "clean_start": False,
                    "pending_handoff": parsed.handoff_brief,
                    "context_policy_version": policy.version if policy is not None else 0,
                    "activity_cursor": None,
                }
            )

        await _record_provenance(
            prov_key,
            session_id=new_session_id,
            manager_id=manager_id,
            title=title,
            cwd=parsed.cwd,
            imported_count=max(imported_count, parsed.total_turns),
        )

        return _plain(
            {
                "session_id": new_session_id,
                "manager": manager_id,
                "title": title,
                "imported_count": imported_count,
                "already_imported": False,
                "cwd": parsed.cwd,
                "cwd_exists": parsed.cwd_exists,
            }
        )

    if op_id == "session_import.get_session_link":
        session_id = str(arguments["session_id"] or "").strip()
        if not session_id or "\x00" in session_id:
            raise OpError(ErrorCode.INVALID, "session_id is required", field="session_id")

        provenance = await _load_provenance()
        found = _find_provenance_by_session_id(provenance, session_id)
        if found is None:
            return _plain(
                {
                    "linked": False,
                    "session_id": session_id,
                    "provider": None,
                    "provider_label": None,
                    "external_id": None,
                    "cwd": None,
                    "cwd_exists": False,
                    "imported_count": 0,
                    "upstream_total_count": 0,
                    "has_upstream_updates": False,
                    "resume_command": None,
                }
            )

        _prov_key, provider, external_id, entry = found
        imported_count = max(0, int(entry.get("imported_count") or 0))
        stored_cwd = str(entry.get("cwd") or "")
        info = await asyncio.to_thread(
            session_importer.inspect_session_link_upstream,
            provider,
            external_id,
            fallback_cwd=stored_cwd,
        )
        upstream_total_count = max(0, int(info.get("upstream_total_count") or 0))
        return _plain(
            {
                "linked": True,
                "session_id": session_id,
                "provider": provider,
                "provider_label": info["provider_label"],
                "external_id": external_id,
                "cwd": info["cwd"] or None,
                "cwd_exists": bool(info["cwd_exists"]),
                "imported_count": imported_count,
                "upstream_total_count": upstream_total_count,
                "has_upstream_updates": upstream_total_count > imported_count,
                "resume_command": info["resume_command"],
            }
        )

    if op_id == "session_import.sync_session":
        session_id = str(arguments["session_id"] or "").strip()
        if not session_id or "\x00" in session_id:
            raise OpError(ErrorCode.INVALID, "session_id is required", field="session_id")

        provenance = await _load_provenance()
        found = _find_provenance_by_session_id(provenance, session_id)
        if found is None:
            raise OpError(
                ErrorCode.NOT_FOUND,
                f"session '{session_id}' is not linked to a local CLI transcript",
            )

        prov_key, provider, external_id, entry = found
        manager_id = str(entry.get("manager") or "manager")
        prev_imported = max(0, int(entry.get("imported_count") or 0))

        try:
            parsed = await asyncio.to_thread(
                session_importer.parse_session_for_import,
                provider,
                external_id,
                include_all=True,
            )
        except session_importer.SessionImportError as exc:
            raise OpError(
                ErrorCode.NOT_FOUND if "not found" in str(exc) else ErrorCode.INVALID,
                str(exc),
            ) from None

        total_count = max(len(parsed.messages), parsed.total_turns)
        new_messages = parsed.messages[prev_imported:]
        appended_count = 0

        if new_messages:
            appended_count = await db_chat.insert_imported_messages(
                session_id,
                [
                    {"role": m.role, "content": m.content, "created_at": m.created_at}
                    for m in new_messages
                ],
                channel="web",
            )
            if manager_id == "manager" and OPERATOR_THREAD.fullmatch(session_id) is not None:
                route = operator_key(session_id)
                policy = session_visibility.for_session(route, manager_id=manager_id)
                existing_ms: dict[str, Any] | None = None
                try:
                    existing_ms = await db_manager_sessions.get(manager_id, route.text)
                except Exception:
                    existing_ms = None
                await db_manager_sessions.save(
                    {
                        "manager_id": manager_id,
                        "session_key": route.text,
                        "kind": route.kind.value,
                        "channel_id": route.channel_id,
                        "chat": route.chat,
                        "session_id": existing_ms.get("session_id") if existing_ms else None,
                        "session_totals": dict(existing_ms.get("session_totals") or {}) if existing_ms else {},
                        "runtime_type": existing_ms.get("runtime_type") if existing_ms else None,
                        "profile_id": existing_ms.get("profile_id") if existing_ms else None,
                        "provider_id": existing_ms.get("provider_id") if existing_ms else None,
                        "clean_start": False,
                        "pending_handoff": parsed.handoff_brief,
                        "context_policy_version": policy.version if policy is not None else 0,
                        "activity_cursor": existing_ms.get("activity_cursor") if existing_ms else None,
                    }
                )

            await _record_provenance(
                prov_key,
                session_id=session_id,
                manager_id=manager_id,
                title=str(entry.get("title") or parsed.title),
                cwd=parsed.cwd or str(entry.get("cwd") or ""),
                imported_count=total_count,
            )

        return _plain(
            {
                "session_id": session_id,
                "provider": provider,
                "external_id": external_id,
                "appended_count": appended_count,
                "total_count": max(prev_imported, total_count),
            }
        )

    if op_id == "session_import.prepare_cli_handoff":
        session_id = str(arguments["session_id"] or "").strip()
        if not session_id or "\x00" in session_id:
            raise OpError(ErrorCode.INVALID, "session_id is required", field="session_id")
        try:
            provider = session_importer.validate_provider(arguments["provider"])
            sanitized_id = session_importer.sanitize_session_id_for_filename(session_id)
        except session_importer.SessionImportError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None

        raw_cwd = (arguments.get("cwd") or "").strip()
        if raw_cwd and ("\x00" in raw_cwd or ".." in Path(raw_cwd).parts):
            raise OpError(ErrorCode.INVALID_PATH, "cwd must not contain traversal or NUL bytes", field="cwd")

        project_id = (arguments.get("project_id") or "").strip() or None
        provenance = await _load_provenance()
        found = _find_provenance_by_session_id(provenance, session_id)
        linked_provider = found[1] if found is not None else None
        linked_external_id = found[2] if found is not None else None
        linked_entry = found[3] if found is not None else None

        runtime_root_raw = getattr(server, "_runtime_root", None) if server is not None else None
        runtime_root = Path(runtime_root_raw) if runtime_root_raw is not None else (Path.home() / ".looper")

        # Priority: explicit cwd > project work_dir > provenance cwd > runtime root fallback.
        candidate_cwd = raw_cwd
        if not candidate_cwd and project_id:
            try:
                proj = await db_projects.get_project(project_id)
            except Exception:
                proj = None
            if proj and str(proj.get("work_dir") or "").strip():
                candidate_cwd = str(proj["work_dir"]).strip()
        if not candidate_cwd and linked_entry and str(linked_entry.get("cwd") or "").strip():
            candidate_cwd = str(linked_entry["cwd"]).strip()
        if not candidate_cwd:
            candidate_cwd = str(runtime_root)

        resolved_cwd, cwd_exists = await asyncio.to_thread(_resolve_and_check_cwd_sync, candidate_cwd)

        try:
            recent_messages = await db_chat.list_messages(session_id, limit=session_importer.MAX_CLI_HANDOFF_TURNS)
        except PoolNotInitializedError:
            recent_messages = []

        session_title: str | None = str(linked_entry.get("title") or "").strip() or None if linked_entry else None
        if not session_title:
            try:
                op_row = await db_operator_sessions.get("manager", session_id)
                if op_row and str(op_row.get("name") or "").strip():
                    session_title = str(op_row["name"]).strip()
            except Exception:
                session_title = None

        native_ext_id = (
            linked_external_id
            if linked_provider == provider and linked_external_id
            else None
        )
        command, is_native_resume = session_importer.build_cli_handoff_command(
            provider,
            cwd=resolved_cwd,
            external_id=native_ext_id,
        )
        markdown = session_importer.build_cli_handoff_markdown(
            session_id=session_id,
            title=session_title,
            provider=provider,
            cwd=resolved_cwd,
            cwd_exists=cwd_exists,
            messages=recent_messages,
            external_id=native_ext_id,
        )

        handoff_path = await file_io.run(_prepare_confined_handoff_path_sync, runtime_root, sanitized_id)
        await file_io.write_text_atomic(handoff_path, markdown, parents=False)

        handoff_path_str = str(handoff_path)
        handoff_prompt = session_importer.build_cli_handoff_prompt(
            handoff_path_str,
            cwd=resolved_cwd,
            is_native_resume=is_native_resume,
        )
        return _plain(
            {
                "session_id": session_id,
                "provider": provider,
                "provider_label": session_importer.PROVIDER_LABELS[provider],
                "cwd": resolved_cwd,
                "cwd_exists": cwd_exists,
                "command": command,
                "handoff_path": handoff_path_str,
                "handoff_prompt": handoff_prompt,
                "is_native_resume": is_native_resume,
            }
        )

    raise OpError(ErrorCode.NOT_FOUND, f"unknown operation {op_id}")
