"""The Manager in Lark direct messages and group @-mentions, over a pluggable transport.

Senders reach the Manager through an allowlist or an explicitly open chat binding. Group messages must mention the
bot; answers and status lines reply to that message, while task notices go
to the group and mention their requester. Gate posts preserve external ids
and reply references for routing and idempotent retries.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import uuid as _uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from random import uniform as _reconnect_jitter
from time import monotonic, time
from typing import Any, Literal

from ..bus import MessageBus
from .. import card_actions
from .. import chat_attachments as files
from .. import file_io
from ..chat_attachments import Attachment, AttachmentKind, AttachmentState, TooLarge
from ..log_redaction import redact
from ..result_file_delivery import (
    FileDeliveryResult,
    FileDeliveryStatus,
    append_note,
    classify_lark_file_error,
    concise_notice_text,
    degradation_note,
    file_size_bytes,
    prepare_result_file,
    record_file_delivery_safe,
    temp_result_file,
)
from ..message import (
    MessageEnvelope,
    MessageType,
    builtin_channel_id,
    channel_address,
    channel_thread_id,
    manager_address,
    parse_channel_id,
)
from ..task_notice import Notice, NotifyTarget, TargetKind, split_message
from .. import task_notice_delivery
from ..ops.leads import for_group
from .. import chat_settings
from ..supervisor import RECANCEL_SEC, cancel_and_wait, cancel_tasks
from .allowlist import SenderAllowlist
from .answer_delivery import (
    DirectAnswer, answer_journal, answer_uses_outbox, deliver_cards, first_line, journal_answer, outbox_answer,
)
from .base import (
    ChannelAdapter, DeliveryFailure, DeliveryReceipt, PostOutcome, PostReceipt, ReplyPartStage, ReplyProgress,
    current_direct_reply, direct_reply, settle_sent, transport_receipt,
)
from .chat_history import record_reply
from .proactive import record_delivery, store_envelope_body
from ...db.chat_admissions import AdmissionSenderPolicy, AdmitMode
from ..chat_router_role import TriggerKind
from ..operator_identity import is_operator_sender
from .chat_routing import (
    ChatResolver,
    RouteAction,
    RouteDecision,
    RouteLayer,
    RouteOutcomeAction,
    SenderPolicy,
    admits_ambient_sender,
    format_multi_manager_reply,
    load_manager_route_infos,
    log_route,
    observe_chat,
    record_message_route_safe,
    resolve_bound_route,
    resolve_global_route,
    resolve_message_route,
    should_attribute_reply,
)
from ...db.chat_bindings import latest_chat_route_manager
from ...db.routing_rules import ReplyAttribution
from . import lark_content, lark_quote
from .lark_cli import MESSAGE_GONE_CODES, RECEIVE_EVENT, LarkCliError, LarkCliOutputError, mention
from .lark_transport import (
    OutboundDeliveryError,
    _CONSUMER_STOP_GRACE_SEC, DEFAULT_MAX_EVENT_BYTES, OVERSIZED_EVENT, CliTransport, LarkTransport,
    LarkTransportKind, GatedLarkTransport,
)
from .lark_inbox import CatchupDropReason, LarkInbox, history_event
from .lark_quote import QuoteKind, QuoteRead, QuoteRef
from .lark_single_card import SingleCardTracker, parse_dm_gate_decision, try_resolve_operator_dm_gate
from .status_line import OPEN_MAX as _STATUS_OPEN_MAX, Reactions, StatusKind, StatusLines, phase_label, status_kind

logger = logging.getLogger(__name__)

# Told the open_id of a sender the allowlist refused and the group chat they wrote in (None for a direct
# message); never what they wrote.
RejectedListener = Callable[[str, str | None], Awaitable[None]]

# How long finding a group sender's name may hold up their message; then the Manager gets the open_id.
_NAME_LOOKUP_SECONDS = 2.0
# Maximum concurrent chats delivering outbound messages in parallel (per-chat FIFO is always preserved).
_OUTBOUND_CHAT_CONCURRENCY = 8
# How long reading what a message quotes may take, names included; then it goes on with what was read. A long
# merged forward's raw read fails after about 5 s and its rendered read then takes about 6 s.
_QUOTE_SECONDS = 15.0
# Fetching a message the event stream could not carry (over the line cap): each attempt, and the attempts made.
_OVERSIZED_FETCH_SECONDS = 20.0
_OVERSIZED_FETCH_ATTEMPTS = 2
_OVERSIZED_KEPT = 1_000  # message ids remembered, so one message is fetched or answered once
_TOO_LARGE_REPLY = "这条消息太大，没有处理"
_FETCH_FAILED_REPLY = "未能读取这条消息，没有处理"
# Group messages in a thread, whose answers go in the thread: the latest ones kept.
_THREAD_MESSAGES_KEPT = 1_000
_DOWNLOAD_MESSAGE_SECONDS = 60.0
_CATCHUP_MAX_AGE = 15 * 60
# How long reading the operator id may hold up the end of a catch-up pass; the records stay for a later pass.
_UNHANDLED_NOTICE_SECONDS = 10.0
_CATCHUP_RETRY_DELAYS = (30, 60, 120, 300, 600)
_CATCHUP_MAX_ATTEMPTS = 10
_CATCHUP_OVERLAP = 10
_CATCHUP_MAX_CHATS = 100
_CATCHUP_MAX_PAGES = 5
_CATCHUP_ROOT_MAX_AGE = 24 * 60 * 60
_CATCHUP_MAX_THREADS = 50
_CATCHUP_THREAD_CONCURRENCY = 4
_HEARTBEAT_SECONDS = 5
_BOT_POLL_SECONDS = 30
_BOT_SLOW_POLL_SECONDS = 5 * 60
_BOT_POLL_LOG_SECONDS = 60 * 60
_BOT_TURNS_PER_HOUR = 10
_BOT_WINDOW_SECONDS = 60 * 60
_INGRESS_DOWNLOAD_CONCURRENCY = 4
_INGRESS_QUEUED_MAX = 16
# Lark caps PUT/PATCH message content at 30 KB; leave headroom for UTF-8 and post envelope JSON.
_SINGLE_BUBBLE_MAX_BYTES = 28_000
# Only short, active turns with no intervening chat activity replace the status bubble in place.
_SHORT_TURN_REPLACE_SECONDS = 15.0
_CHAT_ACTIVITY_KEPT = 1_000


_UNHANDLED_REASONS = {"too_old": "消息早于补收范围", "boundary_expired": "停机太久，补收起点已过期",
                      "failure": "读取聊天记录失败"}


def unhandled_notice(records: list[dict[str, Any]]) -> str:
    """The operator's one message about a catch-up pass: which chats (by name), how many messages, when."""
    def when(at: float) -> str:
        return datetime.fromtimestamp(at, timezone.utc).astimezone().strftime("%m-%d %H:%M")

    lines = ["飞书补收有消息没能处理，仍需要的请转发给我："]
    for record in sorted(records, key=lambda item: (item["oldest"], item["record_id"])):
        name = record["chat_name"] or ("某个聊天" if record["chat_id"] else "未能确定的聊天")
        count = f"{record['message_count']} 条" if record["message_count"] is not None else "条数未知"
        span = when(record["oldest"]) if record["oldest"] == record["newest"] else f"{when(record['oldest'])} – {when(record['newest'])}"
        lines.append(f"- {name}：{count}，{span}（{_UNHANDLED_REASONS.get(record['reason'], record['reason'])}）")
    return "\n".join(lines)


class CatchupIgnoreReason(str, Enum):
    """Why a message counted in ``messages_found`` was intentionally ignored."""

    DELETED = "deleted"
    AFTER_WINDOW = "after_window"
    NOT_MENTIONED = "not_mentioned"
    OWN_MESSAGE = "own"
    NOT_ADMITTED = "not_admitted"
    SILENT_OR_CLOSED = "silent_or_closed"


def _new_catchup_stats(*, include_chats: bool = True) -> dict[str, int]:
    stats: dict[str, int] = {}
    if include_chats:
        stats["chats_scanned"] = 0
    stats.update(
        messages_found=0,
        handled=0,
        duplicates=0,
        too_old=0,
        failures=0,
        interrupted=0,
        ignored=0,
        ignored_deleted=0,
        ignored_after_window=0,
        ignored_not_mentioned=0,
        ignored_own=0,
        ignored_not_admitted=0,
        ignored_silent_or_closed=0,
        unaccounted=0,
        chat_failures=0,
        threads_scanned=0,
        thread_failures=0,
        thread_roots_capped=0,
    )
    return stats


def _record_ignored(stats: dict[str, int], reason: CatchupIgnoreReason) -> None:
    stats["ignored"] = stats.get("ignored", 0) + 1
    key = f"ignored_{reason.value}"
    stats[key] = stats.get(key, 0) + 1


def _check_catchup_accounting(stats: dict[str, int], *, channel_id: str) -> int:
    """Enforce ``messages_found == handled + duplicates + too_old + failures + interrupted + ignored``."""
    ignored_parts = sum(stats[f"ignored_{reason.value}"] for reason in CatchupIgnoreReason)
    if stats["ignored"] != ignored_parts:
        logger.warning(
            "%s: lark_catchup ignored breakdown mismatch: ignored=%s sub_buckets=%s diff=%+d",
            channel_id, stats["ignored"], ignored_parts, stats["ignored"] - ignored_parts,
        )
    accounted = (
        stats["handled"]
        + stats["duplicates"]
        + stats["too_old"]
        + stats["failures"]
        + stats["interrupted"]
        + stats["ignored"]
    )
    unaccounted = stats["messages_found"] - accounted
    stats["unaccounted"] = unaccounted
    if unaccounted != 0:
        logger.warning(
            "%s: lark_catchup accounting mismatch: messages_found=%s accounted=%s unaccounted=%s diff=%+d",
            channel_id, stats["messages_found"], accounted, unaccounted, unaccounted,
        )
    return unaccounted


