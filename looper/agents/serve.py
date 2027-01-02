"""Agent mode entrypoint.

Wires up the full three-tier agent system:
  AgentSupervisor → MessageBus → ChannelRegistry
    → WebChannelAdapter
    → TelegramChannelAdapter / LarkChannelAdapter (enabled on the Settings page,
      each passing on only the senders on its allowlist)
    → ManagerAgent
    → TaskRouter
    → WorkerPool
  Scheduler (fires the projects' schedules)
  AgentHTTPServer (REST API + SSE + static files)

Usage:
    looper serve
    # or directly:
    from looper.agents.serve import serve_agent
    serve_agent(port=8767)  # with the ops file's other settings
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import json
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .llmrec.control import ProxyControl
    from .subagents import SpawnService
    from .managers import ManagerFleet

from .. import ops_config
from ..ops_config import KeeperMode, OpsConfig
from ..db import connection
from .control_plane import ControlPlaneLease, EXIT_LOCK_LOST, LockHeld, LossKind
from . import body_delivery, manager_shell_sandbox
from .broadcast import Broadcaster
from .bus import MessageBus
from .channels.allowlist import SenderAllowlist, allowlist_from_config, start_problem
from .channels.startup import ChannelStartError
from .channels.base import ChannelAdapter
from .channels.bots import BOT_TYPES, builtin_env_token, clashes, lark_app_id
from .channels.lark import LarkChannelAdapter
from .channels.outbound import OutboxShutdownBudget, outbox_shutdown_budget
from .channels.registry import ChannelRegistry
from .channels.startup_gate import OutboundStartupGate
from .channels.chat_routing import ChatResolver, ChatStop
from .channels.telegram import TelegramChannelAdapter
from .channels.web import WebChannelAdapter
from . import admission, db_backup, direct_tls, host_admission, keeper, output_gate, overload_recovery, self_check, task_containers
from .kept_run import DetachKind, KeeperSettings
from .gate_courier import GateCourier
from .gate_service import GateReminders
from .degraded import DatabaseDegraded, backoff_delay
from .drain import DrainPhase, DrainScope, DrainState
from .wait_service import WaitService
from .ledger_reconciler import LedgerReconciler
from .entity_watch_poller import EntityWatchPoller
from .work_items_sweeper import WorkItemWakeSweeper
from .automations import AutomationEngine
from .source_service import SourceService, own_bot_app_ids
from .intent_push import IntentPushService
from . import intent_recognition
from .memory_write import MemoryWriteService
from .memory_draft_service import MemoryDraftService
from .memory_retro_service import MemoryRetroService, terminal_listener
from .memory_push import MemoryPushService
from .reminders import ReminderService
from .idle_checks import IdleCheckService, PostFn
from .morning_brief import MorningBriefService
from .metrics_alerts import MetricsAlertService
from .http_server import AgentHTTPServer
from .loop_watch import LoopWatch, LoopWatchConfig
from .log_redaction import log_to_stderr
from .scheduler import Scheduler
from .message import MessageEnvelope, MessageType, TASK_ROUTER_ADDRESS, planner_address
from .runtimes.runner.supervisor import RunnerSupervisor
from .supervisor import AgentSupervisor, cancel_tasks
from .tiers import triage_background
from .tiers.manager import DEFAULT_MANAGER_ID, ManagerConfig
from .tiers.task import TaskRouter
from .tiers.worker import WorkerConfig, WorkerPool
from .worker_confinement import Host as WorkerConfinementHost

logger = logging.getLogger(__name__)

BOT_COLLAB_OUTBOX_INTERVAL_SECONDS = 15.0
BOT_COLLAB_OUTBOX_PASS_TIMEOUT_SECONDS = 25.0
BOT_COLLAB_OUTBOX_RETRY_BACKOFF_SECONDS = 5.0


class _BotCollabOutboxReconciler:
    """Startup replay and bounded periodic reconciler for Bot Mail and Bot Rooms wake outboxes."""

    def __init__(
        self,
        *,
        bus: Any,
        interval_seconds: float = BOT_COLLAB_OUTBOX_INTERVAL_SECONDS,
        retry_backoff_seconds: float = BOT_COLLAB_OUTBOX_RETRY_BACKOFF_SECONDS,
    ) -> None:
        self._bus = bus
        self._interval = max(1.0, float(interval_seconds))
        self._retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="bot-collab-outbox-reconciler")

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def reconcile_once(self, *, pool: Any = None) -> dict[str, dict[str, int]]:
        from . import bot_mail as bot_mail_service
        from . import bot_rooms as bot_rooms_service

        empty = {"dispatched": 0, "failed": 0, "dead_letter": 0}
        mail_stats = dict(empty)
        room_stats = dict(empty)
        try:
            mail_stats = await bot_mail_service.reconcile_pending_wakes(
                bus=self._bus,
                pool=pool,
                retry_backoff_seconds=self._retry_backoff_seconds,
            )
        except Exception:
            logger.warning("bot_collab_outbox_reconciler: bot mail replay failed", exc_info=True)
        try:
            room_stats = await bot_rooms_service.reconcile_pending_wakes(
                bus=self._bus,
                pool=pool,
                retry_backoff_seconds=self._retry_backoff_seconds,
            )
        except Exception:
            logger.warning("bot_collab_outbox_reconciler: bot rooms replay failed", exc_info=True)
        if any(mail_stats.values()) or any(room_stats.values()):
            logger.info(
                "bot_collab_outbox_reconciler: mail=%s rooms=%s",
                mail_stats,
                room_stats,
            )
        return {"mail": mail_stats, "rooms": room_stats}

    async def _run_loop(self) -> None:
        # Drain any pending outbox rows left from before startup immediately, without waiting for new traffic.
        first_pass = True
        while not self._stop_event.is_set():
            if not first_pass:
                try:
                    async with asyncio.timeout(self._interval):
                        await self._stop_event.wait()
                except TimeoutError:
                    pass
                except asyncio.CancelledError:
                    raise
                if self._stop_event.is_set():
                    break
            first_pass = False
            try:
                async with asyncio.timeout(BOT_COLLAB_OUTBOX_PASS_TIMEOUT_SECONDS):
                    await self.reconcile_once()
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                logger.warning(
                    "bot_collab_outbox_reconciler: pass timed out after %.1fs",
                    BOT_COLLAB_OUTBOX_PASS_TIMEOUT_SECONDS,
                )
            except Exception:
                logger.exception("bot_collab_outbox_reconciler: unexpected pass error")


async def _prepare_idle_checks(bus: MessageBus, fleet: ManagerFleet, drain: DrainState, *, post: PostFn) -> IdleCheckService:
    """Recover before bus replay; callbacks also follow a settings-driven Manager replacement."""
    from .tiers import idle_check_turn

    idle_check_turn.configure(post)
    service = IdleCheckService(bus, idle_for=lambda: fleet.default.idle_for(),
                               manager_running=lambda: fleet.is_running("manager"), drain=drain)
    await service.recover()
    return service


class _SuspendDetector:
    """Detect wall time that elapsed while the monotonic clock was paused."""

    def __init__(self, *, wall_clock: Callable[[], float] = time.time,
                 monotonic_clock: Callable[[], float] = time.monotonic) -> None:
        self._wall_clock, self._monotonic_clock = wall_clock, monotonic_clock
        self._wall, self._monotonic = wall_clock(), monotonic_clock()

    def check(self) -> None:
        wall, monotonic = self._wall_clock(), self._monotonic_clock()
        suspended = (wall - self._wall) - (monotonic - self._monotonic)
        self._wall, self._monotonic = wall, monotonic
        if suspended > 60:
            logger.warning("the system was suspended for about %.0f s (sleep); timers and runs paused", suspended)


class _StartupSteps:
    """Elapsed seconds in execution order; only entered steps are recorded."""

    def __init__(self, started_at: float) -> None:
        self.started_at = started_at
        self.steps: dict[str, float] = {"imports": time.monotonic() - started_at}

    @contextlib.contextmanager
    def measure(self, name: str) -> Iterator[None]:
        started = time.monotonic()
        logger.info("startup step: %s", name)
        try:
            yield
        finally:
            self.steps[name] = time.monotonic() - started

    def finish(self) -> str:
        self.steps["total"] = time.monotonic() - self.started_at
        return " ".join(f"{name}={seconds:.1f}" for name, seconds in self.steps.items())


class StartupCheckFailed(RuntimeError):
    """A check Looper cannot start without failed; the message says what to fix."""


def _sender_allowlist(channel_id: str, channel_type: str, config: dict[str, Any]) -> SenderAllowlist | None:
    """The channel's sender allowlist; None (logged) when an empty or invalid list keeps it from starting."""
    if problem := start_problem(channel_type, config):
        logger.error("%s not started: %s", channel_id, problem)
        return None
    return allowlist_from_config(channel_id, channel_type, config)


def _telegram_adapter_from_config(
    config: dict[str, Any], bot_token: str = "", *, channel_id: str = "channel-telegram",
    manager_id: str = "manager", manager_running: Callable[[str], bool] | None = None,
    resolve_chat: ChatResolver | None = None, stop_chat: ChatStop | None = None,
) -> TelegramChannelAdapter | None:
    """Build the Telegram adapter from its Settings-page config; None when its allowlist keeps it from starting.

    The token comes from ``channel_secrets`` (``bot_token``); for the built-in row that predates DB-stored tokens it
    falls back to the environment variable the old ``bot_token_env`` config key names (default
    LOOPER_TELEGRAM_BOT_TOKEN). An added bot gets only its stored token.
    """
    allowlist = _sender_allowlist(channel_id, "telegram", config)
    if allowlist is None:
        return None
    token = bot_token
    if not token and channel_id == "channel-telegram":
        token = builtin_env_token(config)
    return TelegramChannelAdapter(bot_token=token, allowlist=allowlist, channel_id=channel_id,
                                  manager_id=manager_id, manager_running=manager_running,
                                  resolve_chat=resolve_chat, stop_chat=stop_chat,
                                  backlog_max_age_seconds=config.get("backlog_max_age_seconds", 600))


def _lark_adapter_from_config(config: dict[str, Any], runtime_root: Path, *,
                              bot_open_id: str = "", bot_app_id: str = "", channel_id: str = "channel-lark",
                              manager_id: str = "manager",
                              manager_running: Callable[[str], bool] | None = None,
                              resolve_chat: ChatResolver | None = None,
                              stop_chat: ChatStop | None = None) -> LarkChannelAdapter | None:
    """Build the Lark adapter from its Settings-page config; None when its allowlist keeps it from starting.
    ``bot_open_id`` is the bot's own open_id, which tells a group message that @-mentions it."""
    allowlist = _sender_allowlist(channel_id, "lark", config)
    if allowlist is None:
        return None
    from ..db.channel_configs import record_rejected

    async def rejected(sender_id: str, chat_id: str | None) -> None:
        await record_rejected(channel_id, sender_id, chat_id=chat_id)

    from .channels.lark_transport import event_line_cap

    return LarkChannelAdapter(profile=config.get("profile") or "", runtime_root=runtime_root, allowlist=allowlist,
                              max_event_bytes=event_line_cap(config.get("max_event_bytes")),
                              on_rejected=rejected, bot_open_id=bot_open_id, bot_app_id=bot_app_id, channel_id=channel_id,
                              manager_id=manager_id, manager_running=manager_running,
                              resolve_chat=resolve_chat, stop_chat=stop_chat)


async def _lark_adapter(config: dict[str, Any], runtime_root: Path, *, channel_id: str = "channel-lark",
                        manager_id: str = "manager",
                        manager_running: Callable[[str], bool] | None = None,
                        same_bot_as: Callable[[str], str | None] | None = None,
                        resolve_chat: ChatResolver | None = None, stop_chat: ChatStop | None = None,
                        fresh: bool = True,
                        raise_errors: bool = False) -> LarkChannelAdapter | None:
    """The Lark adapter, once lark-cli acts as the bot under the channel's profile and the allowlist was made for
    that app, and ``same_bot_as`` (given the app it acts as) names no running channel of that app; None (logged)
    otherwise."""
    from .channels import lark_cli

    if _sender_allowlist(channel_id, "lark", config) is None:
        return None
    problem, bot = await lark_cli.check(config, fresh=fresh, **({"raise_errors": True} if raise_errors else {}))
    if problem or bot is None:
        logger.error("%s not started: %s", channel_id, problem)
        if raise_errors:
            raise ChannelStartError(problem or "the bot identity is unavailable")
        return None
    if same_bot_as is not None and (earlier := same_bot_as(bot.app_id)) is not None:
        logger.error("%s not started: it is the same bot as %s", channel_id, earlier)
        if raise_errors:
            raise ChannelStartError(f"it is the same bot as {earlier}")
        return None
    logger.info("%s: bot %s (app %s, lark-cli profile %s)", channel_id, bot.bot_name, bot.app_id, bot.profile)
    return _lark_adapter_from_config(config, runtime_root, bot_open_id=bot.bot_open_id, bot_app_id=bot.app_id, channel_id=channel_id,
                                     manager_id=manager_id, manager_running=manager_running,
                                     resolve_chat=resolve_chat, stop_chat=stop_chat)


async def _lark_bot_adapter(config: dict[str, Any], secret: str, runtime_root: Path, *,
                            channel_id: str = "channel-lark_bot", manager_id: str = "manager",
                            manager_running: Callable[[str], bool] | None = None,
                            resolve_chat: ChatResolver | None = None, stop_chat: ChatStop | None = None,
                            raise_errors: bool = False) -> LarkChannelAdapter | None:
    """Start the bot-token channel only with a valid allowlist and matching app credentials."""
    from ..db.channel_configs import record_rejected
    from .channels import lark_bot_settings
    from .channels.lark_bot import make_adapter
    from .log_redaction import add_secret

    allowlist = _sender_allowlist(channel_id, "lark_bot", config)
    if allowlist is None:
        return None
    add_secret(secret)
    problem, bot = await lark_bot_settings.check(
        config, secret, fresh=True, **({"raise_errors": True} if raise_errors else {}))
    if problem or bot is None:
        logger.error("%s not started: %s", channel_id, problem)
        if raise_errors:
            raise ChannelStartError(problem or "the bot identity is unavailable")
        return None
    logger.info("%s: bot %s (app %s)", channel_id, bot.app_name, config.get("app_id"))

    async def rejected(sender_id: str, chat_id: str | None) -> None:
        await record_rejected(channel_id, sender_id, chat_id=chat_id)

    return make_adapter(config, secret, runtime_root=runtime_root, allowlist=allowlist,
                        on_rejected=rejected, bot_open_id=bot.open_id, channel_id=channel_id,
                        manager_id=manager_id, manager_running=manager_running,
                        resolve_chat=resolve_chat, stop_chat=stop_chat)


def _lark_config_fingerprint(config: Mapping[str, Any]) -> str:
    return json.dumps(dict(config), sort_keys=True, separators=(",", ":"), default=str)


async def _probe_lark_identity(profile: str) -> tuple[Any | None, Any | None]:
    from .channels import lark_cli

    try:
        found = await lark_cli.identity(profile or None, fresh=True)
    except lark_cli.LarkCliError:
        return None, None
    return found, lark_cli._identities.get(profile)


