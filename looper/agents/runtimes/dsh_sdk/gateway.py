"""The admission gateway of the DSH ``sdk`` path: the provider key stays here and never enters the dsh process.

A dsh process that holds the provider key in its environment lets the model's own shell read it from the process
table. On this path the process holds nothing but a per-session token (handed over an inherited pipe to an in-memory
credential, see ``dsh_plugins/gateway``), and its model adapter points at this loopback server. Each request is
admitted here, each by itself:

* the path names the session and the token must be that session's own (another session's token is refused);
* the session must have a turn that Looper opened and that is still running (``turn_open``): a request outside a
  turn, from a process that opened one itself, is refused;
* the session's request limit, the request's path and method, its model and its tool list are the launch's own.

An admitted request is forwarded to the provider's endpoint with the real key, and its token usage is metered per
session from the response. A refusal is a typed error with a status DSH does not retry (401, 402, 403, 404), so the
turn ends with the reason instead of repeating the request. The gateway is a pass-through: it translates and records
nothing (the llmrec proxy's translate and record routes serve other runtimes and are unchanged).

Limits of the admission, stated plainly:

* a request counts toward the session's request limit when it is admitted, whatever the provider answers (a 429 or
  5xx included, and a retry DSH makes after one): the cap bounds what the session can ask the provider for;
* admission is decided once, at the start of a request. A request already forwarded when the grant is revoked or the
  turn closes is still answered and metered; only ending the process cuts it, and no new request follows;
* the per-session meter (``Grant.meter``, ``SdkGateway.usage``) is read by ``SdkRun.gateway_usage``; booking it into
  the usage record the runner path writes is not wired yet, so the gateway's counts are an audit trail only.

The server runs on its own thread and event loop so that the synchronous session manager can start it, register a
session and revoke it without an event loop of its own.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import h11
import httpx


log = logging.getLogger(__name__)

TOKEN_PREFIX = "sdkgw_"
MAX_REQUEST_BYTES = 32 * 1024 * 1024
MAX_GRANTS = 256
UPSTREAM_PATHS = frozenset({"/v1/messages", "/v1/messages/count_tokens"})
HOP = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
                 "transfer-encoding", "upgrade", "content-length", "host", "x-api-key", "authorization",
                 "accept-encoding", "cookie"})
# Reason -> (HTTP status, message). None is retried by DSH (it retries 408, 409, 425, 429 and 5xx).
REFUSALS: dict[str, tuple[int, str]] = {
    "unauthorized": (401, "Invalid session token"),
    "no_turn": (403, "The session has no turn in progress that Looper opened"),
    "revoked": (403, "The session has ended"),
    "request_limit": (402, "The session reached its model request limit"),
    "path": (404, "This path is not served"),
    "method": (403, "Only POST is served"),
    "model": (403, "The model is not the session's model"),
    "tool": (403, "The request names a tool the session is not allowed"),
    "body": (403, "The request body is not a JSON object"),
    "forbidden_origin": (403, "Browser requests are not allowed through the gateway"),
    "host": (403, "Invalid gateway host"),
}


@dataclass
class Meter:
    """What one session has used, as the gateway saw it."""

    requests: int = 0  # admitted
    completed: int = 0  # a response whose usage was read to the end of the message
    incomplete: int = 0  # an admitted request whose usage could not be read
    refused: Counter = field(default_factory=Counter)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    upstream_errors: int = 0

    def snapshot(self) -> dict[str, Any]:
        return {"requests": self.requests, "completed": self.completed, "incomplete": self.incomplete,
                "refused": dict(self.refused), "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens, "cache_read_tokens": self.cache_read_tokens,
                "cache_write_tokens": self.cache_write_tokens, "upstream_errors": self.upstream_errors}


@dataclass
class Grant:
    """One session's standing at the gateway. The key and the token are secrets: neither is in ``repr``."""

    session_id: str
    upstream: str = field(repr=False)
    model: str
    tools: frozenset[str]
    turn_open: Callable[[], bool] = field(repr=False)
    token: str = field(repr=False)
    api_key: str = field(repr=False)
    max_requests: int | None
    expires_at: float
    base_url: str = ""
    revoked: bool = False
    meter: Meter = field(default_factory=Meter)


