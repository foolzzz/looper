"""Bounded warm-standby pool for pre-initialized ACP v1 stdio resident processes.

A warm standby process completes subprocess launch, ``initialize``, ``session/new``,
and optional ``session/set_model`` off the critical path so the first turn of a
fresh session can adopt the ready handle in milliseconds and immediately dispatch
``session/prompt``.

Design invariants:
- Strictly keyed by ``spec_fingerprint(spec)`` (no hardcoded models or runtimes;
  RFC 0001 compliant).
- At most ``1`` idle handle per ``spec_fingerprint``, bounded globally by an LRU
  cap (default ``max_total=2``) and an idle TTL (default ``600.0`` seconds).
- Only fresh sessions (no saved session id, no resume arguments) may adopt a
  warm handle.
- Evicted, expired, dead, invalidated, or shut-down handles always terminate
  their full subprocess tree via ``proc_tree.end``.
- Background priming is deduplicated per fingerprint and applies bounded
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
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import proc_tree
from .per_turn import stderr_tail

if TYPE_CHECKING:
    from .acp_resident import AcpResidentSpec

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
INIT_TIMEOUT_SEC = 30.0
SETUP_TIMEOUT_SEC = 60.0

DEFAULT_MAX_TOTAL = 2
DEFAULT_IDLE_TTL_SEC = 600.0
DEFAULT_BASE_BACKOFF_SEC = 5.0
DEFAULT_MAX_BACKOFF_SEC = 300.0

WARM_POOL_ENV = "LOOPER_ACP_WARM_POOL"
_FALSEY_ENV = frozenset({"0", "false", "off", "no", ""})

WarmSpawner = Callable[..., Awaitable["WarmAcpHandle | None"]]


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
    can_add_directories: bool = False
    requests_sent: int = 0
    stderr_task: asyncio.Task[str] | None = None
    label: str = "warm-acp"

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
) -> None:
    """Terminate a warm subprocess tree and cancel its stderr reader cleanly."""
    if process is not None:
        with contextlib.suppress(Exception):
            await proc_tree.end(process, label=label)
    if stderr_task is not None:
        if not stderr_task.done():
            stderr_task.cancel()
        with contextlib.suppress(BaseException):
            await stderr_task


async def _terminate_handle(handle: WarmAcpHandle) -> None:
    await _terminate_resources(handle.process, handle.stderr_task, label=handle.label)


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

        capabilities = init.get("agentCapabilities")
        sessions = capabilities.get("sessionCapabilities") if isinstance(capabilities, Mapping) else None
        can_load = bool(
            isinstance(capabilities, Mapping)
            and (capabilities.get("loadSession") or (isinstance(sessions, Mapping) and "load" in sessions))
        )
        can_add_directories = isinstance(sessions, Mapping) and "additionalDirectories" in sessions
        if spec.directories and spec.require_additional_dirs and not can_add_directories:
            raise RuntimeError(f"warm {spec.runtime_name} does not support additionalDirectories")

        req_id += 1
        new_params: dict[str, Any] = {
            "cwd": effective_cwd,
            "mcpServers": [dict(server) for server in spec.mcp_servers],
        }
        if spec.directories and can_add_directories:
            new_params["additionalDirectories"] = list(spec.directories)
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

        handle = WarmAcpHandle(
            process=process,
            session_id=session_id,
            fingerprint=fp,
            created_at=clock(),
            can_load=can_load,
            can_add_directories=can_add_directories,
            requests_sent=req_id,
            stderr_task=stderr_task,
            label=label,
        )
        process = None
        stderr_task = None
        return handle
    except BaseException:
        await _terminate_resources(process, stderr_task, label=label)
        raise


def _invoke_spawner(spawner: WarmSpawner, spec: AcpResidentSpec) -> Awaitable[WarmAcpHandle | None]:
    """Call ``spawner(spec)`` when it accepts a positional parameter, else ``spawner()``."""
    try:
        params = list(inspect.signature(spawner).parameters.values())
    except (TypeError, ValueError):
        return spawner(spec)
    accepts_positional = any(
        p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
        for p in params
    )
    return spawner(spec) if accepts_positional else spawner()


class WarmAcpPool:
    """Bounded LRU pool of pre-warmed ACP v1 resident session handles."""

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
        self._idle: OrderedDict[str, WarmAcpHandle] = OrderedDict()
        self._priming: dict[str, asyncio.Task[None]] = {}
        self._failures: dict[str, tuple[int, float]] = {}
        self._generation = 0
        self._fp_generation: dict[str, int] = {}

    @property
    def max_total(self) -> int:
        return self._max_total

    @property
    def idle_ttl_seconds(self) -> float:
        return self._idle_ttl_seconds

    @property
    def size(self) -> int:
        return len(self._idle)

    @property
    def pending_count(self) -> int:
        return sum(1 for task in self._priming.values() if not task.done())

    def backoff_until(self, fingerprint: str) -> float | None:
        """Return the monotonic retry timestamp if ``fingerprint`` is currently backed off."""
        entry = self._failures.get(fingerprint)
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
            await _terminate_handle(handle)
            return
        now = self._clock()
        if not handle.is_alive() or handle.is_expired(now, self._idle_ttl_seconds):
            await _terminate_handle(handle)
            self._record_failure(fingerprint)
            return

        # Evict any dead or expired entries before enforcing the global LRU cap.
        stale: list[WarmAcpHandle] = []
        for existing_fp in list(self._idle):
            existing = self._idle[existing_fp]
            if not existing.is_alive() or existing.is_expired(now, self._idle_ttl_seconds):
                stale.append(self._idle.pop(existing_fp))

        replaced = self._idle.pop(fingerprint, None)
        if replaced is not None:
            stale.append(replaced)

        self._idle[fingerprint] = handle
        self._idle.move_to_end(fingerprint)
        self._failures.pop(fingerprint, None)

        while len(self._idle) > self._max_total:
            _, oldest = self._idle.popitem(last=False)
            stale.append(oldest)

        if stale:
            await asyncio.gather(*(_terminate_handle(item) for item in stale), return_exceptions=True)

    async def acquire(
        self,
        spec: AcpResidentSpec,
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        fingerprint: str | None = None,
    ) -> WarmAcpHandle | None:
        """Pop and return a healthy, unexpired warm handle matching ``spec``, or ``None``."""
        if self._max_total <= 0 or spec.session_id is not None:
            return None
        fp = fingerprint if fingerprint is not None else await async_spec_fingerprint(spec, env=env, cwd=cwd)
        handle = self._idle.pop(fp, None)
        if handle is None:
            return None
        now = self._clock()
        if not handle.is_alive() or handle.is_expired(now, self._idle_ttl_seconds):
            await _terminate_handle(handle)
            return None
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
            tasks = list(self._priming.values())
            self._priming.clear()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            handles = list(self._idle.values())
            self._idle.clear()
            if handles:
                await asyncio.gather(*(_terminate_handle(h) for h in handles), return_exceptions=True)
            return len(handles)

        self._fp_generation[fingerprint] = self._fp_generation.get(fingerprint, 0) + 1
        self._failures.pop(fingerprint, None)
        task = self._priming.pop(fingerprint, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        handle = self._idle.pop(fingerprint, None)
        if handle is not None:
            await _terminate_handle(handle)
            return 1
        return 0

    async def close_all(self) -> int:
        """Cancel all pending warm tasks and terminate every idle warm subprocess tree."""
        return await self.invalidate(None)


_default_pool: WarmAcpPool | None = None


def default_warm_pool() -> WarmAcpPool:
    """Return the process-wide default ``WarmAcpPool`` singleton."""
    global _default_pool
    if _default_pool is None:
        _default_pool = WarmAcpPool()
    return _default_pool