def _can_reuse_boot_lark_identity(row: Mapping[str, Any]) -> bool:
    """Whether ``row``'s Lark identity was probed fresh in this boot for identical config and cache state."""
    probe = row.get("_lark_probe")
    if not isinstance(probe, tuple) or len(probe) != 4:
        return False
    probed_profile, probed_config, probed_identity, probed_cache = probe
    config = row.get("config") or {}
    profile_key = str(config.get("profile") or "")
    if profile_key != probed_profile:
        return False
    if _lark_config_fingerprint(config) != probed_config:
        return False
    if not row.get("app_id") or row.get("app_id") != getattr(probed_identity, "app_id", None):
        return False
    from .channels import lark_cli

    current_cache = lark_cli._identities.get(profile_key)
    return probed_cache is not None and current_cache == probed_cache


async def _enabled_bot_rows() -> list[dict[str, Any]]:
    """The enabled bot rows with their stored secret and ``clashes`` keys (``env_token``, ``app_id``), built-in rows
    first. Rows of one bot are all kept: ``_register_bots`` starts the first that can start, so a row that cannot
    (no valid sender allowlist, lark-cli not signed in) leaves the bot to a later row."""
    from ..db.channel_configs import get_bot_token, list_configs

    rows: list[dict[str, Any]] = []
    for row in await list_configs():
        if row["enabled"] and row["channel_type"] in BOT_TYPES:
            rows.append({**row, "config": row.get("config") or {},
                         "secret": await get_bot_token(row["channel_id"]) or ""})
    unique_lark: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r["channel_type"] == "lark":
            unique_lark.setdefault(str(r["config"].get("profile") or ""), r["config"])
    lark_profiles = list(unique_lark)
    probed = dict(zip(
        lark_profiles,
        await asyncio.gather(*(_probe_lark_identity(p) for p in lark_profiles)),
    ))
    result: list[dict[str, Any]] = []
    for r in rows:
        env_token = builtin_env_token(r["config"]) if r["channel_id"] == "channel-telegram" else ""
        if r["channel_type"] == "lark":
            profile_key = str(r["config"].get("profile") or "")
            found, cache_entry = probed[profile_key]
            app_id = (found.app_id or None) if found is not None else None
            probe = (
                (profile_key, _lark_config_fingerprint(r["config"]), found, cache_entry)
                if found is not None and app_id else None
            )
            result.append({**r, "env_token": env_token, "app_id": app_id, "_lark_probe": probe})
        else:
            result.append({**r, "env_token": env_token, "app_id": await lark_app_id(r["channel_type"], r["config"])})
    return result


async def _register_bots(registry: ChannelRegistry, rows: list[dict[str, Any]], runtime_root: Path,
                         manager_running: Callable[[str], bool], channel_types: tuple[str, ...],
                         *, stop_chat: ChatStop | None = None, startup: _StartupSteps | None = None) -> None:
    """Build and register the adapter of each row of ``channel_types``; one that fails to start leaves the rest.

    A lark-cli row's app is known for sure only once its adapter asks lark-cli (``_enabled_bot_rows`` may not have
    learnt it), so each row is checked again against the bots this pass started, with the app its adapter found."""
    started: list[dict[str, Any]] = []

    def same_bot_as(row: dict[str, Any], app_id: str | None) -> str | None:
        return clashes([*started, {**row, "app_id": app_id}]).get(row["channel_id"])

    for initial in rows:
        if initial["channel_type"] not in channel_types:
            continue

        async def start(retry: bool, initial: dict[str, Any] = initial) -> bool:
            row = initial
            if retry:
                from ..db.channel_configs import get_bot_token, get_config
                current = await get_config(initial["channel_id"])
                if current is None or not current["enabled"]:
                    return False
                config = current.get("config") or {}
                row = {**current, "config": config, "secret": await get_bot_token(current["channel_id"]) or "",
                       "env_token": builtin_env_token(config) if current["channel_id"] == "channel-telegram" else "",
                       "app_id": config.get("app_id") if current["channel_type"] == "lark_bot" else None}
            kwargs: dict[str, Any] = {"channel_id": row["channel_id"], "manager_id": row.get("manager_id") or "manager",
                                      "manager_running": manager_running, "resolve_chat": registry.resolve_chat,
                                      "stop_chat": stop_chat}
            adapter: ChannelAdapter | None
            found: list[str] = []
            if row["channel_type"] == "lark":
                def lark_same_bot_as(app_id: str) -> str | None:
                    found.append(app_id)
                    return same_bot_as(row, app_id)

                adapter = await _lark_adapter(row["config"], runtime_root, same_bot_as=lark_same_bot_as,
                                              fresh=retry or not _can_reuse_boot_lark_identity(row),
                                              raise_errors=True, **kwargs)
            elif (earlier := same_bot_as(row, row.get("app_id"))) is not None:
                logger.error("%s not started: it is the same bot as %s", row["channel_id"], earlier)
                raise ChannelStartError(f"it is the same bot as {earlier}")
            elif row["channel_type"] == "telegram":
                adapter = _telegram_adapter_from_config(row["config"], row["secret"], **kwargs)
            else:
                adapter = await _lark_bot_adapter(row["config"], row["secret"], runtime_root,
                                                  raise_errors=True, **kwargs)
            if adapter is None:
                raise ChannelStartError(start_problem(row["channel_type"], row["config"]) or "channel cannot start")
            await _register_optional_channel(registry, adapter, raise_errors=True)
            started.append({**row, "app_id": found[0] if found else row.get("app_id")})
            return True

        with startup.measure(f"channel:{initial['channel_id']}") if startup else contextlib.nullcontext():
            await registry.start_bot(initial["channel_id"], start)


async def seed_channel_configs(pool: Any = None) -> None:
    """Give Telegram and Lark their config rows, disabled and with empty sender allowlists; existing rows are kept."""
    from ..db.channel_configs import seed_defaults

    await seed_defaults([
        {
            "channel_id": "channel-telegram",
            "channel_type": "telegram",
            "display_name": "Telegram Bot",
            "enabled": False,
            "config": {
                "allowed_user_ids": [],
                "description": "Telegram Bot integration via python-telegram-bot",
            },
        },
        {
            "channel_id": "channel-lark",
            "channel_type": "lark",
            "display_name": LARK_DISPLAY_NAME,
            "enabled": False,
            "config": {
                "profile": "",
                "allowed_open_ids": [],
                "description": "The Manager in Lark direct messages and group @-mentions, through lark-cli",
            },
        },
        {
            "channel_id": "channel-lark_bot",
            "channel_type": "lark_bot",
            "display_name": "Lark (bot token)",
            "enabled": False,
            "config": {
                "app_id": "",
                "domain": "feishu",
                "allowed_open_ids": [],
                "description": "The Manager in Lark direct messages and group @-mentions, through the Lark open "
                               "platform with an app id and secret",
            },
        },
    ], pool=pool)


LARK_DISPLAY_NAME = "Lark (lark-cli)"


async def seed_role_configs(pool: Any = None) -> None:
    """Give every role its config row and current recommended role prompt.

    A row whose role prompt is still the recommended one follows a new
    recommendation; an edited one is kept (``role_configs.seed_defaults``).
    """
    from ..db.role_configs import seed_defaults
    from .advice import ADVISOR_ROLE_PROMPT, JUDGE_ROLE_PROMPT
    from .advisor import ADVISOR_TIMEOUT_SEC, JUDGE_TIMEOUT_SEC
    from .leads_check import CHECK_TIMEOUT_SEC, LEADS_CHECK_ROLE_PROMPT
    from .explorer import EXPLORER_MAX_TURNS, EXPLORER_ROLE_PROMPT, EXPLORER_TIMEOUT_SEC
    from .outbound import OUTBOUND_ROLE_PROMPT, REVIEW_TIMEOUT_SEC as OUTBOUND_TIMEOUT_SEC
    from .memory_draft_role import ROLE_PROMPT as MEMORY_DRAFT_ROLE_PROMPT, TIMEOUT_SEC as MEMORY_DRAFT_TIMEOUT_SEC
    from .memory_retro_role import ROLE_PROMPT as MEMORY_RETRO_ROLE_PROMPT, TIMEOUT_SEC as MEMORY_RETRO_TIMEOUT_SEC
    from .chat_router_role import ROLE_PROMPT as CHAT_ROUTER_ROLE_PROMPT, TIMEOUT_SEC as CHAT_ROUTER_TIMEOUT_SEC
    from .processor import PROCESSOR_ROLE_PROMPT, PROCESSOR_TIMEOUT_SEC
    from .tiers.manager import DEFAULT_SYSTEM_PROMPT
    from .tiers.planner import DEFAULT_SYSTEM_PROMPT as PLANNER_SYSTEM_PROMPT
    from .tiers.worker import DEFAULT_SYSTEM_PROMPT as WORKER_SYSTEM_PROMPT, REVIEWER_SYSTEM_PROMPT

    await seed_defaults([
        {
            "role": "manager",
            "display_name": "Manager (管家)",
            "system_prompt": DEFAULT_SYSTEM_PROMPT,
            "timeout_seconds": 0,
        },
        {
            "role": "planner",
            "display_name": "Planner",
            "timeout_seconds": 1200,  # per Planner turn
            "system_prompt": PLANNER_SYSTEM_PROMPT,
        },
        {
            "role": "worker",
            "display_name": "Worker",
            "timeout_seconds": 86400,
            # The role prompt of every Worker (the report contract follows it).
            "system_prompt": WORKER_SYSTEM_PROMPT,
        },
        {
            "role": "reviewer",
            "display_name": "Reviewer",
            "timeout_seconds": 86400,
            # The role prompt of every Reviewer (the verdict contract follows it).
            "system_prompt": REVIEWER_SYSTEM_PROMPT,
        },
        {
            "role": "processor",
            "display_name": "Processor",
            "timeout_seconds": PROCESSOR_TIMEOUT_SEC,  # at most, per run
            # Its instructions and reply contract follow it.
            "system_prompt": PROCESSOR_ROLE_PROMPT,
        },
        {
            "role": "advisor",
            "display_name": "Advisor",
            "timeout_seconds": ADVISOR_TIMEOUT_SEC,  # at most, per round
            # Its reply contract follows it.
            "system_prompt": ADVISOR_ROLE_PROMPT,
        },
        {
            "role": "advice_check",
            "display_name": "Advice check",
            "timeout_seconds": JUDGE_TIMEOUT_SEC,  # at most, per check
            # Its reply contract follows it.
            "system_prompt": JUDGE_ROLE_PROMPT,
        },
        {
            "role": "leads_check",
            "display_name": "Leads check",
            "timeout_seconds": CHECK_TIMEOUT_SEC,  # at most, per check
            # Its instructions and reply contract follow it.
            "system_prompt": LEADS_CHECK_ROLE_PROMPT,
        },
        {
            "role": "memory_retro",
            "display_name": "Memory retro",
            "timeout_seconds": MEMORY_RETRO_TIMEOUT_SEC,
            "max_turns": 1,
            "system_prompt": MEMORY_RETRO_ROLE_PROMPT,
        },
        {
            "role": "memory_draft",
            "display_name": "Memory draft",
            "timeout_seconds": MEMORY_DRAFT_TIMEOUT_SEC,
            "max_turns": 1,
            "system_prompt": MEMORY_DRAFT_ROLE_PROMPT,
        },
        {
            "role": "explorer",
            "display_name": "Explorer",
            "timeout_seconds": EXPLORER_TIMEOUT_SEC,
            "max_turns": EXPLORER_MAX_TURNS,
            "system_prompt": EXPLORER_ROLE_PROMPT,
        },
        {
            "role": "outbound_check",
            "display_name": "Outbound check",
            "timeout_seconds": OUTBOUND_TIMEOUT_SEC,  # at most, per review
            # Its reply contract follows it.
            "system_prompt": OUTBOUND_ROLE_PROMPT,
        },
        {
            "role": "chat_router",
            "display_name": "Chat Router",
            "timeout_seconds": CHAT_ROUTER_TIMEOUT_SEC,
            "max_turns": 1,
            "system_prompt": CHAT_ROUTER_ROLE_PROMPT,
        },
    ], pool=pool)


async def _register_optional_channel(
    registry: ChannelRegistry, adapter: ChannelAdapter, *, raise_errors: bool = False
) -> bool:
    """Whether a Settings-enabled channel started; a failure leaves the web dashboard up and its bot unclaimed."""
    try:
        await registry.register(adapter)
        if raise_errors and not adapter.healthcheck().get("healthy"):
            raise ChannelStartError("adapter did not start; check its configuration and installed transport")
    except asyncio.CancelledError:
        await registry.unregister(adapter.channel_id)
        raise
    except Exception:
        logger.exception("%s failed to start; continuing without it", adapter.channel_id)
        with contextlib.suppress(Exception):
            await registry.unregister(adapter.channel_id)
        if raise_errors:
            raise
        return False
    return True


async def _back_up_before_schema_change(pool: Any, ops: OpsConfig, runtime_root: Path, *, skip_backup: bool) -> None:
    """Dump the database (``ops.database_url``, the way ``ops`` says) into ``<runtime root>/backups`` when
    ``ensure_schema`` is about to change it.

    Raises ``StartupCheckFailed``, before any DDL, when there is no usable
    ``pg_dump`` or the dump fails. Registry upgrades cannot skip the backup.
    """
    from ..db.connection import REGISTRY_SCHEMA_VERSION, check_registry_schema_version, schema_change_pending
    from . import db_backup

    async with pool.acquire() as conn:
        if not await schema_change_pending(conn):
            return
        version = await check_registry_schema_version(conn, supported_version=REGISTRY_SCHEMA_VERSION)
        registry_upgrade = version != REGISTRY_SCHEMA_VERSION and await conn.fetchval(
            "SELECT to_regclass('llm_providers') IS NOT NULL")
        server_version_num = int(await conn.fetchval("SELECT current_setting('server_version_num')"))
    dsn = ops.database_url
    shown = self_check.mask_dsn(dsn)
    if skip_backup:
        if registry_upgrade:
            raise StartupCheckFailed("registry schema upgrade requires a verified full database backup; "
                                     "--skip-backup is not allowed; the schema was not changed")
        logger.warning("BACKUP SKIPPED (--skip-backup): the database schema of %s changes now without a backup; "
                       "the columns and tables its migrations drop cannot be restored", shown)
        return
    if not registry_upgrade:
        async with pool.acquire() as conn:
            online = await db_backup.reusable_upgrade_backup(conn, ops, runtime_root)
        if online is not None:
            logger.info("relying on verified online upgrade backup %s; writes after its snapshot are absent", online)
            return
    check, dumper = await asyncio.to_thread(self_check.check_pg_dump, server_version_num, True, ops)
    if dumper is None:
        raise StartupCheckFailed(self_check.format_checks([check]))
    started = time.monotonic()
    if registry_upgrade:
        logger.info("registry migration version=%s target_version=%s phase=backup rollback=not_needed",
                    version, REGISTRY_SCHEMA_VERSION)
    else:
        logger.info("the database schema is about to change; backing up %s with %s", shown, dumper.detail)
    try:
        path, checked = await asyncio.to_thread(
            db_backup.back_up, dumper, dsn, runtime_root / db_backup.BACKUP_DIRNAME)
    except db_backup.BackupFailed as exc:
        if registry_upgrade:
            logger.error("registry migration version=%s phase=backup_failed elapsed_seconds=%.3f rollback=not_needed",
                         version, time.monotonic() - started)
            raise StartupCheckFailed(f"registry schema backup verification failed: {exc}; the schema was not changed") from None
        raise StartupCheckFailed(self_check.format_checks([self_check.Check(
            "pg_dump", "pg_dump backup", self_check.FAIL, f"{exc}; the schema was not changed",
            "fix the problem above and start again, or migrate once without a backup: looper serve --skip-backup",
        )])) from None
    if registry_upgrade:
        logger.info("registry migration version=%s phase=backup_verified elapsed_seconds=%.3f bytes=%d rollback=not_needed",
                    version, time.monotonic() - started, path.stat().st_size)
    logger.info("backed up the database to %s (%d bytes, %s); this dump keeps the source_events schema and leaves "
                "out its rows; restore only into a new isolated database, "
                "preserving the migrated database and new writes: "
                "pg_restore --no-owner --dbname '<isolated-database-url>' '%s'",
                path, path.stat().st_size, checked, path)


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params


