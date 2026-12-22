"""Which Manager session a conversation runs in, and what that means for a group chat's turns.

By default every conversation of a Manager shares ``main`` (``tiers.manager_session``): a group chat's turn runs
in the context of the operator's own conversation. With ``manager.session_routing.enabled`` on,
the default Manager gives each Lark or Telegram group and each other allowed sender's direct chat a session of its
own (``session_key_for``), run in parallel with the others, at most ``manager.sessions.max_resident`` of them
resident at once. Scenario Managers opt in independently with ``session_routing=per_chat`` in their definition;
only their groups are routed, and their other turns keep main.

A feature that must not reach a group through the shared context (what the operator said elsewhere, the operator's
notes) checks ``group_isolation`` and stays off in group turns until it reports ``GroupIsolation.ISOLATED``.

The global settings are kept in memory: ``load`` reads them at startup (from ``chat_settings.load``) and an update
applies them at once. Scenario definitions are applied at startup and by the fleet's change listener.
Until loaded, routing is off.

An API client's messages are the exception: they never share ``main``, switch or no switch. The default Manager gives
each client a session of its own (``client_key``) that holds only that client's chats, with an explicit short list of
task-control tools (``session_visibility.CLIENT_ALLOWLIST``). Its resident process counts toward ``max_resident`` like
a routed session's and stops when idle: with the switch off right after its turns, on when another session needs the
slot.
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .message import is_lark
from .operator_identity import is_operator

ROUTING_KEY = "manager.session_routing.enabled"
DEFAULT_ROUTING_ENABLED = False
CLIENT_CHANNEL = "api"  # the channel part of a client session's key: client:api:<client id>
OPERATOR_CHANNEL = "web"  # the channel part of an operator session's key: operator:web:op-<32 hex>
OPERATOR_THREAD = re.compile(r"op-[0-9a-f]{32}")  # never produced by the web ("session-...") or API clients ("cli-...")
WORKSPACE_THREAD = re.compile(r"ws-[0-9a-f]{32}")  # first-class workspace Bot session: workspace:web:ws-<32 hex>
TASK_THREAD = re.compile(r"(?!\.\.?$)[A-Za-z0-9][A-Za-z0-9._-]{0,95}")  # per-task coordinator session key: task:web:<task_id>
MAX_RESIDENT_KEY = "manager.sessions.max_resident"
DEFAULT_MAX_RESIDENT = 2  # RFC 4.2: a resident session costs about 240-310 MB; resuming on demand is 1-2 s slower
MAX_RESIDENT_RANGE = (1, 16)
MAX_RESIDENT_TOTAL_KEY = "manager.sessions.max_resident_total"
DEFAULT_MAX_RESIDENT_TOTAL = 6
MAX_RESIDENT_TOTAL_RANGE = (1, 32)
IDLE_RECLAIM_KEY = "manager.sessions.idle_reclaim_seconds"
DEFAULT_IDLE_RECLAIM_SECONDS = 1800

PROFILE_KEY = "manager.profile.enabled"  # the operator profile's switch (``operator_profile.ENABLED_KEY``)
PROFILE_HELD_KEY = "manager.profile.main_session_holds"  # main's current session was given the profile ("true")

_routing_enabled = DEFAULT_ROUTING_ENABLED
_profile_isolation = False
_main_holds_profile = False
_max_resident = DEFAULT_MAX_RESIDENT
_max_resident_total = DEFAULT_MAX_RESIDENT_TOTAL
_idle_reclaim_seconds = DEFAULT_IDLE_RECLAIM_SECONDS
_scenario_routing: dict[str, str] = {}
logger = logging.getLogger(__name__)


class GroupIsolation(str, Enum):
    """How far a group chat's (or another sender's direct chat's) turns are kept apart from the operator's own
    conversation."""

    SHARED = "shared"  # they run in the operator's session, with everything it holds
    ISOLATED = "isolated"  # they run in a session of their own that holds only their own chat


class SessionKind(str, Enum):
    MAIN = "main"  # the dashboard chat and the operator's own direct chats
    CLIENT = "client"  # one API client's chats with the default Manager (``client_key``)
    GROUP = "group"  # one Lark or Telegram group chat (its topics included)
    DM = "dm"  # the direct chat of another allowed sender
    OPERATOR = "operator"  # a named dashboard session of the default Manager's operator, bound 1:1 to one dashboard thread
    TASK = "task"  # a per-task coordinator session of a Digital Employee (``task:web:<task_id>``)
    WORKSPACE = "workspace"  # a first-class Bot workspace session (``workspace:web:ws-<32 hex>``)


@dataclass(frozen=True)
class SessionKey:
    """A Manager session's key: ``main``, or a group's or another sender's direct chat on one bot."""

    kind: SessionKind
    channel_id: str | None = None
    chat: str | None = None
    scope_fingerprint: str | None = None

    def __post_init__(self) -> None:
        if (self.kind is SessionKind.MAIN) != (self.channel_id is None and self.chat is None) \
                or (self.kind is not SessionKind.MAIN and not (self.channel_id and self.chat)):
            raise ValueError(f"a {self.kind.value} session key needs {'no' if self.kind is SessionKind.MAIN else 'a'}"
                             " channel and chat")
        if self.kind is SessionKind.CLIENT and self.channel_id != CLIENT_CHANNEL:
            raise ValueError(f"a client session key names the {CLIENT_CHANNEL!r} channel")
        if self.kind is SessionKind.OPERATOR and (self.channel_id != OPERATOR_CHANNEL or not isinstance(self.chat, str)
                                                  or OPERATOR_THREAD.fullmatch(self.chat) is None):
            raise ValueError("an operator session key names the 'web' channel and an op-<32 hex> thread")
        if self.kind is SessionKind.TASK and (self.channel_id != OPERATOR_CHANNEL or not isinstance(self.chat, str)
                                              or TASK_THREAD.fullmatch(self.chat) is None):
            raise ValueError("a task session key names the 'web' channel and a valid task id")
        if self.kind is SessionKind.WORKSPACE and (self.channel_id != OPERATOR_CHANNEL or not isinstance(self.chat, str)
                                                   or WORKSPACE_THREAD.fullmatch(self.chat) is None):
            raise ValueError("a workspace session key names the 'web' channel and a ws-<32 hex> thread")
        if self.scope_fingerprint is not None and (self.kind is not SessionKind.GROUP
                or not isinstance(self.scope_fingerprint, str)
                or re.fullmatch(r"[0-9a-f]{16}", self.scope_fingerprint) is None):
            raise ValueError("a scope fingerprint needs a group key and 16 lowercase hexadecimal characters")

    @property
    def text(self) -> str:
        text = SessionKind.MAIN.value if self.kind is SessionKind.MAIN else f"{self.kind.value}:{self.channel_id}:{self.chat}"
        return text if self.scope_fingerprint is None else f"{text}~{self.scope_fingerprint}"


