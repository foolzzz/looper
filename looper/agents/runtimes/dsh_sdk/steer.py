"""Steering a running turn on the DSH ``sdk`` path: a mailbox per session behind a pull-only loopback endpoint.

The model's process holds one token per session. It sits in the session's 0600 patch file under the session root,
which the model's shell can read (it runs as the operator). With it the Looper-shipped steer plugin can do exactly
two things: fetch the messages Looper queued for that one session, and name message ids it could not apply and hands
back. It cannot enqueue: ``SteerMailbox.offer`` is called only by the run's own host object (``SdkRun.send``), which
the operator or Worker path reaches, and the endpoint has no route that takes text. A leaked token therefore reaches
only this session's pull and return: it can delay or swallow this session's own steer messages (a returned message
is kept for the Planner), never enqueue and never touch another session.

Delivery is confirmed by Looper alone, when it sees the message it queued as a ``user/message`` session event with the
``looper-steer`` source; until then it is offered again after ``RESEND_AFTER_S`` (the plugin skips ids it applied).
The source mark is for audit and for that confirmation; it is not what separates the text from the user's in the
model's context.
"""

from __future__ import annotations

import enum
import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

TOKEN_PREFIX = "lst_"
SOURCE_KIND = "looper-steer"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
RESEND_AFTER_S = 5.0
MAX_BODY_BYTES = 8192
MAX_IDS = 64
STEER_PATH = "/api/agent/v1/steer"
RETURN_PATH = "/api/agent/v1/steer/return"


class State(enum.Enum):
    QUEUED = "queued"
    PULLED = "pulled"
    APPLIED = "applied"
    RETURNED = "returned"


@dataclass
class _Entry:
    text: str
    state: State = State.QUEUED
    pulled_at: float = 0.0


@dataclass
class SteerMailbox:
    """The steer messages of one session. Thread safe: the host's event loop, the process's reader thread and the
    endpoint's handler all touch it."""

    session_id: str
    token: str = field(default_factory=lambda: TOKEN_PREFIX + secrets.token_urlsafe(24), repr=False)
    clock: Callable[[], float] = time.monotonic
    resend_after_s: float = RESEND_AFTER_S
    on_returned: Callable[[str, str], None] | None = None  # (message_id, text): the plugin could not apply it
    _entries: dict[str, _Entry] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _closed: bool = False

    def offer(self, message_id: str, text: str) -> bool:
        """Queue a message. Host side only; False for a closed mailbox, an empty text or a repeated id."""
        if not message_id or not text.strip():
            return False
        with self._lock:
            if self._closed or message_id in self._entries:
                return False
            self._entries[message_id] = _Entry(text)
            return True

    def pull(self) -> list[dict[str, str]]:
        """What the plugin should apply now: queued messages, and pulled ones nobody confirmed for the resend delay."""
        now = self.clock()
        with self._lock:
            if self._closed:
                return []
            out = []
            for message_id, entry in self._entries.items():
                due = entry.state is State.QUEUED or (
                    entry.state is State.PULLED and now - entry.pulled_at >= self.resend_after_s)
                if due:
                    entry.state, entry.pulled_at = State.PULLED, now
                    out.append({"id": message_id, "text": entry.text})
            return out

    def confirm(self, message_id: str) -> bool:
        """Looper saw the marked message in the session's events. True the first time only."""
        with self._lock:
            entry = self._entries.get(message_id)
            if entry is None or entry.state in (State.APPLIED, State.RETURNED):
                return False
            entry.state = State.APPLIED
            return True

    def hand_back(self, ids: list[str]) -> list[str]:
        """The plugin names ids it pulled but could not apply (no turn was running). Only ids still waiting count."""
        returned: list[tuple[str, str]] = []
        with self._lock:
            for message_id in ids:
                entry = self._entries.get(message_id)
                if entry is not None and entry.state in (State.QUEUED, State.PULLED):
                    entry.state = State.RETURNED
                    returned.append((message_id, entry.text))
        for message_id, text in returned:
            if self.on_returned is not None:
                self.on_returned(message_id, text)
        return [message_id for message_id, _ in returned]

    def unconfirmed(self) -> list[tuple[str, str]]:
        with self._lock:
            return [(i, e.text) for i, e in self._entries.items() if e.state in (State.QUEUED, State.PULLED)]

    def state(self, message_id: str) -> State | None:
        with self._lock:
            entry = self._entries.get(message_id)
            return entry.state if entry else None

    def close(self) -> None:
        with self._lock:
            self._closed = True