def _live_workers_drain_snapshot(live_workers: Any) -> Mapping[str, Any]:
    snap_fn = getattr(live_workers, "drain_snapshot", None)
    if callable(snap_fn):
        return snap_fn()
    handles = getattr(live_workers, "_handles", None)
    if not isinstance(handles, Mapping):
        return {}
    runs: list[dict[str, Any]] = []
    for handle in list(handles.values()):
        state = getattr(handle, "state", "")
        turn_task = getattr(handle, "turn_task", None)
        pending = getattr(handle, "pending_prompts", None)
        active_turn = turn_task is not None and not turn_task.done()
        if state in ("starting", "working", "stopping") or active_turn or bool(pending):
            runs.append({
                "worker_id": str(getattr(handle, "dispatch_id", "")),
                "task_id": str(getattr(handle, "task_id", "") or ""),
                "step": str(getattr(handle, "seat_key", "") or ""),
                "role": str(getattr(handle, "role_key", "") or getattr(handle, "role_kind", "") or "live_worker"),
                "keepable": False,
            })
    return {"runs": runs} if runs else {}


def _task_managers_drain_snapshot(task_managers: Any) -> Mapping[str, Any]:
    snap_fn = getattr(task_managers, "drain_snapshot", None)
    if callable(snap_fn):
        return snap_fn()
    turns: list[str] = []
    seen: set[str] = set()
    active = getattr(task_managers, "_active", None)
    if isinstance(active, Mapping):
        for tid in list(active.keys()):
            key = f"task-manager-{tid}"
            if key not in seen:
                seen.add(key)
                turns.append(key)
    pending = getattr(task_managers, "_pending", None)
    if isinstance(pending, (list, tuple)):
        for req in list(pending):
            tid = getattr(req, "task_id", None)
            if tid:
                key = f"task-manager-{tid}"
                if key not in seen:
                    seen.add(key)
                    turns.append(key)
    agents = getattr(task_managers, "agents", None)
    if isinstance(agents, Mapping):
        for tid, agent in list(agents.items()):
            if getattr(agent, "busy", False):
                key = f"task-manager-{tid}"
                if key not in seen:
                    seen.add(key)
                    turns.append(key)
    return {"manager_turns": turns} if turns else {}


def _wire_pool_drain(drain: DrainState, pool: Any, fallback_snapshot: Callable[[Any], Mapping[str, Any]]) -> None:
    set_drain = getattr(pool, "set_drain_state", None)
    if callable(set_drain):
        set_drain(drain)
    drain.add_source(lambda p=pool: fallback_snapshot(p))