MAIN_KEY = SessionKey(SessionKind.MAIN)

_FINGERPRINT = re.compile(r"~[0-9a-f]{16}$")


def parse_key_text(text: str) -> SessionKey:
    """The ``SessionKey`` whose ``text`` is ``text`` (the inverse of ``SessionKey.text``), for code that holds only the
    text of a session's key (its stored row, the tool server's per-session tables). Any text that is not exactly one
    key's text raises ValueError, so a capability decision never rests on a string that is not a key."""
    if not isinstance(text, str):
        raise ValueError("a session key is text")
    if text == SessionKind.MAIN.value:
        return MAIN_KEY
    base, fingerprint = text, None
    if (found := _FINGERPRINT.search(text)) is not None:
        base, fingerprint = text[:found.start()], found.group()[1:]
    kind_text, _, rest = base.partition(":")
    if kind_text == SessionKind.OPERATOR.value:
        raise ValueError("an operator session key is never parsed from text")
    if kind_text == SessionKind.TASK.value:
        raise ValueError("a task session key is never parsed from text")
    if kind_text == SessionKind.WORKSPACE.value:
        raise ValueError("a workspace session key is never parsed from text")
    channel, separator, chat = rest.partition(":")
    try:
        key = SessionKey(SessionKind(kind_text), channel or None, chat if separator else None, fingerprint)
    except ValueError as exc:
        raise ValueError(f"not a session key: {exc}") from None
    if key.text != text:
        raise ValueError("not a session key")
    return key


