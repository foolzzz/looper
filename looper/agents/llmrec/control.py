"""Control-plane ownership of the independently running request recorder."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import ssl
import sys
import threading
import time
from urllib.parse import parse_qsl, urlsplit

import httpx

import looper
from looper import child_env
from . import (LOG_FILE, OWNER_FILE, OwnerMode, PROXY_ENV, TLS_ENV, ROUTES_DIR, ROUTE_FORMAT, ROUTE_ID, STATE_FILE, LlmrecRoute, LlmrecSkip,
               RouteFile, RouteKind, SkipReason, boot_argv, check_process_identity, code_sha256, process_alive)
_DEFAULT_PROCESS_ALIVE = process_alive
from .. import proc_tree
from ..held_file import HeldFile, Unusable
from ..keeper import read_json, read_json_off_loop, write_json

logger = logging.getLogger(__name__)
_control: ProxyControl | None = None
_code_hash: str | None = None
_code_hash_lock = threading.Lock()
_STATE_MAX_BYTES = 1 << 20  # Larger than any proxy state; a bigger file takes the ordinary read.
_SECRET_MARKERS = ("token", "secret", "key", "auth", "cookie")
# Stable explanations for run metadata and the recording viewer.
NOT_COVERED_DETAILS = {
    ("codex", "api_key"): "codex picks request details from the endpoint URL; "
                          "recording through the proxy would change its requests",
    **{(runtime, auth): f"{runtime} picks request details from the endpoint URL; "
                        "recording through the proxy would change its requests"
       for runtime in ("omp", "pi", "dsh") for auth in ("oauth", "api_key")},
    ("cursor-agent", "oauth"): "Cursor's servers make the model requests",
    ("coco", "oauth"): "TRAE's servers make the model requests",
    **{(runtime, auth): "TTADK manages its own provider"
       for runtime in ("ttadk-claude-code", "ttadk-codex", "ttadk-cursor-agent", "ttadk-coco")
       for auth in ("oauth", "api_key")},
}


def install(control: ProxyControl | None) -> None:
    global _control
    _control = control


def controller() -> ProxyControl | None:
    return _control


def config_sha256(code: str, dsn: str) -> str:
    return hashlib.sha256((code + "\0" + dsn).encode()).hexdigest()


def _load_code_hash() -> str:
    global _code_hash
    # Controllers share the server process's startup fingerprint, even across loops.
    with _code_hash_lock:
        if _code_hash is None:
            _code_hash = code_sha256()
        return _code_hash


async def _server_code_hash() -> str:
    # at_start warms this before serving; standalone controllers also stay off the loop.
    return _code_hash if _code_hash is not None else await asyncio.to_thread(_load_code_hash)


_verify_context: ssl.SSLContext | None = None
_verify_lock = threading.Lock()


def _load_verify_context() -> ssl.SSLContext:
    global _verify_context
    # Same store as AsyncClient(trust_env=False): certifi, not SSL_CERT_FILE.
    with _verify_lock:
        if _verify_context is None:
            _verify_context = httpx.create_ssl_context(trust_env=False)
        return _verify_context


async def _health_verify_context() -> ssl.SSLContext:
    if _verify_context is not None:
        return _verify_context
    return await asyncio.to_thread(_load_verify_context)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _bypass(launch, *, agent_id, task_id):
    logger.warning("Model request recording bypassed for %s: %s", agent_id, SkipReason.PROXY_UNAVAILABLE.value)
    if task_id:
        from looper.db import activity

        try:
            await activity.insert_activity(task_id=task_id, worker=agent_id, kind="error", category=activity.ActivityCategory.PROGRESS,
                summary="Model requests of this run are not recorded: the recording proxy was unavailable.")
        except Exception:
            logger.debug("could not insert request recording bypass activity")
    return replace(launch, llmrec=LlmrecSkip(SkipReason.PROXY_UNAVAILABLE))


async def _gateway_unavailable(launch, *, agent_id, task_id):
    logger.warning("Local gateway unavailable for %s", agent_id)
    if task_id:
        from looper.db import activity

        try:
            await activity.insert_activity(task_id=task_id, worker=agent_id, kind="error", category=activity.ActivityCategory.PROGRESS,
                summary="This run cannot start: the local gateway is unavailable.")
        except Exception:
            logger.debug("could not insert gateway failure activity")
    # Exception text can contain endpoints or credentials; keep the launch diagnostic bounded and safe.
    return replace(launch, llmrec=LlmrecSkip(SkipReason.GATEWAY_UNAVAILABLE,
                                           "local proxy startup or route setup failed"))


class ProxyControl:
    def release_state_file(self) -> None:
        """Release the held state-file descriptor (throwaway instances call this when done)."""
        self._state_file.close()

    def __init__(self, runtime_root, dsn, *, enabled, include_oauth=False):
        self.runtime_root = Path(runtime_root)
        self._state_file = HeldFile(self.runtime_root / STATE_FILE, limit=_STATE_MAX_BYTES)
        self._state_parsed: tuple[bytes, dict | None] | None = None
        self.dsn = dsn
        self.enabled = enabled
        self.include_oauth = include_oauth
        self.gateway_enabled = False
        self.gateway_port = None
        self._outdated = False
        self._identity_error: str | None = None
        self._health_cache = None
        self._failed_health = None
        self._health_at = 0.0
        self._start_lock = asyncio.Lock()
        self._start_attempted = False
        self._children: dict[int, asyncio.subprocess.Process] = {}
        self._owner = None
        self._closed = False
        self._resident: dict[str, RouteFile] = {}
        # Queued turns belong to this controller; keep old proxies' route files compatible.
        self._pending_record_ids: dict[str, int] = {}

    async def _claim_owner(self) -> None:
        if self._owner is None:
            started = await asyncio.to_thread(proc_tree._start_time, os.getpid())
            if not started:
                raise RuntimeError("cannot identify request recording owner")
            self._owner = {"mode": OwnerMode.OWNED, "pid": os.getpid(), "start_time": started,
                           "token": secrets.token_urlsafe(16)}
        path = self.runtime_root / OWNER_FILE
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_json(path, self._owner)

    # Exceeds the proxy's graceful drain + sink flush + watchdog budget (43s)
    # so normal replacements do not SIGKILL in-flight capture flushes.
    DEFAULT_STOP_GRACE_S = 45.0

    async def close(self, *, handover=False, grace_s=DEFAULT_STOP_GRACE_S) -> None:
        """Stop owned proxies, or explicitly leave their endpoint for a planned upgrade."""
        async with self._start_lock:
            if self._closed:
                return
            owner = await read_json_off_loop(self.runtime_root / OWNER_FILE)
            if owner and (not self._owner or owner.get("token") != self._owner["token"]):
                return  # A replacement controller has already adopted the endpoint.
            if handover and self._owner:
                write_json(self.runtime_root / OWNER_FILE, {**self._owner, "mode": OwnerMode.HANDOVER})
                logger.info("request recording proxy left running for planned handover")
                return
            state = await self._read_state()
            if state and self._owner:
                await self._stop(state, grace_s=grace_s)
            # A startup failure may leave a child that has not published proxy.json.
            for pid, child in list(self._children.items()):
                if child.returncode is None:
                    try:
                        child.terminate()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(child.wait(), grace_s)
                    logger.info("request recording proxy stopped pid=%s", pid)
                except asyncio.TimeoutError:
                    try:
                        child.kill()
                    except ProcessLookupError:
                        pass
                    await asyncio.wait_for(child.wait(), 5)
                    logger.warning("request recording proxy killed after shutdown timeout pid=%s", pid)
                self._children.pop(pid, None)
            self._closed = True

    def _state_json(self) -> dict | None:
        """The proxy state file as ``read_json`` reads it. A held descriptor re-reads the whole file on every call
        (a status poll must not pay for an open), and the parse is reused only for identical bytes."""
        try:
            data = self._state_file.read()
        except Unusable:
            return read_json(self.runtime_root / STATE_FILE)
        if data is None:
            return None
        cached = self._state_parsed
        if cached is not None and cached[0] == data:
            return None if cached[1] is None else dict(cached[1])
        try:
            value = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeError):
            value = None
        value = value if isinstance(value, dict) else None
        self._state_parsed = (data, value)
        return None if value is None else dict(value)

    def _state(self) -> dict | None:
        state = self._state_json()
        if (not state or type(state.get("pid")) is not int or state["pid"] <= 0
                or not isinstance(state.get("start_time"), str) or not state["start_time"]
                or type(state.get("port")) is not int or not 0 < state["port"] < 65536
                or not isinstance(state.get("instance"), str)):
            return None
        return state

    async def _read_state(self) -> dict | None:
        # Periodic ticks and status polls read this file; a slow disk must not stall the loop.
        return await asyncio.to_thread(self._state)

    def _unlink_state_if_same(self, state) -> bool:
        current = self._state()
        if current is None or all(current[key] == state[key] for key in ("instance", "pid", "start_time")):
            (self.runtime_root / STATE_FILE).unlink(missing_ok=True)
            return True
        return False

    def _check_identity(self, pid: int, start_time: str) -> tuple[bool | None, str | None]:
        if process_alive is _DEFAULT_PROCESS_ALIVE:
            return check_process_identity(pid, start_time)
        alive = process_alive(pid, start_time)
        return (alive, "process identity could not be checked" if alive is None else None)

    async def _running(self, state) -> bool | None:
        if not state:
            self._identity_error = None
            return False
        child = self._children.get(state["pid"])
        if child is not None and child.returncode is not None:
            self._identity_error = None
            return False
        alive, reason = await asyncio.to_thread(self._check_identity, state["pid"], state["start_time"])
        if alive is None:
            reason = reason or "process identity could not be checked"
            if reason != self._identity_error:
                logger.warning("request recording proxy process identity could not be checked for pid=%s: %s",
                               state["pid"], reason)
            self._identity_error = reason
            return None
        self._identity_error = None
        return alive

    async def _health(self, *, cached=False) -> dict | None:
        # Status polls never probe processes or HTTP, even when the periodic tick is late.
        if cached:
            return self._health_cache if time.monotonic() - self._health_at < 15 else None
        result = None
        state = await self._read_state()
        if self._failed_health and (not state or any(
                self._failed_health.get(key) != state[key] for key in ("instance", "pid"))):
            self._failed_health = None
        if await self._running(state) is True:
            try:
                verify = await _health_verify_context()
                async with httpx.AsyncClient(trust_env=False, timeout=2, verify=verify) as client:
                    response = await client.get(f"http://127.0.0.1:{state['port']}/llmrec/health")
                    if response.status_code not in (200, 503):
                        response.raise_for_status()
                    data = response.json()
                    if (isinstance(data, dict) and data.get("instance") == state["instance"]
                            and data.get("pid") == state["pid"]):
                        if response.status_code == 503:
                            self._failed_health = data
                        elif response.status_code == 200:
                            result = data
                            self._failed_health = None
            except (httpx.HTTPError, ValueError):
                pass
        self._health_cache, self._health_at = result, time.monotonic()
        if result is not None:
            self._outdated = (result.get("code_sha256") != await _server_code_hash()
                              or result.get("route_format") != ROUTE_FORMAT
                              or result.get("features", {}).get("translate", 0) < 1)
        return result

    def _has_active_routes(self) -> bool:
        return any(route and not route.ended_at for route in (
            RouteFile.read(path, allow_legacy=True) for path in (self.runtime_root / ROUTES_DIR).glob("*.json")))

    async def _owns_process(self, state) -> bool:
        current = await self._read_state()
        return bool(current and all(current[key] == state[key] for key in ("instance", "pid", "start_time"))
                    and await self._running(state))

    async def _stop(self, state, *, grace_s=DEFAULT_STOP_GRACE_S, preserve_state=False) -> None:
        running = await self._running(state)
        if running and not await self._owns_process(state):
            return
        if running:
            try:
                os.kill(state["pid"], signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + grace_s
            while await self._running(state) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            if await self._running(state):
                # Recheck state and process birth time before escalating: the
                # port or PID may now belong to a different instance.
                if await self._owns_process(state):
                    try:
                        os.kill(state["pid"], signal.SIGKILL)
                        logger.warning("request recording proxy killed after shutdown timeout pid=%s", state["pid"])
                    except ProcessLookupError:
                        pass
                deadline = time.monotonic() + 5
                while await self._running(state) and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                if await self._running(state):
                    logger.error("request recording proxy did not stop pid=%s", state["pid"])
                    raise TimeoutError("request recording proxy did not stop")
            logger.info("request recording proxy stopped pid=%s", state["pid"])
        child = self._children.pop(state["pid"], None)
        if child is not None:
            await asyncio.wait_for(child.wait(), 5)
        # Read, compare and unlink in one thread call: an await between them would let a
        # concurrent _start publish a new state file that this unlink then deletes.
        if not preserve_state and await asyncio.to_thread(self._unlink_state_if_same, state):
            self._start_attempted = False
        self._health_cache, self._health_at = None, 0.0
        if not preserve_state:
            self._failed_health = None

    async def _start(self, *, port=None, startup_timeout_s=3) -> bool:
        async with self._start_lock:
            if self._closed:
                return False
            await self._claim_owner()
            if port is None and self.gateway_enabled:
                port = self.gateway_port
            if await self._health():
                if not self._outdated:
                    current = await self._read_state()
                    return port is None or bool(current and current["port"] == port)
                # Kept agents still use this process, including idle resident routes.
                # Defer replacement until every route has ended; never advertise it as ready.
                if self._has_active_routes():
                    return False
                state = await self._read_state()
                port = port if port is not None else state["port"]
                await self._stop(state)
            self._start_attempted = True
            previous = await self._read_state()
            port = port if port is not None else previous["port"] if previous else 0
            if previous and self._failed_health and all(
                    self._failed_health.get(key) == previous[key] for key in ("instance", "pid")):
                # Keep the pinned port and failure counters until a replacement
                # publishes its state, including when its first boot fails.
                await self._stop(previous, grace_s=2, preserve_state=True)
                if await self._health():
                    return not (self.gateway_enabled and self._outdated)
            log = self.runtime_root / LOG_FILE
            log.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                process = await asyncio.create_subprocess_exec(
                    *boot_argv(sys.executable, Path(looper.__file__).resolve().parent.parent, self.runtime_root, port),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=descriptor,
                    # TLS overrides belong to routes; truststore also reads process-level OpenSSL overrides.
                    start_new_session=True, env={k: v for k, v in child_env.inherited().items() if k not in TLS_ENV})
            finally:
                os.close(descriptor)
            self._children[process.pid] = process
            try:
                process.stdin.write((self.dsn + "\n").encode())
                await process.stdin.drain()
                process.stdin.close()
                await process.stdin.wait_closed()
            except (BrokenPipeError, ConnectionResetError):
                pass
            deadline = time.monotonic() + startup_timeout_s
            while time.monotonic() < deadline:
                state = await self._read_state()
                if state and state["pid"] == process.pid and await self._health():
                    return not (self.gateway_enabled and self._outdated)
                if process.returncode is not None:
                    self._children.pop(process.pid, None)
                    # A concurrent controller may have won the lock.
                    return bool(await self._health()) and not (self.gateway_enabled and self._outdated)
                await asyncio.sleep(0.05)
            return False

    async def at_start(self, kept_record_ids) -> None:
        current = await _server_code_hash()
        from looper.db import system_settings
        from .gateway import GatewayConfig, GatewayKey

        await self._claim_owner()
        values = await system_settings.get_settings(["gateway.enabled", "gateway.port"])
        self.gateway_enabled = values.get("gateway.enabled") == "true"
        self.gateway_port = int(values["gateway.port"]) if values.get("gateway.port") else None
        if self.gateway_enabled and not GatewayKey(self.runtime_root).exists():
            GatewayKey(self.runtime_root).rotate()
        GatewayConfig(self.runtime_root).write(enabled=self.gateway_enabled, record=self.enabled)
        needed = self.enabled or self.gateway_enabled
        kept = set(kept_record_ids)
        state = await self._read_state()
        health = await self._health()
        if health and self.gateway_enabled and self.gateway_port is not None and state["port"] != self.gateway_port:
            # An endpoint never silently moves to a different port. Active routes retain the old proxy.
            if not kept:
                await self._stop(state)
                await self._start(port=self.gateway_port)
                health = await self._health()
                state = await self._read_state()
        if health:
            mismatch = (state.get("code_sha256") != current
                        or health.get("code_sha256") != current
                        or state.get("config_sha256") != config_sha256(current, self.dsn))
            if not kept and (not needed or mismatch):
                port = state["port"]
                await self._stop(state)
                if needed:
                    # Preserve the port through replacement without a stale process identity.
                    await self._start(port=(self.gateway_port or port) if self.gateway_enabled else port)
        elif needed:
            await self._start()
        state = await self._read_state()
        if self.gateway_enabled and self.gateway_port is None and state and await self._health():
            self.gateway_port = state["port"]
            await system_settings.put_settings({"gateway.port": str(self.gateway_port)})
        for path in (self.runtime_root / ROUTES_DIR).glob("*.json"):
            route = RouteFile.read(path, allow_legacy=True)
            if route and route.record_id not in kept:
                replace(route, last_record_id=route.record_id if route.record_id is not None else route.last_record_id,
                        record_id=None,
                        ended_at=route.ended_at or _now()).write(path)

    async def tick(self) -> None:
        # The 5s check stats the state file even when recording is idle.
        state_file = self.runtime_root / STATE_FILE
        if self.gateway_enabled or await asyncio.to_thread(state_file.exists):
            health = await self._health()
            if not health or self._outdated:
                await self._start()

    async def set_enabled(self, enabled, *, include_oauth=None) -> None:
        self.enabled = enabled
        if include_oauth is not None:
            self.include_oauth = include_oauth
        from .gateway import GatewayConfig

        GatewayConfig(self.runtime_root).write(enabled=self.gateway_enabled, record=self.enabled)
        if enabled or self.gateway_enabled:
            try:
                await self._start()
            except (OSError, ValueError):
                logger.warning("could not start request recording proxy")

    async def set_gateway(self, enabled, *, port=None):
        from looper.db import system_settings
        from .gateway import GatewayConfig, GatewayKey

        if type(enabled) is not bool or port is not None and (type(port) is not int or not 0 < port < 65536):
            raise ValueError("gateway port must be an integer from 1 to 65535")
        state = await self._read_state()
        selected = port if port is not None else self.gateway_port
        if enabled and selected is None and state and await self._health():
            # Pin the existing endpoint even when kept routes defer its upgrade.
            selected = state["port"]
        if enabled and state and selected is not None and selected != state["port"] and await self._health():
            if self._has_active_routes():
                raise ValueError("gateway port cannot change while agent routes are active")
            await self._stop(state)
        self.gateway_enabled = enabled
        self.gateway_port = selected
        if enabled and not GatewayKey(self.runtime_root).exists():
            GatewayKey(self.runtime_root).rotate()
        await system_settings.put_settings({"gateway.enabled": str(enabled).lower(),
            **({"gateway.port": str(selected)} if selected is not None else {})})
        GatewayConfig(self.runtime_root).write(enabled=enabled, record=self.enabled)
        if enabled:
            try:
                ready = await self._start()
            except (OSError, ValueError):
                ready = False
            state = await self._read_state()
            if ready and selected is None and state:
                self.gateway_port = state["port"]
                await system_settings.put_settings({"gateway.port": str(self.gateway_port)})

    async def status(self, *, cached: bool = False) -> dict:
        health = await self._health(cached=cached)
        state = await self._read_state()
        counters = health or self._failed_health or {}
        proxy_state = (
            "outdated" if health and self._outdated else
            "running" if health else
            "unknown" if state and self._identity_error else
            "unavailable" if self.enabled or self.gateway_enabled or state or self._start_attempted else
            "stopped"
        )
        proxy = {
            "state": proxy_state,
            "port": state["port"] if state else None, "pid": state["pid"] if state else None,
            **{name: int(counters.get(name, 0)) for name in ("requests", "recorded", "gaps", "dropped", "skipped", "write_errors")},
            "gap_reasons": counters.get("gap_reasons", {}),
        }
        if proxy_state == "unknown" and self._identity_error:
            proxy["reason"] = self._identity_error
        return {"enabled": self.enabled, "include_oauth": self.include_oauth, "proxy": proxy,
            "translate": counters.get("translate", {}),
            "auth_failures": counters.get("auth_failures", 0), "alias_usage": counters.get("alias_usage", {})}

    async def attach(self, launch, *, agent_id, task_id, step_id=None, reuse=False, cwd=None):
        from ..runtimes import AuthKind, Launcher

        from .gateway import translated

        if translated(launch):
            return await self._attach_translated(launch, agent_id=agent_id, task_id=task_id,
                                                 step_id=step_id, reuse=reuse, cwd=cwd)
        if not self.enabled:
            return launch
        provider = launch.profile.provider
        runtime_type = launch.profile.runtime.type
        upstream = launch.runtime.llmrec_upstream(launch)
        if upstream is None:
            coverage_type = f"ttadk-{runtime_type}" if launch.profile.runtime.launcher is Launcher.TTADK else runtime_type
            detail = NOT_COVERED_DETAILS.get((coverage_type, provider.auth.value),
                                             f"{runtime_type} has no model endpoint override")
            return replace(launch, llmrec=LlmrecSkip(SkipReason.NOT_COVERED, detail))
        if (provider.auth == AuthKind.OAUTH
                and launch.profile.runtime.launcher is not Launcher.TTADK
                and not self.include_oauth):
            return launch
        try:
            url = urlsplit(upstream)
            credentials = url.username is not None or url.password is not None or any(
                any(marker in name.lower() for marker in _SECRET_MARKERS)
                for name, _ in parse_qsl(url.query, keep_blank_values=True))
        except ValueError:
            credentials = True
        if credentials:
            return replace(launch, llmrec=LlmrecSkip(SkipReason.CREDENTIALS_IN_URL))
        if not await self._health(cached=not reuse):
            try:
                ready = await self._start()
            except (OSError, ValueError):
                ready = False
            if not ready:
                return await _bypass(launch, agent_id=agent_id, task_id=task_id)
        if self._outdated:
            return replace(launch, llmrec=LlmrecSkip(SkipReason.PROXY_OUTDATED))
        state = await self._read_state()
        if state is None:
            return await _bypass(launch, agent_id=agent_id, task_id=task_id)
        env = replace(launch, llmrec=None).environment()
        proxy_env = {name: value for name, value in env.items() if name in PROXY_ENV}
        # The proxy has its own cwd; relative trust paths belong
        # to the agent process that would have loaded them.
        tls_env = {name: os.path.realpath(os.path.join(cwd or os.getcwd(), value)) if value else value
                   for name, value in env.items() if name in TLS_ENV}
        previous = self._resident.get(agent_id) if reuse else None
        if previous is not None:
            path = self.runtime_root / ROUTES_DIR / f"{previous.id}.json"
            previous = RouteFile.read(path)
            if previous is not None and not previous.ended_at and (
                    previous.upstream, previous.runtime_type, previous.provider_id, previous.model,
                    previous.kind, previous.dialect, previous.models
            ) == (upstream, runtime_type, provider.id, launch.model, RouteKind.RECORD, None, None):
                if (previous.proxy_env, previous.tls_env) != (proxy_env, tls_env):
                    replace(previous, proxy_env=proxy_env, tls_env=tls_env).write(path)
                return replace(launch, llmrec=LlmrecRoute(
                    previous.id, f"http://127.0.0.1:{state['port']}/r/{previous.id}", upstream))
            if previous is not None:
                replace(previous, ended_at=previous.ended_at or _now()).write(path)
        identifier = secrets.token_urlsafe(16)
        resolved = getattr(launch.profile, "resolved_model", None)
        protocol = resolved.model.protocol.value if resolved else next(iter(provider.protocols)).value
        route = RouteFile(format=ROUTE_FORMAT, id=identifier, upstream=upstream, protocol=protocol,
                          runtime_type=runtime_type, provider_id=provider.id, model=launch.model,
                          agent_id=agent_id, task_id=task_id, step_id=step_id,
                          role=getattr(launch.role, "value", launch.role), created_at=_now(),
                          record_id=None, last_record_id=None, ended_at=None,
                          proxy_env=proxy_env, tls_env=tls_env)
        route.write(self.runtime_root / ROUTES_DIR / f"{identifier}.json")
        if reuse:
            self._resident[agent_id] = route
        port = state["port"]
        return replace(launch, llmrec=LlmrecRoute(identifier, f"http://127.0.0.1:{port}/r/{identifier}", upstream))

    async def _attach_translated(self, launch, *, agent_id, task_id, step_id=None, reuse=False, cwd=None):
        from .gateway import dialect_for

        upstream = launch.runtime.llmrec_upstream(launch)
        try:
            url = urlsplit(upstream)
            credentials = url.username is not None or url.password is not None or any(
                any(marker in name.lower() for marker in _SECRET_MARKERS)
                for name, _ in parse_qsl(url.query, keep_blank_values=True))
        except ValueError:
            credentials = True
        if credentials:
            return replace(launch, llmrec=LlmrecSkip(SkipReason.CREDENTIALS_IN_URL))
        health = await self._health(cached=not reuse)
        if not health:
            # Translation requires this proxy; allow its cold boot beyond the best-effort recorder budget.
            if not await self._start(startup_timeout_s=15):
                return await _gateway_unavailable(launch, agent_id=agent_id, task_id=task_id)
            health = await self._health()
        if not health:
            return await _gateway_unavailable(launch, agent_id=agent_id, task_id=task_id)
        if (self._outdated or health.get("route_format") != ROUTE_FORMAT
                or health.get("features", {}).get("translate", 0) < 1):
            return replace(launch, llmrec=LlmrecSkip(SkipReason.PROXY_OUTDATED))
        state = await self._read_state()
        if state is None:
            return await _gateway_unavailable(launch, agent_id=agent_id, task_id=task_id)
        provider = launch.profile.provider
        binding = launch.runtime.bind_provider(provider, launch.model, launch.effort)
        env = {**child_env.inherited(), **dict(launch.env), **dict(binding.env)}
        proxy_env = {name: value for name, value in env.items() if name in PROXY_ENV}
        tls_env = {name: os.path.realpath(os.path.join(cwd or os.getcwd(), value)) if value else value
                   for name, value in env.items() if name in TLS_ENV}
        dialect = dialect_for(launch)
        background = provider.catalog_model(launch.model).background_model
        # Claude Code consumes context suffixes itself; upstream API names never carry them.
        models = {}
        for name in (launch.model, background):
            if name:
                api_name = launch.runtime.api_model(name)
                models[name] = api_name
                models[api_name] = api_name
        runtime_type = launch.profile.runtime.type
        previous = self._resident.get(agent_id) if reuse else None
        if previous is not None:
            path = self.runtime_root / ROUTES_DIR / f"{previous.id}.json"
            previous = RouteFile.read(path)
            if previous is not None and not previous.ended_at and (
                    previous.upstream, previous.runtime_type, previous.provider_id, previous.model,
                    previous.kind, previous.dialect, previous.models
            ) == (upstream, runtime_type, provider.id, launch.model, RouteKind.TRANSLATE, dialect, models):
                if (previous.proxy_env, previous.tls_env, previous.record) != (proxy_env, tls_env, self.enabled):
                    replace(previous, proxy_env=proxy_env, tls_env=tls_env, record=self.enabled).write(path)
                return replace(launch, llmrec=LlmrecRoute(previous.id,
                    f"http://127.0.0.1:{state['port']}/r/{previous.id}", upstream,
                    kind=RouteKind.TRANSLATE, record=self.enabled, local_token=previous.local_token))
            if previous is not None:
                replace(previous, ended_at=previous.ended_at or _now()).write(path)
        identifier = secrets.token_urlsafe(16)
        route = RouteFile(id=identifier, upstream=upstream, protocol="openai-chat", api="openai-chat",
                          kind=RouteKind.TRANSLATE, record=self.enabled, dialect=dialect, models=models,
                          local_token=secrets.token_urlsafe(32),
                          runtime_type=runtime_type, provider_id=provider.id, model=launch.model,
                          agent_id=agent_id, task_id=task_id, step_id=step_id,
                          role=getattr(launch.role, "value", launch.role), created_at=_now(),
                          proxy_env=proxy_env, tls_env=tls_env)
        route.write(self.runtime_root / ROUTES_DIR / f"{identifier}.json")
        if reuse:
            self._resident[agent_id] = route
        return replace(launch, llmrec=LlmrecRoute(identifier,
            f"http://127.0.0.1:{state['port']}/r/{identifier}", upstream,
            kind=RouteKind.TRANSLATE, record=self.enabled, local_token=route.local_token))

    def bind(self, route_id, record_id):
        if not ROUTE_ID.fullmatch(route_id):
            raise ValueError("invalid request recording route")
        path = self.runtime_root / ROUTES_DIR / f"{route_id}.json"
        route = RouteFile.read(path, allow_legacy=True)
        if route is None:
            raise ValueError("request recording route is missing")
        if route.record_id is not None:
            if route.record_id != record_id:
                self._pending_record_ids[route_id] = record_id
            return
        # A replaced resident route may still serve its final handoff turn.
        updated = replace(route, record_id=record_id)
        updated.write(path)
        if self._resident.get(route.agent_id) and self._resident[route.agent_id].id == route_id:
            self._resident[route.agent_id] = updated

    def release(self, record_id, *, end_route):
        for path in (self.runtime_root / ROUTES_DIR).glob("*.json"):
            route = RouteFile.read(path, allow_legacy=True)
            if route and route.record_id == record_id:
                pending = self._pending_record_ids.get(route.id)
                replace(route, last_record_id=record_id, record_id=None if end_route else pending,
                        ended_at=(_now() if end_route else route.ended_at)).write(path)
                self._pending_record_ids.pop(route.id, None)
            elif route and self._pending_record_ids.get(route.id) == record_id:
                self._pending_record_ids.pop(route.id)

    def retarget_upstream(self, route_id: str, upstream: str) -> bool:
        """Atomically update a recording route's upstream URL (e.g. to chain through Credential Broker)."""
        if not ROUTE_ID.fullmatch(route_id):
            return False
        path = self.runtime_root / ROUTES_DIR / f"{route_id}.json"
        route = RouteFile.read(path)
        if route is None or route.kind != RouteKind.RECORD:
            return False
        updated = replace(route, upstream=upstream)
        updated.write(path)
        if self._resident.get(route.agent_id) and self._resident[route.agent_id].id == route_id:
            self._resident[route.agent_id] = updated
        return True

    def end_route(self, route_id: str) -> bool:
        """Mark a recording route as ended (used when a long-lived session stops)."""
        if not ROUTE_ID.fullmatch(route_id):
            return False
        path = self.runtime_root / ROUTES_DIR / f"{route_id}.json"
        route = RouteFile.read(path, allow_legacy=True)
        if route is None:
            return False
        replace(route, record_id=None, ended_at=route.ended_at or _now()).write(path)
        self._pending_record_ids.pop(route_id, None)
        if self._resident.get(route.agent_id) and self._resident[route.agent_id].id == route_id:
            self._resident.pop(route.agent_id, None)
        return True

    async def cache_reported(self, route_id: str, record_id: int) -> bool | None:
        """Proxy evidence for this run; unavailable or evicted evidence stays unknown."""
        state = await self._read_state()
        if state is None:
            return None
        try:
            verify = await _health_verify_context()
            async with httpx.AsyncClient(trust_env=False, timeout=2, verify=verify) as client:
                response = await client.get(
                    f"http://127.0.0.1:{state['port']}/llmrec/cache-usage/{route_id}/{record_id}")
                response.raise_for_status()
                data = response.json()
                if isinstance(data, dict) and data.get('instance') == state['instance']:
                    reported = data.get('cache_reported')
                    return reported if isinstance(reported, bool) else None
        except (httpx.HTTPError, ValueError):
            logger.warning('could not read translated run cache usage')
        return None