async def _recover_orphaned_live_workers_on_startup(
    live_workers: Any,
    *,
    max_attempts: int = 3,
    retry_delays: tuple[float, ...] = (0.5, 1.5),
) -> dict[str, Any]:
    last_exc: Exception | None = None
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        try:
            orphaned = int(await live_workers.recover_orphaned_on_startup() or 0)
            if orphaned:
                logger.info("released %d orphaned live worker dispatch(es) from previous server", orphaned)
            status: dict[str, Any] = {"ok": True, "released": orphaned, "attempts": attempt, "error": None}
            set_status = getattr(live_workers, "set_orphan_recovery_status", None)
            if callable(set_status):
                set_status(status)
            setattr(live_workers, "orphan_recovery_status", status)
            return status
        except Exception as exc:
            last_exc = exc
            if attempt < attempts:
                delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)] if retry_delays else 0.0
                logger.warning(
                    "could not recover orphaned live worker dispatches (attempt %d/%d); retrying in %.2fs",
                    attempt, attempts, delay, exc_info=True,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
            else:
                logger.error(
                    "failed to recover orphaned live worker dispatches after %d attempt(s); "
                    "continuing with degraded orphan recovery state",
                    attempts, exc_info=True,
                )
    err_detail = f"{type(last_exc).__name__}: {last_exc}" if last_exc is not None else "unknown error"
    status = {"ok": False, "released": 0, "attempts": attempts, "error": err_detail}
    set_status = getattr(live_workers, "set_orphan_recovery_status", None)
    if callable(set_status):
        set_status(status)
    setattr(live_workers, "orphan_recovery_status", status)
    return status


@dataclass(frozen=True)
class LeftRunning:
    """The tasks a previous server was running that carry on: from their live plan (``resumable``), from the start
    (``starting``: it had started them without giving them a Planner yet), or in ``employee`` coordinator mode
    (``employee``: Digital Employee sessions woken after orphaned live worker handles are released)."""

    resumable: list[str]
    starting: list[str]
    employee: list[str] = dataclasses.field(default_factory=list)


async def tasks_left_running(pool: Any) -> LeftRunning:
    """The tasks the previous server was running that carry on (``carry_on_tasks``, once the agents are up); every
    other task it was running is marked stopped now."""
    from ..db.live_workers import active_employee_task_ids
    from ..db.plans import resumable_task_ids
    from ..db.tasks import ACTIVE_STATUSES, mark_orphaned_tasks_stopped, repair_restarted_active_tasks, started_task_ids

    repaired = await repair_restarted_active_tasks(pool=pool)
    if repaired:
        logger.warning("repaired %d active task(s) with stale terminal fields", repaired)
    resumable_raw = list(await resumable_task_ids(ACTIVE_STATUSES, pool=pool))
    starting_raw = list(await started_task_ids(besides=resumable_raw, pool=pool))
    employee = list(await active_employee_task_ids(ACTIVE_STATUSES, pool=pool))
    employee_set = set(employee)
    resumable = [tid for tid in resumable_raw if tid not in employee_set]
    resumable_set = set(resumable)
    starting = [tid for tid in starting_raw if tid not in employee_set and tid not in resumable_set]
    orphan_count = await mark_orphaned_tasks_stopped(keep=[*resumable, *starting, *employee], pool=pool)
    if orphan_count:
        logger.info("marked %d orphaned task(s) as stopped", orphan_count)
    return LeftRunning(resumable, starting, employee)


async def wake_left_running_employee_tasks(live_workers: Any, employee_ids: Sequence[str]) -> None:
    """Wake Digital Employee coordinators whose tasks stayed active across a server restart."""
    if not employee_ids or live_workers is None or not hasattr(live_workers, "wake_coordinator"):
        return
    logger.info("waking %d active employee-mode task(s) after server restart", len(employee_ids))
    summary = (
        "Server restarted; previously active worker handles were released with saved sessions—"
        "call looper_worker_list to inspect workspace/room state and resume or finish."
    )
    unstarted_note = (
        "Server restarted before this task dispatched any workers; start coordinating from the requirement below."
    )
    from ..db import live_workers as db_live_workers, tasks as db_tasks
    from . import projects as projects_mod
    from .session_routing import task_key

    bus = getattr(live_workers, "_bus", None)
    for task_id in employee_ids:
        try:
            woke_full = False
            if bus is not None:
                try:
                    dispatches = await db_live_workers.list_dispatches(task_id=task_id)
                except Exception:
                    dispatches = None
                if dispatches == []:
                    task = await db_tasks.get_task(task_id)
                    if (
                        task is not None
                        and task.get("coordinator_mode") == "employee"
                        and task.get("status") in ("pending", "executing")
                    ):
                        coord_key = str(task.get("coordinator_session_key") or task_key(task_id).text)
                        await projects_mod._wake_employee_coordinator(
                            bus,
                            task,
                            coord_key=coord_key,
                            reason="server_restart",
                            note=unstarted_note,
                        )
                        woke_full = True
            if not woke_full:
                await live_workers.wake_coordinator(task_id, reason="server_restart", summary=summary)
        except Exception:
            logger.warning("task %s: failed to wake employee coordinator after restart", task_id, exc_info=True)


async def carry_on_tasks(task_router: TaskRouter, left: LeftRunning, *,
                         after_overload: list[asyncio.Task[None]] | None = None,
                         after_resume: Callable[[], None] | None = None,
                         streams_paused_seconds: float = 0.0,
                         live_workers: Any = None) -> None:
    """Resume the tasks with a live plan and start those the previous server had not given a Planner yet.
    With ``after_overload`` (the previous server exited because the host was too overloaded to confirm its lock)
    they resume in a background task that waits for the host first; the task is appended to that list, and
    ``after_resume`` runs once they have resumed (the candidates' adoption window starts then, not before)."""
    if after_overload is not None:
        after_overload.append(asyncio.create_task(carry_on_after_overload(
            task_router, left, after_resume=after_resume, streams_paused_seconds=streams_paused_seconds,
            live_workers=live_workers)))
        return
    await resume_left_running(task_router, left, live_workers=live_workers)


async def resume_left_running(task_router: TaskRouter, left: LeftRunning, *, live_workers: Any = None) -> None:
    employee_left = list(getattr(left, "employee", ()) or ())
    employee_set = set(employee_left)
    resumable = [tid for tid in left.resumable if tid not in employee_set]
    resumable_set = set(resumable)
    starting = [tid for tid in left.starting if tid not in employee_set and tid not in resumable_set]
    if resumable:
        logger.info("resuming %d task(s) from their saved plans", len(resumable))
        await task_router.resume_tasks(resumable)
    if starting:
        logger.info("starting %d task(s) the previous server had not given a Planner yet", len(starting))
        await task_router.start_tasks(starting)
    if employee_left:
        await wake_left_running_employee_tasks(live_workers, employee_left)


async def _interrupted_steps(left: LeftRunning) -> dict[str, list[str]]:
    """Per task the previous server was running: the steps it had dispatched, by key (or index)."""
    from ..db import plans as db_plans

    found: dict[str, list[str]] = {}
    for task_id in [*left.resumable, *left.starting]:
        try:
            saved = await db_plans.load(task_id)
        except Exception:
            logger.exception("cannot read the plan of task %s", task_id)
            continue
        found[task_id] = [str(step.get("step_key") or step["step_index"]) for step in (saved or {}).get("steps", [])
                          if step.get("status") == "dispatched"]
    return found


async def carry_on_after_overload(task_router: TaskRouter, left: LeftRunning, *,
                                  wait: Callable[[], Awaitable[tuple[float, bool]]] | None = None,
                                  after_resume: Callable[[], None] | None = None,
                                  streams_paused_seconds: float = 0.0,
                                  live_workers: Any = None) -> None:
    """The previous server exited because the host was too overloaded to confirm its lock: hold the interrupted
    tasks back while the host stays overloaded (bounded), resume them, and tell each task what was delayed."""
    from ..db import activity as db_activity

    steps = await _interrupted_steps(left)
    waited, recovered = await (wait or overload_recovery.wait_for_recovery)()
    logger.warning("resuming interrupted tasks after a host-overload exit (waited %.0f s, recovered=%s)",
                   waited, recovered)
    try:
        await resume_left_running(task_router, left, live_workers=live_workers)
    finally:
        if after_resume is not None:
            after_resume()
    for task_id, keys in steps.items():
        try:
            await db_activity.insert_activity(
                task_id=task_id, kind="notice", category=db_activity.ActivityCategory.MESSAGE,
                summary=overload_recovery.delay_note(keys, waited, recovered, streams_paused_seconds),
                metadata={"streams_paused_seconds": round(streams_paused_seconds, 1)})
        except Exception:
            logger.exception("cannot record the overload delay note for task %s", task_id)


async def note_proven_exit(left: LeftRunning, streams_paused_seconds: float) -> None:
    """The previous server exited on proof that it lost its lock: tell each interrupted task."""
    from ..db import activity as db_activity

    for task_id, keys in (await _interrupted_steps(left)).items():
        try:
            await db_activity.insert_activity(
                task_id=task_id, kind="notice", category=db_activity.ActivityCategory.MESSAGE,
                summary=overload_recovery.proven_note(keys, streams_paused_seconds),
                metadata={"streams_paused_seconds": round(streams_paused_seconds, 1)})
        except Exception:
            logger.exception("cannot record the lock loss note for task %s", task_id)


# How long a shutdown may take before the server exits without finishing it: under the configured 30 s service budget
# between SIGTERM and SIGKILL. The next start ends what it leaves (the agents' processes, their runs' records).
SHUTDOWN_DEADLINE_SEC = 15.0
DB_UNAVAILABLE_HARD_STOP_SEC = 60.0


class ShutdownMode(StrEnum):
    END_RUNS = "end_runs"
    DETACH_KEPT = "detach_kept"


def shutdown_mode(*, keeper_on: bool, drain: DrainState, sig: int) -> ShutdownMode:
    """Only a planned turns-drain SIGTERM may leave kept agents running."""
    if (sig == signal.SIGTERM and keeper_on and drain.status.phase is not DrainPhase.SERVING
            and drain.status.scope is DrainScope.TURNS):
        return ShutdownMode.DETACH_KEPT
    return ShutdownMode.END_RUNS


@dataclass
class Fence:
    """Loss bypasses normal shutdown: stop database writes and end only owned processes.

    A lock that could not be confirmed (``LossKind.UNCONFIRMED``; run output was paused while it was degraded) first
    hands the clean kept runs to the next server under ``KeptRun.detach``'s guard, with this server's epoch; proof of
    loss never does. A lease degraded past ``DEGRADED_RESTART_SECONDS`` with a fresh connection still showing this
    server as the holder restarts the planned way (``restart``)."""

    http_server: AgentHTTPServer | None = None
    worker_pool: WorkerPool | None = None
    recording_proxy: ProxyControl | None = None
    exit_now: Callable[[int], Any] = os._exit
    runtime_root: Path | None = None
    lease: ControlPlaneLease | None = None
    explorers: SpawnService | None = None
    _lost: bool = False
    _restarting: bool = False
    _backstop: asyncio.TimerHandle | None = None
    _ending: asyncio.Task | None = None

    def lost(self, reason: str) -> None:
        if self._lost:
            return
        self._lost = True
        from . import proc_tree

        proc_tree.fence_spawns()
        if self.lease is not None and self.lease.loss_kind is not None and self.runtime_root is not None:
            overload_recovery.write(self.runtime_root, self.lease.loss_kind.value,
                                    streams_paused_seconds=output_gate.current_pause_seconds())
        loop = asyncio.get_running_loop()
        if self._backstop is None:
            self._backstop = loop.call_later(SHUTDOWN_DEADLINE_SEC, self.exit, EXIT_LOCK_LOST)
        connection.fence()
        # Only an unconfirmed loss out of the degraded state, whose output pause keeps every offset exact, hands
        # runs over; while a restart is handing them over, a loss stops it here (a fenced run does not detach).
        hand_over = (not self._restarting and self.lease is not None
                     and self.lease.loss_kind is LossKind.UNCONFIRMED and output_gate.paused())
        if self.worker_pool is not None and not hand_over:
            self.worker_pool.fence_kept()
        logger.error("fenced the database pool")
        if self.http_server is not None:
            self.http_server.close_listener()
            logger.error("closed the HTTP listener")

        async def hand_over_then_close_proxy() -> None:
            handed = await self._hand_over()
            if self.worker_pool is not None:
                self.worker_pool.fence_kept()  # the runs that did not detach: the next start ends them
            if self.recording_proxy is not None:
                await self.recording_proxy.close(handover=handed > 0)

        async def end_owned() -> None:
            try:
                cleanups = [proc_tree.end_owned(deadline=10)]
                if hand_over:
                    cleanups.append(hand_over_then_close_proxy())
                elif self.recording_proxy is not None and not self._restarting:
                    cleanups.append(self.recording_proxy.close())
                results = await asyncio.gather(*cleanups, return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
            finally:
                self.exit(EXIT_LOCK_LOST)

        self._ending = loop.create_task(end_owned())

    def restart(self) -> None:
        """Restart out of a long degraded state while the lock is still this server's: hand the clean kept runs and
        the recording proxy over as a planned stop does, fence the database, release the lock and exit 75."""
        if self._lost or self._restarting:
            return
        self._restarting = True
        from . import proc_tree

        proc_tree.fence_spawns()
        if self.runtime_root is not None:
            overload_recovery.write(self.runtime_root, overload_recovery.DEGRADED_RESTART,
                                    streams_paused_seconds=output_gate.current_pause_seconds())
        loop = asyncio.get_running_loop()
        self._backstop = loop.call_later(SHUTDOWN_DEADLINE_SEC, self.exit, EXIT_LOCK_LOST)
        if self.http_server is not None:
            self.http_server.close_listener()

        async def hand_over_and_release() -> None:
            await self._hand_over()
            connection.fence()  # before the lock can pass to another server
            if self.worker_pool is not None:
                self.worker_pool.fence_kept()  # the runs that did not detach: the next start ends them
            if self.recording_proxy is not None:
                await self.recording_proxy.close(handover=True)
            if self.lease is not None:
                await self.lease.release()

        async def run() -> None:
            try:
                results = await asyncio.gather(proc_tree.end_owned(deadline=10), hand_over_and_release(),
                                               return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
            finally:
                self.exit(EXIT_LOCK_LOST)

        self._ending = loop.create_task(run())

    async def _hand_over(self) -> int:
        """Detach the clean kept Workers, Reviewers and explorers under the guard; how many were handed over."""
        if self.worker_pool is None and self.explorers is None:
            return 0
        epoch = self.lease.epoch if self.lease is not None else None
        if epoch is None:
            return 0
        handed = 0
        try:
            if self.worker_pool is not None:
                outcomes = await self.worker_pool.detach_kept(epoch=epoch, guarded=True)
                handed += len(outcomes.get(DetachKind.DETACHED, []))
            if self.explorers is not None:
                # Output is paused: a clean explorer is idle at once or not at all, so a short wait each.
                handed += await self.explorers.detach(epoch=epoch, timeout=1.0, guarded=True, stop=self._lost_proven)
        except Exception:
            logger.exception("could not hand kept runs over before the exit")
        logger.error("handed %d kept run(s) to the next server with epoch %d", handed, epoch)
        return handed

    def _lost_proven(self) -> bool:
        return self._lost and self.lease is not None and self.lease.loss_kind is not LossKind.UNCONFIRMED

    def enforce_db_unavailable_hard_stop(
        self,
        unavailable_seconds: float,
        *,
        reason: str = "database unavailable past hard-stop threshold",
        threshold_seconds: float = DB_UNAVAILABLE_HARD_STOP_SEC,
    ) -> bool:
        """Fence and initiate bounded exit-75 shutdown when DB unavailability exceeds the hard-stop bound."""
        if self._lost or self._restarting:
            return False
        if unavailable_seconds < threshold_seconds:
            return False
        logger.error(
            "database unavailable for %.1fs (threshold %.1fs): triggering bounded hard stop (exit %d)",
            unavailable_seconds,
            threshold_seconds,
            EXIT_LOCK_LOST,
        )
        self.lost(reason)
        return True

    def exit(self, code: int) -> None:
        # Loss wins even when a normal shutdown's deadline or second signal fires first.
        if self._lost or self._restarting:
            logger.error("exiting with 75")
        self.exit_now(EXIT_LOCK_LOST if self._lost or self._restarting else code)


def stop_signal_handler(stop: asyncio.Event, *, exit_now: Callable[[int], Any] = os._exit,
                        prepare_stop: Callable[[], None] | None = None) -> Callable[[], None]:
    """What SIGINT and SIGTERM do: the first starts the shutdown (``stop``), another exits at once."""

    def handler() -> None:
        if stop.is_set():
            logger.warning("another shutdown signal: exiting now, without finishing the shutdown")
            exit_now(1)
            return
        logger.info("shutdown signal received")
        if prepare_stop is not None:
            prepare_stop()
        stop.set()

    return handler


async def shut_down_within(shutdown: Awaitable[None], *, deadline: float = SHUTDOWN_DEADLINE_SEC,
                           exit_now: Callable[[int], Any] = os._exit) -> None:
    """Run ``shutdown``; once it has taken ``deadline`` seconds, exit at once."""
    token = outbox_shutdown_budget.set(OutboxShutdownBudget(asyncio.get_running_loop().time() + deadline))
    try:
        stopping = asyncio.ensure_future(shutdown)
    finally:
        outbox_shutdown_budget.reset(token)
    if not (await asyncio.wait({stopping}, timeout=deadline))[0]:
        logger.error("the shutdown did not finish within %.0f s; exiting now (the next start ends what is left)",
                     deadline)
        exit_now(1)
        return
    stopping.result()


async def stop_recording_and_channel_checks(*tasks: asyncio.Task[Any] | None) -> None:
    """Stop the recording-proxy and channel-health loops. They end before the shutdown budget starts."""
    await cancel_tasks(tasks)


async def stop_advisory_checks(task: asyncio.Task[Any] | None) -> None:
    """Stop the advisory check loop. A failure other than cancellation still surfaces."""
    await cancel_tasks([task], raise_errors=True)


async def _start_degraded_listener(
    *, ops: OpsConfig, host: str, port: int, runtime_root: Path,
    operator_token: str, dashboard_url: str, state: DatabaseDegraded,
    tls_config: direct_tls.TLSConfig | None = None,
) -> AgentHTTPServer:
    """Open the HTTP listener in degraded mode while the database is still unreachable.

    Only file-based dependencies exist yet, so the database-backed collaborators are stubs that never get a
    request: ``DatabaseDegraded`` refuses every database-backed API before they are touched.
    """
    from types import SimpleNamespace

    server = AgentHTTPServer(
        host=host,
        port=port,
        web_adapter=SimpleNamespace(),
        task_router=SimpleNamespace(),
        supervisor=SimpleNamespace(),
        runtime_root=runtime_root,
        operator_token=operator_token,
        dashboard_url=dashboard_url,
        ops_config=ops,
        degraded=state,
        tls_config=tls_config,
    )
    await server.start()
    return server


async def _wait_for_database(
    dsn: str, state: DatabaseDegraded, stop_event: asyncio.Event,
) -> bool:
    """Retry the unreachable database with capped exponential backoff.

    Returns True once it answers, False when ``stop_event`` fires first (a shutdown during the outage).
    The wait is interruptible on every retry boundary, so stopping the service never blocks for a full backoff.
    A failure that is not a typed unreachable error (a mid-episode configuration change) raises the same fatal
    pre-lease check error a cold start produces, instead of retrying a condition that cannot recover by itself.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            async with asyncio.timeout(backoff_delay(attempt)):
                await stop_event.wait()
        except TimeoutError:
            pass
        else:
            return False
        exc = await self_check.database_connection_error(dsn)
        if exc is None:
            return True
        if not self_check.is_unreachable_database_error(exc):
            raise StartupCheckFailed(
                self_check.format_checks([self_check.database_failure_check(dsn, exc)]))
        state.record_failure(
            type(exc).__name__, cause=self_check.redacted_database_cause(exc))


def _local_url(host: str, port: int) -> str:
    """This server's address for a client on the same machine: loopback when it listens on every address."""
    if host in ("", "0.0.0.0"):
        host = "127.0.0.1"
    elif host == "::":
        host = "::1"
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


async def _run_agent_system(
    *,
    ops: OpsConfig,
    runtime_root: Path,
    work_dir: Path,
    claude_bin: str = "claude",
    skip_backup: bool = False,
    runner_supervisor: RunnerSupervisor | None = None,
    tls_config: direct_tls.TLSConfig | None = None,
) -> None:
    """Own an opted-in or supplied runner, including when startup only partly completes."""
    kwargs: dict[str, Any] = dict(ops=ops, runtime_root=runtime_root, work_dir=work_dir,
                                  claude_bin=claude_bin, skip_backup=skip_backup,
                                  tls_config=tls_config)
    supervisors = [runner_supervisor] if runner_supervisor is not None else []
    sdk_manager = None
    runner_setup_seconds: float | None = None
    supervisors_owned = False
    try:
        if runner_supervisor is None:
            want_pi = ops.pi_runtime == "runner"
            want_dsh_acp = ops.dsh_runtime == "acp"
            want_dsh_runner = ops.dsh_runtime == "runner"
            want_dsh_sdk = ops.dsh_runtime == "sdk"
            if want_pi or want_dsh_acp or want_dsh_runner or want_dsh_sdk:
                from .runtimes import dsh_acp, dsh_runner, pi_runner
                from .runtimes.runner.node_probe import NodeProbe, probe_node_async

                runner_started = time.monotonic()
                logger.info("startup step: runner_supervisors")
                want_dsh_worker_runner = want_dsh_sdk and ops.dsh_sdk_worker == "on"
                need_node_probe = (
                    (want_pi and pi_runner.enable is pi_runner._DEFAULT_ENABLE)
                    or ((want_dsh_runner or want_dsh_worker_runner)
                        and dsh_runner.enable is dsh_runner._DEFAULT_ENABLE)
                )
                pi_executable: str = pi_runner.PiRuntime.default_executable
                shared_node: NodeProbe | None = None
                if want_pi and need_node_probe:
                    pi_result, node_result = await asyncio.gather(
                        pi_runner.configured_executable(ops.database_url),
                        probe_node_async(),
                        return_exceptions=True,
                    )
                    if isinstance(pi_result, pi_runner.PiRuntimeConflict):
                        raise StartupCheckFailed(str(pi_result)) from pi_result
                    if isinstance(pi_result, BaseException):
                        raise pi_result
                    if isinstance(node_result, BaseException):
                        raise node_result
                    pi_executable, shared_node = pi_result, node_result
                elif want_pi:
                    try:
                        pi_executable = await pi_runner.configured_executable(ops.database_url)
                    except pi_runner.PiRuntimeConflict as exc:
                        raise StartupCheckFailed(str(exc)) from exc
                elif need_node_probe:
                    shared_node = await probe_node_async()

                dsh_worker_supervisor: RunnerSupervisor | None = None

                async def _enable_dsh() -> RunnerSupervisor | None:
                    nonlocal sdk_manager, dsh_worker_supervisor
                    if want_dsh_acp:
                        await dsh_acp.enable_async(runtime_root)
                        return None
                    if want_dsh_runner:
                        return await dsh_runner.enable_async(runtime_root, node_probe=shared_node)
                    from .runtimes.dsh_sdk import enable as enable_dsh_sdk
                    worker = ops.dsh_sdk_worker == "on"
                    sup = (await dsh_runner.enable_async(runtime_root, node_probe=shared_node)
                           if worker else None)
                    dsh_worker_supervisor = sup
                    sdk_manager = await asyncio.to_thread(enable_dsh_sdk, runtime_root, worker=worker)
                    return sup

                tasks: list[Awaitable[RunnerSupervisor | None]] = []
                if want_pi:
                    tasks.append(pi_runner.enable_async(runtime_root, pi_executable, node_probe=shared_node))
                if want_dsh_acp or want_dsh_runner or want_dsh_sdk:
                    tasks.append(_enable_dsh())
                first_error: BaseException | None = None
                for result in await asyncio.gather(*tasks, return_exceptions=True):
                    if isinstance(result, BaseException):
                        if first_error is None:
                            first_error = result
                    elif result is not None:
                        supervisors.append(result)
                if dsh_worker_supervisor is not None and dsh_worker_supervisor not in supervisors:
                    supervisors.append(dsh_worker_supervisor)
                if first_error is not None:
                    raise first_error
                runner_setup_seconds = time.monotonic() - runner_started
        if runner_setup_seconds is not None:
            kwargs["runner_setup_seconds"] = runner_setup_seconds
        if not supervisors:
            await _run_agent_system_owned(**kwargs)
            return
        from ..db import close_pool
        async with contextlib.AsyncExitStack() as ownership:
            ownership.push_async_callback(close_pool)
            for supervisor in supervisors:
                ownership.push_async_callback(supervisor.stop)
            supervisors_owned = True
            await _run_agent_system_owned(**kwargs, runner_supervisors=tuple(supervisors), ownership=ownership)
            ownership.pop_all()  # The normal shutdown already stopped these owners and closed the database.
    finally:
        async with contextlib.AsyncExitStack() as cleanup:
            if sdk_manager is not None:
                cleanup.push_async_callback(sdk_manager.stop)
            if not supervisors_owned:
                for supervisor in supervisors:
                    cleanup.push_async_callback(supervisor.stop)


async def _run_agent_system_owned(
    *,
    ops: OpsConfig,
    runtime_root: Path,
    work_dir: Path,
    claude_bin: str = "claude",
    skip_backup: bool = False,
    runner_supervisors: tuple[RunnerSupervisor, ...] = (),
    ownership: contextlib.AsyncExitStack | None = None,
    exit_now: Callable[[int], Any] = os._exit,
    runner_setup_seconds: float | None = None,
    tls_config: direct_tls.TLSConfig | None = None,
) -> None:
    """Start the full agent system with the ops settings ``ops`` and run until interrupted."""

    from . import lanes_settings, session_routing

    previous_lanes = lanes_settings.enabled()
    previous_routing = session_routing.routing_enabled()
    previous_max_resident = session_routing.max_resident()
    loop_watch = LoopWatch(LoopWatchConfig(ops.loop_stack_seconds, ops.loop_count_seconds))
    loop_watch.start()  # Observe synchronous startup work before the first await.
    try:
        await _run_agent_system_watched(ops=ops, runtime_root=runtime_root, work_dir=work_dir,
                                        claude_bin=claude_bin, skip_backup=skip_backup,
                                        runner_supervisors=runner_supervisors, ownership=ownership,
                                        exit_now=exit_now, loop_watch=loop_watch,
                                        runner_setup_seconds=runner_setup_seconds,
                                        tls_config=tls_config)
    finally:
        # Startup loads process-wide routing settings; keep later serves independent, even after a failed start.
        lanes_settings.set_enabled(previous_lanes)
        session_routing.set_routing_enabled(previous_routing)
        session_routing.set_max_resident(previous_max_resident)
        await loop_watch.stop()


async def _run_agent_system_watched(
    *, ops: OpsConfig, runtime_root: Path, work_dir: Path, claude_bin: str,
    skip_backup: bool, runner_supervisors: tuple[RunnerSupervisor, ...],
    ownership: contextlib.AsyncExitStack | None, exit_now: Callable[[int], Any],
    loop_watch: LoopWatch, runner_setup_seconds: float | None = None,
    tls_config: direct_tls.TLSConfig | None = None,
) -> None:
    # --- Database (required) ---
    from ..db import init_pool, ensure_schema, close_pool
    from .runtimes.runner import turn as runner_turn

    runner_turn.reset_service_shutdown()
    from . import chat_settings, links, operator_notes, persona, projects, scheduler_settings, waits
    from . import git_confinement, git_jail, manager_work_dir
    from .runtimes import instructions
    host, port = ops.host, ops.port
    dashboard_url = links.dashboard_url(host=host, port=port, public_url=ops.public_url)
    operator_notes.configure_root(ops.operator_notes_root)
    projects.configure_root(ops.projects_root)
    instructions.configure_runtime_root(runtime_root)
    git_jail.configure(runtime_root, ops.path, ops.projects_root)
    git_confinement.serving()
    from .. import _PROCESS_STARTED_AT
    startup = _StartupSteps(_PROCESS_STARTED_AT)
    if runner_setup_seconds is not None:
        startup.steps["imports"] = max(0.0, startup.steps["imports"] - runner_setup_seconds)
        startup.steps["runner_supervisors"] = runner_setup_seconds
    manager_work_base: Path | None = None
    if ops.manager_work_dir:
        try:
            manager_work_base = manager_work_dir.validate(Path(ops.manager_work_dir), runtime_root)
        except manager_work_dir.ManagerWorkDirError as exc:
            raise StartupCheckFailed(str(exc)) from None
        logger.info("manager work dir base=%s", manager_work_base)
    if ops.projects_root:
        logger.info("projects root=%s", ops.projects_root)
    else:
        logger.info("projects root unset")

    with startup.measure("operator_token"):
        from . import operator_auth
        try:
            operator_token = operator_auth.ensure_token(runtime_root)
        except operator_auth.OperatorTokenError as exc:
            raise StartupCheckFailed(str(exc)) from None

    dsn = ops.database_url
    # Set inside the degraded branch to the already-listening server, which the full start-up then reuses.
    http_server: AgentHTTPServer | None = None
    # One gate for this start. The degraded path creates it and leaves it closed; the healthy path opens it
    # with the early stop handlers. A later construction would close it again.
    outbound_gate: OutboundStartupGate | None = None
    with startup.measure("database_check"):
        database_check = await self_check.check_database(dsn)
    if database_check.status != self_check.OK:
        # Only a typed unreachable database may enter the degraded retry state. A configuration error (wrong
        # credentials, missing database, malformed DSN) cannot recover by retrying, so it keeps the old fatal
        # exit with the identical redacted message; a FAIL check carrying no exception fails closed the same way.
        if not self_check.is_unreachable_database_error(database_check.error):
            raise StartupCheckFailed(self_check.format_checks([database_check]))
        # The database is not reachable: stay up in a typed degraded state instead of exiting and letting a
        # service manager restart us into the same failure. The listener answers liveness; nothing database-backed
        # starts (no lease, no pool) until the database answers again, then the normal start-up runs unchanged.
        degraded_state = DatabaseDegraded.begin(
            cause=self_check.redacted_database_cause(database_check.error))
        degraded_stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        # Install the shutdown handlers before the listener accepts: a signal that lands the moment the port
        # is open must start a graceful shutdown, not hit the default disposition and kill the process.
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop_signal_handler(degraded_stop))
        # Leave the gate closed. Nothing here sends; a waiter that outlasts the deadline opens it by fallback.
        outbound_gate = OutboundStartupGate()
        http_server = await _start_degraded_listener(
            ops=ops, host=host, port=port, runtime_root=runtime_root,
            operator_token=operator_token, dashboard_url=dashboard_url, state=degraded_state,
            tls_config=tls_config)
        try:
            database_came_back = await _wait_for_database(dsn, degraded_state, degraded_stop)
            if not database_came_back:
                await http_server.stop()
                return
            degraded_state.recovered()
        except BaseException:
            await http_server.stop()
            raise
        finally:
            # These handlers shadow the process defaults and point at an event nobody awaits once the episode
            # ends; remove them so a signal during the remaining start-up behaves like a healthy start's (the
            # default disposition until normal start-up takes ownership of SIGINT and SIGTERM).
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)
        # Re-run the same check the healthy path runs: its Check feeds the status API and advisory checks.
        with startup.measure("database_check"):
            database_check = await self_check.check_database(dsn)
        if database_check.status != self_check.OK:
            raise StartupCheckFailed(self_check.format_checks([database_check]))
    fence = Fence(exit_now=exit_now, runtime_root=runtime_root)
    # Kept until the interrupted tasks are scheduled: a start that fails first leaves it for the next one.
    overload_exit = overload_recovery.read(runtime_root, consume=False)
    if overload_exit is not None:
        logger.warning("the previous server exited after losing its control plane lock (%s; load per CPU %.2f then)",
                       overload_exit.kind, overload_exit.load_per_cpu)
    lease = None
    manifest_prewarm: asyncio.Task[Any] | None = None
    runtime_warm: asyncio.Task[None] | None = None
    dsh_warm: asyncio.Task[Any] | None = None
    grok_warm: asyncio.Task[Any] | None = None
    deferred_runtime_warms: list[Any] = []
    advisory_checks: asyncio.Task[None] | None = None
    delayed_carry_on: list[asyncio.Task[None]] = []
    control = None
    recognition_service: intent_recognition.IntentRecognitions | None = None
    memory_writer: MemoryWriteService | None = None
    memory_drafter: MemoryDraftService | None = None
    memory_retro_service: MemoryRetroService | None = None
    memory_push_service: MemoryPushService | None = None
    bot_memory_tidy_service: Any = None
    mode = ShutdownMode.END_RUNS
    startup_signal_previous: list[tuple[int, Any]] = []
    running_signals: set[signal.Signals] = set()
    drain = DrainState()  # Drain is never stored across starts.
    loop = asyncio.get_running_loop()
    startup_task = asyncio.current_task()
    assert startup_task is not None
    starting = True
    stop_event = asyncio.Event()
    shutdown_timer: asyncio.TimerHandle | None = None
    bus = registry = supervisor = fleet = worker_pool = task_managers = live_workers = specialist_distill = None
    scheduler = gate_reminders = container_steward = gate_courier = None
    failure_service = wait_service = completion_service = source_service = None
    intent_rule_service = intent_push_service = reminder_service = None
    idle_check_service = morning_brief_service = metrics_alert_service = ledger_reconciler = None
    entity_watch_poller: EntityWatchPoller | None = None
    work_items_sweeper: WorkItemWakeSweeper | None = None
    bot_collab_outbox_reconciler: _BotCollabOutboxReconciler | None = None
    automation_engine: AutomationEngine | None = None
    lazy_starters: list[asyncio.Task[Any]] = []
    explorers = consults = end_explorers = stop_port_forwards_task_ended = proxy_checks = channel_checks = None

    def prepare_stop(sig: int, *, during_startup: bool) -> None:
        nonlocal mode, shutdown_timer
        mode = shutdown_mode(keeper_on=lease is not None, drain=drain, sig=sig)
        logger.info("shutdown mode=%s", mode)
        runner_turn.begin_service_shutdown()
        if registry is not None:
            registry.prepare_stop_all()
        if during_startup:
            shutdown_timer = loop.call_later(SHUTDOWN_DEADLINE_SEC, fence.exit, 1)
            if bus is not None:
                bus.mark_send_returned()
            if registry is not None:
                registry.cancel_outbound()
            startup_task.cancel()

    def check_starting() -> None:
        # Some startup coroutines handle cancellation and return normally.
        if stop_event.is_set():
            raise asyncio.CancelledError

    def stop_callback(sig: int, *, during_startup: bool) -> Callable[[], None]:
        return stop_signal_handler(stop_event, exit_now=fence.exit,
                                   prepare_stop=lambda: prepare_stop(sig, during_startup=during_startup))

    async def stop_component(component: Any, method: str = "stop", **kwargs: Any) -> None:
        if component is not None:
            await getattr(component, method)(**kwargs)

    async def shut_down() -> None:
        from ..db import tasks as task_rows
        from . import failure_handling, intent_rule_engine, managers_api, vault_obs_srv
        from .llmrec.control import install
        from .ops import optional_capabilities
        from .room import stop_run_session_sweep
        from .runtimes.warm_pool import default_warm_pool

        await stop_recording_and_channel_checks(proxy_checks, channel_checks)
        await optional_capabilities.shutdown_browser_runtime()
        # Before any agent closes its runner turn: those waits add to the downtime of this stop.
        runner_turn.begin_service_shutdown()
        stop_run_session_sweep()
        await stop_component(task_managers, "shutdown")
        await cancel_tasks([manifest_prewarm, runtime_warm, dsh_warm, grok_warm, *lazy_starters])
        await stop_advisory_checks(advisory_checks)
        if mode is ShutdownMode.DETACH_KEPT:
            await stop_component(worker_pool, "detach_kept", epoch=lease.epoch)
            await stop_component(explorers, epoch=lease.epoch)
            if control is not None:
                await control.close(handover=True)
        if end_explorers in task_rows.task_ended_listeners:
            task_rows.task_ended_listeners.remove(end_explorers)
        if stop_port_forwards_task_ended in task_rows.task_ended_listeners:
            task_rows.task_ended_listeners.remove(stop_port_forwards_task_ended)
        logger.info("shutting down agent system...")
        await cancel_tasks(delayed_carry_on)
        await cancel_tasks(lazy_starters)
        if mode is not ShutdownMode.DETACH_KEPT:
            await stop_component(explorers)
        await stop_component(consults)
        await stop_component(gate_reminders)
        # Cancel and reap in-flight wait checks before stopping agents and their bus.
        await stop_component(wait_service)
        await stop_component(completion_service)
        await stop_component(source_service)
        await stop_component(recognition_service)
        await stop_component(intent_rule_service)
        intent_rule_engine.install(None)
        await stop_component(intent_push_service)
        await stop_component(memory_drafter)
        await stop_component(memory_retro_service)
        await stop_component(bot_memory_tidy_service)
        await stop_component(memory_push_service)
        await stop_component(memory_writer)
        await stop_component(reminder_service)
        await stop_component(idle_check_service)
        await stop_component(metrics_alert_service)
        await stop_component(morning_brief_service)
        await stop_component(ledger_reconciler)
        await stop_component(entity_watch_poller)
        await stop_component(work_items_sweeper)
        await stop_component(bot_collab_outbox_reconciler)
        await stop_component(automation_engine)
        await stop_component(gate_courier)
        task_containers.install(None)
        await stop_component(container_steward)
        await stop_component(scheduler)
        await stop_component(http_server)
        projects.set_live_workers(None)
        await stop_component(specialist_distill)
        await stop_component(live_workers, "stop_all")
        await stop_component(fleet)
        await stop_component(supervisor, "stop_all")
        await default_warm_pool().close_all()
        for runner_supervisor in runner_supervisors:
            await runner_supervisor.stop()
        try:
            from . import remote_worktree as _remote_worktree
            await _remote_worktree.get_port_forward_manager().shutdown()
        except Exception:
            logger.warning("remote port forward shutdown failed", exc_info=True)
        try:
            from . import credential_broker as _credential_broker
            await _credential_broker.stop_global_broker()
        except Exception:
            logger.warning("credential broker shutdown failed", exc_info=True)
        await admission.stop()
        await stop_component(failure_service, "close")
        admission.configure_recovery_recheck(None)
        failure_handling.configure(None)
        await stop_component(registry, "stop_all")
        if bus is not None:
            bus.mark_send_returned()
        await stop_component(bus, "shutdown")
        if control is not None:
            await control.close(handover=mode is ShutdownMode.DETACH_KEPT)
        try:
            await vault_obs_srv.aclose()
        except Exception:
            logger.warning("failed to close obs-srv client during shutdown", exc_info=True)
        await close_pool()
        if lease is not None:
            await lease.release()
        managers_api.set_change_listener(None)
        install(None)
        logger.info("agent system stopped")

    async def clean_up_failed_start() -> None:
        from . import managers_api, vault_obs_srv
        from .llmrec.control import install
        from .ops import optional_capabilities
        from .room import stop_run_session_sweep
        from .runtimes.warm_pool import default_warm_pool

        await stop_recording_and_channel_checks(proxy_checks, channel_checks)
        await optional_capabilities.shutdown_browser_runtime()
        try:
            from . import remote_worktree as _remote_worktree
            await _remote_worktree.get_port_forward_manager().shutdown()
        except Exception:
            logger.warning("remote port forward shutdown failed during startup cleanup", exc_info=True)
        await cancel_tasks([manifest_prewarm, runtime_warm, dsh_warm, grok_warm, *lazy_starters])
        try:
            await default_warm_pool().close_all()
        except Exception:
            logger.warning("warm ACP pool shutdown failed during startup cleanup", exc_info=True)
        stop_run_session_sweep()
        managers_api.set_change_listener(None)
        install(None)
        if control is not None:
            try:
                await control.close(handover=mode is ShutdownMode.DETACH_KEPT)
            except Exception:
                logger.warning("request recording proxy shutdown failed", exc_info=True)
        if advisory_checks is not None:
            await stop_advisory_checks(advisory_checks)
        try:
            if recognition_service is not None:
                await recognition_service.stop()
            if memory_drafter is not None:
                await memory_drafter.stop()
            if memory_retro_service is not None:
                await memory_retro_service.stop()
            if memory_push_service is not None:
                await memory_push_service.stop()
            if memory_writer is not None:
                await memory_writer.stop()
            if entity_watch_poller is not None:
                await entity_watch_poller.stop()
            if work_items_sweeper is not None:
                await work_items_sweeper.stop()
            if bot_collab_outbox_reconciler is not None:
                await bot_collab_outbox_reconciler.stop()
            if automation_engine is not None:
                await automation_engine.stop()
            if http_server is not None:
                await http_server.stop()
        finally:
            try:
                await vault_obs_srv.aclose()
            except Exception:
                logger.warning("vault obs-srv client close failed", exc_info=True)
            try:
                await close_pool()
            finally:
                if lease is not None:
                    await lease.release()

    try:
        if outbound_gate is None:
            outbound_gate = OutboundStartupGate()

        def receive_stop(signum: int, _frame: Any) -> None:
            loop.call_soon_threadsafe(stop_callback(signum, during_startup=starting))

        for sig in (signal.SIGINT, signal.SIGTERM):
            startup_signal_previous.append((sig, signal.getsignal(sig)))
            signal.signal(sig, receive_stop)
        # Open in this turn, before any await. Replay, adapters, HTTP, and cost notices all send after this.
        # A fallback that already opened the degraded gate makes this a no-op, so the log keeps that one reason.
        outbound_gate.release()
        from .. import components

        manifest_prewarm = asyncio.create_task(components.prepare_loaded_manifest(), name="code-manifest-prewarm")

        if ops.keeper_mode is KeeperMode.ON:
            with startup.measure("lease"):
                try:
                    lease = await ControlPlaneLease.acquire(dsn, on_lost=fence.lost, loop_watch=loop_watch)
                except LockHeld as exc:
                    raise StartupCheckFailed(
                        f"another looper serve already runs on this database: {exc.holder.describe()}. "
                        "Stop it first: one database runs one control plane.") from None
                fence.lease = lease
                lease.on_restart = fence.restart
                lease.on_recovered = lambda seconds, paused: delayed_carry_on.append(
                    asyncio.ensure_future(overload_recovery.note_lease_episode(seconds, paused)))
        if ops.keeper_mode is KeeperMode.ON:
            n = len(str(runtime_root / keeper.RUNS_DIR / ("reviewer-" + "0" * 12) / keeper.SOCKET).encode())
            if n > keeper.SOCKET_PATH_MAX:
                raise StartupCheckFailed(
                    f"the runtime root is too long for keeper sockets ({n} > 103 bytes): "
                    'use a shorter --runtime-root, or set [agent_host] keeper = "off"')
        with startup.measure("pool"):
            pool = await init_pool(dsn)
        with startup.measure("claude_settings_cleanup"):
            from .claude_cli import clear_private_settings
            removed = await asyncio.to_thread(clear_private_settings, runtime_root)
            logger.info("Removed %d private Claude settings files", removed)
        with startup.measure("schema"):
            await _back_up_before_schema_change(pool, ops, runtime_root, skip_backup=skip_backup)
            await ensure_schema(pool)
        if lease is not None:
            with startup.measure("epoch"):
                epoch = await lease.bump_epoch()
            logger.info("control plane epoch=%d", epoch)
        with startup.measure("settings"):
            try:
                from . import lanes_settings, session_tools_settings, task_conversations_settings
                from .channels import down_alert_settings
                results = await asyncio.gather(
                    scheduler_settings.load(),
                    waits.load(),
                    chat_settings.load(),
                    lanes_settings.load(),
                    session_tools_settings.load(),
                    task_conversations_settings.load(),
                    git_confinement.load(),
                    admission.initialize(),
                    host_admission.initialize(),
                    persona.load(),
                    down_alert_settings.load(),
                    return_exceptions=True,
                )
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
                await git_confinement.load_profile_denies(runtime_root, ops.path)
                await git_confinement.report_unconfined()
            except ValueError as exc:
                raise StartupCheckFailed(str(exc)) from None

        with startup.measure("seed_configs"):
            await seed_role_configs(pool)
            await seed_channel_configs(pool)

        # A built-in runtime for each other runtime type this machine has (Codex or OMP, when on PATH).
        with startup.measure("runtimes"):
            from .profile_registry import register_found_runtimes
            try:
                if found := await register_found_runtimes(defer_warm=deferred_runtime_warms):
                    logger.info("registered the built-in runtime(s) %s", ", ".join(found))
            except Exception:
                logger.warning("could not register the runtimes found on PATH", exc_info=True)

        # Before any task resumes or agent launches: end the agents a previous server that crashed or was killed
        # left running, then record this server's.
        with startup.measure("process_sweep"):
            from . import proc_tree
            try:
                await proc_tree.sweep(runtime_root)
            except Exception:
                logger.exception("could not sweep the agents a previous server left running")

        with startup.measure("acceptance_recovery"):
            from .acceptance_runner import recover

            await recover(runtime_root)

        # Warm the interpreter's snapshot before kept adoption or HTTP startup can need it.
        with startup.measure("code_manifest"):
            await manifest_prewarm

        # The tasks the previous server was running: they carry on once the agents are up, or are stopped now.
        with startup.measure("kept_scan"):
            left_running = await tasks_left_running(pool)
            from . import kept_dirs
            from .ops.subagents import kept_explorer_records
            explorer_records = await kept_explorer_records(runtime_root, pool) if lease is not None else {}
            try:
                scan = await kept_dirs.scan_at_start(runtime_root, epoch=epoch if lease is not None else None,
                    resumable=left_running.resumable, pool=pool,
                    **({"reserved_runs": set(explorer_records)} if explorer_records else {}))
            except OSError as exc:
                raise StartupCheckFailed(f"cannot tell whether kept runs are still running: {exc}") from exc
        # The runs the previous server did not see end: nothing runs yet, so every record still running is one.
        with startup.measure("end_unfinished_records"):
            from ..db.llm_records import end_unfinished_records
            if unfinished := await end_unfinished_records(pool=pool, keep=[*scan.record_ids, *explorer_records.values()]):
                logger.info("ended %d run record(s) a previous server left running as interrupted", unfinished)

        with startup.measure("llmrec"):
            from .llmrec.control import ProxyControl, install
            control = None
            try:
                from ..db import system_settings
                values = await system_settings.get_settings(["llmrec.enabled", "llmrec.include_oauth"], pool=pool)
                control = ProxyControl(runtime_root, dsn, enabled=values.get("llmrec.enabled", "true") == "true",
                                       include_oauth=values.get("llmrec.include_oauth") == "true")
                fence.recording_proxy = control
                install(control)
                await control.at_start(scan.record_ids)
            except Exception:
                logger.warning("request recording could not initialize", exc_info=True)

        # The step worktrees no task keeps any more (after the orphaned tasks stopped: those keep their unmerged ones).
        with startup.measure("step_worktrees"):
            from . import step_workspaces
            try:
                if swept := await step_workspaces.sweep(runtime_root):
                    logger.info("removed %d step worktree(s) no task keeps", swept)
            except Exception:
                logger.exception("could not sweep the step worktrees")
        # Then the tasks' own worktrees (the step worktrees are of them): those of completed or deleted tasks go, their
        # branches stay.
        with startup.measure("task_worktrees"):
            from . import task_workspaces
            try:
                if swept := await task_workspaces.sweep(runtime_root):
                    logger.info("removed %d task worktree(s) of tasks that ended", swept)
            except Exception:
                logger.exception("could not sweep the task worktrees")

        from . import task_conversations_settings, task_manager_settings
        from . import operator_mcp
        from .tiers.task_manager import TaskManagerPool
        await task_manager_settings.seed_defaults(pool=pool)
        try:
            if swept := await asyncio.to_thread(operator_mcp.sweep_orphans, runtime_root):
                logger.info("removed %d task Manager MCP configuration(s) a crashed server left", swept)
        except Exception:
            logger.exception("could not sweep the task Manager MCP configurations")
        task_managers = TaskManagerPool(runtime_root, claude_bin,
                                        max_resident=task_conversations_settings.max_resident,
                                        config_file=ops.path)
        _wire_pool_drain(drain, task_managers, _task_managers_drain_snapshot)
        if ownership is not None:
            ownership.push_async_callback(task_managers.shutdown)

        # A Codex, Grok or coco login that forked in a run the previous server did not see end (before the session
        # directories it may be in are reclaimed).
        from .runtimes import coco_login, codex_login, grok_login

        async def _inspect_login(login: Any, label: str) -> None:
            with startup.measure(f"{label.lower()}_login"):
                try:
                    if problem := await login.inspect_at_start(runtime_root):
                        logger.warning("%s", problem)
                except Exception:
                    logger.warning("could not inspect the %s homes for a forked login", label, exc_info=True)

        login_tasks = [
            asyncio.create_task(_inspect_login(login, label), name=f"login-inspect-{label.lower()}")
            for login, label in ((codex_login, "Codex"), (grok_login, "Grok"), (coco_login, "coco"))
        ]
        try:
            await asyncio.gather(*login_tasks)
        except asyncio.CancelledError:
            for task in login_tasks:
                task.cancel()
            drain_task = asyncio.gather(*login_tasks, return_exceptions=True)
            while True:
                try:
                    await asyncio.shield(drain_task)
                    break
                except asyncio.CancelledError:
                    pass
            raise

        # Before any agent launches: remove the read-only copies of replaced or
        # deleted content that no running process mounts.
        with startup.measure("reclaim_unused"):
            from .read_only_copies import reclaim_unused
            await reclaim_unused(runtime_root)
        # Kept run sessions of tasks that are gone or ended over a week ago.
        # Resolve the keep set and rename expired directories aside before HTTP
        # listens and before any task can be created or resumed. Only that rename
        # is in the run_sessions timing. Deletion of the renamed directories
        # starts after listening. A failure to read the keep set moves nothing
        # and deletes nothing.
        keep_sessions = None
        with startup.measure("run_sessions"):
            from .room import RUN_SESSIONS_KEPT_DAYS, stage_expired_run_sessions
            try:
                from ..db import room as db_room
                keep_sessions = await db_room.tasks_keeping_sessions(days=RUN_SESSIONS_KEPT_DAYS)
            except Exception:
                logger.warning("could not remove the kept sessions of ended tasks", exc_info=True)
            else:
                try:
                    await asyncio.to_thread(stage_expired_run_sessions, runtime_root, keep_sessions)
                except Exception:
                    logger.warning("could not move expired run sessions aside", exc_info=True)

        logger.info("database initialised")

        with startup.measure("agent_setup"):
            broadcaster = Broadcaster()

            bus = MessageBus(runtime_root=runtime_root)
            if ownership is not None:
                ownership.push_async_callback(bus.shutdown)
            supervisor = AgentSupervisor(bus=bus, runtime_root=runtime_root, startup_checkpoint=check_starting,
                                         owns_bus=False)
            if ownership is not None:
                ownership.push_async_callback(supervisor.stop_all)
            assert outbound_gate is not None
            registry = ChannelRegistry(bus=bus)
            if hasattr(registry, "configure_routing"):
                registry.configure_routing(runtime_root=runtime_root, claude_bin=claude_bin)
            registry.outbound_gate = outbound_gate
            body_delivery.bind_channels(registry, bus=bus, dashboard_url=dashboard_url)

        # Dispatch a signal queued during synchronous construction before any adapter starts.
        await asyncio.sleep(0)
        check_starting()

        # --- Channel Adapters ---

        with startup.measure("channel:web"):
            web_adapter = WebChannelAdapter(host=host, port=port)
            await registry.register(web_adapter)
            check_starting()

        # Every enabled bot runs as its own adapter (RFC §9.1), read once at startup.
        with startup.measure("channel_configs"):
            bot_rows = await _enabled_bot_rows()
            lark_enabled = any(r["channel_type"] == "lark" for r in bot_rows)

        # --- Agent Tiers ---

        with startup.measure("agent_tiers"):
            default_work_dir = work_dir
            if manager_work_base is not None:
                default_work_dir = manager_work_dir.manager_dir(manager_work_base, DEFAULT_MANAGER_ID, runtime_root)
            manager_shell_sandbox.configure(default_work_dir, runtime_root)
            manager_config = ManagerConfig(
                claude_bin=claude_bin,
                work_dir=work_dir,
                work_dir_base=manager_work_base,
                source_dir=manager_work_dir.source_dir() if manager_work_base is not None else None,
                ops_file=ops.path,
                http_ready=asyncio.Event(),
                dashboard_url=dashboard_url,
            )

            # It fires the schedules once the agents and the HTTP server are up, and hears from the TaskRouter when a
            # task ends, to record a scheduled run's outcome.
            admission.configure_drain(lambda: drain.draining)
            drain.add_waker(lambda: asyncio.create_task(admission.wake()))
            scheduler = Scheduler(bus=bus, sender=registry.notify_outcome, dashboard_url=dashboard_url,
                                  runtime_root=runtime_root, drain=drain, poster=registry.post,
                                  claude_bin=claude_bin, own_apps=own_bot_app_ids,
                                  message_backup=db_backup.message_backup_for(ops, runtime_root),
                                  broadcaster=broadcaster)
            from . import cost_guard

            await cost_guard.initialize(day_start=scheduler.day_start, pool=pool)
            bus.subscribe_topic(MessageType.USER_MESSAGE, scheduler.observe_user)
            # The advisor's alerts go to the operator's chat through the same channels.
            from . import advisor_alerts, chat_scope_alerts, outbound_hook, usage_windows
            advisor_alerts.configure(registry.notify)
            chat_scope_alerts.configure(registry.notify)
            from . import admission_notices
            admission_notices.configure(registry.notify, receipt_sender=registry.post)
            # So does the daily note that skill proposals wait for the operator (names and reasons, never content).
            from . import skill_proposal_notice
            skill_proposal_notice.configure(registry.notify, dashboard_url=dashboard_url)
            usage_windows.configure(registry.notify)
            # So do the outbound review's block notices; its switch is read once here, and kept by its operations.
            outbound_hook.configure(registry.notify)
            await outbound_hook.enabled()
            # It notes the user gates that have waited for the user for their project's reminder interval; the courier
            # posts what the gates' discussions say to the chats their tasks came from.
            gate_reminders = GateReminders()
            container_steward = task_containers.Steward(runtime_root=runtime_root)
            task_containers.install(container_steward)  # stop, restart, end and delete only queue events for it
            container_steward.start()
            gate_courier = GateCourier(registry.post, dashboard_url=dashboard_url, post_card=registry.post_card)
            from . import memory_lessons
            await memory_lessons.load()
            memory_retro_service = MemoryRetroService(runtime_root, drain=drain, claude_bin=claude_bin,
                                                      sender=registry.notify)
            task_router = TaskRouter(runtime_root=runtime_root, broadcaster=broadcaster, claude_bin=claude_bin,
                                     on_task_end=terminal_listener(scheduler.task_ended, memory_retro_service),
                                     dashboard_url=dashboard_url)
            from . import failure_handling, failure_notices, failures

            async def failure_event(task_id, payload):
                if payload.get("event") == "failure_hold_released" and payload.get("action") == "stop":
                    await bus.publish(MessageEnvelope.create(source=TASK_ROUTER_ADDRESS,
                        target=TASK_ROUTER_ADDRESS, message_type=MessageType.TASK_STOP,
                        payload={"task_id": task_id}))
                    return
                await bus.publish(MessageEnvelope.create(source=TASK_ROUTER_ADDRESS,
                    target=planner_address(task_id), message_type=MessageType.SYSTEM_EVENT, payload=payload))
                if payload.get("event") in ("failure_hold_opened", "failure_hold_reminder"):
                    await failure_notices.notify(task_id, payload, post=registry.post)

            failure_service = failure_handling.FailureHandlingService(pool=pool, publish=failure_event,
                mode=await failures.typing_mode(pool=pool))
            failure_handling.configure(failure_service)
            await failure_service.prepare_restore()
            admission.configure_recovery_recheck(failure_service.recheck)
            wait_service = WaitService(bus=bus, has_planner=task_router.has_planner, dashboard_url=dashboard_url, drain=drain)
            from . import completion_events
            completion_events.set_scheduler(scheduler)
            from .message_collect_lark import LarkUserCollector
            from .message_stream_alerts import SourceAlerts
            source_service = SourceService(drain=drain, own_apps=own_bot_app_ids,
                collector_backend=LarkUserCollector(), alerts=SourceAlerts(registry.post))
            intent_push_service = IntentPushService(registry, drain=drain)
            recognition_service = intent_recognition.IntentRecognitions(
                registry, runtime_root=runtime_root, claude_bin=claude_bin, drain=drain)
            await recognition_service.start()
            check_starting()
            intent_recognition.install(recognition_service)
            memory_writer = MemoryWriteService(runtime_root=runtime_root, drain=drain)
            memory_push_service = MemoryPushService(registry, drain=drain, dashboard_url=dashboard_url)
            memory_drafter = MemoryDraftService(runtime_root, drain=drain, claude_bin=claude_bin, sender=registry.notify)
            from .bot_memory_tidy import BotMemoryTidyService
            bot_memory_tidy_service = BotMemoryTidyService(runtime_root, drain=drain, claude_bin=claude_bin)
            drain.add_source(lambda: {"starting": memory_writer.drain_waiting() + memory_drafter.drain_waiting() +
                                      memory_retro_service.drain_waiting() + bot_memory_tidy_service.drain_waiting()})
            reminder_service = ReminderService(registry, drain=drain)
            ledger_reconciler = LedgerReconciler()
            entity_watch_poller = EntityWatchPoller.from_env()
            automation_engine = AutomationEngine(broadcaster=broadcaster)
            supervisor.register(task_router)

            worker_config = WorkerConfig(claude_bin=claude_bin)
            worker_pool = WorkerPool(config=worker_config, runtime_root=runtime_root, drain=drain,
                                     keeper=KeeperSettings(epoch) if lease is not None else None,
                                     on_stale=lease.lose if lease is not None else None,
                                     confinement_host=WorkerConfinementHost(ops.path, ops.database_url, port))
            worker_pool.set_candidates(scan.candidates)
            worker_pool._ended_at_start.update(scan.ended)
            if scan.finished_before_start:
                worker_pool._finished_before_start = (
                    getattr(worker_pool, "_finished_before_start", 0) + scan.finished_before_start
                )
            from . import step_receipts
            replay_observer = getattr(worker_pool, "record_replayed_receipt", None)
            if callable(replay_observer):
                step_receipts.set_replay_observer(replay_observer)
                if ownership is not None:
                    ownership.callback(step_receipts.set_replay_observer, None)
            try:
                pending_receipts = await step_receipts.list_pending_for_startup(
                    task_ids=list(left_running.resumable) if left_running.resumable else None,
                    pool=pool,
                )
                if pending_receipts:
                    logger.info(
                        "found %d persisted step result receipt(s) awaiting transactional replay at startup",
                        len(pending_receipts),
                    )
                purged = await step_receipts.purge_expired(pool=pool)
                if purged:
                    logger.info("purged %d expired applied step result receipt(s)", purged)
            except Exception:
                logger.warning("step result receipt startup check failed", exc_info=True)
            if lease is not None:
                task_router.adopter = worker_pool.adopt
            fence.worker_pool = worker_pool
            supervisor.register(worker_pool)

            # The Manager's platform tools: its MCP server reaches this server with a token made now. Each task's Planner
            # has its own, with a token for its task made when it starts.
            from .live_workers import LiveWorkerPool
            from .ops.planner import PlannerOps
            from .ops.service import Platform
            from .specialist_memory_distill import SpecialistMemoryDistillService
            from . import managers_api
            from .managers import ManagerFleet
            specialist_distill = SpecialistMemoryDistillService(runtime_root=runtime_root, claude_bin=claude_bin)
            await specialist_distill.start()
            if ownership is not None:
                ownership.push_async_callback(specialist_distill.stop)
            live_workers = LiveWorkerPool(
                runtime_root=runtime_root, bus=bus, broadcaster=broadcaster, memory_distill=specialist_distill,
            )
            _wire_pool_drain(drain, live_workers, _live_workers_drain_snapshot)
            live_workers.scheduler = scheduler
            scheduler._live_workers = live_workers
            projects.set_live_workers(live_workers)
            if ownership is not None:
                ownership.push_async_callback(live_workers.stop_all)
            platform = Platform(bus=bus, task_router=task_router, worker_pool=worker_pool, manager=None,
                                supervisor=supervisor, scheduler=scheduler, runtime_root=runtime_root,
                                live_workers=live_workers)
            tools_ready = asyncio.Event()
            fleet = ManagerFleet(platform=platform, supervisor=supervisor, runtime_root=runtime_root,
                                 url=_local_url(host, port), config=manager_config, broadcaster=broadcaster, drain=drain,
                                 tools_ready=tools_ready, read_quote=registry.read_quote)
            live_workers.coordinator_stopper = fleet.stop_coordinator_session
            if ownership is not None:
                ownership.push_async_callback(fleet.stop)
            task_router.manager_running = fleet.is_running
            # An idle_only schedule skips a firing while its Manager answers a message.
            scheduler.manager_busy = lambda manager_id: bool((agent := fleet.get(manager_id)) is not None
                                                             and agent.busy)
            await fleet.load()
            morning_brief_service = MorningBriefService(registry, drain=drain, managers=fleet, dashboard_url=dashboard_url)
            metrics_alert_service = MetricsAlertService(registry)
            from .completion_service import CompletionService
            completion_service = CompletionService(
                bus=bus, manager_running=fleet.is_running, drain=drain, outbound_gate=outbound_gate,
                running_managers=lambda: [agent.agent_id for agent in fleet.agents()])
        # Start receiving only once every enabled Manager is known, so backlog is not lost or sent to a disabled one.
        check_starting()
        await _register_bots(registry, bot_rows, runtime_root, fleet.is_running, ("telegram",),
                             stop_chat=fleet.stop_chat, startup=startup)
        check_starting()
        await _register_bots(registry, bot_rows, runtime_root, fleet.is_running, ("lark", "lark_bot"),
                             stop_chat=fleet.stop_chat, startup=startup)
        check_starting()
        from . import cost_alerts, cost_holds
        cost_alerts.configure(registry.notify, dashboard_url=dashboard_url)
        # The web adapter is registered long before these bots. Send only after every adapter is registered:
        # a Telegram or Lark question sent earlier is "not running" and stays unsent. The gate is already open.
        # A later unanswered pass retries a send that still fails.
        cost_holds.configure(platform, sender=registry.notify, poster=registry.post, dashboard_url=dashboard_url)

        async def recover_cost_questions() -> None:
            # The first unanswered check can retry these same questions. Run recovery
            # first, in the scheduler's own background task, after writes may proceed.
            await outbound_gate.wait_until_open()
            await cost_holds.resume_unanswered_questions(pool=pool)

        scheduler.before_first_tick = recover_cost_questions
        check_starting()

        # Receive and persist backlog before listening. Managers wait for HTTP readiness;
        # advisory checks run afterwards and only warn here and on system/status.
        with startup.measure("http_setup"):
            checks = [database_check.to_dict(), *(check.to_dict() for group in _pending_advisory_checks() for check in group)]

            manager = fleet.default
            manager_ops = fleet.ops("manager")
            async def _on_manager_change(manager_id: str) -> None:
                registry.invalidate_manager_info()
                await fleet.apply(manager_id)

            managers_api.set_change_listener(_on_manager_change)
            platform = dataclasses.replace(platform, manager=manager, managers=fleet)
            from .ops.clients import ClientOps
            client_ops = ClientOps(platform)
            planner_ops = PlannerOps(platform, url=_local_url(host, port), dashboard_url=dashboard_url)
            from .ops.task_manager import TaskManagerOps
            task_manager_ops = TaskManagerOps(platform, url=_local_url(host, port))
            task_managers.ops = task_manager_ops
            task_router.planner_ops = planner_ops
            # Each task's agent room: its Planner's tools (with its token) and its runs' (each with a token of its own).
            from .ops.room import RoomOps
            from .room import RoomService
            room = RoomService(bus=bus, worker_pool=worker_pool)
            from .consult import ConsultService
            consults = ConsultService(room=room, worker_pool=worker_pool, runtime_root=runtime_root, claude_bin=claude_bin,
                                      drain=drain)
            drain.add_source(lambda: task_router.drain_waiting())
            drain.add_source(lambda: scheduler.drain_waiting())
            drain.add_source(lambda: {"waits": wait_service.drain_waiting(), "consults": consults.drain_waiting()})
            room.consults = consults
            planner_ops.room = room
            room_ops = RoomOps(room, url=_local_url(host, port), runtime_root=runtime_root)
            room_ops.live_workers = live_workers
            live_workers.room = room
            live_workers.room_ops = room_ops
            setattr(room, "live_workers_provider", live_workers.room_members)
            setattr(room, "live_worker_pool", live_workers)
            orphan_recovery = await _recover_orphaned_live_workers_on_startup(live_workers)
            if not orphan_recovery["ok"]:
                checks.append({
                    "name": "live_worker_orphan_recovery",
                    "ok": False,
                    "status": "degraded",
                    "detail": (
                        f"Failed to recover orphaned live worker dispatches after "
                        f"{orphan_recovery['attempts']} attempt(s): {orphan_recovery['error']}"
                    ),
                })
            from ..db import bot_sessions as db_bot_sessions

            async def _backfill_sessions_on_startup() -> None:
                try:
                    migrated = await db_bot_sessions.backfill_legacy_tasks()
                    tasks_done = int((migrated or {}).get("backfilled_tasks") or 0)
                    ops_done = int((migrated or {}).get("synced_operator_sessions") or 0)
                    if tasks_done or ops_done:
                        logger.info(
                            "backfilled %d legacy task(s) and %d operator session(s) into bot sessions",
                            tasks_done,
                            ops_done,
                        )
                except Exception:
                    logger.warning("legacy task -> bot session backfill failed", exc_info=True)

            asyncio.create_task(_backfill_sessions_on_startup(), name="backfill-bot-sessions")
            live_workers.start_reaper()
            from .subagents import SpawnService
            from .ops.subagents import PlannerSubagents, WorkerSubagents
            explorers = WorkerSubagents(SpawnService(runtime_root, claude_bin=claude_bin,
                keeper=KeeperSettings(epoch) if lease is not None else None,
                on_stale=lease.lose if lease is not None else None), room, worker_pool=worker_pool)
            room_ops.subagents = explorers
            fence.explorers = explorers.service
            planner_ops.subagents = PlannerSubagents(explorers)
            from ..db import tasks as task_rows
            from ..db.agent_spawns import CancelReason

            async def end_explorers(task_id: str) -> None:
                # A stopped, cancelled, finished, failed or restarted task ends all its explorers at once.
                await explorers.service.cascade(task_id=task_id, reason=CancelReason.TASK_ENDED)

            async def _notify_live_workers_task_ended(task_id: str, *, run_no: int | None = None) -> None:
                on_ended = getattr(live_workers, "on_task_ended", None)
                if on_ended is None:
                    return
                if run_no is not None and _accepts_kwarg(on_ended, "run_no"):
                    await on_ended(task_id, run_no=run_no)
                else:
                    await on_ended(task_id)

            async def _stop_port_forwards_task_ended(task_id: str) -> None:
                from . import remote_worktree as _remote_worktree

                await _remote_worktree.get_port_forward_manager().stop_for_task(task_id)

            from . import remote_worktree as _remote_worktree

            _remote_worktree.get_port_forward_manager().reopen()
            stop_port_forwards_task_ended = _stop_port_forwards_task_ended
            task_rows.task_ended_listeners.append(end_explorers)
            task_rows.task_ended_listeners.append(_notify_live_workers_task_ended)
            task_rows.task_ended_listeners.append(stop_port_forwards_task_ended)
            worker_pool.room_ops = room_ops
            for candidate in scan.candidates:
                if candidate.grant:
                    room_ops.import_pending(candidate.grant)

            # --- HTTP Server ---
            # Prepare the command runner before HTTP starts or degraded recovery attaches services.
            if hasattr(scheduler, "prepare"):
                await scheduler.prepare()
            check_starting()

            if http_server is None:
                http_server = AgentHTTPServer(
                    drain=drain,
                    host=host,
                    port=port,
                    web_adapter=web_adapter,
                    task_router=task_router,
                    supervisor=supervisor,
                    worker_pool=worker_pool,
                    manager=manager,
                    broadcaster=broadcaster,
                    bus=bus,
                    runtime_root=runtime_root,
                    operator_token=operator_token,
                    dashboard_url=dashboard_url,
                    self_checks=checks,
                    claude_bin=claude_bin,
                    scheduler=scheduler,
                    manager_ops=manager_ops,
                    managers=fleet,
                    planner_ops=planner_ops,
                    task_manager_ops=task_manager_ops,
                    room_ops=room_ops,
                    client_ops=client_ops,
                    live_workers=live_workers,
                    ops_config=ops,
                    channels=registry,
                    startup_steps=startup.steps,
                    loop_watch=loop_watch,
                    tls_config=tls_config,
                )
            else:
                # The degraded start already opened this listener: hand it the fully started services on the
                # same port and clear the degraded provider, so the running process needs no restart or rebind.
                http_server.attach_services(
                    drain=drain,
                    web_adapter=web_adapter,
                    task_router=task_router,
                    supervisor=supervisor,
                    worker_pool=worker_pool,
                    manager=manager,
                    broadcaster=broadcaster,
                    bus=bus,
                    self_checks=checks,
                    claude_bin=claude_bin,
                    scheduler=scheduler,
                    manager_ops=manager_ops,
                    managers=fleet,
                    planner_ops=planner_ops,
                    task_manager_ops=task_manager_ops,
                    room_ops=room_ops,
                    client_ops=client_ops,
                    live_workers=live_workers,
                    ops_config=ops,
                    channels=registry,
                    startup_steps=startup.steps,
                )
            from .runtimes.dsh_sdk import steer as sdk_steer
            sdk_steer.listen_for_bind(host, _local_url(host, port))  # the sdk Worker path's steer plugins pull from here
            from . import intent_rule_engine
            intent_rule_service = intent_rule_engine.IntentRuleService(platform, registry, drain=drain, dashboard_url=dashboard_url)
            intent_rule_engine.install(intent_rule_service)
            http_server._intent_rule_executor = intent_rule_service
            http_server._memory_writer = memory_writer
            http_server._source_service = source_service
            http_server._memory_drafter = memory_drafter
            http_server._entity_watch_poller = entity_watch_poller
            work_items_sweeper = WorkItemWakeSweeper(
                broadcaster=broadcaster,
                live_workers=live_workers,
                bus=bus,
            )
            http_server._work_items_sweeper = work_items_sweeper
            bot_collab_outbox_reconciler = _BotCollabOutboxReconciler(bus=bus)
            http_server._bot_collab_outbox_reconciler = bot_collab_outbox_reconciler
            http_server._automation_engine = automation_engine
        fence.http_server = http_server
        # start() is idempotent: the degraded start already bound this listener, so on recovery it returns at once.
        with startup.measure("http"):
            await http_server.start()
            check_starting()
        logger.info("startup steps: %s", startup.finish())
        if keep_sessions is not None:
            from .room import start_run_session_sweep
            start_run_session_sweep(runtime_root)
        advisory_checks = asyncio.create_task(_advisory_startup_checks(
            checks, database_check, claude_bin=claude_bin, lark_enabled=lark_enabled,
            projects_root=ops.projects_root), name="advisory-startup-checks")
        if deferred_runtime_warms:
            from .profile_registry import warm_deferred_runtimes

            runtime_warm = asyncio.create_task(
                warm_deferred_runtimes(deferred_runtime_warms), name="warm-registered-runtimes")
        if ops.dsh_runtime == "acp":
            from .runtimes import dsh_acp

            dsh_warm = asyncio.create_task(
                dsh_acp.prime_startup_warm_pool(runtime_root),
                name="warm-dsh-acp-pool",
            )
        elif ops.dsh_runtime == "runner":
            dsh_sup = next(
                (sup for sup in runner_supervisors if "dsh" in getattr(sup, "_kinds", ())),
                None,
            )
            if dsh_sup is not None and callable(getattr(dsh_sup, "warm", None)):
                async def _warm_dsh_runner(sup: Any) -> None:
                    try:
                        await sup.warm("dsh")
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.warning("DSH runner startup prewarm failed", exc_info=True)

                dsh_warm = asyncio.create_task(
                    _warm_dsh_runner(dsh_sup),
                    name="warm-dsh-runner",
                )
        from .runtimes import grok_acp

        grok_warm = asyncio.create_task(
            grok_acp.schedule_startup_grok_prewarm(runtime_root),
            name="warm-grok-acp-pool",
        )
        manager_config.http_ready.set()
        tools_ready.set()

        # Replayed messages and resumed runs can probe or call platform tools immediately.
        # Listen before starting any of their consumers.
        try:
            await explorers.start()
            check_starting()
            await consults.resume_all()
            check_starting()
            # Before any Planner resumes: a consult of the advisor a stopped server left running cannot finish.
            from .advisor import fail_interrupted

            if interrupted := await fail_interrupted():
                logger.warning("%d consult(s) of the advisor were interrupted by the restart and failed", interrupted)
            check_starting()
            idle_check_service = await _prepare_idle_checks(bus, fleet, drain, post=registry.post)
            check_starting()
            await supervisor.start_all()
            check_starting()
            await fleet.sweep()
            check_starting()
            expiry = worker_pool.schedule_candidate_expiry if lease is not None else None
            delayed = overload_exit is not None and overload_exit.kind in (LossKind.UNCONFIRMED.value,
                                                                           overload_recovery.DEGRADED_RESTART)

            def after_delayed_resume() -> None:
                # The exit record goes only once the delayed resume ran: a server that exits again while it
                # waits leaves the record, so the next start delays too.
                overload_recovery.clear(runtime_root)
                if expiry is not None:
                    expiry()

            await carry_on_tasks(
                task_router, left_running,
                after_overload=delayed_carry_on if delayed else None,
                after_resume=after_delayed_resume if delayed else None,
                streams_paused_seconds=overload_exit.streams_paused_seconds if delayed else 0.0,
                live_workers=live_workers)
            check_starting()
            if overload_exit is not None and not delayed:  # proven loss: resumed at once, the operator still told
                await note_proven_exit(left_running, overload_exit.streams_paused_seconds)
                check_starting()
            if overload_exit is not None and not delayed:
                overload_recovery.clear(runtime_root)
            await failure_service.restore()
            check_starting()
            if expiry is not None and not delayed:
                expiry()
            await task_containers.sweep()  # a stop the last server never saw, tasks deleted meanwhile, grace periods
            check_starting()
        except asyncio.CancelledError:
            raise
        except BaseException:
            await http_server.stop()
            raise

        # Start optional background loops lazily when their feature/config is currently empty or off,
        # waking immediately on the first matching v1 configuration mutation instead of polling DB while idle.
        def _start_on_wake(name: str, service: Any, prefixes: tuple[str, ...]) -> None:
            wake = asyncio.Event()

            def _on_mutation(path: str, op_id: str) -> None:
                if any(path.startswith(prefix) for prefix in prefixes):
                    wake.set()

            http_server.add_mutation_listener(_on_mutation)

            async def _wait_and_start() -> None:
                try:
                    await wake.wait()
                    await service.start()
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.warning("lazy start of %s failed", name, exc_info=True)

            lazy_starters.append(asyncio.create_task(_wait_and_start(), name=f"lazy-start-{name}"))

        async def _sources_configured() -> bool:
            from ..db import message_stream as db_message_stream, message_stream_alerts as db_stream_alerts
            try:
                return bool(await db_message_stream.list_sources()) or await db_stream_alerts.configured(pool)
            except Exception:
                return True

        async def _ledger_configured() -> bool:
            from ..db import ledger as db_ledger
            try:
                return bool(await db_ledger.enabled())
            except Exception:
                return True

        # Its first pass handles the fires missed while the server was down.
        await scheduler.start()
        check_starting()
        await gate_reminders.start()
        check_starting()
        # Check due waits only after the task router and HTTP API are ready.
        await wait_service.start()
        check_starting()
        # Once every Manager started (and recovered its own turns): the chats' completion events, as they come due.
        await completion_service.start()
        check_starting()
        if not hasattr(http_server, "add_mutation_listener") or await _sources_configured():
            await source_service.start()
        else:
            _start_on_wake(
                "source-service",
                source_service,
                ("/api/v1/message_stream/", "/api/v1/message_collection/", "/api/v1/config/"),
            )
        check_starting()
        await intent_rule_service.start()
        check_starting()
        await intent_push_service.start()
        check_starting()
        await memory_writer.start()
        check_starting()
        await memory_drafter.start(dsn)
        check_starting()
        await memory_retro_service.start(dsn)  # off ticks and terminal callbacks only check the in-memory switch
        check_starting()
        await bot_memory_tidy_service.start()
        check_starting()
        await memory_push_service.start()
        check_starting()
        await reminder_service.start()  # idle while reminders are off
        check_starting()
        triage_background.configure(registry.post)
        await idle_check_service.start()
        check_starting()
        await morning_brief_service.start()  # idle while the morning brief is off
        check_starting()
        await metrics_alert_service.start()
        check_starting()
        if not hasattr(http_server, "add_mutation_listener") or await _ledger_configured():
            await ledger_reconciler.start()
        else:
            _start_on_wake("ledger-reconciler", ledger_reconciler, ("/api/v1/ledger/", "/api/v1/system/", "/api/v1/config/"))
        check_starting()
        await gate_courier.start()
        check_starting()
        entity_watch_poller.start()
        automation_engine.start()
        check_starting()
        work_items_sweeper.start()
        check_starting()
        bot_collab_outbox_reconciler.start()
        check_starting()
        try:
            from . import credential_broker as _credential_broker
            await _credential_broker.sync_global_broker(runtime_root)
        except Exception:
            logger.warning("credential broker startup sync failed", exc_info=True)
        check_starting()

        scheme = "https" if (tls_config is not None and tls_config.ssl_context is not None) else "http"
        logger.info(
            "agent system running on %s://%s:%d (channels=%s)",
            scheme, host, port,
            ",".join(c["channel_id"] for c in registry.list_channels() if c.get("healthy")),
        )

        async def check_recording_proxy() -> None:
            from .ops import optional_capabilities

            suspend_detector = _SuspendDetector()
            next_suspend_check = time.monotonic() + 30
            while True:
                await asyncio.sleep(5)
                if time.monotonic() >= next_suspend_check:
                    suspend_detector.check()
                    next_suspend_check = time.monotonic() + 30
                if control is not None:
                    try:
                        await control.tick()
                    except Exception:
                        logger.warning("request recording health check failed", exc_info=True)
                try:
                    await optional_capabilities.run_browser_housekeeping_tick(runtime_root)
                except Exception:
                    logger.debug("optional capability housekeeping tick failed", exc_info=True)

        proxy_checks = asyncio.create_task(check_recording_proxy(), name="llmrec-health")
        from .channels.down_alerts import Monitor
        channel_checks = asyncio.create_task(Monitor(registry).run(), name="channel-health")
        starting = False
        # Replace the startup handler directly, without restoring the process disposition between handlers.
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop_callback(sig, during_startup=False))
            running_signals.add(sig)
        await stop_event.wait()

    except asyncio.CancelledError:
        if not stop_event.is_set():
            raise
    finally:
        try:
            if stop_event.is_set():
                async def stop_owned_components() -> None:
                    try:
                        await shut_down()
                    except Exception:
                        await clean_up_failed_start()
                        raise

                remaining = SHUTDOWN_DEADLINE_SEC if shutdown_timer is None else shutdown_timer.when() - loop.time()
                await shut_down_within(stop_owned_components(), deadline=remaining, exit_now=fence.exit)
            else:
                await clean_up_failed_start()
        finally:
            body_delivery.bind_channels(None)
            from . import admission_notices as _admission_notices
            _admission_notices.configure(None)
            if shutdown_timer is not None:
                shutdown_timer.cancel()
            for sig, previous in startup_signal_previous:
                if sig in running_signals:
                    loop.remove_signal_handler(sig)
                signal.signal(sig, previous)


