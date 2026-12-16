"""Operator-only local CLI session discovery and import (``/api/v1/session_import/*``)."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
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
from .. import session_importer, session_visibility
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
) -> None:
    async with _PROVENANCE_LOCK:
        current = await _load_provenance()
        current[key] = {
            "session_id": session_id,
            "manager": manager_id,
            "title": title,
            "cwd": cwd,
            "imported_at": datetime.now(timezone.utc).isoformat(),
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

    raise OpError(ErrorCode.NOT_FOUND, f"unknown operation {op_id}")