class UsageSniffer:
    """Reads the token usage out of a Messages response as it streams past: server-sent events, or one JSON body.

    The counts are trusted only once the message ended (``message_stop``), as the runner path does: a stream that
    was cut leaves them incomplete."""

    def __init__(self, streaming: bool) -> None:
        self.streaming = streaming
        self._pending = b""
        self._data: list[str] = []
        self._body = bytearray()
        self._usage: dict[str, int] = {}
        self.stopped = False
        self.failed = False

    def feed(self, chunk: bytes) -> None:
        if not self.streaming:
            if len(self._body) < 8 * 1024 * 1024:
                self._body.extend(chunk)
            return
        self._pending += chunk
        lines = self._pending.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        self._pending = lines.pop()
        for line in lines:
            if not line:
                self._event()
                self._data = []
            elif line.startswith(b"data:"):
                self._data.append(line[5:].decode("utf-8", "replace").removeprefix(" "))

    def _event(self) -> None:
        if self.stopped or not self._data:
            return
        try:
            value = json.loads("\n".join(self._data))
        except ValueError:
            return
        if not isinstance(value, dict):
            return
        kind = value.get("type")
        fields = value.get("message", {}).get("usage") if kind == "message_start" else value.get("usage")
        if kind in ("message_start", "message_delta") and isinstance(fields, dict):
            for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                if isinstance(fields.get(key), int) and not isinstance(fields.get(key), bool) and fields[key] >= 0:
                    # output_tokens is final only on the closing delta; a later value replaces an earlier one.
                    self._usage[key] = fields[key]
        if kind == "message_stop":
            self.stopped = True

    def finish(self) -> dict[str, int] | None:
        """The usage of a complete message, or None."""
        if self.streaming:
            self._pending += b"\n\n"
            self.feed(b"")
            return dict(self._usage) if self.stopped and "input_tokens" in self._usage else None
        try:
            value = json.loads(bytes(self._body))
        except ValueError:
            return None
        usage = value.get("usage") if isinstance(value, dict) else None
        if not isinstance(usage, dict) or not all(
                isinstance(usage.get(k), int) and not isinstance(usage.get(k), bool) and usage[k] >= 0
                for k in ("input_tokens", "output_tokens")):
            return None
        return {k: usage[k] for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                      "cache_creation_input_tokens") if isinstance(usage.get(k), int)}


def _pairs(headers: Iterable[tuple[bytes, bytes]]) -> list[tuple[str, str]]:
    return [(name.decode("latin-1").lower(), value.decode("latin-1")) for name, value in headers]


def _presented_token(headers: list[tuple[str, str]]) -> str:
    for name, value in headers:
        if name == "x-api-key":
            return value
        if name == "authorization" and value[:7].lower() == "bearer ":
            return value[7:]
    return ""


