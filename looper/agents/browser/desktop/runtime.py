"""Per-owner async Mode C desktop runtime manager and lazy ``ops.Tool`` adapters.

All synchronous ``DesktopClient`` / ``DesktopSession`` / ``DesktopToolRunner`` /
``revoke_on_background`` operations run inside ``asyncio.to_thread`` serialized
by a per-owner ``asyncio.Lock``, so the server event loop is never blocked.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...action_levels import ActionLevel
from ...managers_api import DEFAULT_MANAGER_ID, ManagerTools
from ...message import BOT_CHANNEL_TYPES, builtin_channel_id
from ...operator_identity import operator_sender_id
from ...ops import Audience, Call, ErrorCode, OpError, RestrictedTool, Risk, Tool
from .. import browser_settings
from .cli_commands import default_socket_path
from .policy import REDACTED_VALUE
from .tools import (
    ALL_DESKTOP_TOOL_SPECS,
    ALL_DESKTOP_TOOL_SPECS_BY_NAME,
    DESKTOP_BACKGROUND_V2_TOOL_NAMES,
    DESKTOP_TOOL_NAMES,
    DESKTOP_TOOL_SPECS,
    DesktopCaller,
    DesktopSession,
    DesktopToolRunner,
    is_desktop_allowed,
    revoke_on_background,
)

logger = logging.getLogger(__name__)

_DESKTOP_REFUSAL = (
    "Desktop automation tools are only available in the operator's own direct turn on the default "
    "Manager or in an operator-initiated task Manager in direct mode."
)

DESKTOP_READ_TOOL_NAMES: frozenset[str] = frozenset(
    spec.name for spec in ALL_DESKTOP_TOOL_SPECS if spec.kind == "read"
)
DESKTOP_WRITE_TOOL_NAMES: frozenset[str] = frozenset(
    spec.name for spec in ALL_DESKTOP_TOOL_SPECS if spec.kind == "write"
)
DESKTOP_ALL_TOOL_NAMES: frozenset[str] = DESKTOP_TOOL_NAMES | DESKTOP_BACKGROUND_V2_TOOL_NAMES
DESKTOP_FORBIDDEN_TOOL_NAMES: frozenset[str] = frozenset({"desktop_confirm", "desktop_grant_decide"})


@dataclass
class _OwnerEntry:
    owner_key: str
    session: DesktopSession
    runner: DesktopToolRunner
    turn_seq: int = 1
    revoking: bool = False


class DesktopRuntimeManager:
    """Manages per-owner Mode C ``DesktopSession`` instances off the asyncio event loop."""

    def __init__(
        self,
        runtime_root: Path | None = None,
        *,
        socket_path: Path | str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._runtime_root: Path | None = Path(runtime_root) if runtime_root is not None else None
        self._socket_path: Path | None = Path(socket_path) if socket_path is not None else None
        self._clock = clock
        self._entries: dict[str, _OwnerEntry] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._pending_lifecycle: dict[str, list[asyncio.Task[Any]]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()

    def set_socket_path(self, path: Path | str | None) -> None:
        """Override the Unix domain socket path for newly connected sessions (primarily for tests)."""
        self._socket_path = Path(path) if path is not None else None

    def resolve_socket_path(self, runtime_root: Path | None = None) -> Path:
        if self._socket_path is not None:
            return self._socket_path
        root = Path(runtime_root) if runtime_root is not None else self._runtime_root
        if root is not None:
            return root / "desktop-service" / "desktop.sock"
        return default_socket_path()

    def _lock_for(self, owner_key: str) -> asyncio.Lock:
        lock = self._locks.get(owner_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[owner_key] = lock
        return lock

    async def _drain_lifecycle(self, owner_key: str) -> None:
        while pending := [t for t in self._pending_lifecycle.get(owner_key, ()) if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _drain_all_lifecycle(self) -> None:
        for owner_key in list(self._pending_lifecycle):
            await self._drain_lifecycle(owner_key)

    def _track_lifecycle(self, owner_key: str, coro: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        task = loop.create_task(coro)
        self._background_tasks.add(task)
        bucket = self._pending_lifecycle.setdefault(owner_key, [])
        bucket.append(task)

        def _done(done_task: asyncio.Task[Any]) -> None:
            self._background_tasks.discard(done_task)
            current = self._pending_lifecycle.get(owner_key)
            if current is not None:
                try:
                    current.remove(done_task)
                except ValueError:
                    pass
                if not current:
                    self._pending_lifecycle.pop(owner_key, None)

        task.add_done_callback(_done)

    def has_owner(self, owner_key: str) -> bool:
        return owner_key in self._entries

    def _get_or_create_entry(
        self,
        owner_key: str,
        caller: DesktopCaller,
        *,
        runtime_root: Path | None = None,
    ) -> _OwnerEntry:
        entry = self._entries.get(owner_key)
        if entry is not None:
            if not entry.session.revoked and not entry.revoking:
                entry.session.caller = caller
            return entry
        sock = self.resolve_socket_path(runtime_root)
        kwargs: dict[str, Any] = {"turn_id": "turn-1"}
        if self._clock is not None:
            kwargs["clock"] = self._clock
        session = DesktopSession.connect(sock, caller, **kwargs)
        entry = _OwnerEntry(
            owner_key=owner_key,
            session=session,
            runner=DesktopToolRunner(session),
            turn_seq=1,
        )
        self._entries[owner_key] = entry
        return entry

    async def call(
        self,
        *,
        owner_key: str,
        caller: DesktopCaller,
        tool_name: str,
        arguments: Mapping[str, Any],
        runtime_root: Path | None = None,
    ) -> dict[str, Any]:
        """Execute one model-callable Mode C desktop tool off the event loop."""
        if not is_desktop_allowed(caller):
            raise OpError(ErrorCode.FORBIDDEN, _DESKTOP_REFUSAL)
        if tool_name not in ALL_DESKTOP_TOOL_SPECS_BY_NAME:
            raise OpError(ErrorCode.FORBIDDEN, f"tool {tool_name!r} is not callable by agents")
        if tool_name in DESKTOP_BACKGROUND_V2_TOOL_NAMES and not browser_settings.desktop_background_v2_enabled():
            raise OpError(ErrorCode.FORBIDDEN, f"tool {tool_name!r} requires browser.desktop.background_v2.enabled")

        await self._drain_lifecycle(owner_key)
        lock = self._lock_for(owner_key)
        async with lock:
            entry = self._get_or_create_entry(owner_key, caller, runtime_root=runtime_root)
            if entry.revoking or entry.session.revoked:
                raise OpError(ErrorCode.FORBIDDEN, "desktop session was revoked")
            result = await asyncio.to_thread(entry.runner.call, tool_name, dict(arguments))
            if tool_name == "desktop_release" and not entry.session.active:
                self._entries.pop(owner_key, None)
            return result

    async def end_turn(self, owner_key: str) -> dict[str, Any] | None:
        """Revoke per-turn ``control`` grants while keeping unexpired pending items."""
        lock = self._lock_for(owner_key)
        async with lock:
            entry = self._entries.get(owner_key)
            if entry is None or entry.revoking or entry.session.revoked:
                return None
            entry.turn_seq += 1
            next_turn_id = f"turn-{entry.turn_seq}"
            try:
                return await asyncio.to_thread(entry.session.end_turn, next_turn_id)
            except Exception:
                logger.debug("Desktop end_turn failed for %s", owner_key, exc_info=True)
                return None

    def schedule_end_turn(self, owner_key: str) -> None:
        """Schedule per-turn control grant revocation from synchronous turn-end hooks."""
        if owner_key not in self._entries:
            return
        self._track_lifecycle(owner_key, self.end_turn(owner_key))

    async def revoke_on_background(self, owner_key: str) -> dict[str, Any] | None:
        """Immediately stop desktop control, revoke lease/grants, and drop the owner session."""
        lock = self._lock_for(owner_key)
        async with lock:
            entry = self._entries.pop(owner_key, None)
            if entry is None:
                return None
            entry.revoking = True
            try:
                return await asyncio.to_thread(revoke_on_background, entry.session)
            except Exception:
                logger.warning("Desktop revoke_on_background failed for %s", owner_key, exc_info=True)
                entry.session.revoked = True
                entry.session.active = False
                entry.session.pending_confirmations.clear()
                entry.session.pending_grants.clear()
                return {"status": "revoked", "reason": "left_direct_mode", "stop_code": "error"}

    def schedule_revoke_on_background(self, owner_key: str) -> None:
        """Schedule immediate background revocation from synchronous lifecycle hooks."""
        entry = self._entries.get(owner_key)
        if entry is None:
            return
        entry.revoking = True
        self._track_lifecycle(owner_key, self.revoke_on_background(owner_key))

    async def list_pending(self) -> dict[str, list[dict[str, Any]]]:
        """List pending operator grant requests and action confirmations across active sessions."""
        await self._drain_all_lifecycle()
        grants: list[dict[str, Any]] = []
        confirmations: list[dict[str, Any]] = []
        for owner_key in list(self._entries):
            lock = self._lock_for(owner_key)
            async with lock:
                entry = self._entries.get(owner_key)
                if entry is None or entry.revoking or entry.session.revoked or not entry.session.active:
                    continue
                entry.session.prune_expired_pending()
                for req in entry.session.pending_grants.values():
                    grants.append({
                        "grant_request_id": req.grant_request_id,
                        "bundle_id": req.bundle_id,
                        "scope": req.scope,
                        "owner_key": owner_key,
                        "expires_at": req.expires_at,
                    })
                for pending in entry.session.pending_confirmations.values():
                    preview_args = dict(pending.rpc_body)
                    if pending.is_secure and "text" in preview_args:
                        preview_args["text"] = REDACTED_VALUE
                    confirmations.append({
                        "confirmation_id": pending.confirmation_id,
                        "binding_hash": pending.binding_hash,
                        "effect": pending.effect,
                        "bundle_id": pending.bundle_id,
                        "ref": pending.ref,
                        "role": pending.role,
                        "is_secure": pending.is_secure,
                        "requires_foreground": pending.requires_foreground,
                        "model_stated_purpose": pending.purpose,
                        "bound_arguments": preview_args,
                        "owner_key": owner_key,
                        "expires_at": pending.expires_at,
                    })
        return {"grants": grants, "confirmations": confirmations}

    async def decide_grant(self, grant_request_id: str, decision: str) -> dict[str, Any]:
        """Operator-only approval or rejection of a pending Mode C app grant request."""
        if decision not in ("approve", "reject"):
            raise OpError(ErrorCode.INVALID, "decision must be 'approve' or 'reject'")
        await self._drain_all_lifecycle()
        for owner_key in list(self._entries):
            lock = self._lock_for(owner_key)
            async with lock:
                entry = self._entries.get(owner_key)
                if entry is None or entry.revoking or entry.session.revoked:
                    continue
                entry.session.prune_expired_pending()
                if grant_request_id not in entry.session.pending_grants:
                    continue
                if decision == "reject":
                    entry.session.pending_grants.pop(grant_request_id, None)
                    return {
                        "status": "rejected",
                        "grant_request_id": grant_request_id,
                    }
                result = await asyncio.to_thread(
                    entry.runner.grant_app_as_operator,
                    grant_request_id,
                    operator_approved=True,
                )
                return {"grant_request_id": grant_request_id, **result}
        return {
            "status": "error",
            "code": "forbidden",
            "message": "grant_request_id not found or expired",
            "grant_request_id": grant_request_id,
        }

    async def confirm_action(
        self,
        confirmation_id: str,
        decision: str,
        *,
        expected_binding_hash: str | None = None,
    ) -> dict[str, Any]:
        """Operator-only approval or rejection of a pending Mode C action confirmation."""
        if decision not in ("approve", "reject"):
            raise OpError(ErrorCode.INVALID, "decision must be 'approve' or 'reject'")
        await self._drain_all_lifecycle()
        for owner_key in list(self._entries):
            lock = self._lock_for(owner_key)
            async with lock:
                entry = self._entries.get(owner_key)
                if entry is None or entry.revoking or entry.session.revoked:
                    continue
                entry.session.prune_expired_pending()
                pending = entry.session.pending_confirmations.get(confirmation_id)
                if pending is None:
                    continue
                if decision == "reject":
                    if expected_binding_hash is not None and not hmac.compare_digest(
                        pending.binding_hash, expected_binding_hash
                    ):
                        return {
                            "status": "error",
                            "code": "conflict",
                            "message": "expected_binding_hash does not match pending confirmation",
                            "confirmation_id": confirmation_id,
                        }
                    entry.session.pending_confirmations.pop(confirmation_id, None)
                    return {
                        "status": "rejected",
                        "confirmation_id": confirmation_id,
                    }
                result = await asyncio.to_thread(
                    entry.runner.confirm_pending_action,
                    confirmation_id,
                    operator_approved=True,
                    expected_binding_hash=expected_binding_hash,
                )
                return {"confirmation_id": confirmation_id, **result}
        return {
            "status": "error",
            "code": "forbidden",
            "message": "confirmation_id not found, expired, or already consumed",
            "confirmation_id": confirmation_id,
        }

    async def close(self) -> None:
        """Stop and revoke every active Mode C desktop session cleanly on server shutdown."""
        await self._drain_all_lifecycle()
        for owner_key in list(self._entries):
            await self.revoke_on_background(owner_key)
        self._entries.clear()
        self._locks.clear()


_runtime_singleton: DesktopRuntimeManager | None = None
_socket_path_override: Path | None = None
_manager_tools_cache: tuple[Tool, ...] | None = None
_manager_tools_v2_cache: tuple[Tool, ...] | None = None
_manager_tools_by_name_cache: Mapping[str, Tool] | None = None


def current_runtime() -> DesktopRuntimeManager | None:
    return _runtime_singleton


def set_runtime(runtime: DesktopRuntimeManager | None) -> None:
    """Install or clear the active ``DesktopRuntimeManager`` (used by shutdown and tests)."""
    global _runtime_singleton
    _runtime_singleton = runtime


def set_socket_path(path: Path | str | None) -> None:
    """Configure an explicit socket path override for Mode C desktop connections (primarily for tests)."""
    global _socket_path_override
    _socket_path_override = Path(path) if path is not None else None
    if _runtime_singleton is not None:
        _runtime_singleton.set_socket_path(_socket_path_override)


def get_runtime(runtime_root: Path | None = None) -> DesktopRuntimeManager:
    """Return the active ``DesktopRuntimeManager``, creating it lazily on first use."""
    global _runtime_singleton
    if _runtime_singleton is None:
        _runtime_singleton = DesktopRuntimeManager(
            runtime_root=runtime_root,
            socket_path=_socket_path_override,
        )
    elif runtime_root is not None and _runtime_singleton._runtime_root is None:
        _runtime_singleton._runtime_root = Path(runtime_root)
    return _runtime_singleton


def manager_owner_key(manager_id: str, turn: Any) -> str:
    channel = getattr(turn, "channel", None) or "web"
    channel_id = getattr(turn, "channel_id", None) or ""
    chat = getattr(turn, "chat", None) or "default"
    return f"manager:{manager_id}:{channel}:{channel_id}:{chat}"


def _supports_vision_for_manager(call: Call) -> bool:
    from ...runtimes import ADAPTERS, ImageInput

    runtime_type = getattr(call.turn, "runtime", None)
    if isinstance(runtime_type, str) and runtime_type:
        adapter = ADAPTERS.get(runtime_type)
        if adapter is not None:
            return adapter.image_input is not ImageInput.NONE
    return False


async def _run_manager_desktop_tool(tool_name: str, call: Call) -> dict[str, Any]:
    if not (browser_settings.enabled() and browser_settings.desktop_enabled()):
        raise OpError(ErrorCode.FORBIDDEN, "Desktop automation capability is disabled.")
    if call.manager_id != DEFAULT_MANAGER_ID:
        raise OpError(ErrorCode.FORBIDDEN, _DESKTOP_REFUSAL)
    if call.scope is not None and call.scope.tool_scope is not ManagerTools.ALL:
        raise OpError(ErrorCode.FORBIDDEN, _DESKTOP_REFUSAL)
    if call.turn.autonomous or call.turn.group or call.turn.client_id is not None:
        raise OpError(ErrorCode.FORBIDDEN, _DESKTOP_REFUSAL)
    operator_id = None
    if call.turn.channel in BOT_CHANNEL_TYPES:
        operator_id = await operator_sender_id(call.turn.channel_id or builtin_channel_id(call.turn.channel))
    caller = DesktopCaller.from_turn(
        role="manager",
        channel=call.turn.channel,
        group=call.turn.group,
        sender=call.turn.sender,
        client_id=call.turn.client_id,
        operator_id=operator_id,
        is_default_manager=(call.manager_id == DEFAULT_MANAGER_ID),
        can_view_images=_supports_vision_for_manager(call),
    )
    if not is_desktop_allowed(caller):
        raise OpError(ErrorCode.FORBIDDEN, _DESKTOP_REFUSAL)
    runtime_root = getattr(call.platform, "runtime_root", None)
    owner_key = manager_owner_key(call.manager_id, call.turn)
    return await get_runtime(runtime_root).call(
        owner_key=owner_key,
        caller=caller,
        tool_name=tool_name,
        arguments=call.arguments,
        runtime_root=runtime_root,
    )


def _make_manager_handler(tool_name: str):
    async def _handler(call: Call) -> dict[str, Any]:
        return await _run_manager_desktop_tool(tool_name, call)

    return _handler


def _ensure_tools_built() -> tuple[tuple[Tool, ...], tuple[Tool, ...], Mapping[str, Tool]]:
    global _manager_tools_cache, _manager_tools_v2_cache, _manager_tools_by_name_cache
    if _manager_tools_cache is None or _manager_tools_v2_cache is None or _manager_tools_by_name_cache is None:
        base = tuple(
            RestrictedTool(
                name=spec.name,
                description=spec.description,
                schema=dict(spec.parameters),
                risk=Risk.READ if spec.kind == "read" else Risk.WRITE,
                run=_make_manager_handler(spec.name),
                audience=Audience.OPERATOR,
                refusal=_DESKTOP_REFUSAL,
            )
            for spec in DESKTOP_TOOL_SPECS
        )
        v2 = tuple(
            RestrictedTool(
                name=spec.name,
                description=spec.description,
                schema=dict(spec.parameters),
                risk=Risk.READ if spec.kind == "read" else Risk.WRITE,
                run=_make_manager_handler(spec.name),
                audience=Audience.OPERATOR,
                refusal=_DESKTOP_REFUSAL,
            )
            for spec in ALL_DESKTOP_TOOL_SPECS
        )
        _manager_tools_cache = base
        _manager_tools_v2_cache = v2
        _manager_tools_by_name_cache = {tool.name: tool for tool in v2}
    return _manager_tools_cache, _manager_tools_v2_cache, _manager_tools_by_name_cache


def all_desktop_tools() -> tuple[Tool, ...]:
    """Return cached ``ops.Tool`` adapters for the active Mode C desktop tool set."""
    base, v2, _ = _ensure_tools_built()
    return v2 if browser_settings.desktop_background_v2_enabled() else base


def manager_desktop_tools() -> tuple[Tool, ...]:
    """Return Mode C desktop tools for the default Manager only while both switches are on."""
    if not (browser_settings.enabled() and browser_settings.desktop_enabled()):
        return ()
    return all_desktop_tools()


def manager_desktop_tool(name: str) -> Tool | None:
    _, _, by_name = _ensure_tools_built()
    return by_name.get(name)


def desktop_tool_level(name: str, arguments: Mapping[str, Any]) -> ActionLevel:
    """Compute outbound-review ``ActionLevel`` for Mode C desktop tools."""
    _ = arguments
    if name in DESKTOP_READ_TOOL_NAMES or name == "desktop_release":
        return ActionLevel.INSIDE
    if name in DESKTOP_WRITE_TOOL_NAMES:
        return ActionLevel.EXTERNAL
    return ActionLevel.UNKNOWN
