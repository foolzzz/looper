"""Outbound reverse-tunnel client (``RelayClient``) and enrollment helper for ``looper serve``.

Maintains a persistent outbound WebSocket connection to a ``looper relay serve`` node,
multiplexes incoming ``looper-relay/v1`` streams to the local ``looper serve`` loopback
listener via ``httpx.AsyncClient.stream()``, forwards response bytes via ``aiter_raw()``
with zero buffering (preserving SSE flush latency), and cancels local streams immediately
when ``stream_cancel`` arrives.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import random
import ssl
import urllib.parse
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx
import websockets.asyncio.client
import websockets.exceptions

from .protocol import (
    DATA_KIND_REQ_BODY,
    DATA_KIND_RES_BODY,
    DEFAULT_STREAM_WINDOW_BYTES,
    HEADER_RELAY_GENERATION,
    HEADER_RELAY_TOKEN,
    MAX_DATA_CHUNK_BYTES,
    WS_CLOSE_REVOKED,
    DataFrame,
    ProtocolError,
    decode_control,
    decode_data_frame,
    decode_http_envelope,
    encode_control,
    encode_data_frame,
    encode_http_control_envelope,
    encode_http_data_envelope,
    make_res_end,
    make_res_head,
    make_stream_cancel,
    make_stream_window,
    sanitize_request_headers,
    sanitize_response_headers,
    validate_slug,
)
from .server import is_loopback_host

logger = logging.getLogger(__name__)


class RelayEnrollError(RuntimeError):
    """Raised when ``POST /v1/enroll`` fails."""

    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        self.status_code = status_code
        self.error_code = error_code
        super().__init__(message)


class _HttpTunnelAuthError(RuntimeError):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"HTTP tunnel unauthorized ({status_code})")


class _WsPostHandshakeBlockedError(RuntimeError):
    """Raised when an intermediate gateway accepts WS 101 + hello but rejects client WS frames."""


def normalize_relay_transport(raw: str | None) -> str:
    """Normalize a transport selector into ``'auto'``, ``'ws'``, or ``'https'``."""
    cleaned = (raw or "auto").strip().lower()
    if cleaned in ("", "auto"):
        return "auto"
    if cleaned in ("ws", "wss", "websocket"):
        return "ws"
    if cleaned in ("http", "https", "sse"):
        return "https"
    raise ValueError(f"relay transport must be 'auto', 'ws', or 'https', got {raw!r}")


@dataclass(frozen=True)
class RelayClientConfig:
    """Configuration for ``RelayClient``."""

    relay_url: str
    slug: str
    token: str
    local_port: int = 8767
    local_host: str = "127.0.0.1"
    local_scheme: str = "http"
    local_verify: bool | ssl.SSLContext = True
    relay_verify: bool | ssl.SSLContext = True
    transport: str = "auto"
    public_url: str | None = None
    backoff_initial_s: float = 1.0
    backoff_max_s: float = 30.0
    auth_failed_backoff_s: float = 60.0
    connect_timeout_s: float = 15.0
    ping_interval_s: float = 20.0
    ping_timeout_s: float = 10.0
    connect_host: str | None = None
    connect_port: int | None = None
    extra_headers: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_slug(self.slug)
        if not self.token or not self.token.strip():
            raise ValueError("relay token must be non-empty")
        parsed = urllib.parse.urlsplit(self.relay_url)
        if parsed.scheme.lower() not in ("ws", "wss", "http", "https") or not parsed.hostname:
            raise ValueError(
                f"relay_url must be a ws://, wss://, http://, or https:// URL, got {self.relay_url!r}"
            )
        object.__setattr__(self, "transport", normalize_relay_transport(self.transport))
        if not (1 <= self.local_port <= 65535):
            raise ValueError(f"local_port must be 1..65535, got {self.local_port}")
        if self.local_scheme not in ("http", "https"):
            raise ValueError(f"local_scheme must be 'http' or 'https', got {self.local_scheme!r}")


@dataclass
class _ClientStream:
    stream_id: int
    req_body_queue: asyncio.Queue[bytes | None] = field(default_factory=asyncio.Queue)
    res_send_window: int = DEFAULT_STREAM_WINDOW_BYTES
    res_window_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    cancelled: bool = False

    def __post_init__(self) -> None:
        if self.res_send_window > 0:
            self.res_window_event.set()

    def add_res_window(self, delta: int) -> None:
        self.res_send_window += delta
        if self.res_send_window > 0:
            self.res_window_event.set()


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _build_enroll_url(relay_url: str) -> str:
    """Normalize a relay HTTP(S) or WS(S) URL to ``<http|https>://<netloc>[<base_path>]/v1/enroll``."""
    parsed = urllib.parse.urlsplit(relay_url.strip())
    scheme_map = {"https": "https", "http": "http", "wss": "https", "ws": "http"}
    scheme = scheme_map.get(parsed.scheme.lower())
    if scheme is None or not parsed.netloc:
        raise ValueError(f"invalid relay URL: {relay_url!r}")
    clean_path = parsed.path.rstrip("/")
    if clean_path.endswith("/v1/enroll") or clean_path.endswith("/enroll"):
        enroll_path = clean_path
    elif clean_path.endswith("/v1/tunnel"):
        enroll_path = clean_path[: -len("/v1/tunnel")] + "/v1/enroll"
    elif clean_path.endswith("/tunnel"):
        enroll_path = clean_path[: -len("/tunnel")] + "/enroll"
    elif clean_path:
        enroll_path = f"{clean_path}/v1/enroll"
    else:
        enroll_path = "/v1/enroll"
    return urllib.parse.urlunsplit((scheme, parsed.netloc, enroll_path, "", ""))


