"""The chat's system settings (``system_settings``), edited in Settings → Chat.

``chat.stop_enabled``: whether a reply can be stopped (Esc and the Stop button in the dashboard,
``POST /api/chat/stop``, ``/stop`` on Telegram and Lark). On by default (an explicit stored false turns it off).

``manager.completion_turns``: whether a task's end in a direct chat or the dashboard chat is told by the Manager
in a read-only turn of its own (``dm_only``) instead of the code notice (``dm_only`` is the default, ``off`` the earlier behaviour; manager completion
ledger RFC section 3.7).

``manager.research_order``: whether the default Manager's contract says where to look things up, and in what order,
before it asks the user (``research_order``; on by default, an explicit stored false turns it off).

``manager.metrics.enabled``: operator-only observational metrics, on by default (an explicit stored false turns it off); edited through
``manager_metrics_settings.get`` and ``manager_metrics_settings.update``, separately from client chat settings.

``channels.outbound.enabled``: the operator's shared write gateway and durable channel outbox
(``outbound_enabled``; off by default), configured only through ``outbound_gateway.get/update``.
Lark is wired first; Telegram follows separately.

``manager.shell_sandbox.enabled`` / ``.allowed_domains``: the default Manager's optional shell sandbox, off by
default; its v1 operations are ``manager_shell_sandbox.get`` and ``manager_shell_sandbox.update``.
``manager.delivery_guard.enabled``: operator-only delivery guard configuration, enabled by default (an explicit stored false turns it off).
The Manager reads it: a successful empty reply to a user turn continues the same session, at most twice. Its v1
operations are ``delivery_guard.get`` and ``delivery_guard.update``.

``manager.mid_turn_input.enabled``: whether the default Manager merges eligible operator messages into a
running user turn; disabled by default, configured only through ``mid_turn_input.get/update``.
``manager.mid_turn_input.on_demand``: a separate key; on (with ``enabled`` off) only messages sent with
``delivery=steer`` may join a running turn. Default off; configured only through ``mid_turn_steer.get/update``.

``manager.inbound_coalesce.enabled`` and ``manager.inbound_coalesce.window_ms``: whether rapid consecutive messages
from the same sender in the same chat within a short window (1500 ms default, 100..5000 ms) are combined into one
Manager turn; disabled by default, configured only through ``inbound_coalesce.get/update``.

``ledger.enabled``: whether the ledger records what waits for the user, what was decided and who does what
(on by default, an explicit stored false turns it off). The ledger reads it from the database (``db.ledger.enabled``); this module does not keep a
second copy. Turning it on names the enabled bots that have no operator id.

``delivery.enabled``: whether proactive messages pass the delivery layer (``proactive_delivery``) before they go
out; off by default (proactive delivery RFC section 2). Operator-only, through ``proactive_delivery.get`` and
``proactive_delivery.update``, like the delivery guard.

``morning_brief.enabled``, ``morning_brief.time`` and ``morning_brief.cutoff``: the weekday morning brief
(off by default, 09:15 to 12:00 local).
Operator-only, through ``morning_brief.get`` and ``morning_brief.update``. Not part of the chat settings clients see.

``morning_brief.task_sections``: whether the brief also renders the code-written "anomalies" and "tasks that ended"
sections (off by default). It shares ``morning_brief.get`` / ``morning_brief.update``; while it is off those sections
are neither read nor rendered, so the brief is byte-identical.

``manager.session_routing.enabled`` and ``manager.sessions.max_resident``: whether the default Manager gives each
group and each other sender's direct chat a session of its own, and how many sessions keep a process resident
(``session_routing``; off, and 2). Operator-only. Turning routing on names the enabled bots that have no operator
id: their direct chats stay in the main session. Configured through ``session_routing.get/update``.

Turn context, timezone and reply language have separate operator-only
``turn_context_settings.get/update`` operations; they are not client chat settings.

Stop, completion turns, research order, metrics, delivery guard, outbound writes, turn context, the delivery
layer, session routing and the morning brief are kept in memory: ``load`` reads them at startup and updates
refresh them. Until loaded, stopping a reply, research order, metrics, the delivery guard and turn context are on;
outbound writes, the delivery layer, session routing and the morning brief are off, and the brief's
time is 09:15. Completion turns are ``dm_only``.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import time
from enum import Enum
import math
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import session_routing
from ..db import ledger as db_ledger
from ..db import system_settings as db_settings

STOP_ENABLED_KEY = "chat.stop_enabled"
DEFAULT_STOP_ENABLED = True
COMPLETION_TURNS_KEY = "manager.completion_turns"
RESEARCH_ORDER_KEY = "manager.research_order"
DEFAULT_RESEARCH_ORDER = True
METRICS_ENABLED_KEY = "manager.metrics.enabled"
DEFAULT_METRICS_ENABLED = True
DELIVERY_GUARD_KEY = "manager.delivery_guard.enabled"
SHELL_SANDBOX_KEY = "manager.shell_sandbox.enabled"
SHELL_SANDBOX_DOMAINS_KEY = "manager.shell_sandbox.allowed_domains"
DEFAULT_SHELL_SANDBOX_DOMAINS: tuple[str, ...] = ("*",)
DEFAULT_DELIVERY_GUARD_ENABLED = True
# Whether a runtime must give the task Manager's direct session an OS shell sandbox. Absent means not_required;
# nothing migrates a value in. It never changes Claude Code's launch: that stays sandboxed under both values.
TASK_MANAGER_DIRECT_SANDBOX_KEY = "task_manager.direct_sandbox"
DIRECT_SANDBOX_VALUES = ("required", "not_required")
DEFAULT_TASK_MANAGER_DIRECT_SANDBOX = "not_required"
MID_TURN_INPUT_KEY = "manager.mid_turn_input.enabled"
DEFAULT_MID_TURN_INPUT_ENABLED = False
MID_TURN_ON_DEMAND_KEY = "manager.mid_turn_input.on_demand"
DEFAULT_MID_TURN_ON_DEMAND = False
INBOUND_COALESCE_ENABLED_KEY = "manager.inbound_coalesce.enabled"
DEFAULT_INBOUND_COALESCE_ENABLED = False
INBOUND_COALESCE_WINDOW_MS_KEY = "manager.inbound_coalesce.window_ms"
DEFAULT_INBOUND_COALESCE_WINDOW_MS = 1500
INBOUND_COALESCE_WINDOW_MS_RANGE = (100, 5000)
INBOUND_COALESCE_FIELDS = ("enabled", "window_ms")
OUTBOUND_ENABLED_KEY = "channels.outbound.enabled"
DEFAULT_OUTBOUND_ENABLED = False
OUTBOUND_DEFAULTS = dict(send_qps=5, write_qps=15, edit_interval_seconds=1, max_in_flight=4)
# Rate and edit defaults are conservative platform assumptions, to verify (RFC section 7).
OUTBOUND_FIELDS = ("outbound_enabled", *OUTBOUND_DEFAULTS)
DELIVERY_ENABLED_KEY = "delivery.enabled"
DEFAULT_DELIVERY_ENABLED = False
DELIVERY_QUIET_START_HOUR_KEY = "delivery.quiet_start_hour"
DELIVERY_QUIET_END_HOUR_KEY = "delivery.quiet_end_hour"
DELIVERY_DM_DAILY_CAP_KEY = "delivery.dm_daily_cap"
DEFAULT_DELIVERY_QUIET_START_HOUR = 22
DEFAULT_DELIVERY_QUIET_END_HOUR = 8
DEFAULT_DELIVERY_DM_DAILY_CAP = 5
MORNING_BRIEF_ENABLED_KEY = "morning_brief.enabled"
MORNING_BRIEF_TIME_KEY = "morning_brief.time"
MORNING_BRIEF_CUTOFF_KEY = "morning_brief.cutoff"
MORNING_BRIEF_TASK_SECTIONS_KEY = "morning_brief.task_sections"
DEFAULT_MORNING_BRIEF_ENABLED = False
DEFAULT_MORNING_BRIEF_TIME = "09:15"
DEFAULT_MORNING_BRIEF_CUTOFF = "12:00"
DEFAULT_MORNING_BRIEF_TASK_SECTIONS = False
_MORNING_BRIEF_TIME = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
FIELDS = ("stop_enabled", "completion_turns", "research_order", "ledger_enabled")
OPERATOR_FIELDS = ("ledger_enabled",)  # only the operator sets the ledger
SESSION_ROUTING_FIELDS = ("session_routing_enabled", "max_resident")
logger = logging.getLogger(__name__)

TURN_CONTEXT_KEY = "manager.turn_context.enabled"
TIMEZONE_KEY = "user.timezone"
REPLY_LANGUAGE_KEY = "user.reply_language"
DEFAULT_TURN_CONTEXT_ENABLED = True
_turn_context_enabled = DEFAULT_TURN_CONTEXT_ENABLED
_turn_context_explicit = False
_timezone: str | None = None
_reply_language = "zh-CN"


def _stored_flag(stored: Mapping[str, Any], key: str, default: bool) -> bool:
    """A stored switch: no row takes the default, an explicit row is on only when it is ``true``."""
    value = stored.get(key)
    return default if value is None else value == "true"


def turn_context_enabled() -> bool:
    return _turn_context_enabled


def timezone() -> str | None:
    return _timezone


def reply_language() -> str:
    return _reply_language


STOP_DISABLED_REPLY = "停止功能暂未开放"


class CompletionTurns(str, Enum):
    """Who tells a direct chat or the dashboard chat that its task ended: the code notice, or the Manager."""

    OFF = "off"
    DM_ONLY = "dm_only"  # direct chats and the dashboard chat; a group chat always gets the code notice


DEFAULT_COMPLETION_TURNS = CompletionTurns.DM_ONLY

_stop_enabled = DEFAULT_STOP_ENABLED
_completion_turns = DEFAULT_COMPLETION_TURNS
# Whether the operator stored a value: the built-in default covers runs a person started, not scheduled ones.
_completion_turns_explicit = False
_research_order = DEFAULT_RESEARCH_ORDER
_research_order_explicit = False
_metrics_enabled = DEFAULT_METRICS_ENABLED
_metrics_explicit = False
_outbound_enabled = DEFAULT_OUTBOUND_ENABLED
_outbound_limits = dict(OUTBOUND_DEFAULTS)
_delivery_guard_enabled = DEFAULT_DELIVERY_GUARD_ENABLED
_delivery_guard_explicit = False
_shell_sandbox_enabled = False
_task_manager_direct_sandbox = DEFAULT_TASK_MANAGER_DIRECT_SANDBOX
_shell_sandbox_domains = DEFAULT_SHELL_SANDBOX_DOMAINS
_mid_turn_input_enabled = DEFAULT_MID_TURN_INPUT_ENABLED
_mid_turn_on_demand = DEFAULT_MID_TURN_ON_DEMAND
_inbound_coalesce_enabled = DEFAULT_INBOUND_COALESCE_ENABLED
_inbound_coalesce_window_ms = DEFAULT_INBOUND_COALESCE_WINDOW_MS
_delivery_enabled = DEFAULT_DELIVERY_ENABLED
_delivery_quiet_start_hour = DEFAULT_DELIVERY_QUIET_START_HOUR
_delivery_quiet_end_hour = DEFAULT_DELIVERY_QUIET_END_HOUR
_delivery_dm_daily_cap = DEFAULT_DELIVERY_DM_DAILY_CAP
_morning_brief_enabled = DEFAULT_MORNING_BRIEF_ENABLED
_morning_brief_time = DEFAULT_MORNING_BRIEF_TIME
_morning_brief_cutoff: str | None = None
_morning_brief_task_sections = DEFAULT_MORNING_BRIEF_TASK_SECTIONS


def stop_enabled() -> bool:
    return _stop_enabled


def set_stop_enabled(value: bool) -> None:
    """Apply a value in memory only (``load`` and ``update`` store it; tests use this directly)."""
    global _stop_enabled
    _stop_enabled = value


def completion_turns() -> CompletionTurns:
    return _completion_turns


def completion_turns_for_schedules() -> bool:
    """Whether a schedule run's end may wait for a completion turn: the operator stored ``dm_only``. The built-in
    default does not cover them (each firing would pay for a turn)."""
    return _completion_turns is CompletionTurns.DM_ONLY and _completion_turns_explicit


def set_completion_turns(value: CompletionTurns, *, explicit: bool = True) -> None:
    """Apply a value in memory only (``load`` and ``update`` store it; tests use this directly)."""
    global _completion_turns, _completion_turns_explicit
    _completion_turns = CompletionTurns(value)
    _completion_turns_explicit = explicit


def research_order() -> bool:
    return _research_order


def set_research_order(value: bool) -> None:
    """Apply a value in memory only (``load`` and ``update`` store it; tests use this directly)."""
    global _research_order
    _research_order = value


def metrics_enabled() -> bool:
    return _metrics_enabled


def set_metrics_enabled(value: bool) -> None:
    global _metrics_enabled
    _metrics_enabled = value


def metrics_view() -> dict[str, bool]:
    """``enabled_is_default`` is true when no ``manager.metrics.enabled`` row is stored."""
    return {"enabled": _metrics_enabled, "enabled_is_default": not _metrics_explicit}


async def update_metrics(value: bool | None) -> dict[str, bool]:
    """Persist the operator-only metrics switch separately from client chat settings. Null clears the row."""
    global _metrics_explicit
    if value is not None and not isinstance(value, bool):
        raise ValueError("enabled must be true, false or null")
    await db_settings.put_settings({METRICS_ENABLED_KEY: None if value is None else ("true" if value else "false")})
    set_metrics_enabled(DEFAULT_METRICS_ENABLED if value is None else value)
    _metrics_explicit = value is not None
    return metrics_view()


def outbound_enabled() -> bool:
    return _outbound_enabled


def set_outbound_enabled(value: bool) -> None:
    """Apply the operator's outbound control in memory; persistent updates go through ``update_outbound``."""
    global _outbound_enabled
    _outbound_enabled = value