# The start-up exposure verdict's self-check; None when the sign-in needs no word (nothing else changes).
_exposure_check: self_check.Check | None = None


def _exposure_gate(ops: OpsConfig) -> None:
    """Decide, before anything listens or connects, whether this server may start with this bind address and
    dashboard credential. A refusal exits non-zero. Never logs a user name or password."""
    global _exposure_check
    from . import exposure, operator_auth

    root = ops.runtime_root
    try:
        if operator_auth.bootstrap(root):
            logger.info("generated a dashboard sign-in in %s (0600); show it with looper auth show-password",
                        root / operator_auth.CREDENTIALS_FILE)
        state, detail = exposure.password_state(root)
    except operator_auth.OperatorTokenError as exc:
        logger.error("looper serve cannot start: %s", exc)
        raise SystemExit(1) from None
    verdict = exposure.decide(ops, state, detail)
    _exposure_check = None
    if verdict.kind is exposure.Kind.REFUSE:
        logger.error("%s", verdict.message)
        raise SystemExit(1)
    if verdict.kind is exposure.Kind.START_WARN:
        logger.warning("%s", verdict.message)
        _exposure_check = self_check.Check("exposure", "Dashboard sign-in", self_check.WARN, verdict.message,
                                           "put an https reverse proxy in front and set [server] public_url")
    elif verdict.kind is exposure.Kind.START_NOTICE_ONCE:
        try:
            if operator_auth.take_notice(root):
                logger.warning("%s", verdict.message)
        except (operator_auth.OperatorTokenError, OSError) as exc:
            logger.warning("%s (could not record that this was shown: %s)", verdict.message, exc)
        # The notice is the log line above and nothing more: a self-check line would repeat it on every start
        # (self_check.log_problems logs every WARN) and keep `looper service status` reporting a problem.


