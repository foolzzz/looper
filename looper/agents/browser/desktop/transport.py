"""AF_UNIX framing for the desktop RPC contract.

One request per connection. The peer uid and pid come from the kernel. A
matching uid is required to open a session and is not itself a capability:
later calls present the token ``session.open`` returned, plus a single-use
nonce. Frame length is checked before the body is read. Version mismatch,
an oversized frame, a replayed or expired nonce, a cross-session token, an
untrusted identity claim, and a peer uid that is not the one the endpoint
was started for close the connection and append a disconnect record.

Nothing in this module binds a socket unless ``Endpoint.start`` is called
with ``enabled=True``. The default is off.

The listener waits with ``selectors``, which stays valid when a descriptor
number is past the ``select`` limit. If that wait fails while the listener
is not stopping, the failure is recorded and the listening socket is closed,
so a call returns ``desktop_unavailable`` instead of waiting out its deadline.
Closing from a handler only sets the stop flag. The loop leaves after that
handler returns, and only then closes its descriptors.
"""

from __future__ import annotations

import hmac
import os
import secrets
import selectors
import socket
import struct
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .contract import (
    MAGIC,
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    TIMEOUT_S,
    ContractError,
    Request,
    Response,
    dumps,
    is_in_use,
    loads,
    parse_request,
    parse_response,
)

STATUS_OK = 0
STATUS_VERSION = 1
STATUS_PEER = 2

_HEADER = struct.Struct(">I")
_HANDSHAKE = struct.Struct(">HH")
Credentials = Callable[[socket.socket], "PeerCredentials"]
Handler = Callable[[str, Mapping, str], tuple[str, Mapping]]
Clock = Callable[[], float]
OpenHook = Callable[[str, "PeerCredentials"], tuple[str, Mapping] | None]
CloseHook = Callable[[str, str], None]
DisconnectHook = Callable[["DisconnectRecord", str | None], None]


class TransportError(OSError):
    pass


class FrameTooLarge(TransportError):
    pass


class ListenerWaitFailed(TransportError):
    """The listener's wait failed while it was not stopping."""

    def __init__(self) -> None:
        super().__init__("desktop listener wait failed")
        self.code = "listener_failed"


@dataclass(frozen=True)
class PeerCredentials:
    uid: int
    gid: int
    pid: int


@dataclass(frozen=True)
class DisconnectRecord:
    reason: str
    peer_uid: int | None
    peer_pid: int | None
    detail: str


class DisconnectLog:
    """Why a connection was closed. This is not the action audit log."""

    def __init__(self) -> None:
        self.records: list[DisconnectRecord] = []

    def add(self, reason: str, peer: PeerCredentials | None, detail: str) -> None:
        self.records.append(DisconnectRecord(
            reason, None if peer is None else peer.uid, None if peer is None else peer.pid, detail))


@dataclass
class _Session:
    session_id: str
    token: str
    uid: int
    expires: float


def read_peer_credentials(sock: socket.socket) -> PeerCredentials:
    """Kernel identity of the process on the other end of ``sock``. Fail closed."""
    if sock.family != socket.AF_UNIX:
        raise TransportError("desktop RPC accepts only a unix socket")
    if os.uname().sysname == "Darwin":
        return _darwin_peer(sock)
    if os.uname().sysname == "Linux":
        return _linux_peer(sock)
    raise TransportError("peer credentials are unavailable on this platform")


def write_handshake(sock: socket.socket, status: int, *, version: int = PROTOCOL_VERSION) -> None:
    sock.sendall(MAGIC + _HANDSHAKE.pack(version, status))


def read_handshake(sock: socket.socket) -> tuple[bytes, int, int]:
    raw = _read_exact(sock, 8)
    version, status = _HANDSHAKE.unpack(raw[4:])
    return raw[:4], version, status


def write_frame(sock: socket.socket, payload: bytes) -> None:
    if len(payload) < 1 or len(payload) > MAX_FRAME_BYTES:
        raise FrameTooLarge("frame too large")
    sock.sendall(_HEADER.pack(len(payload)) + payload)


def read_frame(sock: socket.socket) -> bytes:
    """Read one frame. A declared length past the cap is not read."""
    raw_length = _read_exact(sock, 4)
    (length,) = _HEADER.unpack(raw_length)
    if length < 1 or length > MAX_FRAME_BYTES:
        raise FrameTooLarge("frame too large")
    return _read_exact(sock, length)