def outbound_limits() -> dict[str, float | int]:
    return dict(_outbound_limits)


def outbound_view() -> dict[str, Any]:
    return {"outbound_enabled": outbound_enabled(), **outbound_limits()}


def manager_shell_sandbox_enabled() -> bool:
    return _shell_sandbox_enabled


def manager_shell_sandbox_domains() -> tuple[str, ...]:
    return _shell_sandbox_domains


def set_manager_shell_sandbox(enabled: bool, domains: tuple[str, ...] = DEFAULT_SHELL_SANDBOX_DOMAINS) -> None:
    global _shell_sandbox_enabled, _shell_sandbox_domains
    _shell_sandbox_enabled, _shell_sandbox_domains = enabled, tuple(domains)


def manager_shell_sandbox_view() -> dict[str, Any]:
    return {"enabled": _shell_sandbox_enabled, "allowed_domains": list(_shell_sandbox_domains)}


def checked_shell_sandbox_domains(domains: Sequence[str]) -> tuple[str, ...]:
    """``*`` (every domain) or external domain names (``task_manager_network.validate_domains``); ValueError else."""
    from . import task_manager_network

    if isinstance(domains, str) or not all(isinstance(domain, str) for domain in domains):
        raise ValueError("allowed_domains must be a list of strings")
    named = task_manager_network.validate_domains([domain for domain in domains if domain != "*"])
    return tuple(dict.fromkeys((*(["*"] if "*" in domains else []), *named)))