def _pending_advisory_checks() -> list[list[self_check.Check]]:
    # Each probe owns its slots; Claude's CLI probe also checks its login.
    groups = (
        (("claude_cli", "Claude Code CLI"), ("claude_login", "Claude login")),
        (("codex_login", "Codex login"),), (("grok_login", "Grok login"),),
        (("cursor_login", "Cursor login"),), (("ttadk", "TTADK"),),
        (("llmrec", "Model request recording"),), (("gateway", "Local gateway"),),
        (("lark_cli", "Lark channel"),), (("git", "git"),), (("projects_root", "Projects root"),),
        (("process_confinement", "Process confinement"),),
        (("agy_login", "Agy login"),),
        (("turn_context_off", "Turn context"),),
        (("provider_limits", "Provider quotas"),),
    )
    if _exposure_check is not None:
        groups += ((("exposure", "Dashboard sign-in"),),)
    if admission.enabled():
        groups += ((("admission", "Account admission"),),)
    from . import failure_handling, failures
    service = failure_handling.get_service()
    if service is not None and service.mode is failures.FailureTyping.ACT:
        groups += ((("failure_handling", "Execution recovery"),),)
    return [[self_check.Check(id, label, self_check.PENDING, "Startup check in progress") for id, label in group]
            for group in groups]


