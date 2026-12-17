"""Single-port HTTP/1.1 + WebSocket relay server (``looper relay serve``).

Serves both the control plane (``Host == relay.<domain>``) and the data plane
(``Host == <slug>.<domain>``) on one TCP listener using ``asyncio``, ``h11`` and
``websockets`` Sans-I/O ``ServerProtocol`` — zero extra third-party dependencies,
zero-buffered SSE streaming, backpressure windowing, and immediate client disconnect
cancellation.
"""

from __future__ import annotations

import asyncio
import contextlib
import http
import ipaddress
import json
import logging
import math
import signal
import ssl
import time
import urllib.parse
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import h11
import websockets.datastructures
import websockets.frames
import websockets.http11
import websockets.protocol
import websockets.server

from .protocol import (
    DATA_KIND_REQ_BODY,
    DATA_KIND_RES_BODY,
    DEFAULT_MAX_BODY_BYTES,
    DEFAULT_MAX_STREAMS_PER_TUNNEL,
    DEFAULT_STREAM_WINDOW_BYTES,
    HEADER_RELAY_GENERATION,
    HEADER_RELAY_TOKEN,
    MAX_DATA_CHUNK_BYTES,
    WS_CLOSE_PROTOCOL_ERROR,
    WS_CLOSE_REVOKED,
    WS_CLOSE_SUPERSEDED,
    DataFrame,
    ProtocolError,
    decode_control,
    decode_data_frame,
    decode_http_envelope,
    encode_control,
    encode_data_frame,
    encode_http_control_envelope,
    encode_http_data_envelope,
    hash_secret,
    is_valid_slug,
    make_hello,
    make_req_end,
    make_req_head,
    make_stream_cancel,
    make_stream_window,
    normalize_base_path,
    normalize_endpoint_path,
    sanitize_request_headers,
    sanitize_response_headers,
    validate_slug,
)
from .state import (
    InvalidJoinSecretError,
    ReadOnlyStateError,
    RelayStateError,
    RelayStateStore,
    SlugTakenError,
)

logger = logging.getLogger(__name__)

MAX_HEADER_BLOCK_BYTES = 64 * 1024
MAX_ENROLL_BODY_BYTES = 16 * 1024
_RATE_LIMIT_MAX_KEYS = 4096