def client_key(client_id: str) -> SessionKey:
    """A Manager's session of the API client ``client_id`` (each Manager keeps its own sessions)."""
    return SessionKey(SessionKind.CLIENT, CLIENT_CHANNEL, client_id)


def new_operator_thread_id() -> str:
    """A fresh thread id for an operator session (server-generated, never chosen by a sender)."""
    return "op-" + uuid.uuid4().hex


def operator_key(thread_id: str) -> SessionKey:
    """The default Manager's operator session on dashboard thread ``thread_id`` (``op-<32 hex>``)."""
    return SessionKey(SessionKind.OPERATOR, OPERATOR_CHANNEL, thread_id)


def task_key(task_id: str) -> SessionKey:
    """A Digital Employee's per-task coordinator session (``task:web:<task_id>``)."""
    return SessionKey(SessionKind.TASK, OPERATOR_CHANNEL, task_id)


def new_workspace_thread_id() -> str:
    """A fresh server-generated thread id for a workspace Bot session (``ws-<32 hex>``)."""
    return "ws-" + uuid.uuid4().hex


def workspace_key(session_id: str) -> SessionKey:
    """A Bot's first-class workspace session (``workspace:web:ws-<32 hex>``)."""
    return SessionKey(SessionKind.WORKSPACE, OPERATOR_CHANNEL, session_id)


FULL_CAPABILITY_KINDS = frozenset({SessionKind.MAIN, SessionKind.OPERATOR, SessionKind.TASK, SessionKind.WORKSPACE})


def full_capability(key: SessionKey) -> bool:
    """Whether ``key`` is the operator's own conversation with the default Manager (``main`` or an operator session):
    its own saved session, profile, persona, work directory and shell sandbox, and the Manager's full tool set. An
    operator group session is not (``operator_group``). Decided by the key's kind, never by its text."""
    return key.kind in FULL_CAPABILITY_KINDS


def operator_group(key: SessionKey) -> bool:
    """Whether ``key`` is the operator's own turns in one group chat (a group key with a scope fingerprint). It keeps
    the non-main work directory, no shell sandbox and the persona name; it gets full tools only through
    ``session_visibility.for_session``."""
    return key.kind is SessionKind.GROUP and key.scope_fingerprint is not None


def always_routed(key: SessionKey) -> bool:
    """Whether ``key``'s session runs apart from main whatever the routing switch says: an API client's, an operator's named session, a workspace Bot session, or a per-task coordinator session."""
    return key.kind in (SessionKind.CLIENT, SessionKind.OPERATOR, SessionKind.TASK, SessionKind.WORKSPACE)


def session_key_for(origin: Mapping[str, Any], *, client_id: str | None, operator_id: str | None) -> SessionKey:
    """The session a message from ``origin`` (``tiers.manager._message_origin``: its channel, bot, chat, sender and
    whether the chat is a group) runs in. An API client's message is its client's own session. The dashboard chat and
    the operator's own direct chats are ``main``; so is any direct chat of a bot with no ``operator_id``, which cannot
    tell the operator apart (RFC 5.3.1). A group is ``group``; another sender's direct chat is ``dm``."""
    channel, channel_id, chat = origin.get("channel"), origin.get("channel_id"), origin.get("chat")
    if client_id and channel == "web":
        return client_key(client_id)
    if not (is_lark(channel) or channel == "telegram") or not channel_id or not chat:
        return MAIN_KEY
    if origin.get("group"):
        return SessionKey(SessionKind.GROUP, channel_id, chat)
    if operator_id is None or is_operator(channel=channel, group=False, sender=origin.get("sender"),
                                          client_id=client_id, operator_id=operator_id):
        return MAIN_KEY
    return SessionKey(SessionKind.DM, channel_id, chat)


def resident_label(manager_id: str, key: SessionKey) -> str:
    """The label of a session's resident runtime (its logs, its session directory): the Manager's id for ``main``,
    as before routing; the Manager's id, the kind and a digest of the key for the others."""
    if key.kind is SessionKind.MAIN:
        return manager_id
    return f"{manager_id}.{key.kind.value}.{key_digest(key.text)}"