async def _advisory_startup_checks(snapshot: list[dict[str, str]], database: self_check.Check, *,
                                   claude_bin: str, lark_enabled: bool, projects_root: str) -> None:
    """Publish each probe as it finishes; keep display and final log order stable. Never stop serving."""
    groups = _pending_advisory_checks()

    async def record(index: int, probe: Awaitable[self_check.Check | list[self_check.Check]]) -> None:
        try:
            result = await probe
            groups[index] = result if isinstance(result, list) else [result]
        except Exception:
            logger.exception("advisory startup check failed")
            groups[index] = [self_check.Check(check.id, check.label, self_check.WARN,
                                             "Startup check failed", "Check the service log and restart looper serve")
                             for check in groups[index]]
        snapshot[:] = [database.to_dict(), *(check.to_dict() for group in groups for check in group)]

    try:
        probes = (
            self_check.claude_check(claude_bin),
            self_check.codex_login_check(),
            self_check.grok_login_check(),
            self_check.cursor_login_check(),
            self_check.ttadk_check(),
            self_check.llmrec_check(),
            self_check.gateway_check(),
            asyncio.to_thread(self_check.check_lark_cli, lark_enabled),
            asyncio.to_thread(self_check.check_git),
            asyncio.to_thread(self_check.check_projects_root, projects_root),
            self_check.agy_login_check(),
            self_check.check_process_confinement(database.status == self_check.OK),
            self_check.turn_context_off_checks(),
            self_check.provider_limit_checks(),
        )
        if _exposure_check is not None:
            probes += (asyncio.sleep(0, _exposure_check),)
        if admission.enabled():
            probes += (self_check.admission_checks(),)
        from . import failure_handling, failures
        service = failure_handling.get_service()
        if service is not None and service.mode is failures.FailureTyping.ACT:
            probes += (self_check.failure_handling_checks(),)
        await asyncio.gather(*(record(index, probe) for index, probe in enumerate(probes)))
        self_check.log_problems([database, *(check for group in groups for check in group)])
    except Exception:
        logger.exception("advisory startup checks failed")