class Endpoint:
    """Desktop RPC listener. ``enabled`` defaults to false and then ``start`` binds nothing."""

    def __init__(self, path: str | Path, handler: Handler, log: DisconnectLog, *,
                 enabled: bool = False, expected_uid: int | None = None, ttl_s: float = 60.0,
                 clock: Clock | None = None, credentials: Credentials | None = None,
                 on_open: OpenHook | None = None, on_close: CloseHook | None = None,
                 on_disconnect: DisconnectHook | None = None, concurrent: bool = False) -> None:
        self.path = Path(path)
        self.enabled = enabled
        self.expected_uid = os.geteuid() if expected_uid is None else expected_uid
        self.ttl_s = ttl_s
        self.log = log
        self.last_peer: PeerCredentials | None = None
        self._handler = handler
        self._clock = clock or _monotonic
        self._credentials = credentials or read_peer_credentials
        self._on_open = on_open
        self._on_close = on_close
        self._on_disconnect = on_disconnect
        self._concurrent = concurrent
        self._state_lock = threading.Lock()
        self._workers: set[threading.Thread] = set()
        self._sessions: dict[str, _Session] = {}
        self._by_token: dict[str, str] = {}
        self._nonces: dict[str, float] = {}
        self._listen: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._bound = False
        self._wake_r: int | None = None
        self._wake_w: int | None = None
        self.failure: ListenerWaitFailed | None = None
        self._failed = threading.Event()
        self._defer_release = False

    def start(self) -> None:
        if self._listen is not None or self._thread is not None or self._stop.is_set():
            raise TransportError("desktop endpoint already started")
        self.failure = None
        self._failed.clear()
        self._defer_release = False
        if not self.enabled:
            return
        if len(str(self.path).encode()) > 100:
            raise TransportError("socket path is too long")
        if self.path.exists():
            raise TransportError("socket path already exists")
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        os.set_blocking(write_fd, False)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        _no_sigpipe(sock)
        created = False
        try:
            sock.bind(str(self.path))
            created = True
            os.chmod(self.path, 0o600)
            sock.listen(8)
            sock.setblocking(False)
            self._wake_r = read_fd
            self._wake_w = write_fd
            self._bound = True
            self._listen = sock
            self._thread = threading.Thread(target=self._accept, name="desktop-rpc")
            self._thread.start()
        except Exception:
            self._listen = None
            self._thread = None
            self._wake_r = None
            self._wake_w = None
            self._bound = False
            sock.close()
            os.close(read_fd)
            os.close(write_fd)
            if created and self.path.exists():
                self.path.unlink()
            raise

    def close(self) -> None:
        """Stop the listener and drop its sessions.

        Closing the listening socket does not interrupt a waiting accept on
        every platform, so this writes the wake pipe first and joins. A thread
        that is still alive is not closed: the socket and the session table
        stay, and ``start`` keeps refusing until a later close finishes.

        A handler runs on the listener thread. Closing from there only sets
        the stop flag. The loop checks that flag after the handler returns
        and only then unregisters and closes its descriptors. Clearing the
        flag or closing them in this call would leave the loop waiting on a
        closed descriptor. A later close, once that thread has left, is a no-op.
        """
        self._stop.set()
        self._wake_accept()
        thread = self._thread
        if thread is not None and thread is threading.current_thread():
            # This call is on the listener stack. Keep the descriptors open and
            # keep the stop flag set so the loop can leave before it waits.
            self._defer_release = True
            return
        if thread is not None:
            thread.join(timeout=5)
            if thread.is_alive():
                raise TransportError("desktop listener is still running")
        if thread is None or self._thread is thread:
            self._release_listener()

    def _release_listener(self) -> None:
        """Drop the listener after its loop has left. Safe to call twice."""
        self._defer_release = False
        self._thread = None
        listen = self._listen
        self._listen = None
        if listen is not None:
            listen.close()
        self._close_wake()
        with self._state_lock:
            workers = list(self._workers)
        current = threading.current_thread()
        for worker in workers:
            if worker is not current and worker.is_alive():
                worker.join(timeout=5)
        with self._state_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._by_token.clear()
            self._nonces.clear()
        for session in sessions:
            self._notify_close(session.session_id, "endpoint_closed")
        self.last_peer = None
        self._stop.clear()
        self._unlink_if_bound()

    def __enter__(self) -> Endpoint:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _accept(self) -> None:
        listen = self._listen
        wake = self._wake_r
        if listen is None:
            return
        selector = selectors.DefaultSelector()
        failed: BaseException | None = None
        try:
            try:
                selector.register(listen, selectors.EVENT_READ)
                if wake is not None:
                    selector.register(wake, selectors.EVENT_READ)
            except Exception as exc:
                failed = exc
                return
            while not self._stop.is_set():
                try:
                    ready = self._wait_ready(selector)
                except Exception as exc:
                    if self._stop.is_set():
                        return
                    failed = exc
                    return
                if self._stop.is_set():
                    return
                listen_fd = listen.fileno()
                wake_ready = False
                accept_ready = False
                for key, _mask in ready:
                    if wake is not None and key.fd == wake:
                        wake_ready = True
                    if key.fd == listen_fd:
                        accept_ready = True
                if wake_ready:
                    self._drain_wake()
                if self._stop.is_set():
                    return
                if not accept_ready:
                    continue
                try:
                    conn, _ = listen.accept()
                except BlockingIOError:
                    continue
                except OSError:
                    return
                _no_sigpipe(conn)
                if self._concurrent:
                    self._spawn_connection(conn)
                else:
                    self._handle_connection(conn)
                # A handler may have closed the endpoint on this thread. Leave
                # before waiting; the descriptors are still registered here.
                if self._stop.is_set():
                    return
        finally:
            selector.close()
            if self._defer_release:
                self._release_listener()
            elif failed is not None and not self._stop.is_set():
                self._record_wait_failure(failed)

    def _wait_ready(self, selector: selectors.BaseSelector):
        return selector.select()

    def _record_wait_failure(self, exc: BaseException) -> None:
        """Record the wait failure and refuse new connections immediately."""
        failure = ListenerWaitFailed()
        self.failure = failure
        self.log.add(failure.code, None, type(exc).__name__)
        listen = self._listen
        if listen is not None:
            try:
                listen.close()
            except OSError:
                pass
        self._failed.set()

    def _wake_accept(self) -> None:
        fd = self._wake_w
        if fd is None:
            return
        try:
            os.write(fd, b"\x00")
        except OSError:
            return

    def _drain_wake(self) -> None:
        fd = self._wake_r
        if fd is None:
            return
        try:
            while os.read(fd, 256):
                pass
        except OSError:
            return

    def _close_wake(self) -> None:
        for name in ("_wake_r", "_wake_w"):
            fd = getattr(self, name)
            if fd is None:
                continue
            setattr(self, name, None)
            try:
                os.close(fd)
            except OSError:
                continue

    def _handle_connection(self, conn: socket.socket) -> None:
        try:
            self._speak(conn)
        except Exception as exc:
            # One connection must not end the listener. The record is the
            # log; the socket is closed below and the next accept proceeds.
            self._record_disconnect("bad_request", None, exc.__class__.__name__)
        finally:
            conn.close()

    def _spawn_connection(self, conn: socket.socket) -> None:
        def run() -> None:
            try:
                self._handle_connection(conn)
            finally:
                with self._state_lock:
                    self._workers.discard(threading.current_thread())

        worker = threading.Thread(target=run, name="desktop-rpc-conn", daemon=True)
        with self._state_lock:
            self._workers.add(worker)
        worker.start()

    def _record_disconnect(
        self,
        reason: str,
        peer: PeerCredentials | None,
        detail: str,
        *,
        session_id: str | None = None,
    ) -> None:
        self.log.add(reason, peer, detail)
        if self._on_disconnect is not None and self.log.records:
            try:
                self._on_disconnect(self.log.records[-1], session_id)
            except Exception:
                pass

    def _notify_close(self, session_id: str, reason: str) -> None:
        if self._on_close is not None:
            try:
                self._on_close(session_id, reason)
            except Exception:
                pass

    def drop_session(self, session_id: str, *, reason: str = "revoked") -> None:
        """Drop a session and its capability token immediately."""
        with self._state_lock:
            session = self._sessions.pop(session_id, None)
            if session is not None:
                self._by_token.pop(session.token, None)
        if session is not None:
            self._notify_close(session.session_id, reason)

    def _speak(self, conn: socket.socket) -> None:
        conn.settimeout(TIMEOUT_S["session.open"])
        try:
            peer = self._credentials(conn)
        except Exception as exc:
            self._record_disconnect("peer_mismatch", None, exc.__class__.__name__)
            _reject_peer(conn)
            return
        self.last_peer = peer
        if peer.uid != self.expected_uid:
            self._record_disconnect("peer_mismatch", peer, "uid")
            _reject_peer(conn)
            return
        try:
            magic, version, _status = read_handshake(conn)
        except (OSError, EOFError, struct.error):
            self._record_disconnect("bad_request", peer, "handshake")
            return
        if magic != MAGIC or version != PROTOCOL_VERSION:
            self._record_disconnect("version_mismatch", peer, "handshake")
            _send_handshake(conn, STATUS_VERSION)
            return
        _send_handshake(conn, STATUS_OK)
        try:
            payload = read_frame(conn)
        except FrameTooLarge:
            self._record_disconnect("frame_too_large", peer, "length")
            _send_response(conn, Response("frame_too_large", "frame too large", {}, "", ""))
            return
        except (OSError, EOFError, struct.error):
            self._record_disconnect("bad_request", peer, "frame")
            return
        try:
            decoded = loads(payload)
            request = parse_request(decoded)
        except ContractError as exc:
            # Never trust an unauthenticated caller-supplied session_id on parse failure.
            self._record_disconnect(exc.code, peer, exc.message, session_id=None)
            _send_response(conn, Response(exc.code, exc.message, {}, "", ""))
            return
        response = self._dispatch(request, peer)
        if response is not None:
            _send_response(conn, response)

    def _authenticated_session_id(self, request: Request, peer: PeerCredentials) -> str | None:
        """Return ``session_id`` ONLY when the caller proved ownership via its valid capability token."""
        if request.session_id is None or request.capability is None:
            return None
        with self._state_lock:
            owner = self._by_token.get(request.capability)
            session = self._sessions.get(request.session_id)
        if (
            session is None
            or owner != request.session_id
            or peer.uid != session.uid
            or len(session.token) != len(request.capability)
            or not hmac.compare_digest(session.token, request.capability)
        ):
            return None
        return session.session_id

    def _dispatch(self, request: Request, peer: PeerCredentials) -> Response | None:
        if not self._take_nonce(request.nonce):
            auth_sid = self._authenticated_session_id(request, peer)
            self._record_disconnect("nonce_replay", peer, request.kind, session_id=auth_sid)
            return Response("nonce_replay", "nonce replayed", {}, request.nonce, request.kind)
        if request.kind == "session.open":
            return self._open(request, peer)
        session, failure = self._authorized(request, peer)
        if failure is not None:
            return failure
        assert session is not None
        try:
            code, body = self._handler(request.kind, request.body, session.session_id)
        except Exception as exc:
            self._record_disconnect("bad_request", peer, exc.__class__.__name__, session_id=session.session_id)
            return Response("bad_request", "handler failed", {}, request.nonce, request.kind)
        if not isinstance(code, str) or not isinstance(body, dict) or not _driver_code(code):
            # The driver cannot emit transport failures such as nonce replay.
            self._record_disconnect("bad_request", peer, "handler result", session_id=session.session_id)
            return Response("bad_request", "handler result", {}, request.nonce, request.kind)
        if request.kind == "stop" and code == "ok":
            self._drop(session, reason="stop")
        try:
            dumps({"body": body})
        except ContractError:
            self._record_disconnect("bad_request", peer, "handler body", session_id=session.session_id)
            return Response("bad_request", "handler body", {}, request.nonce, request.kind)
        return Response(code, "", dict(body), request.nonce, request.kind)

    def _open(self, request: Request, peer: PeerCredentials) -> Response:
        session_id = uuid.uuid4().hex
        if self._on_open is not None:
            try:
                hook_result = self._on_open(session_id, peer)
            except Exception as exc:
                self._record_disconnect("bad_request", peer, exc.__class__.__name__)
                return Response("bad_request", "session.open failed", {}, request.nonce, request.kind)
            if hook_result is not None:
                code, extra_body = hook_result
                if code != "ok":
                    if not _driver_code(code):
                        return Response("bad_request", "session.open result", {}, request.nonce, request.kind)
                    return Response(code, "", dict(extra_body), request.nonce, request.kind)
        token = secrets.token_urlsafe(32)
        session = _Session(session_id, token, peer.uid, self._clock() + self.ttl_s)
        with self._state_lock:
            self._sessions[session_id] = session
            self._by_token[token] = session_id
        body = {"session_id": session_id, "capability": token, "expires_in_ms": int(self.ttl_s * 1000)}
        return Response("ok", "", body, request.nonce, request.kind)

    def _authorized(self, request: Request, peer: PeerCredentials) -> tuple[_Session | None, Response | None]:
        assert request.session_id is not None and request.capability is not None
        with self._state_lock:
            owner = self._by_token.get(request.capability)
            session = self._sessions.get(request.session_id)
        if owner is not None and owner != request.session_id:
            self._record_disconnect("cross_session", peer, "capability", session_id=owner)
            return None, Response("cross_session", "capability does not cross sessions", {}, request.nonce, request.kind)
        if (session is None or owner is None or len(session.token) != len(request.capability)
                or not hmac.compare_digest(session.token, request.capability)):
            # Unauthenticated capability failure: never revoke the claimed session_id.
            self._record_disconnect("forbidden", peer, "capability", session_id=None)
            return None, Response("forbidden", "capability rejected", {}, request.nonce, request.kind)
        if self._clock() >= session.expires:
            self._drop(session, reason="capability_expired")
            self._record_disconnect("capability_expired", peer, "ttl", session_id=session.session_id)
            return None, Response("capability_expired", "capability expired", {}, request.nonce, request.kind)
        if peer.uid != session.uid:
            self._record_disconnect("peer_mismatch", peer, "session uid", session_id=None)
            return None, Response("peer_mismatch", "peer uid mismatch", {}, request.nonce, request.kind)
        return session, None

    def _take_nonce(self, nonce: str) -> bool:
        with self._state_lock:
            now = self._clock()
            stale = [key for key, until in self._nonces.items() if until <= now]
            for key in stale:
                del self._nonces[key]
            if nonce in self._nonces:
                return False
            self._nonces[nonce] = now + self.ttl_s
            return True

    def _drop(self, session: _Session, *, reason: str = "dropped") -> None:
        with self._state_lock:
            removed = self._sessions.pop(session.session_id, None)
            self._by_token.pop(session.token, None)
        if removed is not None:
            self._notify_close(session.session_id, reason)

    def _unlink_if_bound(self) -> None:
        if not self._bound:
            return
        self._bound = False
        if self.path.exists():
            self.path.unlink()


