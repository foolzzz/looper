"""Configuration imports through the dashboard and v1: upload, preview, then apply or cancel.

A configuration file with the catalog's files is usually far over the 8 MiB
the server reads into memory for a request (``REQUEST_BODY_MAX_BYTES``), so
``POST /api/v1/config/import_upload`` alone takes up to ``UPLOAD_MAX_BYTES`` and
streams the body to a file under ``<runtime root>/config-imports/`` (mode
0600: the file may hold secrets) instead. The file is then checked and
previewed by the shared configuration importer, and waits under an import id:
``apply`` writes it in one transaction like ``--apply`` and deletes it,
``cancel`` deletes it, and an import neither applied nor cancelled expires
after ``TTL_SECONDS``. Pending imports live in this process only: the server
removes what a previous one left behind when it starts, and its own files when
it stops.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from ..db.channel_configs import BUILTIN_CHANNEL_IDS
from . import chat_settings, config_transfer, persona, scheduler_settings
from .config_transfer import ConfigFileError
from .library import LIBRARY_MAX_BYTES
from .ops import ErrorCode, OpError, client_policy

logger = logging.getLogger(__name__)

# Twice the catalog's cap: a full catalog as JSON-escaped text with room for projects' knowledge.
# The dashboard and loopercli both use this upload limit.
UPLOAD_MAX_BYTES = 2 * LIBRARY_MAX_BYTES
TTL_SECONDS = 3600
# Uploads in flight and imports waiting per caller; each holds up to UPLOAD_MAX_BYTES on disk.
PENDING_MAX = 4
DIRNAME = "config-imports"
_CHUNK_BYTES = 1024 * 1024
_READ_TIMEOUT_SECONDS = 30.0
_LABEL = "the uploaded file"
# The file's own description, shown with the preview: a short string each, from the file's head.
_ABOUT_FIELDS = ("format", "looper_version", "exported_at", "secrets")
_LADDER_PROJECT_FIELDS = ("ladder", "ladder_strong_profile", "ladder_repeat")


class ImportNotFound(LookupError):
    """No pending import has this id: it was never made, was applied or cancelled, or expired."""


class ImportConflict(RuntimeError):
    """The import cannot start now: too many are pending, or this one is being applied."""


@dataclass
class _Pending:
    path: Path
    about: dict[str, str]
    deadline: float  # time.monotonic()
    expires_at: datetime
    owner: str | None = None
    policy: Literal["client", "operator"] | None = None
    timer: asyncio.TimerHandle | None = None
    applying: bool = False


def _about(data: dict[str, Any]) -> dict[str, str]:
    return {name: data[name][:100] for name in _ABOUT_FIELDS if isinstance(data.get(name), str)}


async def authorize(data: dict[str, Any], policy: Literal["client", "operator"] | None) -> dict[str, Any]:
    """Check the staging policy, including at confirmation; exclude a client's unchanged default from execution."""
    if policy != "client":
        guard = data.get("settings", {}).get("cost_guard", {})
        if isinstance(guard, dict) and guard.get("mode") == "enforce":
            raise ConfigFileError("Configuration import cannot enable cost enforcement. Import with cost_guard.mode "
                                  "set to off or observe, then enable enforce through cost_guard.update "
                                  "with operator confirmation.")
        return data
    if (refused := client_policy.import_refusal(data)) is not None:  # every section is the operator's
        raise OpError(ErrorCode.FORBIDDEN, refused)
    settings = data.get("settings", {})
    if any(isinstance(entry, dict) and entry.get("role") == "outbound_check"
           for section in ("roles", "layers") for entry in settings.get(section, [])):
        raise OpError(ErrorCode.FORBIDDEN, "Outbound check settings require operator identity; "
                      "upload this configuration with an operator token")
    if "cards.actions.enabled" in data.get("settings", {}).get("system", {}):
        raise OpError(ErrorCode.FORBIDDEN, "Card button settings require operator identity; "
                      "upload this configuration with an operator token")
    if "cost_guard" in data.get("settings", {}):
        raise OpError(ErrorCode.FORBIDDEN, "Cost guard settings require operator identity; "
                      "upload this configuration with an operator token")
    if "manager_lanes" in data.get("settings", {}):
        raise OpError(ErrorCode.FORBIDDEN, "Manager lanes settings require operator identity; "
                      "upload this configuration with an operator token")
    if any(isinstance(project, dict) and isinstance(project.get("execution"), dict)
           and "acceptance_checks" in project["execution"] for project in data.get("projects", [])):
        raise OpError(ErrorCode.FORBIDDEN, "Acceptance check permissions require operator identity; "
                      "upload this configuration with an operator token")
    if any(isinstance(project, dict) and isinstance(project.get("execution"), dict)
           and "memory_closeout" in project["execution"] for project in data.get("projects", [])):
        raise OpError(ErrorCode.FORBIDDEN, "Memory closeout requires operator identity; "
                      "upload this configuration with an operator token")
    if any(isinstance(project, dict) and isinstance(project.get("execution"), dict)
           and any(key in project["execution"] for key in _LADDER_PROJECT_FIELDS)
           for project in data.get("projects", [])):
        raise OpError(ErrorCode.FORBIDDEN, "Escalation ladder settings require operator identity; "
                      "upload this configuration with an operator token")
    if data.get("settings", {}).get("chat"):
        raise OpError(ErrorCode.FORBIDDEN, "Chat settings require operator identity; "
                      "upload this configuration with an operator token")
    if data.get("workflows"):
        raise OpError(ErrorCode.FORBIDDEN, "Workflow definitions require operator identity; "
                      "upload this configuration with an operator token")
    if data.get("gateway", {}).get("aliases"):
        raise OpError(ErrorCode.FORBIDDEN, "Gateway aliases require operator identity; "
                      "upload this configuration with an operator token")
    added_bots = any(isinstance(entry, dict) and (
        entry.get("channel_id") not in (None, *BUILTIN_CHANNEL_IDS) or
        entry.get("manager_id", "manager") != "manager") for entry in data.get("channels", []))
    manager_installs = any(isinstance(entry, dict) and "manager_id" in entry
                           for entry in data.get("installs", []))
    managers = data.get("managers", [])
    unchanged_default = (len(managers) == 1 and isinstance(managers[0], dict)
                         and managers[0].get("id") == "manager"
                         and set(managers[0]) <= {"id", "name", "description", "idle_timeout_seconds"})
    if added_bots or manager_installs or managers and not unchanged_default:
        raise OpError(ErrorCode.FORBIDDEN, "Manager definitions, templates, bots and Manager installs require "
                      "operator identity; upload this configuration with an operator token")
    if managers:
        from ..db.managers import get_manager

        current = await get_manager("manager")
        if current is None or any(current.get(name) != value for name, value in managers[0].items()):
            raise OpError(ErrorCode.FORBIDDEN, "Changing the default Manager requires operator identity; "
                          "upload this configuration with an operator token")
        # This is a no-op for the client. Do not write a stale definition if the target changes after this check.
        return {name: value for name, value in data.items() if name != "managers"}
    return data