def _stored_shell_sandbox_domains(raw: str | None) -> tuple[str, ...]:
    """The stored list; one that cannot be read allows no domain rather than every one."""
    if raw is None:
        return DEFAULT_SHELL_SANDBOX_DOMAINS
    try:
        return checked_shell_sandbox_domains(json.loads(raw))
    except (ValueError, TypeError):
        logger.warning("Ignoring an unreadable %s: the sandboxed shell reaches no domain", SHELL_SANDBOX_DOMAINS_KEY)
        return ()


async def update_manager_shell_sandbox(changes: Mapping[str, Any]) -> dict[str, Any]:
    """Persist the operator's choices; a key that is absent stays, null restores its default."""
    values: dict[str, str | None] = {}
    enabled, domains = _shell_sandbox_enabled, _shell_sandbox_domains
    if "enabled" in changes:
        value = changes["enabled"]
        if value is not None and not isinstance(value, bool):
            raise ValueError("enabled must be true, false or null")
        values[SHELL_SANDBOX_KEY] = None if value is None else ("true" if value else "false")
        enabled = bool(value)
    if "allowed_domains" in changes:
        value = changes["allowed_domains"]
        domains = DEFAULT_SHELL_SANDBOX_DOMAINS if value is None else checked_shell_sandbox_domains(value)
        values[SHELL_SANDBOX_DOMAINS_KEY] = None if value is None else json.dumps(list(domains))
    if values:
        await db_settings.put_settings(values)
    set_manager_shell_sandbox(enabled, domains)
    return manager_shell_sandbox_view()


def delivery_guard_enabled() -> bool:
    return _delivery_guard_enabled


def set_delivery_guard_enabled(value: bool) -> None:
    """Apply the delivery setting in memory. The Manager reads this on the user turn."""
    global _delivery_guard_enabled
    _delivery_guard_enabled = value


def delivery_guard_view() -> dict[str, bool]:
    """``enabled_is_default`` is true when no ``manager.delivery_guard.enabled`` row is stored."""
    return {"enabled": _delivery_guard_enabled, "enabled_is_default": not _delivery_guard_explicit}


async def update_delivery_guard(value: bool | None) -> dict[str, bool]:
    """Persist an operator's choice; null restores the built-in default, which is enabled.

    Separate from ``update`` so existing chat settings exposed to clients stay unchanged.
    """
    global _delivery_guard_explicit
    if value is not None and not isinstance(value, bool):
        raise ValueError("enabled must be true, false or null")
    await db_settings.put_settings({DELIVERY_GUARD_KEY: None if value is None else ("true" if value else "false")})
    set_delivery_guard_enabled(DEFAULT_DELIVERY_GUARD_ENABLED if value is None else value)
    _delivery_guard_explicit = value is not None
    return delivery_guard_view()


def task_manager_direct_sandbox() -> str:
    """``required`` or ``not_required``: whether the task Manager's runtime must provide a shell sandbox."""
    return _task_manager_direct_sandbox


def set_task_manager_direct_sandbox(value: str) -> None:
    global _task_manager_direct_sandbox
    if value not in DIRECT_SANDBOX_VALUES:
        raise ValueError("task_manager_direct_sandbox must be required or not_required")
    _task_manager_direct_sandbox = value


def task_manager_direct_sandbox_view() -> dict[str, str]:
    value = _task_manager_direct_sandbox
    return {"value": value, "source": "default" if _task_manager_direct_sandbox_stored is None else "stored",
            "default": DEFAULT_TASK_MANAGER_DIRECT_SANDBOX}


_task_manager_direct_sandbox_stored: str | None = None


async def update_task_manager_direct_sandbox(value: str | None) -> dict[str, str]:
    """Persist the operator-only requirement; None removes the stored value (the default applies again).

    The answer carries ``previous`` so the operator action trail records old and new.
    """
    global _task_manager_direct_sandbox_stored
    if value is not None and value not in DIRECT_SANDBOX_VALUES:
        raise ValueError("value must be required, not_required or null")
    previous = task_manager_direct_sandbox()
    await db_settings.put_settings({TASK_MANAGER_DIRECT_SANDBOX_KEY: value})
    _task_manager_direct_sandbox_stored = value
    set_task_manager_direct_sandbox(DEFAULT_TASK_MANAGER_DIRECT_SANDBOX if value is None else value)
    return {**task_manager_direct_sandbox_view(), "previous": previous}


