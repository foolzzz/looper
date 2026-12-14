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
    MAX_DATA_CHUNK_BYTES,
    WS_CLOSE_REVOKED,
    ProtocolError,
    decode_control,
    decode_data_frame,
    encode_control,
    encode_data_frame,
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
        if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
            raise ValueError(f"relay_url must be a ws:// or wss:// URL, got {self.relay_url!r}")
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
    """Normalize a relay HTTP(S) or WS(S) URL to ``<http|https>://<netloc>/v1/enroll``."""
    parsed = urllib.parse.urlsplit(relay_url.strip())
    scheme_map = {"https": "https", "http": "http", "wss": "https", "ws": "http"}
    scheme = scheme_map.get(parsed.scheme.lower())
    if scheme is None or not parsed.netloc:
        raise ValueError(f"invalid relay URL: {relay_url!r}")
    return urllib.parse.urlunsplit((scheme, parsed.netloc, "/v1/enroll", "", ""))


async def enroll_remote(
    relay_http_url: str,
    slug: str,
    join_secret: str,
    *,
    timeout: float = 15.0,
    extra_headers: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Self-enroll ``slug`` against ``POST /v1/enroll`` using a one-time ``join_secret``."""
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


class RelayClient:
    """Background outbound WSS client forwarding ``looper-relay/v1`` streams to local ``looper serve``."""

    def __init__(self, config: RelayClientConfig) -> None:
        self.config = config
        self._state: str = "stopped"
        self._public_url: str | None = config.public_url
        self._connected_since: str | None = None
        self._reconnect_count: int = 0
        self._last_error: str | None = None
        self._generation: int | None = None
        self._window_bytes: int = DEFAULT_STREAM_WINDOW_BYTES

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
                        self._set_state("reconnecting", error=f"ws_closed_{close_code}")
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

    async def _connect_and_serve_once(self) -> int:
        headers = {
            "Authorization": f"Bearer {self.config.token}",
            "X-Looper-Relay-Slug": self.config.slug,
        }
        for k, v in self.config.extra_headers.items():
            headers[k] = v

        parsed = urllib.parse.urlsplit(self.config.relay_url)
        connect_kwargs: dict[str, Any] = {
            "additional_headers": headers,
            "compression": None,
            "open_timeout": self.config.connect_timeout_s,
            "ping_interval": self.config.ping_interval_s,
            "ping_timeout": self.config.ping_timeout_s,
            "max_size": 1024 * 1024,
        }
        target_host = self.config.connect_host or parsed.hostname or ""
        if is_loopback_host(target_host):
            connect_kwargs["proxy"] = None
        if self.config.connect_host is not None:
            connect_kwargs["host"] = self.config.connect_host
        if self.config.connect_port is not None:
            connect_kwargs["port"] = self.config.connect_port

        async with websockets.asyncio.client.connect(self.config.relay_url, **connect_kwargs) as ws:
            # Expect initial `hello` control frame from relay server.
            async with asyncio.timeout(self.config.connect_timeout_s):
                raw_hello = await ws.recv()
            if not isinstance(raw_hello, str):
                raise ProtocolError("expected text hello control frame")
            hello = decode_control(raw_hello)
            if hello.get("type") != "hello":
                raise ProtocolError(f"expected hello control frame, got {hello.get('type')!r}")
            self._generation = int(hello.get("generation") or 0)
            self._window_bytes = int(hello.get("window_bytes") or DEFAULT_STREAM_WINDOW_BYTES)
            if not self.config.public_url and hello.get("public_url"):
                self._public_url = str(hello["public_url"])
            self._connected_since = _utc_now_iso()
            self._set_state("connected")
            self._connected_event.set()

            try:
                async for message in ws:
                    if isinstance(message, str):
                        await self._handle_control_frame(ws, decode_control(message))
                    elif isinstance(message, (bytes, bytearray)):
                        await self._handle_binary_frame(decode_data_frame(message))
            except websockets.exceptions.ConnectionClosed as exc:
                return exc.rcvd.code if exc.rcvd is not None else 1006
            return ws.close_code or 1000

    async def _ws_send_control(self, ws: Any, frame: dict[str, Any]) -> None:
        text = encode_control(frame)
        async with self._ws_write_lock:
            await ws.send(text)

    async def _ws_send_data(self, ws: Any, kind: int, stream_id: int, payload: bytes, *, eos: bool = False) -> None:
        encoded = encode_data_frame(kind, stream_id, payload, eos=eos)
        async with self._ws_write_lock:
            await ws.send(encoded)

    async def _handle_control_frame(self, ws: Any, frame: dict[str, Any]) -> None:
        ftype = frame["type"]
        if ftype == "req_head":
            stream_id = int(frame["stream_id"])
            stream = _ClientStream(stream_id=stream_id, res_send_window=self._window_bytes)
            self._streams[stream_id] = stream
            stream.task = asyncio.create_task(
                self._forward_stream(ws, stream, frame),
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

    async def _forward_stream(self, ws: Any, stream: _ClientStream, req_head: dict[str, Any]) -> None:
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
                        await self._ws_send_control(ws, make_stream_window(stream_id=stream.stream_id, delta=consumed))
                    except Exception:
                        pass
                    consumed = 0

        res_head_sent = False
        try:
            content = _req_body_iter() if has_body else None
            async with self._http.stream(method, path, headers=sanitized, content=content) as resp:
                raw_res_headers = sanitize_response_headers(resp.headers.raw)
                await self._ws_send_control(
                    ws,
                    make_res_head(
                        stream_id=stream.stream_id,
                        status=resp.status_code,
                        headers=raw_res_headers,
                        reason=resp.reason_phrase or "",
                    ),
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
                        await self._ws_send_data(ws, DATA_KIND_RES_BODY, stream.stream_id, piece, eos=False)

                if not stream.cancelled:
                    await self._ws_send_control(ws, make_res_end(stream_id=stream.stream_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("relay_local_forward_error stream_id=%d error=%s", stream.stream_id, exc)
            if not stream.cancelled:
                try:
                    if not res_head_sent:
                        err_body = json.dumps({"error": "upstream_unavailable"}).encode("utf-8")
                        await self._ws_send_control(
                            ws,
                            make_res_head(
                                stream_id=stream.stream_id,
                                status=502,
                                headers=[
                                    ("content-type", "application/json"),
                                    ("content-length", str(len(err_body))),
                                ],
                            ),
                        )
                        await self._ws_send_data(ws, DATA_KIND_RES_BODY, stream.stream_id, err_body, eos=True)
                    else:
                        await self._ws_send_control(
                            ws, make_stream_cancel(stream_id=stream.stream_id, reason="upstream_error")
                        )
                except Exception:
                    pass
        finally:
            self._streams.pop(stream.stream_id, None)
