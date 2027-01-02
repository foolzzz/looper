"""Async HTTP server for the Looper agent system.

Pure stdlib asyncio — zero external dependencies. Serves:
  - REST API endpoints (/api/*)
  - Dashboard chat reply and thread SSE streams (operator_chat operations)
  - Static files from web/dist/ with SPA fallback
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import html
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import socket
import ssl
import time
import uuid
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .drain import DrainState
from .degraded import HEALTH_PATH as DEGRADED_HEALTH_PATH
from .degraded import HINT as DEGRADED_HINT
from .degraded import REASON as DEGRADED_REASON
from .degraded import DatabaseDegraded
from ..db import api_clients as db_api_clients
from ..db import mobile_devices as db_mobile_devices
from ..db.timing import ApiTiming, current_api_timing
from .loop_watch import LoopWatch
from ..ops_config import OpsConfig
from . import (
    api_v1, attention, config_imports, config_transfer, direct_tls, ios_udid, keeper, kept_dirs, knowledge,
    links, mobile_auth, mobile_push, operator_auth, overview, projects, request_guard,
    self_check, webhooks,
)
from .remote_access import RemoteAccessController
from . import config_revision, http_mcp
from .broadcast import Broadcaster
from .chat_targets import ChatTargetError, resolve_chat_target
from .message import AgentAddress, MessageEnvelope, MessageType
from .channels.web import WebChannelAdapter
from .channels.chat_routing import log_refusal
from .channels.registry import ChannelRegistry
from .channels.startup_gate import outbound_startup_status
from .scheduler import Scheduler
from .supervisor import AgentSupervisor, cancel_tasks
from .task_roles import record_role
from .ops import Call, ErrorCode, OpError, PublicOpError, Risk, Tool, check_arguments, client_policy
from .ops.clients import DEFAULT_SESSION, Admission, ClientOps
from .ops.planner import PlannerOps
from .ops.room import GrantState, RoomOps
from .ops.task_manager import TaskManagerOps
from .managers import ManagerFleet
from .ops.service import ManagerOps
from .tiers.manager import ManagerAgent
from .tiers.task import TaskRouter
from .tiers.worker import recheck_limits
from .tiers.worker import WorkerPool

if TYPE_CHECKING:
    from .. import components
    from .server_address import Publication

logger = logging.getLogger(__name__)

API_SLOW_SECONDS = 2.0
API_SUMMARY_SECONDS = 600
API_LATENCY_SAMPLES = 20_000
# Leave most of serve's 15-second shutdown deadline for agents and the database.
HTTP_SHUTDOWN_GRACE_SECONDS = 1.0
HTTP_SHUTDOWN_CLEANUP_SECONDS = 1.0
KEEP_ALIVE_IDLE_TIMEOUT = 30.0
KEEP_ALIVE_MAX_REQUESTS = 200
GZIP_MIN_BYTES = 1024
GZIP_COMPRESS_LEVEL = 5
_GZIP_CONTENT_TYPES = frozenset({"application/json", "application/javascript", "image/svg+xml"})
_PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def _snapshot_awaiting(task: asyncio.Task, timing: ApiTiming) -> None:
    """Only inspect suspended requests that have reached the slow threshold."""
    awaiting = task.get_coro()
    locations: list[str] = []
    while awaiting is not None:
        frame = getattr(awaiting, "cr_frame", None) or getattr(awaiting, "gi_frame", None)
        if frame is not None:
            try:
                file = Path(frame.f_code.co_filename).relative_to(_PACKAGE_ROOT)
            except ValueError:
                pass
            else:
                locations.append(f"looper/{file}:{frame.f_lineno} {frame.f_code.co_name}")
        inner = getattr(awaiting, "cr_await", None) or getattr(awaiting, "gi_yieldfrom", None)
        if inner is None:
            break
        awaiting = inner
    timing.awaiting = " -> ".join([*locations[-6:], type(awaiting).__name__])


# The operations that change the password or end sessions; any other name (an ``auth.`` read added later too) is
# not one of them and must never sign anyone out.
CREDENTIAL_OPERATIONS = frozenset({"auth.set_password", "auth.clear_password", "auth.sign_out_everywhere"})


class _FirstByteWriter:
    """Observe the first write without buffering or changing stream backpressure."""

    def __init__(self, writer: asyncio.StreamWriter, clock: Callable[[], float], started: float):
        self._writer = writer
        self._clock = clock
        self._started = started
        self.first_byte_ms: int | None = None

    def write(self, data: bytes) -> None:
        self._writer.write(data)
        if data and self.first_byte_ms is None:
            self.first_byte_ms = int((self._clock() - self._started) * 1000)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._writer, name)

# A source checkout serves the dashboard it builds (web/dist); an installed
# wheel serves the copy staged into the package (looper/web/dashboard).
_CHECKOUT_DASHBOARD = Path(__file__).resolve().parents[2] / "web" / "dist"
_PACKAGED_DASHBOARD = Path(__file__).resolve().parents[1] / "web" / "dashboard"
_DASHBOARD_BUILD_FIX = "Run `npm run build --prefix web` from the source checkout, then restart Looper"


def default_static_dir() -> Path:
    # Tests set PYTEST_LOOPER_STATIC_DIR to the staged dashboard; installs leave it unset.
    if override := os.environ.get("PYTEST_LOOPER_STATIC_DIR", "").strip():
        return Path(override)
    if (_CHECKOUT_DASHBOARD / "index.html").is_file():
        return _CHECKOUT_DASHBOARD
    return _PACKAGED_DASHBOARD

def _serialize(obj: Any) -> Any:
    """Recursively convert datetime and other non-JSON types for response."""
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_serialize(v) for v in obj]
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    return obj


HTTP_200 = "200 OK"
HTTP_202 = "202 Accepted"
HTTP_303 = "303 See Other"
HTTP_400 = "400 Bad Request"
HTTP_401 = "401 Unauthorized"
HTTP_403 = "403 Forbidden"
HTTP_404 = "404 Not Found"
HTTP_405 = "405 Method Not Allowed"
HTTP_409 = "409 Conflict"
HTTP_413 = "413 Content Too Large"
HTTP_500 = "500 Internal Server Error"
HTTP_429 = "429 Too Many Requests"
HTTP_502 = "502 Bad Gateway"
HTTP_503 = "503 Service Unavailable"
# same-origin, not no-referrer: under no-referrer a browser sends `Origin: null` with the form's POST,
# which the same-origin check refuses. Nothing leaves for another site either way.
SIGN_IN_HEADERS = {
    "Cache-Control": "no-store", "Referrer-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; manifest-src 'self'; img-src 'self'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
}

# Dashboard pages and assets load only from their own origin, so text an agent wrote cannot make the browser fetch
# a remote URL. Same-origin referrer for the reason above; connect-src 'self' also covers same-origin SSE.
DASHBOARD_HEADERS = {
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data: blob:; "
        "connect-src 'self'; manifest-src 'self'; worker-src 'self'; object-src 'none'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'"),
}

V1_HEADERS = {"Cache-Control": "no-store"}

# The dashboard build ships a small, fixed set of files; cap their cached bytes so a rebuilt
# static directory cannot grow the cache without bound. LRU order is the dict's insertion order.
# The per-file cap bounds the worst case at _STATIC_CACHE_MAX_ENTRIES * _STATIC_CACHE_MAX_FILE_BYTES;
# a larger asset is still served, just read from disk on every request.
_STATIC_CACHE_MAX_ENTRIES = 128
_STATIC_CACHE_MAX_FILE_BYTES = 512 * 1024


def _stat_or_read_static(
        file_path: Path, resolved: Path,
        cached_keys: frozenset[tuple[Path, int, int]]) -> tuple[tuple[Path, int, int], bytes | None]:
    """Worker-thread job for a dashboard request: stat the resolved file, read it only on a miss.

    Both the stat and the blocking open() stay off the event loop. The key snapshot is taken on
    the loop thread, so the worker never touches the cache itself; ``None`` bytes mark a hit.
    """
    stat = os.stat(resolved)
    key = (resolved, stat.st_mtime_ns, stat.st_size)
    if key in cached_keys:
        return key, None
    return key, file_path.read_bytes()


# The Manager's tools (``ops.service``).
AGENT_API = "/api/agent/v1/"
_RE_AGENT_OP = re.compile(r"^/api/agent/v1/ops/([a-z_]{1,64})$")
_RE_EVIDENCE = re.compile(r"^/api/v1/evidence/([^/]+)/([^/]+)/([^/]+)$")
_RE_WEBHOOK = re.compile(r"^/api/webhooks/([^/]+)$")
# asyncpg rejects a run id outside signed 64-bit as a database error. Refuse it before querying.
_INT64_MAX = 2**63 - 1


# The largest request body the server reads. The largest legitimate one is a
# knowledge upload: a document of at most knowledge.DOCUMENT_MAX_BYTES (2 MiB)
# as base64 in JSON is about 2.7 MiB, and as JSON-escaped text up to twice its
# size; 8 MiB leaves room for both. A larger body is refused unread. The one
# exception is a configuration import (/api/v1/config/import_upload), which streams its
# body to a file and takes up to config_imports.UPLOAD_MAX_BYTES.
REQUEST_BODY_MAX_BYTES = 4 * knowledge.DOCUMENT_MAX_BYTES


def _header_block(headers: Mapping[str, str] | None = None) -> str:
    # One request per connection, then the handler closes. HTTP/1.1 reuses the socket
    # unless the response says Connection: close, and the client then races that close.
    fields = [(key, value) for key, value in (headers or {}).items() if key.lower() != "connection"]
    fields.append(("Connection", "close"))
    return "".join(f"{key}: {value}\r\n" for key, value in fields)


def _json_response(status: str, body: Any, *, headers: Mapping[str, str] | None = None) -> bytes:
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    head = (
        f"HTTP/1.1 {status}\r\n"
        f"Content-Type: application/json; charset=utf-8\r\n"
        f"X-Content-Type-Options: nosniff\r\n"
        f"Content-Length: {len(payload)}\r\n"
        + _header_block(headers)
        + "\r\n"
    )
    return head.encode("utf-8") + payload


def _no_content() -> bytes:
    # Same-origin requests never preflight, so an allowed OPTIONS gets no CORS headers.
    return b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


def _accepts_gzip(headers: Mapping[str, str]) -> bool:
    raw = headers.get("accept-encoding", "")
    if not raw:
        return False
    for part in raw.split(","):
        token, *params = part.strip().lower().split(";")
        if token.strip() == "gzip":
            q = 1.0
            for param in params:
                key, sep, val = param.strip().partition("=")
                if sep and key.strip() == "q":
                    try:
                        q = float(val.strip())
                    except ValueError:
                        q = 0.0
            return q > 0.0
    return False


def _is_compressible_type(content_type: str) -> bool:
    mime = content_type.split(";", 1)[0].strip().lower()
    return mime.startswith("text/") or mime in _GZIP_CONTENT_TYPES


def _wants_keep_alive(http_version: str, headers: Mapping[str, str]) -> bool:
    if http_version != "HTTP/1.1":
        return False
    if "transfer-encoding" in headers or "upgrade" in headers:
        return False
    tokens = {t.strip().lower() for t in headers.get("connection", "").split(",") if t.strip()}
    return "close" not in tokens and "upgrade" not in tokens


def _transform_http_response(
    raw: bytes,
    *,
    keep_alive: bool,
    allow_gzip: bool,
    remaining_requests: int,
) -> tuple[bytes, bool]:
    """Apply optional gzip compression and HTTP/1.1 keep-alive framing to a complete response.

    Returns ``(wire_bytes, kept_alive)``. Streaming, upgraded, 1xx, or length-mismatch payloads
    are returned unchanged with ``kept_alive=False``.
    """
    if not raw.startswith(b"HTTP/1.") or b"\r\n\r\n" not in raw:
        return raw, False
    head_bytes, _, body = raw.partition(b"\r\n\r\n")
    head_text = head_bytes.decode("latin-1")
    lines = head_text.split("\r\n")
    status_line = lines[0]
    status_parts = status_line.split(" ", 2)
    if len(status_parts) < 2:
        return raw, False
    try:
        status_code = int(status_parts[1])
    except ValueError:
        return raw, False
    if status_code < 200:
        return raw, False

    parsed_headers: list[tuple[str, str]] = []
    content_length: int | None = None
    content_type = ""
    content_encoding: str | None = None
    transfer_encoding: str | None = None
    upgrade: str | None = None
    for line in lines[1:]:
        if ":" not in line:
            return raw, False
        key, val = line.split(":", 1)
        val = val.strip()
        parsed_headers.append((key, val))
        low = key.lower()
        if low == "content-length":
            try:
                content_length = int(val)
            except ValueError:
                return raw, False
        elif low == "content-type":
            content_type = val
        elif low == "content-encoding":
            content_encoding = val
        elif low == "transfer-encoding":
            transfer_encoding = val
        elif low == "upgrade":
            upgrade = val

    mime = content_type.split(";", 1)[0].strip().lower()
    if (
        mime == "text/event-stream"
        or transfer_encoding is not None
        or upgrade is not None
        or content_length is None
        or len(body) != content_length
    ):
        return raw, False

    compressed = False
    if (
        allow_gzip
        and status_code not in (204, 304)
        and content_encoding is None
        and len(body) > GZIP_MIN_BYTES
        and _is_compressible_type(content_type)
    ):
        body = gzip.compress(body, compresslevel=GZIP_COMPRESS_LEVEL)
        compressed = True

    out_headers: list[tuple[str, str]] = []
    has_vary_ae = False
    vary_idx: int | None = None
    for key, val in parsed_headers:
        low = key.lower()
        if low in ("connection", "keep-alive"):
            continue
        if low == "content-length":
            out_headers.append(("Content-Length", str(len(body))))
            continue
        if low == "vary":
            vary_idx = len(out_headers)
            if "accept-encoding" in {t.strip().lower() for t in val.split(",")}:
                has_vary_ae = True
        out_headers.append((key, val))

    if compressed:
        out_headers.append(("Content-Encoding", "gzip"))
        if not has_vary_ae:
            if vary_idx is not None:
                k, v = out_headers[vary_idx]
                out_headers[vary_idx] = (k, f"{v}, Accept-Encoding" if v else "Accept-Encoding")
            else:
                out_headers.append(("Vary", "Accept-Encoding"))

    kept = keep_alive and remaining_requests > 0
    if kept:
        out_headers.append(("Connection", "keep-alive"))
        out_headers.append(("Keep-Alive", f"timeout={int(KEEP_ALIVE_IDLE_TIMEOUT)}, max={remaining_requests}"))
    else:
        out_headers.append(("Connection", "close"))

    rebuilt_head = f"{status_line}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in out_headers) + "\r\n"
    return rebuilt_head.encode("latin-1") + body, kept


class _HTTPResponseWriter:
    """Per-request StreamWriter proxy that applies gzip compression and keep-alive framing."""

    def __init__(
        self,
        writer: asyncio.StreamWriter,
        *,
        can_keep_alive: Callable[[], bool],
        allow_gzip: bool,
        remaining_requests: int,
    ) -> None:
        self._writer = writer
        self._can_keep_alive = can_keep_alive
        self._allow_gzip = allow_gzip
        self._remaining_requests = remaining_requests
        self._first_write = True
        self.keep_alive = False

    def write(self, data: bytes) -> None:
        if self._first_write and data:
            self._first_write = False
            transformed, kept = _transform_http_response(
                data,
                keep_alive=self._can_keep_alive(),
                allow_gzip=self._allow_gzip,
                remaining_requests=self._remaining_requests,
            )
            self.keep_alive = kept
            self._writer.write(transformed)
            return
        if data:
            self.keep_alive = False
        self._writer.write(data)

    def close(self) -> None:
        # Connection lifetime is owned by _handle_connection's keep-alive loop.
        self.keep_alive = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._writer, name)


def _with_run_role(record: dict[str, Any]) -> dict[str, Any]:
    """An ``llm_records`` row with ``task_role`` (``{id, kind, version}``) when its run ran as a role its task's
    Planner defined; a built-in role's run is as it was."""
    role = record_role(record)
    return {**record, "task_role": role} if role else record