def is_loopback_host(host: str) -> bool:
    """True when ``host`` is ``localhost`` or a loopback IP address."""
    candidate = (host or "").strip().lower().strip("[]")
    if candidate == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(candidate.partition("%")[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return addr.is_loopback


def is_private_or_loopback_ip(host: str | None) -> bool:
    """True when ``host`` is loopback, RFC1918/ULA private, CGNAT, or link-local."""
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host.strip().strip("[]").partition("%")[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return bool(addr.is_loopback or addr.is_private or addr.is_link_local)


def parse_host_header(authority: str) -> str:
    """Extract normalized lowercase hostname (without port or trailing dot) from a Host header."""
    raw = (authority or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(f"//{raw}")
    return (parsed.hostname or "").lower().rstrip(".")


def _rightmost_forwarded_proto(headers_lower: dict[str, str]) -> str | None:
    xfp = headers_lower.get("x-forwarded-proto")
    if xfp:
        parts = [p.strip().lower() for p in xfp.split(",") if p.strip()]
        if parts:
            return parts[-1]
    forwarded = headers_lower.get("forwarded")
    if forwarded:
        for item in reversed(forwarded.split(",")):
            for part in item.split(";"):
                name, _, value = part.strip().partition("=")
                if name.lower() == "proto":
                    cleaned = value.strip().strip('"').lower()
                    if cleaned:
                        return cleaned
    return None


def _extract_relay_token(headers_lower: Mapping[str, str]) -> str:
    """Extract the Looper relay tunnel token from ``X-Looper-Relay-Token`` or ``Authorization: Bearer``."""
    direct = (headers_lower.get(HEADER_RELAY_TOKEN) or "").strip()
    if direct:
        return direct
    auth_header = headers_lower.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return ""


def _extract_client_ip(headers_lower: dict[str, str], peer_ip: str, *, trust_proxy_headers: bool) -> str:
    if trust_proxy_headers:
        xff = headers_lower.get("x-forwarded-for", "")
        if xff:
            for item in reversed(xff.split(",")):
                candidate = item.strip()
                if candidate:
                    try:
                        addr = ipaddress.ip_address(candidate.partition("%")[0])
                        mapped = getattr(addr, "ipv4_mapped", None)
                        return str(mapped or addr)
                    except ValueError:
                        continue
        xri = headers_lower.get("x-real-ip", "").strip()
        if xri:
            try:
                addr = ipaddress.ip_address(xri.partition("%")[0])
                mapped = getattr(addr, "ipv4_mapped", None)
                return str(mapped or addr)
            except ValueError:
                pass
    return peer_ip or "unknown"


class SlidingWindowRateLimiter:
    """Bounded in-memory sliding-window rate limiter keyed by client IP."""

    def __init__(
        self,
        *,
        max_attempts: int = 10,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_attempts = max(1, int(max_attempts))
        self._window = float(window_seconds)
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def check_and_record(self, key: str) -> tuple[bool, int]:
        now = self._clock()
        cutoff = now - self._window
        bucket = self._hits.get(key)
        if bucket is not None:
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                self._hits.pop(key, None)
                bucket = None

        if bucket is not None and len(bucket) >= self._max_attempts:
            retry_after = max(1, math.ceil(bucket[0] + self._window - now))
            return False, retry_after

        if bucket is None:
            if len(self._hits) >= _RATE_LIMIT_MAX_KEYS:
                stale = [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]
                for k in stale:
                    self._hits.pop(k, None)
            if len(self._hits) >= _RATE_LIMIT_MAX_KEYS:
                self._hits.pop(next(iter(self._hits)), None)
            bucket = deque()
            self._hits[key] = bucket

        bucket.append(now)
        return True, 0


@dataclass(frozen=True)
class RelayServerConfig:
    """Configuration for ``RelayServer``."""

    domain: str
    control_host: str = ""
    listen_host: str = "127.0.0.1"
    listen_port: int = 8080
    base_path: str = ""
    tunnel_path: str = ""
    enroll_path: str = ""
    default_slug: str | None = None
    ssl_context: ssl.SSLContext | None = None
    trust_proxy_headers: bool = True
    allow_insecure_http: bool = False
    max_streams_per_tunnel: int = DEFAULT_MAX_STREAMS_PER_TUNNEL
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    stream_window_bytes: int = DEFAULT_STREAM_WINDOW_BYTES
    ping_interval_s: float = 20.0
    pong_timeout_s: float = 10.0
    http_keepalive_s: float = 15.0
    header_timeout_s: float = 15.0
    response_head_timeout_s: float = 60.0
    enroll_rate_limit_max: int = 10
    enroll_rate_limit_window_s: float = 60.0
    state_watch_interval_s: float = 2.0

    def __post_init__(self) -> None:
        norm_domain = self.domain.strip().lower().strip(".")
        if not norm_domain or "/" in norm_domain or " " in norm_domain:
            raise ValueError(f"invalid relay domain: {self.domain!r}")
        object.__setattr__(self, "domain", norm_domain)
        norm_control = (self.control_host or f"relay.{norm_domain}").strip().lower().strip(".")
        object.__setattr__(self, "control_host", norm_control)
        norm_base = normalize_base_path(self.base_path)
        object.__setattr__(self, "base_path", norm_base)
        norm_tunnel = normalize_endpoint_path(self.tunnel_path, default=f"{norm_base}/v1/tunnel")
        object.__setattr__(self, "tunnel_path", norm_tunnel)
        norm_enroll = normalize_endpoint_path(self.enroll_path, default=f"{norm_base}/v1/enroll")
        object.__setattr__(self, "enroll_path", norm_enroll)
        if self.default_slug is not None:
            cleaned_slug = self.default_slug.strip().lower()
            object.__setattr__(self, "default_slug", validate_slug(cleaned_slug) if cleaned_slug else None)
        if self.allow_insecure_http and not is_loopback_host(self.listen_host):
            raise ValueError(
                f"--allow-insecure-http is permitted only on a loopback listen address, "
                f"refusing {self.listen_host!r}"
            )
        if self.max_streams_per_tunnel <= 0:
            raise ValueError("max_streams_per_tunnel must be positive")
        if self.max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be positive")
        if self.stream_window_bytes <= 0:
            raise ValueError("stream_window_bytes must be positive")
        if self.http_keepalive_s <= 0:
            raise ValueError("http_keepalive_s must be positive")

    @property
    def healthz_path(self) -> str:
        return f"{self.base_path}/_relay/healthz"

    @property
    def tls_allow_path(self) -> str:
        return f"{self.base_path}/_relay/tls-allow"

    @property
    def tunnel_stream_path(self) -> str:
        return f"{self.tunnel_path}/stream"

    @property
    def tunnel_send_path(self) -> str:
        return f"{self.tunnel_path}/send"

    @property
    def single_host_mode(self) -> bool:
        return bool(self.control_host == self.domain or self.base_path or self.default_slug)

    def public_url_for_slug(self, slug: str, *, host_header: str = "", scheme: str = "https") -> str:
        if not self.single_host_mode:
            return f"{scheme}://{slug}.{self.domain}"
        authority = (host_header or "").strip()
        if authority and not is_loopback_host(parse_host_header(authority)):
            effective_host = authority
        else:
            effective_host = self.control_host or self.domain
        if self.default_slug and slug == self.default_slug:
            return f"{scheme}://{effective_host}{self.base_path}"
        return f"{scheme}://{effective_host}{self.base_path}/s/{slug}"


@dataclass
class _ActiveStream:
    stream_id: int
    res_queue: asyncio.Queue[tuple[str, Any]] = field(default_factory=asyncio.Queue)
    req_send_window: int = DEFAULT_STREAM_WINDOW_BYTES
    req_window_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False

    def __post_init__(self) -> None:
        if self.req_send_window > 0:
            self.req_window_event.set()

    def add_req_window(self, delta: int) -> None:
        self.req_send_window += delta
        if self.req_send_window > 0:
            self.req_window_event.set()

    def cancel(self, reason: str) -> None:
        if not self.cancelled:
            self.cancelled = True
            self.req_window_event.set()
            self.res_queue.put_nowait(("cancel", reason))


class _TunnelSession:
    """Single active WebSocket or HTTP/HTTPS SSE tunnel bound to one slug."""

    def __init__(
        self,
        *,
        slug: str,
        token_sha256: str,
        generation: int,
        peer_ip: str,
        writer: asyncio.StreamWriter,
        max_streams: int,
        stream_window_bytes: int,
        transport: str = "ws",
        proto: websockets.server.ServerProtocol | None = None,
        http_conn: h11.Connection | None = None,
    ) -> None:
        self.slug = slug
        self.token_sha256 = token_sha256
        self.generation = generation
        self.peer_ip = peer_ip
        self.transport = transport
        self.proto = proto
        self.http_conn = http_conn
        self.writer = writer
        self.max_streams = max_streams
        self.stream_window_bytes = stream_window_bytes
        self.write_lock = asyncio.Lock()
        self.streams: dict[int, _ActiveStream] = {}
        self.next_stream_id = 1
        self.closed = False
        self.closed_event = asyncio.Event()
        self.connected_at = time.monotonic()
        self._pong_waiters: dict[bytes, asyncio.Event] = {}

    async def flush(self) -> None:
        if self.proto is None:
            return
        chunks = self.proto.data_to_send()
        if not chunks:
            return
        for chunk in chunks:
            if chunk:
                self.writer.write(chunk)
        await self.writer.drain()

    async def _send_sse_bytes_locked(self, payload: bytes) -> None:
        assert self.http_conn is not None
        self.writer.write(self.http_conn.send(h11.Data(data=payload)))
        await self.writer.drain()

    async def send_control(self, frame: dict[str, Any]) -> None:
        if self.transport == "http":
            envelope = encode_http_control_envelope(frame)
            chunk = f"data: {envelope}\n\n".encode("utf-8")
            async with self.write_lock:
                if self.closed:
                    raise ConnectionError("tunnel closed")
                await self._send_sse_bytes_locked(chunk)
            return
        text = encode_control(frame)
        async with self.write_lock:
            if self.closed or self.proto is None:
                raise ConnectionError("tunnel closed")
            self.proto.send_text(text.encode("utf-8"))
            await self.flush()

    async def send_data(self, kind: int, stream_id: int, payload: bytes, *, eos: bool = False) -> None:
        if self.transport == "http":
            envelope = encode_http_data_envelope(kind, stream_id, payload, eos=eos)
            chunk = f"data: {envelope}\n\n".encode("utf-8")
            async with self.write_lock:
                if self.closed:
                    raise ConnectionError("tunnel closed")
                await self._send_sse_bytes_locked(chunk)
            return
        encoded = encode_data_frame(kind, stream_id, payload, eos=eos)
        async with self.write_lock:
            if self.closed or self.proto is None:
                raise ConnectionError("tunnel closed")
            self.proto.send_binary(encoded)
            await self.flush()

    async def send_http_keepalive(self) -> None:
        async with self.write_lock:
            if self.closed:
                raise ConnectionError("tunnel closed")
            await self._send_sse_bytes_locked(b": keepalive\n\n")

    async def send_ping(self, payload: bytes) -> asyncio.Event:
        waiter = asyncio.Event()
        self._pong_waiters[payload] = waiter
        async with self.write_lock:
            if self.closed or self.proto is None:
                self._pong_waiters.pop(payload, None)
                raise ConnectionError("tunnel closed")
            self.proto.send_ping(payload)
            await self.flush()
        return waiter

    def handle_pong(self, payload: bytes) -> None:
        waiter = self._pong_waiters.pop(payload, None)
        if waiter is not None:
            waiter.set()

    def clear_pong_waiter(self, payload: bytes) -> None:
        self._pong_waiters.pop(payload, None)

    def open_stream(self) -> _ActiveStream | None:
        if self.closed or len(self.streams) >= self.max_streams:
            return None
        stream_id = self.next_stream_id
        self.next_stream_id += 1
        if self.next_stream_id > 0xFFFFFFFF:
            self.next_stream_id = 1
        while stream_id in self.streams:
            stream_id = (stream_id % 0xFFFFFFFF) + 1
        stream = _ActiveStream(stream_id=stream_id, req_send_window=self.stream_window_bytes)
        self.streams[stream_id] = stream
        return stream

    def remove_stream(self, stream_id: int) -> None:
        self.streams.pop(stream_id, None)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        self.closed_event.set()
        for stream in list(self.streams.values()):
            stream.cancel(reason or "tunnel_closed")
        for waiter in list(self._pong_waiters.values()):
            waiter.set()
        self._pong_waiters.clear()
        try:
            async with self.write_lock:
                if self.transport == "ws" and self.proto is not None:
                    if self.proto.state is websockets.protocol.State.OPEN:
                        self.proto.send_close(code, reason)
                        await self.flush()
                elif self.transport == "http" and self.http_conn is not None:
                    if self.http_conn.our_state is h11.SEND_BODY:
                        note = f": close {code} {reason}\n\n".encode("utf-8")
                        self.writer.write(self.http_conn.send(h11.Data(data=note)))
                        self.writer.write(self.http_conn.send(h11.EndOfMessage()))
                        await self.writer.drain()
        except Exception:
            pass
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


def _is_websocket_upgrade(raw_headers: bytes) -> bool:
    """Fast check on raw HTTP/1.1 header block to route WebSocket upgrades vs regular HTTP."""
    lines = raw_headers.split(b"\r\n")[1:]
    has_upgrade_ws = False
    has_conn_upgrade = False
    for line in lines:
        if not line:
            break
        name, sep, value = line.partition(b":")
        if not sep:
            continue
        lower_name = name.strip().lower()
        lower_val = value.strip().lower()
        if lower_name == b"upgrade" and lower_val == b"websocket":
            has_upgrade_ws = True
        elif lower_name == b"connection" and b"upgrade" in [t.strip() for t in lower_val.split(b",")]:
            has_conn_upgrade = True
    return has_upgrade_ws and has_conn_upgrade


class RelayServer:
    """Single-port HTTP/1.1 + WebSocket relay server."""

    def __init__(
        self,
        config: RelayServerConfig,
        state: RelayStateStore,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.state = state
        self._clock = clock
        self._started_at = clock()
        self._server: asyncio.AbstractServer | None = None
        self._tunnels: dict[str, _TunnelSession] = {}
        self._generations: dict[str, int] = {}
        self._enroll_limiter = SlidingWindowRateLimiter(
            max_attempts=config.enroll_rate_limit_max,
            window_seconds=config.enroll_rate_limit_window_s,
            clock=clock,
        )
        self._watch_task: asyncio.Task[None] | None = None
        self._connection_tasks: set[asyncio.Task[None]] = set()
        self._bound_port: int = config.listen_port

    @property
    def bound_port(self) -> int:
        return self._bound_port

    @property
    def active_tunnels(self) -> int:
        return sum(1 for s in self._tunnels.values() if not s.closed)

    @property
    def active_streams(self) -> int:
        return sum(len(s.streams) for s in self._tunnels.values() if not s.closed)

    def tunnel_generation(self, slug: str) -> int | None:
        session = self._tunnels.get(slug)
        if session is None or session.closed:
            return None
        return session.generation

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._on_client_connected,
            host=self.config.listen_host,
            port=self.config.listen_port,
            ssl=self.config.ssl_context,
        )
        sockets = self._server.sockets or ()
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])
        if self.state.mode == "volume" and self.config.state_watch_interval_s > 0:
            self._watch_task = asyncio.create_task(self._watch_volume_state(), name="relay-state-watch")
        logger.info(
            "relay_server_started listen=%s:%d tls=%s domain=%s control_host=%s base_path=%s mode=%s insecure_http=%s",
            self.config.listen_host,
            self._bound_port,
            self.config.ssl_context is not None,
            self.config.domain,
            self.config.control_host,
            self.config.base_path or "/",
            self.state.mode,
            self.config.allow_insecure_http,
        )

    async def stop(self) -> None:
        if self._watch_task is not None:
            self._watch_task.cancel()
            try:
                await self._watch_task
            except asyncio.CancelledError:
                pass
            self._watch_task = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        sessions = list(self._tunnels.values())
        self._tunnels.clear()
        await asyncio.gather(*(s.close(1001, "server_shutdown") for s in sessions), return_exceptions=True)
        for task in list(self._connection_tasks):
            task.cancel()
        if self._connection_tasks:
            await asyncio.gather(*list(self._connection_tasks), return_exceptions=True)
            self._connection_tasks.clear()

    async def serve_forever(self) -> None:
        await self.start()
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        def _on_stop() -> None:
            stop_event.set()

        def _on_sighup() -> None:
            asyncio.create_task(self._handle_sighup())

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _on_stop)
            except (NotImplementedError, RuntimeError):
                pass
        if hasattr(signal, "SIGHUP"):
            try:
                loop.add_signal_handler(signal.SIGHUP, _on_sighup)
            except (NotImplementedError, RuntimeError):
                pass
        try:
            await stop_event.wait()
        finally:
            await self.stop()

    async def _handle_sighup(self) -> None:
        try:
            kicked = await self.reload_state()
            logger.info("relay_state_reloaded mode=%s kicked_tunnels=%d", self.state.mode, kicked)
        except RelayStateError as exc:
            logger.error("relay_state_reload_failed error=%s", exc)

    async def reload_state(self) -> int:
        """Reload state from disk and immediately disconnect any revoked/changed live tunnels."""
        self.state.reload()
        return await self._enforce_tunnel_authorizations()

    async def revoke_and_disconnect(self, slug: str) -> None:
        """Revoke ``slug`` in volume mode and disconnect any active tunnel immediately."""
        self.state.revoke(slug)
        await self._enforce_tunnel_authorizations()

    async def _enforce_tunnel_authorizations(self) -> int:
        kicked = 0
        for slug, session in list(self._tunnels.items()):
            if not self.state.is_tunnel_still_authorized(slug, session.token_sha256):
                if self._tunnels.get(slug) is session:
                    self._tunnels.pop(slug, None)
                await session.close(WS_CLOSE_REVOKED, "revoked")
                kicked += 1
                logger.info("relay_tunnel_revoked slug=%s generation=%d", slug, session.generation)
        return kicked

    async def _watch_volume_state(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.config.state_watch_interval_s)
                try:
                    if self.state.refresh_volume_if_changed():
                        await self._enforce_tunnel_authorizations()
                except RelayStateError as exc:
                    logger.warning("relay_state_watch_error error=%s", exc)
        except asyncio.CancelledError:
            raise

    def _on_client_connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._handle_connection(reader, writer))
        self._connection_tasks.add(task)
        task.add_done_callback(self._connection_tasks.discard)

    async def _handle_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        peer_ip = str(peer[0]) if isinstance(peer, (tuple, list)) and peer else ""
        is_tls = writer.get_extra_info("ssl_object") is not None
        try:
            initial = await self._read_initial_headers(reader)
            if initial is None:
                return
            if _is_websocket_upgrade(initial):
                await self._handle_websocket(reader, writer, peer_ip, initial, is_tls=is_tls)
            else:
                await self._handle_http_connection(reader, writer, peer_ip, initial, is_tls=is_tls)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("relay_connection_error peer=%s error=%s", peer_ip, exc)
        finally:
            if not writer.is_closing():
                try:
                    if not is_tls and writer.can_write_eof():
                        with contextlib.suppress(Exception):
                            writer.write_eof()
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass

    async def _read_initial_headers(self, reader: asyncio.StreamReader) -> bytes | None:
        buf = bytearray()
        deadline = self._clock() + self.config.header_timeout_s
        while b"\r\n\r\n" not in buf:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return None
            try:
                async with asyncio.timeout(remaining):
                    chunk = await reader.read(8192)
            except (TimeoutError, ConnectionError, OSError):
                return None
            if not chunk:
                return None
            buf.extend(chunk)
            if len(buf) > MAX_HEADER_BLOCK_BYTES and b"\r\n\r\n" not in buf:
                return None
        return bytes(buf)

    # ------------------------------------------------------------------
    # WebSocket control plane: GET /v1/tunnel
    # ------------------------------------------------------------------

    async def _handle_websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        peer_ip: str,
        initial_bytes: bytes,
        *,
        is_tls: bool = False,
    ) -> None:
        proto = websockets.server.ServerProtocol(max_size=1024 * 1024)
        proto.receive_data(initial_bytes)
        events = proto.events_received()
        if not events or not isinstance(events[0], websockets.http11.Request):
            return
        req = events[0]
        headers_lower = {k.lower(): v for k, v in req.headers.raw_items()}
        raw_host = headers_lower.get("host", "")
        host = parse_host_header(raw_host)
        parsed_req = urllib.parse.urlsplit(req.path)
        path_only = parsed_req.path or "/"

        async def _reject(status: int, body: dict[str, Any]) -> None:
            payload = (json.dumps(body, separators=(",", ":")) + "\n").encode("utf-8")
            reason = http.HTTPStatus(status).phrase
            resp = websockets.http11.Response(
                status,
                reason,
                websockets.datastructures.Headers([
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(payload))),
                    ("Connection", "close"),
                ]),
                payload,
            )
            proto.send_response(resp)
            for chunk in proto.data_to_send():
                if chunk:
                    writer.write(chunk)
            await writer.drain()

        if not self._is_control_host(host, peer_ip) or path_only != self.config.tunnel_path:
            await _reject(404, {"error": "not_found"})
            return

        effective_proto = self._resolve_effective_proto(headers_lower, is_tls=is_tls)
        if effective_proto is None:
            await _reject(403, {"error": "https_required"})
            return

        slug = (headers_lower.get("x-looper-relay-slug") or "").strip().lower()
        if not slug and parsed_req.query:
            q_slugs = urllib.parse.parse_qs(parsed_req.query, keep_blank_values=False).get("slug") or []
            if q_slugs:
                slug = q_slugs[0].strip().lower()
        token = _extract_relay_token(headers_lower)
        if not token or not slug:
            logger.warning("relay_tunnel_auth_failed slug=%s peer=%s reason=missing_credentials", slug or "-", peer_ip)
            await _reject(401, {"error": "unauthorized"})
            return

        if not self.state.authenticate_tunnel(slug, token):
            logger.warning("relay_tunnel_auth_failed slug=%s peer=%s reason=invalid_token", slug, peer_ip)
            await _reject(401, {"error": "unauthorized"})
            return

        response = proto.accept(req)
        proto.send_response(response)
        for chunk in proto.data_to_send():
            if chunk:
                writer.write(chunk)
        await writer.drain()

        generation = self._generations.get(slug, 0) + 1
        self._generations[slug] = generation
        session = _TunnelSession(
            slug=slug,
            token_sha256=hash_secret(token),
            generation=generation,
            peer_ip=peer_ip,
            transport="ws",
            proto=proto,
            writer=writer,
            max_streams=self.config.max_streams_per_tunnel,
            stream_window_bytes=self.config.stream_window_bytes,
        )

        previous = self._tunnels.get(slug)
        self._tunnels[slug] = session
        if previous is not None and previous is not session:
            logger.info(
                "relay_tunnel_superseded slug=%s old_generation=%d new_generation=%d",
                slug,
                previous.generation,
                generation,
            )
            await previous.close(WS_CLOSE_SUPERSEDED, "superseded")

        try:
            self.state.touch_last_seen(slug)
        except Exception as exc:
            logger.debug("relay_touch_last_seen_failed slug=%s error=%s", slug, exc)

        public_scheme = "https" if effective_proto == "https" else "http"
        public_url = self.config.public_url_for_slug(slug, host_header=raw_host, scheme=public_scheme)
        logger.info("relay_tunnel_connected transport=ws slug=%s generation=%d peer=%s", slug, generation, peer_ip)

        try:
            await session.send_control(
                make_hello(
                    slug=slug,
                    generation=generation,
                    max_streams=self.config.max_streams_per_tunnel,
                    max_body_bytes=self.config.max_body_bytes,
                    window_bytes=self.config.stream_window_bytes,
                    public_url=public_url,
                )
            )
            await self._run_tunnel_loop(reader, session)
        finally:
            if self._tunnels.get(slug) is session:
                self._tunnels.pop(slug, None)
            await session.close(1000, "disconnect")
            logger.info("relay_tunnel_disconnected slug=%s generation=%d peer=%s", slug, generation, peer_ip)

    async def _run_tunnel_loop(self, reader: asyncio.StreamReader, session: _TunnelSession) -> None:
        ping_task = asyncio.create_task(self._tunnel_keepalive(session), name=f"relay-ping-{session.slug}")
        msg_opcode: websockets.frames.Opcode | None = None
        msg_chunks: list[bytes] = []
        msg_size = 0
        max_msg_bytes = 1024 * 1024

        try:
            while not session.closed:
                # Process any frames already buffered in ServerProtocol first, then read from socket.
                frames = session.proto.events_received()
                if not frames:
                    chunk = await reader.read(65536)
                    if not chunk:
                        session.proto.receive_eof()
                        break
                    session.proto.receive_data(chunk)
                    # Flush automatic control responses (e.g. pong for incoming ping, or close ack).
                    async with session.write_lock:
                        if not session.closed:
                            await session.flush()
                    frames = session.proto.events_received()

                for frame in frames:
                    if not isinstance(frame, websockets.frames.Frame):
                        continue
                    op = frame.opcode
                    if op is websockets.frames.OP_PONG:
                        session.handle_pong(bytes(frame.data))
                        continue
                    if op is websockets.frames.OP_PING:
                        continue
                    if op is websockets.frames.OP_CLOSE:
                        return
                    if op in (websockets.frames.OP_TEXT, websockets.frames.OP_BINARY):
                        msg_opcode = op
                        msg_chunks = [bytes(frame.data)]
                        msg_size = len(frame.data)
                    elif op is websockets.frames.OP_CONT:
                        if msg_opcode is None:
                            await session.close(WS_CLOSE_PROTOCOL_ERROR, "unexpected continuation frame")
                            return
                        msg_chunks.append(bytes(frame.data))
                        msg_size += len(frame.data)
                    else:
                        continue

                    if msg_size > max_msg_bytes:
                        await session.close(WS_CLOSE_PROTOCOL_ERROR, "frame too large")
                        return

                    if frame.fin:
                        payload = b"".join(msg_chunks) if len(msg_chunks) > 1 else msg_chunks[0]
                        completed_op = msg_opcode
                        msg_opcode = None
                        msg_chunks = []
                        msg_size = 0
                        ok = await self._dispatch_tunnel_message(session, completed_op, payload)
                        if not ok:
                            return
        except (ConnectionError, OSError, asyncio.CancelledError):
            return
        finally:
            ping_task.cancel()
            try:
                await ping_task
            except asyncio.CancelledError:
                pass

    async def _tunnel_keepalive(self, session: _TunnelSession) -> None:
        seq = 0
        try:
            while not session.closed:
                await asyncio.sleep(self.config.ping_interval_s)
                if session.closed:
                    return
                seq += 1
                nonce = f"ping-{session.generation}-{seq}".encode("ascii")
                waiter = await session.send_ping(nonce)
                try:
                    async with asyncio.timeout(self.config.pong_timeout_s):
                        await waiter.wait()
                except TimeoutError:
                    session.clear_pong_waiter(nonce)
                    logger.warning("relay_tunnel_pong_timeout slug=%s generation=%d", session.slug, session.generation)
                    await session.close(1001, "pong_timeout")
                    return
        except (ConnectionError, OSError, asyncio.CancelledError):
            return

    def _apply_tunnel_control(self, session: _TunnelSession, ctrl: dict[str, Any]) -> None:
        ftype = ctrl["type"]
        if ftype == "res_head":
            stream = session.streams.get(ctrl["stream_id"])
            if stream is not None and not stream.cancelled:
                stream.res_queue.put_nowait(("head", ctrl))
        elif ftype == "res_end":
            stream = session.streams.get(ctrl["stream_id"])
            if stream is not None and not stream.cancelled:
                stream.res_queue.put_nowait(("end", None))
        elif ftype == "stream_cancel":
            stream = session.streams.get(ctrl["stream_id"])
            if stream is not None:
                stream.cancel(str(ctrl.get("reason") or "remote_cancelled"))
        elif ftype == "stream_window":
            stream = session.streams.get(ctrl["stream_id"])
            if stream is not None and not stream.cancelled:
                stream.add_req_window(int(ctrl["delta"]))

    def _apply_tunnel_binary(self, session: _TunnelSession, df: DataFrame) -> None:
        if df.kind != DATA_KIND_RES_BODY:
            raise ProtocolError(f"unexpected binary frame kind from tunnel client: 0x{df.kind:02x}")
        stream = session.streams.get(df.stream_id)
        if stream is not None and not stream.cancelled:
            stream.res_queue.put_nowait(("body", (df.payload, df.eos)))

    async def _dispatch_tunnel_message(
        self,
        session: _TunnelSession,
        opcode: websockets.frames.Opcode | None,
        payload: bytes,
    ) -> bool:
        try:
            if opcode is websockets.frames.OP_TEXT:
                self._apply_tunnel_control(session, decode_control(payload))
                return True
            if opcode is websockets.frames.OP_BINARY:
                self._apply_tunnel_binary(session, decode_data_frame(payload))
                return True
        except ProtocolError as exc:
            logger.warning("relay_tunnel_protocol_error slug=%s error=%s", session.slug, exc)
            await session.close(WS_CLOSE_PROTOCOL_ERROR, "protocol_error")
            return False
        return True

    # ------------------------------------------------------------------
    # HTTP/1.1 connection loop (control plane + HTTP tunnel + data plane)
    # ------------------------------------------------------------------

    async def _handle_http_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        peer_ip: str,
        initial_bytes: bytes,
        *,
        is_tls: bool = False,
    ) -> None:
        conn = h11.Connection(h11.SERVER)
        pending = bytearray(initial_bytes)

        async def _next_event(timeout_s: float | None = None) -> h11.Event:
            while True:
                event = conn.next_event()
                if event is not h11.NEED_DATA:
                    return event
                if pending:
                    conn.receive_data(bytes(pending))
                    pending.clear()
                    continue
                if timeout_s is not None:
                    async with asyncio.timeout(timeout_s):
                        data = await reader.read(65536)
                else:
                    data = await reader.read(65536)
                if not data:
                    conn.receive_data(b"")
                else:
                    conn.receive_data(data)

        while True:
            try:
                event = await _next_event(timeout_s=self.config.header_timeout_s)
            except (asyncio.TimeoutError, h11.RemoteProtocolError, ConnectionError, OSError):
                return
            if isinstance(event, h11.ConnectionClosed):
                return
            if not isinstance(event, h11.Request):
                return

            method = event.method.decode("ascii", errors="replace").upper()
            target = event.target.decode("latin-1")
            http_version = event.http_version
            raw_headers = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in event.headers]
            headers_lower = {k.lower(): v for k, v in raw_headers}
            raw_host = headers_lower.get("host", "")
            host = parse_host_header(raw_host)
            parsed_target = urllib.parse.urlsplit(target)
            path_only = parsed_target.path or "/"
            conn_hdr = headers_lower.get("connection", "").lower()
            client_wants_close = (http_version != b"1.1") or ("close" in [t.strip() for t in conn_hdr.split(",")])

            should_close = client_wants_close
            is_ctrl_host = self._is_control_host(host, peer_ip)

            if path_only == self.config.healthz_path or (
                path_only == "/_relay/healthz" and (is_ctrl_host or is_private_or_loopback_ip(peer_ip))
            ):
                should_close = await self._handle_healthz(
                    conn, writer, _next_event, host=host, peer_ip=peer_ip, method=method, close=should_close
                )
            elif path_only == self.config.tls_allow_path or (
                path_only == "/_relay/tls-allow" and is_private_or_loopback_ip(peer_ip)
            ):
                should_close = await self._handle_tls_allow(
                    conn,
                    writer,
                    _next_event,
                    query=parsed_target.query,
                    headers_lower=headers_lower,
                    peer_ip=peer_ip,
                    method=method,
                    close=should_close,
                )
            elif is_ctrl_host and path_only == self.config.enroll_path and method == "POST":
                should_close = await self._handle_enroll(
                    conn,
                    writer,
                    _next_event,
                    headers_lower=headers_lower,
                    raw_host=raw_host,
                    peer_ip=peer_ip,
                    is_tls=is_tls,
                    close=should_close,
                )
            elif is_ctrl_host and path_only == self.config.tunnel_path:
                await self._send_json(conn, writer, 426, {"error": "upgrade_required"}, close=True)
                should_close = True
            elif is_ctrl_host and path_only == self.config.tunnel_stream_path:
                should_close = await self._handle_http_tunnel_stream(
                    conn=conn,
                    reader=reader,
                    writer=writer,
                    next_event=_next_event,
                    method=method,
                    query=parsed_target.query,
                    headers_lower=headers_lower,
                    raw_host=raw_host,
                    peer_ip=peer_ip,
                    is_tls=is_tls,
                )
            elif is_ctrl_host and path_only == self.config.tunnel_send_path:
                should_close = await self._handle_http_tunnel_send(
                    conn=conn,
                    writer=writer,
                    next_event=_next_event,
                    method=method,
                    query=parsed_target.query,
                    headers_lower=headers_lower,
                    peer_ip=peer_ip,
                    is_tls=is_tls,
                    close=should_close,
                )
            else:
                routed = self._resolve_data_route(host, target)
                if routed is None:
                    await self._drain_small_body(_next_event)
                    err = "not_found" if is_ctrl_host else "unknown_host"
                    await self._send_json(conn, writer, 404, {"error": err}, close=True)
                    should_close = True
                else:
                    slug, forwarded_target = routed
                    should_close = await self._handle_data_plane(
                        conn=conn,
                        reader=reader,
                        writer=writer,
                        pending=pending,
                        next_event=_next_event,
                        slug=slug,
                        method=method,
                        target=forwarded_target,
                        http_version=http_version,
                        raw_headers=raw_headers,
                        headers_lower=headers_lower,
                        raw_host=raw_host,
                        peer_ip=peer_ip,
                        is_tls=is_tls,
                        close=should_close,
                    )

            if should_close or conn.our_state is not h11.DONE or conn.their_state is not h11.DONE:
                return
            try:
                conn.start_next_cycle()
            except h11.LocalProtocolError:
                return

    def _is_control_host(self, host: str, peer_ip: str) -> bool:
        if host == self.config.control_host:
            return True
        if self.config.single_host_mode:
            if host == self.config.domain or not host or is_private_or_loopback_ip(peer_ip):
                return True
        return False

    def _extract_data_slug(self, host: str) -> str | None:
        suffix = f".{self.config.domain}"
        if not host.endswith(suffix):
            return None
        label = host[: -len(suffix)]
        if not label or "." in label:
            return None
        return label

    def _resolve_data_route(self, host: str, target: str) -> tuple[str, str] | None:
        """Resolve ``(slug, forwarded_target)`` from path prefix ``/s/<slug>``, subdomain, or ``default_slug``."""
        parsed = urllib.parse.urlsplit(target)
        path_only = parsed.path or "/"
        query = parsed.query

        def _rebuild(new_path: str) -> str:
            clean = new_path if new_path.startswith("/") else f"/{new_path}"
            return f"{clean}?{query}" if query else clean

        # 1. Single-host path routing: <base_path>/s/<slug>[/...]
        s_prefix = f"{self.config.base_path}/s/"
        if path_only.startswith(s_prefix):
            rest = path_only[len(s_prefix):]
            cand, sep, remainder = rest.partition("/")
            if cand:
                forwarded = f"/{remainder}" if sep else "/"
                return cand.strip().lower(), _rebuild(forwarded)

        # 2. Subdomain routing: <slug>.<domain>
        if host != self.config.control_host:
            slug = self._extract_data_slug(host)
            if slug is not None:
                stripped = path_only
                if self.config.base_path and (
                    path_only == self.config.base_path or path_only.startswith(f"{self.config.base_path}/")
                ):
                    stripped = path_only[len(self.config.base_path):] or "/"
                return slug, _rebuild(stripped)

        # 3. Single-instance default slug routing under <base_path>/*
        if self.config.default_slug:
            if not self.config.base_path:
                return self.config.default_slug, _rebuild(path_only)
            if path_only == self.config.base_path or path_only.startswith(f"{self.config.base_path}/"):
                stripped = path_only[len(self.config.base_path):] or "/"
                return self.config.default_slug, _rebuild(stripped)

        return None

    def _resolve_effective_proto(self, headers_lower: dict[str, str], *, is_tls: bool = False) -> str | None:
        if is_tls:
            return "https"
        forwarded = _rightmost_forwarded_proto(headers_lower) if self.config.trust_proxy_headers else None
        if forwarded == "https":
            return "https"
        if self.config.allow_insecure_http:
            return forwarded or "http"
        return None

    async def _drain_small_body(self, next_event: Callable[..., Any], limit: int = MAX_ENROLL_BODY_BYTES) -> bytes | None:
        buf = bytearray()
        while True:
            ev = await next_event(timeout_s=self.config.header_timeout_s)
            if isinstance(ev, h11.Data):
                buf.extend(ev.data)
                if len(buf) > limit:
                    return None
            elif isinstance(ev, h11.EndOfMessage):
                return bytes(buf)
            else:
                return None

    async def _send_json(
        self,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: list[tuple[str, str]] | None = None,
        close: bool = False,
    ) -> None:
        body = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
        ]
        if close:
            headers.append((b"connection", b"close"))
        if extra_headers:
            for k, v in extra_headers:
                headers.append((k.encode("latin-1"), v.encode("latin-1")))
        writer.write(conn.send(h11.Response(status_code=status, headers=headers)))
        writer.write(conn.send(h11.Data(data=body)))
        writer.write(conn.send(h11.EndOfMessage()))
        await writer.drain()

    async def _handle_healthz(
        self,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        next_event: Callable[..., Any],
        *,
        host: str,
        peer_ip: str,
        method: str,
        close: bool,
    ) -> bool:
        await self._drain_small_body(next_event)
        if host != self.config.control_host and not is_private_or_loopback_ip(peer_ip):
            await self._send_json(conn, writer, 403, {"error": "forbidden"}, close=True)
            return True
        if method != "GET":
            await self._send_json(conn, writer, 405, {"error": "method_not_allowed"}, close=close)
            return close
        payload = {
            "ok": True,
            "active_tunnels": self.active_tunnels,
            "active_streams": self.active_streams,
            "uptime_s": round(max(0.0, self._clock() - self._started_at), 3),
            "mode": self.state.mode,
        }
        await self._send_json(conn, writer, 200, payload, close=close)
        return close

    async def _handle_tls_allow(
        self,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        next_event: Callable[..., Any],
        *,
        query: str,
        headers_lower: dict[str, str],
        peer_ip: str,
        method: str,
        close: bool,
    ) -> bool:
        await self._drain_small_body(next_event)
        # Only direct loopback/private internal callers (e.g. Caddy ask endpoint) may query tls-allow.
        if (
            not is_private_or_loopback_ip(peer_ip)
            or "x-forwarded-for" in headers_lower
            or "forwarded" in headers_lower
        ):
            await self._send_json(conn, writer, 403, {"error": "forbidden"}, close=True)
            return True
        if method != "GET":
            await self._send_json(conn, writer, 405, {"error": "method_not_allowed"}, close=close)
            return close
        params = urllib.parse.parse_qs(query, keep_blank_values=False)
        domains = params.get("domain") or []
        candidate = domains[0] if len(domains) == 1 else ""
        allowed = self.state.is_tls_allowed(
            candidate,
            domain=self.config.domain,
            control_host=self.config.control_host,
        )
        if allowed:
            await self._send_json(conn, writer, 200, {"allowed": True}, close=close)
        else:
            await self._send_json(conn, writer, 403, {"allowed": False}, close=close)
        return close

    async def _handle_enroll(
        self,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        next_event: Callable[..., Any],
        *,
        headers_lower: dict[str, str],
        raw_host: str = "",
        peer_ip: str,
        is_tls: bool = False,
        close: bool,
    ) -> bool:
        effective_proto = self._resolve_effective_proto(headers_lower, is_tls=is_tls)
        if effective_proto is None:
            await self._send_json(conn, writer, 403, {"error": "https_required"}, close=True)
            return True
        if self.state.read_only:
            await self._send_json(conn, writer, 403, {"error": "enroll_disabled"}, close=True)
            return True

        client_ip = _extract_client_ip(headers_lower, peer_ip, trust_proxy_headers=self.config.trust_proxy_headers)
        allowed, retry_after = self._enroll_limiter.check_and_record(client_ip)
        if not allowed:
            await self._send_json(
                conn,
                writer,
                429,
                {"error": "rate_limited", "retry_after": retry_after},
                extra_headers=[("retry-after", str(retry_after))],
                close=True,
            )
            return True

        body = await self._drain_small_body(next_event, limit=MAX_ENROLL_BODY_BYTES)
        if body is None:
            await self._send_json(conn, writer, 413, {"error": "payload_too_large"}, close=True)
            return True
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            await self._send_json(conn, writer, 400, {"error": "invalid_json"}, close=close)
            return close
        if not isinstance(parsed, dict):
            await self._send_json(conn, writer, 400, {"error": "invalid_request"}, close=close)
            return close

        slug = parsed.get("slug")
        join_secret = parsed.get("join_secret")
        if not isinstance(slug, str) or not isinstance(join_secret, str):
            await self._send_json(conn, writer, 400, {"error": "invalid_request"}, close=close)
            return close
        slug = slug.strip().lower()

        try:
            record, token = self.state.enroll(slug, join_secret)
        except ReadOnlyStateError:
            await self._send_json(conn, writer, 403, {"error": "enroll_disabled"}, close=True)
            return True
        except InvalidJoinSecretError:
            logger.warning("relay_enroll_rejected slug=%s client_ip=%s reason=invalid_join_secret", slug, client_ip)
            await self._send_json(conn, writer, 401, {"error": "invalid_join_secret"}, close=close)
            return close
        except SlugTakenError:
            await self._send_json(conn, writer, 409, {"error": "slug_taken", "slug": slug}, close=close)
            return close
        except ValueError as exc:
            await self._send_json(conn, writer, 400, {"error": "invalid_slug", "detail": str(exc)}, close=close)
            return close

        ws_scheme = "wss" if effective_proto == "https" else "ws"
        http_scheme = "https" if effective_proto == "https" else "http"
        ctrl_authority = raw_host.strip() if (raw_host and not is_loopback_host(parse_host_header(raw_host))) else self.config.control_host
        public_url = self.config.public_url_for_slug(record.slug, host_header=raw_host, scheme=http_scheme)
        logger.info("relay_enrolled slug=%s client_ip=%s", record.slug, client_ip)
        await self._send_json(
            conn,
            writer,
            201,
            {
                "ok": True,
                "slug": record.slug,
                "token": token,
                "tunnel_url": f"{ws_scheme}://{ctrl_authority}{self.config.tunnel_path}",
                "http_tunnel_url": f"{http_scheme}://{ctrl_authority}{self.config.tunnel_path}",
                "public_url": public_url,
            },
            close=close,
        )
        return close

    # ------------------------------------------------------------------
    # HTTP/HTTPS Long-Connection Tunnel: GET <tunnel_path>/stream & POST <tunnel_path>/send
    # ------------------------------------------------------------------

    async def _handle_http_tunnel_stream(
        self,
        *,
        conn: h11.Connection,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        next_event: Callable[..., Any],
        method: str,
        query: str,
        headers_lower: dict[str, str],
        raw_host: str,
        peer_ip: str,
        is_tls: bool,
    ) -> bool:
        await self._drain_small_body(next_event)
        if method != "GET":
            await self._send_json(conn, writer, 405, {"error": "method_not_allowed"}, close=True)
            return True

        effective_proto = self._resolve_effective_proto(headers_lower, is_tls=is_tls)
        if effective_proto is None:
            await self._send_json(conn, writer, 403, {"error": "https_required"}, close=True)
            return True

        slug = (headers_lower.get("x-looper-relay-slug") or "").strip().lower()
        if not slug and query:
            q_slugs = urllib.parse.parse_qs(query, keep_blank_values=False).get("slug") or []
            if q_slugs:
                slug = q_slugs[0].strip().lower()
        token = _extract_relay_token(headers_lower)
        if not token or not slug:
            logger.warning("relay_http_tunnel_auth_failed slug=%s peer=%s reason=missing_credentials", slug or "-", peer_ip)
            await self._send_json(conn, writer, 401, {"error": "unauthorized"}, close=True)
            return True

        if not self.state.authenticate_tunnel(slug, token):
            logger.warning("relay_http_tunnel_auth_failed slug=%s peer=%s reason=invalid_token", slug, peer_ip)
            await self._send_json(conn, writer, 401, {"error": "unauthorized"}, close=True)
            return True

        generation = self._generations.get(slug, 0) + 1
        self._generations[slug] = generation
        session = _TunnelSession(
            slug=slug,
            token_sha256=hash_secret(token),
            generation=generation,
            peer_ip=peer_ip,
            transport="http",
            http_conn=conn,
            writer=writer,
            max_streams=self.config.max_streams_per_tunnel,
            stream_window_bytes=self.config.stream_window_bytes,
        )

        previous = self._tunnels.get(slug)
        self._tunnels[slug] = session
        if previous is not None and previous is not session:
            logger.info(
                "relay_tunnel_superseded slug=%s old_generation=%d new_generation=%d",
                slug,
                previous.generation,
                generation,
            )
            await previous.close(WS_CLOSE_SUPERSEDED, "superseded")

        try:
            self.state.touch_last_seen(slug)
        except Exception as exc:
            logger.debug("relay_touch_last_seen_failed slug=%s error=%s", slug, exc)

        public_scheme = "https" if effective_proto == "https" else "http"
        public_url = self.config.public_url_for_slug(slug, host_header=raw_host, scheme=public_scheme)
        logger.info("relay_tunnel_connected transport=http slug=%s generation=%d peer=%s", slug, generation, peer_ip)

        sse_headers = [
            (b"content-type", b"text/event-stream; charset=utf-8"),
            (b"cache-control", b"no-cache, no-transform"),
            (b"x-accel-buffering", b"no"),
            (b"transfer-encoding", b"chunked"),
            (b"connection", b"close"),
        ]
        writer.write(conn.send(h11.Response(status_code=200, headers=sse_headers)))
        await writer.drain()

        async def _http_keepalive() -> None:
            try:
                while not session.closed:
                    await asyncio.sleep(self.config.http_keepalive_s)
                    if session.closed:
                        return
                    await session.send_http_keepalive()
            except (ConnectionError, OSError, asyncio.CancelledError):
                return

        async def _watch_eof() -> None:
            try:
                while not session.closed:
                    data = await reader.read(1024)
                    if not data:
                        return
            except (ConnectionError, OSError, asyncio.CancelledError):
                return

        keepalive_task = asyncio.create_task(_http_keepalive(), name=f"relay-http-keepalive-{slug}")
        eof_task = asyncio.create_task(_watch_eof(), name=f"relay-http-eof-{slug}")
        closed_task = asyncio.create_task(session.closed_event.wait(), name=f"relay-http-closed-{slug}")
        try:
            await session.send_control(
                make_hello(
                    slug=slug,
                    generation=generation,
                    max_streams=self.config.max_streams_per_tunnel,
                    max_body_bytes=self.config.max_body_bytes,
                    window_bytes=self.config.stream_window_bytes,
                    public_url=public_url,
                )
            )
            done, pending_tasks = await asyncio.wait(
                {eof_task, closed_task, keepalive_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending_tasks:
                t.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
        except (ConnectionError, OSError, asyncio.CancelledError):
            pass
        finally:
            for t in (keepalive_task, eof_task, closed_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(keepalive_task, eof_task, closed_task, return_exceptions=True)
            if self._tunnels.get(slug) is session:
                self._tunnels.pop(slug, None)
            await session.close(1000, "disconnect")
            logger.info("relay_tunnel_disconnected transport=http slug=%s generation=%d peer=%s", slug, generation, peer_ip)
        return True

    async def _handle_http_tunnel_send(
        self,
        *,
        conn: h11.Connection,
        writer: asyncio.StreamWriter,
        next_event: Callable[..., Any],
        method: str,
        query: str,
        headers_lower: dict[str, str],
        peer_ip: str,
        is_tls: bool,
        close: bool,
    ) -> bool:
        if method != "POST":
            await self._drain_small_body(next_event)
            await self._send_json(conn, writer, 405, {"error": "method_not_allowed"}, close=close)
            return close

        effective_proto = self._resolve_effective_proto(headers_lower, is_tls=is_tls)
        if effective_proto is None:
            await self._send_json(conn, writer, 403, {"error": "https_required"}, close=True)
            return True

        slug = (headers_lower.get("x-looper-relay-slug") or "").strip().lower()
        if not slug and query:
            q_slugs = urllib.parse.parse_qs(query, keep_blank_values=False).get("slug") or []
            if q_slugs:
                slug = q_slugs[0].strip().lower()
        token = _extract_relay_token(headers_lower)
        if not token or not slug or not self.state.authenticate_tunnel(slug, token):
            await self._drain_small_body(next_event)
            await self._send_json(conn, writer, 401, {"error": "unauthorized"}, close=True)
            return True

        max_send_bytes = max(self.config.max_body_bytes, 2 * 1024 * 1024)
        body = await self._drain_small_body(next_event, limit=max_send_bytes)
        if body is None:
            await self._send_json(conn, writer, 413, {"error": "payload_too_large"}, close=True)
            return True

        session = self._tunnels.get(slug)
        if session is None or session.closed:
            await self._send_json(conn, writer, 409, {"error": "tunnel_not_connected"}, close=close)
            return close

        gen_hdr = (headers_lower.get(HEADER_RELAY_GENERATION) or "").strip()
        if gen_hdr:
            try:
                expected_gen = int(gen_hdr)
            except ValueError:
                await self._send_json(conn, writer, 400, {"error": "invalid_generation"}, close=close)
                return close
            if expected_gen != session.generation:
                await self._send_json(
                    conn,
                    writer,
                    409,
                    {"error": "generation_mismatch", "expected": session.generation},
                    close=close,
                )
                return close

        processed = 0
        try:
            for raw_line in body.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                kind, obj = decode_http_envelope(line)
                if kind == "control":
                    assert isinstance(obj, dict)
                    self._apply_tunnel_control(session, obj)
                else:
                    assert isinstance(obj, DataFrame)
                    self._apply_tunnel_binary(session, obj)
                processed += 1
        except ProtocolError as exc:
            logger.warning("relay_http_tunnel_protocol_error slug=%s error=%s", slug, exc)
            await self._send_json(conn, writer, 400, {"error": "protocol_error", "detail": str(exc)}, close=True)
            return True

        await self._send_json(conn, writer, 200, {"ok": True, "processed": processed}, close=close)
        return close

    # ------------------------------------------------------------------
    # Data plane: Host == <slug>.<domain>
    # ------------------------------------------------------------------

    async def _handle_data_plane(
        self,
        *,
        conn: h11.Connection,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        pending: bytearray,
        next_event: Callable[..., Any],
        slug: str,
        method: str,
        target: str,
        http_version: bytes,
        raw_headers: list[tuple[str, str]],
        headers_lower: dict[str, str],
        raw_host: str,
        peer_ip: str,
        is_tls: bool = False,
        close: bool,
    ) -> bool:
        effective_proto = self._resolve_effective_proto(headers_lower, is_tls=is_tls)
        if effective_proto is None:
            await self._send_json(conn, writer, 403, {"error": "https_required"}, close=True)
            return True

        # Reject invalid or offline slugs with uniform 503 tunnel_offline (no internal metadata).
        session = self._tunnels.get(slug) if is_valid_slug(slug) else None
        if session is None or session.closed:
            await self._send_json(conn, writer, 503, {"error": "tunnel_offline", "slug": slug}, close=True)
            return True

        # Eager Content-Length limit check before allocating a tunnel stream.
        content_length: int | None = None
        if "content-length" in headers_lower:
            try:
                content_length = int(headers_lower["content-length"].strip())
                if content_length < 0:
                    raise ValueError
            except ValueError:
                await self._send_json(conn, writer, 400, {"error": "invalid_content_length"}, close=True)
                return True
            if content_length > self.config.max_body_bytes:
                await self._send_json(conn, writer, 413, {"error": "payload_too_large"}, close=True)
                if not is_tls and writer.can_write_eof():
                    with contextlib.suppress(Exception):
                        writer.write_eof()
                await asyncio.sleep(0.01)
                return True

        stream = session.open_stream()
        if stream is None:
            await self._send_json(conn, writer, 503, {"error": "too_many_streams", "slug": slug}, close=True)
            return True

        has_body = bool((content_length is not None and content_length > 0) or "transfer-encoding" in headers_lower)
        client_ip = _extract_client_ip(headers_lower, peer_ip, trust_proxy_headers=self.config.trust_proxy_headers)
        sanitized_headers = sanitize_request_headers(
            raw_headers,
            forwarded_proto=effective_proto,
            forwarded_for=client_ip,
            forwarded_host=raw_host or f"{slug}.{self.config.domain}",
            strip_host=True,
        )

        # If no request body, consume the immediate EndOfMessage before starting disconnect watcher.
        if not has_body:
            try:
                ev = await next_event(timeout_s=self.config.header_timeout_s)
                if not isinstance(ev, h11.EndOfMessage):
                    has_body = True
            except Exception:
                session.remove_stream(stream.stream_id)
                return True

        client_disconnected = asyncio.Event()
        body_too_large = asyncio.Event()
        body_done = asyncio.Event()
        if not has_body:
            body_done.set()

        req_task: asyncio.Task[None] | None = None
        disconnect_task: asyncio.Task[None] | None = None
        response_started = False
        should_close = close

        async def _forward_request_body() -> None:
            total = 0
            try:
                while True:
                    ev = await next_event()
                    if isinstance(ev, h11.Data):
                        data = bytes(ev.data)
                        if not data:
                            continue
                        total += len(data)
                        if total > self.config.max_body_bytes:
                            body_too_large.set()
                            try:
                                await session.send_control(
                                    make_stream_cancel(stream_id=stream.stream_id, reason="payload_too_large")
                                )
                            except Exception:
                                pass
                            return
                        offset = 0
                        while offset < len(data):
                            piece = data[offset : offset + MAX_DATA_CHUNK_BYTES]
                            offset += len(piece)
                            while stream.req_send_window <= 0:
                                stream.req_window_event.clear()
                                if stream.cancelled or session.closed:
                                    return
                                await stream.req_window_event.wait()
                            if stream.cancelled or session.closed:
                                return
                            stream.req_send_window -= len(piece)
                            await session.send_data(DATA_KIND_REQ_BODY, stream.stream_id, piece, eos=False)
                    elif isinstance(ev, h11.EndOfMessage):
                        if not stream.cancelled and not session.closed:
                            await session.send_control(make_req_end(stream_id=stream.stream_id))
                        return
                    else:
                        client_disconnected.set()
                        return
            except (h11.RemoteProtocolError, ConnectionError, OSError):
                client_disconnected.set()
            finally:
                body_done.set()

        async def _watch_client_disconnect() -> None:
            await body_done.wait()
            if body_too_large.is_set() or client_disconnected.is_set():
                return
            try:
                while True:
                    chunk = await reader.read(1)
                    if not chunk:
                        client_disconnected.set()
                        return
                    # Preserve pipelined bytes for a subsequent HTTP/1.1 keep-alive cycle.
                    pending.extend(chunk)
                    if len(pending) >= MAX_HEADER_BLOCK_BYTES:
                        return
            except (ConnectionError, OSError):
                client_disconnected.set()
            except asyncio.CancelledError:
                raise

        try:
            await session.send_control(
                make_req_head(
                    stream_id=stream.stream_id,
                    method=method,
                    path=target if target.startswith("/") else f"/{target}",
                    headers=sanitized_headers,
                    has_body=has_body,
                    client_ip=client_ip,
                    forwarded_proto=effective_proto,
                    forwarded_host=raw_host or f"{slug}.{self.config.domain}",
                )
            )
        except Exception:
            session.remove_stream(stream.stream_id)
            await self._send_json(conn, writer, 503, {"error": "tunnel_offline", "slug": slug}, close=True)
            return True

        async def _stop_disconnect_watch() -> None:
            nonlocal disconnect_task
            if disconnect_task is not None:
                task = disconnect_task
                disconnect_task = None
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        try:
            if has_body:
                req_task = asyncio.create_task(_forward_request_body())
            disconnect_task = asyncio.create_task(_watch_client_disconnect())

            # Wait for res_head, racing against client disconnect, 413 body overflow, and timeout.
            first_item = await self._wait_stream_item(
                stream,
                client_disconnected=client_disconnected,
                body_too_large=body_too_large,
                timeout_s=self.config.response_head_timeout_s,
            )

            if first_item == ("_body_too_large", None):
                session.remove_stream(stream.stream_id)
                await self._send_json(conn, writer, 413, {"error": "payload_too_large"}, close=True)
                if not is_tls and writer.can_write_eof():
                    with contextlib.suppress(Exception):
                        writer.write_eof()
                await asyncio.sleep(0.01)
                return True
            if first_item == ("_client_disconnected", None):
                session.remove_stream(stream.stream_id)
                await self._send_stream_cancel(session, stream.stream_id, "client_disconnected")
                return True
            if first_item == ("_timeout", None):
                session.remove_stream(stream.stream_id)
                await self._send_stream_cancel(session, stream.stream_id, "response_timeout")
                await self._send_json(conn, writer, 504, {"error": "gateway_timeout"}, close=True)
                return True

            kind, payload = first_item
            if kind != "head":
                await self._send_json(conn, writer, 502, {"error": "tunnel_disconnected"}, close=True)
                return True

            status = int(payload["status"])
            res_headers = sanitize_response_headers(payload.get("headers") or [])
            allows_body = not (100 <= status < 200 or status in (204, 304) or method == "HEAD")
            expected_content_length: int | None = None
            for k, v in res_headers:
                if k.lower() == "content-length":
                    try:
                        parsed_cl = int(v.strip())
                        if parsed_cl >= 0:
                            expected_content_length = parsed_cl
                    except ValueError:
                        expected_content_length = None
                    break
            has_content_length = expected_content_length is not None

            out_headers: list[tuple[bytes, bytes]] = [
                (k.encode("latin-1"), v.encode("latin-1")) for k, v in res_headers
            ]
            if allows_body and not has_content_length:
                if http_version == b"1.1":
                    out_headers.append((b"transfer-encoding", b"chunked"))
                else:
                    should_close = True
            if should_close:
                out_headers.append((b"connection", b"close"))

            writer.write(conn.send(h11.Response(status_code=status, headers=out_headers)))
            await writer.drain()
            response_started = True

            sent_body_bytes = 0
            acked_bytes = 0
            window_ack_threshold = max(1, self.config.stream_window_bytes // 4)

            if not allows_body or expected_content_length == 0:
                await _stop_disconnect_watch()
                writer.write(conn.send(h11.EndOfMessage()))
                await writer.drain()
            else:
                while True:
                    item = await self._wait_stream_item(
                        stream,
                        client_disconnected=client_disconnected,
                        body_too_large=body_too_large,
                        timeout_s=None,
                    )
                    if item == ("_client_disconnected", None):
                        await self._send_stream_cancel(session, stream.stream_id, "client_disconnected")
                        return True
                    if item == ("_body_too_large", None):
                        return True
                    item_kind, item_payload = item
                    if item_kind == "body":
                        chunk_bytes, eos = item_payload
                        if chunk_bytes and allows_body:
                            sent_body_bytes += len(chunk_bytes)
                            complete_by_cl = (
                                expected_content_length is not None and sent_body_bytes >= expected_content_length
                            )
                            if eos or complete_by_cl:
                                await _stop_disconnect_watch()
                            writer.write(conn.send(h11.Data(data=chunk_bytes)))
                            if eos or complete_by_cl:
                                writer.write(conn.send(h11.EndOfMessage()))
                                await writer.drain()
                                break
                            await writer.drain()
                            acked_bytes += len(chunk_bytes)
                            if acked_bytes >= window_ack_threshold:
                                try:
                                    await session.send_control(
                                        make_stream_window(stream_id=stream.stream_id, delta=acked_bytes)
                                    )
                                except Exception:
                                    pass
                                acked_bytes = 0
                        elif eos:
                            await _stop_disconnect_watch()
                            writer.write(conn.send(h11.EndOfMessage()))
                            await writer.drain()
                            break
                    elif item_kind == "end":
                        await _stop_disconnect_watch()
                        writer.write(conn.send(h11.EndOfMessage()))
                        await writer.drain()
                        break
                    elif item_kind == "cancel":
                        # Mid-stream cancellation from tunnel: close socket so client does not see clean EOF.
                        return True

            if req_task is not None and not req_task.done():
                if body_done.is_set():
                    await req_task
                else:
                    should_close = True
            return should_close
        except (ConnectionError, OSError):
            await self._send_stream_cancel(session, stream.stream_id, "client_disconnected")
            return True
        finally:
            await _stop_disconnect_watch()
            if req_task is not None and not req_task.done():
                req_task.cancel()
                try:
                    await req_task
                except asyncio.CancelledError:
                    pass
            session.remove_stream(stream.stream_id)
            logger.debug(
                "relay_stream_closed slug=%s stream_id=%d response_started=%s",
                slug,
                stream.stream_id,
                response_started,
            )

    async def _wait_stream_item(
        self,
        stream: _ActiveStream,
        *,
        client_disconnected: asyncio.Event,
        body_too_large: asyncio.Event,
        timeout_s: float | None,
    ) -> tuple[str, Any]:
        if body_too_large.is_set():
            return ("_body_too_large", None)
        if client_disconnected.is_set():
            return ("_client_disconnected", None)
        if not stream.res_queue.empty():
            return stream.res_queue.get_nowait()

        q_task = asyncio.create_task(stream.res_queue.get())
        dc_task = asyncio.create_task(client_disconnected.wait())
        btl_task = asyncio.create_task(body_too_large.wait())
        tasks = {q_task, dc_task, btl_task}
        try:
            done, pending_tasks = await asyncio.wait(tasks, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
            for t in pending_tasks:
                t.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            if not done:
                return ("_timeout", None)
            if btl_task in done:
                return ("_body_too_large", None)
            if dc_task in done:
                return ("_client_disconnected", None)
            return q_task.result()
        except BaseException:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    @staticmethod
    async def _send_stream_cancel(session: _TunnelSession, stream_id: int, reason: str) -> None:
        try:
            await session.send_control(make_stream_cancel(stream_id=stream_id, reason=reason))
        except Exception:
            pass
