"""Host Credential Broker dual-listener proxy (UDS + Loopback HTTP).

Uses ``h11`` and ``httpx.AsyncClient(follow_redirects=False)`` for zero-buffering
streaming SSE forwarding, DNS-rebinding Host validation, SSRF protection, and
pre-first-byte 401/429 credential refresh and account rotation.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import h11
import httpx

from .leases import BrokerLease, LeaseStore, LeaseVerificationError
from .upstream import (
    SSRFBlockedError,
    UpstreamCredential,
    UpstreamCredentialResolver,
    build_upstream_target,
    inject_upstream_auth_headers,
    strip_inbound_auth_headers,
)

logger = logging.getLogger(__name__)

BROKER_DIR_REL = Path(".local") / "broker"
BROKER_SOCK_NAME = "broker.sock"
BROKER_META_NAME = "broker.json"
MAX_REQUEST_BODY_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_RENEWAL_LIFETIME_SECONDS = 4 * 3600
DEFAULT_FIRST_BYTE_TIMEOUT_S = 120.0
DEFAULT_STREAM_IDLE_TIMEOUT_S = 300.0
DEFAULT_WRITE_TIMEOUT_S = 30.0
DEFAULT_DISCONNECT_CHECK_INTERVAL_S = 0.05
_DISCONNECTED = object()
_ROUTE_PREFIX_RE = re.compile(r"^/r/(cbl_[0-9a-f]{12})(/.*)?$")
_RESP_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
})


def _prepare_broker_dir(broker_dir: Path) -> None:
    broker_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(broker_dir, 0o700)


def _write_meta_atomic(meta_path: Path, payload: dict[str, Any]) -> None:
    tmp_path = meta_path.parent / f".{meta_path.name}.{secrets.token_hex(4)}.tmp"
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, encoded)
    finally:
        os.close(fd)
    os.replace(tmp_path, meta_path)
    os.chmod(meta_path, 0o600)


def _unlink_if_exists(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _chmod_socket(sock_path: Path) -> None:
    os.chmod(sock_path, 0o600)


def _extract_token(headers: list[tuple[bytes, bytes]]) -> str | None:
    """Extract the broker session token from ``x-api-key`` or ``Authorization: Bearer``."""
    for key, value in headers:
        lower = key.lower()
        if lower == b"x-api-key":
            raw = value.decode("latin-1").strip()
            if raw:
                return raw
        elif lower == b"authorization":
            raw = value.decode("latin-1").strip()
            if raw.lower().startswith("bearer "):
                token = raw[7:].strip()
                if token:
                    return token
        elif lower == b"x-broker-token":
            raw = value.decode("latin-1").strip()
            if raw:
                return raw
    return None


def _extract_host_header(headers: list[tuple[bytes, bytes]]) -> str:
    for key, value in headers:
        if key.lower() == b"host":
            return value.decode("latin-1").strip().lower()
    return ""


def _valid_loopback_host(host_header: str, port: int) -> bool:
    """Validate that ``Host`` targets loopback only (DNS rebinding guard).

    Accepts ``127.0.0.1``, ``localhost``, ``[::1]``, and any of those with a
    valid TCP port ``1..65535`` so SSH reverse tunnels (which bind an ephemeral
    remote loopback port forwarding to ``self.port``) pass cleanly while any
    non-loopback hostname is rejected.
    """
    del port
    if not host_header:
        return False
    host = host_header.strip().lower()
    if host in ("127.0.0.1", "localhost", "[::1]"):
        return True
    if host.startswith("[::1]:"):
        port_part = host[6:]
    elif host.startswith("127.0.0.1:"):
        port_part = host[10:]
    elif host.startswith("localhost:"):
        port_part = host[10:]
    else:
        return False
    if not port_part.isdigit():
        return False
    port_num = int(port_part)
    return 1 <= port_num <= 65535


def _parse_route_target(raw_target: str) -> tuple[str | None, str]:
    """Split optional ``/r/<lease_id>`` prefix from ``raw_target`` (preserving query string)."""
    path_part, sep, query_part = raw_target.partition("?")
    match = _ROUTE_PREFIX_RE.match(path_part)
    if not match:
        return None, raw_target
    lease_id = match.group(1)
    rest = match.group(2) or "/"
    return lease_id, f"{rest}{sep}{query_part}" if sep else rest


class HostCredentialBrokerServer:
    """Host-side Credential Broker HTTP/UDS streaming proxy."""

    def __init__(
        self,
        runtime_root: str | Path,
        *,
        lease_store: LeaseStore | None = None,
        resolver: UpstreamCredentialResolver | None = None,
        listen_mode: str = "both",
        port: int = 0,
        uds_path: str | Path | None = None,
        allow_loopback_upstream: bool = False,
        connect_timeout_s: float = 10.0,
        read_timeout_s: float | None = None,
        first_byte_timeout_s: float | None = None,
        stream_idle_timeout_s: float | None = None,
        write_timeout_s: float = DEFAULT_WRITE_TIMEOUT_S,
        disconnect_check_interval_s: float = DEFAULT_DISCONNECT_CHECK_INTERVAL_S,
    ) -> None:
        self.runtime_root = Path(runtime_root)
        self.broker_dir = self.runtime_root / BROKER_DIR_REL
        self.lease_store = lease_store or LeaseStore()
        self.resolver = resolver or UpstreamCredentialResolver()
        self.listen_mode = listen_mode
        self.port = int(port)
        self._explicit_uds_path = Path(uds_path) if uds_path is not None else None
        self.uds_path: Path | None = None
        self.allow_loopback_upstream = allow_loopback_upstream
        self.connect_timeout_s = connect_timeout_s
        self.read_timeout_s = read_timeout_s
        self.first_byte_timeout_s = (
            float(first_byte_timeout_s)
            if first_byte_timeout_s is not None
            else (float(read_timeout_s) if read_timeout_s is not None else DEFAULT_FIRST_BYTE_TIMEOUT_S)
        )
        self.stream_idle_timeout_s = (
            float(stream_idle_timeout_s)
            if stream_idle_timeout_s is not None
            else (float(read_timeout_s) if read_timeout_s is not None else DEFAULT_STREAM_IDLE_TIMEOUT_S)
        )
        self.write_timeout_s = max(0.01, float(write_timeout_s))
        self.disconnect_check_interval_s = max(0.01, float(disconnect_check_interval_s))
        self._degraded_reason: str | None = None

        self._tcp_server: asyncio.Server | None = None
        self._uds_server: asyncio.Server | None = None
        self._client: httpx.AsyncClient | None = None
        self._handlers: set[asyncio.Task[None]] = set()
        self._renewal_tasks: dict[str, asyncio.Task[None]] = {}
        self._started = False
        self._stats: dict[str, int] = {
            "requests_total": 0,
            "requests_proxied": 0,
            "requests_rejected": 0,
            "oauth_refreshes": 0,
            "account_rotations": 0,
            "ssrf_blocked": 0,
        }

    @property
    def running(self) -> bool:
        return self._started

    @property
    def loopback_url(self) -> str | None:
        if self._tcp_server is None or self.port <= 0:
            return None
        return f"http://127.0.0.1:{self.port}"

    @property
    def stats(self) -> dict[str, int]:
        return dict(self._stats)

    def status_snapshot(self) -> dict[str, Any]:
        snapshot: dict[str, Any] = {
            "running": self._started,
            "listen_mode": self.listen_mode,
            "loopback_url": self.loopback_url,
            "uds_path": str(self.uds_path) if self.uds_path is not None else None,
            "active_leases": self.lease_store.active_count(),
            "stats": self.stats,
        }
        if self._degraded_reason:
            snapshot["degraded_reason"] = self._degraded_reason
        return snapshot

    async def start(self) -> dict[str, Any]:
        """Start configured UDS and/or Loopback HTTP listeners."""
        if self._started:
            return self.status_snapshot()
        self._degraded_reason = None
        await asyncio.to_thread(_prepare_broker_dir, self.broker_dir)
        effective_httpx_read = (
            self.read_timeout_s
            if self.read_timeout_s is not None
            else max(self.first_byte_timeout_s, self.stream_idle_timeout_s)
        )
        self._client = httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(
                effective_httpx_read,
                connect=self.connect_timeout_s,
                write=60.0,
                pool=10.0,
            ),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        )
        self._client.headers.clear()

        try:
            if self.listen_mode in ("both", "loopback"):
                self._tcp_server = await asyncio.start_server(
                    lambda r, w: self._spawn_handler(r, w, is_uds=False),
                    "127.0.0.1",
                    self.port,
                )
                sock = self._tcp_server.sockets[0]
                self.port = int(sock.getsockname()[1])

            if self.listen_mode in ("both", "uds"):
                target_sock = self._explicit_uds_path or (self.broker_dir / BROKER_SOCK_NAME)
                await asyncio.to_thread(_unlink_if_exists, target_sock)
                if len(str(target_sock).encode("utf-8")) <= 100:
                    await asyncio.to_thread(_prepare_broker_dir, target_sock.parent)
                    self._uds_server = await asyncio.start_unix_server(
                        lambda r, w: self._spawn_handler(r, w, is_uds=True),
                        path=str(target_sock),
                    )
                    await asyncio.to_thread(_chmod_socket, target_sock)
                    self.uds_path = target_sock
                else:
                    msg = f"socket path exceeds AF_UNIX length limit (100 bytes): {target_sock}"
                    if self.listen_mode == "uds":
                        raise OSError(f"Cannot start UDS-only credential broker: {msg}")
                    self._degraded_reason = msg
                    logger.warning("Skipping UDS listener because %s", msg)

            if self._tcp_server is None and self._uds_server is None:
                raise RuntimeError(
                    f"Credential broker failed to bind any listener for listen_mode={self.listen_mode!r}"
                )

            meta = {
                "pid": os.getpid(),
                "listen_mode": self.listen_mode,
                "port": self.port if self._tcp_server is not None else None,
                "loopback_url": self.loopback_url,
                "uds_path": str(self.uds_path) if self.uds_path is not None else None,
            }
            await asyncio.to_thread(_write_meta_atomic, self.broker_dir / BROKER_META_NAME, meta)
            self._started = True
        except BaseException:
            await self.close()
            raise
        return self.status_snapshot()

    async def close(self, grace_s: float = 5.0) -> None:
        """Stop listeners, cancel in-flight handlers after grace, settle owned leases, and clean up socket file."""
        self._started = False
        renewal_tasks = self.stop_all_lease_renewals()
        if renewal_tasks:
            await asyncio.gather(*renewal_tasks, return_exceptions=True)
        if self._tcp_server is not None:
            self._tcp_server.close()
            self._tcp_server = None
        if self._uds_server is not None:
            self._uds_server.close()
            self._uds_server = None
        if self._handlers:
            done, pending = await asyncio.wait(self._handlers, timeout=grace_s)
            del done
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        try:
            await self.lease_store.revoke_all_active(reason="broker_shutdown")
        except Exception:
            logger.warning("credential_broker: failed to settle active leases on close", exc_info=True)
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        if self.uds_path is not None:
            await asyncio.to_thread(_unlink_if_exists, self.uds_path)
            self.uds_path = None
        await asyncio.to_thread(_unlink_if_exists, self.broker_dir / BROKER_META_NAME)

    def start_lease_renewal(
        self,
        lease_id: str,
        *,
        ttl_seconds: int,
        max_lifetime_seconds: float | None = None,
        is_alive: Callable[[], bool] | None = None,
        renew_interval_seconds: float | None = None,
    ) -> asyncio.Task[None] | None:
        """Start a bounded background renewal loop for an active lease.

        Extends ``expires_at`` periodically while the lease remains active,
        ``is_alive`` (when provided) returns True, and total lifetime stays
        below ``max_lifetime_seconds``. Cancelled automatically on
        ``stop_lease_renewal`` or ``close()``.
        """
        self.stop_lease_renewal(lease_id)
        if not self._started:
            return None
        ttl = max(1, int(ttl_seconds))
        interval = (
            max(0.05, float(renew_interval_seconds))
            if renew_interval_seconds is not None
            else max(0.05, float(ttl) * 0.5)
        )
        cap = (
            float(max_lifetime_seconds)
            if max_lifetime_seconds is not None
            else max(float(ttl) * 4.0, float(DEFAULT_MAX_RENEWAL_LIFETIME_SECONDS))
        )
        if cap <= 0:
            return None

        async def _loop() -> None:
            next_sleep = interval
            retry_sleep = min(5.0, max(0.05, interval * 0.25))
            while self._started:
                await asyncio.sleep(next_sleep)
                if not self._started:
                    return
                lease = self.lease_store.get_lease(lease_id)
                if lease is None or lease.state != "active":
                    return
                if is_alive is not None:
                    try:
                        if not is_alive():
                            return
                    except Exception:
                        return
                now = datetime.now(timezone.utc)
                if now >= lease.expires_at:
                    return
                max_expires_at = lease.issued_at + timedelta(seconds=cap)
                if now >= max_expires_at:
                    return
                try:
                    renewed = await self.lease_store.renew_lease(
                        lease_id,
                        extend_seconds=ttl,
                        max_expires_at=max_expires_at,
                        now=now,
                    )
                except Exception:
                    logger.warning(
                        "credential_broker: transient failure renewing lease %s; retrying within TTL",
                        lease_id,
                        exc_info=True,
                    )
                    next_sleep = retry_sleep
                    continue
                if renewed is None:
                    return
                next_sleep = interval

        task = asyncio.create_task(_loop(), name=f"broker-lease-renew-{lease_id}")
        self._renewal_tasks[lease_id] = task

        def _cleanup(done_task: asyncio.Task[None]) -> None:
            if self._renewal_tasks.get(lease_id) is done_task:
                self._renewal_tasks.pop(lease_id, None)

        task.add_done_callback(_cleanup)
        return task

    def stop_lease_renewal(self, lease_id: str) -> None:
        """Cancel any active background renewal task for ``lease_id``."""
        task = self._renewal_tasks.pop(lease_id, None)
        if task is not None and not task.done():
            task.cancel()

    def stop_all_lease_renewals(self) -> list[asyncio.Task[None]]:
        """Cancel all active background lease renewal tasks and return them."""
        tasks = list(self._renewal_tasks.values())
        self._renewal_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        return tasks

    def _spawn_handler(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        is_uds: bool,
    ) -> None:
        task = asyncio.create_task(self._handle_connection(reader, writer, is_uds=is_uds))
        self._handlers.add(task)
        task.add_done_callback(self._handlers.discard)

    async def _send_json_error(
        self,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        status_code: int,
        error_code: str,
        message: str,
    ) -> None:
        body = json.dumps(
            {"error": {"code": error_code, "message": message}},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"connection", b"close"),
            (b"cache-control", b"no-store"),
        ]
        writer.write(conn.send(h11.Response(status_code=status_code, headers=headers)))
        writer.write(conn.send(h11.Data(data=body)))
        writer.write(conn.send(h11.EndOfMessage()))
        async with asyncio.timeout(self.write_timeout_s):
            await writer.drain()

    async def _drain_with_timeout(self, writer: asyncio.StreamWriter) -> None:
        async with asyncio.timeout(self.write_timeout_s):
            await writer.drain()

    async def _watch_downstream_disconnect(
        self,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader | None,
    ) -> None:
        """Return as soon as the downstream client closes the connection."""
        reader_task: asyncio.Task[bytes] | None = None
        if reader is not None:
            reader_task = asyncio.create_task(reader.read(1))
        try:
            while True:
                if writer.is_closing():
                    return
                if reader_task is not None and reader_task.done():
                    return
                if reader_task is not None:
                    done, _ = await asyncio.wait(
                        {reader_task},
                        timeout=self.disconnect_check_interval_s,
                    )
                    if done:
                        return
                else:
                    await asyncio.sleep(self.disconnect_check_interval_s)
        finally:
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reader_task

    async def _await_upstream_or_disconnect(
        self,
        awaitable: Any,
        *,
        timeout_s: float,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader | None,
    ) -> Any:
        """Await an upstream operation while enforcing an idle deadline and downstream disconnect abort."""
        if writer.is_closing():
            if asyncio.iscoroutine(awaitable):
                awaitable.close()
            return _DISCONNECTED
        op_task = asyncio.ensure_future(awaitable)
        disconnect_task = asyncio.create_task(self._watch_downstream_disconnect(writer, reader))
        try:
            done, _ = await asyncio.wait(
                {op_task, disconnect_task},
                timeout=timeout_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if op_task in done:
                return op_task.result()
            if disconnect_task in done:
                op_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await op_task
                return _DISCONNECTED
            op_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await op_task
            raise TimeoutError(f"upstream stream timed out after {timeout_s}s")
        finally:
            if not disconnect_task.done():
                disconnect_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await disconnect_task

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        is_uds: bool,
    ) -> None:
        conn = h11.Connection(h11.SERVER)
        try:
            req_event: h11.Request | None = None
            body_chunks: list[bytes] = []
            body_size = 0
            while True:
                event = conn.next_event()
                if event is h11.NEED_DATA:
                    try:
                        async with asyncio.timeout(30.0):
                            data = await reader.read(65536)
                    except TimeoutError:
                        return
                    if not data:
                        return
                    conn.receive_data(data)
                    continue
                if isinstance(event, h11.Request):
                    req_event = event
                elif isinstance(event, h11.Data):
                    body_size += len(event.data)
                    if body_size > MAX_REQUEST_BODY_BYTES:
                        self._stats["requests_rejected"] += 1
                        await self._send_json_error(
                            conn, writer, 413, "request_too_large", "Request body exceeds broker limit"
                        )
                        return
                    body_chunks.append(bytes(event.data))
                elif isinstance(event, h11.EndOfMessage):
                    break
                elif isinstance(event, h11.ConnectionClosed):
                    return

            if req_event is None:
                return

            self._stats["requests_total"] += 1
            method = req_event.method.decode("ascii", errors="replace").upper()
            raw_target = req_event.target.decode("latin-1")
            req_headers = [(bytes(k), bytes(v)) for k, v in req_event.headers]
            host_header = _extract_host_header(req_headers)

            # DNS rebinding guard on Loopback TCP connections.
            if not is_uds and not _valid_loopback_host(host_header, self.port):
                self._stats["requests_rejected"] += 1
                await self.lease_store.record_audit(
                    "rejected_scope_violation",
                    detail={"reason": "invalid_host_header", "host": host_header[:128]},
                )
                await self._send_json_error(
                    conn, writer, 403, "broker_host_rejected", "Disallowed Host header for loopback broker"
                )
                return

            # Health probe endpoint (never returns secrets or lease tokens).
            if method == "GET" and raw_target.split("?", 1)[0] == "/healthz":
                payload = json.dumps(
                    {"ok": True, "active_leases": self.lease_store.active_count()},
                    ensure_ascii=False,
                ).encode("utf-8")
                writer.write(
                    conn.send(
                        h11.Response(
                            status_code=200,
                            headers=[
                                (b"content-type", b"application/json"),
                                (b"content-length", str(len(payload)).encode("ascii")),
                                (b"connection", b"close"),
                                (b"cache-control", b"no-store"),
                            ],
                        )
                    )
                )
                writer.write(conn.send(h11.Data(data=payload)))
                writer.write(conn.send(h11.EndOfMessage()))
                await writer.drain()
                return

            route_lease_id, upstream_path = _parse_route_target(raw_target)
            token = _extract_token(req_headers)
            try:
                lease = await self.lease_store.verify_request(
                    token,
                    path=upstream_path,
                    route_lease_id=route_lease_id,
                )
            except LeaseVerificationError as exc:
                self._stats["requests_rejected"] += 1
                await self._send_json_error(conn, writer, exc.status_code, exc.error_code, exc.message)
                return

            try:
                target_url = build_upstream_target(
                    lease.upstream_base_url,
                    upstream_path,
                    allowed_host=lease.allowed_upstream_host,
                    allow_loopback=self.allow_loopback_upstream or lease.allow_loopback_upstream,
                )
            except SSRFBlockedError as exc:
                self._stats["requests_rejected"] += 1
                self._stats["ssrf_blocked"] += 1
                await self.lease_store.record_audit(
                    "rejected_ssrf_blocked",
                    lease_id=lease.lease_id,
                    run_id=lease.run_id,
                    provider_id=lease.provider_id,
                    detail={"reason": exc.reason},
                )
                await self._send_json_error(conn, writer, 403, "broker_ssrf_blocked", exc.detail)
                return

            credential = await self.resolver.resolve(lease)
            if credential is None:
                self._stats["requests_rejected"] += 1
                await self._send_json_error(
                    conn,
                    writer,
                    503,
                    "broker_credential_unavailable",
                    "Host credential is unavailable for this lease",
                )
                return

            cleaned_headers = strip_inbound_auth_headers(req_headers)
            body = b"".join(body_chunks)
            await self._proxy_with_retry(
                conn=conn,
                writer=writer,
                reader=reader,
                lease=lease,
                method=method,
                target_url=target_url,
                cleaned_headers=cleaned_headers,
                body=body,
                credential=credential,
            )
        except (ConnectionResetError, BrokenPipeError, h11.RemoteProtocolError):
            pass
        except Exception:
            logger.debug("Credential broker connection handler error", exc_info=True)
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _proxy_with_retry(
        self,
        *,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        lease: BrokerLease,
        method: str,
        target_url: str,
        cleaned_headers: list[tuple[bytes, bytes]],
        body: bytes,
        credential: UpstreamCredential,
        reader: asyncio.StreamReader | None = None,
    ) -> None:
        assert self._client is not None
        active_cred = credential
        retried = False

        while True:
            out_headers = inject_upstream_auth_headers(
                cleaned_headers,
                runtime_type=lease.runtime_type,
                protocol=lease.protocol,
                credential=active_cred,
                upstream_base_url=lease.upstream_base_url,
            )
            stream_cm = self._client.stream(
                method,
                target_url,
                headers=out_headers,
                content=body,
            )
            upstream_resp = None
            headers_sent = False
            try:
                entered = await self._await_upstream_or_disconnect(
                    stream_cm.__aenter__(),
                    timeout_s=self.first_byte_timeout_s,
                    writer=writer,
                    reader=reader,
                )
                if entered is _DISCONNECTED:
                    return
                upstream_resp = entered
                try:
                    status = upstream_resp.status_code

                    # Block any upstream 3xx redirect (prevents SSRF redirect chains).
                    if 300 <= status < 400 and "location" in upstream_resp.headers:
                        self._stats["requests_rejected"] += 1
                        self._stats["ssrf_blocked"] += 1
                        await self.lease_store.record_audit(
                            "rejected_ssrf_blocked",
                            lease_id=lease.lease_id,
                            run_id=lease.run_id,
                            provider_id=lease.provider_id,
                            detail={"reason": "upstream_redirect_blocked", "status": status},
                        )
                        await self._send_json_error(
                            conn,
                            writer,
                            403,
                            "broker_ssrf_blocked",
                            "Upstream HTTP redirects are blocked by the credential broker",
                        )
                        return

                    # Pre-first-byte 401 OAuth refresh retry (once).
                    if status == 401 and not retried and active_cred.auth_kind == "oauth":
                        refreshed = await self.resolver.refresh_on_unauthorized(lease, active_cred)
                        if refreshed is not None:
                            retried = True
                            active_cred = refreshed
                            self._stats["oauth_refreshes"] += 1
                            await self.lease_store.record_audit(
                                "oauth_refreshed",
                                lease_id=lease.lease_id,
                                run_id=lease.run_id,
                                provider_id=lease.provider_id,
                                detail={"account_id": refreshed.account_id or ""},
                            )
                            continue

                    # Pre-first-byte 429 multi-account pool rotation retry (once).
                    if status == 429 and not retried:
                        rotated = await self.resolver.rotate_on_rate_limit(lease, active_cred)
                        if rotated is not None:
                            retried = True
                            active_cred = rotated
                            self._stats["account_rotations"] += 1
                            await self.lease_store.record_audit(
                                "account_rotated",
                                lease_id=lease.lease_id,
                                run_id=lease.run_id,
                                provider_id=lease.provider_id,
                                detail={"account_id": rotated.account_id or ""},
                            )
                            continue

                    # Stream response headers & raw body chunks with zero buffering.
                    self._stats["requests_proxied"] += 1
                    await self.lease_store.record_usage(lease)

                    resp_headers: list[tuple[bytes, bytes]] = []
                    has_content_type_sse = False
                    for raw_k, raw_v in upstream_resp.headers.raw:
                        lower_k = raw_k.decode("latin-1").lower()
                        if lower_k in _RESP_HOP_HEADERS or lower_k == "content-length":
                            continue
                        if lower_k == "content-type" and b"text/event-stream" in raw_v.lower():
                            has_content_type_sse = True
                        resp_headers.append((raw_k, raw_v))
                    resp_headers.append((b"transfer-encoding", b"chunked"))
                    resp_headers.append((b"x-accel-buffering", b"no"))
                    if has_content_type_sse:
                        resp_headers.append((b"cache-control", b"no-cache"))
                    resp_headers.append((b"connection", b"close"))

                    writer.write(conn.send(h11.Response(status_code=status, headers=resp_headers)))
                    headers_sent = True
                    await self._drain_with_timeout(writer)

                    chunk_iter = upstream_resp.aiter_raw(chunk_size=None).__aiter__()
                    while True:
                        try:
                            chunk = await self._await_upstream_or_disconnect(
                                chunk_iter.__anext__(),
                                timeout_s=self.stream_idle_timeout_s,
                                writer=writer,
                                reader=reader,
                            )
                        except StopAsyncIteration:
                            break
                        if chunk is _DISCONNECTED:
                            return
                        if not chunk:
                            continue
                        if writer.is_closing():
                            return
                        writer.write(conn.send(h11.Data(data=chunk)))
                        await self._drain_with_timeout(writer)

                    writer.write(conn.send(h11.EndOfMessage()))
                    await self._drain_with_timeout(writer)
                    return
                finally:
                    await stream_cm.__aexit__(None, None, None)
            except TimeoutError:
                if not headers_sent:
                    self._stats["requests_rejected"] += 1
                    with contextlib.suppress(Exception):
                        await self._send_json_error(
                            conn,
                            writer,
                            504,
                            "broker_upstream_timeout",
                            "Upstream response timed out",
                        )
                return
            except httpx.HTTPError as exc:
                if not headers_sent:
                    self._stats["requests_rejected"] += 1
                    with contextlib.suppress(Exception):
                        await self._send_json_error(
                            conn,
                            writer,
                            502,
                            "broker_upstream_error",
                            f"Upstream request failed: {type(exc).__name__}",
                        )
                return