def key_digest(text: str) -> str:
    """A session key's short digest, for the names of what each session keeps apart (its binding file, its label)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def session_digest(manager_id: str, key: str) -> str:
    """Keep the default Manager's paths stable; other Managers must not share its runtime files."""
    from .managers_api import DEFAULT_MANAGER_ID

    return key_digest(key if manager_id == DEFAULT_MANAGER_ID else f"{manager_id}:{key}")


def routing_enabled() -> bool:
    return _routing_enabled


def set_routing_enabled(value: bool) -> None:
    """Apply a value in memory only (``load`` and ``chat_settings.update`` store it; tests use this directly)."""
    global _routing_enabled
    _routing_enabled = value


def max_resident() -> int:
    return _max_resident


def set_max_resident(value: int) -> None:
    """Apply a value in memory only (``load`` and ``chat_settings.update`` store it; tests use this directly)."""
    global _max_resident
    _max_resident = checked_max_resident(value)


def checked_max_resident(value: Any) -> int:
    low, high = MAX_RESIDENT_RANGE
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"max_resident must be an integer from {low} to {high}")
    return value


def max_resident_total() -> int:
    return _max_resident_total


def checked_max_resident_total(value: Any) -> int:
    low, high = MAX_RESIDENT_TOTAL_RANGE
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"max_resident_total must be an integer from {low} to {high}")
    return value


def set_max_resident_total(value: int) -> None:
    """Apply the machine cap in memory; resident_limits.update stores it first."""
    global _max_resident_total
    _max_resident_total = checked_max_resident_total(value)


def idle_reclaim_seconds() -> int:
    return _idle_reclaim_seconds


def checked_idle_reclaim_seconds(value: Any) -> int:
    if type(value) is not int or not (value == 0 or 60 <= value <= 86400):
        raise ValueError("idle_reclaim_seconds must be an integer: 0 (off), or 60 to 86400 seconds")
    return value


def set_idle_reclaim_seconds(value: int) -> None:
    """Apply the idle timeout in memory; resident_limits.update stores it first."""
    global _idle_reclaim_seconds
    _idle_reclaim_seconds = checked_idle_reclaim_seconds(value)


def profile_isolation() -> bool:
    return _profile_isolation


def set_profile_isolation(value: bool) -> None:
    """Apply the operator profile's switch in memory (``chat_settings.load`` and ``operator_profile.update_enabled``
    store and read it; tests use this directly)."""
    global _profile_isolation
    _profile_isolation = bool(value)


def main_holds_profile() -> bool:
    return _main_holds_profile


def set_main_holds_profile(value: bool) -> None:
    """Apply, in memory, whether main's current session was given the profile (``operator_profile.mark_main_holds``
    and ``clear_main_holds`` store it first; ``apply_stored`` reads it but never lowers it)."""
    global _main_holds_profile
    _main_holds_profile = bool(value)


class IsolationReason(str, Enum):
    ROUTING = "routing"  # the routing switch (or a scenario Manager's definition)
    PROFILE_ON = "profile_on"  # the operator profile is on
    MAIN_HOLDS_PROFILE = "main_holds_profile"  # the profile is off, but main's current session still holds it


def profile_reason(manager_id: str) -> IsolationReason | None:
    """The operator profile's own reason to keep the default Manager's group turns out of main, routing aside."""
    from .managers_api import DEFAULT_MANAGER_ID

    if manager_id == DEFAULT_MANAGER_ID:
        if _profile_isolation:
            return IsolationReason.PROFILE_ON
        if _main_holds_profile:
            return IsolationReason.MAIN_HOLDS_PROFILE
    return None


def isolation_reason(manager_id: str) -> IsolationReason | None:
    """Why ``manager_id``'s group turns are kept out of main now; None when they are not."""
    return IsolationReason.ROUTING if routes(manager_id) else profile_reason(manager_id)


class RestrictionReason(str, Enum):
    """Why a non-main Manager session runs with platform tools only, and so why a runtime that cannot provide that
    mode is refused. Derived from typed state (the session key's kind and ``isolation_reason``), never message text."""

    API_CLIENT = "api_client"  # an API client's own session, isolated whether routing is on or off
    SESSION_ROUTING = "session_routing"  # the routing switch, or a per_chat scenario Manager, gave this chat its own session
    OPERATOR_PROFILE = "operator_profile"  # the operator profile (on, or still held by main) keeps group turns out of main