class _TaskMessageClaim:
    """The one in-flight acceptance of a task message id, and the text it kept."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.stored_text: str | None = None
        self.correlation_id: str | None = None
        self.future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()


def _retrieve_future_exception(future: asyncio.Future[Any]) -> None:
    """Mark a published failure as retrieved when no waiter is left to do it."""
    if not future.cancelled():
        future.exception()


class AgentHTTPServer:
    """Async HTTP server bridging REST/SSE to the agent system."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8767,
        web_adapter: WebChannelAdapter,
        task_router: TaskRouter,
        supervisor: AgentSupervisor,
        worker_pool: WorkerPool | None = None,
        manager: ManagerAgent | None = None,
        broadcaster: Broadcaster | None = None,
        bus: Any = None,
        static_dir: Path | None = None,
        runtime_root: Path | None = None,
        operator_token: str | None = None,
        dashboard_url: str | None = None,
        self_checks: list[dict[str, str]] | None = None,
        claude_bin: str = "claude",
        scheduler: Scheduler | None = None,
        manager_ops: ManagerOps | None = None,
        managers: ManagerFleet | None = None,
        planner_ops: PlannerOps | None = None,
        task_manager_ops: TaskManagerOps | None = None,
        room_ops: RoomOps | None = None,
        client_ops: ClientOps | None = None,
        live_workers: Any = None,
        ops_config: OpsConfig | None = None,
        channels: ChannelRegistry | None = None,
        drain: DrainState | None = None,
        startup_steps: dict[str, float] | None = None,
        loop_watch: LoopWatch | None = None,
        degraded: DatabaseDegraded | None = None,
        tls_config: direct_tls.TLSConfig | None = None,
        ssl_context: ssl.SSLContext | None = None,
        remote_access: RemoteAccessController | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._loop_watch = loop_watch
        self._api_latencies: dict[str, list[int]] = {}
        # n/over_2s/max include requests beyond the bounded percentile sample.
        self._api_totals: dict[str, tuple[int, int, int]] = {}
        self._summary_started = clock()
        self._summary_task: asyncio.Task[None] | None = None
        self._drain = drain or DrainState()
        self._startup_steps = startup_steps
        self._started_at = datetime.now(timezone.utc)
        self._host = host
        self._port = port
        self._web_adapter = web_adapter
        self._task_router = task_router
        # Told to start the runs a raised concurrency limit lets start.
        self._worker_pool = worker_pool
        # Whether it is in a turn, for the overview.
        self._manager = manager
        self._supervisor = supervisor
        self._broadcaster = broadcaster or Broadcaster()
        self._bus = bus if bus is not None else getattr(web_adapter, "_bus", None)
        self._static_dir = static_dir or default_static_dir()
        self._dashboard_assets_check: self_check.Check | None = None
        if (static_dir is None and self._static_dir == _PACKAGED_DASHBOARD
                and not (self._static_dir / "index.html").is_file()):
            self._dashboard_assets_check = self_check.Check(
                "dashboard_assets", "Dashboard assets", self_check.WARN,
                "No dashboard index.html found in web/dist or looper/web/dashboard",
                _DASHBOARD_BUILD_FIX,
            )
        # Dashboard file bytes keyed by the resolved (path, st_mtime_ns, st_size). The stat and any
        # blocking open() run in a worker thread; only files at or below the per-file cap are stored.
        self._static_cache: dict[tuple[Path, int, int], bytes] = {}
        # Where the agents' files live: project knowledge is materialized under it.
        self._runtime_root = runtime_root
        # The CLI's credential. Browsers use sessions, from a password or a one-time sign-in link.
        self._operator_token = operator_token
        self._dashboard_url = dashboard_url
        self._sessions = operator_auth.Sessions(runtime_root, token=operator_token)
        self._sign_in_codes = operator_auth.SignInCodes()
        self._login_limiter = operator_auth.LoginLimiter(runtime_root)
        # Only the ops file's public_url names a host of the server; the address it listens on is not "public".
        self._public_host = (urllib.parse.urlsplit(dashboard_url).hostname
                             if dashboard_url and links.is_public(dashboard_url) else None)
        self._allowed_hosts = ops_config.allowed_hosts if ops_config is not None else ()
        self._trusted_proxy = ops_config.trusted_proxy if ops_config is not None else False
        self._sign_in_lock = asyncio.Lock()
        self._password_cache = None if runtime_root is None else operator_auth.PasswordCache(runtime_root)
        self._password_reported: str | None = None
        # The startup self-check (self_check.Check.to_dict), reported on /api/v1/system/status.
        self._self_checks = self_checks or []
        self._check_tasks: dict[str, asyncio.Task] = {}
        self._check_results: dict[str, dict[str, str]] = {}
        self._keeper_check_at = 0.0
        self._keeper_orphans = 0
        self._ops_config = ops_config
        self._channels = channels
        # The Claude Code the server runs: what a Claude Code runtime without an executable of its own probes.
        self._claude_bin = claude_bin
        # What "Run now" on a schedule fires through.
        self._scheduler = scheduler
        # The Manager's platform tools, behind /api/agent/v1/ (its token only), and each task's Planner's (its own).
        self._manager_ops = manager_ops
        # What an API client's operations run through (``/api/v1``).
        self._client_ops = client_ops
        self._managers = managers
        self._planner_ops = planner_ops
        self._task_manager_ops = task_manager_ops
        # The agent room's tools of the steps' runs, each with a token of its own (``run.``).
        self._room_ops = room_ops
        self._live_workers = live_workers
        # Configuration files uploaded for import, waiting to be applied (under the runtime root).
        self._config_imports = config_imports.ConfigImports(runtime_root) if runtime_root else None
        self._server: asyncio.Server | None = None
        self._handlers: dict[asyncio.Task, asyncio.StreamWriter] = {}
        self._idle_handlers: set[asyncio.Task[Any]] = set()
        self._stopping = False
        self._mutation_listeners: list[Callable[[str, str], None]] = []
        self._address_publication: Publication | None = None
        self._components: components.Manifest | None = None
        # One accepted task message per (task_id, message_id). A retry waits for that turn instead of starting another.
        self._task_message_claims: dict[tuple[str, str], _TaskMessageClaim] = {}
        self._task_message_claim_lock = asyncio.Lock()
        # Set only while serve waits for an unreachable database; None on a normally started server.
        self._degraded = degraded
        # Mobile device pairing rate limiter and active SSE streams indexed by device_id.
        self._pairing_limiter = mobile_auth.PairingRateLimiter(clock=clock)
        self._ios_udid = ios_udid.IosUdidRegistry(clock=clock)
        self._device_streams: dict[str, set[tuple[asyncio.Task[Any], asyncio.StreamWriter]]] = {}
        # Optional native TLS and unified direct/Relay remote access controller.
        self._tls_config = tls_config
        self._ssl_context = ssl_context or (tls_config.ssl_context if tls_config is not None else None)
        tls_mode: direct_tls.TLSMode = (
            tls_config.mode if tls_config is not None else ("custom" if self._ssl_context is not None else "off")
        )
        self._remote_access = remote_access or RemoteAccessController(
            runtime_root=runtime_root,
            listen_host=host,
            listen_port=port,
            tls_mode=tls_mode,
            cert_sha256=tls_config.cert_sha256 if tls_config is not None else None,
            cert_path=tls_config.cert_path if tls_config is not None else None,
            server_name=self._public_host or socket.gethostname() or "looper",
            dashboard_url=dashboard_url,
            clock=clock,
        )
        from .pool_quota import PoolQuotaPoller

        self._pool_quota_poller = PoolQuotaPoller(runtime_root=runtime_root)
        self._events_stream_heartbeat: float = 15.0
        self._wire_broadcaster()

    def _wire_broadcaster(self) -> None:
        if self._live_workers is not None and getattr(self._live_workers, "broadcaster", None) is None:
            self._live_workers.broadcaster = self._broadcaster
        for ops_obj in (self._room_ops, self._planner_ops):
            room_obj = getattr(ops_obj, "room", None) if ops_obj is not None else None
            if room_obj is not None and getattr(room_obj, "broadcaster", None) is None:
                room_obj.broadcaster = self._broadcaster

    def add_mutation_listener(self, listener: Callable[[str, str], None]) -> None:
        """Register a synchronous callback ``(path, op_id)`` fired after successful v1 mutations."""
        if listener not in self._mutation_listeners:
            self._mutation_listeners.append(listener)

    @property
    def bus(self) -> Any:
        """The running MessageBus, resolved directly or via the attached web adapter."""
        return self._bus if self._bus is not None else getattr(self._web_adapter, "_bus", None)

    @property
    def listening(self) -> bool:
        """Whether ``start`` opened a listener that still accepts connections (the degraded start does, before the
        database answers). A listener closed by ``close_listener`` does not count: ``start`` opens a new one."""
        return self._server is not None and self._server.is_serving()

    def attach_services(self, *, drain: DrainState, web_adapter: WebChannelAdapter, task_router: TaskRouter,
                        supervisor: AgentSupervisor, worker_pool: WorkerPool | None = None,
                        manager: ManagerAgent | None = None, broadcaster: Broadcaster | None = None,
                        bus: Any = None,
                        self_checks: list[dict[str, str]] | None = None, claude_bin: str = "claude",
                        scheduler: Scheduler | None = None, manager_ops: ManagerOps | None = None,
                        managers: ManagerFleet | None = None, planner_ops: PlannerOps | None = None,
                        task_manager_ops: TaskManagerOps | None = None, room_ops: RoomOps | None = None,
                        client_ops: ClientOps | None = None, live_workers: Any = None,
                        ops_config: OpsConfig | None = None,
                        channels: ChannelRegistry | None = None,
                        startup_steps: dict[str, float] | None = None) -> None:
        """Replace the degraded-mode stubs with the fully started services on the already-listening server.

        The listener, sessions and static cache stay untouched, so recovery needs no port rebind or restart;
        clearing the degraded provider last restores normal routing atomically with the new dependencies.
        """
        self._drain = drain
        self._web_adapter = web_adapter
        self._task_router = task_router
        self._worker_pool = worker_pool
        self._manager = manager
        self._supervisor = supervisor
        self._broadcaster = broadcaster or Broadcaster()
        self._bus = bus if bus is not None else getattr(web_adapter, "_bus", None)
        self._self_checks = self_checks or []
        self._claude_bin = claude_bin
        self._scheduler = scheduler
        self._manager_ops = manager_ops
        self._client_ops = client_ops
        self._managers = managers
        self._planner_ops = planner_ops
        self._task_manager_ops = task_manager_ops
        self._room_ops = room_ops
        self._live_workers = live_workers
        self._ops_config = ops_config
        self._channels = channels
        self._startup_steps = startup_steps
        self._wire_broadcaster()
        if self.listening:
            # The degraded start registered the status checks before any channel existed, so the Lark catch-up
            # windows a recovery's channels report (dropped ones are a Needs-you item) are registered here.
            attention.use_status_checks(self._checks_now, owner=self._checks_now,
                                        catchup=getattr(channels, "catchup_checks", None))
        self._degraded = None

    async def start(self) -> None:
        # A degraded start already opened this listener and ran the preparation below; recovery reuses the same
        # server, so a second start is a no-op rather than binding the port twice.
        if self.listening:
            return
        self._stopping = False
        from .. import components

        # Snapshot the loaded installation once, before accepting requests.
        self._components = await components.prepare_loaded_manifest()
        # Resolve lazy route discovery before accepting the first request.
        api_v1.find("GET", f"{api_v1.PREFIX}/openapi.json")
        if self._config_imports:
            self._config_imports.clear()  # what a previous server left pending
        await asyncio.to_thread(self._sessions.prune)
        self._server = await asyncio.start_server(
            self._handle_connection, self._host, self._port, ssl=self._ssl_context
        )
        if self._dashboard_assets_check is not None:
            self_check.log_problems([self._dashboard_assets_check])
        catchup: attention.CatchupChecks | None = getattr(self._channels, "catchup_checks", None)
        attention.use_status_checks(self._checks_now, catchup=catchup)
        if self._port == 0:
            self._port = self._server.sockets[0].getsockname()[1]
        self._remote_access.update_listener(self._host, self._port)
        if self._degraded is None:
            try:
                saved_public_url = await mobile_push.load_public_url()
                if saved_public_url:
                    self._remote_access.register_allowed_public_url(saved_public_url)
            except Exception:
                pass
        await self._remote_access.start()
        pool_quota_poller = getattr(self, "_pool_quota_poller", None)
        if pool_quota_poller is not None:
            pool_quota_poller.start()
        if self._runtime_root is not None:
            mobile_push.set_runtime_root(self._runtime_root)
            from .server_address import Publication

            try:
                self._address_publication = Publication(
                    self._runtime_root, self._host, self._port, tls=self._ssl_context is not None
                )
            except (OSError, ValueError) as exc:
                # Address discovery is optional; it must never prevent HTTP startup.
                logger.warning("Claude Code retrieval integration is unavailable: could not publish "
                               "the server address (%s); HTTP server will continue serving", exc)
        from .. import _PROCESS_STARTED_AT
        scheme = "https" if self._ssl_context is not None else "http"
        logger.info("HTTP server listening on %s://%s:%d (%.3f s since process start)",
                    scheme, self._host, self._port, time.monotonic() - _PROCESS_STARTED_AT)

        self._summary_started = self._clock()
        self._summary_task = asyncio.create_task(self._api_summary_loop(), name="api-latency-summary")

    def _record_api_latency(self, op: str, ms: int) -> None:
        samples = self._api_latencies.setdefault(op, [])
        n, over, maximum = self._api_totals.get(op, (0, 0, 0))
        self._api_totals[op] = (n + 1, over + (ms > 2000), max(maximum, ms))
        if len(samples) < API_LATENCY_SAMPLES:
            samples.append(ms)

    def _log_api_summary(self) -> None:
        now = self._clock()
        if now - self._summary_started < API_SUMMARY_SECONDS:
            return
        self._summary_started = now
        rows = []
        for op, samples in self._api_latencies.items():
            if not samples:
                continue
            values = sorted(samples)
            n, over, maximum = self._api_totals[op]
            # Nearest-rank percentiles, including at the edges of small windows.
            p50, p95, p99 = (values[math.ceil(len(values) * p) - 1] for p in (.50, .95, .99))
            rows.append((op, n, p50, p95, p99, maximum, over, n - len(values)))
        for op, n, p50, p95, p99, maximum, over, dropped in sorted(rows, key=lambda row: (-row[6], -row[3], row[0])):
            logger.info("api summary window=600s op=%s n=%d p50=%d p95=%d p99=%d max=%d over_2s=%d",
                        op, n, p50, p95, p99, maximum, over)
            if dropped:
                logger.info("api summary samples window=600s op=%s dropped=%d", op, dropped)
        self._api_latencies.clear()
        self._api_totals.clear()
        summary = self._loop_watch.take_summary() if self._loop_watch is not None else None
        if rows or (summary is not None and (summary.loop_stalls or summary.loop_max_stall_ms or summary.process_stalls)):
            logger.info("loop summary window=600s stalls=%d max_stall_ms=%d process_stalls=%d",
                        summary.loop_stalls if summary else 0,
                        summary.loop_max_stall_ms if summary else 0,
                        summary.process_stalls if summary else 0)

    async def _api_summary_loop(self) -> None:
        while True:
            await asyncio.sleep(API_SUMMARY_SECONDS)
            self._log_api_summary()

    def close_listener(self) -> None:
        """Stop accepting connections immediately, without shutting down services."""
        if self._server:
            self._server.close()
        if self._address_publication is not None:
            self._address_publication.close()
            self._address_publication = None

    async def stop(self) -> None:
        self._stopping = True
        with contextlib.suppress(Exception):
            self._broadcaster.announce_draining(reason="restart", retry_ms=1500)
        attention.use_status_checks(None, owner=self._checks_now)
        remote_access = getattr(self, "_remote_access", None)
        if remote_access is not None:
            await remote_access.stop()
        pool_quota_poller = getattr(self, "_pool_quota_poller", None)
        if pool_quota_poller is not None:
            await pool_quota_poller.stop()
        if self._summary_task is not None:
            await cancel_tasks([self._summary_task])
            self._summary_task = None
        if self._server:
            self._server.close()
        # Close idle keep-alive sockets immediately so shutdown never stalls waiting on their idle timer.
        idle = list(getattr(self, "_idle_handlers", ()))
        for task in idle:
            writer = getattr(self, "_handlers", {}).get(task)
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
            task.cancel()
        if idle:
            await asyncio.wait(idle, timeout=HTTP_SHUTDOWN_CLEANUP_SECONDS)
        handlers = dict(self._handlers)
        if handlers:
            _, pending = await asyncio.wait(handlers, timeout=HTTP_SHUTDOWN_GRACE_SECONDS)
            if pending:
                logger.warning("HTTP shutdown grace expired; aborting %d HTTP connection(s)", len(pending))
                for task in pending:
                    # close()/wait_closed() can wait forever for a peer that never reads.
                    handlers[task].transport.abort()
                    task.cancel()
                _, pending = await asyncio.wait(pending, timeout=HTTP_SHUTDOWN_CLEANUP_SECONDS)
                if pending:
                    logger.warning("HTTP shutdown cleanup expired; cancelling %d handler(s)", len(pending))
                    for task in pending:
                        task.cancel()
        if self._server:
            # The snapshot above misses a connection whose callback has not registered.
            # Python 3.12.1+ then waits for that connection inside wait_closed.
            await self._abort_late_arrivals(handlers)
            # Python 3.12.1+ waits for active connections as well as the listener.
            await self._server.wait_closed()
            self._server = None
            logger.info("HTTP server stopped")
        if self._address_publication is not None:
            self._address_publication.close()
            self._address_publication = None
        if self._config_imports:
            self._config_imports.clear()

    def _orphan_transports(self) -> list[asyncio.BaseTransport]:
        """Accepted connections whose handlers are not registered yet."""
        transports = getattr(asyncio.get_running_loop(), "_transports", None)
        if not transports or self._server is None:
            return []
        tracked = {writer.transport for writer in self._handlers.values()}
        return [
            transport for transport in list(transports.values())
            if getattr(transport, "_server", None) is self._server
            and transport not in tracked and not transport.is_closing()
        ]

    def _abort_visible_late_arrivals(self, seen: dict[asyncio.Task, asyncio.StreamWriter]) -> None:
        late = {task: writer for task, writer in self._handlers.items() if task not in seen}
        orphans = self._orphan_transports()
        if late:
            logger.warning("HTTP shutdown grace expired; aborting %d HTTP connection(s)", len(late))
            for task, writer in late.items():
                transport = writer.transport
                if transport is not None and not transport.is_closing():
                    transport.abort()
                task.cancel()
            seen.update(late)
        if orphans:
            logger.warning("HTTP shutdown grace expired; aborting %d HTTP connection(s)", len(orphans))
            for transport in orphans:
                transport.abort()

    def _active_connection_count(self) -> int:
        """Connections the listening server still has open.

        CPython 3.12 and earlier keep an integer ``Server._active_count``.
        CPython 3.13 and later keep the transports in ``Server._clients``.
        Shutdown must not fail when this interpreter has neither: the handlers
        already tracked here are the fallback, and a count that cannot be read
        is treated as zero only after that fallback fails too.
        """
        try:
            server = self._server
            if server is None:
                return 0
            count = getattr(server, "_active_count", None)
            if count is not None:
                return int(count)
            clients = getattr(server, "_clients", None)
            if clients is not None:
                return len(clients)
        except Exception:
            pass
        try:
            return sum(1 for task in self._handlers if not task.done())
        except Exception:
            return 0

    async def _abort_late_arrivals(self, seen: dict[asyncio.Task, asyncio.StreamWriter]) -> None:
        """Abort connections that attached after ``seen`` was snapshotted.

        ``wait_closed`` waits while the listener still has connections
        (``_active_count`` through 3.12, ``_clients`` after that). Yielding
        lets an accept that already left the listening socket attach, and
        lets ``abort`` drop the count, before that wait.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HTTP_SHUTDOWN_CLEANUP_SECONDS
        quiet = 0
        while quiet < 2 and loop.time() < deadline:
            await asyncio.sleep(0)
            self._abort_visible_late_arrivals(seen)
            active = self._active_connection_count()
            if active:
                quiet = 0
            else:
                quiet += 1
        active = self._active_connection_count()
        if active:
            self._abort_visible_late_arrivals(seen)
            pending = [task for task in self._handlers if not task.done()]
            if pending:
                logger.warning("HTTP shutdown cleanup expired; cancelling %d handler(s)", len(pending))
                for task in pending:
                    task.cancel()

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        connection_task = asyncio.current_task()
        self._handlers[connection_task] = writer
        peer = writer.get_extra_info("peername")
        peer_host = peer[0] if peer else None
        own = writer.get_extra_info("sockname")
        listen_host = own[0] if own else None
        ssl_obj = writer.get_extra_info("ssl_object")
        is_tls = isinstance(ssl_obj, (ssl.SSLObject, ssl.SSLSocket))
        sign_in_headers = None
        req_writer: _HTTPResponseWriter | None = None
        raw_stream_started = False
        try:
            for request_index in range(KEEP_ALIVE_MAX_REQUESTS):
                sign_in_headers = None
                req_writer = None
                raw_stream_started = False
                if request_index > 0:
                    self._idle_handlers.add(connection_task)
                try:
                    request_line = await asyncio.wait_for(reader.readline(), timeout=KEEP_ALIVE_IDLE_TIMEOUT)
                finally:
                    self._idle_handlers.discard(connection_task)
                if not request_line:
                    return

                request_str = request_line.decode("utf-8", errors="replace").strip()
                parts = request_str.split(" ")
                if len(parts) < 2:
                    writer.write(_json_response(HTTP_400, {"error": "bad request"}))
                    await writer.drain()
                    return

                method = parts[0].upper()
                raw_path = parts[1]
                http_version = parts[2].upper() if len(parts) >= 3 else "HTTP/1.0"

                headers = await self._read_headers(reader)
                parsed = urllib.parse.urlparse(raw_path)
                path = parsed.path
                streamed = method == "POST" and path == "/api/v1/config/import_upload"
                allow_gzip = _accepts_gzip(headers)
                remaining_requests = KEEP_ALIVE_MAX_REQUESTS - request_index
                wants_keep_alive = (
                    (request_index + 1 < KEEP_ALIVE_MAX_REQUESTS)
                    and _wants_keep_alive(http_version, headers)
                )

                # From this machine itself, no proxy in between: the only place an operator or agent token is taken from.
                local = operator_auth.direct_local(headers, peer_host=peer_host, listen_host=listen_host,
                                                   bind_host=self._host)
                area = operator_auth.access(path)
                sign_in_headers = SIGN_IN_HEADERS if area is operator_auth.Access.SIGN_IN else None

                # Refused before its body is read: another site's page cannot even upload.
                effective_allowed_hosts = (
                    *self._allowed_hosts,
                    *(self._remote_access.extra_allowed_hosts() if self._remote_access is not None else ()),
                )
                refused = request_guard.refusal(headers, bind_host=self._host, public_host=self._public_host,
                                                allowed_hosts=effective_allowed_hosts)
                if refused:
                    logger.warning("refused %s %s: %s", method, path, refused)
                    status, answer = (api_v1.error(ErrorCode.FORBIDDEN, refused) if streamed
                                      else (HTTP_403, {"error": refused}))
                    writer.write(_json_response(status, answer, headers=sign_in_headers))
                    await writer.drain()
                    return

                # While the database is unreachable only liveness and the file-based dashboard paths work;
                # every database-backed API is refused with one typed 503 before token validation (which needs the database).
                if await self._handle_degraded(method, path, writer):
                    return

                if area is operator_auth.Access.OPERATOR and not await self._is_operator(headers, local=local):
                    credential = operator_auth.presented(headers, port=self._port)
                    reason = operator_auth.WRONG if credential else operator_auth.REFUSAL
                    if (credential is not None and not local
                            and operator_auth.is_operator(headers, token=self._operator_token)):
                        reason = operator_auth.NOT_LOCAL
                    logger.warning("refused %s %s from %s: no operator credential%s", method, path, peer_host,
                                   " matched (one was presented)" if credential is not None else " was presented")
                    writer.write(_json_response(HTTP_401, {"error": reason},
                                                headers={"WWW-Authenticate": 'Bearer realm="looper"'}))
                    await writer.drain()
                    return

                if area is operator_auth.Access.AGENT and not local:
                    logger.warning("refused %s %s from %s: agent tokens are taken from this machine only", method, path,
                                   peer_host)
                    writer.write(_json_response(HTTP_401, {"error": operator_auth.NOT_LOCAL}))
                    await writer.drain()
                    return

                principal = None
                if area is operator_auth.Access.CLIENT:
                    try:
                        credential = operator_auth.bearer(headers)
                        token = (await asyncio.to_thread(operator_auth.read_token, self._runtime_root)
                                 if self._runtime_root and credential and credential.startswith("lmr_") else None)
                        if mobile_auth.is_device_bearer(headers):
                            transport_reason = self._mobile_transport_rejection(
                                headers, peer_host=peer_host, is_tls=is_tls, path=path
                            )
                            if transport_reason is not None:
                                status, answer = self._mobile_v1_transport_error(transport_reason)
                                writer.write(_json_response(status, answer, headers=V1_HEADERS))
                                await writer.drain()
                                return
                            device, reject_reason = await db_mobile_devices.lookup_device_token(
                                mobile_auth.device_token(headers) or "",
                                ip_hint=mobile_auth.client_ip_hint(headers, peer_host=peer_host),
                            )
                            if device is None:
                                mobile_auth.log_auth_rejected(
                                    reason=reject_reason or "invalid", path=path, peer_host=peer_host
                                )
                                status, answer = api_v1.error(ErrorCode.UNAUTHORIZED, "invalid or revoked device token")
                                writer.write(_json_response(status, answer, headers={
                                    **V1_HEADERS, "WWW-Authenticate": 'Bearer realm="looper"'}))
                                await writer.drain()
                                return
                            principal = api_v1.Principal(
                                "operator", device_id=device["device_id"], device_scope=device["scope"]
                            )
                        elif operator_auth.is_retrieval(headers, token=token, peer_host=peer_host,
                                                      listen_host=listen_host, bind_host=self._host):
                            # Scope is checked before body reads, uploads, streams or v1 dispatch. Never trust a
                            # caller-supplied client label to restrict an unrestricted operator credential.
                            if (method, path) not in operator_auth.RETRIEVAL_READS:
                                status, answer = api_v1.error(ErrorCode.FORBIDDEN,
                                    "the memory credential allows only the three retrieval reads")
                                writer.write(_json_response(status, answer, headers=V1_HEADERS))
                                await writer.drain()
                                return
                            principal = api_v1.OPERATOR
                        else:
                            principal = await self._client_principal(headers, local=local)
                    except Exception:
                        logger.warning("could not check an API client token for %s %s from %s", method, path, peer_host,
                                       exc_info=True)
                        status, answer = api_v1.error(
                            ErrorCode.UNAVAILABLE, "Looper could not check the token now; try again")
                        writer.write(_json_response(status, answer, headers=V1_HEADERS))
                        await writer.drain()
                        return
                    if principal is None:
                        logger.warning("refused %s %s from %s: no valid API client token%s", method, path, peer_host,
                                       " (one was presented)" if operator_auth.bearer(headers) is not None
                                       else " (none was presented)")
                        status, answer = api_v1.error(
                            ErrorCode.UNAUTHORIZED,
                            "a valid API client token is required: create one in Settings → API clients, "
                            "then run `loopercli login`")
                        writer.write(_json_response(status, answer, headers={
                            **V1_HEADERS, "WWW-Authenticate": 'Bearer realm="looper"'}))
                        await writer.drain()
                        return

                query = dict(urllib.parse.parse_qsl(
                    parsed.query, keep_blank_values=area is operator_auth.Access.DASHBOARD))
                cap = (config_imports.UPLOAD_MAX_BYTES if streamed or path == "/api/v1/config/import_preview"
                       else REQUEST_BODY_MAX_BYTES)
                if area is operator_auth.Access.SIGN_IN:
                    cap = 4096
                elif area is operator_auth.Access.WEBHOOK:
                    cap = webhooks.WEBHOOK_BODY_MAX_BYTES
                body = b""
                try:
                    content_length = int(headers.get("content-length", "0"))
                except ValueError:
                    content_length = -1
                if content_length < 0:
                    status, answer = (api_v1.error(ErrorCode.INVALID, "bad Content-Length") if streamed
                                      else (HTTP_400, {"error": "bad Content-Length"}))
                    writer.write(_json_response(status, answer, headers=V1_HEADERS if streamed else sign_in_headers))
                    await writer.drain()
                    return
                if content_length > cap:
                    message = (f"the request body has {content_length} bytes; "
                               f"{'a configuration import' if streamed else 'the server'} takes at most "
                               f"{cap // (1024 * 1024)} MiB ({cap} bytes)")
                    status, answer = (api_v1.error(ErrorCode.INVALID, message, status=HTTP_413) if streamed
                                      else (HTTP_413, {"error": message}))
                    writer.write(_json_response(status, answer, headers=V1_HEADERS if streamed else sign_in_headers))
                    await writer.drain()
                    return
                if streamed:
                    raw_stream_started = True
                    if headers.get("expect", "").lower() == "100-continue":
                        writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
                        await writer.drain()
                    await self._handle_v1(method, path, query, headers, b"", writer, principal,
                                          upload=(reader, content_length))
                    return
                if content_length > 0:
                    body = await asyncio.wait_for(
                        reader.readexactly(content_length), timeout=30.0
                    )

                req_writer = _HTTPResponseWriter(
                    writer,
                    can_keep_alive=lambda: wants_keep_alive and not self._stopping,
                    allow_gzip=allow_gzip,
                    remaining_requests=remaining_requests,
                )

                if method == "OPTIONS" and area is operator_auth.Access.DASHBOARD:
                    req_writer.write(_no_content())
                    await req_writer.drain()
                elif area is operator_auth.Access.SIGN_IN:
                    await self._handle_sign_in(method, path, query, headers, body, peer_host, req_writer)
                elif area is operator_auth.Access.MOBILE:
                    await self._handle_mobile_api(
                        method, path, query, headers, body, peer_host, local, reader, req_writer, is_tls=is_tls
                    )
                elif area is operator_auth.Access.WEBHOOK:
                    await self._handle_webhook_api(method, path, headers, body, req_writer)
                elif area is operator_auth.Access.AGENT:
                    await self._handle_agent_api(method, path, headers, body, req_writer)
                elif area is operator_auth.Access.CLIENT:
                    v1_headers = headers
                    if "last-event-id" not in headers and query.get("last_event_id"):
                        v1_headers = {**headers, "last-event-id": query["last_event_id"]}
                    if method == "GET" and path == "/api/v1/events/stream":
                        if principal.kind != "operator":
                            status, answer = api_v1.error(ErrorCode.FORBIDDEN, "operator identity is required")
                            req_writer.write(_json_response(status, answer, headers=V1_HEADERS))
                            await req_writer.drain()
                        else:
                            raw_stream_started = True
                            stream = asyncio.create_task(self._v1_events_stream(query, v1_headers, principal, writer))
                            device_id = principal.device_id if principal is not None else None
                            if device_id:
                                self._register_device_stream(device_id, stream, writer)
                            disconnected = asyncio.create_task(reader.read())
                            try:
                                await asyncio.wait((stream, disconnected), return_when=asyncio.FIRST_COMPLETED)
                            finally:
                                if device_id:
                                    self._unregister_device_stream(device_id, stream, writer)
                                for task in (stream, disconnected):
                                    if not task.done():
                                        task.cancel()
                                await asyncio.gather(stream, disconnected, return_exceptions=True)
                            return
                    elif method == "POST" and path in ("/api/v1/tasks/activity_stream",
                            "/api/v1/operator_chat/reply_events", "/api/v1/operator_chat/thread_events"):
                        raw_stream_started = True
                        stream = asyncio.create_task(self._handle_v1(method, path, query, v1_headers, body, writer, principal))
                        device_id = principal.device_id if principal is not None else None
                        if device_id:
                            self._register_device_stream(device_id, stream, writer)
                        disconnected = asyncio.create_task(reader.read())
                        try:
                            await asyncio.wait((stream, disconnected), return_when=asyncio.FIRST_COMPLETED)
                        finally:
                            if device_id:
                                self._unregister_device_stream(device_id, stream, writer)
                            for task in (stream, disconnected):
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(stream, disconnected, return_exceptions=True)
                        return
                    else:
                        await self._handle_v1(method, path, query, v1_headers, body, req_writer, principal)
                elif path == operator_auth.SIGN_IN_LINK_PATH:
                    await self._sign_in_link(method, headers, peer_host, req_writer)
                elif area is operator_auth.Access.OPERATOR:
                    await self._route_api(method, path, query, body, req_writer, headers)
                else:
                    await self._serve_static(path, req_writer, headers=headers, query=query, local=local)

                is_closing = getattr(writer, "is_closing", None)
                if not req_writer.keep_alive or self._stopping or (callable(is_closing) and is_closing()):
                    return

        except (asyncio.TimeoutError, ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception:
            logger.exception("error handling HTTP request")
            if req_writer is not None:
                req_writer.keep_alive = False
            # Never inject a fallback 500 frame after headers/bytes were already sent on the wire.
            if not raw_stream_started and (req_writer is None or getattr(req_writer, "_first_write", True)):
                try:
                    writer.write(_json_response(HTTP_500, {"error": "internal server error"}, headers=sign_in_headers))
                    await writer.drain()
                except Exception:
                    pass
        finally:
            self._idle_handlers.discard(connection_task)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            finally:
                self._handlers.pop(connection_task, None)

    async def _handle_degraded(self, method: str, path: str, writer: asyncio.StreamWriter) -> bool:
        """Answer what still works without the database. True when this connection has its response already.

        The liveness route stays open without a credential (nothing it returns is private, and probes carry no
        database-backed session); sign-in and the dashboard pages are file-based and keep flowing through the
        normal path; every other API gets the same typed 503 instead of reaching a database-backed operation.
        """
        if self._degraded is None:
            return False
        if method == "POST" and path == DEGRADED_HEALTH_PATH:
            writer.write(_json_response(HTTP_200, self._degraded.health_body(), headers=V1_HEADERS))
            await writer.drain()
            return True
        if path.startswith("/api/") and path != operator_auth.SIGN_IN_LINK_PATH:
            status, answer = api_v1.error(
                ErrorCode.UNAVAILABLE, f"Looper is degraded: {DEGRADED_HINT}",
                details={"reason": DEGRADED_REASON})
            writer.write(_json_response(status, answer, headers=V1_HEADERS))
            await writer.drain()
            return True
        return False

    async def _client_principal(self, headers: Mapping[str, str], *, local: bool = False) -> api_v1.Principal | None:
        """Who calls ``/api/v1``: the operator, an API client (a local, direct caller with an ``lpc_`` bearer token),
        or nobody. ``find`` raises when the database is down."""
        if await self._is_operator(headers, local=local):
            return api_v1.OPERATOR
        token = operator_auth.bearer(headers)
        if token is None or not token.startswith(db_api_clients.TOKEN_PREFIX) or not local:
            return None
        client = await db_api_clients.find(token)
        if client is None:
            return None
        try:
            await db_api_clients.touch(client["id"])
        except Exception:
            logger.debug("could not note the use of API client %s", client["id"], exc_info=True)
        return api_v1.Principal("client", client["id"], client["name"])

    async def _handle_v1(self, method: str, path: str, query: dict[str, str], headers: Mapping[str, str],
                         body: bytes, writer: asyncio.StreamWriter, principal: api_v1.Principal, *,
                         upload: tuple[asyncio.StreamReader, int] | None = None) -> None:
        started = self._clock()
        operation = api_v1.find(method, path)
        timing = ApiTiming()
        token = current_api_timing.set(timing)
        task = asyncio.current_task()
        snapshot = asyncio.get_running_loop().call_later(API_SLOW_SECONDS, _snapshot_awaiting, task, timing)
        stream = operation is not None and operation.stream
        stream_writer = _FirstByteWriter(writer, self._clock, started) if stream else None
        outcome = "error:internal"
        try:
            outcome = await self._respond_v1(method, path, query, headers, body,
                                             stream_writer if stream_writer is not None else writer,
                                             principal, operation=operation, upload=upload)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            snapshot.cancel()
            try:
                # asyncpg's synchronous query loggers run via call_soon with this
                # request's copied context and update the same mutable timing.
                await asyncio.sleep(0)
                elapsed_ms = (self._clock() - started) * 1000
                ms = int(elapsed_ms)
                if operation is not None:
                    op = operation.operation_id
                    if not stream:
                        self._record_api_latency(op, ms)
                    if op != "openapi":
                        if stream_writer is not None:
                            logger.info("api client=%s op=%s status=%s ms=%d first_byte_ms=%s",
                                        principal.key, op, outcome, ms, stream_writer.first_byte_ms)
                        else:
                            logger.info("api client=%s op=%s status=%s ms=%d", principal.key, op, outcome, ms)
                    if not stream and elapsed_ms > API_SLOW_SECONDS * 1000:
                        logger.warning("api slow client=%s op=%s status=%s ms=%d db_ms=%d db_queries=%d other_ms=%d awaiting=%s",
                                       principal.key, op, outcome, ms, timing.db_ms, timing.db_queries,
                                       ms - timing.db_ms, timing.awaiting)
            finally:
                current_api_timing.reset(token)

    async def _respond_v1(self, method: str, path: str, query: dict[str, str], headers: Mapping[str, str],
                          body: bytes, writer: asyncio.StreamWriter, principal: api_v1.Principal, *,
                          operation: api_v1.Operation | None,
                          upload: tuple[asyncio.StreamReader, int] | None = None) -> str:
        refused: tuple[str, dict[str, Any]] | None = None
        json_started = False

        async def export_json(arguments: dict[str, Any]) -> dict[str, Any]:
            # Keep the snapshot and chunks on the writer path; no second full document in memory.
            from ..db.connection import get_pool
            nonlocal json_started
            async with get_pool().acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
                chunks = config_transfer.export_chunks(conn,
                    include_projects=bool(arguments.get("include_projects")),
                    include_secrets=bool(arguments.get("include_secrets")))
                try:
                    first = await anext(chunks)  # pre-header failures still get a typed JSON refusal
                    writer.write((f"HTTP/1.1 {HTTP_200}\r\nContent-Type: application/json; charset=utf-8\r\n"
                                  "X-Content-Type-Options: nosniff\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
                                  '{"status":"ok","result":{"document":').encode() + first.encode("utf-8"))
                    json_started = True
                    await writer.drain()
                    async for chunk in chunks:
                        writer.write(chunk.encode("utf-8"))
                        await writer.drain()
                finally:
                    await chunks.aclose()
            # Only close the envelope after the snapshot exits successfully. A failed download is invalid JSON.
            writer.write(b"}}")
            await writer.drain()
            return {}

        # An API client's write is refused here unless ``client_policy`` allows it: before an upload's body is read,
        # and before any operation (domain, tool, online or hand) validates, asks or runs. An ``AWAIT_REQUEST`` call
        # that carries no ``NEVER`` field and matches its ``ClientConfirmRule`` passes through to ``ClientOps`` so it
        # is stored as a pending request for the operator rather than refused outright. Operator-only operations are
        # refused below without ever parsing their body.
        raw_body: dict[str, Any] | None = None
        policy: str | None = None
        policy_reason: str | None = None
        if principal.kind != "operator" and operation is not None and not operation.operator_only:
            raw_body = {} if upload is not None else self._v1_body(body)
            request_args = ({**raw_body, "action": operation.action}
                            if isinstance(raw_body, Mapping) and operation.action else raw_body)
            allow_request = (upload is None and isinstance(raw_body, Mapping)
                             and operation.client_confirm.applies(request_args))
            refused_pair = await client_policy.refusal_with_reason(
                operation.operation_id, raw_body,
                client_id=principal.client_id, write=client_policy.writes(operation),
                allow_request=allow_request)
            if refused_pair is not None:
                policy, policy_reason = refused_pair
        if policy is not None:
            log_refusal(logger, operation, principal, f"forbidden ({policy_reason})" if policy_reason else "forbidden")
            if self._client_ops is not None:  # the action trail keeps the refused call, by name only
                await self._client_ops.refused(principal, headers.get("x-looper-session") or DEFAULT_SESSION,
                                               operation.operation_id, raw_body if upload is None else {},
                                               operation.risk)
            status, answer = api_v1.error(ErrorCode.FORBIDDEN, policy)
        elif (principal.device_scope == "read_only" and operation is not None
              and not mobile_auth.is_read_only_allowed(operation)):
            mobile_auth.log_auth_rejected(
                reason="read_only", path=path, peer_host=None, device_id=principal.device_id
            )
            log_refusal(logger, operation, principal, "forbidden")
            status, answer = api_v1.error(
                ErrorCode.FORBIDDEN,
                "device_read_only: this mobile device has read-only access",
                details={"reason": "device_read_only"},
            )
        elif operation is not None and operation.operator_only and principal.kind != "operator":
            # Before any upload byte is read or staged, as for every operator-only operation.
            log_refusal(logger, operation, principal, "forbidden")
            status, answer = api_v1.error(ErrorCode.FORBIDDEN, "operator identity is required")
        elif upload is not None:
            domain = api_v1.domain_for(operation)
            status, answer = await domain.receive(self, *upload, principal, headers)
        elif operation is not None and operation.stream and api_v1.domain_for(operation) is not None:
            refused = await self._v1_domain(operation, headers, body, principal, writer=writer)
            status, answer = refused or (api_v1.OK, {"status": "ok"})
        elif operation is not None and operation.operation_id == "chat.send":
            refused = await self._v1_chat_send(body, principal, writer)
            status, answer = refused or (api_v1.OK, {"status": "ok"})
        elif operation is not None and operation.operation_id == "config.export":
            status, answer = await self._v1_online(operation, headers, body, principal, json_export=export_json)
        else:
            status, answer = await self._answer_v1(method, path, operation, headers, body, principal)
        outcome = (answer["status"] if answer.get("status") in ("ok", "needs_confirmation", "pending_operator")
                   else f"error:{answer['error']['code']}" if "error" in answer else status)
        if json_started:
            return outcome  # A failed export stays visibly truncated; never send a second response.
        if operation is not None and operation.stream and refused is None and answer.get("status") == "ok":
            return outcome  # the stream is written
        if method in ("POST", "PUT", "PATCH", "DELETE") and answer.get("status") == "ok":
            if not (
                path == "/api/v1/system/capability_settings"
                and (self._v1_body(body) or {}).get("action", "get") == "get"
            ):
                self._on_v1_mutation(path, operation, answer)
        writer.write(_json_response(status, answer, headers=V1_HEADERS))
        await writer.drain()
        return outcome

    @staticmethod
    def _is_v1_read_only(path: str, op_id: str, operation: api_v1.Operation | None) -> bool:
        """True when a v1 POST/GET operation is read-only and must never emit ``*.changed`` SSE mutations."""
        if operation is not None:
            if operation.risk == "read":
                return True
            if operation.risk is not None:
                return False
        tail = path.rsplit("/", 1)[-1]
        if tail.endswith("_get") or path.endswith((
            "/list",
            "/get",
            "/read",
            "/status",
            "/summary",
            "/search",
            "/inspect",
            "/preview",
            "/page",
            "/export",
            "/import_preview",
            "/conversations",
            "/messages",
            "/whoami",
            "/check",
            "/openapi.json",
        )):
            return True
        if op_id in ("whoami", "openapi", "system.check"):
            return True
        return op_id.endswith((
            ".list",
            ".get",
            "_get",
            ".read",
            ".status",
            ".summary",
            ".search",
            ".inspect",
            ".preview",
            ".page",
            ".export",
            ".import_preview",
            ".conversations",
            ".messages",
        ))

    def _on_v1_mutation(self, path: str, operation: api_v1.Operation | None, answer: Mapping[str, Any]) -> None:
        """Emit lightweight ``*.changed`` SSE events and bump ``config_revision`` after successful v1 writes."""
        if operation is None and path not in ("/api/v1/system/capability_settings", "/api/v1/confirm"):
            return
        op_id = operation.operation_id if operation is not None else path.removeprefix("/api/v1/").replace("/", ".")
        if self._is_v1_read_only(path, op_id, operation):
            return
        topics = _v1_change_topics(path, op_id)
        if topics:
            ts = datetime.now(timezone.utc).isoformat()
            result = answer.get("result")
            task_id = (
                str(result.get("task_id") or "")
                if isinstance(result, Mapping) and isinstance(result.get("task_id"), str)
                else "*"
            ) or "*"
            for topic in topics:
                self._broadcaster.publish_topic(
                    topic,
                    {"type": topic, "operation": op_id, "path": path, "ts": ts},
                    task_id=task_id if topic == "task.changed" else "*",
                )
        if _v1_bumps_config_revision(path, op_id):
            config_revision.bump(op_id)
        if topics and "task.changed" in topics:
            projects.invalidate_task_detail_cache(None if task_id == "*" else task_id)
        elif _v1_bumps_config_revision(path, op_id) or path.startswith(("/api/v1/tasks/", "/api/v1/ops/gates/", "/api/v1/ops/tasks/", "/api/v1/projects/")):
            projects.invalidate_task_detail_cache(None)
        for listener in list(self._mutation_listeners):
            try:
                listener(path, op_id)
            except Exception:
                logger.debug("mutation listener failed for %s", op_id, exc_info=True)

    @staticmethod
    def _v1_body(body: bytes) -> dict[str, Any] | None:
        """The JSON object a request carries (empty for no body); None when it is anything else."""
        try:
            data = json.loads(body) if body.strip() else {}
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def _answer_v1(self, method: str, path: str, operation: api_v1.Operation | None,
                         headers: Mapping[str, str], body: bytes,
                         principal: api_v1.Principal) -> tuple[str, dict[str, Any]]:
        if operation is None and method == "POST" and path == "/api/v1/system/capability_settings":
            if principal.kind != "operator":
                return api_v1.error(ErrorCode.FORBIDDEN, "operator identity is required")
            data = self._v1_body(body)
            if data is None or data.get("capability") != "browser":
                return api_v1.error(ErrorCode.INVALID, "capability must be 'browser'")
            from .action_levels import ActionLevel
            from .ops import optional_capabilities

            action = data.get("action") or "get"
            if action == "get":
                return api_v1.OK, {"status": "ok", "result": optional_capabilities.browser_settings_view()}
            if action == "update":
                changes = data.get("changes")
                if not isinstance(changes, dict) or not changes:
                    return api_v1.error(ErrorCode.INVALID, "changes must be a non-empty JSON object")
                if changes.get("user_chrome") is True:
                    return api_v1.error(ErrorCode.INVALID, "user_chrome (Mode B) is not implemented yet")
                if self._client_ops is None:
                    return api_v1.error(ErrorCode.UNAVAILABLE, "the API is not ready")

                schema = {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["changes"],
                    "properties": {
                        "changes": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "enabled": {"type": ["boolean", "null"]},
                                "user_chrome": {"type": ["boolean", "null"]},
                                "desktop": {"type": ["boolean", "null"]},
                                "retention_days": {"type": ["integer", "null"], "minimum": 1, "maximum": 3650},
                            },
                        },
                    },
                }

                async def _cap_impact(call: Call) -> str:
                    raw_changes = call.arguments["changes"]
                    if not raw_changes:
                        raise OpError(ErrorCode.INVALID, "changes must be a non-empty JSON object")
                    if raw_changes.get("user_chrome") is True:
                        raise OpError(ErrorCode.INVALID, "user_chrome (Mode B) is not implemented yet")
                    parts = ", ".join(f"{k}={v!r}" for k, v in sorted(raw_changes.items()))
                    return f"Update managed browser capability settings ({parts})?"

                async def _cap_run(call: Call) -> dict[str, Any]:
                    raw_changes = call.arguments["changes"]
                    if raw_changes.get("user_chrome") is True:
                        raise OpError(ErrorCode.INVALID, "user_chrome (Mode B) is not implemented yet")
                    try:
                        updated = await optional_capabilities.browser_settings_update(raw_changes)
                    except ValueError as exc:
                        raise OpError(ErrorCode.INVALID, str(exc)) from None
                    logger.info(
                        "operator %s updated browser capability settings: %s",
                        principal.key,
                        sorted(raw_changes.keys()),
                    )
                    return updated

                async def _cap_level(arguments: Mapping[str, Any]) -> ActionLevel:
                    _ = arguments
                    return ActionLevel.INSIDE

                tool = Tool(
                    name="system.capability_settings_update",
                    description="Update managed browser capability settings.",
                    schema=schema,
                    risk=Risk.HIGH,
                    run=_cap_run,
                    escalate=_cap_impact,
                )
                answer = await self._call_v1(
                    principal,
                    headers.get("x-looper-session") or DEFAULT_SESSION,
                    tool.name,
                    {"changes": changes},
                    tool=tool,
                    level_of=_cap_level,
                    validator=api_v1.validate_arguments,
                )
                return api_v1.answer_status(answer), answer
            return api_v1.error(ErrorCode.INVALID, "action must be 'get' or 'update'")
        if operation is None:
            other = api_v1.allowed_method(path)
            if other is not None:
                return api_v1.error(ErrorCode.INVALID, f"use {other}", status=HTTP_405)
            return api_v1.error(ErrorCode.NOT_FOUND, f"no {method} {path}")
        if operation.operator_only and principal.kind != "operator":
            log_refusal(logger, operation, principal, "forbidden")
            return api_v1.error(ErrorCode.FORBIDDEN, "operator identity is required")
        if api_v1.domain_for(operation) is not None:
            return await self._v1_domain(operation, headers, body, principal)
        if operation.operation_id == "openapi":
            return api_v1.OK, api_v1.document()
        if operation.operation_id == "whoami":
            return api_v1.OK, api_v1.whoami(principal)
        if operation.operation_id == "chat.messages":
            return await self._v1_chat_messages(body, principal, operation)
        if operation.operation_id == "chat.conversations":
            return await self._v1_chat_conversations(body, principal, operation)
        if operation in api_v1.ONLINE_OPERATIONS:
            return await self._v1_online(operation, headers, body, principal)
        if self._client_ops is None:
            return api_v1.error(ErrorCode.UNAVAILABLE, "the API is not ready")
        session = headers.get("x-looper-session") or DEFAULT_SESSION
        data = self._v1_body(body)
        if data is None:
            return api_v1.error(ErrorCode.INVALID, "the body must be a JSON object")
        if operation.tool is not None:
            if "action" in data and operation.action:
                return api_v1.error(ErrorCode.INVALID, "action is part of the path")
            arguments = {**data, "action": operation.action} if operation.action else data
            call_kwargs: dict[str, Any] = {}
            if operation.operation_id == "task_control.stop":
                from .ops import check_arguments
                stop_schema = {
                    **operation.request,
                    "properties": {**operation.request["properties"], "action": {"const": "stop"}},
                    "required": [*(operation.request.get("required") or ()), "action"],
                }
                call_kwargs["validator"] = lambda _schema, raw, _s=stop_schema: check_arguments(_s, raw)
            answer = await self._call_v1(principal, session, operation.tool, arguments, **call_kwargs)
        elif operation.operation_id == "confirm":
            confirmation_id = data.get("confirmation_id")
            if not isinstance(confirmation_id, str) or not confirmation_id:
                return api_v1.error(ErrorCode.INVALID, "confirmation_id is required")
            answer = await self._client_ops.confirm(principal, session, confirmation_id)
        else:
            return api_v1.error(ErrorCode.NOT_FOUND, "not available yet")
        return api_v1.answer_status(answer), answer

    async def _call_v1(self, principal: api_v1.Principal, session: str, name: str, data: Any,
                       **kwargs: Any) -> dict[str, Any]:
        # Opening chats or granting their Manager all tools also requires operator consent.
        cost_consent = isinstance(data, Mapping) and (
            (name == "cost_guard.update" and data.get("mode") == "enforce")
            or (name == "cost_holds.decide" and data.get("new_limit_usd") is not None))
        requires_consent = cost_consent or principal.kind == "client" or name in (
            "manager_chat_bindings.put", "channel_chat_admissions.put", "chat_scope_overrides.put", "chat_scope_overrides.delete",
            "managers.update", "memory.settings_put", "memory_lessons.settings_put",
            "tasks.hold_release", "engine_settings.update", "dsh_plugins.register", "dsh_plugins.unregister",
            "dsh_plugins.switch_update", "client_requests.confirm", "system.capability_settings_update",
            "browser.settings_update", "browser.profile_update", "browser.project_update")
        return await self._client_ops.call(principal, session, name, data,
                                          require_confirmation=requires_consent, **kwargs)

    def _domain_invoke(self, operation: api_v1.Operation, headers: Mapping[str, str],
                       principal: api_v1.Principal) -> Callable[..., Awaitable[Any]]:
        """Calls a domain callback as ``principal`` and maps what it raises to the operation's errors."""
        async def invoke(callback: Any, arguments: dict[str, Any], *extra: Any) -> Any:
            try:
                return await callback(self, operation, arguments, principal, headers, *extra)
            except PublicOpError:
                raise
            except OpError:
                if not operation.credential_write:
                    raise
                raise OpError(ErrorCode.INVALID, "invalid credential request") from None
            except projects.RequestError as exc:
                code = next((code for code, status in api_v1.STATUS.items() if status == exc.status), ErrorCode.INVALID)
                message = (str(exc) if operation.operation_id in
                           ("project_admin.preview_move_dir", "project_admin.move_dir") else "the operation was refused")
                raise OpError(code, message) from None
            except ValueError:
                raise OpError(ErrorCode.INVALID, "invalid request") from None
            except Exception:
                logger.warning("domain operation %s failed", operation.operation_id)
                raise OpError(ErrorCode.UNAVAILABLE, "the operation failed; try again later") from None
        return invoke

    def _domain_tool(self, operation: api_v1.Operation, headers: Mapping[str, str],
                     principal: api_v1.Principal) -> Tool:
        """The domain operation as a ``Tool``: what a client's call runs, and what a stored client request is
        rebuilt into when the operator confirms it."""
        domain = api_v1.domain_for(operation)
        invoke = self._domain_invoke(operation, headers, principal)
        # The operations whose confirmed run is bound to what their impact read (``call.confirmation``).
        bound = operation.operation_id in ("manager_chat_bindings.put", "managers.update", "installs.create",
                                           "installs.update", "dsh_plugins.register", "project_admin.update")

        async def run(call: Call) -> dict[str, Any]:
            if bound:
                return await invoke(domain.run, call.arguments, call.confirmation)
            return await invoke(domain.run, call.arguments)

        async def impact(call: Call) -> str | None:
            result = (await invoke(domain.impact, call.arguments, call.confirmation) if bound else
                      await invoke(domain.impact, call.arguments))
            if (operation.risk == "high" and not isinstance(result, str)
                    and not (principal.kind == "operator" and operation.operation_id == "managers.update")):
                raise OpError(ErrorCode.UNAVAILABLE, "the operation has no confirmation impact")
            return result

        return Tool(name=operation.operation_id, description=operation.description, schema=operation.request or {},
                    risk=Risk(operation.risk), run=run,
                    escalate=impact if callable(getattr(domain, "impact", None)) else None)

    async def _resolve_request_tool(self, operation_id: str, principal: api_v1.Principal) -> Admission | None:
        """The operation a stored client request names as it is now: its tool rebuilt to run as its client, with the
        validator, the operator-only flag and the rule a new call would meet (``ClientOps.apply_request``)."""
        if self._client_ops is not None and (tool := self._client_ops.tools.get(operation_id)) is not None:
            return Admission(tool, operator_only=tool.name in api_v1.OPERATOR_ONLY_TOOLS)
        operation = next((op for op in api_v1.operations() if op.operation_id == operation_id
                          and api_v1.domain_for(op) is not None), None)
        if operation is None:
            return None
        return Admission(self._domain_tool(operation, {}, principal),
                         validator=getattr(api_v1.domain_for(operation), "validate_arguments",
                                           api_v1.validate_arguments),
                         operator_only=operation.operator_only, client_confirm=operation.client_confirm)

    async def _v1_domain(self, operation: api_v1.Operation, headers: Mapping[str, str], body: bytes,
                         principal: api_v1.Principal, *, writer: asyncio.StreamWriter | None = None
                         ) -> tuple[str, dict[str, Any]] | None:
        domain = api_v1.domain_for(operation)
        if operation.operator_only and principal.kind != "operator":
            log_refusal(logger, operation, principal, "forbidden")
            return api_v1.error(ErrorCode.FORBIDDEN, "operator identity is required")

        invoke = self._domain_invoke(operation, headers, principal)

        try:
            data = self._v1_body(body)
            if data is None:
                raise OpError(ErrorCode.INVALID, "the body must be a JSON object")
            # Only explicitly declared dashboard operations bypass the operator action trail.
            if ((principal.kind == "operator" and not operation.audit_operator)
                    or writer is not None or operation.credential_write
                    or operation.risk in (None, "read")):
                arguments = api_v1.validate_arguments(operation.request or {}, data)
                if writer is not None:
                    return await invoke(domain.stream, arguments, writer)
                return api_v1.OK, {"status": "ok", "result": _serialize(await invoke(domain.run, arguments))}
            if self._client_ops is None:
                raise OpError(ErrorCode.UNAVAILABLE, "the API is not ready")

            tool = self._domain_tool(operation, headers, principal)
            async def level(arguments: Mapping[str, Any]) -> Any:
                # where the operation's call reaches, for the outbound review (``Operation.level``)
                return await operation.level_of(arguments) if operation.level_of is not None else operation.level

            answer = await self._call_v1(principal, headers.get("x-looper-session") or DEFAULT_SESSION,
                                         tool.name, data, tool=tool, level_of=level,
                                         client_confirm=operation.client_confirm,
                                         validator=getattr(domain, "validate_arguments", api_v1.validate_arguments))
            if answer.get("status") == "error":
                log_refusal(logger, operation, principal, answer["error"]["code"])
            return api_v1.answer_status(answer), answer
        except OpError as exc:
            log_refusal(logger, operation, principal, exc.code.value)
            public = not operation.credential_write or isinstance(exc, PublicOpError)
            return api_v1.error(exc.code, str(exc) if public else "invalid credential request",
                                details=None if operation.credential_write else exc.details,
                                field=None if operation.credential_write else exc.field)

    async def _v1_online(self, operation: api_v1.Operation, headers: Mapping[str, str], body: bytes,
                         principal: api_v1.Principal, *, json_export: Callable[..., Awaitable[Any]] | None = None
                         ) -> tuple[str, dict[str, Any]]:
        name = operation.operation_id
        # The password and session operations; other operator-only ones (configuration, system check) are not them.
        credential = name in CREDENTIAL_OPERATIONS
        # Refuse before validating arguments: credential requests never enter the ops argument audit trail.
        if operation.operator_only and principal.kind != "operator":
            return api_v1.error(ErrorCode.FORBIDDEN, "operator identity is required")
        data = self._v1_body(body)
        if data is None:
            return api_v1.error(ErrorCode.INVALID, "the body must be a JSON object")
        try:
            # Validation errors can contain values; never echo a password supplied as an unexpected property.
            try:
                schema = operation.request or {}
                if name == "auth.set_password":
                    # The tool validator trims minLength; passwords must keep the offline command's raw length.
                    schema = {**schema, "properties": {**schema["properties"], "password": {"type": "string"}}}
                data = check_arguments(schema, data)
            except OpError:
                if credential:
                    raise OpError(ErrorCode.INVALID, "invalid credential request") from None
                raise
            if credential:
                if self._runtime_root is None:
                    raise OpError(ErrorCode.UNAVAILABLE, "the server has no runtime root")
                async with self._sign_in_lock:
                    if name == "auth.set_password":
                        user = data.get("user", "admin")
                        if not isinstance(user, str) or not isinstance(data["password"], str):
                            raise OpError(ErrorCode.INVALID, "invalid credential request")
                        await asyncio.to_thread(operator_auth.set_password, self._runtime_root, user, data["password"])
                        result = {"user": user, "password_set": True}
                    elif name == "auth.clear_password":
                        result = {"removed": await asyncio.to_thread(operator_auth.clear_password, self._runtime_root)}
                    else:
                        await asyncio.to_thread(self._sessions.clear)
                        result = {"signed_out": True}
                    # The password functions end the stored sessions; unused sign-in links end here.
                    self._sign_in_codes = operator_auth.SignInCodes()
                    if self._password_cache is not None:
                        self._password_cache.drop()
                return api_v1.OK, {"status": "ok", "result": result}
            if name == "system.check":
                if self._ops_config is None:
                    raise OpError(ErrorCode.UNAVAILABLE, "the server has no ops settings for self checks")
                checks = await self_check.run_checks(self._ops_config, claude_bin=self._claude_bin)
                return api_v1.OK, {"status": "ok", "result": {"checks": [c.to_dict() for c in checks]}}
            if self._client_ops is None:
                raise OpError(ErrorCode.UNAVAILABLE, "the API is not ready")

            async def run(call: Call) -> dict[str, Any]:
                try:
                    if name == "config.export":
                        if json_export is None:
                            raise OpError(ErrorCode.UNAVAILABLE, "configuration export requires the JSON writer")
                        return await json_export(call.arguments)
                    if self._config_imports is None:
                        raise OpError(ErrorCode.UNAVAILABLE, "the server has no runtime root")
                    if name == "config.import_preview":
                        raw = json.dumps(call.arguments["document"], ensure_ascii=False).encode()
                        reader = asyncio.StreamReader()
                        reader.feed_data(raw)
                        reader.feed_eof()
                        from .v1_domains.configuration import CONFIG_IMPORT_DOCUMENT
                        return await self._config_imports.receive(reader, len(raw), owner=principal.key,
                            policy=principal.kind,
                            validate=lambda document: api_v1.validate_arguments(CONFIG_IMPORT_DOCUMENT, document))
                    return await self._apply_import(self._config_imports, call.arguments["import_id"],
                                                    owner=principal.key)
                except config_transfer.ConfigFileError as exc:
                    raise OpError(ErrorCode.INVALID, str(exc)) from None
                except config_imports.ImportNotFound as exc:
                    raise OpError(ErrorCode.NOT_FOUND, str(exc)) from None
                except (config_imports.ImportConflict, config_transfer.SchemaChangePending) as exc:
                    raise OpError(ErrorCode.CONFLICT, str(exc)) from None

            async def impact(call: Call) -> str:
                if self._config_imports is None:
                    raise OpError(ErrorCode.UNAVAILABLE, "the server has no runtime root")
                try:
                    await self._config_imports.check_policy(call.arguments["import_id"], owner=principal.key)
                except config_imports.ImportNotFound as exc:
                    raise OpError(ErrorCode.NOT_FOUND, str(exc)) from None
                except config_transfer.ConfigFileError as exc:
                    raise OpError(ErrorCode.INVALID, str(exc)) from None
                return f"Apply configuration import {call.arguments['import_id']} in one transaction."

            applying = name == "config.import_apply"
            tool = Tool(name=name, description=operation.description, schema=operation.request or {},
                        risk=Risk.HIGH if applying else Risk.READ, run=run, escalate=impact if applying else None)
            answer = await self._call_v1(principal, headers.get("x-looper-session") or DEFAULT_SESSION,
                                                  name, data, tool=tool)
            return api_v1.answer_status(answer), answer
        except OpError as exc:
            return api_v1.error(exc.code, str(exc))
        except ValueError:
            return api_v1.error(ErrorCode.INVALID, "invalid credential request" if credential
                                else "invalid request")
        except Exception:
            # No exception text or traceback: credential failures must not expose request values.
            logger.warning("online operation %s failed", name)
            return api_v1.error(ErrorCode.UNAVAILABLE, "the operation failed; try again later")

    # --- /api/v1 chat ---

    @classmethod
    def _v1_chat_arguments(cls, body: bytes, principal: api_v1.Principal,
                           operation: api_v1.Operation) -> dict[str, Any] | tuple[str, dict[str, Any]]:
        """The checked arguments of a chat call, or its refusal: the operator has the dashboard's chat, and the
        arguments are those the operation declares (a client cannot name itself or pass a key)."""
        if principal.kind != "client":
            return api_v1.error(
                ErrorCode.FORBIDDEN, "loopercli chat needs an API client token; the dashboard has its own chat")
        data = cls._v1_body(body)
        if data is None:
            return api_v1.error(ErrorCode.INVALID, "the body must be a JSON object")
        try:
            return check_arguments(operation.request or {}, data)
        except OpError as exc:
            return api_v1.error(exc.code, str(exc))

    async def _v1_chat_send(self, body: bytes, principal: api_v1.Principal,
                            writer: asyncio.StreamWriter) -> tuple[str, dict[str, Any]] | None:
        """``POST /api/v1/chat/send``: the message goes to the Manager and its reply streams back as server-sent
        events; None once the stream is written, else the refusal."""
        from ..db import chat as db_chat

        operation = api_v1.find("POST", f"{api_v1.PREFIX}/chat/send")
        assert operation is not None
        arguments = self._v1_chat_arguments(body, principal, operation)
        if isinstance(arguments, tuple):
            return arguments
        text = arguments["text"].strip()
        if not text:
            return api_v1.error(ErrorCode.INVALID, "text is required")
        manager_id, conversation_id = arguments.get("manager_id"), arguments.get("conversation_id")
        try:
            target = await resolve_chat_target(
                {"kind": "manager", "id": manager_id} if manager_id else None, self._task_router, self._managers)
            if conversation_id is None:
                conversation_id = api_v1.CONVERSATION_PREFIX + secrets.token_hex(8)
                await db_chat.claim_thread(conversation_id, target.agent_id, client_id=principal.client_id)
            else:
                if await db_chat.thread_client(conversation_id) != principal.client_id:
                    return api_v1.error(ErrorCode.NOT_FOUND, f"no conversation {conversation_id} of this client")
                owner = await db_chat.thread_owner(conversation_id) or "manager"
                if manager_id and manager_id != owner:
                    return api_v1.error(
                        ErrorCode.CONFLICT, f"conversation {conversation_id} belongs to Manager {owner}")
                target = await resolve_chat_target(
                    None if owner == "manager" and self._managers is None else {"kind": "manager", "id": owner},
                    self._task_router, self._managers)
        except ChatTargetError as exc:
            return api_v1.error(ErrorCode.CONFLICT if exc.status == HTTP_409 else ErrorCode.INVALID, str(exc))
        message_id = f"cli-m-{uuid.uuid4().hex[:12]}"
        result = await self._deliver_chat(
            text=text, target=target, session_id=conversation_id, message_id=message_id,
            language=arguments.get("language") or "zh",
            client={"id": principal.client_id, "name": principal.client_name})
        correlation_id = result["correlation_id"]

        def frame(kind: str, payload: Mapping[str, Any]) -> bytes:
            return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")

        try:
            writer.write((
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n"
                "X-Content-Type-Options: nosniff\r\nX-Accel-Buffering: no\r\nConnection: close\r\n\r\n").encode("utf-8"))
            writer.write(frame("accepted", {
                "conversation_id": conversation_id, "message_id": message_id, "manager_id": target.agent_id}))
            await writer.drain()
            finished = False
            async for event in self._web_adapter.iter_sse_events(correlation_id, timeout=api_v1.CHAT_STREAM_SECONDS):
                kind, payload = event.get("kind", "message"), event.get("payload") or {}
                if kind == "answer.delta":
                    writer.write(frame("delta", {"text": payload.get("text", "")}))
                elif kind == "agent.phase":
                    writer.write(frame("status", {"label": payload.get("label", "")}))
                elif kind == "answer.final":
                    finished = True
                    writer.write(frame("final", {"text": payload.get("text", ""),
                                                 "outcome": payload.get("outcome", "answered")}))
                elif kind == "heartbeat":
                    writer.write(frame("heartbeat", {}))
                else:
                    writer.write(frame(kind, payload))
                await writer.drain()
            if not finished:
                writer.write(frame("timeout", {
                    "message": "the reply is still being written; read it later with: "
                               f"loopercli chat --conversation {conversation_id} --read"}))
                await writer.drain()
        except (ConnectionError, BrokenPipeError):
            # The reply is still saved to the thread by the adapter.
            self._web_adapter.close_sse_stream(correlation_id)
        return None

    async def _v1_chat_messages(self, body: bytes, principal: api_v1.Principal,
                                operation: api_v1.Operation) -> tuple[str, dict[str, Any]]:
        """``POST /api/v1/chat/messages``: a page of one of the client's conversations after a cursor."""
        from ..db import chat as db_chat

        arguments = self._v1_chat_arguments(body, principal, operation)
        if isinstance(arguments, tuple):
            return arguments
        conversation_id, after = arguments["conversation_id"], arguments.get("after")
        if await db_chat.thread_client(conversation_id) != principal.client_id:
            return api_v1.error(ErrorCode.NOT_FOUND, f"no conversation {conversation_id} of this client")
        try:
            page, has_more = await db_chat.messages_page(
                conversation_id, after=after, limit=arguments.get("limit") or 100)
        except db_chat.UnknownCursor:
            return api_v1.error(ErrorCode.INVALID, f"unknown cursor {after} in conversation {conversation_id}; "
                                                   "read from the start without --after")
        messages = [{"message_id": m["message_id"], "role": m["role"], "content": m["content"],
                     "created_at": m["created_at"]} for m in page]
        return api_v1.OK, {"status": "ok", "result": _serialize({
            "conversation_id": conversation_id,
            "manager_id": await db_chat.thread_owner(conversation_id) or "manager",
            "messages": messages,
            "next_cursor": messages[-1]["message_id"] if messages else after,
            "has_more": has_more})}

    async def _v1_chat_conversations(self, body: bytes, principal: api_v1.Principal,
                                     operation: api_v1.Operation) -> tuple[str, dict[str, Any]]:
        """``POST /api/v1/chat/conversations``: the client's own conversations."""
        from ..db import chat as db_chat

        arguments = self._v1_chat_arguments(body, principal, operation)
        if isinstance(arguments, tuple):
            return arguments
        threads = await db_chat.client_threads(principal.client_id)
        return api_v1.OK, {"status": "ok", "result": _serialize({"conversations": [
            {"conversation_id": t["session_id"], "manager_id": t["manager_id"], "created_at": t["created_at"],
             "last_message_at": t["last_message_at"], "last_content": t["last_content"]} for t in threads]})}

    @staticmethod
    async def _read_headers(reader: asyncio.StreamReader) -> dict[str, str]:
        headers: dict[str, str] = {}
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=10.0)
            decoded = line.decode("utf-8", errors="replace").strip()
            if not decoded:
                break
            if ":" in decoded:
                key, _, value = decoded.partition(":")
                headers[key.strip().lower()] = value.strip()
        return headers

    # --- API routing ---

    async def _serve_evidence(self, method: str, task_id: str, run_id: str, index: str,
                              writer: asyncio.StreamWriter, headers: Mapping[str, str]) -> None:
        """Bytes of one stored artifact. The path is rebuilt from the run row, never from the URL.

        The operator gate accepts an operator bearer. Bytes need a browser session,
        so a token and an API client never receive them.
        """
        from . import acceptance_artifacts
        from ..db import step_check_runs

        if method != "GET":
            writer.write(_json_response(HTTP_405, {"error": "method not allowed"}))
            await writer.drain()
            return
        if not await self._has_session(headers):
            writer.write(_json_response(HTTP_403, {"error": "operator session required"}))
            await writer.drain()
            return
        try:
            run_key, artifact_index = int(run_id), int(index)
        except ValueError:
            run_key, artifact_index = 0, -1
        if self._runtime_root is None or not 1 <= run_key <= _INT64_MAX or artifact_index < 0:
            writer.write(_json_response(HTTP_404, {"error": "not found"}))
            await writer.drain()
            return
        row = await step_check_runs.get_run(run_key, task_id)
        artifacts = row.get("artifacts") if row else None
        artifact = artifacts[artifact_index] if isinstance(artifacts, list) and artifact_index < len(artifacts) else None
        name = artifact.get("name") if isinstance(artifact, dict) else None
        mime = acceptance_artifacts.mime_for_name(name) if isinstance(name, str) else None
        if not isinstance(name, str) or mime is None or row is None:
            writer.write(_json_response(HTTP_404, {"error": "not found"}))
            await writer.drain()
            return
        try:
            data = acceptance_artifacts.read_artifact(
                self._runtime_root, task_id=row["task_id"], step_id=row["step_id"], attempt=row["attempt"],
                check_id=row["check_id"], run=row["run"], name=name)
        except acceptance_artifacts.ArtifactMissing:
            writer.write(_json_response(HTTP_404, {"error": "file missing"}))
            await writer.drain()
            return
        except (acceptance_artifacts.ArtifactRefused, acceptance_artifacts.ArtifactInvalid, OSError):
            writer.write(_json_response(HTTP_404, {"error": "not found"}))
            await writer.drain()
            return
        disposition = acceptance_artifacts.content_disposition(mime, name)
        head = (
            f"HTTP/1.1 {HTTP_200}\r\n"
            f"Content-Type: {mime}\r\n"
            f"Content-Length: {len(data)}\r\n"
            f"X-Content-Type-Options: nosniff\r\n"
            f"Content-Security-Policy: sandbox\r\n"
            f"Content-Disposition: {disposition}\r\n"
            f"Cache-Control: no-store\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        )
        writer.write(head.encode("utf-8") + data)
        await writer.drain()

    async def _route_api(
        self,
        method: str,
        path: str,
        query: dict[str, str],
        body: bytes,
        writer: asyncio.StreamWriter,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        match = _RE_EVIDENCE.fullmatch(path)
        if match:
            await self._serve_evidence(method, *match.groups(), writer, headers or {})
            return
        writer.write(_json_response(HTTP_404, {"error": "not found"}))
        await writer.drain()

    # --- Mobile API (/api/mobile/*) & device stream tracking ---

    def _register_device_stream(
        self, device_id: str, task: asyncio.Task[Any], writer: asyncio.StreamWriter
    ) -> None:
        self._device_streams.setdefault(device_id, set()).add((task, writer))

    def _unregister_device_stream(
        self, device_id: str, task: asyncio.Task[Any], writer: asyncio.StreamWriter
    ) -> None:
        entries = self._device_streams.get(device_id)
        if entries:
            entries.discard((task, writer))
            if not entries:
                del self._device_streams[device_id]

    def close_device_streams(self, device_id: str) -> int:
        """Immediately cancel and close every live SSE connection owned by ``device_id``."""
        closed = self._broadcaster.close_device(device_id)
        entries = self._device_streams.pop(device_id, None)
        if not entries:
            return closed
        count = 0
        for task, writer in list(entries):
            count += 1
            transport = getattr(writer, "transport", None)
            if transport is not None and not transport.is_closing():
                transport.abort()
            if not task.done():
                task.cancel()
        return max(closed, count)

    def _mobile_server_name(self) -> str:
        return self._public_host or socket.gethostname() or "looper"

    _PRIVATE_LAN_HTTP_DISABLED_MESSAGE = (
        "Plaintext private LAN HTTP is disabled on this server. "
        "Enable 'Allow Private LAN HTTP' in Settings -> Mobile Devices, or start Looper with --tls-self-signed."
    )

    def _mobile_transport_rejection(
        self,
        headers: Mapping[str, str],
        *,
        peer_host: str | None,
        is_tls: bool,
        path: str,
    ) -> str | None:
        allow_lan = self._remote_access.allow_private_lan_http if self._remote_access is not None else False
        reason = mobile_auth.mobile_transport_rejection_reason(
            headers,
            peer_host=peer_host,
            is_tls=is_tls,
            allow_private_lan_http=allow_lan,
        )
        if reason is not None:
            mobile_auth.log_auth_rejected(reason=reason, path=path, peer_host=peer_host)
        return reason

    def _check_mobile_transport(
        self,
        headers: Mapping[str, str],
        *,
        peer_host: str | None,
        is_tls: bool,
        path: str,
    ) -> bool:
        return self._mobile_transport_rejection(headers, peer_host=peer_host, is_tls=is_tls, path=path) is None

    def _mobile_transport_error_payload(self, reason: str) -> dict[str, Any]:
        if reason == "private_lan_http_disabled":
            return {
                "error": "private_lan_http_disabled",
                "code": "private_lan_http_disabled",
                "message": self._PRIVATE_LAN_HTTP_DISABLED_MESSAGE,
            }
        return {"error": "https_required"}

    def _mobile_v1_transport_error(self, reason: str) -> tuple[str, dict[str, Any]]:
        if reason == "private_lan_http_disabled":
            return api_v1.error(
                ErrorCode.FORBIDDEN,
                self._PRIVATE_LAN_HTTP_DISABLED_MESSAGE,
                details={"reason": "private_lan_http_disabled"},
            )
        return api_v1.error(
            ErrorCode.FORBIDDEN,
            "https_required: remote mobile device tokens require HTTPS",
            details={"reason": "https_required"},
        )

    async def _authenticate_mobile_request(
        self,
        path: str,
        headers: Mapping[str, str],
        *,
        peer_host: str | None,
        local: bool,
        is_tls: bool = False,
        allow_operator: bool = False,
    ) -> tuple[dict[str, Any] | None, bool, tuple[str, dict[str, Any]] | None]:
        """Authenticate a ``/api/mobile/*`` request.

        Returns ``(device_or_none, is_operator, error_tuple_or_none)``.
        """
        if mobile_auth.is_device_bearer(headers):
            transport_reason = self._mobile_transport_rejection(
                headers, peer_host=peer_host, is_tls=is_tls, path=path
            )
            if transport_reason is not None:
                return None, False, (HTTP_403, self._mobile_transport_error_payload(transport_reason))
            token = mobile_auth.device_token(headers) or ""
            device, reason = await db_mobile_devices.lookup_device_token(
                token, ip_hint=mobile_auth.client_ip_hint(headers, peer_host=peer_host)
            )
            if device is None:
                mobile_auth.log_auth_rejected(reason=reason or "invalid", path=path, peer_host=peer_host)
                return None, False, (HTTP_401, {"error": "unauthorized"})
            return device, False, None

        if allow_operator and await self._is_operator(headers, local=local):
            return None, True, None

        mobile_auth.log_auth_rejected(reason="invalid", path=path, peer_host=peer_host)
        return None, False, (HTTP_401, {"error": "unauthorized"})

    async def _handle_webhook_api(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
        writer: asyncio.StreamWriter,
    ) -> None:
        if method != "POST":
            writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
            await writer.drain()
            return
        match = _RE_WEBHOOK.fullmatch(path)
        if match is None:
            writer.write(_json_response(HTTP_404, {"error": "webhook_not_found"}, headers=V1_HEADERS))
            await writer.drain()
            return
        webhook_id = urllib.parse.unquote(match.group(1))
        status_code, payload = await webhooks.process_inbound_webhook(self, webhook_id, body, headers)
        status_line = {
            200: HTTP_200,
            202: HTTP_202,
            400: HTTP_400,
            401: HTTP_401,
            403: HTTP_403,
            404: HTTP_404,
            413: HTTP_413,
            502: HTTP_502,
        }.get(status_code, HTTP_500)
        writer.write(_json_response(status_line, _serialize(payload), headers=V1_HEADERS))
        await writer.drain()

    async def _handle_mobile_api(
        self,
        method: str,
        path: str,
        query: dict[str, str],
        headers: Mapping[str, str],
        body: bytes,
        peer_host: str | None,
        local: bool,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        is_tls: bool = False,
    ) -> None:
        if path == "/ios/udid" or path.startswith("/ios/udid/"):
            await self._handle_ios_udid(
                method, path, query, headers, body, peer_host, writer, is_tls=is_tls
            )
            return

        if path == "/api/mobile/pair/exchange":
            if method != "POST":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            await self._mobile_pair_exchange(headers, body, peer_host, writer, is_tls=is_tls)
            return

        if path == "/api/mobile/ping":
            if method != "GET":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            _device, _is_op, err = await self._authenticate_mobile_request(
                path, headers, peer_host=peer_host, local=local, is_tls=is_tls, allow_operator=True
            )
            if err is not None:
                status, payload = err
                resp_headers = ({**V1_HEADERS, "WWW-Authenticate": 'Bearer realm="looper"'}
                                if status == HTTP_401 else V1_HEADERS)
                writer.write(_json_response(status, payload, headers=resp_headers))
                await writer.drain()
                return
            import looper
            writer.write(_json_response(
                HTTP_200,
                {"ok": True, "version": looper.__version__, "server_name": self._mobile_server_name()},
                headers=V1_HEADERS,
            ))
            await writer.drain()
            return

        if path == "/api/mobile/bootstrap":
            if method != "GET":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            device, _is_op, err = await self._authenticate_mobile_request(
                path, headers, peer_host=peer_host, local=local, is_tls=is_tls, allow_operator=True
            )
            if err is not None:
                status, payload = err
                resp_headers = ({**V1_HEADERS, "WWW-Authenticate": 'Bearer realm="looper"'}
                                if status == HTTP_401 else V1_HEADERS)
                writer.write(_json_response(status, payload, headers=resp_headers))
                await writer.drain()
                return
            snapshot = await self._mobile_bootstrap(device)
            writer.write(_json_response(HTTP_200, _serialize(snapshot), headers=V1_HEADERS))
            await writer.drain()
            return

        if path == "/api/mobile/push_token":
            if method != "POST":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            device, _, err = await self._authenticate_mobile_request(
                path, headers, peer_host=peer_host, local=local, is_tls=is_tls, allow_operator=False
            )
            if err is not None or device is None:
                status, payload = err or (HTTP_401, {"error": "unauthorized"})
                resp_headers = ({**V1_HEADERS, "WWW-Authenticate": 'Bearer realm="looper"'}
                                if status == HTTP_401 else V1_HEADERS)
                writer.write(_json_response(status, payload, headers=resp_headers))
                await writer.drain()
                return
            await self._mobile_push_token(device, body, writer)
            return

        if path == "/api/mobile/disconnect":
            if method != "POST":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            device, _, err = await self._authenticate_mobile_request(
                path, headers, peer_host=peer_host, local=local, is_tls=is_tls, allow_operator=False
            )
            if err is not None or device is None:
                status, payload = err or (HTTP_401, {"error": "unauthorized"})
                resp_headers = ({**V1_HEADERS, "WWW-Authenticate": 'Bearer realm="looper"'}
                                if status == HTTP_401 else V1_HEADERS)
                writer.write(_json_response(status, payload, headers=resp_headers))
                await writer.drain()
                return
            dev_id = device["device_id"]
            await db_mobile_devices.revoke_device(dev_id)
            closed = self.close_device_streams(dev_id)
            writer.write(_json_response(
                HTTP_200, {"disconnected": True, "device_id": dev_id, "closed_streams": closed}, headers=V1_HEADERS
            ))
            await writer.drain()
            return

        if path == "/api/mobile/events":
            if method != "GET":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            device, _is_op, err = await self._authenticate_mobile_request(
                path, headers, peer_host=peer_host, local=local, is_tls=is_tls, allow_operator=True
            )
            if err is not None:
                status, payload = err
                resp_headers = ({**V1_HEADERS, "WWW-Authenticate": 'Bearer realm="looper"'}
                                if status == HTTP_401 else V1_HEADERS)
                writer.write(_json_response(status, payload, headers=resp_headers))
                await writer.drain()
                return
            dev_id = device["device_id"] if device is not None else None
            stream_task = asyncio.create_task(self._mobile_events_stream(query, headers, dev_id, writer))
            if dev_id:
                self._register_device_stream(dev_id, stream_task, writer)
            disconnected = asyncio.create_task(reader.read())
            try:
                await asyncio.wait((stream_task, disconnected), return_when=asyncio.FIRST_COMPLETED)
            finally:
                if dev_id:
                    self._unregister_device_stream(dev_id, stream_task, writer)
                for t in (stream_task, disconnected):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(stream_task, disconnected, return_exceptions=True)
            return

        writer.write(_json_response(HTTP_404, {"error": "not found"}, headers=V1_HEADERS))
        await writer.drain()

    def _ios_udid_base_url(self, headers: Mapping[str, str], *, is_tls: bool) -> tuple[str, bool]:
        forwarded_proto = headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        scheme = "https" if (is_tls or forwarded_proto == "https") else "http"
        host = headers.get("host", "").strip()
        if not host:
            bind = self._host.strip()
            display_host = "127.0.0.1" if bind in ("", "0.0.0.0", "::", "[::]") else bind
            host = f"{display_host}:{self._port}"
        return f"{scheme}://{host}", scheme == "https"

    @staticmethod
    def _raw_response(
        status: str,
        content_type: str,
        payload: bytes,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> bytes:
        head = (
            f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(payload)}\r\n"
            + _header_block(headers)
            + "\r\n"
        )
        return head.encode("utf-8") + payload

    async def _handle_ios_udid(
        self,
        method: str,
        path: str,
        query: dict[str, str],
        headers: Mapping[str, str],
        body: bytes,
        peer_host: str | None,
        writer: asyncio.StreamWriter,
        *,
        is_tls: bool = False,
    ) -> None:
        registry = getattr(self, "_ios_udid", None)
        if registry is None:
            registry = ios_udid.IosUdidRegistry()
            self._ios_udid = registry
        base_url, effective_https = self._ios_udid_base_url(headers, is_tls=is_tls)
        tls_cfg = getattr(self, "_tls_config", None)
        has_tls_cert = bool(tls_cfg is not None and tls_cfg.cert_path is not None)

        if path == "/ios/udid":
            if method != "GET":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            watch_id = query.get("watch", "")
            result_token = query.get("result", "")
            result_record = registry.get_result(result_token) if result_token else None
            err_msg = (
                "查询结果已过期或无效，请重新点击下方按钮获取。"
                if (result_token and result_record is None)
                else ""
            )
            page_bytes = ios_udid.render_help_html(
                result=result_record,
                watch_id=watch_id,
                watch_active=registry.has_active_watch(watch_id),
                has_tls_cert=has_tls_cert,
                is_https=effective_https,
                error_message=err_msg,
            )
            writer.write(self._raw_response(
                HTTP_200, "text/html; charset=utf-8", page_bytes, headers=ios_udid.UDID_PAGE_HEADERS
            ))
            await writer.drain()
            return

        if path == "/ios/udid/app.js":
            if method != "GET":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            js_bytes = ios_udid.render_help_js()
            writer.write(self._raw_response(
                HTTP_200,
                "application/javascript; charset=utf-8",
                js_bytes,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            ))
            await writer.drain()
            return

        if path == "/ios/udid/profile.mobileconfig":
            if method != "GET":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            source = mobile_auth.client_ip_hint(headers, peer_host=peer_host)
            allowed, retry_after = self._pairing_limiter.check_and_record(source)
            if not allowed:
                writer.write(_json_response(
                    HTTP_429,
                    {"error": "rate_limited"},
                    headers={**V1_HEADERS, "Retry-After": str(retry_after)},
                ))
                await writer.drain()
                return
            watch_id = query.get("watch", "")
            try:
                _nonce, profile_bytes = registry.create_enrollment_profile(base_url, watch_id=watch_id)
            except ios_udid.IosUdidError as exc:
                writer.write(_json_response(HTTP_400, {"error": str(exc)}, headers=V1_HEADERS))
                await writer.drain()
                return
            writer.write(self._raw_response(
                HTTP_200,
                "application/x-apple-aspen-config; charset=utf-8",
                profile_bytes,
                headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": 'attachment; filename="looper-udid.mobileconfig"',
                    "X-Content-Type-Options": "nosniff",
                },
            ))
            await writer.drain()
            return

        if path == "/ios/udid/enroll":
            if method != "POST":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            source = mobile_auth.client_ip_hint(headers, peer_host=peer_host)
            allowed, retry_after = self._pairing_limiter.check_and_record(source)
            if not allowed:
                writer.write(_json_response(
                    HTTP_429,
                    {"error": "rate_limited"},
                    headers={**V1_HEADERS, "Retry-After": str(retry_after)},
                ))
                await writer.drain()
                return
            nonce = query.get("nonce", "")
            try:
                result_token, linked_watch = registry.complete_enrollment(nonce, body)
            except ios_udid.IosUdidError as exc:
                writer.write(_json_response(HTTP_400, {"error": str(exc)}, headers=V1_HEADERS))
                await writer.drain()
                return
            params = {"result": result_token}
            if linked_watch:
                params["watch"] = linked_watch
            # Apple iOS OTA Profile Service requires HTTP 301 Moved Permanently to hand back to Safari.
            location = f"{base_url}/ios/udid?{urllib.parse.urlencode(params)}"
            writer.write(self._raw_response(
                "301 Moved Permanently",
                "text/plain; charset=utf-8",
                b"",
                headers={"Location": location, "Cache-Control": "no-store"},
            ))
            await writer.drain()
            return

        if path == "/ios/udid/report":
            if method != "POST":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            source = mobile_auth.client_ip_hint(headers, peer_host=peer_host)
            allowed, retry_after = self._pairing_limiter.check_and_record(source)
            if not allowed:
                writer.write(_json_response(
                    HTTP_429,
                    {"error": "rate_limited"},
                    headers={**V1_HEADERS, "Retry-After": str(retry_after)},
                ))
                await writer.drain()
                return
            data = self._v1_body(body)
            if data is None:
                writer.write(_json_response(HTTP_400, {"error": "invalid_request"}, headers=V1_HEADERS))
                await writer.drain()
                return
            try:
                record = registry.report_manual_udid(
                    str(data.get("watch_id") or ""),
                    str(data.get("udid") or ""),
                    device_name=str(data.get("device_name") or ""),
                )
            except ios_udid.IosUdidError as exc:
                writer.write(_json_response(HTTP_400, {"error": str(exc)}, headers=V1_HEADERS))
                await writer.drain()
                return
            writer.write(_json_response(HTTP_200, {"ok": True, "captured": record}, headers=V1_HEADERS))
            await writer.drain()
            return

        if path == "/ios/udid/tls-cert.cer":
            if method != "GET":
                writer.write(_json_response(HTTP_405, {"error": "method not allowed"}, headers=V1_HEADERS))
                await writer.drain()
                return
            cert_path = tls_cfg.cert_path if tls_cfg is not None else None
            if cert_path is None:
                writer.write(_json_response(HTTP_404, {"error": "tls certificate not configured"}, headers=V1_HEADERS))
                await writer.drain()
                return
            try:
                cert_bytes = await asyncio.to_thread(cert_path.read_bytes)
            except OSError:
                writer.write(_json_response(HTTP_404, {"error": "tls certificate unavailable"}, headers=V1_HEADERS))
                await writer.drain()
                return
            writer.write(self._raw_response(
                HTTP_200,
                "application/x-x509-ca-cert",
                cert_bytes,
                headers={
                    "Cache-Control": "no-store",
                    "Content-Disposition": 'attachment; filename="looper-tls-cert.cer"',
                    "X-Content-Type-Options": "nosniff",
                },
            ))
            await writer.drain()
            return

        writer.write(_json_response(HTTP_404, {"error": "not found"}, headers=V1_HEADERS))
        await writer.drain()

    async def _mobile_pair_exchange(
        self,
        headers: Mapping[str, str],
        body: bytes,
        peer_host: str | None,
        writer: asyncio.StreamWriter,
        *,
        is_tls: bool = False,
    ) -> None:
        transport_reason = self._mobile_transport_rejection(
            headers, peer_host=peer_host, is_tls=is_tls, path="/api/mobile/pair/exchange"
        )
        if transport_reason is not None:
            writer.write(_json_response(
                HTTP_403,
                self._mobile_transport_error_payload(transport_reason),
                headers=V1_HEADERS,
            ))
            await writer.drain()
            return

        source = mobile_auth.client_ip_hint(headers, peer_host=peer_host)
        allowed, retry_after = self._pairing_limiter.check_and_record(source)
        if not allowed:
            mobile_auth.log_pair_exchange(outcome="rate_limited", peer_host=peer_host)
            writer.write(_json_response(
                HTTP_429,
                {"error": "rate_limited"},
                headers={**V1_HEADERS, "Retry-After": str(retry_after)},
            ))
            await writer.drain()
            return

        data = self._v1_body(body)
        if data is None:
            writer.write(_json_response(HTTP_400, {"error": "invalid_request"}, headers=V1_HEADERS))
            await writer.drain()
            return

        code = data.get("code")
        name = data.get("name")
        platform = data.get("platform", "ios")
        if not isinstance(code, str) or not code.strip() or not isinstance(name, str) or not name.strip():
            writer.write(_json_response(HTTP_400, {"error": "invalid_request"}, headers=V1_HEADERS))
            await writer.drain()
            return

        try:
            exchanged = await db_mobile_devices.exchange_pairing_code(
                code,
                name=name,
                platform=platform,
                os_version=data.get("os_version") or "",
                app_version=data.get("app_version") or "",
                push_provider=data.get("push_provider") or "none",
                push_token=data.get("push_token"),
                ip_hint=source,
            )
        except db_mobile_devices.MobileDeviceError:
            mobile_auth.log_pair_exchange(outcome="invalid_input", platform=str(platform), peer_host=peer_host)
            writer.write(_json_response(HTTP_400, {"error": "invalid_request"}, headers=V1_HEADERS))
            await writer.drain()
            return

        if exchanged is None:
            mobile_auth.log_pair_exchange(outcome="rejected", platform=str(platform), peer_host=peer_host)
            writer.write(_json_response(HTTP_401, {"error": "invalid_pairing_code"}, headers=V1_HEADERS))
            await writer.drain()
            return

        device, plaintext_token = exchanged
        mobile_auth.log_pair_exchange(
            outcome="ok", platform=device["platform"], device_id=device["device_id"], peer_host=peer_host
        )
        import looper
        writer.write(_json_response(
            HTTP_200,
            {
                "device_id": device["device_id"],
                "device_token": plaintext_token,
                "scope": device["scope"],
                "server_version": looper.__version__,
                "server_name": self._mobile_server_name(),
            },
            headers=V1_HEADERS,
        ))
        await writer.drain()

    async def _mobile_push_token(
        self,
        device: Mapping[str, Any],
        body: bytes,
        writer: asyncio.StreamWriter,
    ) -> None:
        data = self._v1_body(body)
        if data is None or "push_provider" not in data:
            writer.write(_json_response(HTTP_400, {"error": "push_provider is required"}, headers=V1_HEADERS))
            await writer.drain()
            return
        try:
            updated = await db_mobile_devices.update_push_token(
                device["device_id"],
                push_provider=data["push_provider"],
                push_token=data.get("push_token"),
                live_activity_tokens=data.get("live_activity_tokens"),
            )
        except db_mobile_devices.MobileDeviceError as exc:
            writer.write(_json_response(HTTP_400, {"error": str(exc)}, headers=V1_HEADERS))
            await writer.drain()
            return
        if updated is None:
            writer.write(_json_response(HTTP_401, {"error": "unauthorized"}, headers=V1_HEADERS))
            await writer.drain()
            return
        writer.write(_json_response(
            HTTP_200,
            {
                "device_id": updated["device_id"],
                "push_provider": updated["push_provider"],
                "has_push_token": updated["has_push_token"],
                "live_activity_count": updated["live_activity_count"],
            },
            headers=V1_HEADERS,
        ))
        await writer.drain()

    async def _mobile_bootstrap(self, device: Mapping[str, Any] | None) -> dict[str, Any]:
        import looper
        from ..db import client_requests as db_client_requests
        from ..db import managers as db_managers
        from ..db import tasks as db_tasks
        from ..db import user_gates as db_user_gates
        from . import client_requests as client_request_views

        # Capture the event stream cursor BEFORE reading any snapshot tables so
        # concurrent mutations during bootstrap are never skipped on SSE resume.
        snapshot_event_seq = self._broadcaster.current_event_id

        active_statuses = tuple(dict.fromkeys((*db_tasks.ACTIVE_STATUSES, "awaiting_budget", "waiting_user")))
        active_tasks: list[dict[str, Any]] = []
        active_tasks_truncated = False
        try:
            rows = await db_tasks.list_tasks(statuses=active_statuses, limit=51)
            filtered_rows = [row for row in rows if (row.get("status") or "") in active_statuses]
            active_tasks_truncated = len(filtered_rows) > 50
            for row in filtered_rows[:50]:
                status_val = row.get("status") or ""
                proc_rec = row.get("process_record")
                proc_map = proc_rec if isinstance(proc_rec, Mapping) else {}
                has_pr = bool(
                    row.get("has_pr")
                    or row.get("pr_url")
                    or row.get("pr_number")
                    or proc_map.get("has_pr")
                    or proc_map.get("pr_url")
                    or proc_map.get("pr_number")
                )
                raw_changed = row.get("changed_files_count")
                if isinstance(raw_changed, int) and not isinstance(raw_changed, bool):
                    changed_files_count: int | None = raw_changed
                elif isinstance(row.get("changed_files"), (list, tuple)):
                    changed_files_count = len(row["changed_files"])
                elif isinstance(proc_map.get("changed_files_count"), int) and not isinstance(
                    proc_map.get("changed_files_count"), bool
                ):
                    changed_files_count = proc_map["changed_files_count"]
                elif isinstance(proc_map.get("changed_files"), (list, tuple)):
                    changed_files_count = len(proc_map["changed_files"])
                else:
                    changed_files_count = None
                active_tasks.append({
                    "task_id": row["id"],
                    "name": db_tasks.task_name(
                        title=row.get("title"),
                        goal_id=row.get("goal_id"),
                        requirement=row.get("requirement"),
                        task_id=row["id"],
                    ),
                    "status": status_val,
                    "group": db_tasks.task_group(status_val).value,
                    "phase": row.get("phase"),
                    "project_id": row.get("project_id"),
                    "project_name": row.get("project_name"),
                    "has_cost_hold": status_val == "awaiting_budget",
                    "has_pr": has_pr,
                    "changed_files_count": changed_files_count,
                    "created_at": row.get("created_at"),
                })
        except Exception:
            logger.debug("mobile bootstrap active_tasks unavailable", exc_info=True)

        pending_gates: list[dict[str, Any]] = []
        try:
            gate_rows = await db_user_gates.list_gates(state="open", limit=50)
            for row in gate_rows:
                if row.get("waiting_for_planner"):
                    continue
                task_id = str(row.get("task_id") or "")
                pending_gates.append({
                    "task_id": row.get("task_id"),
                    "task_name": db_tasks.task_name(
                        title=row.get("title"),
                        goal_id=row.get("goal_id"),
                        requirement=row.get("requirement"),
                        task_id=task_id,
                    ),
                    "step": row.get("step_key"),
                    "step_id": row.get("step_id"),
                    "step_key": row.get("step_key"),
                    "gate_id": row.get("gate_id"),
                    "topic": row.get("topic") or "",
                    "findings": row.get("findings") or "",
                    "agenda": list(row.get("agenda") or []),
                    "state": row.get("state") or "open",
                    "waiting_on": "user",
                    "opened_at": row.get("opened_at"),
                })
        except Exception:
            logger.debug("mobile bootstrap pending_gates unavailable", exc_info=True)

        pending_client_requests: list[dict[str, Any]] = []
        try:
            req_rows, _total = await db_client_requests.pending_summary(limit=50)
            for row in req_rows:
                pending_client_requests.append({
                    "request_id": row.get("id"),
                    "client_id": row.get("client_id") or "",
                    "client_name": row.get("client_name") or "",
                    "operation_id": row.get("operation_id") or "",
                    "state": row.get("state") or "pending",
                    "created_at": row.get("created_at"),
                    "expires_at": row.get("expires_at"),
                    "shown": client_request_views.render(row),
                })
        except Exception:
            logger.debug("mobile bootstrap pending_client_requests unavailable", exc_info=True)

        unread_attention: dict[str, Any] = {"enabled": True, "total": 0, "counts": {}}
        try:
            is_enabled = await attention.enabled()
            if is_enabled:
                summary = await attention.collect(managers=self._managers)
                counts = {
                    s["kind"]: int(s.get("count", 0))
                    for s in (summary.get("sections") or [])
                    if s.get("state") == "ok" and int(s.get("count", 0)) > 0
                }
                unread_attention = {
                    "enabled": True,
                    "total": int(summary.get("total", 0)),
                    "counts": counts,
                }
            else:
                unread_attention = {"enabled": False, "total": 0, "counts": {}}
        except Exception:
            logger.debug("mobile bootstrap attention unavailable", exc_info=True)

        pending_desktop_approvals_count = 0
        try:
            from .ops import optional_capabilities
            desktop_pending = await optional_capabilities.list_pending_desktop()
            if isinstance(desktop_pending, Mapping):
                grants = desktop_pending.get("grants") or []
                confirmations = desktop_pending.get("confirmations") or []
                pending_desktop_approvals_count = len(grants) + len(confirmations)
        except Exception:
            logger.debug("mobile bootstrap pending_desktop_approvals_count unavailable", exc_info=True)

        managers_count = 1
        managers_summary: list[dict[str, str]] = []
        routing_mode = "explicit_only"
        try:
            mgr_rows = await db_managers.list_managers()
            enabled_mgrs = [m for m in mgr_rows if m.get("enabled", True)]
            managers_count = len(enabled_mgrs) or len(mgr_rows) or 1
            managers_summary = [
                {
                    "id": str(m.get("id") or ""),
                    "name": str(m.get("name") or m.get("id") or "Manager"),
                    "state": "enabled" if m.get("enabled", True) else "disabled",
                }
                for m in mgr_rows
                if m.get("id")
            ]
            default_mgr = next((m for m in mgr_rows if m.get("id") == "manager"), None)
            if default_mgr and default_mgr.get("routing_mode"):
                routing_mode = str(default_mgr["routing_mode"])
        except Exception:
            if self._managers is not None and hasattr(self._managers, "all"):
                try:
                    all_mgrs = list(self._managers.all())
                    managers_count = len(all_mgrs)
                    managers_summary = [
                        {
                            "id": str(getattr(m, "id", None) or getattr(m, "manager_id", "")),
                            "name": str(getattr(m, "name", None) or getattr(m, "id", "Manager")),
                            "state": "enabled" if getattr(m, "enabled", True) else "disabled",
                        }
                        for m in all_mgrs
                        if getattr(m, "id", None) or getattr(m, "manager_id", None)
                    ]
                except Exception:
                    pass

        return {
            "server_version": looper.__version__,
            "server_name": self._mobile_server_name(),
            "device_id": device["device_id"] if device is not None else None,
            "device_scope": device.get("scope") if device is not None else None,
            "event_seq": snapshot_event_seq,
            "active_tasks": active_tasks,
            "active_tasks_truncated": active_tasks_truncated,
            "pending_gates": pending_gates,
            "pending_client_requests": pending_client_requests,
            "pending_desktop_approvals_count": pending_desktop_approvals_count,
            "unread_attention": unread_attention,
            "managers_count": managers_count,
            "managers": managers_summary,
            "routing_mode": routing_mode,
        }

    async def _mobile_events_stream(
        self,
        query: Mapping[str, str],
        headers: Mapping[str, str],
        device_id: str | None,
        writer: asyncio.StreamWriter,
    ) -> None:
        task_filter = (query.get("task_id") or "").strip() or "*"
        last_event_id = (headers.get("last-event-id") or query.get("last_event_id") or "").strip()
        sub = self._broadcaster.subscribe_events(task_filter, device_id=device_id)
        try:
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n"
                b"X-Content-Type-Options: nosniff\r\nConnection: close\r\nX-Accel-Buffering: no\r\n\r\n"
            )
            await writer.drain()

            replayed_ids: set[str] = set()
            if last_event_id:
                missed, needs_resync = self._broadcaster.replay_since(
                    last_event_id, task_id=None if task_filter == "*" else task_filter
                )
                if needs_resync:
                    payload = json.dumps(
                        {"reason": "stale_or_restarted", "current_id": self._broadcaster.current_event_id},
                        ensure_ascii=False,
                    )
                    writer.write(f"event: resync_required\ndata: {payload}\n\n".encode("utf-8"))
                    await writer.drain()
                else:
                    for eid, tid, ev in missed:
                        replayed_ids.add(eid)
                        frame_data = json.dumps(_serialize({"task_id": tid, **ev}), ensure_ascii=False)
                        writer.write(f"id: {eid}\nevent: activity\ndata: {frame_data}\n\n".encode("utf-8"))
                        await writer.drain()

            while True:
                try:
                    async with asyncio.timeout(20.0):
                        item = await sub.get()
                except TimeoutError:
                    if self._broadcaster.consume_overflow(sub):
                        payload = json.dumps(
                            {"reason": "slow_consumer_overflow", "current_id": self._broadcaster.current_event_id},
                            ensure_ascii=False,
                        )
                        writer.write(f"event: resync_required\ndata: {payload}\n\n".encode("utf-8"))
                        await writer.drain()
                        return
                    writer.write(b": ping\n\n")
                    await writer.drain()
                    continue
                if self._broadcaster.consume_overflow(sub):
                    payload = json.dumps(
                        {"reason": "slow_consumer_overflow", "current_id": self._broadcaster.current_event_id},
                        ensure_ascii=False,
                    )
                    writer.write(f"event: resync_required\ndata: {payload}\n\n".encode("utf-8"))
                    await writer.drain()
                    return
                if item is None:
                    return
                eid, tid, ev = item
                if eid in replayed_ids:
                    replayed_ids.discard(eid)
                    continue
                frame_data = json.dumps(_serialize({"task_id": tid, **ev}), ensure_ascii=False)
                writer.write(f"id: {eid}\nevent: activity\ndata: {frame_data}\n\n".encode("utf-8"))
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self._broadcaster.unsubscribe_events(sub, task_id=task_filter, device_id=device_id)

    async def _v1_events_stream(
        self,
        query: Mapping[str, str],
        headers: Mapping[str, str],
        principal: api_v1.Principal,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Unified global SSE bus ``GET /api/v1/events/stream`` with optional topic filter and replay."""
        raw_topics = (query.get("topics") or "").strip()
        topic_filter: set[str] | None = (
            {item.strip() for item in raw_topics.split(",") if item.strip()} if raw_topics else None
        )
        last_event_id = (headers.get("last-event-id") or query.get("last_event_id") or "").strip()
        device_id = principal.device_id
        sub = self._broadcaster.subscribe_events("*", device_id=device_id)
        try:
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n"
                b"X-Content-Type-Options: nosniff\r\nX-Accel-Buffering: no\r\nConnection: close\r\n\r\n"
            )
            current_id = self._broadcaster.current_event_id
            connected_data = json.dumps(
                {
                    "server_epoch": self._broadcaster.server_epoch,
                    "seq": self._broadcaster.seq,
                    "current_event_id": current_id,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            # Do not attach an SSE ``id:`` line to the handshake frame so clients never
            # advance their resume cursor past undelivered replay frames.
            writer.write(f"retry: 2000\nevent: connected\ndata: {connected_data}\n\n".encode("utf-8"))
            await writer.drain()

            loop = asyncio.get_running_loop()
            last_write = loop.time()

            replayed_ids: set[str] = set()
            if last_event_id:
                from . import worktree_diff as _worktree_diff

                resume_on = await _worktree_diff.is_sse_resume_enabled()
                if not resume_on:
                    missed, needs_resync, resync_reason = [], True, "resume_disabled"
                else:
                    missed, needs_resync, resync_reason = self._broadcaster.replay_since_with_reason(last_event_id)
                if needs_resync:
                    resync_id = self._broadcaster.current_event_id
                    reason_str = resync_reason or "stale_cursor"
                    logger.info("sse.replay.resync_required reason=%s last_event_id=%s", reason_str, last_event_id)
                    resync_data = json.dumps(
                        {
                            "reason": reason_str,
                            "server_epoch": self._broadcaster.server_epoch,
                            "seq": self._broadcaster.seq,
                            "current_event_id": resync_id,
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    writer.write(f"event: resync_required\ndata: {resync_data}\n\n".encode("utf-8"))
                    await writer.drain()
                    last_write = loop.time()
                else:
                    logger.info("sse.replay.hit replayed=%d last_event_id=%s", len(missed), last_event_id)
                    for eid, tid, ev in missed:
                        replayed_ids.add(eid)
                        topic = str(ev.get("type") or "task.activity")
                        if topic_filter is not None and topic not in topic_filter:
                            continue
                        payload = {**({"task_id": tid} if tid and tid != "*" and "task_id" not in ev else {}), **ev}
                        frame_data = json.dumps(_serialize(payload), ensure_ascii=False, separators=(",", ":"))
                        writer.write(f"id: {eid}\nevent: {topic}\ndata: {frame_data}\n\n".encode("utf-8"))
                        await writer.drain()
                        last_write = loop.time()

            heartbeat = self._events_stream_heartbeat

            async def _emit_overflow_resync() -> None:
                resync_id = self._broadcaster.current_event_id
                resync_data = json.dumps(
                    {
                        "reason": "slow_consumer_overflow",
                        "server_epoch": self._broadcaster.server_epoch,
                        "seq": self._broadcaster.seq,
                        "current_event_id": resync_id,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                writer.write(f"event: resync_required\ndata: {resync_data}\n\n".encode("utf-8"))
                await writer.drain()

            while True:
                remaining = max(0.0, heartbeat - (loop.time() - last_write))
                try:
                    async with asyncio.timeout(remaining):
                        item = await sub.get()
                except TimeoutError:
                    if self._broadcaster.consume_overflow(sub):
                        await _emit_overflow_resync()
                        return
                    writer.write(b": ping\n\n")
                    await writer.drain()
                    last_write = loop.time()
                    continue
                if self._broadcaster.consume_overflow(sub):
                    await _emit_overflow_resync()
                    return
                if item is None:
                    return
                eid, tid, ev = item
                if eid in replayed_ids:
                    replayed_ids.discard(eid)
                    continue
                topic = str(ev.get("type") or "task.activity")
                if topic_filter is not None and topic not in topic_filter:
                    if (loop.time() - last_write) >= heartbeat:
                        writer.write(b": ping\n\n")
                        await writer.drain()
                        last_write = loop.time()
                    continue
                payload = {**({"task_id": tid} if tid and tid != "*" and "task_id" not in ev else {}), **ev}
                frame_data = json.dumps(_serialize(payload), ensure_ascii=False, separators=(",", ":"))
                writer.write(f"id: {eid}\nevent: {topic}\ndata: {frame_data}\n\n".encode("utf-8"))
                await writer.drain()
                last_write = loop.time()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            self._broadcaster.unsubscribe_events(sub, task_id="*", device_id=device_id)

    async def _write_mcp_response(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        headers: Mapping[str, str],
        body: bytes,
        *,
        list_tools: Callable[[], Any],
        call_tool: Callable[[str, dict[str, Any], str | None, str | None], Any],
    ) -> None:
        if method != "POST":
            writer.write(_json_response(HTTP_405, {"error": "method not allowed; use POST"}, headers={"Allow": "POST"}))
            return
        status, payload = await http_mcp.handle_mcp_request(
            body,
            headers,
            list_tools=list_tools,
            call_tool=call_tool,
        )
        if payload is None:
            writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii"))
        else:
            writer.write(_json_response(status, payload))

    # --- API handlers ---

    async def _handle_agent_api(
        self, method: str, path: str, headers: dict[str, str], body: bytes, writer: asyncio.StreamWriter,
    ) -> None:
        """The Manager's tools (``ops.service``): ``GET tools`` lists them, ``POST ops/<tool>`` calls one with the
        JSON body as its arguments and answers the protocol's object, 200 also for a refused call. Only the
        token of this server's Manager gets in, or a Planner's token, for that Planner's own tools
        (``ops.planner``)."""
        from .runtimes.dsh_sdk import steer as sdk_steer

        if (steering := sdk_steer.current()) is not None and steering.claims(headers.get("authorization")):
            # A DSH sdk session's steer token: pull this session's messages, nothing else (no route takes text).
            status, answer = steering.handle(method, path, headers.get("authorization"), body)
            writer.write(_json_response(
                {200: HTTP_200, 400: HTTP_400, 401: HTTP_401, 413: HTTP_413}.get(status, HTTP_404), answer))
            await writer.drain()
            return
        if self._planner_ops is not None and self._planner_ops.claims(headers.get("authorization")):
            await self._handle_planner_api(method, path, headers, body, writer)
            return
        if self._room_ops is not None and self._room_ops.claims(headers.get("authorization")):
            await self._handle_room_api(method, path, headers, body, writer)
            return
        if self._task_manager_ops is not None and self._task_manager_ops.claims(headers.get("authorization")):
            await self._handle_task_manager_api(method, path, headers, body, writer)
            return
        authorization = headers.get("authorization")
        ops = self._managers.ops_for(authorization) if self._managers is not None else self._manager_ops
        if ops is None or not ops.authorized(authorization):
            # With a fleet the token is nobody's (unknown, or a stopped Manager's): no Manager's turn is touched.
            if self._managers is None and self._manager_ops is not None:
                self._manager_ops.refuse(path)
            ops = None
            writer.write(_json_response(HTTP_401, {"error": "this endpoint is the Manager's: a valid token is "
                                                            "required"}))
        elif path == f"{AGENT_API}mcp":
            session_key = ops.session_for(authorization)
            await self._write_mcp_response(
                writer,
                method,
                headers,
                body,
                list_tools=lambda: ops.current_listing(session_key=session_key),
                call_tool=lambda name, args, binding, call_id: ops.call(
                    name,
                    args,
                    binding=binding or ops.published_binding(session_key),
                    call_id=call_id,
                    session_key=session_key,
                ),
            )
        elif path == f"{AGENT_API}tools" and method == "GET":
            try:
                writer.write(_json_response(HTTP_200, {"tools": await ops.current_listing(
                    session_key=ops.session_for(authorization))}))
            except OpError as exc:
                writer.write(_json_response(HTTP_503, {"error": str(exc)}))
        elif path == f"{AGENT_API}outbound/check" and method == "POST":
            # The outbound review's hook in the Manager's Claude Code (outbound_hook): its answer for one tool call.
            try:
                payload = json.loads(body.decode("utf-8")) if body.strip() else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                payload = None
            writer.write(_json_response(HTTP_200, await ops.check_outbound(payload, session_key=ops.session_for(authorization))))
        elif (m := _RE_AGENT_OP.match(path)) and method == "POST":
            try:
                arguments = json.loads(body.decode("utf-8")) if body.strip() else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                arguments = None
            writer.write(_json_response(HTTP_200, await ops.call(
                m.group(1), arguments, binding=headers.get("x-looper-turn"), call_id=headers.get("x-looper-call"),
                session_key=ops.session_for(authorization))))
        else:
            writer.write(_json_response(HTTP_404, {"error": f"no {method} {path}"}))
        await writer.drain()

    async def _handle_task_manager_api(
        self, method: str, path: str, headers: dict[str, str], body: bytes, writer: asyncio.StreamWriter,
    ) -> None:
        """Task-bound tools and outbound checks share the resident's credential."""
        ops, header = self._task_manager_ops, headers.get("authorization")
        assert ops is not None
        if not ops.authorized(header) or not await ops.task_exists(header):
            writer.write(_json_response(HTTP_401, {"error": "this task Manager's token no longer works"}))
        elif path == f"{AGENT_API}mcp":
            await self._write_mcp_response(
                writer,
                method,
                headers,
                body,
                list_tools=lambda: ops.listing(header),
                call_tool=lambda name, args, _binding, call_id: ops.call(header, name, args, call_id=call_id),
            )
        elif path == f"{AGENT_API}tools" and method == "GET":
            writer.write(_json_response(HTTP_200, {"tools": await ops.listing(header)}))
        elif method == "POST" and (path == f"{AGENT_API}outbound/check" or _RE_AGENT_OP.match(path)):
            try:
                payload = json.loads(body.decode("utf-8")) if body.strip() else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                payload = None
            answer = (await ops.check_outbound(header, payload) if path == f"{AGENT_API}outbound/check" else
                      await ops.call(header, _RE_AGENT_OP.match(path).group(1), payload,
                                     call_id=headers.get("x-looper-call")))
            writer.write(_json_response(HTTP_200, answer))
        else:
            writer.write(_json_response(HTTP_404, {"error": f"no {method} {path}"}))
        await writer.drain()

    async def _handle_room_api(
        self, method: str, path: str, headers: dict[str, str], body: bytes, writer: asyncio.StreamWriter,
    ) -> None:
        """A step's run's room tools, as ``_handle_agent_api`` serves the Manager's: only with a run's token that
        still works (its run runs), for its task and seat."""
        ops, header = self._room_ops, headers.get("authorization")
        assert ops is not None
        state = ops.grant_state(header)
        if state is None:
            writer.write(_json_response(HTTP_401, {"error": "this run's token no longer works: its run ended"}))
        elif state is GrantState.PENDING_ADOPTION:
            writer.write(_json_response(
                HTTP_503, {"error": "this run is being adopted after a restart; retry shortly"},
                headers={"Retry-After": "2"}))
        elif path == f"{AGENT_API}mcp":
            async def _room_list_tools() -> list[dict[str, Any]]:
                return ops.listing(header)

            await self._write_mcp_response(
                writer,
                method,
                headers,
                body,
                list_tools=_room_list_tools,
                call_tool=lambda name, args, _binding, call_id: ops.call(header, name, args, call_id=call_id),
            )
        elif path == f"{AGENT_API}outbound/check" and method == "POST":
            # The outbound review's hook in a step's run of a task outside content went into (RFC section 6.3).
            try:
                payload = json.loads(body.decode("utf-8")) if body.strip() else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                payload = None
            writer.write(_json_response(HTTP_200, await ops.check_outbound(header, payload)))
        elif path == f"{AGENT_API}tools" and method == "GET":
            answer = {"tools": ops.listing(header)}
            if (retry_safety := ops.retry_safety(header)) is not None:
                answer["retry_safety"] = retry_safety
            writer.write(_json_response(HTTP_200, answer))
        elif (m := _RE_AGENT_OP.match(path)) and method == "POST":
            try:
                arguments = json.loads(body.decode("utf-8")) if body.strip() else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                arguments = None
            writer.write(_json_response(HTTP_200, await ops.call(
                header, m.group(1), arguments, call_id=headers.get("x-looper-call"))))
        else:
            writer.write(_json_response(HTTP_404, {"error": f"no {method} {path}"}))
        await writer.drain()

    async def _handle_planner_api(
        self, method: str, path: str, headers: dict[str, str], body: bytes, writer: asyncio.StreamWriter,
    ) -> None:
        """A task's Planner's tools, as ``_handle_agent_api`` serves the Manager's: only with a Planner's token that
        still works (its Planner runs), for that task."""
        ops, header = self._planner_ops, headers.get("authorization")
        assert ops is not None
        if not await ops.works(header):
            writer.write(_json_response(HTTP_401, {"error": "this Planner's token no longer works: its task ended or "
                                                            "a new Planner took over"}))
        elif path == f"{AGENT_API}mcp":
            await self._write_mcp_response(
                writer,
                method,
                headers,
                body,
                list_tools=lambda: ops.listing(header),
                call_tool=lambda name, args, _binding, call_id: ops.call(header, name, args, call_id=call_id),
            )
        elif path == f"{AGENT_API}tools" and method == "GET":
            answer = {"tools": await ops.listing(header)}
            if (retry_safety := await ops.retry_safety(header)) is not None:
                answer["retry_safety"] = retry_safety
            writer.write(_json_response(HTTP_200, answer))
        elif (m := _RE_AGENT_OP.match(path)) and method == "POST":
            try:
                arguments = json.loads(body.decode("utf-8")) if body.strip() else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                arguments = None
            writer.write(_json_response(HTTP_200, await ops.call(
                header, m.group(1), arguments, call_id=headers.get("x-looper-call"))))
        else:
            writer.write(_json_response(HTTP_404, {"error": f"no {method} {path}"}))
        await writer.drain()

    async def _discard_workspace(self, task_id: str, workspace_id: int) -> dict[str, Any]:
        """The user drops a step worktree a task that is not running keeps: its directory and branch go. The task's
        row is locked meanwhile, so a restart waits until the worktree is gone and its Planner reads it so."""
        from ..db import activity as db_activity, connection as db_connection, step_workspaces as db_step_workspaces
        from ..db.tasks import ACTIVE_STATUSES
        from . import step_workspaces

        async with db_connection.transaction() as conn:
            status = await db_step_workspaces.lock_task(conn, task_id)
            row = await db_step_workspaces.get(workspace_id, pool=conn)
            if status is None or row is None or row["task_id"] != task_id:
                raise projects.RequestError(HTTP_404, "no such step worktree in this task")
            if status in ACTIVE_STATUSES or self._task_router.has_planner(task_id):
                raise projects.RequestError(HTTP_409, "stop the task before discarding its step worktrees")
            try:
                workspace = await step_workspaces.discard(step_workspaces.StepWorkspace.from_row(row))
            except step_workspaces.IllegalTransition as exc:
                raise projects.RequestError(HTTP_409, str(exc)) from None
            await db_step_workspaces.save(workspace.row(), pool=conn)
        await db_activity.insert_activity(
            task_id=task_id, kind="phase", category=db_activity.ActivityCategory.PROGRESS,
            summary=f"Discarded a step worktree from the task page: branch {workspace.branch} and its directory "
                    "removed"[:500])
        return {"workspace": workspace.view()}

    async def _checks_now(self) -> list[dict[str, str]]:
        """The startup self-check, with the runtimes' own logins read now: a run may have found one forked since."""
        # Keep shielded tasks alive across polls, including a poll whose client disconnects.
        if not hasattr(self, "_check_tasks"):
            self._check_tasks = {}
            self._check_results = {}
        proxy_task = None

        async def proxy_status():
            from .llmrec.control import controller

            control = controller()
            return await control.status(cached=True) if control is not None else None

        async def refresh(check_id):
            nonlocal proxy_task
            if check_id in ("llmrec", "gateway"):
                if proxy_task is None:
                    proxy_task = asyncio.create_task(proxy_status())
                return await self_check.LOGIN_CHECKS[check_id](
                    proxy_status=await asyncio.shield(proxy_task), cached=True)
            return await self_check.LOGIN_CHECKS[check_id]()

        def finished(check_id, task):
            self._check_tasks.pop(check_id, None)
            try:
                self._check_results[check_id] = task.result().to_dict()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("status check failed: %s", check_id)

        async def current(check):
            check_id = check.get("id")
            task = self._check_tasks.get(check_id)
            if task is None:
                task = self._check_tasks[check_id] = asyncio.create_task(refresh(check_id))
                task.add_done_callback(lambda done: finished(check_id, done))
            try:
                return (await asyncio.wait_for(asyncio.shield(task), timeout=1.0)).to_dict()
            except TimeoutError:
                logger.warning("status check still running after 1s: %s", check_id)
                previous = self._check_results.get(check_id, check)
                return {**previous, "detail": previous.get("detail", "") + " (still checking)"}
            except Exception:
                return self._check_results.get(check_id, check)

        async def claude_now():
            # The Claude CLI and login answers follow which profiles are in use: switching to (or away from) a
            # Claude Code profile after startup changes them.
            previous = [self._check_results.get(check["id"], check) for check in self._self_checks
                        if check.get("id") in self_check.CLAUDE_CHECK_IDS]
            if not previous or any(check.get("status") == self_check.PENDING for check in previous):
                return
            task = self._check_tasks.get("claude")
            if task is None:
                task = self._check_tasks["claude"] = asyncio.create_task(
                    self_check.refresh_claude(previous, self._claude_bin))
                task.add_done_callback(lambda done: claude_finished(done))
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
            except Exception:  # still running or failed: the previous answer stays
                pass

        def claude_finished(task):
            self._check_tasks.pop("claude", None)
            try:
                for check in task.result() or ():
                    self._check_results[check.id] = check.to_dict()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("status check failed: claude")

        _PROVIDER_LIMITS_TTL_SECONDS = 45.0

        def provider_limits_finished(task):
            self._check_tasks.pop("provider_limits", None)
            try:
                fresh = [check.to_dict() for check in (task.result() or ())]
            except asyncio.CancelledError:
                return
            except Exception:
                logger.debug("status check failed: provider_limits", exc_info=True)
                return
            self._provider_limits_cache = fresh
            self._provider_limits_cache_at = asyncio.get_running_loop().time()

        async def provider_limits_now() -> list[dict[str, str]] | None:
            limit_entries = [
                check for check in self._self_checks
                if str(check.get("id") or "") == "provider_limits"
                or str(check.get("id") or "").startswith("provider_limits:")
            ]
            if not limit_entries or any(
                check.get("status") == self_check.PENDING
                and check.get("detail") == "Startup check in progress"
                for check in limit_entries
            ):
                return None
            now_mono = asyncio.get_running_loop().time()
            cached = getattr(self, "_provider_limits_cache", None)
            cached_at = getattr(self, "_provider_limits_cache_at", None)
            if cached is not None and cached_at is not None and (now_mono - cached_at) < _PROVIDER_LIMITS_TTL_SECONDS:
                return list(cached)
            task = self._check_tasks.get("provider_limits")
            if task is None:
                task = self._check_tasks["provider_limits"] = asyncio.create_task(
                    self_check.provider_limit_checks())
                task.add_done_callback(provider_limits_finished)
            try:
                async with asyncio.timeout(1.0):
                    result = await asyncio.shield(task)
                fresh = [check.to_dict() for check in (result or ())]
                self._provider_limits_cache = fresh
                self._provider_limits_cache_at = asyncio.get_running_loop().time()
                return list(fresh)
            except Exception:  # still running or DB unavailable: keep last cached or startup snapshot
                return list(cached) if cached is not None else None

        await claude_now()
        live_provider_limits = await provider_limits_now()
        refreshable = [check for check in self._self_checks if check.get("id") in self_check.LOGIN_CHECKS
                       and not (check.get("status") == self_check.PENDING
                                and check.get("detail") == "Startup check in progress")]
        # A startup snapshot needs no work. Return it without yielding to blocking startup imports.
        now = dict(zip((check["id"] for check in refreshable),
                       await asyncio.gather(*(current(check) for check in refreshable)))) if refreshable else {}
        checks = [now.get(check.get("id"), check) if check.get("id") in now else
                  self._check_results.get(check.get("id"), check) if check.get("id") in self_check.CLAUDE_CHECK_IDS
                  else check for check in self._self_checks]
        if live_provider_limits is not None:
            def _is_provider_limit(item: dict[str, str]) -> bool:
                cid = str(item.get("id") or "")
                return cid == "provider_limits" or cid.startswith("provider_limits:")

            insert_at = next((idx for idx, item in enumerate(checks) if _is_provider_limit(item)), None)
            checks = [item for item in checks if not _is_provider_limit(item)]
            if insert_at is None:
                checks.extend(live_provider_limits)
            else:
                checks[insert_at:insert_at] = live_provider_limits
        dashboard_assets_check: self_check.Check | None = getattr(self, "_dashboard_assets_check", None)
        if dashboard_assets_check is not None:
            checks.append(dashboard_assets_check.to_dict())
        if (registry := getattr(self, "_channels", None)) is not None:
            checks.extend(await attention.settle_catchup_checks(registry.start_checks()))
        if (failed_sign_ins := self._login_limiter.recent_failures()) > operator_auth.ATTEMPT_ALERT_FAILURES:
            checks.append({"id": "sign_in_attempts", "status": "warn", "label": "P2: sign-in attempts",
                           "detail": f"{failed_sign_ins} failed sign-ins in the last "
                                     f"{operator_auth.ATTEMPT_ALERT_WINDOW_SECONDS // 60} minutes, from all sources "
                                     "together; each source is limited by itself and nobody is locked for the total",
                           "fix": "look for the sources in the server log; a password that was guessed is changed "
                                  "with looper auth set-password"})
        if (runtime_root := getattr(self, "_runtime_root", None)) is not None:
            try:
                push_cfg = await mobile_push.load_config()
                if push_cfg.get("enabled"):
                    if not push_cfg.get("p8_key_path"):
                        checks.append({
                            "id": "mobile_apns", "status": "warn", "label": "APNs push key missing",
                            "detail": "Direct APNs push is enabled but no .p8 key path is configured.",
                            "fix": "Set p8_key_path in Settings -> Mobile Devices & Pairing or disable APNs push.",
                        })
                    else:
                        try:
                            await mobile_push.validate_p8_key(push_cfg["p8_key_path"], runtime_root)
                        except mobile_push.PushConfigError as exc:
                            checks.append({
                                "id": "mobile_apns", "status": "warn", "label": "APNs .p8 key unreadable",
                                "detail": str(exc),
                                "fix": "Ensure the .p8 key is inside the runtime root with chmod 600.",
                            })
            except Exception:
                pass
        if (remote_access := getattr(self, "_remote_access", None)) is not None:
            if (relay_check := remote_access.health_check()) is not None:
                checks.append(relay_check)
        pool = self._worker_pool
        if pool is None or not (status := pool.keeper_status()):
            return checks
        failed, ended = status["failed_after_start"], status["ended_at_start"]
        if status["adopted_at_start"] < status["candidates_at_start"] or failed or ended:
            checks.append({"id": "kept_runs", "status": "warn", "label": "P1: Kept run adoption incomplete",
                           "detail": f"Adopted {status['adopted_at_start']} of {status['candidates_at_start']} kept runs; "
                                     f"pending: {status['pending']}; ended at start: {ended}; failed after start: {failed}",
                           "fix": "Check the affected tasks and the service log for adoption failures."})
        when = time.time()
        if when - self._keeper_check_at >= 30:
            self._keeper_check_at = when
            try:
                self._keeper_orphans = await asyncio.to_thread(self._orphaned_keepers, when)
            except OSError:
                logger.exception("cannot check kept run controller liveness")
        if self._keeper_orphans:
            checks.append({"id": "kept_runs", "status": "warn", "label": "P2: Kept runs without a controller",
                           "detail": f"{self._keeper_orphans} live keepers have had no controller for over 10 minutes.",
                           "fix": "Check the service log and affected tasks before restarting the service."})
        return checks

    def _orphaned_keepers(self, when: float) -> int:
        if self._runtime_root is None:
            return 0
        records = {}
        for path in (self._runtime_root / keeper.RUNS_DIR).glob(f"*/{keeper.STATE}"):
            record = kept_dirs.KeeperRecord.read(path)
            state = keeper.read_json(path) or {}
            if (record is None or record.state is keeper.KeeperState.EXITED
                    or self._worker_pool.holds_keeper(path.parent.name)):
                continue
            try:
                at = datetime.fromisoformat(state.get("controller_disconnected_at", ""))
                if at.tzinfo is None or when - at.timestamp() <= 600:
                    continue
            except (TypeError, ValueError):
                continue
            records[path.parent.name] = record
        return sum(kept_dirs.live(records).values()) if records else 0

    async def _status_result(self, headers: Mapping[str, str]) -> dict[str, Any]:
        agents = self._supervisor.agent_status()
        web_health = self._web_adapter.healthcheck()
        try:
            from ..db.tasks import status_counts
            counts = overview.group_counts(await status_counts())
        except Exception:
            logger.exception("DB unavailable for status task counts")
            counts = overview.group_counts([])
        status = {
            "status": "running",
            "drain": self._drain.snapshot(),
            "agents": agents,
            # Every task counted; "running" is every task in progress (one waiting for the user too).
            "tasks": {
                "total": counts["total"],
                "running": counts["in_progress"] + counts["needs_you"],
                "completed": counts["completed"],
            },
            "channels": {"web": web_health},
            "checks": await self._checks_now(),
            "can_sign_out": await self._has_session(headers),
            **outbound_startup_status(getattr(self, "_channels", None)),
        }
        channels: Callable[[], list[dict[str, Any]]] = getattr(getattr(self, "_channels", None), "list_channels", list)
        status["channels"].update({channel["channel_id"]: channel for channel in channels() if "catchup" in channel})
        if getattr(self, "_startup_steps", None) is not None:
            status["startup_steps"] = dict(self._startup_steps)
        if self._worker_pool is not None and (keepers := self._worker_pool.keeper_status()):
            status["keepers"] = keepers
        if self._managers is not None:
            # Whether tool calls are refused by their turn binding, and the mismatches seen (chat-stop-v2 §10).
            status["turn_binding"] = self._managers.binding_report()
            status["managers"] = [
                {"id": agent.agent_id, "name": agent.name, **self._managers.state(agent.agent_id),
                 "turn_binding": self._managers.ops(agent.agent_id).binding_report()}
                for agent in self._managers.agents() if self._managers.ops(agent.agent_id) is not None]
        elif self._manager_ops is not None:
            status["turn_binding"] = self._manager_ops.binding_report()
        return status

    def _stop_agent(self, message_id: str) -> Any:
        """The Manager whose turn answers ``message_id`` (the default one when none does)."""
        if self._managers is None:
            return self._manager
        found = self._managers.turn_for(message_id)
        return found[0] if found is not None else self._managers.default

    def _manager_for(self, manager_id: str | None) -> Any:
        """The running Manager ``manager_id`` (the default one without it); None when it is not running."""
        if self._managers is None:
            return self._manager
        return self._managers.get(manager_id or "manager")

    async def _deliver_chat(
        self, *, text: str, target: AgentAddress, session_id: str | None, message_id: str | None,
        language: str = "zh", goal_id: Any = None, attachments: Any = None,
        new_session_profile_id: str | None = None, client: Mapping[str, str] | None = None,
        delivery: str | None = None, route_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send ``text`` to ``target``: the one way a chat message goes in, for the dashboard and for an API client
        (``client``: its ``id`` and ``name``). Stores it as the Planner's supplement and as the thread's user message
        first; the adapter's answer has the ``correlation_id`` its reply streams under."""
        from . import status_card

        # An enabled /status to a Manager is not a chat turn: neither the command nor its card is stored.
        ephemeral = status_card.ephemeral_status(text, target_type=target.agent_type)

        async def deliver(supplement_id: int | None) -> dict[str, Any]:
            if session_id and message_id and not ephemeral:
                try:
                    from ..db.chat import save_message
                    await save_message(
                        session_id=session_id, message_id=message_id,
                        role="user", content=text,
                    )
                except Exception:
                    logger.debug("failed to persist user chat message", exc_info=True)

            if (
                route_context
                and getattr(self._web_adapter, "_bus", None) is not None
                and hasattr(self._web_adapter, "begin_reply")
                and hasattr(self._web_adapter, "_address")
            ):
                correlation_id = await self._web_adapter.begin_reply(
                    session_id, message_id, persist=not ephemeral,
                )
                meta: dict[str, Any] = {
                    "origin_channel_id": getattr(self._web_adapter, "channel_id", "channel-web"),
                }
                for key in ("route_event_id", "hop_depth", "visited_sessions", "target_session_key", "session_route"):
                    if key in route_context and route_context[key] is not None:
                        meta[key] = route_context[key]
                envelope = MessageEnvelope.create(
                    source=self._web_adapter._address,
                    target=target,
                    message_type=MessageType.USER_MESSAGE,
                    payload={
                        "text": text,
                        "language": language,
                        "attachments": attachments or [],
                        "channel_context": {
                            "session_id": session_id,
                            "goal_id": goal_id,
                            "client_message_id": message_id,
                            **({"client": {"id": client["id"], "name": client["name"]}} if client is not None else {}),
                        },
                        **({"supplement_id": supplement_id} if supplement_id is not None else {}),
                        **({"delivery": delivery} if delivery is not None else {}),
                        **({"new_session_profile_id": new_session_profile_id} if new_session_profile_id else {}),
                    },
                    correlation_id=correlation_id,
                    metadata=meta,
                )
                await self._web_adapter._bus.publish(envelope)
                return {"correlation_id": correlation_id}

            return await self._web_adapter.handle_user_message(
                text=text,
                session_id=session_id,
                goal_id=goal_id,
                language=language,
                attachments=attachments,
                target=target,
                message_id=message_id or None,
                supplement_id=supplement_id,
                persist=not ephemeral,
                **({"delivery": delivery} if delivery is not None else {}),
                **({"new_session_profile_id": new_session_profile_id} if new_session_profile_id is not None else {}),
                **({"client": client} if client is not None else {}),
            )

        if target.agent_type == "task_manager":
            return await self._deliver_task_chat(text=text, target=target, session_id=session_id,
                                                 message_id=message_id, delivery=delivery)
        if target.agent_type == "planner":
            return await projects.add_task_supplement(
                target.agent_id.removeprefix("planner-"), text, via=projects.VIA_CHAT,
                wake=deliver, best_effort=True, from_operator=client is None)  # the dashboard's, not a client's
        return await deliver(None)

    async def _deliver_task_chat(self, *, text: str, target: AgentAddress, session_id: str | None,
                                 message_id: str | None, delivery: str | None = None) -> dict[str, Any]:
        """Save a task message and stream the task Manager's answer, a code command, or a status reply.

        ``text`` is the operator's original string. Command matching uses a trimmed copy. The same
        ``(task, message_id)`` is claimed once before any turn: a retry of the same text reuses that turn, and a
        different text is a conflict.
        """
        from ..db.chat import task_thread
        from ..db.tasks import get_task
        from . import task_commands
        from .tiers.task_manager import current_pool

        task_id = target.agent_id.removeprefix("task-manager-")
        thread = task_thread(task_id)
        if session_id not in (None, thread):
            raise OpError(ErrorCode.INVALID, "a task's conversation is its own thread")
        if not message_id:
            raise OpError(ErrorCode.INVALID, "a task message needs a message_id")
        adapter = self._web_adapter
        if adapter is None or getattr(adapter, "_bus", None) is None:
            raise OpError(ErrorCode.UNAVAILABLE, "the web channel is not running")
        task = await get_task(task_id)
        if task is None:
            raise OpError(ErrorCode.INVALID, f"no task {task_id}")
        command = task_commands.parse(text)
        route = None if command is not None else task_commands.delivery_route(task.get("status"))
        pool = current_pool()
        if command is None and route == task_commands.DIRECT and pool is None:
            raise OpError(ErrorCode.UNAVAILABLE, "the task Manager is not running")
        manager_id = str(task.get("manager_id") or "manager")

        async def accept() -> dict[str, Any]:
            return await self._accept_task_message(
                task_id=task_id, thread=thread, message_id=message_id, text=text, command=command,
                route=route, status=str(task.get("status") or ""), pool=pool, adapter=adapter,
                manager_id=manager_id, delivery=delivery)

        return await self._one_task_message(task_id, message_id, text, accept)

    def _release_task_claim(self, key: tuple[str, str], claim: _TaskMessageClaim) -> None:
        """Remove ``claim`` from the dedup map only if it is still the registered instance."""
        if self._task_message_claims.get(key) is claim:
            self._task_message_claims.pop(key, None)

    def _task_claim_stream_alive(self, correlation_id: str | None) -> bool:
        if not correlation_id or self._web_adapter is None:
            return False
        has_stream = getattr(self._web_adapter, "has_sse_stream", None)
        if callable(has_stream):
            return bool(has_stream(correlation_id))
        queues = getattr(self._web_adapter, "_sse_queues", None)
        return isinstance(queues, dict) and correlation_id in queues

    async def _one_task_message(self, task_id: str, message_id: str, text: str,
                                accept: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        """Run ``accept`` once for this message id while acceptance is in flight or its SSE stream is still live.
        The same text waits for that result; a different text conflicts. Once the stream closes, the claim is
        released so late retries fall through to the persisted duplicate readback path with a fresh stream."""
        from .task_commands import MESSAGE_TEXT_CONFLICT

        key = (task_id, message_id)
        async with self._task_message_claim_lock:
            claim = self._task_message_claims.get(key)
            if claim is not None:
                in_flight = not claim.future.done()
                stream_alive = (
                    not in_flight
                    and not claim.future.cancelled()
                    and claim.future.exception() is None
                    and self._task_claim_stream_alive(claim.correlation_id)
                )
                if in_flight or stream_alive:
                    leader = False
                else:
                    self._release_task_claim(key, claim)
                    claim = _TaskMessageClaim(text)
                    self._task_message_claims[key] = claim
                    leader = True
            else:
                claim = _TaskMessageClaim(text)
                self._task_message_claims[key] = claim
                leader = True
        if not leader:
            if claim.text != text:
                raise OpError(ErrorCode.CONFLICT, MESSAGE_TEXT_CONFLICT)
            return await asyncio.shield(claim.future)
        try:
            result = await accept()
        except asyncio.CancelledError:
            self._fail_task_claim(key, claim, OpError(ErrorCode.UNAVAILABLE, "the task message was cancelled"))
            raise
        except Exception as exc:
            self._fail_task_claim(key, claim, exc)
            raise
        else:
            cid = result.get("correlation_id") if isinstance(result, dict) else None
            claim.correlation_id = cid if isinstance(cid, str) and cid else None
            if not claim.future.done():
                claim.future.set_result(result)
            if claim.correlation_id and self._web_adapter is not None:
                on_closed = getattr(self._web_adapter, "on_sse_stream_closed", None)
                if callable(on_closed):
                    on_closed(claim.correlation_id, lambda: self._release_task_claim(key, claim))
                elif not self._task_claim_stream_alive(claim.correlation_id):
                    self._release_task_claim(key, claim)
            else:
                self._release_task_claim(key, claim)
            return result

    def _fail_task_claim(self, key: tuple[str, str], claim: _TaskMessageClaim, exc: BaseException) -> None:
        """Publish ``exc`` to waiters and release this claim by identity so subsequent retries can proceed or
        read back any persisted row."""
        if not claim.future.done():
            claim.future.set_exception(exc)
            claim.future.add_done_callback(_retrieve_future_exception)
        self._release_task_claim(key, claim)

    async def _accept_task_message(self, *, task_id: str, thread: str, message_id: str, text: str,
                                   command: Any, route: str | None, status: str, pool: Any,
                                   adapter: Any, manager_id: str, delivery: str | None = None) -> dict[str, Any]:
        """Claim the thread and the row, then answer. A repeat of the stored text does not start another turn."""
        from ..db import task_chat as db_task_chat
        from ..db.chat import claim_thread
        from .channels.web import reply_message_id
        from .channels.web_task_sink import WebTaskSink
        from .task_commands import (
            DIRECT, ENTRY_COMMAND, ENTRY_MESSAGE, MESSAGE_TEXT_CONFLICT, ORCHESTRATED, ORCHESTRATED_REPLY,
            STARTING, STARTING_REPLY,
        )

        await claim_thread(thread, manager_id)
        outcome = await db_task_chat.claim_user_message(
            thread, message_id, text, channel="web",
            entry_kind=ENTRY_COMMAND if command is not None else ENTRY_MESSAGE)
        claim = self._task_message_claims.get((task_id, message_id))
        if claim is not None and outcome != "conflict":
            claim.stored_text = text
        if outcome == "conflict":
            raise OpError(ErrorCode.CONFLICT, MESSAGE_TEXT_CONFLICT)
        if outcome == "same":
            correlation_id = await adapter.begin_reply(thread, message_id)
            sink = WebTaskSink(adapter._bus, adapter._address, correlation_id, task_id, thread, message_id)
            existing = await db_task_chat.message_content(thread, reply_message_id(message_id))
            await sink.event("accepted", {"reason": "duplicate"})
            await sink.final(existing or "", "duplicate")
            return {"correlation_id": correlation_id}
        correlation_id = await adapter.begin_reply(thread, message_id)
        sink = WebTaskSink(adapter._bus, adapter._address, correlation_id, task_id, thread, message_id)
        if command is not None:
            await self._answer_task_command(task_id, command, sink)
        elif route == STARTING:
            await sink.event("starting", {"status": status})
            await sink.final(STARTING_REPLY, "starting")
        elif route == ORCHESTRATED:
            await sink.event("refused", {"reason": "orchestrated", "status": status})
            await sink.final(ORCHESTRATED_REPLY, "refused")
        elif route == DIRECT:
            await pool.submit(task_id, text, message_id=message_id, sink=sink,
                              history=await db_task_chat.recent(task_id, 20),
                              **({"delivery": delivery} if delivery is not None else {}))
        else:
            raise OpError(ErrorCode.UNAVAILABLE, "the task message has no route")
        return {"correlation_id": correlation_id}

    async def _answer_task_command(self, task_id: str, command: Any, sink: Any) -> None:
        """Answer a fixed command in the task thread. The model is not called.

        ``/stop`` and ``/done`` read live state. ``/start`` reads the task status and does not start it.
        Every other member has its own sentence in ``fixed_command_reply``; a member with no sentence raises.
        """
        from ..db.tasks import get_task
        from .task_commands import START_FALLBACK, TaskCommand, fixed_command_reply, start_reply
        from .tiers.task_manager import current_pool

        if command is TaskCommand.STOP:
            pool = current_pool()
            stopped = pool is not None and await pool.stop_current(task_id)
            text = "已停止这一轮" if stopped else "现在没有在进行的回合"
        elif command is TaskCommand.DONE:
            try:
                done = await self._task_router.complete_direct(task_id)
            except projects.RequestError as exc:
                text = str(exc)
            else:
                text = "任务已完成" if done.changed else "任务已经是完成状态"
                if done.warning:
                    text = f"{text}\n{done.warning}"
        elif command is TaskCommand.START:
            try:
                task = await get_task(task_id)
            except Exception as exc:
                logger.warning("task /start reply could not read status task_id=%s error=%s",
                               task_id, type(exc).__name__)
                text = START_FALLBACK
            else:
                status = task.get("status") if task is not None else None
                text = start_reply(status if isinstance(status, str) else None)
                if text == START_FALLBACK:
                    logger.warning("task /start reply has no control for status task_id=%s status=%s",
                                   task_id, status)
        else:
            text = fixed_command_reply(command)
        await sink.event("command", {"command": command.value})
        await sink.final(text, "command")

    async def _foreign_thread_error(self, owner: str) -> OpError:
        from ..db import managers as db_managers
        running = self._managers.get(owner) if self._managers is not None else None
        row = None if running is not None else await db_managers.get_manager(owner, include_deleted=True)
        name = running.name if running is not None else row["name"] if row and row.get("deleted_at") is None else None
        error = (f"this conversation belongs to Manager {name}: open it there or start a new one" if name is not None
                 else "this conversation belongs to a deleted Manager: start a new one")
        return OpError(ErrorCode.CONFLICT, error, details={"manager_id": owner})

    async def _thread_owner_elsewhere(self, session_id: str, manager_id: str) -> str | None:
        """The Manager other than ``manager_id`` that thread ``session_id`` belongs to (an old thread, with messages
        and no row, is the default Manager's); None for its own thread or a new one (no row, no messages)."""
        from ..db import chat as db_chat
        owner = await db_chat.thread_owner(session_id)
        if owner is None and await db_chat.has_messages(session_id):
            owner = "manager"
        return owner if owner is not None and owner != manager_id else None

    async def _thread_owner_for_send(self, session_id: str, wanted: str) -> str:
        """The Manager that owns the thread, claiming it for ``wanted`` when it is new; an old thread (messages, no
        row) is the default Manager's."""
        from ..db import chat as db_chat
        owner = await db_chat.thread_owner(session_id)
        if owner is None:
            owner = await db_chat.claim_thread(
                session_id, "manager" if await db_chat.has_messages(session_id) else wanted)
        return owner

    async def _task_config_result(self, task_id: str, data: dict[str, Any]) -> dict[str, Any]:
        """Edit an unstarted task's configuration and retain requirement history; no HTTP writer."""
        from ..db.tasks import update_task_config, get_task

        task = await get_task(task_id)
        if task is None:
            raise projects.RequestError(HTTP_404, "task not found")
        if task.get("status") != "init":
            raise projects.RequestError(HTTP_400, "can only edit config when status is init")
        config = data.get("config")
        if config is not None and not isinstance(config, dict):
            raise projects.RequestError(HTTP_400, "config must be a JSON object")
        work_dir = None
        if "work_dir" in data:
            from .tiers.task import resolve_work_dir
            try:
                work_dir = resolve_work_dir(data["work_dir"])
            except ValueError as exc:
                raise projects.RequestError(HTTP_400, str(exc)) from None
        requirement = data.get("requirement")
        if isinstance(requirement, str):
            projects.check_requirement(requirement)
        if isinstance(requirement, str) and requirement.strip() and requirement != task.get("requirement"):
            from ..db.task_changes import edit_requirement
            if await edit_requirement(task_id, requirement, via=projects.VIA_TASK_PAGE, delivered=True) is None:
                raise projects.RequestError(HTTP_404, "task not found")
        if (work_dir is not None or config is not None) and not await update_task_config(
                task_id, work_dir=work_dir, config=config):
            raise OpError(ErrorCode.UNAVAILABLE, "task configuration update failed")
        updated = await get_task(task_id)
        if updated is None:
            raise projects.RequestError(HTTP_404, "task not found")
        return _serialize({"task_id": updated["id"], "requirement": updated.get("requirement", ""),
                           "work_dir": updated.get("work_dir", ""), "config": updated.get("config", {}),
                           "status": updated.get("status", "")})


    async def _delete_task(self, task_id: str) -> dict[str, Any]:
        """Delete a stopped task, preserving the established workspace/session cleanup order."""
        from . import task_workspaces

        try:
            return await projects.delete_task(task_id, self._runtime_root, task_router=self._task_router)
        except task_workspaces.TaskWorkspaceError as exc:
            raise projects.RequestError(
                HTTP_409, f"the task's worktree was kept, so nothing is lost: {exc}") from None

    # --- Agent settings (the defaults every agent inherits) ---

    async def _apply_import(self, imports: config_imports.ConfigImports, import_id: str, *,
                            owner: str | None = None) -> Any:
        """Apply an import; its layers may raise a concurrency limit."""
        result = await imports.apply(import_id, owner=owner)
        await self._recheck_concurrency()
        return result

    async def _recheck_concurrency(self) -> None:
        """Start the runs that wait for room a raised limit now gives; a lowered limit stops nothing."""
        await recheck_limits(self._worker_pool)

    def _password_record(self) -> operator_auth.PasswordRecord | None:
        """Reads files: call it off the loop (``asyncio.to_thread``)."""
        if self._password_cache is None:
            return None
        try:
            record = self._password_cache.get()
            self._password_reported = None
            return record
        except operator_auth.OperatorTokenError as exc:
            if str(exc) != self._password_reported:
                logger.error("%s", exc)
                self._password_reported = str(exc)
            raise

    def _session_cookie_name(self) -> str:
        return operator_auth.session_cookie_name(self._port)

    async def _is_operator(self, headers: Mapping[str, str], *, local: bool = False) -> bool:
        """The operator token as a Bearer only from this machine itself (``local``); a browser's session from anywhere."""
        return ((local and operator_auth.is_operator(headers, token=self._operator_token))
                or await self._has_session(headers))

    async def _has_session(self, headers: Mapping[str, str]) -> bool:
        session_id = operator_auth.cookie(headers, self._session_cookie_name())
        if session_id is None:
            return False
        # The session store and the password record are files read on every check; one thread hop does both.
        return await asyncio.to_thread(self._has_session_blocking, session_id)

    def _has_session_blocking(self, session_id: str) -> bool:
        if self._sessions.valid(session_id, operator_auth.LINK_SESSION):
            return True
        try:
            record = self._password_record()
        except operator_auth.OperatorTokenError:
            return False
        return record is not None and self._sessions.valid(session_id, record.hash)

    def _session_cookie(self, session_id: str) -> str:
        return (f"{self._session_cookie_name()}={session_id}; Path=/; HttpOnly; SameSite=Strict; "
                f"Max-Age={operator_auth.SESSION_TTL_SECONDS}")

    def _expired_token_cookie(self, headers: Mapping[str, str]) -> tuple[str, ...]:
        name = operator_auth.token_cookie_name(self._port)
        return () if operator_auth.cookie(headers, name) is None else (operator_auth.expired_cookie(name),)

    async def _sign_in_link(self, method: str, headers: Mapping[str, str], peer_host: str | None,
                            writer: asyncio.StreamWriter) -> None:
        """A one-time sign-in link, for the operator token's holder on this machine; a session can't make more."""
        if method != "POST":
            status, answer = HTTP_405, {"error": "use POST"}
        elif not (operator_auth.is_operator(headers, token=self._operator_token)
                  and operator_auth.direct_loopback(headers, peer_host=peer_host)):
            status, answer = HTTP_403, {"error": "a sign-in link needs the operator token on the server's machine"}
        else:
            status, answer = HTTP_200, {"path": f"/login?code={self._sign_in_codes.create()}",
                                        "expires_in": operator_auth.SIGN_IN_CODE_TTL_SECONDS}
        writer.write(_json_response(status, answer, headers=V1_HEADERS))
        await writer.drain()

    async def _sign_in_response(self, writer: asyncio.StreamWriter, status: str, body: str = "", *,
                                headers: Mapping[str, str] | None = None, cookies: tuple[str, ...] = ()) -> None:
        data = body.encode("utf-8")
        fields = {**SIGN_IN_HEADERS, **(headers or {})}
        writer.write((f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\n"
                      f"Content-Length: {len(data)}\r\n"
                      + _header_block(fields)
                      + "".join(f"Set-Cookie: {cookie}\r\n" for cookie in cookies)
                      + "\r\n").encode() + data)
        await writer.drain()

    async def _login_page(self, writer: asyncio.StreamWriter, status: str = HTTP_200, error: str = "", *,
                          headers: Mapping[str, str] | None = None, cookies: tuple[str, ...] = ()) -> None:
        unusable = False
        try:
            record = await asyncio.to_thread(self._password_record)
        except operator_auth.OperatorTokenError:
            record = None
            unusable = True
            status, error = HTTP_503, "the server's password file is unusable; see the server log"
        form = ("<form method=\"post\" action=\"/login\"><label>User name"
                "<input name=\"username\" autocomplete=\"username\" required></label>"
                "<label>Password<input name=\"password\" type=\"password\" autocomplete=\"current-password\" required>"
                "</label><button type=\"submit\">Sign in</button></form>") if record else (
                "<p>No password is set. To sign in from another machine, run <code>looper auth set-password</code> "
                "on the server's machine.</p>" if not unusable else "")
        local = "<p>On the server's machine, run <code>looper dashboard</code> to open a signed-in dashboard.</p>"
        await self._sign_in_response(writer, status, self._sign_in_html(
            (f"<p class=\"error\">{html.escape(error)}</p>" if error else "") + form + local),
            headers=headers, cookies=cookies)

    @staticmethod
    def _sign_in_html(content: str, *, head: str = "") -> str:
        return ("<!doctype html><html lang=\"en\"><meta charset=\"utf-8\">" + head +
                "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"><title>Looper</title>"
                "<link rel=\"manifest\" href=\"/manifest.webmanifest\"><meta name=\"theme-color\" content=\"#0a0a0f\">"
                "<style>:root{color-scheme:light dark;font:16px system-ui;background:#f4f5f7;color:#202124}"
                "body{max-width:24rem;margin:12vh auto;padding:2rem}form,label{display:grid;gap:.6rem}"
                "form{gap:1.2rem}input,button{font:inherit;padding:.7rem;border:1px solid #888;border-radius:.4rem}"
                ".error{color:#b3261e}@media(prefers-color-scheme:dark){:root{background:#18191b;color:#eee}"
                ".error{color:#ffb4ab}}</style><h1>Looper</h1>" + content + "</html>")

    async def _session_not_saved(self, writer: asyncio.StreamWriter, exc: Exception) -> None:
        logger.error("sign-in failed: %s", exc)
        await self._login_page(writer, HTTP_503, "the server could not save the session; see the server log")

    async def _handle_sign_in(self, method: str, path: str, query: Mapping[str, str], headers: Mapping[str, str],
                              body: bytes, peer_host: str | None, writer: asyncio.StreamWriter) -> None:
        if method == "GET" and path == "/login":
            code = query.get("code")
            old = self._expired_token_cookie(headers)
            signed_in = await self._has_session(headers)
            if (code is not None and not signed_in and self._operator_token
                    and operator_auth.direct_loopback(headers, peer_host=peer_host)
                    and self._sign_in_codes.redeem(code)):
                try:
                    session_id = await asyncio.to_thread(self._sessions.create, operator_auth.LINK_SESSION)
                except operator_auth.OperatorTokenError as exc:
                    await self._session_not_saved(writer, exc)
                    return
                logger.info("sign-in from %s with a link succeeded", peer_host)
                # A page of this server moves on, not a redirect: whoever opened the link (a file, another program),
                # the next request then starts here and carries the SameSite=Strict cookie.
                page = self._sign_in_html("<p>Signed in. <a href=\"/\">Open the dashboard</a></p>",
                                          head="<meta http-equiv=\"refresh\" content=\"0;url=/\">")
                await self._sign_in_response(writer, HTTP_200, page,
                                             cookies=(self._session_cookie(session_id), *old))
            elif signed_in:
                await self._sign_in_response(writer, HTTP_303, headers={"Location": "/"}, cookies=old)
            elif code is not None:
                await self._login_page(writer, HTTP_401, "this sign-in link has expired or was already used, "
                                       "or was not opened directly on the server's machine", cookies=old)
            else:
                await self._login_page(writer, cookies=old)
            return
        if method != "POST":
            await self._sign_in_response(writer, HTTP_405)
            return
        origin = urllib.parse.urlsplit(headers.get("origin") or "")
        host = headers.get("host", "").lower()
        scheme = "https" if (self._dashboard_url or "").startswith("https://") else "http"
        schemes = {scheme}
        # A sign-in link's session lives on this machine's http address, whatever the public one is.
        if path == "/logout" and operator_auth.direct_loopback(headers, peer_host=peer_host):
            schemes.add("http")
        if not host or origin.scheme not in schemes or origin.netloc.lower() != host:
            await self._sign_in_response(writer, HTTP_403)
            return
        if path == "/logout":
            try:
                record = await asyncio.to_thread(self._password_record)
            except operator_auth.OperatorTokenError:
                record = None
            try:
                await asyncio.to_thread(self._sessions.end,
                                        operator_auth.cookie(headers, self._session_cookie_name()) or "",
                                        record.hash if record else None)
            except operator_auth.OperatorTokenError as exc:
                logger.error("sign-out failed: %s", exc)
                await self._login_page(writer, HTTP_503, "could not sign out; see the server log")
                return
            cookies = tuple(operator_auth.expired_cookie(name) for name in (
                self._session_cookie_name(), operator_auth.token_cookie_name(self._port)))
            await self._sign_in_response(writer, HTTP_303, headers={"Location": "/login"}, cookies=cookies)
            return
        # One attempt at a time, so parallel guesses can't all pass the limiter before a failure counts.
        source = operator_auth.source_key(peer_host, headers, trusted_proxy=self._trusted_proxy)
        async with self._sign_in_lock:
            retry_after = await asyncio.to_thread(self._login_limiter.retry_after, source)
            if retry_after:
                logger.warning("sign-in from %s locked", peer_host)
                await self._login_page(writer, HTTP_429, "Please wait before signing in again.",
                                       headers={"Retry-After": str(retry_after)})
                return
            if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
                await self._sign_in_response(writer, HTTP_400)
                return
            try:
                fields = dict(urllib.parse.parse_qsl(body.decode("utf-8"), keep_blank_values=True))
            except UnicodeError:
                await self._sign_in_response(writer, HTTP_400)
                return
            try:
                record = await asyncio.to_thread(self._password_record)
                if record is None:
                    await self._login_page(writer, HTTP_401)
                    return
                matched = await asyncio.to_thread(operator_auth.verify, record, fields.get("username", ""),
                                                  fields.get("password", ""))
            except (operator_auth.OperatorTokenError, ValueError) as exc:
                logger.error("password file is unusable: %s", exc)
                await self._login_page(writer, HTTP_503,
                                       "the server's password file is unusable; see the server log")
                return
            if not matched:
                await asyncio.to_thread(self._login_limiter.failure, source)
                logger.warning("sign-in from %s failed", peer_host)
                await self._login_page(writer, HTTP_401, "wrong user name or password")
                return
            await asyncio.to_thread(self._login_limiter.success, source)
            try:
                session_id = await asyncio.to_thread(self._sessions.create, record.hash)
            except operator_auth.OperatorTokenError as exc:
                await self._session_not_saved(writer, exc)
                return
            logger.info("sign-in from %s succeeded", peer_host)
            cookie = self._session_cookie(session_id)
            if (self._dashboard_url or "").startswith("https://"):
                cookie += "; Secure"
            await self._sign_in_response(writer, HTTP_303, headers={"Location": "/"},
                                         cookies=(cookie, *self._expired_token_cookie(headers)))

    # --- Static file serving ---

    async def _serve_static(
        self, path: str, writer: asyncio.StreamWriter, *, headers: Mapping[str, str] | None = None,
        query: Mapping[str, str] | None = None, local: bool = False,
    ) -> None:
        status, file_path, resolved, page = await asyncio.to_thread(_resolve_static_file, self._static_dir, path)
        if status == "missing":
            if (check := self._dashboard_assets_check) is not None:
                await self._sign_in_response(
                    writer, HTTP_503,
                    '<!doctype html><html lang="en"><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width, initial-scale=1">'
                    "<title>Looper dashboard unavailable</title>"
                    "<h1>Looper dashboard unavailable</h1>"
                    f"<p>{html.escape(check.detail)}.</p><p>{html.escape(check.fix)}.</p></html>",
                )
                return
            writer.write(_json_response(HTTP_404, {"error": "not found"}))
            await writer.drain()
            return
        if status != "ok" or file_path is None or resolved is None:
            writer.write(_json_response(HTTP_404, {"error": "not found"}))
            await writer.drain()
            return

        if page and not await self._is_operator(headers or {}, local=local):
            await self._login_page(writer, cookies=self._expired_token_cookie(headers or {}))
            return

        # Keep the manifest MIME type consistent across host MIME databases.
        content_type = ("application/manifest+json" if file_path.suffix == ".webmanifest"
                        else mimetypes.guess_type(str(file_path))[0])
        if content_type is None:
            content_type = "application/octet-stream"

        data = await self._read_static_bytes(file_path, resolved)
        policy = "".join(f"{key}: {value}\r\n" for key, value in DASHBOARD_HEADERS.items())
        response_headers = (
            f"HTTP/1.1 {HTTP_200}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(data)}\r\n"
            f"Cache-Control: {'no-store' if page else 'public, max-age=3600'}\r\n"
            f"Connection: close\r\n"
            f"{policy}"
            f"\r\n"
        )
        writer.write(response_headers.encode("utf-8") + data)
        await writer.drain()

    async def _read_static_bytes(self, file_path: Path, resolved: Path) -> bytes:
        """Return dashboard bytes from the stat-keyed cache.

        One worker-thread hop per request runs the ``os.stat`` (a cold filesystem call can stall
        for hundreds of milliseconds on this host) and, only on a miss, the blocking open(). The
        key uses the resolved path from the traversal/symlink checks, so equivalent request
        spellings of one file share an entry. A changed mtime or size invalidates the entry, so a
        rebuilt dashboard is picked up without a restart. Files larger than
        ``_STATIC_CACHE_MAX_FILE_BYTES`` are served but never cached.
        """
        key, data = await asyncio.to_thread(
            _stat_or_read_static, file_path, resolved, frozenset(self._static_cache))
        if data is None:
            cached = self._static_cache.pop(key, None)
            if cached is not None:
                self._static_cache[key] = cached  # refresh LRU position
                return cached
            # The entry was evicted between the key snapshot and this hop; re-read off the loop.
            data = await asyncio.to_thread(file_path.read_bytes)
        if len(data) <= _STATIC_CACHE_MAX_FILE_BYTES:
            self._static_cache[key] = data
            if len(self._static_cache) > _STATIC_CACHE_MAX_ENTRIES:
                for stale_key in list(self._static_cache)[:-_STATIC_CACHE_MAX_ENTRIES]:
                    del self._static_cache[stale_key]
        return data


def _resolve_static_file(static_dir: Path, path: str) -> tuple[str, Path | None, Path | None, bool]:
    page = path in ("/", "/index.html")
    file_path = static_dir / ("index.html" if path == "/" else path.lstrip("/"))
    try:
        # is_file() reports an embedded NUL as missing and raises only for an
        # overlong name, so resolve before the dashboard-page fallback.
        resolved = file_path.resolve()
        static_resolved = static_dir.resolve()
        if not file_path.is_file():
            index_path = static_dir / "index.html"
            if index_path.is_file():
                file_path = index_path
                resolved = index_path.resolve()
                page = True
            else:
                return ("missing", None, None, False)
        if not resolved.is_relative_to(static_resolved):
            return ("outside", None, None, False)
    except (OSError, ValueError):
        return ("error", None, None, False)
    return ("ok", file_path, resolved, page)


_V1_CHANGE_PREFIXES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("/api/v1/ops/tasks/", "/api/v1/ops/task_", "/api/v1/tasks/", "/api/v1/task_",
      "/api/v1/workspaces/", "/api/v1/quick_squad/", "/api/v1/live_workers/"), "task.changed"),
    (("/api/v1/ops/gates/", "/api/v1/gates/"), "gate.changed"),
    (("/api/v1/attention/", "/api/v1/card_actions/", "/api/v1/client_requests/", "/api/v1/incidents/"),
     "attention.changed"),
    (("/api/v1/ops/schedules/", "/api/v1/schedules/"), "schedule.changed"),
    (("/api/v1/memory/", "/api/v1/memory_"), "memory.changed"),
    (("/api/v1/intents/", "/api/v1/intent_rules/", "/api/v1/leads/", "/api/v1/leads_"), "intent.changed"),
    (("/api/v1/ledger/",), "ledger.changed"),
    (("/api/v1/ops/projects/", "/api/v1/project_", "/api/v1/projects/"), "project.changed"),
    (("/api/v1/desktop_approvals/", "/api/v1/browser/", "/api/v1/ops/desktop"), "desktop_approval.changed"),
    (("/api/v1/system/", "/api/v1/drain/", "/api/v1/provider_pool/", "/api/v1/provider_limits/",
      "/api/v1/managers/", "/api/v1/manager_", "/api/v1/digital_employees/", "/api/v1/mobile_devices/",
      "/api/v1/settings/", "/api/v1/profiles/", "/api/v1/model_uses/", "/api/v1/model_modes/",
      "/api/v1/models/", "/api/v1/providers/", "/api/v1/catalog/", "/api/v1/workflows/",
      "/api/v1/outbound_review/", "/api/v1/chat_settings/", "/api/v1/ops/settings/",
      "/api/v1/ops/agent_profiles/", "/api/v1/ops/providers/", "/api/v1/ops/models/",
      "/api/v1/ops/concurrency/", "/api/v1/config/", "/api/v1/confirm"), "system.changed"),
)

# Mutating /api/v1/* requests default-bump config_revision so no settings/profile/role/vault/install
# endpoint can ever leave Manager's prepared-config snapshot stale; only pure runtime/ephemeral
# chat, task, worker, gate, wait, room, auth, device, and telemetry domains are excluded.
_CONFIG_REVISION_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "/api/v1/operator_chat/",
    "/api/v1/chat/",
    "/api/v1/tasks/",
    "/api/v1/live_workers/",
    "/api/v1/ops/tasks/",
    "/api/v1/ops/task_",
    "/api/v1/ops/gates/",
    "/api/v1/gates/",
    "/api/v1/waits/",
    "/api/v1/room/",
    "/api/v1/auth/",
    "/api/v1/mobile/",
    "/api/v1/devices/",
    "/api/v1/desktop/",
    "/api/v1/desktop_approvals/",
    "/api/v1/telemetry/",
    "/api/v1/manager_metrics/",
    "/api/v1/events/",
)
_CONFIG_REVISION_READ_SUFFIXES: tuple[str, ...] = (
    "/list",
    "/get",
    "/read",
    "/status",
    "/summary",
    "/search",
    "/inspect",
    "/preview",
)
_CONFIG_REVISION_READ_OP_SUFFIXES: tuple[str, ...] = (
    ".list",
    ".get",
    ".read",
    ".status",
    ".summary",
    ".search",
    ".inspect",
    ".preview",
)


def _v1_change_topics(path: str, op_id: str) -> tuple[str, ...]:
    del op_id
    topics: list[str] = []
    for prefixes, topic in _V1_CHANGE_PREFIXES:
        if any(path.startswith(prefix) for prefix in prefixes):
            topics.append(topic)
    return tuple(topics)


def _v1_bumps_config_revision(path: str, op_id: str) -> bool:
    if not path.startswith("/api/v1/"):
        return False
    if any(path.startswith(prefix) for prefix in _CONFIG_REVISION_EXCLUDED_PREFIXES):
        return False
    if any(path.endswith(suffix) for suffix in _CONFIG_REVISION_READ_SUFFIXES):
        return False
    if op_id and any(op_id.endswith(suffix) for suffix in _CONFIG_REVISION_READ_OP_SUFFIXES):
        return False
    return True