def mid_turn_input_enabled() -> bool:
    return _mid_turn_input_enabled


def set_mid_turn_input_enabled(value: bool) -> None:
    global _mid_turn_input_enabled
    _mid_turn_input_enabled = value


def mid_turn_input_view() -> dict[str, bool]:
    return {"enabled": _mid_turn_input_enabled}


async def update_mid_turn_input(value: bool | None) -> dict[str, bool]:
    """Persist the operator's merge switch without extending the client chat settings contract."""
    if value is not None and not isinstance(value, bool):
        raise ValueError("enabled must be true, false or null")
    await db_settings.put_settings({MID_TURN_INPUT_KEY: None if value is None else ("true" if value else "false")})
    set_mid_turn_input_enabled(DEFAULT_MID_TURN_INPUT_ENABLED if value is None else value)
    return mid_turn_input_view()


def mid_turn_on_demand() -> bool:
    return _mid_turn_on_demand


def set_mid_turn_on_demand(value: bool) -> None:
    global _mid_turn_on_demand
    _mid_turn_on_demand = value


def mid_turn_steer_view() -> dict[str, bool]:
    return {"on_demand": _mid_turn_on_demand}


async def update_mid_turn_steer(value: bool | None) -> dict[str, bool]:
    """Persist the per-message switch; a key of its own so the global merge switch's contract stays unchanged."""
    if value is not None and not isinstance(value, bool):
        raise ValueError("on_demand must be true, false or null")
    await db_settings.put_settings({MID_TURN_ON_DEMAND_KEY: None if value is None else ("true" if value else "false")})
    set_mid_turn_on_demand(DEFAULT_MID_TURN_ON_DEMAND if value is None else value)
    return mid_turn_steer_view()


def checked_inbound_coalesce_window_ms(value: Any) -> int:
    """Validate a coalescing window in milliseconds (``100..5000``)."""
    low, high = INBOUND_COALESCE_WINDOW_MS_RANGE
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"window_ms must be an integer from {low} to {high}")
    return value


def inbound_coalesce_enabled() -> bool:
    return _inbound_coalesce_enabled


def inbound_coalesce_window_ms() -> int:
    return _inbound_coalesce_window_ms


def inbound_coalesce_snapshot() -> dict[str, Any]:
    return {"enabled": _inbound_coalesce_enabled, "window_ms": _inbound_coalesce_window_ms}


def set_inbound_coalesce(enabled: bool, window_ms: int | None = None) -> None:
    """Apply coalescing settings in memory (``load`` and ``update_inbound_coalesce`` store them; tests use directly)."""
    global _inbound_coalesce_enabled, _inbound_coalesce_window_ms
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    if window_ms is not None:
        window_ms = checked_inbound_coalesce_window_ms(window_ms)
    _inbound_coalesce_enabled = enabled
    if window_ms is not None:
        _inbound_coalesce_window_ms = window_ms


def checked_inbound_coalesce(body: Mapping[str, Any]) -> dict[str, Any]:
    """Validate operator-only inbound coalescing controls before confirmation or write."""
    if unknown := [key for key in body if key not in INBOUND_COALESCE_FIELDS]:
        raise ValueError(f"unknown inbound_coalesce setting {unknown[0]!r}")
    if not body:
        raise ValueError(f"give at least one of {', '.join(INBOUND_COALESCE_FIELDS)} (null: the default)")
    values: dict[str, Any] = {}
    if "enabled" in body:
        value = body["enabled"]
        if value is not None and not isinstance(value, bool):
            raise ValueError("enabled must be true, false or null")
        values["enabled"] = value
    if "window_ms" in body:
        value = body["window_ms"]
        values["window_ms"] = None if value is None else checked_inbound_coalesce_window_ms(value)
    return values


async def update_inbound_coalesce(body: Mapping[str, Any]) -> dict[str, Any]:
    """Persist operator-only inbound coalescing controls; null restores the default."""
    values = checked_inbound_coalesce(body)
    stored: dict[str, str | None] = {}
    enabled = _inbound_coalesce_enabled
    window_ms = _inbound_coalesce_window_ms
    if "enabled" in values:
        value = values["enabled"]
        stored[INBOUND_COALESCE_ENABLED_KEY] = None if value is None else ("true" if value else "false")
        enabled = DEFAULT_INBOUND_COALESCE_ENABLED if value is None else value
    if "window_ms" in values:
        value = values["window_ms"]
        stored[INBOUND_COALESCE_WINDOW_MS_KEY] = None if value is None else str(value)
        window_ms = DEFAULT_INBOUND_COALESCE_WINDOW_MS if value is None else value
    await db_settings.put_settings(stored)
    set_inbound_coalesce(enabled, window_ms)
    return inbound_coalesce_snapshot()


def delivery_enabled() -> bool:
    return _delivery_enabled


def set_delivery_enabled(value: bool) -> None:
    """Apply a value in memory only (``load`` and ``update_delivery`` store it; tests use this directly)."""
    global _delivery_enabled
    _delivery_enabled = value


def delivery_quiet_start_hour() -> int:
    return _delivery_quiet_start_hour


def delivery_quiet_end_hour() -> int:
    return _delivery_quiet_end_hour


def delivery_dm_daily_cap() -> int:
    return _delivery_dm_daily_cap


def set_delivery_policy_overrides(
    *,
    quiet_start_hour: int | None = None,
    quiet_end_hour: int | None = None,
    dm_daily_cap: int | None = None,
) -> None:
    """Apply delivery policy parameters in memory (``load`` restores defaults when stored values are absent/invalid)."""
    global _delivery_quiet_start_hour, _delivery_quiet_end_hour, _delivery_dm_daily_cap
    start = DEFAULT_DELIVERY_QUIET_START_HOUR if quiet_start_hour is None else quiet_start_hour
    end = DEFAULT_DELIVERY_QUIET_END_HOUR if quiet_end_hour is None else quiet_end_hour
    cap = DEFAULT_DELIVERY_DM_DAILY_CAP if dm_daily_cap is None else dm_daily_cap
    if type(start) is not int or not 0 <= start <= 23:
        raise ValueError("quiet_start_hour must be an integer from 0 to 23")
    if type(end) is not int or not 0 <= end <= 23:
        raise ValueError("quiet_end_hour must be an integer from 0 to 23")
    if start == end:
        raise ValueError("quiet_start_hour and quiet_end_hour must differ")
    if type(cap) is not int or not 0 <= cap <= 100:
        raise ValueError("dm_daily_cap must be an integer from 0 to 100")
    _delivery_quiet_start_hour = start
    _delivery_quiet_end_hour = end
    _delivery_dm_daily_cap = cap