def _history_messages(messages: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for message in messages:
        yield message
        yield from _history_messages(message.get("thread_replies") or [])


@dataclass(frozen=True)
class _HistoryTime:
    at: float
    minute: bool = False

    def before(self, cutoff: float) -> bool:
        # FormatTime's local minute denotes [at, at + 60), not an exact :00.
        return self.at + 60 <= cutoff if self.minute else self.at < cutoff


def _history_created(message: dict[str, Any]) -> _HistoryTime:
    raw_time = message["create_time"]
    try:
        created = float(raw_time)
        if created > 100_000_000_000:
            created /= 1000
    except ValueError:
        created = datetime.fromisoformat(raw_time.replace("Z", "+00:00")).timestamp()
    if not math.isfinite(created):
        raise ValueError("history creation time is not finite")
    return _HistoryTime(created, isinstance(raw_time, str) and bool(
        re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", raw_time)))


class _HistoryFailure(ValueError):
    def __init__(self, reason: CatchupDropReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def _terminal_history_failure(error: Exception) -> CatchupDropReason | None:
    if isinstance(error, _HistoryFailure):
        return error.reason
    if (isinstance(error, PermissionError) or isinstance(error, LarkCliError)
            and (error.code in {lark_quote.MISSING_SCOPE_CODE, 230002}
                 or getattr(error, "http_status", None) == 403 or error.error_type in {"permission", "forbidden"})):
        return CatchupDropReason.PERMISSION
    return None


def _not_received(attachments: list[Attachment]) -> str:
    items = []
    for item in attachments:
        if item.state is AttachmentState.SAVED:
            continue
        label = f"图片 {item.index} " if item.kind is AttachmentKind.IMAGE else f"文件 {item.index}（{item.name}）"
        reason = {
            AttachmentState.TOO_LARGE: "超过 20 MB",
            AttachmentState.NOT_ACCEPTED: "不是支持的类型（图片、文本、PDF、Office 文档）",
            AttachmentState.OVER_LIMIT: "超出一条消息 10 个附件的上限",
        }.get(item.state, "下载失败")
        if "im:message:readonly" in (item.reason or ""):
            reason += "（缺少权限 im:message:readonly）"
        items.append(label + reason)
    return f"有 {len(items)} 个附件没有收下：" + "；".join(items) + "。其余内容已交给 Manager。"


def _check_lark_cli_available() -> bool:
    """Check if lark-cli is available for event collection."""
    import shutil
    return bool(shutil.which("lark-cli"))


class CardWrites:
    """Every card write of a bot-token channel (send, reply, update) in one place. Given the outbound gateway
    (``gateway``: ``write(kind, call, keyed=)`` and ``edit(message_id, call)``) and its switch (``enabled``), each
    write goes through it as the channel's text writes do; without one, straight to the transport."""

    def __init__(self, transport: Any, *, gateway: Any = None, enabled: Callable[[], bool] = lambda: False) -> None:
        self._transport = transport
        self._gateway = gateway
        self._enabled = enabled

    def _gated(self) -> bool:
        return self._gateway is not None and self._enabled()

    async def send(self, card: dict[str, Any], *, chat_id: str | None = None, user_id: str | None = None,
                   idempotency_key: str | None = None) -> tuple[str | None, str | None]:
        """The message the card became and the chat it is in."""
        async def direct() -> tuple[str | None, str | None]:
            return await self._transport.send_card(card, chat_id=chat_id, user_id=user_id,
                                                   idempotency_key=idempotency_key)
        return await self._gateway.write("send", direct, keyed=idempotency_key is not None) if self._gated() \
            else await direct()

    async def reply(self, message_id: str, card: dict[str, Any], *, idempotency_key: str | None = None,
                    reply_in_thread: bool = False) -> tuple[str | None, str | None]:
        async def direct() -> tuple[str | None, str | None]:
            return await self._transport.reply_card(message_id, card, idempotency_key=idempotency_key,
                                                    reply_in_thread=reply_in_thread)
        return await self._gateway.write("reply", direct, keyed=idempotency_key is not None) if self._gated() \
            else await direct()

    async def update(self, message_id: str, card: dict[str, Any]) -> None:
        async def direct() -> None:
            await self._transport.update_card(message_id, card)
        if self._gated():
            await self._gateway.edit(message_id, direct)
        else:
            await direct()

    async def create_streaming(self, card_json: dict[str, Any]) -> str:
        async def direct() -> str:
            return await self._transport.create_streaming_card(card_json)
        return await self._gateway.write("send", direct, keyed=False) if self._gated() else await direct()

    async def stream_content(self, card_id: str, element_id: str, content: str, sequence: int) -> None:
        async def direct() -> None:
            await self._transport.stream_card_element_content(card_id, element_id, content, sequence)
        if self._gated():
            await self._gateway.write("edit", direct, keyed=True)
        else:
            await direct()

    async def close_streaming(self, card_id: str, settings_json: dict[str, Any], sequence: int) -> None:
        async def direct() -> None:
            await self._transport.close_streaming_card(card_id, settings_json, sequence)
        if self._gated():
            await self._gateway.write("edit", direct, keyed=True)
        else:
            await direct()


# The platform refuses a card update over 30 KB: the text of a card patched in place is cut to fit.
_PATCH_CARD_BYTES = 28_000


def _fitted(card: card_actions.Card) -> dict[str, Any]:
    """``card`` as Lark card JSON no larger than ``_PATCH_CARD_BYTES`` (its text ends with an ellipsis when cut)."""
    content = card_actions.lark_card(card)
    size = len(json.dumps(content, ensure_ascii=False).encode())
    if size <= _PATCH_CARD_BYTES:
        return content
    text = card.text
    for _ in range(8):
        # Cut in proportion to the overshoot (the text is most of the card), a little more each round.
        text = text[:max(0, int(len(text) * _PATCH_CARD_BYTES / size * 0.9) - 1)] + "…"
        content = card_actions.lark_card(replace(card, text=text))
        size = len(json.dumps(content, ensure_ascii=False).encode())
        if size <= _PATCH_CARD_BYTES:
            break
    return content


_THREAD_FROM_ROUTE_LOG = "%s: reply_in_thread from reply_route chat=%s parent=%s"
_ROUTE_CACHE_MISMATCH_LOG = (
    "%s: reply_route differs from cache correlation=%s cached_chat=%s cached_parent=%s "
    "route_chat=%s route_parent=%s; using reply_route"
)


def _fits_single_bubble(text: str) -> bool:
    """Whether ``text`` fits within Lark's 30 KB single-message edit limit (matching ``LarkApi._message`` JSON)."""
    return len(json.dumps(text, ensure_ascii=True).encode("utf-8")) <= _SINGLE_BUBBLE_MAX_BYTES


def _is_merged_ack_status(payload: Mapping[str, Any]) -> bool:
    return payload.get("merged_ack") is True or payload.get("steer") == "merged"


def _extract_thinking_delta(payload: Mapping[str, Any]) -> str:
    raw = payload.get("thinking_delta")
    if isinstance(raw, str):
        return raw
    if payload.get("kind") == "thinking_delta" or raw is True:
        return str(payload.get("text") or "")
    return ""


def _extract_tool_start(payload: Mapping[str, Any]) -> str | None:
    raw = payload.get("tool_start")
    if isinstance(raw, Mapping):
        label = str(raw.get("label") or raw.get("name") or raw.get("tool") or raw.get("tool_name") or "").strip()
        return label or "tool"
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if payload.get("kind") == "tool_start":
        label = str(
            payload.get("label")
            or payload.get("tool")
            or payload.get("tool_name")
            or payload.get("name")
            or payload.get("text")
            or ""
        ).strip()
        return label or "tool"
    return None


@dataclass
class _PreparedIngress:
    """Validated inbound message whose attachment download runs outside ``_ingress_lock``."""

    event: dict[str, Any]
    chat_id: str
    group: bool
    message_id: str
    in_thread: bool
    sender_open_id: str | None
    sender_type: Any
    bot: bool
    manager_id: str
    metadata: dict[str, Any]
    text: str
    inbound: lark_content.Inbound
    stop: bool
    ingress: dict[str, Any] | None
    sender_name: str | None = None
    observe_task: asyncio.Task[Any] | None = None


@dataclass(frozen=True)
class _ResolvedRoute:
    chat_id: str
    reply_to: str | None = None
    reply_in_thread: bool | None = None
    from_route: bool = False


_ACTIVE_STATUS_ROUTE: ContextVar[_ResolvedRoute | None] = ContextVar("lark_active_status_route", default=None)


class LarkChannelAdapter(ChannelAdapter):
    """Bridge a Lark transport and the agent message bus."""

    _RESTART_SECONDS = 10.0
    _CARD_POLL_SECONDS = 10.0  # how often the press consumer's supervisor reads the card switch
    _CARD_RESTART_SECONDS = 10.0  # the pause before a dead press consumer starts again; doubles up to the cap
    _CARD_RESTART_CAP = 300.0
    _CARD_PRESSES = 8  # presses answered at the same time
    _catchup_retry_wait = staticmethod(asyncio.sleep)

    def __init__(
        self,
        *,
        allowlist: SenderAllowlist,
        profile: str = "",
        runtime_root: Path | None = None,
        on_rejected: RejectedListener | None = None,
        bot_open_id: str = "",
        bot_app_id: str = "",
        transport: LarkTransport | None = None,
        max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES,
        channel_type: str = "lark",
        backoff: bool = False,
        channel_id: str | None = None,
        manager_id: str = "manager",
        manager_running: Callable[[str], bool] | None = None,
        resolve_chat: ChatResolver | None = None,
        stop_chat: Callable[..., Awaitable[Any]] | None = None,
        single_card_streaming: bool | None = None,
    ) -> None:
        self._channel_type = channel_type
        self._channel_id = channel_id or builtin_channel_id(channel_type)
        parsed = parse_channel_id(self._channel_id)
        if parsed is None or parsed.channel_type != channel_type:
            raise ValueError(f"not a {channel_type} channel id: {self._channel_id!r}")
        self._manager_id = manager_id
        self._manager_running = manager_running
        self._resolve_chat = resolve_chat
        self._stop_chat = stop_chat
        self._manager_info_loader: Any = None
        self._all_managers_loader: Any = None
        self._routing_rules_loader: Any = None
        self._routing_event_recorder: Any = None
        self._latest_route_lookup: Any = None
        self._route_lookup: Any = None
        self._gate_lookup: Any = None
        self._router_runner: Any = None
        self._verdict_runner: Any = None
        self._route_recorder: Any = None
        self._operator_id_loader: Any = None
        self._has_planner: Callable[[str], bool] | None = None
        self._open_gates_loader: Any = None
        self._post_gate_message: Any = None
        self._backoff = backoff
        self._max_event_bytes = max_event_bytes
        self._oversized_seen: dict[str, None] = {}
        self._transport = transport if transport is not None else CliTransport(profile, max_event_bytes=max_event_bytes)
        self._single_card_streaming = (
            getattr(self._transport, "kind", None) is LarkTransportKind.BOT
            if single_card_streaming is None
            else bool(single_card_streaming)
        )
        from .. import chat_settings
        from .outbound import Gateway, Outbox
        from ...db import channel_outbox

        self._gateway = Gateway(self._channel_id, app_id=bot_app_id)
        self._channel_outbox = Outbox(self._channel_id, self._transport, self._gateway, channel_outbox,
                                      enabled=chat_settings.outbound_enabled)
        self._transport = GatedLarkTransport(self._transport, self._gateway,
                                             enabled=chat_settings.outbound_enabled, outbox=self._channel_outbox)
        self._cards = CardWrites(self._transport) if hasattr(self._transport.inner, "send_card") else None
        self._card_tasks: set[asyncio.Task[None]] = set()
        self._card_task: asyncio.Task[None] | None = None
        self._allowlist = allowlist  # open_ids
        self._profile = profile  # lark-cli's --profile; "" for its active one
        # The bot's own open_id: a group message is handled only when it @-mentions this; none, none is.
        self._bot_open_id = bot_open_id
        self._bot_app_id = bot_app_id
        # Delivery records are resident-only and bounded. Restart/eviction safely restores normal reads.
        self._quote_deliveries: dict[str, lark_quote.OwnDelivery] = {}
        self._bot_turns: dict[str, deque[float]] = {}
        self._bot_refusals: dict[tuple[str, str], float] = {}
        # One status message per message answered, edited in place (``status_line``), keyed by correlation id:
        # it goes where the answer goes (``_answer``).
        self._status = StatusLines(channel=self.channel_id, send=self._send_status, edit=self._edit_status)
        self._single_cards = SingleCardTracker(channel=self.channel_id)
        self._reactions = Reactions(channel=self.channel_id, react=self._react)
        self._on_rejected = on_rejected
        self._runtime_root = runtime_root or Path.cwd()
        self._bus: MessageBus | None = None
        self._address = channel_address(self.channel_type, self.channel_id)
        self._outbound_task: asyncio.Task[Any] | None = None
        self._collector_task: asyncio.Task[Any] | None = None
        self._catchup_task: asyncio.Task[Any] | None = None
        self._catchup_pending_boundary: float | None = None
        self._catchup_retry_task: asyncio.Task[Any] | None = None
        self._catchup_status: dict[str, Any] = {"pending": 0, "dropped": 0, "windows": []}
        self._last_catchup_stats: dict[str, int] | None = None
        self._heartbeat_task: asyncio.Task[Any] | None = None
        self._bot_poll_task: asyncio.Task[Any] | None = None
        self._bot_poll_logged_at: float | None = None
        self._inbox: LarkInbox | None = None
        self._ingress_lock = asyncio.Lock()
        self._chat_ingress_locks: dict[str, list[Any]] = {}
        self._in_flight_messages: set[str] = set()
        self._in_flight_ingress: int = 0
        self._ingress_tasks: set[asyncio.Task[Any]] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._running = False
        # Active in-flight turns per chat for steering follow-ups.
        self._active_turns_by_chat: dict[str, set[str]] = {}
        self._active_turn_chat: dict[str, str] = {}
        # correlation_id → lark chat_id for reply routing
        self._correlation_chat: dict[str, str] = {}
        # correlation_id → the group message it answers: its answer and status message reply to it
        self._group_message: dict[str, str] = {}
        self._thread_messages: dict[str, None] = {}  # the latest _THREAD_MESSAGES_KEPT, oldest first
        # Monotonic per-chat message activity sequence (excluding status bubble open/progress edits)
        # and the snapshot taken when each turn's status bubble opened.
        self._chat_activity: dict[str, int] = {}
        self._status_chat_seq: dict[str, tuple[str, int]] = {}
        self._user_p2p_chat: dict[str, str] = {}
        self._chat_stop_gen: dict[str, int] = {}

    @property
    def channel_type(self) -> str:
        return self._channel_type

    @property
    def channel_id(self) -> str:
        return self._channel_id

    async def start(self, bus: MessageBus) -> None:
        if not self._allowlist.ids:
            # The Manager runs any command it is asked to: nobody may reach it unlisted.
            logger.error("%s not started: its sender allowlist is empty", self.channel_id)
            return

        if not self._transport.available():
            logger.warning("%s not started: its transport is unavailable", self.channel_id)
            return

        self._transport.startup_gate = self.outbound_gate
        self._channel_outbox.startup_gate = self.outbound_gate

        if self.channel_type in ("lark", "lark_bot"):
            self._inbox = await LarkInbox.open(bus.runtime_root / ".local" / "lark" / self.channel_id / "inbox.sqlite3")
            if isinstance(self._transport.inner, CliTransport):
                self._transport.inner.thread_inbox = self._inbox
            if hasattr(self._transport.inner, "inbox"):
                self._transport.inner.inbox = self._inbox
            boundary = self._inbox.boundary
            # Discovery itself can fail or be cancelled while live checkpoints advance.
            if boundary is not None:
                await self._inbox.defer_discovery(boundary - _CATCHUP_OVERLAP, time())
            # Keep the live boundary until the consumer is healthy.
            await self._inbox.checkpoint(boundary if boundary is not None else time())
            self._catchup_status = await self._inbox.catchup_status()
        else:
            boundary = None
        if self.channel_type != "lark":
            if self._resolve_chat is not None and any(
                    (route := self._resolve_chat(self.channel_id, chat_id)).explicit
                    and (route.sender_policy == SenderPolicy.CHAT
                         or any(sender.startswith("cli_") for sender in route.senders | self._allowlist.ids))
                    for chat_id in await self._bound_chats()):
                logger.warning(
                    "%s: messages sent by other bots are not received on this channel type unless the app "
                    "has Lark's permission to receive bot messages; alternatively use the lark-cli channel's "
                    "polling", self.channel_id)
        await self._channel_outbox.start_if_needed()
        self._bus = bus
        self._running = True
        self._outbound_task = asyncio.create_task(self._outbound_loop())
        self._collector_task = asyncio.create_task(self._event_collector_loop())
        if self._transport.kind is LarkTransportKind.CLI and self._cards is not None \
                and card_actions.has_buttons(self._channel_id):
            # Presses come over their own lark-cli subscription, supervised apart from the message stream.
            self._card_task = asyncio.create_task(self._card_supervisor())
        if self._inbox is not None:
            self._catchup_task = asyncio.create_task(self._run_catchup(boundary))
            self._heartbeat_task = asyncio.create_task(self._heartbeat())
            if self.channel_type == "lark":
                self._bot_poll_task = asyncio.create_task(self._bot_poll_loop())
        logger.info("%s adapter started", self.channel_id)

    async def stop(self) -> None:
        # Cancellation during admission/download must not move the recovery boundary past that message.
        ready = getattr(self._transport, "consumer_started", None)
        clean = (not self._ingress_lock.locked()
                 and self._in_flight_ingress == 0
                 and not self._ingress_tasks
                 and ready is not None and ready.is_set())
        stopped_at = time()
        self._running = False
        self._catchup_pending_boundary = None
        for task in (self._bot_poll_task, self._heartbeat_task, self._catchup_task, self._catchup_retry_task,
                     self._outbound_task, self._collector_task):
            if task:
                # A loop can lose a cancel (see ``cancel_and_wait``). The collector's own end takes up to two stop
                # graces of its consumer: cancelled again sooner, it would leave the lark-cli process behind.
                await cancel_and_wait(task, again_after=2 * _CONSUMER_STOP_GRACE_SEC + RECANCEL_SEC
                                      if task is self._collector_task else RECANCEL_SEC)
                if not task.cancelled():
                    task.result()  # a loop that had failed still raises here
        await cancel_tasks(tuple(self._ingress_tasks), again_after=RECANCEL_SEC)
        if self._bg_tasks:
            await cancel_tasks(tuple(self._bg_tasks), again_after=RECANCEL_SEC)
        if self._card_task is not None:
            await cancel_and_wait(self._card_task, again_after=2 * _CONSUMER_STOP_GRACE_SEC + RECANCEL_SEC)
            self._card_task = None
        for press in tuple(self._card_tasks):
            await cancel_and_wait(press, again_after=RECANCEL_SEC)
        await self._status.stop()
        await self._single_cards.stop()
        self._status_chat_seq.clear()
        self._active_turns_by_chat.clear()
        self._active_turn_chat.clear()
        await self._reactions.stop()
        await self._channel_outbox.stop()
        await self._transport.aclose()
        if isinstance(self._transport.inner, CliTransport):
            self._transport.inner.thread_inbox = None
        if hasattr(self._transport.inner, "inbox"):
            self._transport.inner.inbox = None
        if self._inbox is not None:
            if clean:
                await self._inbox.checkpoint(stopped_at)
            await self._inbox.close()
            self._inbox = None
        logger.info("%s adapter stopped", self.channel_id)

    def _spawn_bg_task(self, coro: Awaitable[Any], label: str) -> asyncio.Task[Any]:
        """Run non-critical persistence in a tracked background task so ingress/ack never stalls."""
        async def _runner() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("%s: background %s failed", self.channel_id, label, exc_info=True)

        task = asyncio.create_task(_runner())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _mark_turn_active(self, chat_id: str | None, correlation_id: str | None) -> None:
        if not chat_id or not correlation_id:
            return
        prev_chat = self._active_turn_chat.pop(correlation_id, None)
        if prev_chat is not None and prev_chat != chat_id:
            prev_set = self._active_turns_by_chat.get(prev_chat)
            if prev_set is not None:
                prev_set.discard(correlation_id)
                if not prev_set:
                    self._active_turns_by_chat.pop(prev_chat, None)
        self._active_turn_chat[correlation_id] = chat_id
        self._active_turns_by_chat.setdefault(chat_id, set()).add(correlation_id)
        while len(self._active_turn_chat) > _CHAT_ACTIVITY_KEPT:
            old_corr = next(iter(self._active_turn_chat))
            old_chat = self._active_turn_chat.pop(old_corr)
            old_set = self._active_turns_by_chat.get(old_chat)
            if old_set is not None:
                old_set.discard(old_corr)
                if not old_set:
                    self._active_turns_by_chat.pop(old_chat, None)

    def _mark_turn_finished(self, correlation_id: str | None) -> None:
        if not correlation_id:
            return
        chat_id = self._active_turn_chat.pop(correlation_id, None)
        if chat_id is not None:
            active = self._active_turns_by_chat.get(chat_id)
            if active is not None:
                active.discard(correlation_id)
                if not active:
                    self._active_turns_by_chat.pop(chat_id, None)

    def _clear_chat_active_turns(self, chat_id: str | None) -> None:
        if not chat_id:
            return
        active = self._active_turns_by_chat.pop(chat_id, None)
        if active:
            for corr_id in active:
                self._active_turn_chat.pop(corr_id, None)

    def _has_active_turn(self, chat_id: str | None) -> bool:
        return bool(chat_id and self._active_turns_by_chat.get(chat_id))

    def _bump_chat_stop_gen(self, chat_id: str) -> int:
        gen = self._chat_stop_gen.pop(chat_id, 0) + 1
        self._chat_stop_gen[chat_id] = gen
        while len(self._chat_stop_gen) > _CHAT_ACTIVITY_KEPT:
            del self._chat_stop_gen[next(iter(self._chat_stop_gen))]
        return gen

    def _note_chat_activity(self, chat_id: str | None) -> None:
        """Record a non-status inbound or outbound message in ``chat_id``."""
        if not chat_id:
            return
        seq = self._chat_activity.pop(chat_id, 0) + 1
        self._chat_activity[chat_id] = seq
        while len(self._chat_activity) > _CHAT_ACTIVITY_KEPT:
            del self._chat_activity[next(iter(self._chat_activity))]

    def _remember_user_chat(self, user_id: str | None, chat_id: str | None) -> None:
        if not user_id or not chat_id or not user_id.startswith("ou_") or not chat_id.startswith("oc_"):
            return
        self._user_p2p_chat.pop(user_id, None)
        self._user_p2p_chat[user_id] = chat_id
        while len(self._user_p2p_chat) > _CHAT_ACTIVITY_KEPT:
            del self._user_p2p_chat[next(iter(self._user_p2p_chat))]

    def _resolve_user_chat(self, user_id: str | None) -> str | None:
        if not user_id:
            return None
        lookup = getattr(self._transport, "user_chat_id", None)
        if callable(lookup):
            chat_id = lookup(user_id)
            if isinstance(chat_id, str) and chat_id:
                self._remember_user_chat(user_id, chat_id)
                return chat_id
        return self._user_p2p_chat.get(user_id)

    @asynccontextmanager
    async def _chat_ingress_guard(self, chat_id: str) -> AsyncIterator[None]:
        entry = self._chat_ingress_locks.get(chat_id)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._chat_ingress_locks[chat_id] = entry
        lock, _ = entry
        entry[1] += 1
        try:
            async with lock:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._chat_ingress_locks.get(chat_id) is entry:
                del self._chat_ingress_locks[chat_id]

    def _resolve_route(self, envelope: MessageEnvelope, *, warn_mismatch: bool = False) -> _ResolvedRoute | None:
        """Resolve an outbound envelope's Lark destination: its ``reply_route`` is authoritative when present;
        the in-memory correlation caches are only a fallback for envelopes that carry no route."""
        corr_id = envelope.correlation_id
        cached_chat = self._correlation_chat.get(corr_id)
        cached_parent = self._group_message.get(corr_id)
        raw_route = envelope.metadata.get("reply_route") if envelope.target == self._address else None
        route = raw_route if isinstance(raw_route, dict) else None
        route_chat = route.get("chat_id") if route is not None else None
        if isinstance(route_chat, str) and route_chat:
            raw_parent = route.get("reply_to")
            reply_to = raw_parent if isinstance(raw_parent, str) and raw_parent else None
            raw_thread = route.get("reply_in_thread")
            reply_in_thread = raw_thread if isinstance(raw_thread, bool) else None
            if warn_mismatch:
                chat_mismatch = cached_chat is not None and cached_chat != route_chat
                # DM task progress records reply_to on origin_reply_route while _group_message is group-only.
                parent_mismatch = (
                    (cached_parent is not None and cached_parent != reply_to)
                    or (cached_chat is not None and cached_parent is None and reply_to is not None
                        and envelope.message_type is not MessageType.STATUS_UPDATE)
                )
                thread_mismatch = (
                    reply_in_thread is False
                    and reply_to is not None
                    and reply_to in self._thread_messages
                )
                if chat_mismatch or parent_mismatch or thread_mismatch:
                    logger.warning(
                        _ROUTE_CACHE_MISMATCH_LOG,
                        self.channel_id, corr_id, cached_chat, cached_parent, route_chat, reply_to,
                    )
            return _ResolvedRoute(
                chat_id=route_chat,
                reply_to=reply_to,
                reply_in_thread=reply_in_thread,
                from_route=True,
            )
        if cached_chat is not None:
            return _ResolvedRoute(chat_id=cached_chat, reply_to=cached_parent, from_route=False)
        return None

    def _reply_in_thread(self, route: _ResolvedRoute) -> bool:
        """Whether a reply to ``route.reply_to`` stays in its thread.

        An explicit boolean on the envelope's ``reply_route`` is authoritative; an envelope without the flag
        (pre-change journal entries or routeless envelopes) falls back to ``_thread_messages``.
        """
        if route.reply_to is None:
            return False
        if route.reply_in_thread is not None:
            if route.reply_in_thread and route.reply_to not in self._thread_messages:
                logger.info(_THREAD_FROM_ROUTE_LOG, self.channel_id, route.chat_id, route.reply_to)
            return route.reply_in_thread
        return route.reply_to in self._thread_messages

    def _is_multi_manager_chat(self, chat_id: str | None) -> bool:
        if not chat_id or self._resolve_chat is None:
            return False
        try:
            decision = self._resolve_chat(self.channel_id, chat_id)
            return len(decision.pool) > 1 or (decision.global_router and not decision.explicit)
        except Exception:
            return False

    def _reply_attribution(self, chat_id: str | None) -> ReplyAttribution:
        if not chat_id or self._resolve_chat is None:
            return ReplyAttribution.PREFIX
        try:
            return self._resolve_chat(self.channel_id, chat_id).reply_attribution
        except Exception:
            return ReplyAttribution.PREFIX

    async def _multi_manager_name(self, chat_id: str | None, manager_id: str) -> str | None:
        if not self._is_multi_manager_chat(chat_id):
            return None
        loader = self._manager_info_loader or load_manager_route_infos
        try:
            infos = await loader([manager_id])
            info = infos.get(manager_id)
            return info.name if info is not None else None
        except Exception:
            return None

    async def _load_operator_id(self) -> str | None:
        if self._operator_id_loader is not None:
            return await self._operator_id_loader(self.channel_id)
        from ..operator_identity import operator_sender_id

        try:
            async with asyncio.timeout(1.0):
                return await operator_sender_id(self.channel_id)
        except Exception:
            return None

    async def _load_bound_routing_rules(self) -> tuple[Any, ...]:
        if self._routing_rules_loader is None:
            return ()
        try:
            async with asyncio.timeout(1.0):
                return tuple(await self._routing_rules_loader())
        except Exception:
            logger.warning("%s: could not load routing_rules within timeout", self.channel_id, exc_info=True)
            return ()

    async def deliver(self, envelope: MessageEnvelope) -> DeliveryReceipt:
        source = ("notice" if envelope.message_type is MessageType.CHAT_NOTICE else
                  "progress" if envelope.message_type is MessageType.STATUS_UPDATE else "answer")
        resolved = self._resolve_route(envelope)
        chat = resolved.chat_id if resolved is not None else None
        with self._transport.message_scope(envelope.message_id, source=source, chat=chat):
            with lark_quote.capture_delivery() as items:
                receipt = await task_notice_delivery.send(envelope, self._deliver)
            session = lark_quote.QuoteSession.from_payload(envelope.metadata.get("quote_session"))
            if (receipt.success and session is not None and session.manager_id == envelope.source.agent_id
                    and envelope.source.agent_type == "manager" and envelope.message_type is MessageType.AGENT_REPLY
                    and not envelope.metadata.get("cards") and len(items) == 1):
                group = resolved.reply_to is not None if resolved is not None else False
                delivery = lark_quote.own_delivery(session, items[0], own=(self._bot_open_id, self._bot_app_id),
                                                   group=group)
                if delivery is not None and delivery.chat_id == chat:
                    self._quote_deliveries[delivery.message_id] = delivery
                    while len(self._quote_deliveries) > _THREAD_MESSAGES_KEPT:
                        del self._quote_deliveries[next(iter(self._quote_deliveries))]
            if (receipt.success and resolved is not None
                    and envelope.source.agent_type == "manager"
                    and envelope.message_type in (MessageType.AGENT_REPLY, MessageType.CLARIFICATION_REQUEST)
                    and self._is_multi_manager_chat(resolved.chat_id)):
                sent_ids = [
                    str(item["message_id"])
                    for item in items
                    if isinstance(item, dict) and item.get("message_id")
                ]
                if receipt.external_id and receipt.external_id not in sent_ids:
                    sent_ids.append(receipt.external_id)
                route_meta = envelope.metadata.get("reply_route")
                thread_id = (
                    (route_meta.get("thread_id") if isinstance(route_meta, dict) else None)
                    or next(
                        (str(item["thread_id"]) for item in items if isinstance(item, dict) and item.get("thread_id")),
                        None,
                    )
                    or resolved.reply_to
                )
                recorder = self._route_recorder or record_message_route_safe
                for mid in sent_ids:
                    await recorder(
                        self.channel_id,
                        mid,
                        resolved.chat_id,
                        envelope.source.agent_id,
                        direction="outbound",
                        route_layer="outbound_reply",
                        thread_id=thread_id,
                    )
            return receipt

    @contextmanager
    def _accept_reply_part(self, progress: ReplyProgress, part: str, *, final: bool):
        if self._outbound_on():
            # The outbox owns settlement. Keep the caller's cancellation and its checkpoint.
            with progress.accepting(part):
                yield
            return
        accepted = False

        def record() -> None:
            nonlocal accepted
            progress.sent(part)
            accepted = True

        try:
            with transport_receipt(record):
                yield
        except asyncio.CancelledError:
            # Settle the envelope only when this cancellation landed after its last part was accepted.
            if not (accepted and final):
                raise

    def _use_single_card(self, envelope: MessageEnvelope) -> bool:
        return (
            self._cards is not None
            and hasattr(self._transport.inner, "send_card")
            and (self._single_card_streaming or bool(envelope.metadata.get("single_card")))
        )

    def _single_card_callbacks(self, resolved: _ResolvedRoute) -> tuple[Any, Any, dict[str, Any]]:
        cards = self._cards
        assert cards is not None
        in_thread = self._reply_in_thread(resolved) if resolved.reply_to is not None else False

        async def _send_card(card: dict[str, Any]) -> str | None:
            if resolved.reply_to is not None:
                mid, _ = await cards.reply(resolved.reply_to, card, reply_in_thread=in_thread)
                return mid
            mid, _ = await cards.send(card, chat_id=resolved.chat_id)
            return mid

        async def _update_card(message_id: str, card: dict[str, Any]) -> None:
            await cards.update(message_id, card)

        cardkit_kwargs: dict[str, Any] = {}
        if hasattr(self._transport.inner, "create_streaming_card"):
            cardkit_kwargs = {
                "create_streaming_card": cards.create_streaming,
                "stream_element_content": cards.stream_content,
                "close_streaming_card": cards.close_streaming,
                "cardkit_supported": lambda: bool(getattr(self._transport, "cardkit_supported", False)),
            }

        return _send_card, _update_card, cardkit_kwargs

    def _is_ignored_status_update(self, envelope: MessageEnvelope) -> bool:
        """Fast pre-redact check for STATUS_UPDATE envelopes that should be dropped without work."""
        if envelope.message_type is not MessageType.STATUS_UPDATE:
            return False
        payload = envelope.payload
        if _is_merged_ack_status(payload):
            self._mark_turn_finished(envelope.correlation_id)
            return True
        kind = payload.get("kind")
        has_thinking = "thinking_delta" in payload or kind == "thinking_delta"
        has_tool_start = "tool_start" in payload or kind == "tool_start"
        has_delta = kind == "delta" or bool(payload.get("delta"))
        if has_thinking or has_tool_start or has_delta:
            use_single_card = self._use_single_card(envelope) or self._single_cards.has_active(envelope.correlation_id)
            if not use_single_card:
                return True
            if has_tool_start and _extract_tool_start(payload) is not None:
                return False
            if has_thinking:
                return not _extract_thinking_delta(payload)
            return not str(payload.get("text") or "")
        if not payload.get("phase") and not str(payload.get("text") or "").strip():
            return True
        return False

    async def _deliver(self, envelope: MessageEnvelope) -> DeliveryReceipt:
        """Show a phase on the message's status line, send task progress or a task's end notice as a message of
        its own, or send the answer to the chat the message came from and close its status line."""
        if self._is_ignored_status_update(envelope):
            return DeliveryReceipt(channel=self.channel_type, success=True)
        envelope = replace(envelope, payload={
            key: files.redact(value, self._runtime_root, paths=envelope.metadata.get("attachment_paths", ()))
            if isinstance(value, str) else value for key, value in envelope.payload.items()
        })
        receipt_kwargs = ({"return_id": True} if chat_settings.metrics_enabled()
                          and isinstance(envelope.metadata.get("proactive"), dict) else {})
        if envelope.message_type is MessageType.CHAT_NOTICE:
            # A task's end, to who it recorded, in order behind its progress.
            notice = Notice.from_payload(envelope.payload)
            if notice is None:
                return DeliveryReceipt(channel=self.channel_type, success=False, error="a notice without a Lark target")
            progress = ReplyProgress(self._bus, envelope)
            if notice.result_file is not None:
                receipt = await self._deliver_notice_with_file(envelope, notice, progress, receipt_kwargs=receipt_kwargs)
            else:
                text = for_group(notice.text) if notice.target.group else notice.text
                await store_envelope_body(self.channel_id, envelope, text)
                with direct_reply(progress):
                    receipt = await self._send_notice(notice.target, text, **receipt_kwargs)
            note = getattr(self._bus, "note_send_returned", None)
            if receipt.success and not receipt.pending and note is not None:
                note(envelope.message_id)
            return receipt
        corr_id = envelope.correlation_id
        resolved = self._resolve_route(envelope, warn_mismatch=True)
        if resolved is None:
            return DeliveryReceipt(
                channel=self.channel_type,
                success=False,
                error=f"no chat_id for correlation {corr_id}",
                failure=DeliveryFailure.NO_CHAT,
            )

        if envelope.message_type is MessageType.STATUS_UPDATE:
            payload = envelope.payload
            kind = payload.get("kind")
            use_single_card = self._use_single_card(envelope) or self._single_cards.has_active(corr_id)
            if use_single_card and self._cards is not None and hasattr(self._transport.inner, "send_card"):
                status_text: str | None = None
                thinking_chunk = _extract_thinking_delta(payload)
                tool_name = _extract_tool_start(payload)
                if thinking_chunk:
                    status_text = self._single_cards.append_thinking(corr_id, thinking_chunk)
                elif tool_name is not None:
                    safe_tool = files.redact(
                        tool_name, self._runtime_root, paths=envelope.metadata.get("attachment_paths", ()),
                    )
                    status_text = self._single_cards.set_tool(corr_id, safe_tool)
                elif kind == "delta" or payload.get("delta"):
                    chunk = str(payload.get("text") or "")
                    if chunk:
                        status_text = self._single_cards.append_delta(corr_id, chunk)
                elif status_kind(payload) is StatusKind.PHASE:
                    if payload.get("activity") == "tool" and payload.get("tool"):
                        status_text = self._single_cards.set_tool(corr_id, str(payload["tool"]))
                    else:
                        label_info = phase_label(payload)
                        phase_str = f"⏳ 处理中：{label_info[0]}" if label_info is not None else "⏳ 处理中…"
                        status_text = self._single_cards.set_phase(corr_id, phase_str)
                if status_text is not None:
                    self._mark_turn_active(resolved.chat_id, corr_id)
                    if resolved.from_route and corr_id not in self._correlation_chat:
                        self._correlation_chat[corr_id] = resolved.chat_id
                        if resolved.reply_to is not None:
                            self._group_message[corr_id] = resolved.reply_to
                    send_card_fn, update_card_fn, cardkit_kwargs = self._single_card_callbacks(resolved)

                    async def _progress_fallback(final_text: str) -> str | None:
                        receipt = await self._send_answer_body(
                            envelope, resolved.chat_id, final_text, reply_to=resolved.reply_to,
                            reply_in_thread=self._reply_in_thread(resolved) if resolved.reply_to is not None else False,
                            final=True, **receipt_kwargs)
                        if not receipt.success:
                            raise RuntimeError(receipt.error or "fallback send failed")
                        return receipt.external_id

                    await self._single_cards.update_progress(
                        corr_id,
                        status_text,
                        send_card=send_card_fn,
                        update_card=update_card_fn,
                        send_fallback=_progress_fallback,
                        **cardkit_kwargs,
                    )
                    return DeliveryReceipt(channel=self.channel_type, success=True)
            match status_kind(payload):
                case StatusKind.PHASE:
                    self._mark_turn_active(resolved.chat_id, corr_id)
                    if resolved.from_route and corr_id not in self._correlation_chat:
                        self._correlation_chat[corr_id] = resolved.chat_id
                        if resolved.reply_to is not None:
                            self._group_message[corr_id] = resolved.reply_to
                    was_open = self._status.opened_at(corr_id) is not None
                    seq_before = self._chat_activity.get(resolved.chat_id, 0)
                    token = _ACTIVE_STATUS_ROUTE.set(resolved)
                    try:
                        await self._status.update(corr_id, corr_id, envelope.payload)
                    finally:
                        _ACTIVE_STATUS_ROUTE.reset(token)
                    if not was_open and self._status.opened_at(corr_id) is not None:
                        self._status_chat_seq[corr_id] = (resolved.chat_id, seq_before)
                        while len(self._status_chat_seq) > _STATUS_OPEN_MAX:
                            del self._status_chat_seq[next(iter(self._status_chat_seq))]
                case StatusKind.PROGRESS:
                    # Task progress leaves the status line alone and does not populate live routing caches.
                    # Online non-thread progress keeps main's chat send; only explicit thread progress or
                    # post-restart recovery (correlation absent from live cache) replies to the parent message.
                    self._status.note_progress(corr_id)
                    text = str(envelope.payload["text"])
                    use_reply = (
                        resolved.from_route
                        and resolved.reply_to is not None
                        and (resolved.reply_in_thread is True or corr_id not in self._correlation_chat)
                    )
                    if use_reply:
                        await store_envelope_body(self.channel_id, envelope, text,
                                                  chat=resolved.chat_id, group=True)
                        # Only online progress (corr_id in live cache) requests a proactive message id, matching
                        # main's online send; post-restart recovery keeps main's plain reply (external_id=None).
                        reply_receipt = receipt_kwargs if corr_id in self._correlation_chat else {}
                        try:
                            in_thread = self._reply_in_thread(resolved)
                            if reply_receipt:
                                message_id = await self._metrics_id(
                                    self._reply(resolved.reply_to, chat_id=resolved.chat_id,
                                                markdown=text, reply_in_thread=in_thread,
                                                **reply_receipt)
                                )
                            else:
                                await self._reply(resolved.reply_to, chat_id=resolved.chat_id,
                                                  markdown=text, reply_in_thread=in_thread)
                                message_id = None
                        except LarkCliError as exc:
                            logger.warning("%s: a recovered task progress reply failed: %s", self.channel_id, exc)
                            if exc.code in MESSAGE_GONE_CODES:
                                return await self._send_message(resolved.chat_id, text, **receipt_kwargs)
                            return DeliveryReceipt(channel=self.channel_type, success=False, error=str(exc),
                                                   outcome=(PostOutcome.REJECTED if exc.refused
                                                            else PostOutcome.UNKNOWN))
                        self._note_chat_activity(resolved.chat_id)
                        return DeliveryReceipt(channel=self.channel_type, success=True, external_id=message_id)
                    group = (
                        False if (resolved.from_route and resolved.reply_to is None)
                        else corr_id in self._group_message
                    )
                    await store_envelope_body(self.channel_id, envelope, text,
                                              chat=resolved.chat_id, group=group)
                    return await self._send_message(resolved.chat_id, text, **receipt_kwargs)
            return DeliveryReceipt(channel=self.channel_type, success=True)

        if not envelope.payload.get("autonomous"):
            self._mark_turn_finished(corr_id)
        if resolved.from_route and corr_id not in self._correlation_chat:
            self._correlation_chat[corr_id] = resolved.chat_id
            if resolved.reply_to is not None:
                self._group_message[corr_id] = resolved.reply_to

        text = self._format_reply(envelope)
        if not text:
            return DeliveryReceipt(channel=self.channel_type, success=True)
        if (envelope.source.agent_type == "manager"
                and envelope.message_type in (MessageType.AGENT_REPLY, MessageType.CLARIFICATION_REQUEST)
                and self._is_multi_manager_chat(resolved.chat_id)):
            receipt_kwargs = {**receipt_kwargs, "return_id": True}
            if should_attribute_reply(
                self._reply_attribution(resolved.chat_id),
                multi_manager=True,
                route_layer=envelope.metadata.get("route_layer"),
            ):
                manager_name = await self._multi_manager_name(resolved.chat_id, envelope.source.agent_id)
                if manager_name:
                    text = format_multi_manager_reply(text, manager_name, multi_manager=True)

        in_cards = "card_index" in envelope.metadata.get("answer_delivery", {})
        cards: list[card_actions.Card] = []
        if (self._cards is not None or in_cards) and envelope.metadata.get("cards"):
            text, cards = card_actions.shown(text, envelope.metadata["cards"])
        if text:
            await store_envelope_body(self.channel_id, envelope, text, chat=resolved.chat_id,
                                      group=resolved.reply_to is not None)
        # The persisted route, not the live thread cache, decides whether this answer stays in its thread.
        in_thread = self._reply_in_thread(resolved) if (text or cards) and resolved.reply_to is not None else False
        journal = answer_journal()
        # A direct deliver has no answer journal. Completed parts still stay on the bus until shutdown writes them,
        # so a restart continues at the first part whose send had not returned.
        progress = None if journal is not None else ReplyProgress(self._bus, envelope)
        body = DeliveryReceipt(self.channel_type, True)
        is_normal_reply = (
            not envelope.payload.get("autonomous")
            and not envelope.payload.get("error")
            and envelope.payload.get("outcome") != "stopped"
        )
        if is_normal_reply and not cards and not in_cards and text.strip() == "[NO_REPLY]":
            note = getattr(self._bus, "note_send_returned", None)
            if note is not None:
                note(envelope.message_id)
            self._status_chat_seq.pop(corr_id, None)
            delete_fn = (
                (lambda _chat, mid: self._transport.delete(mid))
                if hasattr(self._transport, "delete")
                else None
            )
            await self._status.dismiss(corr_id, delete_fn)
            if self._single_cards.has_active(corr_id):
                await self._single_cards.dismiss(
                    corr_id,
                    delete_fn=(lambda mid: self._transport.delete(mid)) if hasattr(self._transport, "delete") else None,
                )
            return DeliveryReceipt(self.channel_type, True)
        replaced_id: str | None = None
        if self._single_cards.has_active(corr_id):
            if text and not cards and not in_cards and (progress is None or not progress.resumed("text")):
                fallback_receipt: DeliveryReceipt | None = None

                async def _single_card_fallback(final_text: str) -> str | None:
                    nonlocal fallback_receipt
                    with self._accept_reply_part(progress, "text", final=True) if progress else nullcontext():
                        fallback_receipt = await self._send_answer_body(
                            envelope, resolved.chat_id, final_text, reply_to=resolved.reply_to,
                            reply_in_thread=in_thread, final=True, **receipt_kwargs)
                    if not fallback_receipt.success:
                        raise RuntimeError(fallback_receipt.error or "fallback send failed")
                    return fallback_receipt.external_id

                overflow_idx = 0

                async def _single_card_overflow(chunk_text: str) -> str | None:
                    nonlocal overflow_idx
                    overflow_idx += 1
                    with self._transport.message_scope(
                        f"card-overflow:{envelope.message_id}:{overflow_idx}", chat=resolved.chat_id,
                    ):
                        chunk_receipt = await self._send_answer_body(
                            envelope, resolved.chat_id, chunk_text, reply_to=resolved.reply_to,
                            reply_in_thread=in_thread, final=True, **receipt_kwargs)
                    if not chunk_receipt.success:
                        raise RuntimeError(chunk_receipt.error or "overflow chunk send failed")
                    return chunk_receipt.external_id

                outcome = await self._single_cards.finalize(
                    corr_id, text, send_fallback=_single_card_fallback, send_overflow=_single_card_overflow,
                )
                if outcome is not None:
                    if fallback_receipt is not None:
                        body = fallback_receipt
                    else:
                        body = DeliveryReceipt(
                            self.channel_type, outcome.success,
                            external_id=outcome.message_id, error=outcome.error,
                        )
                        if outcome.success:
                            self._note_chat_activity(resolved.chat_id)
                    replaced_id = outcome.message_id or "__single_card__"
                    if progress is not None and body.success:
                        progress.sent("text")
            else:
                await self._single_cards.dismiss(
                    corr_id,
                    delete_fn=(lambda mid: self._transport.delete(mid)) if hasattr(self._transport, "delete") else None,
                )
        fits_single_bubble = bool(text) and _fits_single_bubble(text)
        status_entry = self._status_chat_seq.get(corr_id)
        no_intervening_activity = (
            status_entry is not None
            and status_entry[0] == resolved.chat_id
            and self._chat_activity.get(resolved.chat_id, 0) == status_entry[1]
        )
        can_replace_status = (
            replaced_id is None
            and fits_single_bubble
            and not cards
            and not in_cards
            and is_normal_reply
            and not envelope.metadata.get("answer_delivery")
            and (progress is None or not progress.resumed("text"))
            and hasattr(self._transport.inner, "edit")
            and no_intervening_activity
            and self._status.replaceable(corr_id, max_elapsed=_SHORT_TURN_REPLACE_SECONDS)
        )
        if can_replace_status:

            async def _replace_status(message_id: str) -> None:
                nonlocal replaced_id
                self._quote_deliveries.pop(message_id, None)
                await self._transport.edit(message_id, markdown=text)
                replaced_id = message_id

            if await self._status.replace(
                corr_id,
                _replace_status,
                max_elapsed=_SHORT_TURN_REPLACE_SECONDS,
                mark_broken=lambda exc: isinstance(exc, LarkCliError) and exc.code in MESSAGE_GONE_CODES,
            ):
                self._status_chat_seq.pop(corr_id, None)
                body = DeliveryReceipt(self.channel_type, True, external_id=replaced_id)
                if progress is not None:
                    progress.sent("text")
        if text and not in_cards and replaced_id is None:
            if progress is not None and progress.resumed("text"):
                self._transport.skip_message_part()
            else:
                with self._accept_reply_part(progress, "text", final=not cards) if progress else nullcontext():
                    body = await self._send_answer_body(
                        envelope, resolved.chat_id, text, reply_to=resolved.reply_to,
                        reply_in_thread=in_thread, final=not cards, **receipt_kwargs)
                if progress is not None and body.success:
                    progress.sent("text")
        receipt = body
        if cards and body.success and not body.pending:
            async def send_card(card: card_actions.Card, _index: int, _use_outbox: bool) -> DeliveryReceipt:
                return await self._answer_card(
                    corr_id, resolved.chat_id, card, reply_to=resolved.reply_to,
                    reply_in_thread=in_thread, from_route=resolved.from_route)

            async def send_text(text: str, index: int) -> DeliveryReceipt:
                with self._transport.message_scope(
                        f"card-text:{envelope.message_id}:{index}", chat=resolved.chat_id):
                    return await self._send_answer_body(
                        envelope, resolved.chat_id, text, reply_to=resolved.reply_to,
                        reply_in_thread=in_thread, final=index == len(cards) - 1)

            if journal is not None:
                receipt = await deliver_cards(
                    journal, envelope, self.channel_type, resolved.chat_id, cards,
                    send_card, send_text, body=body if text else None,
                    enabled=chat_settings.outbound_enabled())
            else:
                assert progress is not None
                for index, card in enumerate(cards):
                    part = f"card:{index}"
                    fallback_part = f"{part}:text"
                    if progress.resumed(part) or progress.resumed(fallback_part):
                        continue
                    stage = progress.card_stage(part)
                    if stage is ReplyPartStage.FALLBACK:
                        sent = DeliveryReceipt(self.channel_type, False, outcome=PostOutcome.REJECTED)
                    elif stage is ReplyPartStage.UNCERTAIN:
                        sent = DeliveryReceipt.uncertain(self.channel_type)
                    else:
                        with direct_reply(progress, part):
                            sent = await send_card(card, index, False)
                    if sent.result is PostOutcome.REJECTED and not sent.pending:
                        progress.set_stage(part, ReplyPartStage.FALLBACK)
                        if progress.begin_part(fallback_part):
                            sent = DeliveryReceipt(self.channel_type, True)
                            with self._accept_reply_part(progress, fallback_part, final=index == len(cards) - 1):
                                sent = await send_text(card.text, index)
                            if not sent.pending:
                                progress.finish_part(fallback_part, sent.result)
                        else:
                            sent = DeliveryReceipt.uncertain(self.channel_type)
                    elif not sent.pending:
                        progress.finish_part(part, sent.result)
                    if sent.success and not sent.pending:
                        progress.sent(part)
                    if not text or not sent.success or sent.pending:
                        receipt = sent
                    if not sent.success or sent.pending:
                        break
        note = getattr(self._bus, "note_send_returned", None)
        if receipt.success and not receipt.pending and note is not None:
            note(envelope.message_id)
        if not envelope.payload.get("autonomous"):
            self._status_chat_seq.pop(corr_id, None)
            await self._status.finish(corr_id, error=envelope.payload.get("error"),
                                      stopped=envelope.payload.get("outcome") == "stopped",
                                      send_failed=not receipt.success)
        return receipt

    async def _send_answer_body(self, envelope: MessageEnvelope, chat_id: str, text: str, *,
                                reply_to: str | None = None, reply_in_thread: bool | None = None, final: bool,
                                **receipt_kwargs: Any) -> DeliveryReceipt:
        """Send one answer body. ``reply_to`` is the resolved parent: a route with no parent sends to the chat
        even when a stale group cache still names one. A failed or pending receipt stays unsettled for retry."""
        journal = answer_journal()
        use_outbox = (await answer_uses_outbox(journal, envelope, chat_settings.outbound_enabled())
                      if journal is not None else None)
        if journal is not None and use_outbox is False:
            operation = "reply" if reply_to is not None else "send"
            await self._transport._wait_for_startup(operation)
            answer = DirectAnswer(journal, envelope, self.channel_type, chat_id, text)

            async def send_direct(_formatted: bool) -> str | None:
                if reply_to is not None:
                    call = self._reply(reply_to, chat_id=chat_id, markdown=text, reply_in_thread=reply_in_thread,
                                       **receipt_kwargs)
                    return await self._metrics_id(call) if receipt_kwargs else await call
                if receipt_kwargs:
                    call = self._transport.send(chat_id=chat_id, markdown=text, **receipt_kwargs)
                    return await self._metrics_id(call)
                await self._send_lark_message(chat_id, text)
                return None

            with self._transport.answer_body(None, outbox=False):
                try:
                    receipt = await answer.send_part(
                        0, send_direct, checkpoint_success=bool(envelope.metadata.get("cards")))
                except asyncio.CancelledError:
                    if not final or answer.state.get("next_part", 0) < 1:
                        raise
                    # The receipt checkpoint already advanced this answer past its accepted part.
                    receipt = DeliveryReceipt(self.channel_type, True)
            completed = await answer.complete(receipt)
            if completed.success:
                self._note_chat_activity(chat_id)
            return completed

        async def send():
            with self._transport.answer_body(first_line(text) if journal is not None else None, outbox=use_outbox):
                if reply_to is not None:
                    return await self._send_reply(
                        envelope.correlation_id, text, reply_to=reply_to, chat_id=chat_id,
                        reply_in_thread=reply_in_thread,
                        **receipt_kwargs)
                return await self._send_message(chat_id, text, **receipt_kwargs)

        result = await outbox_answer(journal, envelope, self.channel_type, send) if journal is not None else await send()
        if result.success:
            self._note_chat_activity(chat_id)
        return result

    async def _reply(self, message_id: str, *, chat_id: str | None = None, reply_in_thread: bool | None = None,
                     **kwargs: Any) -> str | None:
        in_thread = (message_id in self._thread_messages) if reply_in_thread is None else reply_in_thread
        if in_thread:
            kwargs["reply_in_thread"] = True
        if chat_id is not None and isinstance(self._transport.inner, CliTransport):
            kwargs["chat_id"] = chat_id
        return await self._transport.reply(message_id, **kwargs)

    async def _answer(self, correlation_id: str, *, text: str | None = None,
                      markdown: str | None = None, return_id: bool = False) -> str | None:
        """Answer the triggering group message, or send to its direct chat."""
        message_id = self._group_message.get(correlation_id)
        if message_id is not None:
            return await self._reply(message_id, chat_id=self._correlation_chat.get(correlation_id),
                                     text=text, markdown=markdown, return_id=return_id)
        return await self._transport.send(chat_id=self._correlation_chat[correlation_id], text=text, markdown=markdown,
                                          return_id=return_id)

    async def _metrics_id(self, send: Awaitable[str | None]) -> str | None:
        try:
            return await send
        except LarkCliOutputError:
            # The command succeeded: an unreadable receipt must not trigger a resend.
            logger.warning("%s: sent a message without a readable receipt", self.channel_id)
            return None

    async def _send_reply(self, correlation_id: str, text: str, *, return_id: bool = False,
                          reply_to: str | None = None, chat_id: str | None = None,
                          reply_in_thread: bool | None = None) -> DeliveryReceipt:
        """Answer a group message with a Markdown reply to it."""
        try:
            if reply_to is not None:
                send = self._reply(reply_to, chat_id=chat_id, markdown=text, reply_in_thread=reply_in_thread,
                                   **({"return_id": True} if return_id else {}))
            else:
                send = self._answer(correlation_id, markdown=text, **({"return_id": True} if return_id else {}))
            message_id = await self._metrics_id(send) if return_id else await send
        except LarkCliError as exc:
            logger.warning("%s: a reply in a group chat failed: %s", self.channel_id, exc)
            return DeliveryReceipt(channel=self.channel_type, success=False, error=str(exc),
                                   outcome=(PostOutcome.REJECTED if exc.refused else PostOutcome.UNKNOWN),
                                   pending=isinstance(exc, OutboundDeliveryError) and exc.receipt.pending)
        return DeliveryReceipt(channel=self.channel_type, success=True, external_id=message_id)

    async def _answer_card(self, correlation_id: str, chat_id: str, card: card_actions.Card, *,
                           reply_to: str | None = None, reply_in_thread: bool | None = None,
                           from_route: bool = False) -> DeliveryReceipt:
        """Send a card where its reply went, under the original message for group replies."""
        if self._cards is None:
            return DeliveryReceipt(self.channel_type, False, error="card transport unavailable",
                                   outcome=PostOutcome.REJECTED)
        content = card_actions.lark_card(replace(card, text=files.redact(card.text, self._runtime_root)))
        message_id = reply_to if from_route else self._group_message.get(correlation_id)
        in_thread = (
            (message_id in self._thread_messages) if reply_in_thread is None else reply_in_thread
        ) if message_id is not None else False
        try:
            if message_id is not None:
                sent = await self._cards.reply(message_id, content, reply_in_thread=in_thread)
            else:
                sent = await self._cards.send(content, chat_id=chat_id)
        except LarkCliError as exc:
            # The caller journals the text fallback. Sending it here would hide a failed card from the retry.
            logger.warning("%s: a card failed: %s", self.channel_id, exc)
            return DeliveryReceipt(self.channel_type, False, error=str(exc),
                                   outcome=PostOutcome.REJECTED if exc.refused else PostOutcome.UNKNOWN)
        if (tracked := current_direct_reply()) is not None:
            progress, part = tracked
            progress.sent(part)
        await card_actions.bind(card, *sent)
        self._note_chat_activity(chat_id)
        return DeliveryReceipt(channel=self.channel_type, success=True)

    def _admits(self, sender: object, decision: RouteDecision | None, *, group: bool,
                log_refusal: bool = True, operator_id: str | None = None, bot: bool = False) -> bool:
        """The admission rule of a message: global-router admission policies, explicit chat bindings, or allowlist."""
        if decision is not None and decision.global_router and not decision.explicit:
            if decision.admission_sender_policy is AdmissionSenderPolicy.OPERATOR_ONLY:
                admitted = (not bot) and isinstance(sender, str) and is_operator_sender(sender, operator_id)
                if not admitted and log_refusal:
                    logger.warning("%s: dropped a message from sender %r under operator_only admission policy",
                                   self.channel_id, str(sender or "<unknown>")[:80])
                return admitted
            if group and decision.admission_sender_policy is AdmissionSenderPolicy.CHAT:
                return True
        chat_policy = group and decision is not None and decision.explicit and decision.sender_policy == "chat"
        return chat_policy or self._allowlist.admits(
            sender, chat_senders=decision.senders if decision is not None else frozenset(), log_refusal=log_refusal)

    async def _card_action(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """Answer a press of a card's button on the long connection (``card_actions.respond``): a toast and the card
        as it is now, in time; a card whose action ends later is replaced then. None (the plain acknowledgement, as
        before cards) while card buttons are off. A press is admitted as a message in that chat would be (a card
        is in the chat it was sent to; in a direct chat only the user can press), and the card's own allowed
        confirmers narrow it further."""
        started = asyncio.get_running_loop().time()
        try:
            if not await asyncio.wait_for(card_actions.enabled(), card_actions.AUTHORIZE_SECONDS):
                return None
        except Exception:
            logger.warning("%s: cannot tell whether card buttons are on; a press is not answered", self.channel_id,
                           exc_info=True)
            return None
        presser, chat = str(event.get("operator_id") or ""), str(event.get("chat_id") or "")
        decision = self._resolve_chat(self.channel_id, chat) if self._resolve_chat is not None and chat else None
        if not self._admits(presser, decision, group=True, log_refusal=False):
            logger.info("%s: a card press by an unlisted sender %s was refused", self.channel_id, presser)
            return card_actions.lark_answer(card_actions.Answer(card_actions.NOT_ALLOWED["confirmation"], "error"))
        message_id = str(event.get("message_id") or "")
        cards = self._cards

        async def direct() -> bool:
            # Whether the press's chat is a direct chat (with the presser, then: a press comes from the bot's chats).
            mode = getattr(self._transport, "chat_mode", None)
            if mode is None or not chat:
                return False
            try:
                return await mode(chat) == "p2p"
            except LarkCliError as exc:
                logger.info("%s: cannot tell the mode of chat %s: %s", self.channel_id, chat, exc)
                return False

        # lark-cli acknowledges the callback itself, with no toast or card in its answer: the card is patched instead.
        patched = getattr(self._transport, "kind", None) is LarkTransportKind.CLI
        authorized = asyncio.Event()  # set by the press itself once every check passed (card_actions.press)
        settled = asyncio.Event()  # the card got its result: a "working" patch must not replace it
        patching = asyncio.Lock()
        original: list[card_actions.Card] = []  # the card as sent, once "working" replaced it

        async def update(card: card_actions.Card) -> None:
            if message_id and cards is not None:
                if not patched:
                    await cards.update(message_id, card_actions.lark_card(card))
                    return
                async with patching:
                    settled.set()
                    await cards.update(message_id, _fitted(card))

        async def working() -> None:
            # Only a press that passed every check changes the card everyone sees (never one that was refused,
            # timed out in its checks or was cancelled).
            if not authorized.is_set():
                return
            card = await card_actions.pressed_card(str(event.get("value") or ""), self.channel_id)
            if message_id and cards is not None and card is not None:
                async with patching:
                    if not settled.is_set():  # the press may have ended while this waited: nothing to show then
                        await cards.update(message_id, _fitted(card_actions.pending(card)))
                        original.append(card)

        async def restore() -> None:
            # The press ended without a card to show: the card goes back as it was sent.
            async with patching:
                was_settled = settled.is_set()
                settled.set()  # a "working" patch that has not gone out yet no longer will
                if original and not was_settled and message_id and cards is not None:
                    await cards.update(message_id, _fitted(original[0]))

        answer = await card_actions.respond(card_actions.Press(self.channel_id, presser, str(event.get("value") or ""),
                                                               chat=chat, message_id=message_id, direct=direct),
                                            update, started=started,
                                            **({"authorized": authorized, "unanswered": restore} if patched else {}))
        if patched:
            try:
                if answer.card is not None:
                    await update(answer.card)
                elif answer.toast == card_actions.RECEIVED and answer.later is None:
                    await working()
            except LarkCliError as exc:
                logger.warning("%s: could not update a card after a press: %s", self.channel_id, exc)
            card_actions.follow(answer, update)
            return None
        card_actions.follow(answer, update)  # sent after this answer's card unless the action outlasts its 3 s
        return card_actions.lark_answer(answer)

    async def post_card(self, target: NotifyTarget, card: Any, *, reply_to: str | None = None,
                        idempotency_key: str | None = None) -> PostReceipt:
        """Post ``card`` with its buttons through the bot token's transport (``post`` otherwise): a reply to
        ``reply_to`` when given, else to the user or the group (the card @-mentions the requester)."""
        if self._cards is None:
            return await self.post(target, card.text, reply_to=reply_to, idempotency_key=idempotency_key)
        content = card_actions.lark_card(replace(card, text=files.redact(card.text, self._runtime_root)))
        try:
            if reply_to:
                message_id, chat = await self._cards.reply(reply_to, content, idempotency_key=idempotency_key,
                                                           reply_in_thread=reply_to in self._thread_messages)
            elif target.kind is TargetKind.USER:
                message_id, chat = await self._cards.send(content, user_id=target.id, idempotency_key=idempotency_key)
            else:
                message_id, chat = await self._cards.send(content, chat_id=target.id, idempotency_key=idempotency_key)
        except LarkCliError as exc:
            logger.warning("%s: a card post to %s failed: %s%s", self.channel_id, target.id, type(exc).__name__,
                           f" (code {exc.code})" if exc.code is not None else "")
            return PostReceipt(False, error=str(exc), parent_gone=bool(reply_to) and exc.code in MESSAGE_GONE_CODES,
                               outcome=PostOutcome.REJECTED if exc.refused else PostOutcome.UNKNOWN)
        await card_actions.bind(card, message_id, chat)
        if target.kind is TargetKind.USER and chat:
            self._remember_user_chat(target.id, chat)
        resolved_chat = chat or (target.id if target.kind is TargetKind.CHAT else self._resolve_user_chat(target.id))
        self._note_chat_activity(resolved_chat)
        return PostReceipt(True, external_ids=(message_id,) if message_id else ())

    async def _send_target(self, target: NotifyTarget, text: str, *,
                           idempotency_key: str | None = None, return_id: bool = False) -> str | None:
        """Send Markdown to a user or to a group mentioning the requester."""
        text = files.redact(text, self._runtime_root)
        if target.kind is TargetKind.USER:
            return await self._transport.send(user_id=target.id, markdown=text, idempotency_key=idempotency_key,
                                              return_id=return_id)
        body = f"{mention(target.mention)} {text}" if target.mention else text
        return await self._transport.send(chat_id=target.id, markdown=body, idempotency_key=idempotency_key,
                                          return_id=return_id)

    async def _send_notice(self, target: NotifyTarget, text: str, *, return_id: bool = False) -> DeliveryReceipt:
        """Send a task's end notice as Markdown, like an answer: to a user in a direct message, or to a group chat
        @-mentioning the requester."""
        tracked = current_direct_reply()
        progress = tracked[0] if tracked is not None else None
        try:
            # Rich-text posts render Markdown; keep the durable notice unchanged.
            rendered = re.sub(
                r'(^## Process record\n\n)((?:- (?:Roles|Reviews|Verification|Escalations): .*\n?)+)',
                lambda block: block[1] + re.sub(r'([\\`*_~\[\]<>])', r'\\\1', block[2]),
                text, flags=re.MULTILINE)
            # A group notice carries the whole summary: several messages in order, the first @-mentioning the
            # requester. A part that fails ends the notice; the parts before it are not sent again.
            parts = split_message(rendered) if target.group else [rendered]
            message_id = None
            for number, part in enumerate(parts):
                key = f"notice:{number}"
                if progress is not None and progress.resumed(key):
                    self._transport.skip_message_part()
                    continue
                send = self._send_target(target if number == 0 else replace(target, mention=None), part,
                                         **({"return_id": True} if return_id else {}))
                message_id = None
                with self._accept_reply_part(progress, key, final=number == len(parts) - 1) if progress else nullcontext():
                    message_id = await self._metrics_id(send) if return_id else await send
                if progress is not None:
                    progress.sent(key)
        except LarkCliError as exc:
            logger.warning("%s: a task's end notice to %s failed%s: %s", self.channel_id, target.id,
                           f" at part {number + 1} of {len(parts)}" if len(parts) > 1 else "", exc)
            return DeliveryReceipt(channel=self.channel_type, success=False, error=str(exc),
                                   outcome=(PostOutcome.REJECTED if exc.refused
                                            else PostOutcome.UNKNOWN))
        resolved_chat = target.id if target.kind is TargetKind.CHAT else self._resolve_user_chat(target.id)
        self._note_chat_activity(resolved_chat)
        return DeliveryReceipt(channel=self.channel_type, success=True, external_id=message_id)

    async def _send_target_file(
        self,
        target: NotifyTarget,
        file_key: str,
        *,
        idempotency_key: str | None = None,
        return_id: bool = True,
    ) -> str | None:
        """Send an uploaded file strictly as the bot to a Lark user or group chat."""
        if target.kind is TargetKind.USER:
            return await self._transport.send_file(
                file_key, user_id=target.id, idempotency_key=idempotency_key, return_id=return_id
            )
        return await self._transport.send_file(
            file_key, chat_id=target.id, idempotency_key=idempotency_key, return_id=return_id
        )

    async def send_file(
        self,
        target: NotifyTarget,
        file_path: Path,
        *,
        filename: str,
        caption: str | None = None,
        idempotency_key: str | None = None,
    ) -> FileDeliveryResult:
        """Upload and send a file strictly as the bot (never ``send_as_user``)."""
        now_iso = datetime.now(timezone.utc).isoformat()
        byte_size = await file_size_bytes(file_path)
        file_key: str | None = None
        try:
            file_key = await self._transport.upload_file(file_path, filename=filename)
            external_id = await self._send_target_file(
                target, file_key, idempotency_key=idempotency_key, return_id=True
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status, error_code = classify_lark_file_error(exc)
            return FileDeliveryResult(
                status=status,
                filename=filename,
                byte_size=byte_size,
                channel_id=self.channel_id,
                file_key=file_key,
                error_code=error_code,
                error=redact(str(exc)),
                operator_note=degradation_note(status, filename=filename, channel=self.channel_type),
                dedupe_key=idempotency_key or "",
                recorded_at=now_iso,
            )
        resolved_chat = target.id if target.kind is TargetKind.CHAT else self._resolve_user_chat(target.id)
        self._note_chat_activity(resolved_chat)
        return FileDeliveryResult(
            status=FileDeliveryStatus.SENT,
            filename=filename,
            byte_size=byte_size,
            channel_id=self.channel_id,
            external_id=external_id,
            file_key=file_key,
            dedupe_key=idempotency_key or "",
            recorded_at=now_iso,
        )

    async def _deliver_notice_with_file(
        self,
        envelope: MessageEnvelope,
        notice: Notice,
        progress: ReplyProgress,
        *,
        receipt_kwargs: dict[str, Any],
    ) -> DeliveryReceipt:
        spec = notice.result_file
        assert spec is not None
        plan = await prepare_result_file(
            spec,
            channel_id=self.channel_id,
            chat_id=notice.target.id,
            channel_type=self.channel_type,
            resumed=progress.resumed("result_file"),
        )
        inline_base = concise_notice_text(notice.text)
        inline_text = for_group(inline_base) if notice.target.group else inline_base

        async def send_inline(body: str) -> DeliveryReceipt:
            await store_envelope_body(self.channel_id, envelope, body)
            with direct_reply(progress):
                return await self._send_notice(notice.target, body, **receipt_kwargs)

        if plan.already_handled:
            return await send_inline(inline_text)

        if plan.pre_result is not None:
            await record_file_delivery_safe(spec, plan.pre_result)
            body = append_note(inline_text, plan.pre_result.operator_note)
            if notice.target.group:
                body = for_group(body)
            receipt = await send_inline(body)
            if receipt.success and not receipt.pending:
                progress.sent("result_file")
            return receipt

        assert plan.content is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        byte_size = len(plan.content.encode("utf-8"))
        file_key: str | None = None
        upload_failure: FileDeliveryResult | None = None
        with temp_result_file(plan.content, spec.filename) as tmp_path:
            try:
                file_key = await self._transport.upload_file(tmp_path, filename=spec.filename)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                status, error_code = classify_lark_file_error(exc)
                upload_failure = FileDeliveryResult(
                    status=status,
                    filename=spec.filename,
                    byte_size=byte_size,
                    channel_id=self.channel_id,
                    error_code=error_code,
                    error=redact(str(exc)),
                    operator_note=degradation_note(status, filename=spec.filename, channel=self.channel_type),
                    sha256=spec.sha256,
                    dedupe_key=plan.dedupe_key,
                    recorded_at=now_iso,
                )

        if upload_failure is not None:
            # Degrade gracefully: append operator-actionable note directly to the inline summary.
            await record_file_delivery_safe(spec, upload_failure)
            body = append_note(inline_text, upload_failure.operator_note)
            if notice.target.group:
                body = for_group(body)
            receipt = await send_inline(body)
            if receipt.success and not receipt.pending:
                progress.sent("result_file")
            return receipt

        assert file_key is not None
        receipt = await send_inline(inline_text)
        if not receipt.success or receipt.pending:
            return receipt

        try:
            file_msg_id = await self._send_target_file(
                notice.target, file_key, idempotency_key=plan.dedupe_key, return_id=True
            )
            file_result = FileDeliveryResult(
                status=FileDeliveryStatus.SENT,
                filename=spec.filename,
                byte_size=byte_size,
                channel_id=self.channel_id,
                external_id=file_msg_id,
                file_key=file_key,
                sha256=spec.sha256,
                dedupe_key=plan.dedupe_key,
                recorded_at=now_iso,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status, error_code = classify_lark_file_error(exc)
            file_result = FileDeliveryResult(
                status=status,
                filename=spec.filename,
                byte_size=byte_size,
                channel_id=self.channel_id,
                file_key=file_key,
                error_code=error_code,
                error=redact(str(exc)),
                operator_note=degradation_note(status, filename=spec.filename, channel=self.channel_type),
                sha256=spec.sha256,
                dedupe_key=plan.dedupe_key,
                recorded_at=now_iso,
            )

        await record_file_delivery_safe(spec, file_result)
        if file_result.status is FileDeliveryStatus.SENT:
            resolved_chat = notice.target.id if notice.target.kind is TargetKind.CHAT else self._resolve_user_chat(notice.target.id)
            self._note_chat_activity(resolved_chat)
        elif file_result.operator_note:
            note_body = for_group(file_result.operator_note) if notice.target.group else file_result.operator_note
            try:
                await self._send_target(replace(notice.target, mention=None), note_body)
            except Exception:
                logger.warning("%s: failed to send result file degradation note to %s", self.channel_id, notice.target.id, exc_info=True)
        progress.sent("result_file")
        return receipt

    async def _turned_off(self, chat_id: str, group_message: str | None, *, manager_id: str,
                          explicit: bool = False, stop: bool = False) -> bool:
        """Whether this bot's Manager is turned off; then the sender is told so (under their message in a group)
        and the message goes nowhere."""
        if manager_id == "manager" and not explicit:
            return False
        try:
            running = self._manager_running(manager_id) if self._manager_running is not None else not explicit
        except Exception:
            logger.warning("%s: cannot tell whether %s is running", self.channel_id, manager_id, exc_info=True)
            if not explicit:
                return False
            running = False
        if running:
            return False
        from ..tiers.manager import TURNED_OFF_REPLY

        text = TURNED_OFF_REPLY
        if stop and self._stop_chat is not None:
            from ..managers import chat_stop_reply

            text = chat_stop_reply(await self._stop_chat(self.channel_id, chat_id, via=self.channel_type))
        outcome = "answered"
        try:
            if group_message:
                await self._reply(group_message, chat_id=chat_id, text=text)
            else:
                await self._transport.send(chat_id=chat_id, text=text)
            self._note_chat_activity(chat_id)
        except Exception as exc:
            outcome = "answer_failed"
            logger.warning("%s: could not tell chat %s that %s is turned off: %s", self.channel_id, chat_id,
                           manager_id, exc)
        log_route(logger, self.channel_id, chat_id, RouteDecision(RouteAction.ADMIT, manager_id, explicit),
                  reason="disabled_target", outcome=outcome)
        return True

    async def _send_message(self, chat_id: str, text: str, *, return_id: bool = False) -> DeliveryReceipt:
        try:
            message_id = None
            if return_id:
                message_id = await self._metrics_id(self._transport.send(chat_id=chat_id, markdown=text, return_id=True))
            else:
                await self._send_lark_message(chat_id, text)
            self._note_chat_activity(chat_id)
            return DeliveryReceipt(channel=self.channel_type, success=True, external_id=message_id)
        except Exception as exc:
            logger.warning("%s delivery failed: %s", self.channel_id, exc)
            return DeliveryReceipt(channel=self.channel_type, success=False, error=str(exc),
                                   outcome=(PostOutcome.REJECTED if isinstance(exc, LarkCliError) and exc.refused
                                            else PostOutcome.UNKNOWN),
                                   pending=isinstance(exc, OutboundDeliveryError) and exc.receipt.pending)

    async def _send_status(self, correlation_id: str, text: str) -> str | None:
        route = _ACTIVE_STATUS_ROUTE.get()
        with self._transport.message_scope(correlation_id, durable=False):
            if route is not None:
                if route.reply_to is not None:
                    return await self._reply(route.reply_to, chat_id=route.chat_id, text=text, return_id=True,
                                             reply_in_thread=self._reply_in_thread(route))
                return await self._transport.send(chat_id=route.chat_id, text=text, return_id=True)
            return await self._answer(correlation_id, text=text, return_id=True)

    async def _edit_status(self, chat_id: str, message_id: str, text: str) -> None:
        await self._transport.edit(message_id, text=text)

    async def _react(self, chat_id: str, message_id: str) -> None:
        await self._transport.react(message_id)

    def _outbound_on(self) -> bool:
        enabled = getattr(self._transport, "_enabled", None)
        return bool(enabled and enabled())

    async def notify(self, chat: str, text: str, *, idempotency_key: str | None = None) -> DeliveryReceipt:
        with self._transport.message_scope(idempotency_key or str(_uuid.uuid4()), source="notify", chat=chat):
            return await self._notify(chat, text, idempotency_key=idempotency_key)

    async def _notify(self, chat: str, text: str, *, idempotency_key: str | None = None) -> DeliveryReceipt:
        """Send ``text`` as the bot to a Lark user (open_id) or native chat (chat_id).

        Oversized messages are always split via ``split_message``. A caller that supplies ``idempotency_key``
        keeps it for every try: with the outbound gateway off, a single chunk uses that key and a split message
        uses one derived key per chunk, so lark-cli receives ``--idempotency-key``; with the gateway on, the
        key stays in the message scope and the gateway derives its own per chunk.
        """
        from .outbound import derived_key

        text = files.redact(text, self._runtime_root)
        try:
            # Lark prefixes chat IDs with oc_ and user open IDs with ou_.
            if chat.startswith("oc_"):
                destination = {"chat_id": chat}
            elif chat.startswith("ou_"):
                destination = {"user_id": chat}
            else:
                raise LarkCliError("notification target must be a Lark chat ID (oc_) or user open ID (ou_)")
            parts = split_message(text)
            gated = self._outbound_on()
            message_id = None
            for number, part in enumerate(parts):
                extra: dict[str, Any] = {}
                if idempotency_key and not gated:
                    extra["idempotency_key"] = (idempotency_key if len(parts) == 1
                                                else derived_key(self._channel_id, idempotency_key, number))
                if chat_settings.metrics_enabled():
                    extra["return_id"] = True
                send = self._transport.send(**destination, text=part, **extra)
                message_id = await self._metrics_id(send) if chat_settings.metrics_enabled() else await send
        except LarkCliError as exc:
            logger.warning("%s notification to %s failed: %s", self.channel_id, chat, exc)
            return DeliveryReceipt(channel=self.channel_type, success=False, error=str(exc),
                                   outcome=(PostOutcome.REJECTED if exc.refused
                                            else PostOutcome.UNKNOWN))
        resolved_chat = chat if chat.startswith("oc_") else self._resolve_user_chat(chat)
        self._note_chat_activity(resolved_chat)
        return DeliveryReceipt(channel=self.channel_type, success=True, external_id=message_id)

    async def post(self, target: NotifyTarget, text: str, *, reply_to: str | None = None,
                   idempotency_key: str | None = None) -> PostReceipt:
        with self._transport.message_scope(str(_uuid.uuid4()), source="post", chat=target.id):
            return await self._post(target, text, reply_to=reply_to, idempotency_key=idempotency_key)

    async def _post(self, target: NotifyTarget, text: str, *, reply_to: str | None = None,
                    idempotency_key: str | None = None) -> PostReceipt:
        """Send ``text`` as Markdown: a reply to the message ``reply_to`` (``om_...``) when given, which @-mentions
        nobody; else to ``target`` like an end notice (a user, or a group @-mentioning the requester). Lark sends one
        message per ``idempotency_key`` within an hour, so a post retried after a lost answer is not sent twice."""
        from .outbound import SupersededDelivery, superseded_receipt

        text = files.redact(text, self._runtime_root)
        try:
            if reply_to:
                message_id = await self._reply(reply_to, chat_id=target.id if target.kind is TargetKind.CHAT else None,
                                               markdown=text, idempotency_key=idempotency_key, return_id=True)
            else:
                message_id = await self._send_target(target, text, idempotency_key=idempotency_key, return_id=True)
        except SupersededDelivery:
            return superseded_receipt()
        except LarkCliError as exc:
            if isinstance(exc, OutboundDeliveryError) and exc.receipt.result is PostOutcome.SUPERSEDED:
                return exc.receipt
            # The error's text (lark-cli's own words, and whatever it printed) is in the receipt, not in the log.
            # Receipt parsing has a distinct type for metrics; keep the existing failed-post log classification.
            error_type = LarkCliError.__name__ if isinstance(exc, LarkCliOutputError) else type(exc).__name__
            logger.warning("%s: a post to %s failed: %s%s", self.channel_id, target.id, error_type,
                           f" (code {exc.code})" if exc.code is not None else "")
            return PostReceipt(False, error=str(exc), parent_gone=bool(reply_to) and exc.code in MESSAGE_GONE_CODES,
                               outcome=PostOutcome.REJECTED if exc.refused else PostOutcome.UNKNOWN)
        # Only a successful answer (lark-cli ``ok: true``, the Bot API's HTTP 200 with ``code`` 0) gets here: the message
        # was sent, and replies to it just cannot be routed when its id was not given.
        resolved_chat = target.id if target.kind is TargetKind.CHAT else self._resolve_user_chat(target.id)
        self._note_chat_activity(resolved_chat)
        return PostReceipt(True, external_ids=(message_id,) if message_id else ())

    async def edit_card(self, target: NotifyTarget, external_id: str, card: Any) -> PostReceipt:
        """Update an interactive card through the same guarded writer as a callback's update."""
        if self._cards is None:
            return await self.edit(target, external_id, card.text)
        content = card_actions.lark_card(replace(card, text=files.redact(card.text, self._runtime_root)))
        try:
            await self._cards.update(external_id, content)
        except LarkCliError as exc:
            return PostReceipt(False, error=str(exc),
                               outcome=PostOutcome.REJECTED if exc.refused else PostOutcome.UNKNOWN)
        return PostReceipt(True, external_ids=(external_id,))

    async def edit(self, target: NotifyTarget, external_id: str, text: str) -> PostReceipt:
        getattr(self, "_quote_deliveries", {}).pop(external_id, None)  # even an uncertain edit invalidates the stored copy
        text = files.redact(text, self._runtime_root)
        try:
            await self._transport.edit(external_id, markdown=text)
        except LarkCliError as exc:
            return PostReceipt(False, error=str(exc),
                               outcome=PostOutcome.REJECTED if exc.refused else PostOutcome.UNKNOWN)
        return PostReceipt(True, external_ids=(external_id,))

    def healthcheck(self) -> dict[str, Any]:
        info = {
            "channel": self.channel_type,
            "healthy": self._running,
            "active_conversations": len(self._correlation_chat),
        }

        if self.channel_type in ("lark", "lark_bot"):
            from ..attention import DELIVERY_WINDOW

            windows = [window for window in self._catchup_status["windows"]
                       if window["state"] != "dropped"
                       or window["recorded_at"] >= time() - DELIVERY_WINDOW.total_seconds()]
            unhandled = [record for record in self._catchup_status.get("unhandled", [])
                         if record["recorded_at"] >= time() - DELIVERY_WINDOW.total_seconds()]
            info["catchup"] = {"pending": self._catchup_status["pending"],
                               "dropped": sum(w["state"] == "dropped" for w in windows)
                                          + sum(not record["window_keys"] for record in unhandled),
                               "windows": windows, **({"unhandled": unhandled} if unhandled else {})}
            info["pending_sent_threads"] = self._inbox.pending_sent_threads if self._inbox is not None else 0
        if self._transport.kind is LarkTransportKind.CLI:
            info["lark_cli_available"] = self._transport.available()
        else:
            info["transport"] = type(self._transport.inner).__name__
        return info

    # --- Inbound: transport events → Bus ---

    async def _catchup_chats(self) -> list[str]:
        from ...db.chat_bindings import catchup_chats

        return await catchup_chats(self.channel_id, _CATCHUP_MAX_CHATS)

    async def _history_pages(self, fetch: Callable[..., Awaitable[dict[str, Any]]],
                             container_id: str, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        token = ""
        for _ in range(_CATCHUP_MAX_PAGES):
            page = await fetch(container_id, page_token=token, **kwargs)
            yield page
            if not page.get("has_more"):
                return
            next_token = page.get("page_token")
            if not next_token or next_token == token:
                raise _HistoryFailure(CatchupDropReason.PAGINATION)
            token = next_token
        raise _HistoryFailure(CatchupDropReason.PAGE_CAP)

    async def _catchup_messages(self, page: dict[str, Any], chat_id: str, *, start: float, end: float,
                                stats: dict[str, int], bots_only: bool = False,
                                unhandled: dict[str, dict[str, float]] | None = None) -> None:
        for message in _history_messages(page["messages"][:50]):
            stats["messages_found"] += 1
            try:
                created = _history_created(message)
                # Observe all app senders, even old, unmentioned or unlisted messages.
                sender = message.get("sender") or {}
                if (self._inbox is not None and (sender.get("sender_type") or sender.get("type")) in {"app", "bot"}
                        and not message.get("deleted") and created.at <= end):
                    await self._inbox.remember_bot(chat_id, created.at)
                if created.before(start) or (bots_only and created.before(time() - _CATCHUP_MAX_AGE)):
                    await self._note_unhandled(unhandled, message, chat_id, page["chat_type"], created.at)
                    stats["too_old"] += 1
                    continue
                if message.get("deleted"):
                    _record_ignored(stats, CatchupIgnoreReason.DELETED)
                    continue
                if created.at > end:
                    _record_ignored(stats, CatchupIgnoreReason.AFTER_WINDOW)
                    continue
                event = history_event(message, chat_id, page["chat_type"])
                if bots_only:
                    if self._own_message(event):
                        _record_ignored(stats, CatchupIgnoreReason.OWN_MESSAGE)
                        continue
                    if event.get("sender_type") not in {"app", "bot"}:
                        _record_ignored(stats, CatchupIgnoreReason.NOT_ADMITTED)
                        continue
                    if page["chat_type"] != "group" or not self._bot_mentions(event):
                        _record_ignored(stats, CatchupIgnoreReason.NOT_MENTIONED)
                        continue
                event["_catchup_created_at"] = created
                outcome = await self._handle_lark_event(event)
                if outcome == "duplicate":
                    stats["duplicates"] += 1
                elif outcome == "handled":
                    stats["handled"] += 1
                elif outcome == "too_old":
                    stats["too_old"] += 1
                    if unhandled is not None and event.get("message_id"):
                        unhandled.setdefault(chat_id, {})[event["message_id"]] = created.at
                elif outcome == "ignored":
                    reason = event.get("_ignore_reason")
                    if isinstance(reason, CatchupIgnoreReason):
                        _record_ignored(stats, reason)
            except asyncio.CancelledError:
                stats["interrupted"] += 1
                raise
            except Exception:
                stats["failures"] += 1
                logger.warning("%s: catch-up message failed", self.channel_id, exc_info=True)

    async def _note_unhandled(self, unhandled: dict[str, dict[str, float]] | None, message: dict[str, Any],
                              chat_id: str, chat_type: str, at: float) -> None:
        """Count a message the pass skipped as too old, if it was meant for the bot and nothing handled it before."""
        if unhandled is None or self._inbox is None or message.get("deleted") or not message.get("message_id"):
            return
        event = history_event(message, chat_id, chat_type)
        if (event["sender_type"] in {"app", "bot"} or self._own_message(event)
                or (chat_type == "group" and not self._bot_mentions(event))
                or await self._inbox.processed(message["message_id"])):
            return
        unhandled.setdefault(chat_id, {})[message["message_id"]] = at

    async def _catchup_threads(self, chat_id: str, *, start: float, end: float, stats: dict[str, int],
                               seen: set[str] | None = None, bots_only: bool = False,
                               unhandled: dict[str, dict[str, float]] | None = None) -> None:
        if not hasattr(self._transport, "list_thread_messages"):
            return
        assert self._inbox is not None
        # Our recent activity takes precedence over new roots when the listing budget fills.
        candidates = dict.fromkeys(await self._inbox.recent_threads(chat_id, end))
        if hasattr(self._transport, "list_threads"):
            token, roots_scanned = "", 0
            try:
                for page_index in range(_CATCHUP_MAX_PAGES):
                    page = await self._transport.list_threads(chat_id, page_token=token)  # type: ignore[attr-defined]
                    old = False
                    for root in page["roots"][:50]:
                        roots_scanned += 1
                        if _history_created(root).before(end - _CATCHUP_ROOT_MAX_AGE):
                            old = True
                            break
                        if thread_id := root.get("thread_id"):
                            candidates.setdefault(thread_id, None)
                    if old or not page.get("has_more"):
                        break
                    if page_index + 1 == _CATCHUP_MAX_PAGES:
                        stats["thread_roots_capped"] += 1
                        logger.info("%s: catch-up roots capped chat=%s roots_scanned=%s "
                                    "unscanned_root_pages_at_least=1", self.channel_id, chat_id, roots_scanned)
                        await self._inbox.drop_window(chat_id, start, end, CatchupDropReason.PAGE_CAP)
                        break
                    next_token = page.get("page_token")
                    if not next_token or next_token == token:
                        raise _HistoryFailure(CatchupDropReason.PAGINATION)
                    token = next_token
            except Exception as exc:
                terminal = _terminal_history_failure(exc)
                if terminal is not None:
                    await self._inbox.drop_window(chat_id, start, end, terminal)
                else:
                    stats["chat_failures"] = stats.get("chat_failures", 0) + 1
                logger.warning("%s: catch-up thread discovery failed chat=%s", self.channel_id, chat_id, exc_info=True)
        skipped = len(candidates) - _CATCHUP_MAX_THREADS
        if skipped > 0:
            logger.info("%s: catch-up thread budget chat=%s threads_skipped=%s", self.channel_id, chat_id, skipped)
        slots = asyncio.Semaphore(_CATCHUP_THREAD_CONCURRENCY)

        async def scan(thread_id: str) -> None:
            async with slots:
                await self._catchup_thread(thread_id, chat_id, start=start, end=end, stats=stats,
                                           seen=seen, bots_only=bots_only, unhandled=unhandled)

        # TaskGroup joins cancelled listings before the inbox/transport can close.
        async with asyncio.TaskGroup() as group:
            for thread_id in list(candidates)[:_CATCHUP_MAX_THREADS]:
                group.create_task(scan(thread_id))

    async def _catchup_thread(self, thread_id: str, chat_id: str, *, start: float, end: float,
                              stats: dict[str, int], seen: set[str] | None = None,
                              bots_only: bool = False,
                              unhandled: dict[str, dict[str, float]] | None = None) -> None:
        if not hasattr(self._transport, "list_thread_messages") or (seen is not None and thread_id in seen):
            return
        if seen is not None:
            seen.add(thread_id)
        stats["threads_scanned"] += 1
        pages = []
        assert self._inbox is not None
        if not bots_only:
            await self._inbox.defer_thread(thread_id, chat_id, start, end)
        failure = None
        try:
            async for page in self._history_pages(
                self._transport.list_thread_messages, thread_id,  # type: ignore[attr-defined]
            ):
                pages.append({**page, "messages": page["messages"][:50]})
                for index, message in enumerate(pages[-1]["messages"]):
                    if _history_created(message).before(start):
                        pages[-1]["messages"] = pages[-1]["messages"][:index + 1]
                        break
                else:
                    continue
                break
        except Exception as exc:
            failure = exc
            stats["thread_failures"] += 1
            logger.warning("%s: catch-up thread failed chat=%s thread=%s", self.channel_id, chat_id,
                           thread_id, exc_info=True)
        # Admit already-read pages even when a later page fails, oldest first within the thread.
        for page in reversed(pages):
            await self._catchup_messages(
                {**page, "messages": [{**message, "thread_id": thread_id}
                                      for message in reversed(page["messages"])]}, chat_id,
                start=start, end=end, stats=stats, bots_only=bots_only, unhandled=unhandled)

        if not bots_only:
            await self._inbox.settle_thread(thread_id, _CATCHUP_MAX_ATTEMPTS,
                                             _terminal_history_failure(failure) if failure else None,
                                             failed=failure is not None)

    async def _startup_catchup(self, boundary: float | None) -> None:
        await self._catch_up(boundary)
        if self._running and self._catchup_status["pending"]:
            if self._catchup_retry_task is None or self._catchup_retry_task.done():
                self._catchup_retry_task = asyncio.create_task(self._retry_catchup())

    async def _run_catchup(self, boundary: float | None) -> None:
        next_boundary: float | None = boundary
        while self._running and self._inbox is not None:
            try:
                await self._startup_catchup(next_boundary)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("%s: catch-up pass failed", self.channel_id)
            if not self._running or self._inbox is None or self._catchup_pending_boundary is None:
                return
            next_boundary = self._catchup_pending_boundary
            self._catchup_pending_boundary = None

    def _schedule_reconnect_catchup(self, boundary: float) -> None:
        if self._inbox is None or not self._running:
            return
        if self._catchup_task is not None and not self._catchup_task.done():
            # Coalesce overlapping reconnect triggers into at most one follow-up pass, keeping the earliest boundary.
            if self._catchup_pending_boundary is None or boundary < self._catchup_pending_boundary:
                self._catchup_pending_boundary = boundary
            return
        if self._catchup_pending_boundary is not None:
            boundary = min(boundary, self._catchup_pending_boundary)
            self._catchup_pending_boundary = None
        self._catchup_task = asyncio.create_task(self._run_catchup(boundary))

    async def _replay_pending_events(self) -> None:
        if self._inbox is None or not self._running:
            return
        for event in await self._inbox.pending_events():
            if not self._running:
                break
            try:
                await self._handle_lark_event(event)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("%s: pending inbox replay failed", self.channel_id, exc_info=True)

    async def _retry_catchup(self) -> None:
        retry = 0
        while self._running and self._catchup_status["pending"]:
            delay = _CATCHUP_RETRY_DELAYS[min(retry, len(_CATCHUP_RETRY_DELAYS) - 1)]
            await self._catchup_retry_wait(delay)
            if not self._running:
                return
            # No new discovery or live window: only the durable work still owed.
            await self._catch_up(None)
            retry += 1

    async def _catch_up(self, boundary: float | None) -> None:
        stats = _new_catchup_stats(include_chats=True)
        pass_started = await self._inbox.begin_pass() if self._inbox is not None else time()
        expired = boundary is not None and time() - boundary > _CATCHUP_MAX_AGE
        unhandled: dict[str, dict[str, float]] = {}
        discovering = False
        waiting_for_consumer = False
        try:
            assert self._inbox is not None
            await self._replay_pending_events()
            if boundary is not None:
                await self._inbox.defer_discovery(boundary - _CATCHUP_OVERLAP, time())
            await self._inbox.clamp_catchup(time() - _CATCHUP_MAX_AGE,
                CatchupDropReason.BOUNDARY_EXPIRED if expired else CatchupDropReason.STALE)
            debts = await self._inbox.debts()
            discovery = await self._inbox.discovery()
            live_start = None
            live_end = time()
            if discovery is not None:
                live_start = discovery[0]
                live_end = max(live_end, discovery[1]) if boundary is not None else discovery[1]
            thread_debts = await self._inbox.thread_debts()
            if (live_start is None and not debts and not thread_debts) or not hasattr(self._transport, "list_messages"):
                return
            discovering = live_start is not None
            chats = await self._catchup_chats() if discovering else []
            # Persist all planned work before awaiting history: live checkpoints can
            # advance independently, even if startup is cancelled halfway through.
            windows = dict(debts)
            if live_start is not None:
                for chat_id in dict.fromkeys([*debts, *chats]):
                    owed = debts.get(chat_id)
                    windows[chat_id] = (min(live_start, owed[0]) if owed else live_start,
                                        max(live_end, owed[1]) if owed else live_end)
            for chat_id, (start, end) in windows.items():
                await self._inbox.defer(chat_id, start, end)
            if ready := getattr(self._transport, "consumer_started", None):
                waiting_for_consumer = True
                await asyncio.wait_for(ready.wait(), timeout=60)
                waiting_for_consumer = False
            if discovering:
                # Include messages arriving while the live consumer was becoming ready.
                end = time()
                for chat_id, (start, previous_end) in windows.items():
                    windows[chat_id] = (start, max(end, previous_end))
                    await self._inbox.defer(chat_id, *windows[chat_id])
                await self._inbox.complete_discovery()
            discovering = False
            seen_threads: set[str] = set()
            for chat_id, (start, end) in list(windows.items())[:_CATCHUP_MAX_CHATS]:
                stats["chats_scanned"] += 1
                failures = stats["failures"] + stats["chat_failures"]
                terminal = None
                last_created_at: float | None = None
                try:
                    async for page in self._history_pages(
                        self._transport.list_messages, chat_id, start=start, end=end,  # type: ignore[attr-defined]
                    ):
                        for message in _history_messages(page["messages"][:50]):
                            try:
                                created_at = _history_created(message).at
                            except Exception:
                                continue
                            if created_at <= end and (last_created_at is None or created_at > last_created_at):
                                last_created_at = created_at
                        await self._catchup_messages(page, chat_id, start=start, end=end, stats=stats,
                                                     unhandled=unhandled)
                    await self._catchup_threads(chat_id, start=start, end=end, stats=stats, seen=seen_threads,
                                                unhandled=unhandled)
                    if failures == stats["failures"] + stats["chat_failures"]:
                        await self._inbox.complete(chat_id)
                        continue
                except Exception as exc:
                    terminal = _terminal_history_failure(exc)
                    if terminal is CatchupDropReason.PAGE_CAP and last_created_at is not None:
                        next_start = float(int(last_created_at))
                        if int(next_start) > int(start) and next_start < end:
                            if failures == stats["failures"] + stats["chat_failures"]:
                                try:
                                    await self._catchup_threads(chat_id, start=start, end=next_start, stats=stats,
                                                                seen=seen_threads, unhandled=unhandled)
                                except Exception:
                                    stats["chat_failures"] += 1
                                    logger.warning("%s: catch-up threads failed after page cap chat=%s",
                                                   self.channel_id, chat_id, exc_info=True)
                            await self._inbox.advance_debt(chat_id, next_start, end)
                            logger.info("%s: catch-up page cap progressed chat=%s next_start=%s end=%s",
                                        self.channel_id, chat_id, next_start, end)
                            continue
                    stats["chat_failures"] += 1
                    logger.warning("%s: catch-up chat failed chat=%s", self.channel_id, chat_id, exc_info=True)
                await self._inbox.fail_catchup(chat_id, _CATCHUP_MAX_ATTEMPTS, terminal)
            for thread_id, chat_id, start, end in thread_debts:
                await self._catchup_thread(thread_id, chat_id, start=start, end=end, stats=stats, seen=seen_threads,
                                           unhandled=unhandled)
        except Exception as exc:
            stats["chat_failures"] += 1
            logger.warning("%s: catch-up discovery failed", self.channel_id, exc_info=True)
            if self._inbox is not None:
                if discovering:
                    await self._inbox.fail_catchup(None, _CATCHUP_MAX_ATTEMPTS, _terminal_history_failure(exc))
                if waiting_for_consumer:
                    for chat_id in await self._inbox.debts():
                        await self._inbox.fail_catchup(chat_id, _CATCHUP_MAX_ATTEMPTS)
        finally:
            _check_catchup_accounting(stats, channel_id=self.channel_id)
            self._last_catchup_stats = dict(stats)
            if self._inbox is not None:
                await self._report_unhandled(pass_started, unhandled, expired)
                self._catchup_status = await self._inbox.catchup_status()
            logger.info("lark_catchup channel=%s boundary=%s boundary_expired=%s %s pending=%s dropped=%s",
                        self.channel_id, boundary, expired, " ".join(f"{key}={value}" for key, value in stats.items()),
                        self._catchup_status["pending"], self._catchup_status["dropped"])

    async def _report_unhandled(self, pass_started: float, unhandled: dict[str, dict[str, float]],
                                expired: bool) -> None:
        """Record what this pass did not handle and tell the operator once; never raises into the pass."""
        assert self._inbox is not None
        try:
            from ...db.chat_bindings import chat_names

            names: dict[str, str] = {}
            try:
                names = await chat_names(self.channel_id, list(unhandled) + [
                    window["chat_id"] for window in (await self._inbox.catchup_status())["windows"]
                    if window["state"] == "dropped" and window["chat_id"]])
            except Exception:
                logger.warning("%s: could not read chat names for the catch-up record", self.channel_id, exc_info=True)
            await self._inbox.record_unhandled(_uuid.uuid4().hex[:12], pass_started, unhandled, names, expired=expired)
            await self._notify_unhandled()
        except Exception:
            logger.warning("%s: could not record or report unhandled catch-up messages", self.channel_id,
                           exc_info=True)

    async def _notify_unhandled(self) -> None:
        """One direct message to the operator for the records no notice covers; never to a chat."""
        from ..operator_identity import operator_sender_id

        assert self._inbox is not None
        if not await self._inbox.has_unnoticed():
            return  # Nothing to tell: a pass with no loss must not wait on the database for the operator id.
        async with asyncio.timeout(_UNHANDLED_NOTICE_SECONDS):
            operator = await operator_sender_id(self.channel_id)
        if not operator or not operator.startswith("ou_"):
            return  # The records stay on the dashboard; a later pass tells the operator once one is set.
        records = await self._inbox.claim_notice()
        if not records:
            return
        text = unhandled_notice(records)
        try:
            async with asyncio.timeout(20):
                receipt = await self.notify(operator, text)
            if not receipt.success:
                logger.warning("%s: catch-up notice not delivered: %s", self.channel_id, receipt.error)
        except Exception:
            logger.warning("%s: catch-up notice failed", self.channel_id, exc_info=True)

    async def _bound_chats(self) -> list[str]:
        from ...db.chat_bindings import list_bindings

        return [binding["chat_id"] for binding in await list_bindings(self.channel_id)]

    async def _polled_chats(self) -> list[str]:
        """Explicitly bound chats plus non-off admitted chats (so ambient chats are also polled)."""
        from ...db import chat_admissions

        chats = list(await self._bound_chats())
        try:
            async with asyncio.timeout(1.0):
                admissions = await chat_admissions.list_admissions(self.channel_id)
        except Exception:
            admissions = []
        seen = set(chats)
        for item in admissions:
            cid = item.get("chat_id")
            if cid and cid not in seen and item.get("admit_mode") is not AdmitMode.OFF:
                seen.add(cid)
                chats.append(cid)
        return chats

    async def _poll_bot_chats(self, last_poll: dict[str, float]) -> None:
        now = time()
        chats = await self._polled_chats()
        assert self._inbox is not None
        recent_bots = await self._inbox.recent_bot_chats(now)
        fast = recent_bots.intersection(chats)
        ambient_chats: set[str] = set()
        if self._resolve_chat is not None:
            for chat_id in chats:
                route = self._resolve_chat(self.channel_id, chat_id)
                if route.admit_mode is AdmitMode.AMBIENT:
                    ambient_chats.add(chat_id)
                    fast.add(chat_id)
                elif route.explicit and route.sender_policy == SenderPolicy.CHAT:
                    fast.add(chat_id)
        logged_at = monotonic()
        if self._bot_poll_logged_at is None or logged_at - self._bot_poll_logged_at >= _BOT_POLL_LOG_SECONDS:
            logger.info("lark_bot_poll_cadence channel=%s fast=%s slow=%s", self.channel_id,
                        len(fast), len(chats) - len(fast))
            self._bot_poll_logged_at = logged_at
        for removed in last_poll.keys() - set(chats):
            del last_poll[removed]
        for chat_id in chats:
            end = time()
            interval = _BOT_POLL_SECONDS if chat_id in fast else _BOT_SLOW_POLL_SECONDS
            if chat_id in last_poll and end - last_poll[chat_id] < interval:
                continue
            # Save the first boundary before querying so a failed listing keeps its window.
            boundary = last_poll.setdefault(chat_id, now - interval)
            start = max(boundary - _CATCHUP_OVERLAP,
                        end - _CATCHUP_MAX_AGE)
            stats = _new_catchup_stats(include_chats=False)
            bots_only = chat_id not in ambient_chats
            try:
                seen: set[str] = set()
                thread_activity = await self._inbox.has_thread_activity(chat_id, end - _CATCHUP_ROOT_MAX_AGE)
                async for page in self._history_pages(
                    self._transport.list_messages, chat_id, start=start, end=end,  # type: ignore[attr-defined]
                ):
                    await self._catchup_messages(page, chat_id, start=start, end=end, stats=stats, bots_only=bots_only)
                    if page["chat_type"] == "group":
                        for message in _history_messages(page["messages"][:50]):
                            if thread_id := message.get("thread_id"):
                                thread_activity = True
                                await self._catchup_thread(thread_id, chat_id, start=start, end=end,
                                                           stats=stats, seen=seen, bots_only=bots_only)
                if thread_activity:
                    await self._catchup_threads(chat_id, start=start, end=end, stats=stats, seen=seen, bots_only=bots_only)
                if not stats["failures"] and not stats["chat_failures"] and not stats["thread_failures"]:
                    last_poll[chat_id] = end
                else:
                    logger.warning("%s: bot poll failed chat=%s failures=%s chat_failures=%s thread_failures=%s",
                                   self.channel_id, chat_id, stats["failures"], stats["chat_failures"], stats["thread_failures"])
            except Exception:
                logger.warning("%s: bot poll failed chat=%s", self.channel_id, chat_id, exc_info=True)
            finally:
                _check_catchup_accounting(stats, channel_id=self.channel_id)

    async def _bot_poll_loop(self) -> None:
        if not hasattr(self._transport, "list_messages"):
            return
        last_poll: dict[str, float] = {}
        while self._running:
            await asyncio.sleep(_BOT_POLL_SECONDS)
            try:
                await self._poll_bot_chats(last_poll)
            except Exception:
                logger.warning("%s: bot poll discovery failed", self.channel_id, exc_info=True)

    def _own_message(self, event: dict[str, Any]) -> bool:
        identities = {identity for identity in (self._bot_open_id, self._bot_app_id) if identity}
        return any(isinstance(event.get(key), str) and event[key] in identities
                   for key in ("sender_id", "sender_app_id"))

    async def _heartbeat(self) -> None:
        while self._running:
            await asyncio.sleep(_HEARTBEAT_SECONDS)
            ready = getattr(self._transport, "consumer_started", None)
            if (self._inbox is not None
                    and not self._ingress_lock.locked()
                    and self._in_flight_ingress == 0
                    and not self._ingress_tasks
                    and ready is not None and ready.is_set()):
                try:
                    await self._inbox.checkpoint(time())
                except Exception:
                    logger.warning("%s: could not save consumer heartbeat", self.channel_id, exc_info=True)

    async def _event_collector_loop(self) -> None:
        """Restart each ended or broken event stream after a delay."""
        failures = 0
        reconnect_boundary: float | None = None
        while self._running:
            started = monotonic()
            self._stream_yielded = False
            if reconnect_boundary is not None and self._inbox is not None:
                self._schedule_reconnect_catchup(reconnect_boundary)
                reconnect_boundary = None
            try:
                await self._run_event_consumer()
            except asyncio.CancelledError:
                break
            except Exception:
                if self._backoff:
                    logger.exception("%s event collector crashed", self.channel_id)
                else:
                    logger.exception("%s event collector crashed, restarting in %ss", self.channel_id, self._RESTART_SECONDS)
            else:
                if self._running and not self._backoff:
                    logger.warning("%s event consumer stopped; starting it again in %ss", self.channel_id, self._RESTART_SECONDS)
            if self._running and self._inbox is not None and reconnect_boundary is None:
                reconnect_boundary = self._inbox.boundary if self._inbox.boundary is not None else time()
            delay = self._RESTART_SECONDS
            if self._backoff:
                if self._stream_yielded or monotonic() - started >= 6 * self._RESTART_SECONDS:
                    failures = 0
                else:
                    # Five failures reach the 30x cap; keep the exponent bounded after that.
                    failures = min(failures + 1, 5)
                delay *= min(2 ** failures, 30) * _reconnect_jitter(0.5, 1.0)
            if self._running and self._backoff:
                logger.warning("%s event consumer stopped; starting it again in %ss", self.channel_id, delay)
            await asyncio.sleep(delay)

    def _may_have_attachments(self, event: dict[str, Any]) -> bool:
        if event.get("type") != RECEIVE_EVENT:
            return False
        message_type = event.get("message_type")
        content = event.get("content")
        if not isinstance(message_type, str) or not isinstance(content, str):
            return False
        return bool(lark_content.parse(message_type, content, self._bot_mentions(event)).resources)

    def _is_fast_stop_event(self, event: dict[str, Any]) -> bool:
        if event.get("type") != RECEIVE_EVENT:
            return False
        bot_mentions = self._bot_mentions(event)
        if event.get("chat_type") == "group" and not bot_mentions:
            return False
        message_type = event.get("message_type")
        if message_type not in {"text", "post"}:
            return False
        content = event.get("content")
        if not isinstance(content, str):
            return False
        inbound = lark_content.parse(message_type, content, bot_mentions)
        if inbound.resources:
            return False
        from ..tiers.manager import is_stop_command

        return is_stop_command(inbound.text)

    async def _finalize_stopped_event(self, event: dict[str, Any]) -> None:
        """Mark a pre-/stop queued event finished in the inbox without publishing it to the bus."""
        if event.get("type") == RECEIVE_EVENT:
            await self._finalize_ingress(event, handled=False)
            return
        message_id = event.get("message_id")
        if self._inbox is not None and isinstance(message_id, str) and message_id:
            await self._inbox.finish(message_id)

    async def _run_event_consumer(self) -> None:
        """Handle one event stream; a malformed event does not stop its connection."""
        events = self._transport.events()
        download_slots = asyncio.Semaphore(_INGRESS_DOWNLOAD_CONCURRENCY)
        queue_slots = asyncio.Semaphore(_INGRESS_QUEUED_MAX)
        chat_tails: dict[str, asyncio.Task[Any]] = {}
        chat_tasks: dict[str, list[tuple[int, asyncio.Task[Any]]]] = {}
        stopped_tasks: set[asyncio.Task[Any]] = set()
        cancelled = False

        def _is_chat_stopped(chat_key: str, stop_gen: int) -> bool:
            return bool(chat_key) and self._chat_stop_gen.get(chat_key, 0) > stop_gen

        async def _run_queued_event(
            chat_key: str,
            prev: asyncio.Task[Any] | None,
            item: dict[str, Any],
            *,
            oversized: bool,
            has_attachments: bool,
            stop_gen: int,
        ) -> None:
            current = asyncio.current_task()
            try:
                if has_attachments:
                    await self._handle_lark_event(
                        item,
                        prev_task=prev,
                        download_slots=download_slots,
                        stop_gen=stop_gen,
                    )
                    return
                if prev is not None:
                    try:
                        await prev
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                if _is_chat_stopped(chat_key, stop_gen):
                    await self._finalize_stopped_event(item)
                    return
                if oversized:
                    await self._handle_oversized(item, stop_gen=stop_gen)
                else:
                    await self._handle_lark_event(item, stop_gen=stop_gen)
            except asyncio.CancelledError:
                if current is not None and current in stopped_tasks:
                    await self._finalize_stopped_event(item)
                    return
                raise
            except Exception:
                logger.debug("%s: skipping an invalid event", self.channel_id, exc_info=True)

        def _cleanup_queued(done_task: asyncio.Task[Any], key: str) -> None:
            self._ingress_tasks.discard(done_task)
            stopped_tasks.discard(done_task)
            if chat_tails.get(key) is done_task:
                del chat_tails[key]
            entries = chat_tasks.get(key)
            if entries is not None:
                remaining = [(gen, t) for gen, t in entries if t is not done_task]
                if remaining:
                    chat_tasks[key] = remaining
                else:
                    chat_tasks.pop(key, None)
            queue_slots.release()

        try:
            async for event in events:
                self._stream_yielded = True
                if not self._running:
                    break
                try:
                    event["_lark_consumer_received_at"] = monotonic()
                    oversized = event.get("type") == OVERSIZED_EVENT
                    raw_chat = event.get("chat_id")
                    chat_key = raw_chat if isinstance(raw_chat, str) else ""
                    if not oversized and self._is_fast_stop_event(event):
                        gen_before = self._chat_stop_gen.get(chat_key, 0) if chat_key else 0
                        outcome = await self._handle_lark_event(event, bump_stop_gen=True)
                        if outcome == "handled" and chat_key:
                            current_gen = self._chat_stop_gen.get(chat_key, 0)
                            if current_gen > gen_before:
                                for task_gen, pending_task in list(chat_tasks.get(chat_key, ())):
                                    if task_gen < current_gen and not pending_task.done():
                                        stopped_tasks.add(pending_task)
                                        pending_task.cancel()
                                        if chat_tails.get(chat_key) is pending_task:
                                            del chat_tails[chat_key]
                        continue
                    prev = chat_tails.get(chat_key)
                    if prev is not None and prev.done():
                        prev = None
                    has_attachments = not oversized and self._may_have_attachments(event)
                    if has_attachments or prev is not None or (chat_key and chat_key in self._chat_ingress_locks):
                        await queue_slots.acquire()
                        stop_gen = self._chat_stop_gen.get(chat_key, 0) if chat_key else 0
                        try:
                            task = asyncio.create_task(
                                _run_queued_event(
                                    chat_key,
                                    prev,
                                    event,
                                    oversized=oversized,
                                    has_attachments=has_attachments,
                                    stop_gen=stop_gen,
                                )
                            )
                        except BaseException:
                            queue_slots.release()
                            raise
                        chat_tails[chat_key] = task
                        chat_tasks.setdefault(chat_key, []).append((stop_gen, task))
                        self._ingress_tasks.add(task)
                        task.add_done_callback(lambda done_task, key=chat_key: _cleanup_queued(done_task, key))
                    elif oversized:
                        await self._handle_oversized(event)
                    else:
                        await self._handle_lark_event(event)
                except Exception:
                    logger.debug("%s: skipping an invalid event", self.channel_id, exc_info=True)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            try:
                if close := getattr(events, "aclose", None):
                    await close()
            finally:
                if self._ingress_tasks:
                    if cancelled or not self._running:
                        await cancel_tasks(tuple(self._ingress_tasks), again_after=RECANCEL_SEC)
                    else:
                        await asyncio.gather(*tuple(self._ingress_tasks), return_exceptions=True)

    async def _card_press(self, event: dict[str, Any]) -> None:
        try:
            await self._card_action(event)
        except Exception:
            logger.warning("%s: a card press failed", self.channel_id, exc_info=True)

    async def _card_supervisor(self) -> None:
        """Run the press consumer while the card buttons are on, as a task of its own beside the message consumer
        (nothing here touches the message stream): the switch is read on this loop's schedule, the consumer stops
        when it goes off, and one that died is started again after a pause that doubles up to a cap."""
        consumer: asyncio.Task[None] | None = None
        retry_at, failures, started_at, unchecked = 0.0, 0, 0.0, False
        try:
            while True:
                try:
                    on = bool(await card_actions.enabled())
                except Exception:
                    # Warn once per outage, not every poll.
                    (logger.debug if unchecked else logger.warning)(
                        "%s: cannot tell whether card buttons are on; the press consumer is not started",
                        self.channel_id, exc_info=True)
                    unchecked, on = True, False
                else:
                    unchecked = False
                now = monotonic()
                if consumer is not None and consumer.done():
                    started = consumer
                    consumer = None
                    if not started.cancelled() and (exc := started.exception()) is not None:
                        logger.warning("%s: the press consumer failed: %s", self.channel_id, exc)
                    failures = 1 if now - started_at >= 6 * self._CARD_RESTART_SECONDS else min(failures + 1, 16)
                    retry_at = now + min(self._CARD_RESTART_SECONDS * 2 ** (failures - 1), self._CARD_RESTART_CAP)
                if on and consumer is None and now >= retry_at:
                    started_at = now
                    consumer = asyncio.create_task(self._consume_cards())
                elif not on and consumer is not None:
                    await cancel_and_wait(consumer, again_after=2 * _CONSUMER_STOP_GRACE_SEC + RECANCEL_SEC)
                    consumer = None
                await asyncio.sleep(self._CARD_POLL_SECONDS)
        finally:
            if consumer is not None:
                await cancel_and_wait(consumer, again_after=2 * _CONSUMER_STOP_GRACE_SEC + RECANCEL_SEC)

    async def _consume_cards(self) -> None:
        """Hand each press to its own task (a press may take seconds), at most ``_CARD_PRESSES`` at a time: the
        consumer waits for a free place, so presses queue in the pipe, not in memory."""
        places = asyncio.Semaphore(self._CARD_PRESSES)
        events = self._transport.inner.card_events()
        try:
            async for event in events:
                await places.acquire()
                task = asyncio.create_task(self._card_press(event))
                self._card_tasks.add(task)
                task.add_done_callback(self._card_tasks.discard)
                task.add_done_callback(lambda _task: places.release())
        finally:
            await events.aclose()

    async def _handle_oversized(self, marker: dict[str, Any], *, stop_gen: int | None = None) -> None:
        """An event line over the cap: fetch the message by id and hand it to the normal inbound path, so a pasted long
        text still reaches the Manager. When that cannot be done, tell an admitted sender once and keep a
        content-free record for the operator (``_report_too_large``). Never raises into the stream."""
        message_id, chat_id = marker.get("message_id") or "", marker.get("chat_id") or ""
        size = marker.get("size") or 0
        logger.warning("%s: a Lark event is over the %s-byte cap: message_id=%s size=%s bytes", self.channel_id,
                       marker.get("limit"), message_id or "unknown", size)
        if message_id:
            if message_id in self._oversized_seen or (
                    self._inbox is not None and await self._inbox.processed(message_id)):
                return
            self._oversized_seen[message_id] = None
            while len(self._oversized_seen) > _OVERSIZED_KEPT:
                del self._oversized_seen[next(iter(self._oversized_seen))]
        event, drop_reason, fetch_cause = await self._fetch_oversized(
            message_id, chat_id, marker.get("chat_type") or "")
        if stop_gen is not None and chat_id and self._chat_stop_gen.get(chat_id, 0) > stop_gen:
            await self._finalize_stopped_event(event if event is not None else marker)
            return
        if event is not None and len(str(event.get("content") or "").encode()) <= self._max_event_bytes:
            await self._handle_lark_event(event, stop_gen=stop_gen)
            return
        if event is not None:
            drop_reason = CatchupDropReason.TOO_LARGE
            fetch_cause = ""
        elif drop_reason is None:
            drop_reason = CatchupDropReason.FETCH_FAILED
        sender = str(event["sender_id"] if event is not None else marker.get("sender_id") or "")
        group = (event["chat_type"] if event is not None else marker.get("chat_type")) == "group"
        # A group message is answered only when it is known to @-mention the bot (the fetched one tells).
        answer = bool(chat_id or (event or {}).get("chat_id")) and sender and (
            not group or (event is not None and bool(self._bot_mentions(event))))
        if answer:
            decision = self._resolve_chat(self.channel_id, chat_id) if self._resolve_chat is not None else None
            if not group and decision is not None:
                decision = replace(decision, sender_policy=SenderPolicy.LISTED)
            answer = self._admits(sender, decision, group=group, log_refusal=False)
        await self._report_too_large(
            message_id, chat_id or (event or {}).get("chat_id") or "", size, bool(answer), group,
            reason=drop_reason, cause=fetch_cause)

    async def _fetch_oversized(
        self, message_id: str, chat_id: str, chat_type: str,
    ) -> tuple[dict[str, Any] | None, CatchupDropReason | None, str]:
        """The message as a normal inbound event, read by id (one retry on a transient failure); returns
        ``(None, reason, cause)`` when it cannot be read so callers record the real failure reason instead of
        ``too_large``. The line's own prefix is only trusted for the ids and the chat type."""
        read = getattr(self._transport, "get_message", None)
        if not message_id:
            return None, CatchupDropReason.FETCH_FAILED, "missing_message_id"
        if read is None:
            return None, CatchupDropReason.FETCH_FAILED, "no_reader"
        for attempt in range(_OVERSIZED_FETCH_ATTEMPTS):
            try:
                async with asyncio.timeout(_OVERSIZED_FETCH_SECONDS + 2):
                    items = await read(message_id, timeout=_OVERSIZED_FETCH_SECONDS)
                    item = next((i for i in items if isinstance(i, dict) and i.get("message_id") == message_id), None)
                    if item is None:
                        return None, CatchupDropReason.FETCH_FAILED, "not_found"
                    if item.get("deleted"):
                        return None, CatchupDropReason.FETCH_FAILED, "deleted"
                    chat_id = chat_id or str(item.get("chat_id") or "")
                    if not chat_id:
                        return None, CatchupDropReason.FETCH_FAILED, "missing_chat_id"
                    chat_type = chat_type or await self._transport._history_chat_type(chat_id)  # type: ignore[attr-defined]
                    return history_event(CliTransport._history_message(item), chat_id, chat_type), None, ""
            except (TimeoutError, LarkCliError) as exc:
                terminal = _terminal_history_failure(exc)
                if terminal is not None:
                    logger.warning("%s: could not fetch the over-cap message %s: %s", self.channel_id, message_id,
                                   exc or type(exc).__name__)
                    return None, terminal, terminal.value
                if attempt + 1 == _OVERSIZED_FETCH_ATTEMPTS:
                    logger.warning("%s: could not fetch the over-cap message %s: %s", self.channel_id, message_id,
                                   exc or type(exc).__name__)
                    return None, CatchupDropReason.RETRY_EXHAUSTED, (
                        "timeout" if isinstance(exc, TimeoutError) else "fetch_error")
            except Exception:
                logger.warning("%s: could not fetch the over-cap message %s", self.channel_id, message_id,
                               exc_info=True)
                return None, CatchupDropReason.FETCH_FAILED, "unexpected_error"
        return None, CatchupDropReason.RETRY_EXHAUSTED, "fetch_error"

    async def _report_too_large(
        self, message_id: str, chat_id: str, size: int, answer: bool, group: bool,
        *, reason: CatchupDropReason = CatchupDropReason.TOO_LARGE, cause: str = "",
    ) -> None:
        """Keep a record for the operator (chat, time, size, message id; never the content) and, when allowed, tell
        the sender once."""
        if self._inbox is not None:
            now = time()
            note = f"message_id={message_id or 'unknown'} size={size}"
            if cause:
                note += f" cause={cause}"
            await self._inbox.drop_window(chat_id, now, now, reason, note)
            self._catchup_status = await self._inbox.catchup_status()
        if not answer:
            return
        text = _TOO_LARGE_REPLY if reason is CatchupDropReason.TOO_LARGE else _FETCH_FAILED_REPLY
        try:
            with self._transport.message_scope(message_id or str(_uuid.uuid4()), chat=chat_id):
                if group and message_id:
                    await self._reply(message_id, chat_id=chat_id, text=text)
                else:
                    await self._transport.send(chat_id=chat_id, text=text)
                self._note_chat_activity(chat_id)
        except LarkCliError:
            logger.warning("%s: could not tell the sender about an unhandled message (%s)", self.channel_id,
                           reason.value, exc_info=True)

    async def _handle_lark_event(
        self,
        event: dict[str, Any],
        *,
        prev_task: asyncio.Task[Any] | None = None,
        download_slots: asyncio.Semaphore | None = None,
        stop_gen: int | None = None,
        bump_stop_gen: bool = False,
    ) -> Literal["handled", "duplicate", "ignored", "too_old"]:
        consumer_received_at = event.pop("_lark_consumer_received_at", None)
        metrics = None
        if chat_settings.metrics_enabled() and event.get("type") == RECEIVE_EVENT:
            metrics = {"received_at": event.get("_lark_stdout_read_at") or datetime.now(timezone.utc).isoformat(),
                       "sender_name_lookup_ms": 0, "attachment_download_ms": 0, "chat_queue_wait_ms": 0}
            if read_at := event.get("_lark_stdout_read_at"):
                metrics["stdout_read_at"] = read_at
            # The consumer's create_time is a millisecond epoch string; never substitute receipt time.
            try:
                raw = event.get("create_time")
                if isinstance(raw, (str, int)) and not isinstance(raw, bool):
                    sent = datetime.fromtimestamp(int(raw) / 1000, timezone.utc)
                    metrics["platform_sent_at"] = sent.isoformat()
                    if read_at:
                        metrics["platform_to_stdout_ms"] = round(
                            (datetime.fromisoformat(read_at) - sent).total_seconds() * 1000)
            except (ValueError, OverflowError, OSError):
                pass
        waiting = monotonic() if metrics is not None else None
        message_id = event.get("message_id")
        claimed = False
        raw_chat = event.get("chat_id")
        chat_key = raw_chat if isinstance(raw_chat, str) else ""
        chat_guard = (
            self._chat_ingress_guard(chat_key)
            if chat_key and not self._is_fast_stop_event(event)
            else nullcontext()
        )

        def _stopped() -> bool:
            return stop_gen is not None and bool(chat_key) and self._chat_stop_gen.get(chat_key, 0) > stop_gen

        try:
            if download_slots is not None:
                # Concurrent attachment prefetch path: prepare and download under download_slots without holding
                # chat_guard, then serialize only the publish/finalize step behind prev_task and chat_guard.
                async with self._ingress_lock:
                    if metrics is not None and waiting is not None:
                        metrics["lock_wait_ms"] = round((monotonic() - waiting) * 1000)
                        metrics["lock_acquired_at"] = datetime.now(timezone.utc).isoformat()
                        event["_lark_ingress"] = metrics
                    if message_id and message_id in self._in_flight_messages:
                        return "duplicate"
                    if self._inbox is not None and message_id and await self._inbox.processed(message_id):
                        return "duplicate"
                    if message_id:
                        self._in_flight_messages.add(message_id)
                    self._in_flight_ingress += 1
                    claimed = True
                    if _stopped():
                        return await self._finalize_ingress(event, handled=False)
                    outcome, prepared = await self._prepare_locked_lark_event(event)
                    if prepared is None:
                        return outcome  # type: ignore[return-value]
                attachments: list[Attachment] = []
                if prepared.inbound.resources:
                    async def _fetch_attachments() -> list[Attachment]:
                        async with download_slots:
                            if _stopped():
                                return []
                            return await self._collect_attachments(
                                prepared.message_id,
                                prepared.inbound.resources,
                                chat_id=prepared.chat_id,
                                ingress=prepared.ingress,
                            )

                    if prepared.group:
                        attachments, _ = await asyncio.gather(
                            _fetch_attachments(),
                            self._resolve_prepared_sender_name(prepared),
                        )
                    else:
                        attachments = await _fetch_attachments()
                    if _stopped():
                        return await self._finalize_ingress(event, handled=False)
                elif prepared.group:
                    await self._resolve_prepared_sender_name(prepared)
                    if _stopped():
                        return await self._finalize_ingress(event, handled=False)
                queue_wait_start = (
                    monotonic()
                    if prepared.inbound.resources
                    else (consumer_received_at if isinstance(consumer_received_at, (int, float)) else monotonic())
                )
                if prev_task is not None:
                    try:
                        await prev_task
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                async with chat_guard:
                    if metrics is not None:
                        metrics["chat_queue_wait_ms"] = max(0, round((monotonic() - queue_wait_start) * 1000))
                    if _stopped():
                        return await self._finalize_ingress(event, handled=False)
                    if attachments:
                        attachments = await self._report_missing_attachments(
                            prepared.message_id,
                            attachments,
                            chat_id=prepared.chat_id,
                            group=prepared.group,
                        )
                    async with self._ingress_lock:
                        if _stopped():
                            return await self._finalize_ingress(event, handled=False)
                        result = await self._publish_prepared_event(prepared, attachments)
                    if prepared.observe_task is not None:
                        await prepared.observe_task
                    return result

            async with chat_guard:
                if metrics is not None and isinstance(consumer_received_at, (int, float)):
                    metrics["chat_queue_wait_ms"] = max(0, round((monotonic() - consumer_received_at) * 1000))
                if _stopped():
                    return await self._finalize_ingress(event, handled=False)
                published_inline: Literal["handled", "ignored"] | None = None
                async with self._ingress_lock:
                    if metrics is not None and waiting is not None:
                        metrics["lock_wait_ms"] = round((monotonic() - waiting) * 1000)
                        metrics["lock_acquired_at"] = datetime.now(timezone.utc).isoformat()
                        event["_lark_ingress"] = metrics
                    if message_id and message_id in self._in_flight_messages:
                        return "duplicate"
                    if self._inbox is not None and message_id and await self._inbox.processed(message_id):
                        return "duplicate"
                    if message_id:
                        self._in_flight_messages.add(message_id)
                    self._in_flight_ingress += 1
                    claimed = True
                    if _stopped():
                        return await self._finalize_ingress(event, handled=False)
                    outcome, prepared = await self._prepare_locked_lark_event(event)
                    if prepared is None:
                        return outcome  # type: ignore[return-value]
                    if not prepared.inbound.resources and not prepared.group:
                        published_inline = await self._publish_prepared_event(prepared, [], bump_stop_gen=bump_stop_gen)
                if published_inline is not None:
                    if prepared.observe_task is not None:
                        await prepared.observe_task
                    return published_inline

                # Slow attachment downloads (up to 60 s / 20 MB) and cold group sender name lookups run outside
                # _ingress_lock so concurrent messages in other chats and /stop are never blocked, while
                # chat_guard preserves strict FIFO order within the same chat.
                attachments = (
                    await self._download_attachments(
                        prepared.message_id,
                        prepared.inbound.resources,
                        chat_id=prepared.chat_id,
                        group=prepared.group,
                        ingress=prepared.ingress,
                    )
                    if prepared.inbound.resources
                    else []
                )
                if prepared.group:
                    await self._resolve_prepared_sender_name(prepared)
                async with self._ingress_lock:
                    if _stopped():
                        return await self._finalize_ingress(event, handled=False)
                    result = await self._publish_prepared_event(prepared, attachments, bump_stop_gen=bump_stop_gen)
                if prepared.observe_task is not None:
                    await prepared.observe_task
                return result
        finally:
            if claimed:
                self._in_flight_ingress = max(0, self._in_flight_ingress - 1)
                if message_id:
                    self._in_flight_messages.discard(message_id)
            if metrics is not None:
                logger.info("lark_ingress %s", json.dumps({"channel_id": self.channel_id,
                            "message_id": event.get("message_id"), **metrics}, separators=(",", ":")))

    async def _finalize_ingress(self, event: dict[str, Any], *, handled: bool) -> Literal["handled", "ignored"]:
        message_id = event.get("message_id")
        if event.get("sender_type") in {"app", "bot"}:
            logger.info("lark_bot_message chat=%s bot_id=%s message_id=%s outcome=%s",
                        event.get("chat_id"), event.get("sender_id"), message_id,
                        "handled" if handled else event.get("_bot_outcome", "ignored"))
        if self._inbox is not None and message_id and event.get("type") == RECEIVE_EVENT:
            await self._inbox.finish(message_id, chat_id=event.get("chat_id") or "",
                                     thread_id=(event.get("thread_id") or "") if handled else "", at=time())
        return "handled" if handled else "ignored"

    async def _prepare_locked_lark_event(
        self, event: dict[str, Any],
    ) -> tuple[Literal["handled", "ignored", "too_old"] | None, _PreparedIngress | None]:
        event.pop("_ignore_reason", None)
        message_id = event.get("message_id")
        created = event.get("_catchup_created_at")
        if (self._inbox is not None and event.get("type") == RECEIVE_EVENT
                and created is None and event.get("sender_type") in {"app", "bot"} and event.get("chat_id")):
            await self._inbox.remember_bot(event["chat_id"], time())
        if self._own_message(event):
            event["_bot_outcome"] = "own_message"
            event["_ignore_reason"] = CatchupIgnoreReason.OWN_MESSAGE
            return await self._finalize_ingress(event, handled=False), None
        if event.get("type") == RECEIVE_EVENT and created is None:
            raw_chat = event.get("chat_id")
            if isinstance(raw_chat, str):
                self._note_chat_activity(raw_chat)
                if event.get("chat_type") == "p2p" and isinstance(raw_sender := event.get("sender_id"), str):
                    self._remember_user_chat(raw_sender, raw_chat)
        if event.get("chat_type") == "group" and not self._bot_mentions(event):
            raw_chat = event.get("chat_id")
            decision = (
                self._resolve_chat(self.channel_id, raw_chat)
                if self._resolve_chat is not None and isinstance(raw_chat, str) and raw_chat
                else None
            )
            if not admits_ambient_sender(
                decision,
                event.get("sender_id"),
                bot=event.get("sender_type") in ("app", "bot"),
            ):
                event["_ignore_reason"] = CatchupIgnoreReason.NOT_MENTIONED
                return await self._finalize_ingress(event, handled=False), None
        if created is not None and created.before(time() - _CATCHUP_MAX_AGE):
            if self._inbox is not None:
                await self._inbox.drop_window(event.get("chat_id") or "", created.at, created.at,
                                              CatchupDropReason.STALE)
                if message_id:
                    await self._inbox.finish(message_id)
            return "too_old", None
        with self._transport.message_scope(message_id or str(_uuid.uuid4()), chat=event.get("chat_id")):
            result = await self._prepare_scoped_event(event)
        if isinstance(result, _PreparedIngress):
            return None, result
        return await self._finalize_ingress(event, handled=bool(result)), None

    async def _process_lark_event(self, event: dict[str, Any]) -> bool | None:
        """Process a single inbound event end to end without acquiring ``_ingress_lock`` (used by unit tests)."""
        with self._transport.message_scope(event.get("message_id") or str(_uuid.uuid4()),
                                           chat=event.get("chat_id")):
            result = await self._prepare_scoped_event(event)
        if not isinstance(result, _PreparedIngress):
            return result
        attachments = (
            await self._download_attachments(
                result.message_id,
                result.inbound.resources,
                chat_id=result.chat_id,
                group=result.group,
                ingress=result.ingress,
            )
            if result.inbound.resources
            else []
        )
        await self._resolve_prepared_sender_name(result)
        handled = await self._publish_prepared_event(result, attachments) == "handled"
        if result.observe_task is not None:
            await result.observe_task
        return handled

    async def _resolve_prepared_sender_name(self, prepared: _PreparedIngress) -> None:
        """Resolve a group sender's display name outside ``_ingress_lock``."""
        if not prepared.group or prepared.sender_name is not None:
            return
        looking_up = monotonic() if prepared.ingress is not None else None
        try:
            prepared.sender_name = await self._sender_name(prepared.sender_open_id or "")
        finally:
            if prepared.ingress is not None and looking_up is not None:
                prepared.ingress["sender_name_lookup_ms"] = round((monotonic() - looking_up) * 1000)

    async def _collect_attachments(
        self,
        message_id: str,
        resources: tuple[lark_content.ResourceRef, ...],
        *,
        chat_id: str,
        ingress: dict[str, Any] | None = None,
    ) -> list[Attachment]:
        """Download inbound message attachments outside ``_ingress_lock`` without sending replies."""
        with self._transport.message_scope(message_id or str(_uuid.uuid4()), chat=chat_id):
            downloading = monotonic() if ingress is not None else None
            try:
                return await self._collect(message_id, resources)
            finally:
                if ingress is not None and downloading is not None:
                    ingress["attachment_download_ms"] = round((monotonic() - downloading) * 1000)

    async def _report_missing_attachments(
        self,
        message_id: str,
        attachments: list[Attachment],
        *,
        chat_id: str,
        group: bool,
    ) -> list[Attachment]:
        if not any(item.state is not AttachmentState.SAVED for item in attachments):
            return attachments
        with self._transport.message_scope(message_id or str(_uuid.uuid4()), chat=chat_id):
            try:
                reply = _not_received(attachments)
                if group:
                    await self._reply(message_id, chat_id=chat_id, text=reply)
                else:
                    await self._transport.send(chat_id=chat_id, text=reply)
                self._note_chat_activity(chat_id)
                return [replace(item, told=True) if item.state is not AttachmentState.SAVED else item
                        for item in attachments]
            except LarkCliError:
                logger.warning("%s: could not report attachments not received", self.channel_id, exc_info=True)
                return attachments

    async def _download_attachments(
        self,
        message_id: str,
        resources: tuple[lark_content.ResourceRef, ...],
        *,
        chat_id: str,
        group: bool,
        ingress: dict[str, Any] | None = None,
    ) -> list[Attachment]:
        """Download inbound message attachments outside ``_ingress_lock``."""
        attachments = await self._collect_attachments(
            message_id, resources, chat_id=chat_id, ingress=ingress,
        )
        return await self._report_missing_attachments(
            message_id, attachments, chat_id=chat_id, group=group,
        )

    async def _publish_prepared_event(
        self, prepared: _PreparedIngress, attachments: list[Attachment], *, bump_stop_gen: bool = False,
    ) -> Literal["handled", "ignored"]:
        assert self._bus is not None
        correlation_id = str(_uuid.uuid4())
        self._correlation_chat[correlation_id] = prepared.chat_id
        context = {"chat_id": prepared.chat_id, "chat_type": "group" if prepared.group else "p2p",
                   "sender_id": prepared.sender_open_id or "", "message_id": prepared.message_id}
        if not prepared.group:
            # A private chat records a person unless the sender is an app or a bot, including when the type is missing.
            context["sender_kind"] = "bot" if prepared.bot else "person"
        elif prepared.sender_type == "user":
            context["sender_kind"] = "person"
        elif prepared.bot:
            context["sender_kind"] = "bot"
        # What the message replies to: the message it answers and the first of its thread (a gate's messages).
        for key in ("reply_to", "root_id", "thread_id"):
            if isinstance(ref := prepared.event.get(key), str) and ref:
                context[key] = ref
        if prepared.group:
            if prepared.message_id:
                self._group_message[correlation_id] = prepared.message_id
            if prepared.sender_name is not None:
                context["sender_name"] = prepared.sender_name
            else:
                await self._resolve_prepared_sender_name(prepared)
                context["sender_name"] = prepared.sender_name or (prepared.sender_open_id or "")
        # What it quotes is read by the Manager, as it prepares the turn (``read_quote``); a /stop reads nothing.
        quote_ref = None if prepared.stop else QuoteRef.received(
            self.channel_id, prepared.event, forward=prepared.inbound.kind is lark_content.ContentKind.FORWARD)

        reply_route: dict[str, Any] = {"chat_id": prepared.chat_id}
        if prepared.group and prepared.message_id:
            reply_route["reply_to"] = prepared.message_id
            reply_route["reply_in_thread"] = prepared.in_thread
        prepared.metadata["reply_route"] = reply_route

        steer = (
            not prepared.stop
            and self._has_active_turn(prepared.chat_id)
            and not prepared.text.lstrip().startswith("/queue")
        )
        envelope = MessageEnvelope.create(
            source=self._address,
            target=manager_address(prepared.manager_id),
            message_type=MessageType.USER_MESSAGE,
            payload={
                "text": prepared.text,
                **({"attachments": [item.to_payload() for item in attachments]} if attachments else {}),
                **({"quote_ref": quote_ref.to_payload()} if quote_ref is not None else {}),
                **({"delivery": "steer"} if steer else {}),
                "language": "zh",
                "channel_context": context,
            },
            correlation_id=correlation_id,
            metadata=prepared.metadata,
        )
        if created := prepared.event.get("_catchup_created_at"):
            envelope = replace(envelope, timestamp=datetime.fromtimestamp(created.at, timezone.utc).isoformat())
        await self._bus.publish(envelope)
        if prepared.stop:
            self._clear_chat_active_turns(prepared.chat_id)
        else:
            self._mark_turn_active(prepared.chat_id, correlation_id)
        if bump_stop_gen and prepared.stop and prepared.chat_id:
            self._bump_chat_stop_gen(prepared.chat_id)
        return await self._finalize_ingress(prepared.event, handled=True)

    async def _prepare_scoped_event(self, event: dict[str, Any]) -> _PreparedIngress | bool | None:
        """Validate, admit and route an inbound Lark event before optional attachment downloads and Bus publish.
        The event is lark-cli's flat one: ``chat_id``, ``chat_type`` (``p2p`` or ``group``), ``message_id``,
        ``message_type``, ``sender_id`` (the open_id), ``sender_type``, ``mentions`` (each ``id``, an open_id,
        ``key`` and ``name``), ``content``, a text message's text with each mention shown as ``@name``, for a
        reply ``reply_to`` and ``root_id``, and in a thread ``thread_id``."""
        assert self._bus is not None

        if event.get("type", "") != RECEIVE_EVENT:
            event["_ignore_reason"] = CatchupIgnoreReason.NOT_ADMITTED
            return None
        chat_id = event.get("chat_id", "")
        sender_open_id = event.get("sender_id")
        group = event.get("chat_type") == "group"
        if not group and event.get("chat_type") != "p2p":
            logger.info("%s: ignored a message in a %s chat (%s)", self.channel_id, event.get("chat_type") or "unknown",
                        chat_id)
            event["_ignore_reason"] = CatchupIgnoreReason.NOT_ADMITTED
            return None
        admitted = event.get("admitted")
        decision = (self._resolve_chat(self.channel_id, chat_id)
                    if admitted is not False and self._resolve_chat is not None else None)
        sender_type = event.get("sender_type")
        bot = sender_type in ("app", "bot")
        bot_mentions = self._bot_mentions(event)
        ambient_allowed = bool(group and admits_ambient_sender(decision, sender_open_id, bot=bot))
        if group and not bot_mentions and not ambient_allowed:
            # Not addressed to the bot: nothing at all happens, not even a record of who wrote.
            logger.debug("%s: ignored a group message that does not @-mention the bot (%s)", self.channel_id, chat_id)
            event["_ignore_reason"] = CatchupIgnoreReason.NOT_MENTIONED
            return None
        trigger_kind = (
            TriggerKind.DIRECT
            if not group
            else (TriggerKind.MENTION if bot_mentions else TriggerKind.AMBIENT)
        )

        # Before anything else: an unlisted sender is logged, recorded (who, where and when) and never answered.
        # The bot stream already decided admission before queueing; CLI events decide here.
        if not group and decision is not None:
            decision = replace(decision, sender_policy=SenderPolicy.LISTED)
        operator_id: str | None = None
        operator_loaded = False
        if (
            decision is not None
            and decision.global_router
            and not decision.explicit
            and decision.admission_sender_policy is AdmissionSenderPolicy.OPERATOR_ONLY
        ):
            operator_id = await self._load_operator_id()
            operator_loaded = True
        log_refusal = True
        if bot:
            now = monotonic()
            self._bot_refusals = {key: at for key, at in self._bot_refusals.items()
                                  if now - at < _BOT_WINDOW_SECONDS}
            log_refusal = (chat_id, str(sender_open_id)) not in self._bot_refusals
        if admitted is False and log_refusal:
            logger.warning("%s: dropped a message from sender %r, refused by the stream prefilter",
                           self.channel_id, str(sender_open_id or "<unknown>")[:80])
        if admitted is False or (admitted is not True and not self._admits(sender_open_id, decision, group=group,
                                                                           log_refusal=log_refusal,
                                                                           operator_id=operator_id, bot=bot)):
            if bot:
                event["_bot_outcome"] = "refused"
                if log_refusal:
                    self._bot_refusals[(chat_id, str(sender_open_id))] = monotonic()
            if self._on_rejected is not None and isinstance(sender_open_id, str) and sender_open_id:
                try:
                    await self._on_rejected(sender_open_id, chat_id if group else None)
                except Exception:
                    logger.warning("%s: could not record a rejected sender", self.channel_id, exc_info=True)
            event["_ignore_reason"] = CatchupIgnoreReason.NOT_ADMITTED
            return None

        content = event.get("content")
        content = content if isinstance(content, str) else ""
        message_type = event.get("message_type", "")
        inbound = lark_content.parse(message_type, content, bot_mentions)
        text = inbound.text
        if inbound.kind in (lark_content.ContentKind.TEXT, lark_content.ContentKind.RICH):
            if not content.strip():
                event["_ignore_reason"] = CatchupIgnoreReason.NOT_ADMITTED
                return None
            if not text.strip() and not (event.get("reply_to") or event.get("root_id")):
                event["_ignore_reason"] = CatchupIgnoreReason.NOT_ADMITTED
                return None

        message_id = event.get("message_id") or ""
        in_thread = bool(group and message_id and event.get("thread_id"))
        if in_thread:
            self._thread_messages[message_id] = None
            while len(self._thread_messages) > _THREAD_MESSAGES_KEPT:
                del self._thread_messages[next(iter(self._thread_messages))]
        manager_id, explicit = self._manager_id, False
        metadata: dict[str, Any] = {"origin_channel_id": self.channel_id}
        ingress = event.get("_lark_ingress")
        if ingress is not None:
            metadata["lark_ingress"] = ingress
        observe_pending = False
        if decision is not None:
            manager_id, explicit = decision.manager_id, decision.explicit
            silent = decision.action is RouteAction.SILENT
            if not silent:
                if group and explicit:
                    metadata["explicit_chat_binding"] = True
                metadata["channel_thread_id"] = channel_thread_id(self.channel_id, chat_id, manager_id, self._manager_id)
                metadata["channel_manager_id"] = self._manager_id
                observe_pending = True
            else:
                await observe_chat(self.channel_id, chat_id, suppressed=True)
                if ingress is not None:
                    ingress["route_decided_at"] = datetime.now(timezone.utc).isoformat()
                log_route(logger, self.channel_id, chat_id, decision)
                event["_ignore_reason"] = CatchupIgnoreReason.SILENT_OR_CLOSED
                return None
        from ..tiers.manager import is_stop_command

        if bot:
            now = monotonic()
            turns = self._bot_turns.setdefault(chat_id, deque())
            while turns and now - turns[0] >= _BOT_WINDOW_SECONDS:
                turns.popleft()
            if len(turns) >= _BOT_TURNS_PER_HOUR:
                logger.warning("%s: bot turn limit chat=%s count=%s", self.channel_id, chat_id, len(turns) + 1)
                event["_bot_outcome"] = "limited"
                event["_ignore_reason"] = CatchupIgnoreReason.NOT_ADMITTED
                return None
        if inbound.kind is lark_content.ContentKind.UNSUPPORTED:
            if trigger_kind is TriggerKind.AMBIENT:
                if observe_pending:
                    await observe_chat(self.channel_id, chat_id, suppressed=False)
                event["_ignore_reason"] = CatchupIgnoreReason.SILENT_OR_CLOSED
                return None
            if observe_pending:
                await observe_chat(self.channel_id, chat_id, suppressed=False)
            if await self._turned_off(chat_id, message_id if group else None, manager_id=manager_id,
                                      explicit=explicit, stop=False):
                event["_ignore_reason"] = CatchupIgnoreReason.SILENT_OR_CLOSED
                return None
            if bot:
                turns.append(now)
            if ingress is not None:
                ingress["route_decided_at"] = datetime.now(timezone.utc).isoformat()
            log_route(logger, self.channel_id, chat_id, decision or RouteDecision(RouteAction.ADMIT, manager_id, explicit),
                      via_chat_senders=sender_open_id not in self._allowlist.ids)
            logger.info("%s: answered an unsupported %s message in %s", self.channel_id,
                        message_type or "unknown", chat_id)
            reply = lark_content.UNSUPPORTED_REPLY.format(kind=message_type or "unknown")
            try:
                if group:
                    await self._reply(message_id, chat_id=chat_id, text=reply)
                else:
                    await self._transport.send(chat_id=chat_id, text=reply)
                self._note_chat_activity(chat_id)
            except LarkCliError:
                logger.warning("%s: could not answer an unsupported message in %s", self.channel_id,
                               chat_id, exc_info=True)
            return True
        if not group and not bot and parse_dm_gate_decision(text) is not None:
            if not operator_loaded:
                operator_id = await self._load_operator_id()
                operator_loaded = True
            gate_resolution = await try_resolve_operator_dm_gate(
                text=text,
                group=group,
                bot=bot,
                sender_id=sender_open_id if isinstance(sender_open_id, str) else None,
                operator_id=operator_id,
                channel_id=self.channel_id,
                channel_type=self.channel_type,
                chat_id=chat_id,
                message_id=message_id,
                bus=self._bus,
                manager_id=manager_id,
                has_planner=self._has_planner,
                open_gates_loader=self._open_gates_loader,
                post_gate_message=self._post_gate_message,
            )
            if gate_resolution.resolved:
                if observe_pending:
                    await observe_chat(self.channel_id, chat_id, suppressed=False)
                try:
                    await self._transport.send(chat_id=chat_id, text=gate_resolution.reply)
                    self._note_chat_activity(chat_id)
                except LarkCliError:
                    logger.warning("%s: could not send operator DM gate confirmation in %s",
                                   self.channel_id, chat_id, exc_info=True)
                return True
        resolved_pool = None
        resolved_global = None
        if decision is not None and decision.global_router and not decision.explicit:
            if not operator_loaded:
                operator_id = await self._load_operator_id()
                operator_loaded = True
            reply_refs = [ref for ref in (event.get("reply_to"), event.get("root_id")) if isinstance(ref, str) and ref]
            thread_key = event.get("thread_id") or event.get("root_id")
            resolved_global = await resolve_global_route(
                channel_id=self.channel_id,
                channel_type=self.channel_type,
                chat_id=chat_id,
                text=text,
                sender_id=sender_open_id if isinstance(sender_open_id, str) else None,
                group=group,
                trigger_kind=trigger_kind,
                person=not bot,
                reply_refs=reply_refs,
                thread_id=thread_key if isinstance(thread_key, str) else None,
                operator_id=operator_id,
                default_manager_id=self._manager_id,
                ambient_min_conf=decision.ambient_min_conf,
                ambient_rate_limit=decision.ambient_rate_limit,
                all_managers_loader=self._all_managers_loader,
                rules_loader=self._routing_rules_loader,
                route_lookup=self._route_lookup,
                gate_lookup=self._gate_lookup,
                manager_running=self._manager_running,
                verdict_runner=self._verdict_runner,
                event_recorder=self._routing_event_recorder,
            )
            if resolved_global.action is RouteOutcomeAction.IGNORE or resolved_global.manager_id is None:
                if ingress is not None:
                    ingress["route_decided_at"] = datetime.now(timezone.utc).isoformat()
                event["_ignore_reason"] = CatchupIgnoreReason.SILENT_OR_CLOSED
                return None
            manager_id = resolved_global.manager_id
            text = resolved_global.text
            decision = replace(decision, manager_id=manager_id, route_layer=resolved_global.route_layer)
            metadata["channel_thread_id"] = channel_thread_id(self.channel_id, chat_id, manager_id, self._manager_id)
            metadata["route_layer"] = resolved_global.route_layer.value
            metadata["global_routed"] = True
        elif decision is not None and decision.explicit:
            bound_rules = await self._load_bound_routing_rules()
            resolved_bound = None
            reply_refs = [ref for ref in (event.get("reply_to"), event.get("root_id")) if isinstance(ref, str) and ref]
            thread_key = event.get("thread_id") or event.get("root_id")
            if trigger_kind is TriggerKind.AMBIENT or bound_rules:
                if not operator_loaded:
                    operator_id = await self._load_operator_id()
                    operator_loaded = True
                resolved_bound = await resolve_bound_route(
                    channel_id=self.channel_id,
                    channel_type=self.channel_type,
                    chat_id=chat_id,
                    decision=decision,
                    text=text,
                    sender_id=sender_open_id if isinstance(sender_open_id, str) else None,
                    group=group,
                    trigger_kind=trigger_kind,
                    person=not bot,
                    reply_refs=reply_refs,
                    thread_id=thread_key if isinstance(thread_key, str) else None,
                    operator_id=operator_id,
                    managers_loader=self._manager_info_loader,
                    rules=bound_rules,
                    rules_loader=None,
                    route_lookup=self._route_lookup,
                    gate_lookup=self._gate_lookup,
                    verdict_runner=self._verdict_runner,
                    event_recorder=self._routing_event_recorder,
                )
            if resolved_bound is not None:
                if resolved_bound.action is RouteOutcomeAction.IGNORE or resolved_bound.manager_id is None:
                    if ingress is not None:
                        ingress["route_decided_at"] = datetime.now(timezone.utc).isoformat()
                    event["_ignore_reason"] = CatchupIgnoreReason.SILENT_OR_CLOSED
                    return None
                resolved_global = resolved_bound
                manager_id = resolved_bound.manager_id
                text = resolved_bound.text
                decision = replace(decision, manager_id=manager_id, route_layer=resolved_bound.route_layer)
                metadata["channel_thread_id"] = channel_thread_id(self.channel_id, chat_id, manager_id, self._manager_id)
                metadata["route_layer"] = resolved_bound.route_layer.value
            elif len(decision.pool) > 1:
                if not operator_loaded:
                    operator_id = await self._load_operator_id()
                    operator_loaded = True
                resolved_pool = await resolve_message_route(
                    channel_id=self.channel_id,
                    channel_type=self.channel_type,
                    chat_id=chat_id,
                    decision=decision,
                    text=text,
                    sender_id=sender_open_id if isinstance(sender_open_id, str) else None,
                    group=group,
                    person=not bot,
                    reply_refs=reply_refs,
                    thread_id=thread_key if isinstance(thread_key, str) else None,
                    operator_id=operator_id,
                    managers_loader=self._manager_info_loader,
                    route_lookup=self._route_lookup,
                    gate_lookup=self._gate_lookup,
                    manager_running=self._manager_running,
                    router_runner=self._router_runner,
                )
                manager_id = resolved_pool.manager_id
                text = resolved_pool.text
                decision = replace(decision, manager_id=manager_id, route_layer=resolved_pool.route_layer)
                metadata["channel_thread_id"] = channel_thread_id(self.channel_id, chat_id, manager_id, self._manager_id)
                metadata["route_layer"] = resolved_pool.route_layer.value
        stop = is_stop_command(text)
        if await self._turned_off(chat_id, message_id if group else None, manager_id=manager_id,
                                  explicit=explicit, stop=stop):
            if observe_pending:
                await observe_chat(self.channel_id, chat_id, suppressed=False)
            event["_ignore_reason"] = CatchupIgnoreReason.SILENT_OR_CLOSED
            return None
        # Fire ack reaction immediately upon admission, before any non-critical PG persistence or Bus publish.
        self._reactions.add(chat_id, message_id)
        observe_task = (
            self._spawn_bg_task(observe_chat(self.channel_id, chat_id, suppressed=False), "observe_chat")
            if observe_pending
            else None
        )
        active_route = resolved_global or resolved_pool
        if (active_route is not None
                and decision is not None
                and decision.handoff_context_turns > 0
                and active_route.route_layer is not RouteLayer.STOP_ACTIVE):
            latest_lookup = self._latest_route_lookup or latest_chat_route_manager
            try:
                prev_manager_id = await latest_lookup(self.channel_id, chat_id)
            except Exception:
                prev_manager_id = None
            if prev_manager_id and prev_manager_id != manager_id:
                metadata["handoff_context"] = {
                    "previous_manager_id": prev_manager_id,
                    "turns": decision.handoff_context_turns,
                    "bot_manager_id": self._manager_id,
                }
        if active_route is not None and message_id and active_route.route_layer is not RouteLayer.STOP_ACTIVE:
            recorder = self._route_recorder or record_message_route_safe
            thread_key = event.get("thread_id") or event.get("root_id")
            self._spawn_bg_task(
                recorder(
                    self.channel_id,
                    message_id,
                    chat_id,
                    manager_id,
                    direction="inbound",
                    route_layer=active_route.route_layer.value,
                    thread_id=thread_key if isinstance(thread_key, str) else None,
                ),
                "record_message_route",
            )
        if bot:
            turns.append(now)
        if ingress is not None:
            ingress["route_decided_at"] = datetime.now(timezone.utc).isoformat()
        log_route(logger, self.channel_id, chat_id, decision or RouteDecision(RouteAction.ADMIT, manager_id, explicit),
                  via_chat_senders=sender_open_id not in self._allowlist.ids,
                  route_layer=active_route.route_layer if active_route is not None else None,
                  pool_size=active_route.pool_size if active_route is not None else None,
                  router_latency_ms=active_route.router_latency_ms if active_route is not None else None)
        return _PreparedIngress(
            event=event,
            chat_id=chat_id,
            group=group,
            message_id=message_id,
            in_thread=in_thread,
            sender_open_id=sender_open_id,
            sender_type=sender_type,
            bot=bot,
            manager_id=manager_id,
            metadata=metadata,
            text=text,
            inbound=inbound,
            stop=stop,
            ingress=ingress,
            observe_task=observe_task,
        )

    async def read_quote(self, ref: QuoteRef, *, after: int) -> QuoteRead:
        """What a message received here quotes (``QuoteRef.targets``), read as the bot within ``_QUOTE_SECONDS``,
        names included; a read that fails becomes a line saying why. The images and files in it are saved beside
        the message's own, numbered after its ``after`` and within its limits (``_collect``). The Manager calls it
        while it prepares the message's turn (``lark_quote.QuoteReader``)."""
        delivery = getattr(self, "_quote_deliveries", {}).get(ref.parent_id)
        if (ref.kind is QuoteKind.REPLY and not ref.thread_id and delivery is not None
                and ref.session is not None and delivery.session == ref.session and delivery.chat_id == ref.chat_id):
            quote, _ = lark_quote.build(QuoteKind.REPLY, ref.parent_id, [delivery.item],
                                        own=(self._bot_open_id, self._bot_app_id), after=after)
            return QuoteRead((quote,), decision=lark_quote.QuoteDecision.SKIP_OWN_IN_SESSION)
        read = self._transport.get_message  # type: ignore[attr-defined]
        wanted = ref.targets()
        started = monotonic()
        deadline = started + _QUOTE_SECONDS

        async def fetch(kind: QuoteKind, target: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
            try:
                async with asyncio.timeout(deadline - monotonic()):
                    if kind is not QuoteKind.THREAD:
                        return await read(target, timeout=deadline - monotonic()), [], ""
                    root, page = await asyncio.gather(
                        read(target, timeout=deadline - monotonic()),
                        self._transport.list_thread_messages(ref.thread_id),  # type: ignore[attr-defined]
                        return_exceptions=True)
                    if isinstance(root, BaseException):
                        raise root
                    if isinstance(page, BaseException):
                        if target != ref.parent_id or not isinstance(page, (TimeoutError, LarkCliError)):
                            raise page
                        # It replies to the first message, which is read: that alone, as a reply.
                        logger.warning("%s: could not list thread %s: %s", self.channel_id, ref.thread_id,
                                       lark_quote.failure(page))
                        return root, [], ""
                    shown = {ref.message_id, target, ref.parent_id}
                    replies = [item for item in page["messages"] if item.get("message_id") not in shown]
                    return root, replies[:lark_quote.THREAD_TAIL][::-1], ""
            except (TimeoutError, LarkCliError) as exc:
                return [], [], lark_quote.failure(exc)
            except Exception:
                logger.warning("%s: could not read quoted message %s", self.channel_id, target, exc_info=True)
                return [], [], "error"

        read_all = await asyncio.gather(*(fetch(kind, target) for kind, target in wanted))
        read_at = monotonic()
        names: dict[str, str] = {}
        if ids := lark_quote.sender_ids(item for items, thread, _ in read_all for item in (*items, *thread)):
            try:
                names = await asyncio.wait_for(self._transport.names(ids),
                                               max(min(_NAME_LOOKUP_SECONDS, deadline - monotonic()), 0.1))
            except (TimeoutError, LarkCliError):
                names = {}
        named_at = monotonic()
        quotes: list[lark_quote.Quote] = []
        resources: list[lark_content.ResourceRef] = []
        for (kind, target), (items, thread, error) in zip(wanted, read_all):
            if kind is QuoteKind.THREAD and target == ref.parent_id and not thread:
                kind = QuoteKind.REPLY  # it replies to the first message, and nothing else in the thread is shown
            quote, found = lark_quote.build(kind, target, items, thread=thread, names=names, error=error,
                                            own=(self._bot_open_id, self._bot_app_id), after=after + len(resources))
            quotes.append(quote)
            resources += found
        # Beside the message's own, which stay (they are numbered before ``after``); read again on a replay.
        attachments = await self._collect(ref.message_id, tuple(resources), keep=True) if resources else []
        return QuoteRead(tuple(quotes), tuple(attachments), read_seconds=read_at - started,
                         names_seconds=named_at - read_at, files_seconds=monotonic() - named_at)

    async def _collect(self, message_id: str, refs: tuple[lark_content.ResourceRef, ...], *,
                       keep: bool = False) -> list[Attachment]:
        """Download ``refs`` into the message's attachment directory; ``keep``: add to what is there."""
        deadline = monotonic() + _DOWNLOAD_MESSAGE_SECONDS
        try:
            directory = await asyncio.to_thread(
                files.message_dir, self._runtime_root, self.channel_id, message_id, keep=keep)
        except (OSError, ValueError):
            directory = None
        attachments = []
        for ref in refs:
            kind = AttachmentKind(ref.kind.value)
            item = Attachment(ref.index, kind, AttachmentState.FAILED,
                              files.safe_name(ref.name, kind.value), self.channel_type)
            part = directory / f"{ref.index}.part" if directory else None
            try:
                remaining = deadline - monotonic()
                if ref.index > files.PER_MESSAGE_MAX:
                    item = replace(item, state=AttachmentState.OVER_LIMIT)
                elif remaining <= 0:
                    item = replace(item, reason="timed out")
                elif part is None:
                    item = replace(item, reason="could not be saved")
                else:
                    maximum = files.IMAGE_MAX_BYTES if kind is AttachmentKind.IMAGE else files.FILE_MAX_BYTES
                    await file_io.unlink(part, missing_ok=True)  # a kept directory may hold one a stopped earlier read left
                    await asyncio.wait_for(self._transport.download(ref.message_id or message_id, ref, part,
                                                                    max_bytes=maximum), min(30, remaining))
                    item = await asyncio.to_thread(
                        files.accept, part, index=ref.index, kind=kind, name=ref.name,
                        source=self.channel_type, max_bytes=maximum)
            except TooLarge:
                item = replace(item, state=AttachmentState.TOO_LARGE)
            except TimeoutError:
                item = replace(item, reason="timed out")
            except LarkCliError as exc:
                item = replace(item, reason=str(exc)[:200])
            except OSError:
                item = replace(item, reason="could not be saved")
            finally:
                if part is not None:
                    try:
                        await file_io.unlink(part, missing_ok=True)
                    except OSError:
                        logger.warning("%s: could not remove an attachment partial file", self.channel_id, exc_info=True)
            logger.info("%s: attachment %s message=%s index=%d kind=%s size=%s reason=%s", self.channel_id,
                        item.state.value, message_id, item.index, item.kind.value, item.size, item.reason)
            attachments.append(item)
        return attachments

    # --- Outbound: Bus → Lark ---

    def _outbound_chat_key(self, envelope: MessageEnvelope) -> str:
        """Partition key for per-chat concurrent outbound delivery (strict FIFO per chat)."""
        if envelope.message_type is MessageType.CHAT_NOTICE:
            notice = Notice.from_payload(envelope.payload)
            if notice is not None and notice.target.id:
                if notice.target.kind is TargetKind.CHAT:
                    return notice.target.id
                if (resolved_dm := self._resolve_user_chat(notice.target.id)) is not None:
                    return resolved_dm
                return notice.target.id
            return "__notice__"
        resolved = self._resolve_route(envelope)
        if resolved is not None and resolved.chat_id:
            return resolved.chat_id
        record = envelope.metadata.get("chat_record")
        if isinstance(record, dict) and isinstance(session := record.get("session_id"), str):
            _, _, session_chat = session.partition(":")
            session_chat = session_chat.partition("#")[0]
            if session_chat:
                return session_chat
        return envelope.correlation_id or "__default__"

    async def _process_outbound_envelope(
        self, envelope: MessageEnvelope, slots: asyncio.Semaphore,
    ) -> None:
        assert self._bus is not None
        # An answer is stored once it was sent, or as not delivered (the Manager names its record).
        async with slots:
            with journal_answer(self._bus):
                receipt = await self.deliver(envelope)
        # Register without yielding so a stop cannot drop the mark, then wait for delivered.txt to flush
        # before post-processing or taking the next envelope in this chat. A cancellation during that wait
        # still records the accepted delivery with the observer.
        try:
            if not receipt.pending and (receipt.success or envelope.message_type == MessageType.CHAT_NOTICE):
                if (settlement := settle_sent(self._bus, envelope)) is not None:
                    await settlement
        finally:
            self.record_envelope_delivery(envelope, receipt)
        if envelope.metadata.get("proactive"):
            resolved = self._resolve_route(envelope)
            chat = resolved.chat_id if resolved is not None else ""
            group = resolved.reply_to is not None if resolved is not None else False
            record_delivery(self.channel_id, envelope, receipt, chat=chat, group=group)
        await record_reply(self.channel_type, envelope, receipt,
                           runtime_root=self._runtime_root)

    async def _outbound_loop(self) -> None:
        assert self._bus is not None
        chat_queues: dict[str, deque[MessageEnvelope]] = {}
        chat_workers: dict[str, asyncio.Task[None]] = {}
        slots = asyncio.Semaphore(_OUTBOUND_CHAT_CONCURRENCY)
        cancelled = False

        async def _run_chat_worker(chat_key: str) -> None:
            queue = chat_queues[chat_key]
            try:
                while queue and self._running:
                    envelope = queue.popleft()
                    try:
                        await self._process_outbound_envelope(envelope, slots)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("%s: outbound worker failed for chat=%s", self.channel_id, chat_key)
            finally:
                current = asyncio.current_task()
                if chat_workers.get(chat_key) is current:
                    del chat_workers[chat_key]
                if queue and self._running and not cancelled:
                    chat_workers[chat_key] = asyncio.create_task(_run_chat_worker(chat_key))
                elif chat_queues.get(chat_key) is queue and not queue:
                    del chat_queues[chat_key]

        try:
            # settle=False: a message is marked delivered only after its send finished, not when the loop is
            # cancelled mid-body, so a stop never replays (and sends a second time) what lark-cli already sent.
            async for envelope in self._bus.subscribe(self.channel_id, settle=False):
                if not self._running:
                    break
                chat_key = self._outbound_chat_key(envelope)
                queue = chat_queues.get(chat_key)
                if queue is None:
                    queue = deque()
                    chat_queues[chat_key] = queue
                queue.append(envelope)
                worker = chat_workers.get(chat_key)
                if worker is None or worker.done():
                    chat_workers[chat_key] = asyncio.create_task(_run_chat_worker(chat_key))
        except asyncio.CancelledError:
            cancelled = True
        finally:
            if cancelled or not self._running:
                workers = list(chat_workers.values())
                if workers:
                    await cancel_tasks(workers, again_after=RECANCEL_SEC)
            else:
                while chat_workers:
                    await asyncio.gather(*list(chat_workers.values()), return_exceptions=True)

    async def _send_lark_message(self, chat_id: str, text: str) -> None:
        """Send a Markdown reply to a direct chat."""
        await self._transport.send(chat_id=chat_id, markdown=text)

    @staticmethod
    def _format_reply(envelope: MessageEnvelope) -> str:
        """The text of an answer; a status is handled by ``deliver``."""
        match envelope.message_type:
            case MessageType.AGENT_REPLY | MessageType.CLARIFICATION_REQUEST:
                return envelope.payload.get("text", "")
            case _:
                return ""

    def _bot_mentions(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        """The event's mentions of the bot, by its open_id."""
        mentions = event.get("mentions")
        if not self._bot_open_id or not isinstance(mentions, list):
            return []
        return [m for m in mentions if isinstance(m, dict) and m.get("id") == self._bot_open_id]

    async def _sender_name(self, open_id: str) -> str:
        """A group sender's name, as the allowlist resolves it; their open_id when it cannot be found in time."""
        try:
            async with asyncio.timeout(_NAME_LOOKUP_SECONDS):
                found = await self._transport.names([open_id])
        except (TimeoutError, LarkCliError):
            found = {}
        return found.get(open_id) or open_id