async def attach(launch, **kwargs):
    from ..profile_registry import RegistryError
    from ..runtimes import RuntimeUnsupported

    if _control is None:
        return launch
    try:
        return await _control.attach(launch, **kwargs)
    except RegistryError as exc:
        raise RuntimeUnsupported(str(exc)) from None
    except RuntimeUnsupported:
        raise
    except (OSError, ValueError):
        from .gateway import translated

        if translated(launch):
            return await _gateway_unavailable(launch, agent_id=kwargs["agent_id"], task_id=kwargs["task_id"])
        return await _bypass(launch, agent_id=kwargs["agent_id"], task_id=kwargs["task_id"])


def bind(route_id, record_id):
    if _control is not None:
        try:
            _control.bind(route_id, record_id)
        except (OSError, ValueError):
            logger.warning("could not bind request recording route")


def release(record_id, *, end_route):
    if _control is not None:
        try:
            _control.release(record_id, end_route=end_route)
        except (OSError, ValueError):
            logger.warning("could not release request recording route")


def retarget_upstream(route_id: str, upstream: str) -> bool:
    if _control is None:
        return False
    try:
        return _control.retarget_upstream(route_id, upstream)
    except (OSError, ValueError):
        logger.warning("could not retarget request recording route")
        return False


def end_route(route_id: str) -> bool:
    if _control is None:
        return False
    try:
        return _control.end_route(route_id)
    except (OSError, ValueError):
        logger.warning("could not end request recording route")
        return False