def delivery_view() -> dict[str, bool]:
    return {"enabled": _delivery_enabled}


async def update_delivery(value: bool | None) -> dict[str, bool]:
    """Persist the operator's choice; null restores the default, off."""
    if value is not None and not isinstance(value, bool):
        raise ValueError("enabled must be true, false or null")
    await db_settings.put_settings({DELIVERY_ENABLED_KEY: None if value is None else ("true" if value else "false")})
    set_delivery_enabled(DEFAULT_DELIVERY_ENABLED if value is None else value)
    return delivery_view()


def morning_brief_enabled() -> bool:
    return _morning_brief_enabled


def set_morning_brief_enabled(value: bool) -> None:
    """Apply a value in memory only (``load`` and ``update_morning_brief`` store it; tests use this directly)."""
    global _morning_brief_enabled
    _morning_brief_enabled = value


def morning_brief_time() -> str:
    return _morning_brief_time


def set_morning_brief_time(value: str) -> None:
    """Apply a value in memory only (``load`` and ``update_morning_brief`` store it; tests use this directly)."""
    global _morning_brief_time
    _morning_brief_time = value


class MorningBriefBoundary(Enum):
    END_OF_DAY = "end_of_day"


def morning_brief_cutoff() -> time | MorningBriefBoundary:
    return time.fromisoformat(_morning_brief_cutoff) if _morning_brief_cutoff is not None else derived_morning_brief_cutoff(_morning_brief_time)