def restricted_session_reason(manager_id: str, key: SessionKey) -> RestrictionReason | None:
    """The typed cause of a non-main session's platform-tools restriction; None for ``main``. It reads the session
    key's kind and the current isolation reason only, so it never names routing while routing is off."""
    if key.kind is SessionKind.CLIENT:
        return RestrictionReason.API_CLIENT
    if full_capability(key):
        return None
    reason = isolation_reason(manager_id)
    if reason is IsolationReason.ROUTING:
        return RestrictionReason.SESSION_ROUTING
    if reason is not None:  # PROFILE_ON or MAIN_HOLDS_PROFILE: the operator profile's group isolation
        return RestrictionReason.OPERATOR_PROFILE
    return None


def operator_group_sessions(manager_id: str) -> bool:
    """Whether the default Manager's operator profile is in main (on, or still in its current session), so main must
    not speak in groups: the operator's own group turns then run in an operator group session of their own and every
    other sender's in the routed group session. Only group turns: direct chats follow ``routes``."""
    return profile_reason(manager_id) is not None


def routes(manager_id: str) -> bool:
    """The real routing decision: the default Manager's global switch, or a scenario Manager's independent typed
    definition setting. The operator profile does not change it (see ``group_isolation``)."""
    from .managers_api import DEFAULT_MANAGER_ID  # here: the Managers' definitions import the chat settings

    if manager_id == DEFAULT_MANAGER_ID:
        return _routing_enabled
    return _scenario_routing.get(manager_id) in ("per_chat", "scoped")


def scoped(manager_id: str) -> bool:
    """Only a scenario Manager can opt into fingerprinted scope sessions."""
    from .managers_api import DEFAULT_MANAGER_ID

    return manager_id != DEFAULT_MANAGER_ID and _scenario_routing.get(manager_id) == "scoped"


def set_scenario_routing(manager_id: str, value: str) -> None:
    """Apply a definition at startup or after the fleet reads a committed change."""
    from .managers_api import DEFAULT_MANAGER_ID, ScenarioSessionRouting

    mode = ScenarioSessionRouting(value)
    if manager_id != DEFAULT_MANAGER_ID:
        if mode is ScenarioSessionRouting.OFF:
            _scenario_routing.pop(manager_id, None)
        else:
            _scenario_routing[manager_id] = mode.value


def apply_stored(stored: Mapping[str, str]) -> None:
    """Apply the stored settings (``system_settings`` rows); a missing or bad value is the default."""
    set_routing_enabled(stored.get(ROUTING_KEY) == "true")
    set_profile_isolation(stored.get(PROFILE_KEY) == "true")
    # A reload never lowers the held flag: it may exist only in memory (its write failed). Only /new clears it.
    set_main_holds_profile(stored.get(PROFILE_HELD_KEY) == "true" or _main_holds_profile)
    try:
        set_max_resident(int(stored.get(MAX_RESIDENT_KEY, DEFAULT_MAX_RESIDENT)))
    except ValueError:
        set_max_resident(DEFAULT_MAX_RESIDENT)
    for key, default, setter in (
        (MAX_RESIDENT_TOTAL_KEY, DEFAULT_MAX_RESIDENT_TOTAL, set_max_resident_total),
        (IDLE_RECLAIM_KEY, DEFAULT_IDLE_RECLAIM_SECONDS, set_idle_reclaim_seconds),
    ):
        try:
            setter(int(stored.get(key, default)))
        except (TypeError, ValueError):
            logger.warning("Invalid stored %s; using default %s", key, default)
            setter(default)


def group_isolation(manager_id: str) -> GroupIsolation:
    """How the group turns of Manager ``manager_id`` are kept apart now: in sessions of their own that start with only
    their own chat (``tiers.group_session``: ``ISOLATED``) while it routes, or while the default Manager's operator
    profile is on or still held by main's current session (``isolation_reason``), else ``SHARED``. Only group turns
    and what depends on them follow it; ``routes`` stays the decision for everything else."""
    return GroupIsolation.ISOLATED if isolation_reason(manager_id) is not None else GroupIsolation.SHARED