async def _run(data: dict[str, Any], *, apply: bool, client: bool = False) -> config_transfer.Plan:
    from ..db.connection import get_pool

    async with get_pool().acquire() as conn:
        try:
            plan = await config_transfer.run_import(conn, data, apply=apply, client=client)
        except config_transfer.ConfigFileConflict as exc:
            raise ImportConflict(str(exc)) from None
    if apply:
        await scheduler_settings.load()  # a minimum interval in the file applies at once
        await persona.load()  # the default Manager's persona applies at once
        await chat_settings.load()
        from . import task_conversations_settings

        await task_conversations_settings.load()
        if "manager_lanes" in data.get("settings", {}):
            from . import lanes_settings

            await lanes_settings.load()
        if "cost_guard" in data.get("settings", {}):
            from . import cost_guard

            await cost_guard.refresh()
    return plan


class ConfigImports:
    """The imports uploaded to one server, each a file under ``<runtime_root>/config-imports/``."""

    def __init__(self, runtime_root: Path) -> None:
        self._directory = runtime_root / DIRNAME
        self._pending: dict[str, _Pending] = {}
        self._receiving: Counter[str | None] = Counter()

    def clear(self) -> None:
        """Forget every pending import and remove the directory with every file in it."""
        for pending in self._pending.values():
            if pending.timer is not None:
                pending.timer.cancel()
        self._pending.clear()
        shutil.rmtree(self._directory, ignore_errors=True)

    async def receive(self, reader: asyncio.StreamReader, length: int, *, owner: str | None = None,
                      policy: Literal["client", "operator"] | None = None,
                      validate: Callable[[dict[str, Any]], Any] | None = None) -> dict[str, Any]:
        """Stream a body of ``length`` bytes to a file, check it and preview it; the file waits under a new id.

        Raises ``ConfigFileError`` for a body that is not a usable file (its
        file is removed), and ``ImportConflict`` when ``PENDING_MAX`` imports
        are pending or arriving for this caller.
        """
        if length <= 0:
            raise ConfigFileError("the request holds no file")
        if length > UPLOAD_MAX_BYTES:
            raise ConfigFileError("the configuration file exceeds the upload limit")
        if sum(p.owner == owner for p in self._pending.values()) + self._receiving[owner] >= PENDING_MAX:
            raise ImportConflict(f"{PENDING_MAX} imports are pending; apply or cancel one, or wait for one to "
                                 f"expire ({TTL_SECONDS // 60} minutes after its upload)")
        import_id = f"cfgimp-{secrets.token_hex(8)}"
        self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self._directory / f"{import_id}.json"
        self._receiving[owner] += 1
        try:
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
                remaining = length
                while remaining:
                    chunk = await asyncio.wait_for(reader.read(min(remaining, _CHUNK_BYTES)),
                                                   timeout=_READ_TIMEOUT_SECONDS)
                    if not chunk:
                        raise asyncio.IncompleteReadError(b"", remaining)
                    handle.write(chunk)
                    remaining -= len(chunk)
            data = await asyncio.to_thread(config_transfer.read_file, path, label=_LABEL)
            authorized = await authorize(data, policy)
            if validate is not None:
                validate(data)
            plan = await _run(authorized, apply=False, client=policy == "client")
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        finally:
            self._receiving[owner] -= 1
            if not self._receiving[owner]:
                del self._receiving[owner]
        pending = _Pending(path, _about(data), time.monotonic() + TTL_SECONDS,
                           datetime.now(UTC) + timedelta(seconds=TTL_SECONDS), owner=owner, policy=policy)
        self._pending[import_id] = pending
        self._arm(import_id, pending)
        return {"import_id": import_id, "bytes": length, "file": pending.about,
                "expires_at": pending.expires_at.isoformat(timespec="seconds"), "plan": plan.view()}

    async def apply(self, import_id: str, *, owner: str | None = None) -> dict[str, Any]:
        """Write the pending import in one transaction and delete its file. Invalid documents are discarded;
        other failures leave it pending (until it expires) for another try, without writing configuration."""
        pending = self._get(import_id, owner=owner)
        if pending.applying:
            raise ImportConflict("this import is being applied")
        pending.applying = True
        if pending.timer is not None:
            pending.timer.cancel()
        try:
            data = await asyncio.to_thread(config_transfer.read_file, pending.path, label=_LABEL)
            data = await authorize(data, pending.policy)
            plan = await _run(data, apply=True, client=pending.policy == "client")
        except ConfigFileError:
            self._drop(import_id)
            raise
        except BaseException:
            pending.applying = False
            self._arm(import_id, pending)
            raise
        self._drop(import_id)
        return {"import_id": import_id, "plan": plan.view(targets=True)}

    async def check_policy(self, import_id: str, *, owner: str | None = None) -> None:
        """Read the stored file before even creating a generic high-risk confirmation."""
        pending = self._get(import_id, owner=owner)
        try:
            data = await asyncio.to_thread(config_transfer.read_file, pending.path, label=_LABEL)
        except ConfigFileError:
            self._drop(import_id)
            raise
        await authorize(data, pending.policy)

    async def cancel(self, import_id: str, *, owner: str | None = None) -> dict[str, str]:
        if self._get(import_id, owner=owner).applying:
            raise ImportConflict("this import is being applied")
        self._drop(import_id)
        return {"deleted": import_id}

    def _get(self, import_id: str, *, owner: str | None = None) -> _Pending:
        pending = self._pending.get(import_id)
        if pending is not None and pending.owner != owner:
            raise ImportNotFound(f"no pending import {import_id} for this caller")
        if pending is None or (not pending.applying and time.monotonic() >= pending.deadline):
            if pending is not None:
                self._drop(import_id)
            raise ImportNotFound(f"no pending import {import_id}: it was applied or cancelled, expired "
                                 f"({TTL_SECONDS // 60} minutes after its upload), or the server restarted; "
                                 "upload the file again")
        return pending

    def _arm(self, import_id: str, pending: _Pending) -> None:
        delay = max(pending.deadline - time.monotonic(), 0.0)
        pending.timer = asyncio.get_running_loop().call_later(delay, self._expire, import_id)

    def _expire(self, import_id: str) -> None:
        pending = self._pending.get(import_id)
        if pending is not None and not pending.applying:
            logger.info("config import %s expired unapplied; its file is removed", import_id)
            self._drop(import_id)

    def _drop(self, import_id: str) -> None:
        pending = self._pending.pop(import_id, None)
        if pending is None:
            return
        if pending.timer is not None:
            pending.timer.cancel()
        pending.path.unlink(missing_ok=True)