def _configure_logging(level: str) -> None:
    """Log to stderr from ``level`` (an ops ``log_level``) with secrets masked (``log_redaction``). httpx and httpcore
    log every request URL, and a Telegram one holds the bot token: they log only from WARNING below debug. Set in full
    each time: a second call (after a refused start, or in a test) leaves nothing of the first."""
    log_to_stderr(getattr(logging, level.upper()), "%(asctime)s %(name)s %(levelname)s %(message)s")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.NOTSET if level == "debug" else logging.WARNING)


def serve_agent(
    *,
    host: str | None = None,
    port: int | None = None,
    runtime_root: Path | None = None,
    work_dir: Path | None = None,
    claude_bin: str = "claude",
    verbose: bool = False,
    skip_backup: bool = False,
    config: Path | None = None,
    tls_cert: Path | None = None,
    tls_key: Path | None = None,
    tls_self_signed: bool = False,
) -> None:
    """Synchronous entry point for the agent system: ``host``, ``port``, ``runtime_root``, ``config`` and ``verbose``
    are the command line's flags (None and False: not given), read with the ops file (``ops_config.load``) before
    anything else; settings that cannot be used stop it here."""
    try:
        ops = ops_config.load(ops_config.Flags(runtime_root=runtime_root, config=config, host=host, port=port,
                                               log_level="debug" if verbose else None,
                                               tls_self_signed=True if tls_self_signed else None))
    except ops_config.OpsConfigError as exc:
        _configure_logging("info")
        logger.error("looper serve cannot start: %s", exc)
        raise SystemExit(1) from None
    _configure_logging(ops.log_level)
    for warning in ops.warnings:
        logger.warning("%s", warning)
    _exposure_gate(ops)
    try:
        tls_config = direct_tls.prepare_tls(
            runtime_root=ops.runtime_root,
            tls_cert=tls_cert,
            tls_key=tls_key,
            tls_self_signed=ops.tls_self_signed,
        )
    except direct_tls.DirectTLSError as exc:
        logger.error("looper serve cannot start: %s", exc)
        raise SystemExit(1) from None

    resolved_work_dir = work_dir or Path.cwd()

    # Eagerly import the API domain modules while no event loop runs: their first import is slow (some pull
    # in heavy dependencies) and would otherwise block the loop for seconds inside the http startup step.
    from .api_v1 import preload_domains

    preload_domains()

    try:
        asyncio.run(
            _run_agent_system(
                ops=ops,
                runtime_root=ops.runtime_root,
                work_dir=resolved_work_dir,
                claude_bin=claude_bin,
                skip_backup=skip_backup,
                tls_config=tls_config,
            )
        )
    except StartupCheckFailed as exc:
        logger.error("looper serve cannot start:\n%s", exc)
        raise SystemExit(1) from None