def _monotonic() -> float:
    import time
    return time.monotonic()


def _reject_peer(conn: socket.socket) -> None:
    """Answer a rejected peer, then let the caller close.

    The client has already written its handshake. Closing while those bytes
    are still unread resets the connection, and the status is lost.
    """
    _discard_handshake(conn)
    _send_handshake(conn, STATUS_PEER)


def _discard_handshake(conn: socket.socket) -> None:
    try:
        read_handshake(conn)
    except (OSError, EOFError, struct.error):
        return


def _send_handshake(sock: socket.socket, status: int) -> None:
    try:
        write_handshake(sock, status)
    except OSError:
        return


def _send_response(sock: socket.socket, response: Response) -> None:
    try:
        encoded = dumps({
            "v": PROTOCOL_VERSION,
            "kind": response.kind,
            "nonce": response.nonce,
            "code": response.code,
            "message": response.message,
            "body": dict(response.body),
        })
        # parse so a programming error cannot put a claim or a bad code on the wire
        parse_response(loads(encoded))
        write_frame(sock, encoded)
    except (OSError, ContractError):
        return


def _read_exact(sock: socket.socket, size: int) -> bytes:
    parts = []
    got = 0
    while got < size:
        try:
            chunk = sock.recv(size - got)
        except TimeoutError as exc:
            raise TimeoutError from exc
        if not chunk:
            raise EOFError
        parts.append(chunk)
        got += len(chunk)
    return b"".join(parts)