class SteerService:
    """The tokens of the live sessions and the endpoint's logic (the HTTP server only routes to ``handle``)."""

    def __init__(self) -> None:
        self.url: str | None = None  # the loopback address of the API server, set once it listens
        self._mailboxes: dict[str, SteerMailbox] = {}
        self._lock = threading.Lock()

    @property
    def ready(self) -> bool:
        return self.url is not None

    def listen(self, url: str) -> bool:
        """Record the API server's address; a non-loopback one leaves steering off (the plugin pulls from loopback
        only, and a token must not travel further)."""
        parsed = urlsplit(url)
        if parsed.scheme != "http" or parsed.hostname not in LOOPBACK_HOSTS:
            self.url = None
            return False
        self.url = url
        return True

    def open(self, session_id: str, **kwargs: Any) -> SteerMailbox:
        mailbox = SteerMailbox(session_id, **kwargs)
        with self._lock:
            self._mailboxes[mailbox.token] = mailbox
        return mailbox

    def close(self, mailbox: SteerMailbox) -> None:
        mailbox.close()
        with self._lock:
            self._mailboxes.pop(mailbox.token, None)

    def claims(self, authorization: str | None) -> bool:
        """Whether the header carries a steer token (live or not): such a call never reaches another token's handler."""
        return _bearer(authorization).startswith(TOKEN_PREFIX)

    def _find(self, authorization: str | None) -> SteerMailbox | None:
        presented = _bearer(authorization)
        with self._lock:
            mailboxes = list(self._mailboxes.items())
        found = None
        for token, mailbox in mailboxes:  # every token is compared, so the time does not tell which one matched
            if hmac.compare_digest(token.encode(), presented.encode()):
                found = mailbox
        return found

    def handle(self, method: str, path: str, authorization: str | None, body: bytes) -> tuple[int, dict[str, Any]]:
        """``GET /api/agent/v1/steer`` pulls; ``POST /api/agent/v1/steer/return`` hands ids back. Nothing else exists:
        in particular no route takes message text."""
        mailbox = self._find(authorization)
        if mailbox is None:
            return 401, {"error": "this steer token no longer works: its session ended"}
        if method == "GET" and path == STEER_PATH:
            return 200, {"messages": mailbox.pull()}
        if method == "POST" and path == RETURN_PATH:
            if len(body) > MAX_BODY_BYTES:
                return 413, {"error": "body too large"}
            try:
                payload = json.loads(body.decode("utf-8")) if body.strip() else None
            except (ValueError, UnicodeDecodeError):
                payload = None
            ids = payload.get("ids") if isinstance(payload, Mapping) else None
            if (not isinstance(ids, list) or len(ids) > MAX_IDS
                    or not all(isinstance(i, str) and 0 < len(i) <= 128 for i in ids)):
                return 400, {"error": "ids must be a list of message ids"}
            return 200, {"returned": mailbox.hand_back(ids)}
        return 404, {"error": f"no {method} {path}"}


def loopback_bind(host: str) -> bool:
    """Whether the API server listens on loopback only. On a wider bind (every address, a LAN address) steering stays
    off: the token endpoint would be reachable from other machines, and the token is only as private as the model's
    process."""
    return host in LOOPBACK_HOSTS


def listen_for_bind(host: str, url: str) -> bool:
    """Start the process's steer service on ``url`` when it exists and the server's bind ``host`` is loopback only.
    Returns whether it is listening; on any wider bind nothing is started and steering stays off."""
    service = current()
    return service is not None and loopback_bind(host) and service.listen(url)


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        return ""
    return authorization[7:].strip()


_service: SteerService | None = None


def current() -> SteerService | None:
    """The process's steer service; None unless the sdk Worker path was enabled (nothing is routed then)."""
    return _service


def enable() -> SteerService:
    global _service
    _service = _service or SteerService()
    return _service


def disable() -> None:
    global _service
    _service = None