class SdkGateway:
    """The loopback server and the table of sessions it admits. All methods are safe to call from any thread."""

    def __init__(self, *, client: httpx.AsyncClient | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._grants: dict[str, Grant] = {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.base_events.Server | None = None
        self._client = client
        self._handlers: set[asyncio.Task[None]] = set()
        self.port = 0
        self.token_failures = 0

    # -- lifecycle ----------------------------------------------------------------------------------------------

    def start(self) -> int:
        """Listen on an ephemeral loopback port (idempotent); returns the port."""
        with self._lock:
            if self._thread is not None:
                return self.port
            started = threading.Event()
            failure: list[BaseException] = []

            def run() -> None:
                loop = asyncio.new_event_loop()
                self._loop = loop
                asyncio.set_event_loop(loop)
                try:
                    if self._client is None:
                        self._client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=600.0), trust_env=True)
                    self._server = loop.run_until_complete(asyncio.start_server(self._handle, "127.0.0.1", 0))
                    self.port = self._server.sockets[0].getsockname()[1]
                except BaseException as exc:  # noqa: BLE001 — handed to the caller below
                    failure.append(exc)
                    started.set()
                    return
                started.set()
                try:
                    loop.run_forever()
                finally:
                    loop.run_until_complete(self._shutdown())
                    loop.close()

            self._thread = threading.Thread(target=run, name="dsh-sdk-gateway", daemon=True)
            self._thread.start()
        started.wait(10)
        if failure or not self.port:
            self._thread = None
            raise OSError("the DSH sdk gateway could not listen") from (failure[0] if failure else None)
        return self.port

    async def _shutdown(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._handlers):
            task.cancel()
        await asyncio.gather(*self._handlers, return_exceptions=True)
        if self._client is not None:
            await self._client.aclose()

    def close(self) -> None:
        with self._lock:
            thread, loop = self._thread, self._loop
            self._thread = None
            self._grants.clear()
        if thread is not None and loop is not None:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(10)

    # -- sessions -----------------------------------------------------------------------------------------------

    def register(self, session_id: str, *, upstream: str, api_key: str, model: str, tools: Iterable[str],
                 turn_open: Callable[[], bool], max_requests: int | None = None, ttl_s: float = 4 * 3600) -> Grant:
        """Admit ``session_id``: returns its grant (the token to hand the process and the base URL it uses).

        ``upstream`` is the provider endpoint requests are forwarded to; ``turn_open`` says whether Looper has a turn
        running on the session. The token is fresh for every call."""
        if not session_id or "/" in session_id or not upstream or not api_key:
            raise ValueError("a gateway session needs an id, an endpoint and a key")
        if urlsplit(upstream).scheme not in ("http", "https"):
            raise ValueError("the upstream endpoint must be http or https")
        port = self.start()
        now = self._clock()
        grant = Grant(session_id=session_id, upstream=upstream.rstrip("/"), model=model, tools=frozenset(tools),
                      turn_open=turn_open, token=TOKEN_PREFIX + secrets.token_urlsafe(32), api_key=api_key,
                      max_requests=max_requests, expires_at=now + ttl_s,
                      base_url=f"http://127.0.0.1:{port}/s/{session_id}")
        with self._lock:
            for key in [k for k, g in self._grants.items() if g.revoked or g.expires_at <= now]:
                del self._grants[key]
            if session_id in self._grants or len(self._grants) >= MAX_GRANTS:
                raise ValueError("the gateway has a session of that id, or no room for another")
            self._grants[session_id] = grant
        return grant

    def revoke(self, session_id: str) -> None:
        """End the session's standing: every later request is refused. Idempotent."""
        with self._lock:
            grant = self._grants.get(session_id)
        if grant is not None:
            grant.revoked = True

    def usage(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            grant = self._grants.get(session_id)
        return grant.meter.snapshot() if grant is not None else None

    # -- admission ----------------------------------------------------------------------------------------------

    def admit(self, session_id: str, headers: list[tuple[str, str]], method: str, path: str,
              body: bytes) -> tuple[Grant | None, str | None, dict[str, Any] | None]:
        """The decision for one request: ``(grant, None, parsed_body)`` to forward, or ``(grant|None, reason, None)``.

        An unknown session and a wrong token are the same refusal. The order is fixed: who it is, then whether the
        session may spend now, then what is asked."""
        with self._lock:
            grant = self._grants.get(session_id)
        presented = _presented_token(headers).encode()
        # Compare against a same-length stand-in when the session is unknown, so the answer does not tell them apart.
        expected = grant.token.encode() if grant is not None else TOKEN_PREFIX.encode() + b"-" * 43
        if not hmac.compare_digest(presented, expected) or grant is None:
            self.token_failures += 1
            return grant, "unauthorized", None
        if grant.revoked or grant.expires_at <= self._clock():
            return grant, "revoked", None
        try:
            open_now = bool(grant.turn_open())
        except Exception:  # noqa: BLE001 — an unanswerable question is a refusal
            open_now = False
        if not open_now:
            return grant, "no_turn", None
        if path not in UPSTREAM_PATHS:
            return grant, "path", None
        if method != "POST":
            return grant, "method", None
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict):
            return grant, "body", None
        if parsed.get("model") != grant.model:
            return grant, "model", None
        tools = parsed.get("tools") or []
        if not isinstance(tools, list) or any(not isinstance(t, dict) or t.get("name") not in grant.tools
                                              for t in tools):
            return grant, "tool", None
        with self._lock:
            if grant.max_requests is not None and grant.meter.requests >= grant.max_requests:
                return grant, "request_limit", None
            grant.meter.requests += 1
        return grant, None, parsed

    # -- HTTP ---------------------------------------------------------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
        connection = h11.Connection(h11.SERVER, max_incomplete_event_size=64 * 1024)
        request: h11.Request | None = None
        body = bytearray()
        try:
            while True:
                event = connection.next_event()
                if event is h11.NEED_DATA:
                    chunk = await reader.read(65536)
                    if not chunk:
                        return
                    connection.receive_data(chunk)
                elif isinstance(event, h11.Request):
                    request, body = event, bytearray()
                elif isinstance(event, h11.Data):
                    body.extend(event.data)
                    if len(body) > MAX_REQUEST_BYTES:
                        await self._reply(connection, writer, 413, "body", "The request is too large")
                        return
                elif isinstance(event, h11.EndOfMessage):
                    if request is not None:
                        await self._request(connection, reader, writer, request, bytes(body))
                    return
                elif isinstance(event, h11.ConnectionClosed):
                    return
        except (ConnectionError, h11.ProtocolError, asyncio.IncompleteReadError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("the DSH sdk gateway failed on a connection")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, asyncio.CancelledError):
                pass
            if task is not None:
                self._handlers.discard(task)

    async def _reply(self, connection: h11.Connection, writer: asyncio.StreamWriter, status: int, reason: str,
                     message: str | None = None) -> None:
        data = json.dumps({"type": "error", "error": {"type": "looper_admission_refused", "reason": reason,
                                                      "message": message or REFUSALS[reason][1]}}).encode()
        writer.write(connection.send(h11.Response(status_code=status, headers=[
            (b"content-type", b"application/json"), (b"content-length", str(len(data)).encode()),
            (b"connection", b"close")])))
        writer.write(connection.send(h11.Data(data=data)))
        writer.write(connection.send(h11.EndOfMessage()))
        await writer.drain()

    async def _request(self, connection: h11.Connection, reader: asyncio.StreamReader,
                       writer: asyncio.StreamWriter, request: h11.Request, body: bytes) -> None:
        headers = _pairs(request.headers.raw_items())
        target = urlsplit(request.target.decode("ascii", errors="surrogateescape"))
        parts = target.path.split("/", 3)  # "", "s", <session>, <rest>
        session_id = parts[2] if len(parts) >= 3 and parts[1] == "s" else ""
        rest = "/" + parts[3] if len(parts) == 4 else ""
        # A browser page could aim a request at a loopback port: refuse any with an Origin or the wrong Host.
        if any(name == "origin" for name, _ in headers):
            await self._reply(connection, writer, *self._status("forbidden_origin"))
            return
        hosts = [value for name, value in headers if name == "host"]
        if len(hosts) != 1 or hosts[0] not in (f"127.0.0.1:{self.port}", f"localhost:{self.port}"):
            await self._reply(connection, writer, *self._status("host"))
            return
        grant, reason, _ = self.admit(session_id, headers, request.method.decode(), rest, body)
        if reason is not None:
            if grant is not None and reason != "unauthorized":
                grant.meter.refused[reason] += 1
            log.info("dsh sdk gateway refused session=%s reason=%s", session_id[:8], reason)
            await self._reply(connection, writer, *self._status(reason))
            return
        assert grant is not None
        await self._forward(connection, reader, writer, request, headers, body, grant, rest, target.query)

    @staticmethod
    def _status(reason: str) -> tuple[int, str]:
        return REFUSALS[reason][0], reason

    async def _forward(self, connection: h11.Connection, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                       request: h11.Request, headers: list[tuple[str, str]], body: bytes, grant: Grant, rest: str,
                       query: str) -> None:
        assert self._client is not None
        url = grant.upstream + rest + ("?" + query if query else "")
        out = [(n, v) for n, v in headers if n not in HOP]
        out += [("x-api-key", grant.api_key), ("accept-encoding", "identity")]
        sniffer: UsageSniffer | None = None
        sent = False
        response: httpx.Response | None = None
        try:
            upstream_request = self._client.build_request("POST", url, headers=out, content=body)
            response = await self._client.send(upstream_request, stream=True)
            streaming = "text/event-stream" in response.headers.get("content-type", "")
            encoded = response.headers.get("content-encoding", "identity").lower() != "identity"
            sniffer = None if encoded or response.status_code != 200 else UsageSniffer(streaming)
            if response.status_code >= 400:
                grant.meter.upstream_errors += 1
            reply = [(k, v) for k, v in response.headers.raw
                     if k.decode("latin-1").lower() not in HOP | {"content-encoding"}]
            if not any(k.lower() == b"content-length" for k, _ in reply):
                reply.append((b"transfer-encoding", b"chunked"))
            reply.append((b"connection", b"close"))
            writer.write(connection.send(h11.Response(status_code=response.status_code, headers=reply)))
            sent = True
            await writer.drain()
            async for chunk in response.aiter_raw():
                if sniffer is not None:
                    sniffer.feed(chunk)
                writer.write(connection.send(h11.Data(data=chunk)))
                await writer.drain()
            writer.write(connection.send(h11.EndOfMessage()))
            await writer.drain()
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, OSError, h11.ProtocolError) as error:
            grant.meter.upstream_errors += 1
            log.info("dsh sdk gateway upstream failure session=%s: %s", grant.session_id[:8], type(error).__name__)
            if sent:
                writer.transport.abort()
            else:
                # A transport failure before any byte: 502 is the retryable "bad gateway" DSH expects.
                await self._reply(connection, writer, 502, "upstream", "The provider could not be reached")
        finally:
            if response is not None:
                await response.aclose()
            self._settle(grant, sniffer, response)

    def _settle(self, grant: Grant, sniffer: UsageSniffer | None, response: httpx.Response | None) -> None:
        if response is None or response.status_code != 200:
            return
        usage = sniffer.finish() if sniffer is not None else None
        meter = grant.meter
        if usage is None:
            meter.incomplete += 1
            return
        meter.completed += 1
        meter.input_tokens += usage.get("input_tokens", 0)
        meter.output_tokens += usage.get("output_tokens", 0)
        meter.cache_read_tokens += usage.get("cache_read_input_tokens", 0)
        meter.cache_write_tokens += usage.get("cache_creation_input_tokens", 0)