def _no_sigpipe(sock: socket.socket) -> None:
    if hasattr(socket, "SO_NOSIGPIPE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_NOSIGPIPE, 1)


def _darwin_peer(sock: socket.socket) -> PeerCredentials:
    import ctypes
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    libc.getpeereid.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_uint32)]
    libc.getpeereid.restype = ctypes.c_int
    uid = ctypes.c_uint32()
    gid = ctypes.c_uint32()
    if libc.getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
        raise TransportError("peer uid unavailable")
    level = getattr(socket, "SOL_LOCAL", 0)
    raw = sock.getsockopt(level, 0x002, 4)  # LOCAL_PEERPID
    pid = struct.unpack("@i", raw)[0] if isinstance(raw, (bytes, bytearray)) else int(raw)
    return PeerCredentials(uid=int(uid.value), gid=int(gid.value), pid=pid)


_DRIVER_CODES = frozenset({
    "ok",
    "forbidden",
    "no_effect",
    "browser_app",
    "audit_unavailable",
    "desktop_unavailable",
    "bad_request",
    "dangerous_shortcut",
})


def _driver_code(code: str) -> bool:
    return code in _DRIVER_CODES or is_in_use(code)


def _linux_peer(sock: socket.socket) -> PeerCredentials:
    raw = sock.getsockopt(socket.SOL_SOCKET, 17, 12)  # SO_PEERCRED, struct ucred
    pid, uid, gid = struct.unpack("@iII", raw)
    return PeerCredentials(uid=uid, gid=gid, pid=pid)
