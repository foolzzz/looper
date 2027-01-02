"""Bounded warm-standby pool for pre-initialized ACP v1 stdio resident processes.

Supports two complementary warming layers:

1. **Option-A blank-initialized generic pool** (``WarmProcessKey`` +
   ``prime_initialized`` / ``adopt_initialized``): spawns dedicated ACP v1
   processes and runs ONLY ``initialize`` (NO ``session/new``!). Keyed strictly
   by ``WarmProcessKey(runtime_name, executable, base_argv, account_key,
   permission_mode)`` — explicitly excluding ``cwd``, ``prompt_file``,
   ``mcp_servers``, and ``model`` — so any new conversation or Live Worker
   adopts its OWN isolated process in ~0ms (1 process per session, zero
   cross-session process sharing) and jumps straight into ``session/new``,
   ``session/load``, or ``session/resume`` while scheduling async background
   replenishment.
2. **Legacy session-bound standby pool** (``spec_fingerprint`` +
   ``prime_in_background`` / ``acquire``): pre-warms ``initialize`` +
   ``session/new`` + optional ``session/set_model`` / ``session/set_config_option``
   for exact fresh-session specs.

Design invariants:
- No hardcoded models or runtimes (RFC 0001 compliant).
- Bounded globally by an LRU cap (default ``max_total=4``) and an idle TTL
  (default ``600.0`` seconds).
- Evicted, expired, dead, invalidated, or shut-down handles always terminate
  their full subprocess tree via ``proc_tree.end``.
- Background priming is deduplicated per key/fingerprint and applies bounded
  exponential backoff on failure so repeated spawn errors never spin-loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import file_io, proc_tree
from .per_turn import stderr_tail

if TYPE_CHECKING:
    from .acp_resident import AcpResidentSpec

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
INIT_TIMEOUT_SEC = 30.0
SETUP_TIMEOUT_SEC = 60.0

DEFAULT_MAX_TOTAL = 4
DEFAULT_IDLE_TTL_SEC = 600.0
DEFAULT_BASE_BACKOFF_SEC = 5.0
DEFAULT_MAX_BACKOFF_SEC = 300.0

WARM_POOL_ENV = "LOOPER_ACP_WARM_POOL"
_FALSEY_ENV = frozenset({"0", "false", "off", "no", ""})

WarmSpawner = Callable[..., Awaitable["WarmAcpHandle | None"]]
InitializedSpawner = Callable[..., Awaitable["WarmInitializedHandle | None"]]


def supports_antigravity_system_prompt_append(capabilities: Any) -> bool:
    """True when ACP ``agentCapabilities._meta.antigravity.systemPrompt.append`` is ``True``."""
    if not isinstance(capabilities, Mapping):
        return False
    meta = capabilities.get("_meta")
    if not isinstance(meta, Mapping):
        return False
    antigravity = meta.get("antigravity")
    if not isinstance(antigravity, Mapping):
        return False
    system_prompt = antigravity.get("systemPrompt")
    if not isinstance(system_prompt, Mapping):
        return False
    return system_prompt.get("append") is True


def _parse_init_can_resume(init_result: Mapping[str, Any]) -> bool:
    """True when ACP ``agentCapabilities.sessionCapabilities`` advertises ``resume``."""
    raw_caps = init_result.get("agentCapabilities")
    if not isinstance(raw_caps, Mapping):
        return False
    sessions = raw_caps.get("sessionCapabilities")
    return isinstance(sessions, Mapping) and "resume" in sessions and sessions.get("resume") not in (None, False)


def _parse_init_capabilities(init_result: Mapping[str, Any]) -> tuple[dict[str, Any], bool, bool, bool]:
    """Return ``(capabilities_dict, can_load, can_add_directories, can_append_system_prompt)``."""
    raw_caps = init_result.get("agentCapabilities")
    capabilities = dict(raw_caps) if isinstance(raw_caps, Mapping) else {}
    sessions = capabilities.get("sessionCapabilities")
    can_load = bool(
        capabilities.get("loadSession") or (isinstance(sessions, Mapping) and "load" in sessions)
    )
    can_add_directories = isinstance(sessions, Mapping) and "additionalDirectories" in sessions
    can_append_system_prompt = supports_antigravity_system_prompt_append(capabilities)
    return capabilities, can_load, can_add_directories, can_append_system_prompt


@dataclass(frozen=True, init=False)
class WarmProcessKey:
    """Hashable key for an Option-A blank-initialized ACP v1 process.

    Works for any ACP v1 runtime (e.g. ``agy``, ``dsh``, ``grok``). Explicitly
    excludes session-specific fields (``cwd``, ``prompt_file``, ``mcp_servers``,
    and ``model``) while preserving process-level identity including an optional
    normalized per-owner state directory (``gemini_dir`` / ``state_dir``) so a
    blank process is never adopted across incompatible home/state directories.
    """

    runtime_name: str
    executable: str
    base_argv: tuple[str, ...]
    account_key: str
    permission_mode: str
    gemini_dir: str = ""

    def __init__(
        self,
        runtime_name: str,
        executable: str,
        base_argv: Sequence[str],
        account_key: str,
        permission_mode: str,
        gemini_dir: str = "",
        *,
        state_dir: str | None = None,
    ) -> None:
        if state_dir is not None:
            if gemini_dir and gemini_dir != state_dir:
                raise ValueError("WarmProcessKey received conflicting gemini_dir and state_dir")
            resolved_dir = state_dir
        else:
            resolved_dir = gemini_dir
        object.__setattr__(self, "runtime_name", runtime_name)
        object.__setattr__(self, "executable", executable)
        object.__setattr__(self, "base_argv", tuple(base_argv))
        object.__setattr__(self, "account_key", account_key)
        object.__setattr__(self, "permission_mode", permission_mode)
        object.__setattr__(self, "gemini_dir", resolved_dir)

    @property
    def state_dir(self) -> str:
        """Runtime-neutral alias for the normalized process state/home directory."""
        return self.gemini_dir


@dataclass
class WarmInitializedHandle:
    """One Option-A blank-initialized ACP v1 stdio process (``initialize`` only, NO ``session/new``)."""

    key: WarmProcessKey
    process: asyncio.subprocess.Process
    reader: asyncio.StreamReader | None
    writer: asyncio.StreamWriter | None
    capabilities: dict[str, Any]
    created_at: float
    can_load: bool = False
    can_resume: bool = False
    can_add_directories: bool = False
    can_append_system_prompt: bool = False
    requests_sent: int = 1
    stderr_task: asyncio.Task[str] | None = None
    label: str = "warm-acp-init"
    tree: proc_tree.TurnTree | None = None

    @property
    def proc(self) -> asyncio.subprocess.Process:
        return self.process

    def is_alive(self) -> bool:
        """True iff the blank-initialized subprocess is running with open stdio pipes."""
        proc = self.process
        if proc.returncode is not None:
            return False
        writer = self.writer if self.writer is not None else proc.stdin
        if writer is None or writer.is_closing():
            return False
        reader = self.reader if self.reader is not None else proc.stdout
        if reader is None:
            return False
        at_eof = getattr(reader, "at_eof", None)
        if callable(at_eof) and at_eof():
            return False
        return True

    def is_expired(self, now: float, ttl_seconds: float) -> bool:
        """True iff this handle has exceeded ``ttl_seconds`` of idle age."""
        return (now - self.created_at) >= ttl_seconds


@dataclass(frozen=True)
class _InitializedRecipe:
    command: tuple[str, ...]
    env: dict[str, str] | None
    cwd: str | None
    prepare: Callable[[], None] | None
    label: str
    spawner: InitializedSpawner | None = None


def warm_pool_enabled() -> bool:
    """Whether default warm pooling is active when no pool is explicitly injected.

    Honors ``LOOPER_ACP_WARM_POOL`` when set; otherwise defaults to enabled in
    production and disabled under pytest so unit tests never spawn stray
    background subprocesses unless they opt in or inject a pool.
    """
    raw = os.environ.get(WARM_POOL_ENV)
    if raw is not None:
        return raw.strip().lower() not in _FALSEY_ENV
    return "PYTEST_CURRENT_TEST" not in os.environ


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _prompt_file_meta(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    raw_path = os.fspath(path)
    try:
        st = os.stat(raw_path)
    except OSError:
        return {"path": raw_path, "missing": True}
    return {
        "path": raw_path,
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
    }


def _env_digest(env: Mapping[str, str] | None) -> str | None:
    if env is None:
        return None
    ordered = sorted((str(k), str(v)) for k, v in env.items())
    return _sha256_text(_canonical_json(ordered))


def spec_fingerprint(
    spec: AcpResidentSpec,
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> str:
    """Compute a deterministic SHA-256 fingerprint for an ``AcpResidentSpec``.

    Hashes ``argv``, effective ``cwd``, a digest of sorted ``env`` entries, a
    digest of ``mcp_servers``, ``model`` / ``set_model``, directory and
    permission settings (``read_only``, ``platform_tools_only``,
    ``allowed_mcp_servers``, ``auto_approve_all``, resolved permission mode),
    and ``prompt_file`` path/mtime metadata if present.
    """
    effective_cwd = spec.cwd if spec.cwd is not None else cwd
    mcp_digest = _sha256_text(_canonical_json([dict(server) for server in spec.mcp_servers]))
    payload = {
        "runtime_name": spec.runtime_name,
        "argv": list(spec.argv),
        "cwd": effective_cwd,
        "env_digest": _env_digest(env),
        "mcp_servers_digest": mcp_digest,
        "directories": list(spec.directories),
        "require_additional_dirs": bool(spec.require_additional_dirs),
        "model": spec.model,
        "set_model": bool(spec.set_model),
        "config_options": [list(item) for item in spec.config_options],
        "read_only": bool(spec.read_only),
        "platform_tools_only": bool(spec.platform_tools_only),
        "allowed_mcp_servers": sorted(spec.allowed_mcp_servers),
        "mcp_schema_root": os.fspath(spec.mcp_schema_root) if spec.mcp_schema_root is not None else None,
        "auto_approve_all": bool(spec.auto_approve_all),
        "permission_mode": spec.resolved_permission_mode,
        "api_key_source": spec.api_key_source,
        "prompt_file": _prompt_file_meta(spec.prompt_file),
    }
    return _sha256_text(_canonical_json(payload))


async def async_spec_fingerprint(
    spec: AcpResidentSpec,
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> str:
    """Compute ``spec_fingerprint`` off the event loop when ``prompt_file`` needs ``stat``."""
    if spec.prompt_file is None:
        return spec_fingerprint(spec, env=env, cwd=cwd)
    return await asyncio.to_thread(spec_fingerprint, spec, env=env, cwd=cwd)


@dataclass
class WarmAcpHandle:
    """One pre-initialized ACP v1 stdio process waiting for first-turn adoption."""

    process: asyncio.subprocess.Process
    session_id: str
    fingerprint: str
    created_at: float
    can_load: bool = False
    can_resume: bool = False
    can_add_directories: bool = False
    can_append_system_prompt: bool = False
    native_system_prompt_sent: bool = False
    capabilities: dict[str, Any] = field(default_factory=dict)
    requests_sent: int = 0
    stderr_task: asyncio.Task[str] | None = None
    label: str = "warm-acp"
    tree: proc_tree.TurnTree | None = None

    def is_alive(self) -> bool:
        """True iff the subprocess is still running with usable stdio pipes."""
        proc = self.process
        if proc.returncode is not None:
            return False
        stdin = proc.stdin
        if stdin is None or stdin.is_closing():
            return False
        stdout = proc.stdout
        if stdout is None:
            return False
        at_eof = getattr(stdout, "at_eof", None)
        if callable(at_eof) and at_eof():
            return False
        return True

    def is_expired(self, now: float, ttl_seconds: float) -> bool:
        """True iff this handle has exceeded ``ttl_seconds`` of idle age."""
        return (now - self.created_at) >= ttl_seconds


async def _terminate_resources(
    process: asyncio.subprocess.Process | None,
    stderr_task: asyncio.Task[str] | None,
    *,
    label: str,
    tree: proc_tree.TurnTree | None = None,
) -> None:
    """Terminate a warm subprocess tree and cancel its stderr reader cleanly."""
    if tree is not None:
        with contextlib.suppress(Exception):
            await tree.stop_ticker()
    if process is not None:
        known = dict(tree._groups) if tree is not None else None
        with contextlib.suppress(Exception):
            await proc_tree.end(process, label=label, known=known)
    if stderr_task is not None:
        if not stderr_task.done():
            stderr_task.cancel()
        with contextlib.suppress(BaseException):
            await stderr_task


async def _terminate_handle(handle: WarmAcpHandle | WarmInitializedHandle) -> None:
    await _terminate_resources(handle.process, handle.stderr_task, label=handle.label, tree=handle.tree)


async def _readline_unbounded(stdout: asyncio.StreamReader) -> bytes:
    """Read one newline-terminated line without consuming bytes past the newline."""
    chunks: list[bytes] = []
    while True:
        try:
            part = await stdout.readuntil(b"\n")
            if chunks:
                chunks.append(part)
                return b"".join(chunks)
            return part
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                chunks.append(exc.partial)
            return b"".join(chunks)
        except asyncio.LimitOverrunError as exc:
            chunks.append(await stdout.readexactly(exc.consumed))


async def _write_jsonrpc(process: asyncio.subprocess.Process, message: Mapping[str, Any]) -> None:
    stdin = process.stdin
    if stdin is None or stdin.is_closing() or process.returncode is not None:
        raise ConnectionError("warm ACP process stdin is closed")
    payload = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8") + b"\n"
    try:
        stdin.write(payload)
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError, OSError) as exc:
        raise ConnectionError("warm ACP process closed its input") from exc


async def _handshake_request(
    process: asyncio.subprocess.Process,
    req_id: int,
    method: str,
    params: dict[str, Any],
    *,
    timeout: float,
    runtime_name: str,
) -> Mapping[str, Any]:
    """Send one JSON-RPC 2.0 setup request and read until its matching response."""
    stdout = process.stdout
    if stdout is None:
        raise ConnectionError("warm ACP process has no stdout")
    await _write_jsonrpc(process, {"id": req_id, "method": method, "params": params})
    async with asyncio.timeout(timeout):
        while True:
            raw = await _readline_unbounded(stdout)
            if not raw:
                raise ConnectionError(f"warm {runtime_name} ACP process exited during {method}")
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                continue
            msg_method = message.get("method")
            msg_id = message.get("id")
            if msg_method is not None:
                # Refuse any unexpected server-to-client request during standby warmup.
                if msg_id is not None:
                    with contextlib.suppress(ConnectionError):
                        await _write_jsonrpc(
                            process,
                            {
                                "id": msg_id,
                                "error": {
                                    "code": -32601,
                                    "message": f"{runtime_name} warm standby refused client request",
                                },
                            },
                        )
                continue
            if msg_id == req_id:
                if "error" in message:
                    err = message.get("error")
                    detail = err.get("message") if isinstance(err, Mapping) else str(err)
                    raise RuntimeError(f"warm {runtime_name} {method} failed: {detail}")
                result = message.get("result")
                if not isinstance(result, Mapping):
                    raise RuntimeError(f"warm {runtime_name} {method} returned an invalid response")
                return result


async def spawn_initialized_handle(
    key: WarmProcessKey,
    *,
    command: Sequence[str],
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    prepare: Callable[[], None] | None = None,
    label: str = "warm-acp-init",
    clock: Callable[[], float] = time.monotonic,
) -> WarmInitializedHandle:
    """Spawn one Option-A blank ACP v1 process and run ONLY ``initialize`` (NO ``session/new``)."""
    if not command:
        raise ValueError("warm initialized ACP process requires a non-empty command")
    if prepare is not None:
        await asyncio.to_thread(prepare)
    process: asyncio.subprocess.Process | None = None
    stderr_task: asyncio.Task[str] | None = None
    tree: proc_tree.TurnTree | None = None
    try:
        process = await proc_tree.spawn(
            *command,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        if process.stderr is not None:
            stderr_task = asyncio.create_task(stderr_tail(process.stderr))

        req_id = 1
        init = await _handshake_request(
            process,
            req_id,
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {},
                "clientInfo": {"name": "looper", "version": "1"},
            },
            timeout=INIT_TIMEOUT_SEC,
            runtime_name=key.runtime_name,
        )
        if type(init.get("protocolVersion")) is not int or init.get("protocolVersion") != PROTOCOL_VERSION:
            raise RuntimeError(f"warm {key.runtime_name} returned unsupported ACP protocolVersion")

        capabilities, can_load, can_add_directories, can_append_system_prompt = _parse_init_capabilities(init)
        can_resume = _parse_init_can_resume(init)
        tree = await asyncio.to_thread(proc_tree.track, process, label=label)
        handle = WarmInitializedHandle(
            key=key,
            process=process,
            reader=process.stdout,
            writer=process.stdin,
            capabilities=capabilities,
            created_at=clock(),
            can_load=can_load,
            can_resume=can_resume,
            can_add_directories=can_add_directories,
            can_append_system_prompt=can_append_system_prompt,
            requests_sent=req_id,
            stderr_task=stderr_task,
            label=label,
            tree=tree,
        )
        process = None
        stderr_task = None
        tree = None
        return handle
    except BaseException:
        await _terminate_resources(process, stderr_task, label=label, tree=tree)
        raise


async def spawn_warm_handle(
    spec: AcpResidentSpec,
    *,
    cwd: str,
    env: Mapping[str, str] | None = None,
    label: str = "warm-acp",
    clock: Callable[[], float] = time.monotonic,
    fingerprint: str | None = None,
) -> WarmAcpHandle:
    """Spawn and pre-initialize one ACP v1 process (``initialize`` + ``session/new`` + optional ``session/set_model``)."""
    if spec.session_id is not None:
        raise ValueError("warm standby handles are only valid for fresh sessions")
    if spec.prepare is not None:
        await asyncio.to_thread(spec.prepare)
    effective_cwd = spec.cwd or cwd
    fp = fingerprint if fingerprint is not None else await async_spec_fingerprint(spec, env=env, cwd=cwd)
    process: asyncio.subprocess.Process | None = None
    stderr_task: asyncio.Task[str] | None = None
    tree: proc_tree.TurnTree | None = None
    try:
        process = await proc_tree.spawn(
            *spec.argv,
            cwd=effective_cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        if process.stderr is not None:
            stderr_task = asyncio.create_task(stderr_tail(process.stderr))

        req_id = 1
        init = await _handshake_request(
            process,
            req_id,
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "clientCapabilities": {},
                "clientInfo": {"name": "looper", "version": "1"},
            },
            timeout=INIT_TIMEOUT_SEC,
            runtime_name=spec.runtime_name,
        )
        if type(init.get("protocolVersion")) is not int or init.get("protocolVersion") != PROTOCOL_VERSION:
            raise RuntimeError(f"warm {spec.runtime_name} returned unsupported ACP protocolVersion")

        capabilities, can_load, can_add_directories, can_append_system_prompt = _parse_init_capabilities(init)
        can_resume = _parse_init_can_resume(init)
        if spec.directories and spec.require_additional_dirs and not can_add_directories:
            raise RuntimeError(f"warm {spec.runtime_name} does not support additionalDirectories")

        req_id += 1
        new_params: dict[str, Any] = {
            "cwd": effective_cwd,
            "mcpServers": [dict(server) for server in spec.mcp_servers],
        }
        if spec.directories and can_add_directories:
            new_params["additionalDirectories"] = list(spec.directories)
        native_system_prompt_sent = False
        if can_append_system_prompt and spec.prompt_file is not None:
            contract = (await file_io.read_bytes(spec.prompt_file)).decode("utf-8")
            new_params["_meta"] = {"antigravity": {"systemPrompt": {"append": contract}}}
            native_system_prompt_sent = True
        created = await _handshake_request(
            process,
            req_id,
            "session/new",
            new_params,
            timeout=SETUP_TIMEOUT_SEC,
            runtime_name=spec.runtime_name,
        )
        session_id = created.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise RuntimeError(f"warm {spec.runtime_name} session/new returned no session id")

        if spec.set_model and spec.model:
            req_id += 1
            await _handshake_request(
                process,
                req_id,
                "session/set_model",
                {"sessionId": session_id, "modelId": spec.model},
                timeout=SETUP_TIMEOUT_SEC,
                runtime_name=spec.runtime_name,
            )

        for config_id, value in spec.config_options:
            req_id += 1
            await _handshake_request(
                process,
                req_id,
                "session/set_config_option",
                {"sessionId": session_id, "configId": config_id, "value": value},
                timeout=SETUP_TIMEOUT_SEC,
                runtime_name=spec.runtime_name,
            )

        tree = await asyncio.to_thread(proc_tree.track, process, label=label)
        handle = WarmAcpHandle(
            process=process,
            session_id=session_id,
            fingerprint=fp,
            created_at=clock(),
            can_load=can_load,
            can_resume=can_resume,
            can_add_directories=can_add_directories,
            can_append_system_prompt=can_append_system_prompt,
            native_system_prompt_sent=native_system_prompt_sent,
            capabilities=capabilities,
            requests_sent=req_id,
            stderr_task=stderr_task,
            label=label,
            tree=tree,
        )
        process = None
        stderr_task = None
        tree = None
        return handle
    except BaseException:
        await _terminate_resources(process, stderr_task, label=label, tree=tree)
        raise


def _invoke_spawner(spawner: Callable[..., Awaitable[Any]], arg: Any) -> Awaitable[Any]:
    """Call ``spawner(arg)`` when it accepts a positional parameter, else ``spawner()``."""
    try:
        params = list(inspect.signature(spawner).parameters.values())
    except (TypeError, ValueError):
        return spawner(arg)
    accepts_positional = any(
        p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
        for p in params
    )
    return spawner(arg) if accepts_positional else spawner()


class WarmAcpPool:
    """Bounded LRU pool of pre-warmed ACP v1 processes (Option-A blank-initialized + legacy standby)."""

    def __init__(
        self,
        *,
        max_total: int = DEFAULT_MAX_TOTAL,
        idle_ttl_seconds: float = DEFAULT_IDLE_TTL_SEC,
        base_backoff_seconds: float = DEFAULT_BASE_BACKOFF_SEC,
        max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SEC,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_total < 0:
            raise ValueError("max_total must be >= 0")
        if idle_ttl_seconds < 0:
            raise ValueError("idle_ttl_seconds must be >= 0")
        if base_backoff_seconds < 0 or max_backoff_seconds < base_backoff_seconds:
            raise ValueError("backoff bounds must satisfy 0 <= base_backoff_seconds <= max_backoff_seconds")
        self._max_total = max_total
        self._idle_ttl_seconds = idle_ttl_seconds
        self._base_backoff_seconds = base_backoff_seconds
        self._max_backoff_seconds = max_backoff_seconds
        self._clock = clock
        # Legacy spec-bound standby storage.
        self._idle: OrderedDict[str, WarmAcpHandle] = OrderedDict()
        self._priming: dict[str, asyncio.Task[None]] = {}
        self._failures: dict[str, tuple[int, float]] = {}
        self._generation = 0
        self._fp_generation: dict[str, int] = {}
        # Option-A blank-initialized process storage (FIFO/LRU oldest-first).
        self._initialized: list[WarmInitializedHandle] = []
        self._init_priming: dict[WarmProcessKey, asyncio.Task[None]] = {}
        self._init_recipes: dict[WarmProcessKey, _InitializedRecipe] = {}
        self._init_failures: dict[WarmProcessKey, tuple[int, float]] = {}
        self._init_key_generation: dict[WarmProcessKey, int] = {}
        self._direct_in_flight = 0
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()
        # Observability counters.
        self._hits = 0
        self._misses = 0
        self._primed = 0
        self._evicted = 0

    @property
    def max_total(self) -> int:
        return self._max_total

    @property
    def idle_ttl_seconds(self) -> float:
        return self._idle_ttl_seconds

    @property
    def size(self) -> int:
        return len(self._idle) + len(self._initialized)

    @property
    def initialized_size(self) -> int:
        return len(self._initialized)

    @property
    def pending_count(self) -> int:
        return (
            sum(1 for task in self._priming.values() if not task.done())
            + sum(1 for task in self._init_priming.values() if not task.done())
            + self._direct_in_flight
        )

    @property
    def hits(self) -> int:
        return self._hits

    @property
    def misses(self) -> int:
        return self._misses

    @property
    def primed(self) -> int:
        return self._primed

    @property
    def evicted(self) -> int:
        return self._evicted

    @property
    def in_flight(self) -> int:
        return self.pending_count

    def metrics(self) -> dict[str, int]:
        """Return a snapshot of warm pool counters for observability and diagnostics."""
        return {
            "hits": self._hits,
            "misses": self._misses,
            "primed": self._primed,
            "evicted": self._evicted,
            "in_flight": self.in_flight,
            "idle": self.size,
            "initialized_idle": self.initialized_size,
        }

    def backoff_until(self, fingerprint: str) -> float | None:
        """Return the monotonic retry timestamp if ``fingerprint`` is currently backed off."""
        entry = self._failures.get(fingerprint)
        if entry is None:
            return None
        _, retry_after = entry
        return retry_after if self._clock() < retry_after else None

    def initialized_backoff_until(self, key: WarmProcessKey) -> float | None:
        """Return the monotonic retry timestamp if Option-A ``key`` is currently backed off."""
        entry = self._init_failures.get(key)
        if entry is None:
            return None
        _, retry_after = entry
        return retry_after if self._clock() < retry_after else None

    def _record_failure(self, fingerprint: str) -> float:
        prev_count = self._failures.get(fingerprint, (0, 0.0))[0]
        count = prev_count + 1
        delay = min(self._max_backoff_seconds, self._base_backoff_seconds * (2 ** (count - 1)))
        self._failures[fingerprint] = (count, self._clock() + delay)
        return delay

    def _record_init_failure(self, key: WarmProcessKey) -> float:
        prev_count = self._init_failures.get(key, (0, 0.0))[0]
        count = prev_count + 1
        delay = min(self._max_backoff_seconds, self._base_backoff_seconds * (2 ** (count - 1)))
        self._init_failures[key] = (count, self._clock() + delay)
        return delay

    def _sweep_stale_locked(self, now: float) -> list[WarmAcpHandle | WarmInitializedHandle]:
        stale: list[WarmAcpHandle | WarmInitializedHandle] = []
        for existing_fp in list(self._idle):
            existing = self._idle[existing_fp]
            if not existing.is_alive() or existing.is_expired(now, self._idle_ttl_seconds):
                stale.append(self._idle.pop(existing_fp))
        kept_init: list[WarmInitializedHandle] = []
        for existing_init in self._initialized:
            if not existing_init.is_alive() or existing_init.is_expired(now, self._idle_ttl_seconds):
                stale.append(existing_init)
            else:
                kept_init.append(existing_init)
        self._initialized = kept_init
        return stale

    def _enforce_cap_locked(self, stale: list[WarmAcpHandle | WarmInitializedHandle]) -> None:
        while (len(self._idle) + len(self._initialized)) > self._max_total:
            if self._idle and self._initialized:
                oldest_fp, oldest_idle = next(iter(self._idle.items()))
                oldest_init = self._initialized[0]
                if oldest_idle.created_at <= oldest_init.created_at:
                    stale.append(self._idle.pop(oldest_fp))
                else:
                    stale.append(self._initialized.pop(0))
            elif self._initialized:
                stale.append(self._initialized.pop(0))
            elif self._idle:
                _, oldest = self._idle.popitem(last=False)
                stale.append(oldest)
            else:
                break

    # --- Option-A blank-initialized process pool ---

    async def _store_initialized_handle(
        self,
        key: WarmProcessKey,
        handle: WarmInitializedHandle,
        *,
        gen: int,
        key_gen: int,
    ) -> WarmInitializedHandle | None:
        if (
            self._max_total <= 0
            or gen != self._generation
            or key_gen != self._init_key_generation.get(key, 0)
        ):
            self._evicted += 1
            await _terminate_handle(handle)
            return None
        now = self._clock()
        if not handle.is_alive() or handle.is_expired(now, self._idle_ttl_seconds):
            self._evicted += 1
            await _terminate_handle(handle)
            self._record_init_failure(key)
            return None

        stale = self._sweep_stale_locked(now)
        self._initialized.append(handle)
        self._init_failures.pop(key, None)
        self._primed += 1
        self._enforce_cap_locked(stale)

        if stale:
            self._evicted += len(stale)
            await asyncio.gather(*(_terminate_handle(item) for item in stale), return_exceptions=True)
        return handle

    async def prime_initialized(
        self,
        key: WarmProcessKey,
        *,
        command: Sequence[str],
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        prepare: Callable[[], None] | None = None,
        label: str = "warm-acp-init",
        spawner: InitializedSpawner | None = None,
    ) -> WarmInitializedHandle | None:
        """Spawn a blank ACP process, run ONLY ``initialize``, and store it under ``key``."""
        self._init_recipes[key] = _InitializedRecipe(
            command=tuple(command),
            env=dict(env) if env is not None else None,
            cwd=cwd,
            prepare=prepare,
            label=label,
            spawner=spawner,
        )
        if self._max_total <= 0:
            return None

        gen = self._generation
        key_gen = self._init_key_generation.get(key, 0)
        self._direct_in_flight += 1
        handle: WarmInitializedHandle | None = None
        try:
            if spawner is not None:
                handle = await _invoke_spawner(spawner, key)
            else:
                handle = await spawn_initialized_handle(
                    key,
                    command=command,
                    env=env,
                    cwd=cwd,
                    prepare=prepare,
                    label=label,
                    clock=self._clock,
                )
            if handle is None:
                self._record_init_failure(key)
                return None
            handle.key = key
            stored = await self._store_initialized_handle(key, handle, gen=gen, key_gen=key_gen)
            handle = None
            return stored
        except asyncio.CancelledError:
            if handle is not None:
                await _terminate_handle(handle)
            raise
        except Exception:
            if handle is not None:
                await _terminate_handle(handle)
            self._record_init_failure(key)
            raise
        finally:
            self._direct_in_flight -= 1

    def prime_initialized_in_background(
        self,
        key: WarmProcessKey,
        *,
        command: Sequence[str] | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        prepare: Callable[[], None] | None = None,
        label: str = "warm-acp-init",
        spawner: InitializedSpawner | None = None,
        target_count: int = 1,
    ) -> asyncio.Task[None] | None:
        """Schedule one deduplicated non-blocking blank-initialized warm task for ``key``."""
        if command is not None or spawner is not None:
            self._init_recipes[key] = _InitializedRecipe(
                command=tuple(command or ()),
                env=dict(env) if env is not None else None,
                cwd=cwd,
                prepare=prepare,
                label=label,
                spawner=spawner,
            )
        recipe = self._init_recipes.get(key)
        if self._max_total <= 0 or recipe is None or target_count <= 0:
            return None

        now = self._clock()
        alive_for_key = sum(
            1
            for item in self._initialized
            if item.key == key and item.is_alive() and not item.is_expired(now, self._idle_ttl_seconds)
        )
        if alive_for_key >= min(target_count, self._max_total):
            return None

        existing_task = self._init_priming.get(key)
        if existing_task is not None and not existing_task.done():
            return existing_task

        if self.initialized_backoff_until(key) is not None:
            return None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("warm ACP pool skipped background initialized prime: no running event loop")
            return None

        gen = self._generation
        key_gen = self._init_key_generation.get(key, 0)

        async def _prime_init_worker() -> None:
            handle: WarmInitializedHandle | None = None
            try:
                if recipe.spawner is not None:
                    handle = await _invoke_spawner(recipe.spawner, key)
                else:
                    handle = await spawn_initialized_handle(
                        key,
                        command=recipe.command,
                        env=recipe.env,
                        cwd=recipe.cwd,
                        prepare=recipe.prepare,
                        label=recipe.label,
                        clock=self._clock,
                    )
                if handle is None:
                    self._record_init_failure(key)
                    return
                handle.key = key
                await self._store_initialized_handle(key, handle, gen=gen, key_gen=key_gen)
                handle = None
            except asyncio.CancelledError:
                if handle is not None:
                    await _terminate_handle(handle)
                raise
            except Exception as exc:
                if handle is not None:
                    await _terminate_handle(handle)
                delay = self._record_init_failure(key)
                logger.warning(
                    "warm ACP blank-init spawn failed for %s; backing off %.1fs: %s",
                    key.runtime_name,
                    delay,
                    exc,
                )
            finally:
                if self._init_priming.get(key) is task:
                    self._init_priming.pop(key, None)

        task = loop.create_task(_prime_init_worker(), name=f"warm-acp-init:{key.runtime_name}")
        self._init_priming[key] = task
        return task

    def _schedule_terminate(
        self,
        handles: Sequence[WarmAcpHandle | WarmInitializedHandle],
    ) -> asyncio.Task[None]:
        items = list(handles)

        async def _cleanup() -> None:
            await asyncio.gather(*(_terminate_handle(item) for item in items), return_exceptions=True)

        task = asyncio.get_running_loop().create_task(_cleanup(), name="warm-acp-cleanup")
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)
        return task

    async def adopt_initialized(
        self,
        key: WarmProcessKey,
        *,
        replenish: bool = True,
    ) -> WarmInitializedHandle | None:
        """Atomically pop one healthy blank-initialized handle for ``key`` and schedule replenishment."""
        if self._max_total <= 0:
            self._misses += 1
            return None

        now = self._clock()
        chosen: WarmInitializedHandle | None = None
        stale: list[WarmInitializedHandle] = []
        remaining: list[WarmInitializedHandle] = []

        # Single synchronous pass: atomic pop guarantees Option-A 1-process-per-session isolation.
        for item in self._initialized:
            if not item.is_alive() or item.is_expired(now, self._idle_ttl_seconds):
                stale.append(item)
                continue
            if chosen is None and item.key == key:
                chosen = item
                continue
            remaining.append(item)
        self._initialized = remaining

        if chosen is not None:
            self._hits += 1
            if replenish and key in self._init_recipes:
                self.prime_initialized_in_background(key)
        else:
            self._misses += 1

        if stale:
            self._evicted += len(stale)
            cleanup_task = self._schedule_terminate(stale)
            if chosen is None:
                await asyncio.shield(cleanup_task)

        return chosen

    async def invalidate_initialized(self, key: WarmProcessKey | None = None) -> int:
        """Cancel pending blank-init tasks and terminate idle blank handles (all or for one ``key``)."""
        if key is None:
            self._generation += 1
            self._init_failures.clear()
            tasks = list(self._init_priming.values())
            self._init_priming.clear()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            handles = list(self._initialized)
            self._initialized.clear()
            if handles:
                self._evicted += len(handles)
                await asyncio.gather(*(_terminate_handle(h) for h in handles), return_exceptions=True)
            if self._cleanup_tasks:
                await asyncio.gather(*list(self._cleanup_tasks), return_exceptions=True)
            return len(handles)

        self._init_key_generation[key] = self._init_key_generation.get(key, 0) + 1
        self._init_failures.pop(key, None)
        task = self._init_priming.pop(key, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        removed = [h for h in self._initialized if h.key == key]
        self._initialized = [h for h in self._initialized if h.key != key]
        if removed:
            self._evicted += len(removed)
            await asyncio.gather(*(_terminate_handle(h) for h in removed), return_exceptions=True)
        return len(removed)

    # --- Legacy spec-bound standby pool (preserved for backward compatibility) ---

    async def _store_handle(
        self,
        fingerprint: str,
        handle: WarmAcpHandle,
        *,
        gen: int,
        fp_gen: int,
    ) -> None:
        if (
            self._max_total <= 0
            or gen != self._generation
            or fp_gen != self._fp_generation.get(fingerprint, 0)
        ):
            self._evicted += 1
            await _terminate_handle(handle)
            return
        now = self._clock()
        if not handle.is_alive() or handle.is_expired(now, self._idle_ttl_seconds):
            self._evicted += 1
            await _terminate_handle(handle)
            self._record_failure(fingerprint)
            return

        # Evict any dead or expired entries before enforcing the global LRU cap.
        stale = self._sweep_stale_locked(now)

        replaced = self._idle.pop(fingerprint, None)
        if replaced is not None:
            stale.append(replaced)

        self._idle[fingerprint] = handle
        self._idle.move_to_end(fingerprint)
        self._failures.pop(fingerprint, None)
        self._primed += 1

        self._enforce_cap_locked(stale)

        if stale:
            self._evicted += len(stale)
            await asyncio.gather(*(_terminate_handle(item) for item in stale), return_exceptions=True)

    async def acquire(
        self,
        spec: AcpResidentSpec,
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        fingerprint: str | None = None,
        record_miss: bool = True,
    ) -> WarmAcpHandle | None:
        """Pop and return a healthy, unexpired warm handle matching ``spec``, or ``None``."""
        if self._max_total <= 0 or spec.session_id is not None:
            if record_miss:
                self._misses += 1
            return None
        fp = fingerprint if fingerprint is not None else await async_spec_fingerprint(spec, env=env, cwd=cwd)
        handle = self._idle.pop(fp, None)
        if handle is None:
            if record_miss:
                self._misses += 1
            return None
        now = self._clock()
        if not handle.is_alive() or handle.is_expired(now, self._idle_ttl_seconds):
            self._evicted += 1
            if record_miss:
                self._misses += 1
            await _terminate_handle(handle)
            return None
        self._hits += 1
        return handle

    def prime_in_background(
        self,
        spec: AcpResidentSpec,
        spawner: WarmSpawner,
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        fingerprint: str | None = None,
    ) -> asyncio.Task[None] | None:
        """Schedule one deduplicated non-blocking warm task for ``spec`` with failure backoff."""
        if self._max_total <= 0 or spec.session_id is not None:
            return None
        fp = fingerprint if fingerprint is not None else spec_fingerprint(spec, env=env, cwd=cwd)

        existing_handle = self._idle.get(fp)
        if (
            existing_handle is not None
            and existing_handle.is_alive()
            and not existing_handle.is_expired(self._clock(), self._idle_ttl_seconds)
        ):
            return None

        existing_task = self._priming.get(fp)
        if existing_task is not None and not existing_task.done():
            return existing_task

        if self.backoff_until(fp) is not None:
            return None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("warm ACP pool skipped background prime: no running event loop")
            return None

        gen = self._generation
        fp_gen = self._fp_generation.get(fp, 0)

        async def _prime_worker() -> None:
            handle: WarmAcpHandle | None = None
            try:
                handle = await _invoke_spawner(spawner, spec)
                if handle is None:
                    self._record_failure(fp)
                    return
                handle.fingerprint = fp
                await self._store_handle(fp, handle, gen=gen, fp_gen=fp_gen)
                handle = None
            except asyncio.CancelledError:
                if handle is not None:
                    await _terminate_handle(handle)
                raise
            except Exception as exc:
                if handle is not None:
                    await _terminate_handle(handle)
                delay = self._record_failure(fp)
                logger.warning(
                    "warm ACP standby spawn failed for %s (fp=%s); backing off %.1fs: %s",
                    spec.runtime_name,
                    fp[:12],
                    delay,
                    exc,
                )
            finally:
                if self._priming.get(fp) is task:
                    self._priming.pop(fp, None)

        task = loop.create_task(_prime_worker(), name=f"warm-acp:{fp[:12]}")
        self._priming[fp] = task
        return task

    async def invalidate(self, fingerprint: str | None = None) -> int:
        """Cancel pending warm tasks and terminate idle handles (all or for one fingerprint)."""
        if fingerprint is None:
            self._generation += 1
            self._failures.clear()
            self._init_failures.clear()
            tasks = [*self._priming.values(), *self._init_priming.values()]
            self._priming.clear()
            self._init_priming.clear()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            handles: list[WarmAcpHandle | WarmInitializedHandle] = [
                *self._idle.values(),
                *self._initialized,
            ]
            self._idle.clear()
            self._initialized.clear()
            if handles:
                self._evicted += len(handles)
                await asyncio.gather(*(_terminate_handle(h) for h in handles), return_exceptions=True)
            if self._cleanup_tasks:
                await asyncio.gather(*list(self._cleanup_tasks), return_exceptions=True)
            return len(handles)

        self._fp_generation[fingerprint] = self._fp_generation.get(fingerprint, 0) + 1
        self._failures.pop(fingerprint, None)
        task = self._priming.pop(fingerprint, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        handle = self._idle.pop(fingerprint, None)
        if handle is not None:
            self._evicted += 1
            await _terminate_handle(handle)
            return 1
        return 0

    async def close_all(self) -> int:
        """Cancel all pending warm tasks and terminate every idle warm subprocess tree."""
        return await self.invalidate(None)

    async def shutdown(self) -> int:
        """Gracefully shut down the pool, cancelling in-flight primes and terminating all idle processes."""
        return await self.close_all()


_default_pool: WarmAcpPool | None = None


def default_warm_pool() -> WarmAcpPool:
    """Return the process-wide default ``WarmAcpPool`` singleton."""
    global _default_pool
    if _default_pool is None:
        _default_pool = WarmAcpPool()
    return _default_pool


def schedule_initialized_prewarm(
    key: WarmProcessKey,
    *,
    command: Sequence[str],
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    prepare: Callable[[], None] | None = None,
    label: str | None = None,
    spawner: InitializedSpawner | None = None,
    pool: WarmAcpPool | None = None,
    target_count: int = 1,
) -> asyncio.Task[None] | None:
    """Schedule non-blocking Option-A blank prewarming for any ACP v1 runtime.

    Honors ``warm_pool_enabled()`` when no explicit ``pool`` is provided and
    runs only ``initialize`` (never ``session/new``) so the warmed process can
    be adopted atomically by any matching session of ``key.runtime_name``.
    """
    target_pool = pool if pool is not None else (default_warm_pool() if warm_pool_enabled() else None)
    if target_pool is None:
        return None
    return target_pool.prime_initialized_in_background(
        key,
        command=command,
        env=env,
        cwd=cwd,
        prepare=prepare,
        label=label or f"{key.runtime_name} (warm-init)",
        spawner=spawner,
        target_count=target_count,
    )


def prime_agy_blank_in_background(
    *,
    executable: str,
    gemini_dir: str | Path,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    account_key: str | None = None,
    permission_mode: str | None = None,
    platform_tools_only: bool = False,
    prepare: Callable[[], None] | None = None,
    pool: WarmAcpPool | None = None,
    target_count: int = 1,
) -> asyncio.Task[None] | None:
    """Schedule non-blocking Option-A blank prewarming of an ``agy acp`` process.

    Intended for server startup or eager background warming; honors
    ``warm_pool_enabled()`` when no explicit ``pool`` is provided and binds the
    key to ``gemini_dir`` so adopted processes always match session storage.
    """
    from .agy import ARGV_TAIL, NO_TOOLS_FLAGS, warm_process_key

    gdir_str = os.fspath(gemini_dir)
    argv = [
        executable,
        "acp",
        "--gemini-dir",
        gdir_str,
        "--log-file",
        os.path.join(gdir_str, "cli.log"),
        *(NO_TOOLS_FLAGS if platform_tools_only else ()),
        *ARGV_TAIL,
    ]
    key = warm_process_key(
        argv,
        env=env,
        account_key=account_key,
        permission_mode=permission_mode,
        gemini_dir=gdir_str,
    )
    return schedule_initialized_prewarm(
        key,
        command=argv,
        env=env,
        cwd=cwd,
        prepare=prepare,
        label="agy (warm-init)",
        pool=pool,
        target_count=target_count,
    )