def derived_morning_brief_cutoff(when: str) -> time | MorningBriefBoundary:
    """Keep a same-day catch-up window for send times stored before cutoffs existed."""
    if when < DEFAULT_MORNING_BRIEF_CUTOFF:
        return time.fromisoformat(DEFAULT_MORNING_BRIEF_CUTOFF)
    hour, minute = map(int, when.split(":"))
    minutes = hour * 60 + minute + 180
    return MorningBriefBoundary.END_OF_DAY if minutes >= 24 * 60 else time(minutes // 60, minutes % 60)


def _morning_brief_cutoff_view(cutoff: time | MorningBriefBoundary) -> str | dict[str, str]:
    """24:00 is an exclusive day boundary, not a wall-clock time or a magic string."""
    return {"kind": cutoff.value} if isinstance(cutoff, MorningBriefBoundary) else cutoff.strftime("%H:%M")


def set_morning_brief_cutoff(value: str | None) -> None:
    """Apply a validated stored cutoff, or None to derive it from the send time."""
    global _morning_brief_cutoff
    _morning_brief_cutoff = value


def morning_brief_task_sections() -> bool:
    return _morning_brief_task_sections


def set_morning_brief_task_sections(value: bool) -> None:
    """Apply a value in memory only (``load`` and ``update_morning_brief`` store it; tests use this directly)."""
    global _morning_brief_task_sections
    _morning_brief_task_sections = value


def morning_brief_view() -> dict[str, Any]:
    return {"enabled": _morning_brief_enabled, "time": _morning_brief_time, "cutoff": _morning_brief_cutoff_view(morning_brief_cutoff()),
            "cutoff_source": "stored" if _morning_brief_cutoff is not None else "derived",
            "task_sections": _morning_brief_task_sections}


def checked_morning_brief(body: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the complete prospective window before confirmation or any write."""
    unknown = [key for key in body if key not in ("enabled", "time", "cutoff", "task_sections")]
    if unknown:
        raise ValueError(f"unknown setting {unknown[0]!r}; the morning brief has enabled, time, cutoff, task_sections")
    if not body:
        raise ValueError("give at least one of enabled, time, cutoff, task_sections (null: the default)")
    enabled = body["enabled"] if "enabled" in body else None
    when = body["time"] if "time" in body else None
    if "enabled" in body and enabled is not None and not isinstance(enabled, bool):
        raise ValueError("enabled must be true, false or null")
    task_sections = body["task_sections"] if "task_sections" in body else None
    if "task_sections" in body and task_sections is not None and not isinstance(task_sections, bool):
        raise ValueError("task_sections must be true, false or null")
    cutoff = body.get("cutoff")
    for name, value in (("time", when), ("cutoff", cutoff)):
        if name in body and value is not None and (not isinstance(value, str) or _MORNING_BRIEF_TIME.fullmatch(value) is None):
            raise ValueError(f"{name} must be HH:MM or null")
    effective_time = (DEFAULT_MORNING_BRIEF_TIME if when is None else when) if "time" in body else _morning_brief_time
    chosen_cutoff = cutoff if "cutoff" in body else _morning_brief_cutoff
    if chosen_cutoff is not None and chosen_cutoff <= effective_time:
        raise ValueError("cutoff must be later than time")
    effective_cutoff = time.fromisoformat(chosen_cutoff) if chosen_cutoff is not None else derived_morning_brief_cutoff(effective_time)
    return {"enabled": (DEFAULT_MORNING_BRIEF_ENABLED if enabled is None else enabled) if "enabled" in body else _morning_brief_enabled,
            "time": effective_time, "cutoff": _morning_brief_cutoff_view(effective_cutoff),
            "task_sections": ((DEFAULT_MORNING_BRIEF_TASK_SECTIONS if task_sections is None else task_sections)
                              if "task_sections" in body else _morning_brief_task_sections)}


async def update_morning_brief(body: Mapping[str, Any]) -> dict[str, Any]:
    """Persist a validated choice; null cutoff restores derivation from the send time."""
    checked_morning_brief(body)
    stored: dict[str, str | None] = {}
    if "enabled" in body:
        enabled = body["enabled"]
        stored[MORNING_BRIEF_ENABLED_KEY] = None if enabled is None else ("true" if enabled else "false")
    if "time" in body:
        stored[MORNING_BRIEF_TIME_KEY] = body["time"]
    if "cutoff" in body:
        stored[MORNING_BRIEF_CUTOFF_KEY] = body["cutoff"]
    if "task_sections" in body:
        sections = body["task_sections"]
        stored[MORNING_BRIEF_TASK_SECTIONS_KEY] = None if sections is None else ("true" if sections else "false")
    await db_settings.put_settings(stored)
    if "enabled" in body:
        set_morning_brief_enabled(DEFAULT_MORNING_BRIEF_ENABLED if enabled is None else enabled)
    if "time" in body:
        when = body["time"]
        set_morning_brief_time(DEFAULT_MORNING_BRIEF_TIME if when is None else when)
    if "cutoff" in body:
        set_morning_brief_cutoff(body["cutoff"])
    if "task_sections" in body:
        set_morning_brief_task_sections(DEFAULT_MORNING_BRIEF_TASK_SECTIONS if sections is None else sections)
    return morning_brief_view()


def _load_task_manager_direct_sandbox(raw: Any) -> None:
    global _task_manager_direct_sandbox_stored
    _task_manager_direct_sandbox_stored = raw if isinstance(raw, str) else None
    if raw is None:
        set_task_manager_direct_sandbox(DEFAULT_TASK_MANAGER_DIRECT_SANDBOX)
    elif raw in DIRECT_SANDBOX_VALUES:
        set_task_manager_direct_sandbox(raw)
    else:
        # A stored value this code does not know is not read as "not required".
        logger.warning("Ignoring invalid %s; the sandbox stays required", TASK_MANAGER_DIRECT_SANDBOX_KEY)
        set_task_manager_direct_sandbox("required")


async def load() -> bool:
    """Read the stored settings. Called at startup and again when settings are saved or a configuration import is
    applied. A missing value is the default. A failed re-read turns the in-memory browser switches off while the
    stored rows may stay on, and still raises. Answers whether stopping a reply is on."""
    from . import operator_profile, receipts_settings, status_card
    from .browser import browser_settings

    global _turn_context_enabled, _turn_context_explicit, _timezone, _reply_language
    global _metrics_explicit, _research_order_explicit, _delivery_guard_explicit
    try:
        stored = await db_settings.get_settings([
            STOP_ENABLED_KEY, COMPLETION_TURNS_KEY, RESEARCH_ORDER_KEY, METRICS_ENABLED_KEY, DELIVERY_GUARD_KEY,
            MID_TURN_INPUT_KEY, MID_TURN_ON_DEMAND_KEY,
            INBOUND_COALESCE_ENABLED_KEY, INBOUND_COALESCE_WINDOW_MS_KEY,
            TURN_CONTEXT_KEY, TIMEZONE_KEY, REPLY_LANGUAGE_KEY, OUTBOUND_ENABLED_KEY, DELIVERY_ENABLED_KEY,
            DELIVERY_QUIET_START_HOUR_KEY, DELIVERY_QUIET_END_HOUR_KEY, DELIVERY_DM_DAILY_CAP_KEY,
            session_routing.ROUTING_KEY, session_routing.PROFILE_KEY, session_routing.PROFILE_HELD_KEY,
            session_routing.MAX_RESIDENT_KEY,
            status_card.ENABLED_KEY,
            session_routing.MAX_RESIDENT_TOTAL_KEY, session_routing.IDLE_RECLAIM_KEY,
            receipts_settings.ENABLED_KEY,
            browser_settings.ENABLED_KEY, browser_settings.USER_CHROME_KEY, browser_settings.DESKTOP_KEY,
            browser_settings.ANNOTATIONS_ENABLED_KEY, browser_settings.EMBEDDED_KEY,
            browser_settings.DESKTOP_BACKGROUND_V2_KEY, browser_settings.RETENTION_DAYS_KEY,
            *("channels.outbound." + key for key in OUTBOUND_DEFAULTS),
            MORNING_BRIEF_ENABLED_KEY, MORNING_BRIEF_TIME_KEY, MORNING_BRIEF_CUTOFF_KEY,
            MORNING_BRIEF_TASK_SECTIONS_KEY,
            SHELL_SANDBOX_KEY, SHELL_SANDBOX_DOMAINS_KEY, TASK_MANAGER_DIRECT_SANDBOX_KEY,
        ])
    except Exception as exc:
        browser_settings.note_unreadable(exc)
        # No value is known: do not relax the sandbox requirement on a failed read.
        set_task_manager_direct_sandbox("required")
        raise
    _load_task_manager_direct_sandbox(stored.get(TASK_MANAGER_DIRECT_SANDBOX_KEY))
    session_routing.apply_stored(stored)
    await operator_profile.backfill_held(stored)
    _turn_context_enabled = _stored_flag(stored, TURN_CONTEXT_KEY, DEFAULT_TURN_CONTEXT_ENABLED)
    _turn_context_explicit = TURN_CONTEXT_KEY in stored
    _timezone = stored.get(TIMEZONE_KEY)
    _reply_language = stored.get(REPLY_LANGUAGE_KEY, "zh-CN")
    if _reply_language not in ("zh-CN", "en"):
        _reply_language = "zh-CN"
    set_stop_enabled(_stored_flag(stored, STOP_ENABLED_KEY, DEFAULT_STOP_ENABLED))
    set_metrics_enabled(_stored_flag(stored, METRICS_ENABLED_KEY, DEFAULT_METRICS_ENABLED))
    _metrics_explicit = METRICS_ENABLED_KEY in stored
    set_research_order(_stored_flag(stored, RESEARCH_ORDER_KEY, DEFAULT_RESEARCH_ORDER))
    _research_order_explicit = RESEARCH_ORDER_KEY in stored
    set_delivery_guard_enabled(_stored_flag(stored, DELIVERY_GUARD_KEY, DEFAULT_DELIVERY_GUARD_ENABLED))
    _delivery_guard_explicit = DELIVERY_GUARD_KEY in stored
    set_manager_shell_sandbox(stored.get(SHELL_SANDBOX_KEY) == "true",
                              _stored_shell_sandbox_domains(stored.get(SHELL_SANDBOX_DOMAINS_KEY)))
    set_mid_turn_input_enabled(stored.get(MID_TURN_INPUT_KEY) == "true")
    set_mid_turn_on_demand(stored.get(MID_TURN_ON_DEMAND_KEY) == "true")
    raw_coalesce_window = stored.get(INBOUND_COALESCE_WINDOW_MS_KEY)
    coalesce_window = DEFAULT_INBOUND_COALESCE_WINDOW_MS
    if raw_coalesce_window is not None:
        try:
            coalesce_window = checked_inbound_coalesce_window_ms(int(raw_coalesce_window))
        except (ValueError, TypeError):
            logger.warning("Ignoring invalid %s %r; using default %d ms",
                           INBOUND_COALESCE_WINDOW_MS_KEY, raw_coalesce_window, DEFAULT_INBOUND_COALESCE_WINDOW_MS)
            coalesce_window = DEFAULT_INBOUND_COALESCE_WINDOW_MS
    set_inbound_coalesce(stored.get(INBOUND_COALESCE_ENABLED_KEY) == "true", coalesce_window)
    set_delivery_enabled(stored.get(DELIVERY_ENABLED_KEY) == "true")
    def _parse_int(raw_val: str | None, default: int, low: int, high: int) -> int:
        if raw_val is None:
            return default
        try:
            parsed = int(raw_val)
        except (ValueError, TypeError):
            return default
        return parsed if low <= parsed <= high else default

    quiet_start = _parse_int(stored.get(DELIVERY_QUIET_START_HOUR_KEY), DEFAULT_DELIVERY_QUIET_START_HOUR, 0, 23)
    quiet_end = _parse_int(stored.get(DELIVERY_QUIET_END_HOUR_KEY), DEFAULT_DELIVERY_QUIET_END_HOUR, 0, 23)
    if quiet_start == quiet_end:
        quiet_start, quiet_end = DEFAULT_DELIVERY_QUIET_START_HOUR, DEFAULT_DELIVERY_QUIET_END_HOUR
    dm_cap = _parse_int(stored.get(DELIVERY_DM_DAILY_CAP_KEY), DEFAULT_DELIVERY_DM_DAILY_CAP, 0, 100)
    set_delivery_policy_overrides(quiet_start_hour=quiet_start, quiet_end_hour=quiet_end, dm_daily_cap=dm_cap)
    set_morning_brief_enabled(stored.get(MORNING_BRIEF_ENABLED_KEY) == "true")
    raw_time = stored.get(MORNING_BRIEF_TIME_KEY)
    set_morning_brief_time(raw_time if isinstance(raw_time, str) and _MORNING_BRIEF_TIME.fullmatch(raw_time)
                           else DEFAULT_MORNING_BRIEF_TIME)
    raw_cutoff = stored.get(MORNING_BRIEF_CUTOFF_KEY)
    if raw_cutoff is not None and (not isinstance(raw_cutoff, str) or not _MORNING_BRIEF_TIME.fullmatch(raw_cutoff)
                                   or raw_cutoff <= morning_brief_time()):
        logger.warning("Ignoring invalid morning_brief.cutoff %r for send time %s; deriving cutoff",
                       raw_cutoff, morning_brief_time())
        raw_cutoff = None
    set_morning_brief_cutoff(raw_cutoff)
    set_morning_brief_task_sections(stored.get(MORNING_BRIEF_TASK_SECTIONS_KEY) == "true")
    set_outbound_enabled(stored.get(OUTBOUND_ENABLED_KEY) == "true")
    limits = {}
    for key, default in OUTBOUND_DEFAULTS.items():
        raw = stored.get("channels.outbound." + key)
        try:
            value = float(raw) if raw is not None else default
            if key == "max_in_flight" and value == int(value):
                value = int(value)
            checked_outbound({key: value})
        except (ValueError, TypeError, OverflowError):
            value = default
        limits[key] = value
    global _outbound_limits
    _outbound_limits = limits
    try:
        turns = CompletionTurns(stored.get(COMPLETION_TURNS_KEY, DEFAULT_COMPLETION_TURNS.value))
    except ValueError:
        # A damaged stored value must not read as "on": it falls back to off, not to the default.
        logger.warning("Ignoring an invalid %s; completion turns stay off", COMPLETION_TURNS_KEY)
        turns = CompletionTurns.OFF
    set_completion_turns(turns, explicit=COMPLETION_TURNS_KEY in stored)
    status_card.apply_stored(stored.get(status_card.ENABLED_KEY))
    receipts_settings.apply_stored(stored.get(receipts_settings.ENABLED_KEY))
    browser_settings.apply_stored(stored)
    return _stop_enabled


async def settings_view() -> dict[str, Any]:
    """The settings in effect. ``ledger_enabled`` is the stored row, not a copy in memory.

    ``research_order_is_default`` and ``ledger_enabled_is_default`` are true when that key has no row.
    """
    raw_ledger = (await db_settings.get_settings([db_ledger.ENABLED_KEY])).get(db_ledger.ENABLED_KEY)
    return {"stop_enabled": _stop_enabled, "completion_turns": _completion_turns.value,
            "completion_turns_is_default": not _completion_turns_explicit,
            "research_order": _research_order, "research_order_is_default": not _research_order_explicit,
            "ledger_enabled": db_ledger.DEFAULT_ENABLED if raw_ledger is None else raw_ledger == "true",
            "ledger_enabled_is_default": raw_ledger is None}


def checked(body: Mapping[str, Any]) -> dict[str, Any]:
    """The settings in ``body`` (each a value, or null for the default); ``ValueError`` for a bad one."""
    if unknown := [key for key in body if key not in FIELDS]:
        raise ValueError(f"unknown setting {unknown[0]!r}; the chat has {', '.join(FIELDS)}")
    if not body:
        raise ValueError(f"give at least one of {', '.join(FIELDS)} (null: the default)")
    values: dict[str, Any] = {}
    if "stop_enabled" in body:
        value = body["stop_enabled"]
        if value is not None and not isinstance(value, bool):
            raise ValueError("stop_enabled must be true, false or null")
        values["stop_enabled"] = value
    if "completion_turns" in body:
        value = body["completion_turns"]
        if value is not None and value not in {turns.value for turns in CompletionTurns}:
            raise ValueError("completion_turns must be " + ", ".join(t.value for t in CompletionTurns) + " or null")
        values["completion_turns"] = value
    if "research_order" in body:
        value = body["research_order"]
        if value is not None and not isinstance(value, bool):
            raise ValueError("research_order must be true, false or null")
        values["research_order"] = value
    if "ledger_enabled" in body:
        value = body["ledger_enabled"]
        if value is not None and not isinstance(value, bool):
            raise ValueError("ledger_enabled must be true, false or null")
        values["ledger_enabled"] = value
    return values


async def update(body: Mapping[str, Any]) -> dict[str, Any]:
    """Store the settings in ``body`` and apply them at once. A refused body changes nothing; a setting the body
    leaves out keeps its value."""
    values = checked(body)
    stored: dict[str, str | None] = {}
    if "stop_enabled" in values:
        value = values["stop_enabled"]
        stored[STOP_ENABLED_KEY] = None if value is None else ("true" if value else "false")
    if "completion_turns" in values:
        stored[COMPLETION_TURNS_KEY] = values["completion_turns"]
    if "research_order" in values:
        value = values["research_order"]
        stored[RESEARCH_ORDER_KEY] = None if value is None else ("true" if value else "false")
    if "ledger_enabled" in values:
        value = values["ledger_enabled"]
        stored[db_ledger.ENABLED_KEY] = None if value is None else ("true" if value else "false")
    await db_settings.put_settings(stored)
    await load()
    view = await settings_view()
    if "ledger_enabled" in values and (
            db_ledger.DEFAULT_ENABLED if values["ledger_enabled"] is None else values["ledger_enabled"]):
        from .channels.operator_ids import missing

        view["missing_operator_ids"] = [
            {"channel_id": bot.channel_id, "channel_type": bot.channel_type, "name": bot.name}
            for bot in await missing()]
    return view


def session_routing_view() -> dict[str, Any]:
    from .managers_api import DEFAULT_MANAGER_ID

    reason = session_routing.isolation_reason(DEFAULT_MANAGER_ID)
    return {"session_routing_enabled": session_routing.routing_enabled(),
            "max_resident": session_routing.max_resident(),
            "group_turns_isolated": reason is not None,
            "group_isolation_reason": None if reason is None else reason.value}


def checked_session_routing(body: Mapping[str, Any]) -> dict[str, Any]:
    if unknown := [key for key in body if key not in SESSION_ROUTING_FIELDS]:
        raise ValueError(f"unknown session routing setting {unknown[0]!r}")
    if not body:
        raise ValueError(f"give at least one of {', '.join(SESSION_ROUTING_FIELDS)} (null: the default)")
    values: dict[str, Any] = {}
    if "session_routing_enabled" in body:
        value = body["session_routing_enabled"]
        if value is not None and not isinstance(value, bool):
            raise ValueError("session_routing_enabled must be true, false or null")
        values["session_routing_enabled"] = value
    if "max_resident" in body:
        value = body["max_resident"]
        values["max_resident"] = None if value is None else session_routing.checked_max_resident(value)
    return values


async def update_session_routing(body: Mapping[str, Any]) -> dict[str, Any]:
    values = checked_session_routing(body)
    stored: dict[str, str | None] = {}
    if "session_routing_enabled" in values:
        value = values["session_routing_enabled"]
        stored[session_routing.ROUTING_KEY] = None if value is None else ("true" if value else "false")
    if "max_resident" in values:
        value = values["max_resident"]
        stored[session_routing.MAX_RESIDENT_KEY] = None if value is None else str(value)
    await db_settings.put_settings(stored)
    await load()
    view = session_routing_view()
    if values.get("session_routing_enabled") is True:
        from .channels.operator_ids import missing
        from .model_uses import manager_restricted_session_warning

        view["missing_operator_ids"] = [
            {"channel_id": bot.channel_id, "channel_type": bot.channel_type, "name": bot.name}
            for bot in await missing()]
        if warning := await manager_restricted_session_warning():
            view["warnings"] = [warning]
    return view


TURN_CONTEXT_FIELDS = ("turn_context_enabled", "timezone", "reply_language")


def turn_context_view() -> dict[str, Any]:
    """Operator-only settings, kept out of the existing client chat view."""
    from .turn_context import server_zone

    return {"turn_context_enabled": _turn_context_enabled,
            "turn_context_enabled_is_default": not _turn_context_explicit, "timezone": _timezone,
            "server_timezone": str(server_zone()), "reply_language": _reply_language}


def checked_turn_context(body: Mapping[str, Any]) -> dict[str, Any]:
    """Validate all named fields before any setting is stored."""
    if unknown := [key for key in body if key not in TURN_CONTEXT_FIELDS]:
        raise ValueError(f"unknown turn context setting {unknown[0]!r}")
    if not body:
        raise ValueError(f"give at least one of {', '.join(TURN_CONTEXT_FIELDS)} (null: the default)")
    values: dict[str, Any] = {}
    if "turn_context_enabled" in body:
        value = body["turn_context_enabled"]
        if value is not None and not isinstance(value, bool):
            raise ValueError("turn_context_enabled must be true, false or null")
        values["turn_context_enabled"] = value
    if "timezone" in body:
        value = body["timezone"]
        if value is not None:
            try:
                if not isinstance(value, str) or not value:
                    raise ValueError()
                ZoneInfo(value)
            except (ValueError, ZoneInfoNotFoundError):
                raise ValueError("timezone must be a valid IANA timezone name or null") from None
        values["timezone"] = value
    if "reply_language" in body:
        value = body["reply_language"]
        if value is not None and value not in ("zh-CN", "en"):
            raise ValueError("reply_language must be zh-CN, en or null")
        values["reply_language"] = value
    return values


async def update_turn_context(body: Mapping[str, Any]) -> dict[str, Any]:
    """Store only named fields; null restores the default. A refused body writes nothing."""
    values = checked_turn_context(body)
    stored: dict[str, str | None] = {}
    if "turn_context_enabled" in values:
        value = values["turn_context_enabled"]
        stored[TURN_CONTEXT_KEY] = None if value is None else ("true" if value else "false")
    for field, key in (("timezone", TIMEZONE_KEY), ("reply_language", REPLY_LANGUAGE_KEY)):
        if field in values:
            stored[key] = values[field]
    missing_bots = None
    if "turn_context_enabled" in values:
        value = values["turn_context_enabled"]
        enabled = DEFAULT_TURN_CONTEXT_ENABLED if value is None else value
        if enabled:
            from .channels.operator_ids import missing

            # A failed lookup must not silently enable the switch.
            missing_bots = await missing()
    await db_settings.put_settings(stored)
    await load()
    view = turn_context_view()
    if missing_bots is not None:
        view["missing_operator_ids"] = [asdict(bot) for bot in missing_bots]
    return view


def checked_outbound(body: Mapping[str, Any]) -> dict[str, Any]:
    """Validate operator-only gateway controls without extending the chat settings contract."""
    if unknown := [key for key in body if key not in OUTBOUND_FIELDS]:
        raise ValueError(f"unknown outbound setting {unknown[0]!r}")
    if not body:
        raise ValueError(f"give at least one of {', '.join(OUTBOUND_FIELDS)} (null: the default)")
    values: dict[str, Any] = {}
    if "outbound_enabled" in body:
        value = body["outbound_enabled"]
        if value is not None and not isinstance(value, bool):
            raise ValueError("outbound_enabled must be true, false or null")
        values["outbound_enabled"] = value
    for key in OUTBOUND_DEFAULTS:
        if key not in body:
            continue
        value = body[key]
        if value is not None:
            if key == "max_in_flight":
                if type(value) is not int or not 1 <= value <= 32:
                    raise ValueError("max_in_flight must be an integer from 1 to 32 or null")
            elif type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{key} must be a finite positive number or null")
        values[key] = value
    return values


async def update_outbound(body: Mapping[str, Any]) -> dict[str, Any]:
    """Persist and refresh gateway controls; null restores each disabled or conservative default."""
    values = checked_outbound(body)
    stored: dict[str, str | None] = {}
    if "outbound_enabled" in values:
        value = values["outbound_enabled"]
        stored[OUTBOUND_ENABLED_KEY] = None if value is None else ("true" if value else "false")
    for key in OUTBOUND_DEFAULTS:
        if key in values:
            stored["channels.outbound." + key] = None if values[key] is None else str(values[key])
    await db_settings.put_settings(stored)
    await load()
    return outbound_view()