def _format_host_port(host: str, port: int) -> str:
    clean = host.strip()
    if ":" in clean and not clean.startswith("["):
        return f"[{clean}]:{port}"
    return f"{clean}:{port}"


async def enroll_remote(
    relay_http_url: str,
    slug: str,
    join_secret: str,
    *,
    timeout: float = 15.0,
    extra_headers: Mapping[str, str] | None = None,
    verify: bool | ssl.SSLContext = True,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Self-enroll ``slug`` against ``POST [<base_path>]/v1/enroll`` using a one-time ``join_secret``."""
    validated_slug = validate_slug(slug.strip().lower())
    if not join_secret or not join_secret.strip():
        raise ValueError("join_secret must be non-empty")
    url = _build_enroll_url(relay_http_url)
    headers = {"Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    parsed = urllib.parse.urlsplit(url)
    trust_env = not is_loopback_host(parsed.hostname or "")
    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        trust_env=trust_env,
        verify=verify,
        transport=transport,
    ) as client:
        resp = await client.post(
            url,
            headers=headers,
            content=json.dumps({"slug": validated_slug, "join_secret": join_secret.strip()}).encode("utf-8"),
        )
    try:
        payload = resp.json()
    except Exception:
        payload = {}
    if not (200 <= resp.status_code < 300):
        err_code = str(payload.get("error") or f"http_{resp.status_code}")
        detail = str(payload.get("detail") or err_code)
        raise RelayEnrollError(resp.status_code, err_code, f"relay enroll failed ({resp.status_code}): {detail}")
    if not isinstance(payload, dict) or not payload.get("token"):
        raise RelayEnrollError(resp.status_code, "invalid_response", "relay enroll response missing token")
    return payload


class _WsTunnelSender:
    def __init__(self, ws: Any, lock: asyncio.Lock) -> None:
        self._ws = ws
        self._lock = lock

    async def send_control(self, frame: dict[str, Any]) -> None:
        text = encode_control(frame)
        async with self._lock:
            await self._ws.send(text)

    async def send_data(self, kind: int, stream_id: int, payload: bytes, *, eos: bool = False) -> None:
        encoded = encode_data_frame(kind, stream_id, payload, eos=eos)
        async with self._lock:
            await self._ws.send(encoded)


class _HttpTunnelSender:
    def __init__(self, queue: asyncio.Queue[str | None]) -> None:
        self._queue = queue
        self.closed = False

    async def send_control(self, frame: dict[str, Any]) -> None:
        if self.closed:
            raise ConnectionError("HTTP tunnel sender closed")
        self._queue.put_nowait(encode_http_control_envelope(frame))

    async def send_data(self, kind: int, stream_id: int, payload: bytes, *, eos: bool = False) -> None:
        if self.closed:
            raise ConnectionError("HTTP tunnel sender closed")
        self._queue.put_nowait(encode_http_data_envelope(kind, stream_id, payload, eos=eos))


class RelayClient:
    """Background outbound WSS / HTTPS long-connection client forwarding ``looper-relay/v1`` streams."""

    def __init__(self, config: RelayClientConfig) -> None:
        self.config = config
        self._state: str = "stopped"
        self._public_url: str | None = config.public_url
        self._connected_since: str | None = None
        self._reconnect_count: int = 0
        self._last_error: str | None = None
        self._generation: int | None = None
        self._window_bytes: int = DEFAULT_STREAM_WINDOW_BYTES
        self._active_transport: str | None = None
        self._auto_prefer_http: bool = False
        self._resolved_tunnel_path: str | None = None

        self._stop_event = asyncio.Event()
        self._connected_event = asyncio.Event()
        self._supervisor_task: asyncio.Task[None] | None = None
        self._streams: dict[int, _ClientStream] = {}
        self._ws_write_lock = asyncio.Lock()
        self._http: httpx.AsyncClient | None = None

    @property
    def local_base_url(self) -> str:
        host = self.config.local_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{self.config.local_scheme}://{host}:{self.config.local_port}"

    def status_snapshot(self) -> dict[str, Any]:
        """Read-only status dictionary suitable for ``remote_access.status`` (never contains secrets)."""
        return {
            "state": self._state,
            "public_url": self._public_url,
            "connected_since": self._connected_since,
            "active_streams": len(self._streams),
            "reconnect_count": self._reconnect_count,
            "last_error": self._last_error,
            "transport": self.config.transport,
            "active_transport": self._active_transport,
        }

    async def start(self) -> None:
        if self._supervisor_task is not None and not self._supervisor_task.done():
            return
        self._stop_event.clear()
        self._connected_event.clear()
        self._http = httpx.AsyncClient(
            base_url=self.local_base_url,
            verify=self.config.local_verify,
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
        )
        self._set_state("connecting")
        self._supervisor_task = asyncio.create_task(self._run_loop(), name=f"relay-client-{self.config.slug}")

    async def stop(self) -> None:
        self._stop_event.set()
        self._connected_event.clear()
        if self._supervisor_task is not None:
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except asyncio.CancelledError:
                pass
            self._supervisor_task = None
        await self._cancel_all_streams()
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        self._connected_since = None
        self._set_state("stopped")

    async def wait_connected(self, timeout: float = 10.0) -> bool:
        try:
            async with asyncio.timeout(timeout):
                await self._connected_event.wait()
            return True
        except TimeoutError:
            return False

    def _set_state(self, new_state: str, *, error: str | None = None) -> None:
        prev = self._state
        self._state = new_state
        if error is not None:
            self._last_error = error
        elif new_state == "connected":
            self._last_error = None
        if prev != new_state:
            logger.info(
                "relay_client_state state=%s slug=%s reconnect_count=%d error=%s",
                new_state,
                self.config.slug,
                self._reconnect_count,
                self._last_error or "-",
            )

    async def _run_loop(self) -> None:
        attempt = 0
        try:
            while not self._stop_event.is_set():
                auth_failed = False
                try:
                    if attempt > 0:
                        self._set_state("reconnecting")
                    close_code = await self._connect_and_serve_once()
                    if close_code == WS_CLOSE_REVOKED:
                        auth_failed = True
                        self._set_state("auth_failed", error="revoked")
                    elif not self._stop_event.is_set():
                        self._reconnect_count += 1
                        self._set_state("reconnecting", error=f"closed_{close_code}")
                except _HttpTunnelAuthError as exc:
                    auth_failed = True
                    self._reconnect_count += 1
                    self._set_state("auth_failed", error=f"http_{exc.status_code}")
                except websockets.exceptions.InvalidStatus as exc:
                    status = exc.response.status_code
                    if status in (401, 403):
                        auth_failed = True
                        self._reconnect_count += 1
                        self._set_state("auth_failed", error=f"http_{status}")
                    else:
                        self._reconnect_count += 1
                        self._set_state("reconnecting", error=f"http_{status}")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._reconnect_count += 1
                    self._set_state("reconnecting", error=type(exc).__name__)
                finally:
                    self._connected_event.clear()
                    self._connected_since = None
                    self._active_transport = None
                    await self._cancel_all_streams()

                if self._stop_event.is_set():
                    break

                if auth_failed:
                    attempt = 0
                    delay = self.config.auth_failed_backoff_s * random.uniform(0.9, 1.1)
                else:
                    attempt += 1
                    base = min(self.config.backoff_max_s, self.config.backoff_initial_s * (2 ** (attempt - 1)))
                    delay = base * random.uniform(0.7, 1.3)

                try:
                    async with asyncio.timeout(delay):
                        await self._stop_event.wait()
                    break
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            raise

    def _build_tunnel_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "X-Looper-Relay-Slug": self.config.slug,
            "X-Looper-Relay-Token": self.config.token,
        }
        has_custom_auth = any(k.lower() == "authorization" for k in self.config.extra_headers)
        if not has_custom_auth:
            headers["Authorization"] = f"Bearer {self.config.token}"
        for k, v in self.config.extra_headers.items():
            headers[k] = v
        return headers

    def _ws_tunnel_url(self, *, path_override: str | None = None) -> str:
        parsed = urllib.parse.urlsplit(self.config.relay_url)
        ws_scheme = "wss" if parsed.scheme.lower() in ("wss", "https") else "ws"
        path = path_override or self._resolved_tunnel_path or parsed.path or "/v1/tunnel"
        return urllib.parse.urlunsplit((ws_scheme, parsed.netloc, path, parsed.query, ""))

    def _http_tunnel_base_and_headers(self, *, path_override: str | None = None) -> tuple[str, dict[str, str], bool]:
        parsed = urllib.parse.urlsplit(self.config.relay_url)
        http_scheme = "https" if parsed.scheme.lower() in ("wss", "https") else "http"
        path = (path_override or self._resolved_tunnel_path or parsed.path or "/v1/tunnel").rstrip("/")
        headers = self._build_tunnel_headers()
        if self.config.connect_host is not None and self.config.connect_port is not None:
            netloc = _format_host_port(self.config.connect_host, int(self.config.connect_port))
            if parsed.netloc and not any(k.lower() == "host" for k in headers):
                headers["Host"] = parsed.netloc
            target_host = self.config.connect_host
        else:
            netloc = parsed.netloc
            target_host = parsed.hostname or ""
        trust_env = not is_loopback_host(target_host)
        base_url = urllib.parse.urlunsplit((http_scheme, netloc, path, "", ""))
        return base_url, headers, trust_env

    def _ws_ssl_arg(self, ws_url: str) -> Any:
        parsed = urllib.parse.urlsplit(ws_url)
        if parsed.scheme != "wss":
            return None
        if isinstance(self.config.relay_verify, ssl.SSLContext):
            return self.config.relay_verify
        if self.config.relay_verify is False:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        return True

    async def _connect_and_serve_once(self) -> int:
        mode = self.config.transport
        if mode == "https":
            return await self._connect_and_serve_http_once()
        if mode == "ws":
            return await self._connect_and_serve_ws_once()
        # mode == "auto": prefer WebSocket, auto-fallback to HTTPS long-connection when an outer gateway
        # blocks or strips WebSocket Upgrade (non-auth HTTP status or invalid handshake).
        if self._auto_prefer_http:
            return await self._connect_and_serve_http_once()
        try:
            return await self._connect_and_serve_ws_once()
        except websockets.exceptions.InvalidStatus as exc:
            status = exc.response.status_code
            if status in (401, 403, 429, 503):
                raise
            logger.info(
                "relay_ws_upgrade_blocked_falling_back_to_https slug=%s status=%d",
                self.config.slug,
                status,
            )
            self._auto_prefer_http = True
            return await self._connect_and_serve_http_once()
        except websockets.exceptions.InvalidHandshake as exc:
            logger.info(
                "relay_ws_upgrade_blocked_falling_back_to_https slug=%s error=%s",
                self.config.slug,
                type(exc).__name__,
            )
            self._auto_prefer_http = True
            return await self._connect_and_serve_http_once()
        except (_WsPostHandshakeBlockedError, ProtocolError) as exc:
            logger.info(
                "relay_ws_frame_blocked_falling_back_to_https slug=%s error=%s",
                self.config.slug,
                exc,
            )
            self._auto_prefer_http = True
            return await self._connect_and_serve_http_once()

    async def _serve_ws_connection(self, ws: Any) -> int:
        async with asyncio.timeout(self.config.connect_timeout_s):
            raw_hello = await ws.recv()
        if not isinstance(raw_hello, str):
            raise ProtocolError("expected text hello control frame")
        hello = decode_control(raw_hello)
        if hello.get("type") != "hello":
            raise ProtocolError(f"expected hello control frame, got {hello.get('type')!r}")
        if self.config.transport == "auto":
            # Probe client->server binary frame + RFC 6455 ping before announcing connected so L7 WAFs
            # that allow 101 + hello but reject client WebSocket frames trigger clean HTTPS fallback.
            try:
                await ws.send(encode_data_frame(DATA_KIND_RES_BODY, 0x7FFFFFFF, b"", eos=True))
                pong_waiter = await ws.ping()
                async with asyncio.timeout(min(5.0, self.config.connect_timeout_s)):
                    await pong_waiter
            except websockets.exceptions.ConnectionClosed as exc:
                if exc.rcvd is not None and exc.rcvd.code == WS_CLOSE_REVOKED:
                    return WS_CLOSE_REVOKED
                raise _WsPostHandshakeBlockedError(
                    f"ws closed on post-handshake frame probe ({exc.rcvd.code if exc.rcvd else 'eof'})"
                ) from exc
            except TimeoutError as exc:
                raise _WsPostHandshakeBlockedError("ws ping timed out on post-handshake frame probe") from exc

        self._generation = int(hello.get("generation") or 0)
        self._window_bytes = int(hello.get("window_bytes") or DEFAULT_STREAM_WINDOW_BYTES)
        if not self.config.public_url and hello.get("public_url"):
            self._public_url = str(hello["public_url"])
        self._active_transport = "ws"
        self._connected_since = _utc_now_iso()
        self._set_state("connected")
        self._connected_event.set()

        sender = _WsTunnelSender(ws, self._ws_write_lock)
        try:
            async for message in ws:
                if isinstance(message, str):
                    await self._handle_control_frame(sender, decode_control(message))
                elif isinstance(message, (bytes, bytearray)):
                    await self._handle_binary_frame(decode_data_frame(message))
        except websockets.exceptions.ConnectionClosed as exc:
            return exc.rcvd.code if exc.rcvd is not None else 1006
        return ws.close_code or 1000

    async def _connect_and_serve_ws_once(self) -> int:
        headers = self._build_tunnel_headers()
        ws_url = self._ws_tunnel_url()
        parsed = urllib.parse.urlsplit(ws_url)
        connect_kwargs: dict[str, Any] = {
            "additional_headers": headers,
            "compression": None,
            "open_timeout": self.config.connect_timeout_s,
            "ping_interval": self.config.ping_interval_s,
            "ping_timeout": self.config.ping_timeout_s,
            "max_size": 1024 * 1024,
        }
        ssl_arg = self._ws_ssl_arg(ws_url)
        if ssl_arg is not None:
            connect_kwargs["ssl"] = ssl_arg
        target_host = self.config.connect_host or parsed.hostname or ""
        if is_loopback_host(target_host):
            connect_kwargs["proxy"] = None
        if self.config.connect_host is not None:
            connect_kwargs["host"] = self.config.connect_host
        if self.config.connect_port is not None:
            connect_kwargs["port"] = self.config.connect_port

        try:
            async with websockets.asyncio.client.connect(ws_url, **connect_kwargs) as ws:
                return await self._serve_ws_connection(ws)
        except websockets.exceptions.InvalidStatus as exc:
            ws_path = parsed.path.rstrip("/")
            if exc.response.status_code == 404 and not ws_path.endswith("/v1/tunnel"):
                fallback_path = f"{ws_path}/v1/tunnel"
                fallback_url = self._ws_tunnel_url(path_override=fallback_path)
                async with websockets.asyncio.client.connect(fallback_url, **connect_kwargs) as ws:
                    self._resolved_tunnel_path = fallback_path
                    return await self._serve_ws_connection(ws)
            raise

    async def _serve_http_stream_response(
        self,
        tunnel_http: httpx.AsyncClient,
        resp: httpx.Response,
        send_url: str,
        headers: dict[str, str],
    ) -> int:
        uplink_queue: asyncio.Queue[str | None] = asyncio.Queue()
        sender = _HttpTunnelSender(uplink_queue)
        uplink_error: list[BaseException] = []
        close_code = 1006

        lines_iter = resp.aiter_lines()
        hello: dict[str, Any] | None = None
        async with asyncio.timeout(self.config.connect_timeout_s):
            async for raw_line in lines_iter:
                line = raw_line.strip()
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    payload_str = line[5:].lstrip()
                    kind, obj = decode_http_envelope(payload_str)
                    if kind != "control" or not isinstance(obj, dict) or obj.get("type") != "hello":
                        raise ProtocolError("expected hello control envelope on HTTP tunnel stream")
                    hello = obj
                    break
        if hello is None:
            raise ProtocolError("HTTP tunnel stream ended before hello")

        self._generation = int(hello.get("generation") or 0)
        self._window_bytes = int(hello.get("window_bytes") or DEFAULT_STREAM_WINDOW_BYTES)
        if not self.config.public_url and hello.get("public_url"):
            self._public_url = str(hello["public_url"])
        self._active_transport = "https"
        self._connected_since = _utc_now_iso()
        self._set_state("connected")
        self._connected_event.set()

        send_headers = {
            **headers,
            "Content-Type": "application/x-ndjson",
            "X-Looper-Relay-Generation": str(self._generation),
        }

        post_timeout = httpx.Timeout(connect=10.0, read=15.0, write=15.0, pool=10.0)

        async def _uplink_loop() -> None:
            parsed_send = urllib.parse.urlsplit(send_url)
            send_trust_env = not is_loopback_host(parsed_send.hostname or "")
            try:
                async with httpx.AsyncClient(
                    verify=self.config.relay_verify,
                    trust_env=send_trust_env,
                    follow_redirects=True,
                    timeout=post_timeout,
                ) as uplink_http:
                    while True:
                        first = await uplink_queue.get()
                        if first is None:
                            return
                        batch = [first]
                        batch_bytes = len(first) + 1
                        while len(batch) < 64 and batch_bytes < 512 * 1024:
                            try:
                                nxt = uplink_queue.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                            if nxt is None:
                                break
                            batch.append(nxt)
                            batch_bytes += len(nxt) + 1
                        body = ("\n".join(batch) + "\n").encode("utf-8")
                        post_resp: httpx.Response | None = None
                        for attempt in range(2):
                            req_headers = send_headers if attempt == 0 else {**send_headers, "Connection": "close"}
                            try:
                                post_resp = await uplink_http.post(
                                    send_url, headers=req_headers, content=body, timeout=post_timeout
                                )
                                break
                            except (
                                httpx.RemoteProtocolError,
                                httpx.ReadError,
                                httpx.WriteError,
                                httpx.ConnectError,
                                httpx.TimeoutException,
                            ):
                                if attempt == 0:
                                    continue
                                raise
                        assert post_resp is not None
                        if post_resp.status_code in (401, 403):
                            uplink_error.append(_HttpTunnelAuthError(post_resp.status_code))
                            return
                        if post_resp.status_code >= 400:
                            uplink_error.append(
                                ConnectionError(f"HTTP tunnel send failed ({post_resp.status_code})")
                            )
                            return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("relay_http_uplink_error slug=%s error=%s", self.config.slug, exc or type(exc).__name__)
                uplink_error.append(exc)
            finally:
                if uplink_error:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass

        uplink_task = asyncio.create_task(_uplink_loop(), name=f"relay-http-uplink-{self.config.slug}")
        try:
            async for raw_line in lines_iter:
                if uplink_error:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith(": close "):
                    parts = line[len(": close "):].split(" ", 1)
                    try:
                        close_code = int(parts[0])
                    except ValueError:
                        close_code = 1000
                    break
                if line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    payload_str = line[5:].lstrip()
                    kind, obj = decode_http_envelope(payload_str)
                    if kind == "control":
                        assert isinstance(obj, dict)
                        await self._handle_control_frame(sender, obj)
                    else:
                        assert isinstance(obj, DataFrame)
                        await self._handle_binary_frame(obj)
        finally:
            sender.closed = True
            uplink_queue.put_nowait(None)
            uplink_task.cancel()
            try:
                await uplink_task
            except asyncio.CancelledError:
                pass
        if uplink_error:
            err = uplink_error[0]
            if isinstance(err, _HttpTunnelAuthError):
                raise err
            return 1006
        return close_code

    async def _connect_and_serve_http_once(self) -> int:
        base_url, headers, trust_env = self._http_tunnel_base_and_headers()
        read_timeout = max(30.0, self.config.ping_interval_s + self.config.ping_timeout_s + 15.0)
        async with httpx.AsyncClient(
            verify=self.config.relay_verify,
            trust_env=trust_env,
            follow_redirects=True,
            timeout=httpx.Timeout(connect=self.config.connect_timeout_s, read=read_timeout, write=30.0, pool=10.0),
        ) as tunnel_http:
            retry_with_default_suffix = False
            async with tunnel_http.stream("GET", f"{base_url}/stream", headers=headers) as resp:
                if resp.status_code in (401, 403):
                    raise _HttpTunnelAuthError(resp.status_code)
                if resp.status_code == 404 and not base_url.endswith("/v1/tunnel"):
                    retry_with_default_suffix = True
                elif resp.status_code != 200:
                    raise ConnectionError(f"HTTP tunnel stream failed with status {resp.status_code}")
                else:
                    return await self._serve_http_stream_response(tunnel_http, resp, f"{base_url}/send", headers)

            if retry_with_default_suffix:
                cur_path = urllib.parse.urlsplit(base_url).path.rstrip("/")
                fallback_path = f"{cur_path}/v1/tunnel"
                fallback_base, headers, _ = self._http_tunnel_base_and_headers(path_override=fallback_path)
                async with tunnel_http.stream("GET", f"{fallback_base}/stream", headers=headers) as resp:
                    if resp.status_code in (401, 403):
                        raise _HttpTunnelAuthError(resp.status_code)
                    if resp.status_code != 200:
                        raise ConnectionError(f"HTTP tunnel stream failed with status {resp.status_code}")
                    self._resolved_tunnel_path = fallback_path
                    return await self._serve_http_stream_response(
                        tunnel_http, resp, f"{fallback_base}/send", headers
                    )
        return 1006

    async def _handle_control_frame(self, sender: Any, frame: dict[str, Any]) -> None:
        ftype = frame["type"]
        if ftype == "req_head":
            stream_id = int(frame["stream_id"])
            stream = _ClientStream(stream_id=stream_id, res_send_window=self._window_bytes)
            self._streams[stream_id] = stream
            stream.task = asyncio.create_task(
                self._forward_stream(sender, stream, frame),
                name=f"relay-stream-{self.config.slug}-{stream_id}",
            )
        elif ftype == "req_end":
            stream = self._streams.get(int(frame["stream_id"]))
            if stream is not None and not stream.cancelled:
                stream.req_body_queue.put_nowait(None)
        elif ftype == "stream_cancel":
            await self._cancel_stream(int(frame["stream_id"]))
        elif ftype == "stream_window":
            stream = self._streams.get(int(frame["stream_id"]))
            if stream is not None and not stream.cancelled:
                stream.add_res_window(int(frame["delta"]))

    async def _handle_binary_frame(self, df: Any) -> None:
        if df.kind != DATA_KIND_REQ_BODY:
            raise ProtocolError(f"unexpected binary frame kind from relay server: 0x{df.kind:02x}")
        stream = self._streams.get(df.stream_id)
        if stream is None or stream.cancelled:
            return
        if df.payload:
            stream.req_body_queue.put_nowait(df.payload)
        if df.eos:
            stream.req_body_queue.put_nowait(None)

    async def _cancel_stream(self, stream_id: int) -> None:
        stream = self._streams.pop(stream_id, None)
        if stream is None:
            return
        stream.cancelled = True
        stream.res_window_event.set()
        stream.req_body_queue.put_nowait(None)
        if stream.task is not None and not stream.task.done():
            stream.task.cancel()
            try:
                await stream.task
            except asyncio.CancelledError:
                pass

    async def _cancel_all_streams(self) -> None:
        streams = list(self._streams.values())
        self._streams.clear()
        for s in streams:
            s.cancelled = True
            s.res_window_event.set()
            s.req_body_queue.put_nowait(None)
            if s.task is not None and not s.task.done():
                s.task.cancel()
        tasks = [s.task for s in streams if s.task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _forward_stream(self, sender: Any, stream: _ClientStream, req_head: dict[str, Any]) -> None:
        assert self._http is not None
        method = str(req_head["method"])
        path = str(req_head["path"])
        has_body = bool(req_head.get("has_body"))
        forwarded_proto = str(req_head.get("forwarded_proto") or "https")
        forwarded_for = str(req_head.get("client_ip") or "")
        forwarded_host = str(req_head.get("forwarded_host") or "")

        sanitized = sanitize_request_headers(
            req_head.get("headers") or [],
            forwarded_proto=forwarded_proto,
            forwarded_for=forwarded_for,
            forwarded_host=forwarded_host,
            strip_host=True,
        )
        # Preserve client's Accept-Encoding without letting httpx auto-inject gzip behind raw streaming.
        if not any(k.lower() == "accept-encoding" for k, _ in sanitized):
            sanitized.append(("accept-encoding", "identity"))

        window_ack_threshold = max(1, self._window_bytes // 4)

        async def _req_body_iter() -> AsyncIterator[bytes]:
            consumed = 0
            while True:
                chunk = await stream.req_body_queue.get()
                if chunk is None:
                    return
                yield chunk
                consumed += len(chunk)
                if consumed >= window_ack_threshold and not stream.cancelled:
                    try:
                        await sender.send_control(make_stream_window(stream_id=stream.stream_id, delta=consumed))
                    except Exception:
                        pass
                    consumed = 0

        res_head_sent = False
        try:
            content = _req_body_iter() if has_body else None
            async with self._http.stream(method, path, headers=sanitized, content=content) as resp:
                raw_res_headers = sanitize_response_headers(resp.headers.raw)
                await sender.send_control(
                    make_res_head(
                        stream_id=stream.stream_id,
                        status=resp.status_code,
                        headers=raw_res_headers,
                        reason=resp.reason_phrase or "",
                    )
                )
                res_head_sent = True

                async for chunk in resp.aiter_raw():
                    if not chunk:
                        continue
                    offset = 0
                    while offset < len(chunk):
                        piece = chunk[offset : offset + MAX_DATA_CHUNK_BYTES]
                        offset += len(piece)
                        while stream.res_send_window <= 0:
                            stream.res_window_event.clear()
                            if stream.cancelled:
                                return
                            await stream.res_window_event.wait()
                        if stream.cancelled:
                            return
                        stream.res_send_window -= len(piece)
                        await sender.send_data(DATA_KIND_RES_BODY, stream.stream_id, piece, eos=False)

                if not stream.cancelled:
                    await sender.send_control(make_res_end(stream_id=stream.stream_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("relay_local_forward_error stream_id=%d error=%s", stream.stream_id, exc)
            if not stream.cancelled:
                try:
                    if not res_head_sent:
                        err_body = json.dumps({"error": "upstream_unavailable"}).encode("utf-8")
                        await sender.send_control(
                            make_res_head(
                                stream_id=stream.stream_id,
                                status=502,
                                headers=[
                                    ("content-type", "application/json"),
                                    ("content-length", str(len(err_body))),
                                ],
                            )
                        )
                        await sender.send_data(DATA_KIND_RES_BODY, stream.stream_id, err_body, eos=True)
                    else:
                        await sender.send_control(
                            make_stream_cancel(stream_id=stream.stream_id, reason="upstream_error")
                        )
                except Exception:
                    pass
        finally:
            self._streams.pop(stream.stream_id, None)
