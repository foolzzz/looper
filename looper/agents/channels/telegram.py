"""Telegram Bot Channel Adapter.

Bridges Telegram Bot API with the agent Bus. Uses long-polling by default
(webhook mode planned). ``looper serve`` builds this adapter from the
``channel-telegram`` row that the dashboard Settings page edits.

Only the senders on its allowlist reach the Manager (``allowlist``): anyone
else is dropped with one log line and gets no reply, and an empty list keeps
the adapter from starting. A direct message that reaches the Manager first
gets the bot's 👀 reaction (``status_line.Reactions``).

A user gate's messages are posted directly (``post``: plain text to the chat,
optionally as a reply to a message, returning the id of every message sent), and
a forwarded message's own ``message_id`` and the ``reply_to_message_id`` of the
message it replies to reach the Manager in ``channel_context``.

Fallback when the constructor's token is empty:
  LOOPER_TELEGRAM_BOT_TOKEN — Bot token from @BotFather
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable
from uuid import uuid4

from ... import env
from ..bus import MessageBus
from .. import file_io
from ..log_redaction import add_secret, redact
from ..result_file_delivery import (
    FileDeliveryResult,
    FileDeliveryStatus,
    MAX_RESULT_FILE_BYTES,
    append_note,
    classify_telegram_file_error,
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
    channel_address,
    channel_thread_id,
    manager_address,
    parse_channel_id,
)
from ..supervisor import cancel_tasks
from ..task_notice import Notice, NotifyTarget, TargetKind, split_message
from .. import task_notice_delivery
from ..ops.leads import for_group
from .allowlist import SenderAllowlist
from .answer_delivery import (
    DirectAnswer, answer_journal, answer_uses_outbox, deliver_cards, first_line, journal_answer, outbox_answer,
)
from .. import card_actions, chat_attachments, chat_commands, chat_settings
from .base import (
    ChannelAdapter, DeliveryFailure, DeliveryReceipt, PostOutcome, PostReceipt, ReplyPartStage, ReplyProgress,
    await_accepted, current_direct_reply, direct_reply, settle_sent,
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
    format_multi_manager_reply,
    load_manager_route_infos,
    log_route,
    observe_chat,
    record_message_route_safe,
    resolve_global_route,
    resolve_message_route,
    should_attribute_reply,
)
from ...db.chat_bindings import latest_chat_route_manager
from ...db.routing_rules import ReplyAttribution
from .status_line import FINISHED_MAX, Reactions, StatusKind, StatusLines, status_kind
from .telegram_inbox import TelegramInbox
from .telegram_stream import (
    TelegramStreamTracker,
    TelegramTypingTracker,
    classify_stream_event,
    is_ignored_status_payload,
    is_merged_ack,
)
from .outbound import Gateway, Outbox, OutboundProtocol, OutboxSource, derived_key

logger = logging.getLogger(__name__)

# Cap the correlation→chat_id map so a long-lived bot does not grow without bound; the
# oldest entries are evicted first. Autonomous replies reuse recent correlations, so losing
# the oldest is safe. Matches the web channel's bound.
_CORRELATION_MAX = 1000
DEFAULT_CONCURRENT_UPDATES = 16
DEFAULT_OUTBOUND_CONCURRENCY = 16

_REACTION_PERMISSION_MARKERS = (
    "reaction",
    "not enough rights",
    "chat_admin_required",
    "forbidden",
    "unavailable",
    "can't",
    "cannot",
)


def _is_reaction_permission_error(exc: Exception) -> bool:
    from telegram.error import BadRequest, Forbidden
    from .telegram_request import TelegramWriteError
    from .outbound import ErrorClass

    if isinstance(exc, Forbidden):
        return True
    if isinstance(exc, TelegramWriteError) and exc.error_class == ErrorClass.REJECTED:
        return True
    if isinstance(exc, BadRequest):
        return True
    lowered = str(exc).lower()
    return any(marker in lowered for marker in _REACTION_PERMISSION_MARKERS)


class _ChatLockPool:
    """Ref-counted per-chat asyncio.Lock pool: parallel across chats, FIFO within one chat."""

    def __init__(self) -> None:
        self._entries: dict[int, tuple[asyncio.Lock, int]] = {}

    @asynccontextmanager
    async def acquire(self, chat_id: int) -> AsyncIterator[None]:
        entry = self._entries.get(chat_id)
        if entry is None:
            lock = asyncio.Lock()
            waiters = 0
        else:
            lock, waiters = entry
        self._entries[chat_id] = (lock, waiters + 1)
        try:
            async with lock:
                yield
        finally:
            cur_lock, cur_waiters = self._entries[chat_id]
            if cur_waiters <= 1:
                self._entries.pop(chat_id, None)
            else:
                self._entries[chat_id] = (cur_lock, cur_waiters - 1)

_BOT_COMMANDS = chat_commands.COMMANDS


def bot_commands() -> list[tuple[str, str]]:
    """The command menu (setMyCommands), from the list every channel's /help shares."""
    return chat_commands.available()


def _check_telegram_available() -> bool:
    try:
        import telegram  # noqa: F401
        return True
    except ImportError:
        return False


def _post_outcome(exc: Exception) -> PostOutcome:
    """Whether Telegram refused a send (its answer said no: nothing was sent) or the answer was lost (a time-out or a
    broken connection after the request went out: the message may be there)."""
    from telegram.error import BadRequest, ChatMigrated, Forbidden, InvalidToken, RetryAfter, TimedOut
    from .telegram_request import TelegramWriteError
    from .outbound import ErrorClass

    if isinstance(exc, TelegramWriteError):
        return PostOutcome.REJECTED if exc.error_class == ErrorClass.REJECTED else PostOutcome.UNKNOWN
    if isinstance(exc, TimedOut):
        return PostOutcome.UNKNOWN
    if isinstance(exc, (BadRequest, Forbidden, ChatMigrated, InvalidToken, RetryAfter)):
        return PostOutcome.REJECTED
    return PostOutcome.UNKNOWN


class TelegramChannelAdapter(ChannelAdapter):
    """Bridges Telegram Bot with the agent message bus."""

    def __init__(
        self,
        *,
        allowlist: SenderAllowlist,
        bot_token: str | None = None,
        channel_id: str | None = None,
        manager_id: str = "manager",
        manager_running: Callable[[str], bool] | None = None,
        resolve_chat: ChatResolver | None = None,
        stop_chat: Callable[..., Awaitable[Any]] | None = None,
        backlog_max_age_seconds: int = 600,
        concurrent_updates: int = DEFAULT_CONCURRENT_UPDATES,
        outbound_concurrency: int = DEFAULT_OUTBOUND_CONCURRENCY,
    ) -> None:
        if channel_id is not None:
            parsed = parse_channel_id(channel_id)
            if parsed is None or parsed.channel_type != "telegram":
                raise ValueError(f"not a Telegram channel id: {channel_id!r}")
        self._channel_id = channel_id or "channel-telegram"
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
        if type(backlog_max_age_seconds) is not int or backlog_max_age_seconds <= 0:
            raise ValueError("backlog_max_age_seconds must be a positive integer")
        if type(concurrent_updates) is not int or concurrent_updates <= 0:
            raise ValueError("concurrent_updates must be a positive integer")
        if type(outbound_concurrency) is not int or outbound_concurrency <= 0:
            raise ValueError("outbound_concurrency must be a positive integer")
        self._backlog_max_age_seconds = backlog_max_age_seconds
        self._concurrent_updates = concurrent_updates
        self._outbound_concurrency = outbound_concurrency
        self._inbox: TelegramInbox | None = None
        self._stop_boundary: Awaitable[None] | None = None
        self._reached_publish: set[int] = set()
        # Only the built-in row falls back to the environment; an added bot has its own token.
        self._bot_token = bot_token or (env.get("LOOPER_TELEGRAM_BOT_TOKEN", "") if channel_id is None else "")
        self._allowlist = allowlist  # Telegram user ids, as strings
        self._bus: MessageBus | None = None
        self._address = channel_address("telegram", self._channel_id)
        self._app: Any = None
        self._requests: tuple[Any, ...] = ()
        self._gateway: Gateway | None = None
        self._channel_outbox: Outbox | None = None
        self._outbound_task: asyncio.Task[Any] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._chat_locks = _ChatLockPool()
        self._running = False
        # correlation_id → telegram chat_id for reply routing (bounded, oldest evicted first)
        self._correlation_chat: OrderedDict[str, int] = OrderedDict()
        # One status message per message answered, edited in place (``status_line``).
        self._status = StatusLines(channel=self._channel_id, send=self._send_status, edit=self._edit_status)
        self._reactions = Reactions(channel=self._channel_id, react=self._react)
        self._stream = TelegramStreamTracker(
            send=self._send_stream_message,
            edit=self._edit_stream_message,
            split=lambda text, max_len: self._split_message(text, max_len=max_len),
            channel=self._channel_id,
        )
        self._typing = TelegramTypingTracker(
            send_typing=self._send_typing,
            channel=self._channel_id,
        )

    @property
    def channel_type(self) -> str:
        return "telegram"

    @property
    def channel_id(self) -> str:
        return self._channel_id

    async def start(self, bus: MessageBus) -> None:
        if not self._allowlist.ids:
            # The Manager runs any command it is asked to: nobody may reach it unlisted.
            logger.error("%s not started: its sender allowlist is empty", self._channel_id)
            return

        if not _check_telegram_available():
            logger.error(
                "python-telegram-bot not installed; it is a default Looper "
                "dependency, so reinstall Looper (for a checkout: uv sync)"
            )
            return

        if not self._bot_token:
            logger.error("%s not started: no bot token (LOOPER_TELEGRAM_BOT_TOKEN for the built-in row)", self._channel_id)
            return

        from telegram.ext import (
            Application,
            CallbackQueryHandler,
            CommandHandler,
            Defaults,
            MessageHandler,
            TypeHandler,
            filters,
        )
        from telegram import BotCommand, LinkPreviewOptions, Update
        from telegram.request import HTTPXRequest
        from .telegram_request import GatedRequest, TelegramOutboxTransport

        self._bus = bus
        self._running = True

        async def register_commands() -> None:
            try:
                await self._app.bot.set_my_commands([BotCommand(name, desc) for name, desc in bot_commands()])
            except Exception:
                logger.warning("telegram set_my_commands failed", exc_info=True)

        add_secret(self._bot_token)  # python-telegram-bot puts it in every request URL and in the Bot's repr
        try:
            builder = Application.builder().token(self._bot_token)
            # Agent text can carry data an agent read; a link preview makes Telegram's servers fetch its URLs.
            builder.defaults(Defaults(link_preview_options=LinkPreviewOptions(is_disabled=True)))
            # update_id is unique within a bot, not across bots assigned to the same
            # channel row. Rotating one bot's token keeps its numeric identity.
            identity = self._bot_token.partition(":")[0]
            bot_id = identity if identity.isdecimal() else "invalid"
            self._inbox = await TelegramInbox.open(bus.runtime_root / ".local" / "telegram" / self.channel_id / f"{bot_id}.sqlite3")
            inbox = self._inbox

            class PollingRequest(HTTPXRequest):
                async def do_request(self, url: str, **kwargs: Any) -> tuple[int, bytes]:
                    code, payload = await super().do_request(url=url, **kwargs)
                    if code == 200 and url.endswith("/getUpdates"):
                        response = json.loads(payload)
                        if response.get("ok"):
                            await inbox.polling_received(response["result"])
                    return code, payload

            # Own both transports even if Application.initialize fails. Save polling
            # responses before PTB acknowledges them, retaining its network retry loop.
            self._gateway = Gateway(self.channel_id, app_id=f'telegram:{identity}')
            self._channel_outbox = Outbox(
                self.channel_id, TelegramOutboxTransport(lambda: self._app.bot), self._gateway,
                protocol=OutboundProtocol.TELEGRAM, enabled=chat_settings.outbound_enabled)
            self._channel_outbox.startup_gate = self.outbound_gate
            self._requests = (PollingRequest(connection_pool_size=1), GatedRequest(
                self._gateway, enabled=chat_settings.outbound_enabled, startup_gate=self.outbound_gate,
                connection_pool_size=256))
            builder.get_updates_request(self._requests[0])
            builder.request(self._requests[1])
            builder.update_queue(self._inbox)
            builder.concurrent_updates(self._concurrent_updates)
            self._app = builder.build()

            self._app.add_handler(CommandHandler("start", self._durable(self._cmd_start)))
            self._app.add_handler(CommandHandler("status", self._durable(self._cmd_status)))
            self._app.add_handler(CommandHandler("help", self._durable(self._cmd_help)))
            # Only /new itself (also /new@<this bot>): "/new foo" stays an unknown command, as before.
            self._app.add_handler(CommandHandler("new", self._durable(self._cmd_new), has_args=False))
            self._app.add_handler(CommandHandler("stop", self._durable(self._cmd_stop), has_args=False))
            # The gate commands take arguments; the Manager parses and answers them in code, so the text goes as typed.
            self._app.add_handler(CommandHandler("gates", self._durable(self._cmd_gates)))
            self._app.add_handler(CommandHandler("gate", self._durable(self._cmd_gate)))
            self._app.add_handler(CommandHandler("profile", self._durable(self._cmd_profile)))
            # "/todo 知道了 <分类>" and "/todo 撤销" take arguments; _cmd_todo drops any other "/todo ...".
            self._app.add_handler(CommandHandler("todo", self._durable(self._cmd_todo)))
            self._app.add_handler(
                MessageHandler(filters.TEXT & ~filters.COMMAND, self._durable(self._on_message))
            )
            self._app.add_handler(CallbackQueryHandler(self._durable(self._on_button)))
            # The first matching handler wins in this group. Unhandled updates still
            # need retiring from the durable inbox (photos, unknown commands, etc.).
            self._app.add_handler(TypeHandler(Update, self._durable(self._ignore_update)))

            self._outbound_task = asyncio.create_task(self._outbound_loop())

            await self._app.initialize()
            await self._channel_outbox.start_if_needed()
            await self._inbox.polling_started(int(datetime.now(timezone.utc).timestamp()))
            await self._inbox.replay(self._app.bot)
            defer_commands = self.outbound_gate is not None and not self.outbound_gate.is_open
            if not defer_commands:
                await register_commands()
            await self._app.start()
            await self._app.updater.start_polling(drop_pending_updates=False)  # type: ignore[union-attr]
            if defer_commands:
                self._app.create_task(register_commands(), name=f"{self.channel_id}.set_commands")
        except BaseException:
            await self.stop()
            raise
        logger.info("telegram channel adapter started")

    def prepare_stop(self) -> None:
        self._queue_stop_boundary()
        if self._inbox is not None and self._stop_boundary is not None:
            # The signal hook must not release the agent drain before commit.
            self._inbox.flush()

    def _queue_stop_boundary(self) -> None:
        if self._inbox is not None and self._app is not None and self._stop_boundary is None:
            updater = self._app.updater
            if updater is not None and updater.running:
                try:
                    self._stop_boundary = self._inbox.polling_stopped(int(datetime.now(timezone.utc).timestamp()))
                except Exception:
                    logger.warning("%s: telegram polling stop boundary could not be saved",
                                   self._channel_id, exc_info=True)

    async def stop(self) -> None:
        self._queue_stop_boundary()
        if self._stop_boundary is not None:
            try:
                await self._stop_boundary
            except Exception:
                logger.warning("%s: telegram polling stop boundary could not be saved", self._channel_id, exc_info=True)
        self._running = False

        async def cleanup(stage: str, action: Callable[[], Awaitable[Any]]) -> None:
            try:
                await action()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.warning("%s: telegram %s cleanup failed", self._channel_id, stage, exc_info=True)

        if self._outbound_task:
            task = self._outbound_task
            await cancel_tasks([task])
            if not task.cancelled() and (error := task.exception()) is not None:
                logger.warning("%s: telegram outbound cleanup failed", self._channel_id, exc_info=error)
        if self._app:
            updater = self._app.updater
            if updater is not None and updater.running:
                await cleanup("updater.stop", updater.stop)
            if self._app.running:
                await cleanup("stop", self._app.stop)
        # Application.stop drains received updates, whose handlers can still add reactions/typing.
        if getattr(self, "_stream", None) is not None:
            await cleanup("stream", self._stream.stop)
        if getattr(self, "_typing", None) is not None:
            await cleanup("typing", self._typing.stop)
        if getattr(self, "_status", None) is not None:
            await cleanup("status", self._status.stop)
        if getattr(self, "_bg_tasks", None):
            await cleanup("background", self._stop_background_tasks)
        await cleanup("reactions", self._reactions.stop)
        if self._channel_outbox is not None:
            await cleanup("outbox", self._channel_outbox.stop)
        if self._gateway is not None:
            await cleanup("gateway", self._gateway.stop)
        self._channel_outbox = None
        self._gateway = None
        if self._app:
            await cleanup("shutdown", self._app.shutdown)
        for request in self._requests:
            await cleanup("request.shutdown", request.shutdown)
        self._app = None
        self._requests = ()
        self._outbound_task = None
        if self._inbox is not None:
            await self._inbox.close()
            self._inbox = None
        self._stop_boundary = None
        self._bus = None
        logger.info("telegram channel adapter stopped")

    async def notify(self, chat: str, text: str, *, idempotency_key: str | None = None) -> DeliveryReceipt:
        """Send ``text`` as plain text to Telegram chat ``chat`` (a user's private chat has the user's id)."""
        if self._app is None:
            return DeliveryReceipt(channel="telegram", success=False, error="the Telegram bot is not started",
                                   outcome=PostOutcome.REJECTED)
        text = self._redact(text)
        if chat_settings.outbound_enabled():
            receipt = await self._outbox_messages(chat, text, key=idempotency_key, source=OutboxSource.NOTIFY)
            return self._delivery_receipt(receipt)
        sent_id: str | None = None
        try:
            for chunk in self._outbound_chunks(text, idempotency_key):
                msg = await self._app.bot.send_message(chat_id=int(chat), text=chunk)
                sent_id = str(msg.message_id)
            return DeliveryReceipt(channel="telegram", success=True, external_id=sent_id)
        except Exception as exc:
            logger.warning("telegram notification to %s failed: %s", chat, exc)
            # A later part failing after an earlier one left is not a refusal: that message may be in the chat.
            outcome = PostOutcome.UNKNOWN if sent_id is not None else _post_outcome(exc)
            return DeliveryReceipt(channel="telegram", success=False, error=redact(str(exc)),
                                   external_id=sent_id, outcome=outcome)

    async def post(self, target: NotifyTarget, text: str, *, reply_to: str | None = None,
                   idempotency_key: str | None = None) -> PostReceipt:
        """Send ``text`` as plain text to the Telegram chat ``target.id``, in messages of at most 4,000 characters,
        the first a reply to the message ``reply_to`` when given (sent on its own when that message is gone). The
        ids of the messages sent are kept when a later one fails, so replies to them still route. Telegram has no
        idempotency key: a post retried after a lost answer may be sent twice."""
        if self._app is None:
            return PostReceipt(False, error="the Telegram bot is not started", outcome=PostOutcome.REJECTED)
        try:
            chat = int(target.id)
        except ValueError:
            return PostReceipt(False, error=f"not a Telegram chat id: {target.id!r}", outcome=PostOutcome.REJECTED)
        try:
            reply = int(reply_to) if reply_to else None
        except ValueError:
            return PostReceipt(False, error=f"not a Telegram message id: {reply_to!r}", outcome=PostOutcome.REJECTED)
        sent: list[str] = []
        text = self._redact(text)
        from .outbound import SupersededDelivery, body_post_retry, durable_post, superseded_receipt

        retry_rejected = True if durable_post.get() else body_post_retry.get()
        if retry_rejected is not None and self._channel_outbox is None:
            return PostReceipt(False, outcome=PostOutcome.REJECTED, error="body outbox unavailable")
        if retry_rejected is not None or chat_settings.outbound_enabled():
            return await self._outbox_messages(str(chat), text, key=idempotency_key,
                                               reply_to=reply, source=OutboxSource.POST,
                                               retry_rejected=retry_rejected)
        try:
            for chunk in self._outbound_chunks(text, idempotency_key):
                extra = ({"reply_to_message_id": reply, "allow_sending_without_reply": True}
                         if reply is not None and not sent else {})
                message = await self._app.bot.send_message(chat_id=chat, text=chunk, **extra)
                sent.append(str(message.message_id))
        except SupersededDelivery:
            return superseded_receipt()
        except Exception as exc:
            error = redact(str(exc))
            logger.warning("telegram: a post to %s failed (%d of its messages sent): %s", target.id, len(sent),
                           type(exc).__name__)
            return PostReceipt(False, external_ids=tuple(sent), error=error, outcome=_post_outcome(exc))
        return PostReceipt(True, external_ids=tuple(sent))

    async def post_card(self, target: NotifyTarget, card: Any, *, reply_to: str | None = None,
                        idempotency_key: str | None = None) -> PostReceipt:
        return await self._post_card(target, card, reply_to=reply_to, idempotency_key=idempotency_key)

    async def _post_card(self, target: NotifyTarget, card: Any, *, reply_to: str | None = None,
                         idempotency_key: str | None = None, answer_outbox: bool | None = None) -> PostReceipt:
        """Send ``card`` as one plain-text message with its buttons as an inline keyboard, else like ``post``."""
        if self._app is None:
            return PostReceipt(False, error="the Telegram bot is not started", outcome=PostOutcome.REJECTED)
        try:
            chat, reply = int(target.id), int(reply_to) if reply_to else None
        except ValueError:
            return PostReceipt(False, error="invalid Telegram chat or message id", outcome=PostOutcome.REJECTED)
        extra = {"reply_to_message_id": reply, "allow_sending_without_reply": True} if reply is not None else {}
        tracked = current_direct_reply()
        use_outbox = chat_settings.outbound_enabled() if answer_outbox is None else answer_outbox
        if use_outbox:
            assert self._channel_outbox is not None
            key = idempotency_key or str(uuid4())
            body = dict(chat_id=chat, text=self._redact(card.text)[:4000], **extra)
            markup = card_actions.telegram_markup(card)
            if markup is not None:
                body['reply_markup'] = markup.to_dict()
            receipt = await self._channel_outbox.send('send', str(chat), body, None, key, OutboxSource.POST,
                                                       wait_for_terminal=answer_outbox is True)
            if answer_outbox is None and receipt.result == PostOutcome.REJECTED and markup is not None:
                body.pop('reply_markup')
                receipt = await self._channel_outbox.send('send', str(chat), body, None, key, OutboxSource.POST,
                                                         replace_rejected=True)
            if receipt.success and receipt.external_ids:
                if tracked is not None:
                    progress, part = tracked
                    progress.sent(part)
                await card_actions.bind(card, receipt.external_ids[0], str(chat))
            return receipt
        try:
            send = self._app.bot.send_message(chat_id=chat, text=self._redact(card.text)[:4000],
                                               reply_markup=card_actions.telegram_markup(card), **extra)
            if tracked is None:
                message = await send
            else:
                progress, part = tracked
                with progress.accepting(part):
                    message = await await_accepted(send, lambda: progress.sent(part))
        except Exception as exc:
            logger.warning("telegram: a card post to %s failed: %s", target.id, type(exc).__name__)
            return PostReceipt(False, error=redact(str(exc)), outcome=_post_outcome(exc))
        # The chat as the platform answered it, like the message id.
        await card_actions.bind(card, str(message.message_id), str(getattr(message, "chat_id", None) or chat))
        return PostReceipt(True, external_ids=(str(message.message_id),))

    async def edit_card(self, target: NotifyTarget, external_id: str, card: Any) -> PostReceipt:
        """Update a card's text and keyboard, explicitly clearing the keyboard once it is settled."""
        if self._app is None:
            return PostReceipt(False, error="the Telegram bot is not started", outcome=PostOutcome.REJECTED)
        try:
            chat, message_id = int(target.id), int(external_id)
        except ValueError:
            return PostReceipt(False, error="invalid Telegram chat or message id", outcome=PostOutcome.REJECTED)
        try:
            await self._app.bot.edit_message_text(chat_id=chat, message_id=message_id, text=self._redact(card.text)[:4000],
                                                  reply_markup=card_actions.telegram_markup(card))
        except Exception as exc:
            return PostReceipt(False, error=redact(str(exc)), outcome=_post_outcome(exc))
        return PostReceipt(True, external_ids=(external_id,))

    async def edit(self, target: NotifyTarget, external_id: str, text: str) -> PostReceipt:
        if self._app is None:
            return PostReceipt(False, error="the Telegram bot is not started", outcome=PostOutcome.REJECTED)
        try:
            chat, message_id = int(target.id), int(external_id)
        except ValueError:
            return PostReceipt(False, error="invalid Telegram chat or message id", outcome=PostOutcome.REJECTED)
        try:
            await self._app.bot.edit_message_text(chat_id=chat, message_id=message_id, text=self._redact(text))
        except Exception as exc:
            return PostReceipt(False, error=redact(str(exc)), outcome=_post_outcome(exc))
        return PostReceipt(True, external_ids=(external_id,))

    async def send_file(
        self,
        target: NotifyTarget,
        file_path: Path,
        *,
        filename: str,
        caption: str | None = None,
        idempotency_key: str | None = None,
        message_thread_id: int | None = None,
    ) -> FileDeliveryResult:
        """Send a UTF-8 Markdown file via Telegram Bot API ``send_document``."""
        from .telegram_request import classify_write_only

        now_iso = datetime.now(timezone.utc).isoformat()
        byte_size = await file_size_bytes(file_path)
        if self._app is None:
            return FileDeliveryResult(
                status=FileDeliveryStatus.FAILED,
                filename=filename,
                byte_size=byte_size,
                channel_id=self.channel_id,
                error="the Telegram bot is not started",
                operator_note=degradation_note(FileDeliveryStatus.FAILED, filename=filename, channel="telegram"),
                dedupe_key=idempotency_key or "",
                recorded_at=now_iso,
            )
        try:
            chat = int(target.id)
        except ValueError:
            return FileDeliveryResult(
                status=FileDeliveryStatus.FAILED,
                filename=filename,
                byte_size=byte_size,
                channel_id=self.channel_id,
                error=f"not a Telegram chat id: {target.id!r}",
                operator_note=degradation_note(FileDeliveryStatus.FAILED, filename=filename, channel="telegram"),
                dedupe_key=idempotency_key or "",
                recorded_at=now_iso,
            )
        if self.outbound_gate is not None:
            await self.outbound_gate.wait(f"{self.channel_id}.sendDocument")
        kwargs: dict[str, Any] = {"chat_id": chat, "filename": filename}
        if caption:
            kwargs["caption"] = self._redact(caption)[:1024]
        if message_thread_id is not None:
            kwargs["message_thread_id"] = message_thread_id
        try:
            raw = await file_io.read_bytes(file_path, max_bytes=MAX_RESULT_FILE_BYTES)
            with classify_write_only():
                msg = await self._app.bot.send_document(document=io.BytesIO(raw), **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status = classify_telegram_file_error(exc)
            err = str(exc)
            if self._bot_token:
                err = err.replace(self._bot_token, "[redacted]")
            return FileDeliveryResult(
                status=status,
                filename=filename,
                byte_size=byte_size,
                channel_id=self.channel_id,
                error=redact(err),
                operator_note=degradation_note(status, filename=filename, channel="telegram"),
                dedupe_key=idempotency_key or "",
                recorded_at=now_iso,
            )
        return FileDeliveryResult(
            status=FileDeliveryStatus.SENT,
            filename=filename,
            byte_size=byte_size,
            channel_id=self.channel_id,
            external_id=str(msg.message_id) if getattr(msg, "message_id", None) is not None else None,
            dedupe_key=idempotency_key or "",
            recorded_at=now_iso,
        )

    @staticmethod
    def _notice_thread_id(envelope: MessageEnvelope) -> int | None:
        route = envelope.metadata.get("reply_route")
        if not isinstance(route, dict):
            return None
        raw = route.get("message_thread_id")
        if raw is None:
            raw = route.get("thread_id")
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.lstrip("-").isdigit():
            return int(raw)
        return None

    async def _send_notice_inline(
        self,
        envelope: MessageEnvelope,
        chat: int,
        text: str,
        *,
        group: bool,
        progress: ReplyProgress,
    ) -> DeliveryReceipt:
        rendered = for_group(text) if group else text
        await store_envelope_body(self.channel_id, envelope, rendered)
        if not group:
            if progress.resumed("notice"):
                return DeliveryReceipt(channel="telegram", success=True)
            with direct_reply(progress, "notice"):
                receipt = await self._send_answer(
                    chat, rendered, message_id=envelope.message_id, source=OutboxSource.NOTICE
                )
            if receipt.success and not receipt.pending:
                progress.sent("notice")
            return receipt
        parts = split_message(rendered)
        receipt = DeliveryReceipt(channel="telegram", success=True)
        for number, part in enumerate(parts):
            key = f"notice:{number}"
            if progress.resumed(key):
                continue
            with direct_reply(progress, key):
                receipt = await self._send_answer(
                    chat, part, message_id=f"{envelope.message_id}:{number}", source=OutboxSource.NOTICE
                )
            if not receipt.success:
                logger.warning(
                    "%s: part %d of %d of a task's end notice to %s failed: %s",
                    self._channel_id, number + 1, len(parts), chat, receipt.error,
                )
                return receipt
            progress.sent(key)
        return receipt

    async def _deliver_notice_with_file(
        self,
        envelope: MessageEnvelope,
        chat: int,
        notice: Notice,
        progress: ReplyProgress,
    ) -> DeliveryReceipt:
        spec = notice.result_file
        assert spec is not None
        plan = await prepare_result_file(
            spec,
            channel_id=self.channel_id,
            chat_id=str(chat),
            channel_type="telegram",
            resumed=progress.resumed("result_file"),
        )
        inline_text = concise_notice_text(notice.text)
        if plan.already_handled:
            return await self._send_notice_inline(
                envelope, chat, inline_text, group=notice.target.group, progress=progress
            )
        if plan.pre_result is not None:
            await record_file_delivery_safe(spec, plan.pre_result)
            inline_with_note = append_note(inline_text, plan.pre_result.operator_note)
            receipt = await self._send_notice_inline(
                envelope, chat, inline_with_note, group=notice.target.group, progress=progress
            )
            if receipt.success and not receipt.pending:
                progress.sent("result_file")
            return receipt

        assert plan.content is not None
        receipt = await self._send_notice_inline(
            envelope, chat, inline_text, group=notice.target.group, progress=progress
        )
        if not receipt.success or receipt.pending:
            return receipt

        thread_id = self._notice_thread_id(envelope)
        with temp_result_file(plan.content, spec.filename) as tmp_path:
            file_result = await self.send_file(
                notice.target,
                tmp_path,
                filename=spec.filename,
                idempotency_key=plan.dedupe_key,
                message_thread_id=thread_id,
            )
        file_result = replace(file_result, sha256=spec.sha256, dedupe_key=plan.dedupe_key)
        await record_file_delivery_safe(spec, file_result)
        if file_result.status is not FileDeliveryStatus.SENT and file_result.operator_note:
            note_text = for_group(file_result.operator_note) if notice.target.group else file_result.operator_note
            try:
                await self._send_answer(
                    chat,
                    note_text,
                    message_id=f"{envelope.message_id}:file-note",
                    source=OutboxSource.NOTICE,
                )
            except Exception:
                logger.warning("%s: failed to send result file degradation note to %s", self.channel_id, chat, exc_info=True)
        progress.sent("result_file")
        return receipt

    def _is_multi_manager_chat(self, chat_id: str | int | None) -> bool:
        if chat_id is None or self._resolve_chat is None:
            return False
        try:
            decision = self._resolve_chat(self.channel_id, str(chat_id))
            return len(decision.pool) > 1 or (decision.global_router and not decision.explicit)
        except Exception:
            return False

    def _reply_attribution(self, chat_id: str | int | None) -> ReplyAttribution:
        if chat_id is None or self._resolve_chat is None:
            return ReplyAttribution.PREFIX
        try:
            return self._resolve_chat(self.channel_id, str(chat_id)).reply_attribution
        except Exception:
            return ReplyAttribution.PREFIX

    async def _multi_manager_name(self, chat_id: str | int | None, manager_id: str) -> str | None:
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
            return await operator_sender_id(self.channel_id)
        except Exception:
            return None

    async def deliver(self, envelope: MessageEnvelope) -> DeliveryReceipt:
        if envelope.message_type is not MessageType.CHAT_NOTICE:
            receipt = await self._deliver(envelope)
            if (receipt.success and receipt.external_id
                    and envelope.source.agent_type == "manager"
                    and envelope.message_type in (MessageType.AGENT_REPLY, MessageType.CLARIFICATION_REQUEST)):
                route = envelope.metadata.get("reply_route")
                chat_raw = (
                    (route.get("chat_id") if isinstance(route, dict) else None)
                    or self._correlation_chat.get(envelope.correlation_id)
                )
                if chat_raw is not None and self._is_multi_manager_chat(chat_raw):
                    recorder = self._route_recorder or record_message_route_safe
                    await recorder(
                        self.channel_id,
                        str(receipt.external_id),
                        str(chat_raw),
                        envelope.source.agent_id,
                        direction="outbound",
                        route_layer="outbound_reply",
                    )
            return receipt

        async def post(notice: MessageEnvelope) -> DeliveryReceipt:
            receipt = await self._deliver(notice)
            if receipt.success and not receipt.pending:
                note = getattr(self._bus, "note_send_returned", None)
                if note is not None:
                    note(notice.message_id)
            return receipt

        return await task_notice_delivery.send(envelope, post)

    async def _deliver(self, envelope: MessageEnvelope) -> DeliveryReceipt:
        """Show a phase on the message's status line, stream live deltas/tools in place, send task progress or a
        task's end notice as a message of its own, or finalize/send the answer to the Telegram user."""
        if envelope.message_type is MessageType.STATUS_UPDATE:
            if is_merged_ack(envelope.payload):
                if (typing := getattr(self, "_typing", None)) is not None:
                    typing.stop_turn(envelope.correlation_id)
                return DeliveryReceipt(channel="telegram", success=True)
            if is_ignored_status_payload(envelope.payload):
                return DeliveryReceipt(channel="telegram", success=True)
        paths = envelope.metadata.get("attachment_paths", [])
        redacted_payload: dict[str, Any] = {}
        for key, value in envelope.payload.items():
            if isinstance(value, str):
                redacted_payload[key] = self._redact(value, paths=paths)
            elif key == "tool_start" and isinstance(value, dict):
                redacted_payload[key] = {
                    k: redact(self._redact(v, paths=paths)) if isinstance(v, str) else v
                    for k, v in value.items()
                }
            else:
                redacted_payload[key] = value
        envelope = replace(envelope, payload=redacted_payload)
        if envelope.message_type is MessageType.CHAT_NOTICE:
            # A task's end, to the chat it recorded, in order behind its progress; sent like an answer.
            try:
                chat = int(envelope.payload.get("chat") or "")
            except ValueError:
                return DeliveryReceipt(channel="telegram", success=False, error="a notice without a Telegram chat id")
            notice = Notice.from_payload(envelope.payload)
            progress = ReplyProgress(self._bus, envelope)
            if notice is not None and notice.result_file is not None:
                return await self._deliver_notice_with_file(envelope, chat, notice, progress)
            await store_envelope_body(self.channel_id, envelope,
                                      for_group(notice.text) if notice is not None and notice.target.group
                                      else str(envelope.payload.get("text") or ""))
            if notice is None or not notice.target.group:
                with direct_reply(progress, "notice"):
                    return await self._send_answer(chat, str(envelope.payload.get("text") or ""),
                                                   message_id=envelope.message_id, source=OutboxSource.NOTICE)
            # A group's notice carries the whole summary: several messages in order. A part that fails ends the
            # notice; the parts before it are not sent again.
            parts = split_message(for_group(notice.text))
            receipt = DeliveryReceipt(channel="telegram", success=True)
            for number, part in enumerate(parts):
                key = f"notice:{number}"
                if progress.resumed(key):
                    continue
                with direct_reply(progress, key):
                    receipt = await self._send_answer(chat, part, message_id=f'{envelope.message_id}:{number}',
                                                      source=OutboxSource.NOTICE)
                if not receipt.success:
                    logger.warning("%s: part %d of %d of a task's end notice to %s failed: %s", self._channel_id,
                                   number + 1, len(parts), chat, receipt.error)
                    return receipt
                progress.sent(key)
            return receipt
        corr_id = envelope.correlation_id
        chat_id = self._correlation_chat.get(corr_id)
        if chat_id is None and envelope.target == self._address:
            # Replayed turns and answers outlive the channel instance that received the question.
            route = envelope.metadata.get("reply_route")
            if isinstance(route, dict) and isinstance(route.get("chat_id"), str):
                try:
                    chat_id = int(route["chat_id"])
                except ValueError:
                    pass
                else:
                    if (envelope.message_type is MessageType.STATUS_UPDATE
                            and status_kind(envelope.payload) is StatusKind.PROGRESS):
                        await store_envelope_body(self.channel_id, envelope, str(envelope.payload["text"]),
                                                  chat=str(chat_id), group=chat_id < 0)
                        return await self._send_answer(chat_id, str(envelope.payload["text"]),
                                                       message_id=envelope.message_id, source=OutboxSource.PROGRESS)
                    self._remember(corr_id, chat_id)
        if chat_id is None:
            return DeliveryReceipt(
                channel="telegram",
                success=False,
                error=f"no chat_id for correlation {corr_id}",
                failure=DeliveryFailure.NO_CHAT,
            )

        if envelope.message_type is MessageType.STATUS_UPDATE:
            stream = getattr(self, "_stream", None)
            if stream is not None and classify_stream_event(envelope.payload) is not None:
                if await self._adopt_status_for_stream(corr_id, chat_id):
                    await stream.handle_status(corr_id, chat_id, envelope.payload)
                return DeliveryReceipt(channel="telegram", success=True)
            match status_kind(envelope.payload):
                case StatusKind.PHASE:
                    if stream is None or not stream.has_active(corr_id):
                        await self._status.update(corr_id, str(chat_id), envelope.payload)
                case StatusKind.PROGRESS:
                    # Task progress leaves the status line alone.
                    if getattr(self, "_status", None) is not None:
                        self._status.note_progress(corr_id)
                    await store_envelope_body(self.channel_id, envelope, str(envelope.payload["text"]),
                                              chat=str(chat_id), group=chat_id < 0)
                    return await self._send_answer(chat_id, str(envelope.payload["text"]),
                                                   message_id=envelope.message_id, source=OutboxSource.PROGRESS)
            return DeliveryReceipt(channel="telegram", success=True)

        is_autonomous = bool(envelope.payload.get("autonomous"))
        if not is_autonomous and (typing := getattr(self, "_typing", None)) is not None:
            typing.stop_turn(corr_id)
        stream = getattr(self, "_stream", None)
        text = self._format_reply(envelope)
        if not text:
            if not is_autonomous and stream is not None and stream.has_active(corr_id):
                await stream.dismiss(corr_id)
            return DeliveryReceipt(channel="telegram", success=True)
        if (envelope.source.agent_type == "manager"
                and envelope.message_type in (MessageType.AGENT_REPLY, MessageType.CLARIFICATION_REQUEST)
                and self._is_multi_manager_chat(chat_id)
                and should_attribute_reply(
                    self._reply_attribution(chat_id),
                    multi_manager=True,
                    route_layer=envelope.metadata.get("route_layer"),
                )):
            manager_name = await self._multi_manager_name(chat_id, envelope.source.agent_id)
            if manager_name:
                text = format_multi_manager_reply(text, manager_name, multi_manager=True)

        text, cards = card_actions.shown(text, envelope.metadata.get("cards"))
        if text:
            await store_envelope_body(self.channel_id, envelope, text, chat=str(chat_id), group=chat_id < 0)
        journal = answer_journal()
        # A direct deliver has no answer journal. Completed parts still stay on the bus until shutdown writes them,
        # so a restart continues at the first part whose send had not returned.
        progress = None if journal is not None else ReplyProgress(self._bus, envelope)
        in_cards = "card_index" in envelope.metadata.get("answer_delivery", {})
        receipt = DeliveryReceipt("telegram", True)
        stream_finalized = False
        if text and not in_cards:
            if (
                not is_autonomous
                and stream is not None
                and stream.has_active(corr_id)
                and (progress is None or not progress.resumed("text"))
            ):
                fallback_receipt: DeliveryReceipt | None = None

                async def _stream_fallback(final_text: str) -> tuple[bool, tuple[str, ...], str | None]:
                    nonlocal fallback_receipt
                    with direct_reply(progress, "text"):
                        fallback_receipt = await self._send_answer(
                            chat_id, final_text, message_id=envelope.message_id, envelope=envelope
                        )
                    mids = (fallback_receipt.external_id,) if fallback_receipt.external_id else ()
                    return fallback_receipt.success, mids, fallback_receipt.error

                outcome = await stream.finalize(corr_id, text, fallback_send=_stream_fallback)
                stream_finalized = outcome.handled
                if fallback_receipt is not None:
                    receipt = fallback_receipt
                else:
                    receipt = DeliveryReceipt(
                        channel="telegram",
                        success=outcome.success,
                        external_id=outcome.message_ids[-1] if outcome.message_ids else None,
                        error=redact(outcome.error) if outcome.error else None,
                    )
                if progress is not None and receipt.success:
                    progress.sent("text")
            elif progress is None or not progress.resumed("text"):
                with direct_reply(progress, "text"):
                    receipt = await self._send_answer(chat_id, text, message_id=envelope.message_id,
                                                     envelope=envelope)
                if progress is not None and receipt.success:
                    progress.sent("text")
        elif not is_autonomous and stream is not None and stream.has_active(corr_id):
            await stream.dismiss(corr_id)
        target = NotifyTarget(TargetKind.CHAT, str(chat_id))
        if cards and receipt.success and not receipt.pending and journal is not None:
            async def send_card(card: card_actions.Card, index: int, use_outbox: bool) -> DeliveryReceipt:
                key = derived_key(self.channel_id, f"card:{envelope.message_id}", index)
                sent = await self._post_card(target, card, idempotency_key=key, answer_outbox=use_outbox)
                return self._delivery_receipt(sent)

            async def send_text(text: str, index: int) -> DeliveryReceipt:
                return await self._send_answer(chat_id, text, message_id=f"card-text:{envelope.message_id}:{index}",
                                               envelope=envelope, formatted=False)

            receipt = await deliver_cards(journal, envelope, "telegram", str(chat_id), cards, send_card, send_text,
                                          body=receipt if text else None, enabled=chat_settings.outbound_enabled(),
                                          durable_cards=True)
        elif cards and receipt.success and not receipt.pending:
            assert progress is not None
            for index, card in enumerate(cards):
                part = f"card:{index}"
                if progress.resumed(part):
                    continue
                gated = chat_settings.outbound_enabled()
                with direct_reply(progress, part):
                    stage = progress.card_stage(part)
                    if stage is ReplyPartStage.FALLBACK:
                        progress.set_stage(part, stage)
                        sent = await self._send_answer(chat_id, card.text)
                    elif stage is ReplyPartStage.UNCERTAIN:
                        sent = DeliveryReceipt.uncertain("telegram")
                    else:
                        key = derived_key(self.channel_id, f"card:{envelope.message_id}", index) if gated else None
                        sent = self._delivery_receipt(await self.post_card(target, card, idempotency_key=key))
                        if sent.result is PostOutcome.REJECTED and not sent.pending and not gated:
                            progress.set_stage(part, ReplyPartStage.FALLBACK)
                            sent = await self._send_answer(chat_id, card.text)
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
        if not is_autonomous and not stream_finalized:
            await self._status.finish(corr_id, error=envelope.payload.get("error"),
                                      stopped=envelope.payload.get("outcome") == "stopped",
                                      send_failed=not receipt.success)
        return receipt

    async def _adopt_status_for_stream(self, corr_id: str, chat_id: int) -> bool:
        """Hand an open status bubble over to ``_stream`` so streaming edits a single message in place.

        Returns False when standalone task progress messages already interleaved on ``_status``,
        preserving the dedicated task-progress status line.
        """
        status = getattr(self, "_status", None)
        stream = getattr(self, "_stream", None)
        if status is None or stream is None:
            return True
        if stream.has_active(corr_id):
            return True
        open_lines = getattr(status, "_open", None)
        if not isinstance(open_lines, dict):
            return True
        line = open_lines.get(corr_id)
        if line is None:
            return True
        if getattr(line, "has_progress", False):
            return False
        if getattr(line, "broken", False) or getattr(line, "done", False):
            return True
        mid = getattr(line, "message_id", None)
        if mid is None:
            return True
        open_lines.pop(corr_id, None)
        finished = getattr(status, "_finished", None)
        if isinstance(finished, OrderedDict):
            finished[corr_id] = None
            finished.move_to_end(corr_id)
            while len(finished) > FINISHED_MAX:
                finished.popitem(last=False)
        elif isinstance(finished, dict):
            finished[corr_id] = None
            while len(finished) > FINISHED_MAX:
                del finished[next(iter(finished))]
        close_fn = getattr(status, "_close", None)
        if callable(close_fn):
            close_fn(line)
        trailing = getattr(line, "trailing", None)
        if trailing is not None and not trailing.done():
            await asyncio.gather(trailing, return_exceptions=True)
        stream.adopt_message(corr_id, chat_id, str(mid), shown_text=getattr(line, "shown", None))
        return True

    async def _send_stream_message(
        self,
        chat_id: int,
        text: str,
        formatted: bool,
        reply_to_message_id: int | None,
    ) -> str | None:
        import telegram
        from .telegram_request import classify_write_only

        if self._app is None:
            return None
        kwargs: dict[str, Any] = {}
        if formatted:
            kwargs["parse_mode"] = telegram.constants.ParseMode.MARKDOWN_V2
        if reply_to_message_id is not None:
            kwargs["reply_to_message_id"] = reply_to_message_id
            kwargs["allow_sending_without_reply"] = True
        with classify_write_only():
            msg = await self._app.bot.send_message(chat_id=chat_id, text=self._redact(text), **kwargs)
        return str(msg.message_id) if getattr(msg, "message_id", None) is not None else None

    async def _edit_stream_message(
        self,
        chat_id: int,
        message_id: str,
        text: str,
        formatted: bool,
    ) -> None:
        import telegram
        from .telegram_request import classify_write_only

        if self._app is None:
            return
        kwargs: dict[str, Any] = {}
        if formatted:
            kwargs["parse_mode"] = telegram.constants.ParseMode.MARKDOWN_V2
        with classify_write_only():
            await self._app.bot.edit_message_text(
                chat_id=chat_id,
                message_id=int(message_id),
                text=self._redact(text),
                **kwargs,
            )

    async def _send_typing(self, chat_id: int) -> None:
        app = self._app
        if app is None:
            return
        bot = getattr(app, "bot", None)
        send_action = getattr(bot, "send_chat_action", None)
        if send_action is None:
            return
        await send_action(chat_id=chat_id, action="typing")

    def _spawn_background(self, coro: Awaitable[Any], *, label: str) -> asyncio.Task[Any]:
        async def _run() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("%s: background %s failed", self._channel_id, label, exc_info=True)

        task = asyncio.create_task(_run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    @staticmethod
    async def _await_bookkeeping(tasks: Sequence[asyncio.Task[Any]]) -> None:
        if not tasks:
            return
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            await cancel_tasks(list(tasks))
            raise

    async def _stop_background_tasks(self) -> None:
        tasks = list(self._bg_tasks)
        self._bg_tasks.clear()
        if tasks:
            await cancel_tasks(tasks)

    async def _send_status(self, chat_id: str, text: str) -> str | None:
        if self._app is None:
            return None
        if chat_settings.outbound_enabled():
            receipt = await self._outbox_messages(chat_id, self._redact(text), source=OutboxSource.PROGRESS)
            if not receipt.success:
                raise RuntimeError(receipt.error or 'Telegram status delivery failed')
            return receipt.external_ids[-1] if receipt.external_ids else None
        message = await self._app.bot.send_message(chat_id=int(chat_id), text=self._redact(text))
        return str(message.message_id)

    async def _edit_status(self, chat_id: str, message_id: str, text: str) -> None:
        await self._app.bot.edit_message_text(chat_id=int(chat_id), message_id=int(message_id), text=self._redact(text))

    async def _react(self, chat_id: str, message_id: str) -> None:
        if self._app is None:
            return
        cid = int(chat_id)
        try:
            await self._app.bot.set_message_reaction(chat_id=cid, message_id=int(message_id), reaction="👀")
        except Exception as exc:
            if cid < 0 and _is_reaction_permission_error(exc):
                logger.debug("%s: group reaction ignored in chat %s: %s", self._channel_id, chat_id, exc)
                return
            raise

    async def _turned_off(self, chat_id: int, route: RouteDecision, text: str) -> bool:
        """Refuse an unavailable destination, while allowing fleet stop to reach its older turns."""
        if route.manager_id == "manager" and not route.explicit:
            return False
        try:
            running = self._manager_running(route.manager_id) if self._manager_running is not None else not route.explicit
            if running:
                return False
        except Exception:
            logger.warning("%s: cannot tell whether %s is running", self._channel_id, route.manager_id, exc_info=True)
            if not route.explicit:
                return False
        from ..tiers.manager import TURNED_OFF_REPLY

        reply = TURNED_OFF_REPLY
        if text.strip().lower() == "/stop" and self._stop_chat is not None:
            from ..managers import chat_stop_reply

            reply = chat_stop_reply(await self._stop_chat(self.channel_id, str(chat_id), via="telegram"))
        receipt = await self._send_answer(chat_id, reply)
        if not receipt.success:
            logger.warning("%s: could not tell chat %s that %s is unavailable", self._channel_id, chat_id,
                           route.manager_id)
        log_route(logger, self.channel_id, str(chat_id), route, reason="disabled_target",
                  outcome="answered" if receipt.success else "answer_failed")
        return True

    @staticmethod
    def _delivery_receipt(receipt: PostReceipt) -> DeliveryReceipt:
        # A failure that names nothing is unknown (it may have been queued). Any id already kept means a part left.
        outcome = None
        if not receipt.success:
            outcome = PostOutcome.UNKNOWN if receipt.external_ids else receipt.result
        return DeliveryReceipt(channel='telegram', success=receipt.success,
                               external_id=receipt.external_ids[-1] if receipt.external_ids else None,
                               error=redact(receipt.error) if receipt.error else None,
                               outcome=outcome, pending=receipt.pending)

    async def _outbox_messages(self, chat: str, text: str, *, key: str | None = None,
                               message_id: str | None = None, reply_to: int | None = None,
                               source: OutboxSource, formatted: bool = False,
                               wait_for_terminal: bool = False, retry_rejected: bool | None = None) -> PostReceipt:
        from telegram.constants import ParseMode

        assert self._channel_outbox is not None
        try:
            chat_id = int(chat)
        except ValueError:
            return PostReceipt(False, error=f'not a Telegram chat id: {chat!r}', outcome=PostOutcome.REJECTED)
        seed = message_id or key or str(uuid4())
        sent: list[str] = []
        for i, chunk in enumerate(self._outbound_chunks(text, key)):
            part_key = key if key is not None and i == 0 else derived_key(self.channel_id, seed, i)
            body: dict[str, Any] = {'chat_id': chat_id, 'text': chunk}
            if formatted:
                body['parse_mode'] = ParseMode.MARKDOWN_V2
            if reply_to is not None and i == 0:
                body.update(reply_to_message_id=reply_to, allow_sending_without_reply=True)
            opts: dict[str, Any] = {}
            if wait_for_terminal:
                opts["wait_for_terminal"] = True
                body["answer_preview"] = first_line(text)
            if retry_rejected is not None:
                opts.update(require_persistence=True, retry_rejected=retry_rejected)
            if source == OutboxSource.NOTICE:
                opts["reopen_transient"] = True
            receipt = await self._channel_outbox.send('send', chat, body, None, part_key, source, **opts)
            if formatted and receipt.success and receipt.plain_text:
                formatted = False
            elif formatted and receipt.result == PostOutcome.REJECTED:
                body.pop('parse_mode')
                formatted = False  # nor the rest: half of a message rendered as Markdown could hide what it quotes
                receipt = await self._channel_outbox.send('send', chat, body, None, part_key, source,
                                                         replace_rejected=True, **opts)
            sent.extend(receipt.external_ids)
            if not receipt.success:
                # Any part already handed over may be in the chat, so the whole message is not asked again.
                outcome = (PostOutcome.UNKNOWN if sent and receipt.result is not PostOutcome.SUPERSEDED
                           else receipt.outcome)
                return replace(receipt, external_ids=tuple(sent),
                               error=redact(receipt.error or 'delivery failed'), outcome=outcome)
        return PostReceipt(True, external_ids=tuple(sent))

    async def _send_tracked(self, chat_id: int, text: str, progress: ReplyProgress, part: str, *,
                            formatted: bool = True) -> DeliveryReceipt:
        """Send each chunk once, keeping per-chunk flight state so an interrupted or unknown chunk is never replayed."""
        import telegram
        from .telegram_request import classify_write_only

        use_markdown = formatted
        external_id: str | None = None
        sent_any = False
        for index, chunk in enumerate(self._split_message(text, max_len=4000)):
            key = f"{part}:{index}"
            if progress.resumed(key):
                sent_any = True
                continue
            if self.outbound_gate is not None:
                await self.outbound_gate.wait(f"{self.channel_id}.sendMessage")
            if not progress.begin_part(key):
                return DeliveryReceipt.uncertain("telegram")
            while True:
                kwargs: dict[str, Any] = {"parse_mode": telegram.constants.ParseMode.MARKDOWN_V2} if use_markdown else {}
                try:
                    with classify_write_only(), progress.accepting(key):
                        message = await await_accepted(
                            self._app.bot.send_message(chat_id=chat_id, text=chunk, **kwargs),
                            lambda key=key: progress.sent(key),
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    outcome = _post_outcome(exc)
                    if use_markdown and outcome is PostOutcome.REJECTED:
                        use_markdown = False
                        continue
                    progress.finish_part(key, outcome)
                    if outcome is PostOutcome.UNKNOWN:
                        logger.warning("telegram delivery outcome unknown: %s", exc)
                        return DeliveryReceipt.uncertain("telegram", error=redact(str(exc)), external_id=external_id)
                    logger.warning("telegram delivery failed: %s", exc)
                    return DeliveryReceipt(
                        channel="telegram",
                        success=False,
                        external_id=external_id,
                        error=redact(str(exc)),
                        outcome=PostOutcome.UNKNOWN if sent_any else outcome,
                    )
                progress.sent(key)
                external_id = str(message.message_id)
                sent_any = True
                break
        return DeliveryReceipt(channel="telegram", success=True, external_id=external_id)

    async def _send_answer(self, chat_id: int, text: str, *, message_id: str | None = None,
                           source: OutboxSource = OutboxSource.ANSWER,
                           envelope: MessageEnvelope | None = None, formatted: bool = True) -> DeliveryReceipt:
        """Send ``text`` as Markdown, or as plain text when Telegram cannot parse it."""
        import telegram
        from .telegram_request import classify_write_only

        tracked = current_direct_reply()
        reply_progress = tracked[0] if tracked is not None else None
        reply_name = tracked[1] if tracked is not None else "text"
        text = self._redact(text)
        use_outbox = chat_settings.outbound_enabled()
        journal = answer_journal() if envelope is not None else None
        if journal is not None:
            use_outbox = await answer_uses_outbox(journal, envelope, use_outbox)
        if reply_progress is not None and journal is None:
            if (not use_outbox or reply_progress.stage(reply_name) is ReplyPartStage.FALLBACK
                    or reply_progress.resumed(f"{reply_name}:0")):
                return await self._send_tracked(chat_id, text, reply_progress, reply_name, formatted=formatted)
        if use_outbox:
            async def send():
                return self._delivery_receipt(await self._outbox_messages(
                    str(chat_id), text, message_id=message_id, source=source, formatted=formatted,
                    wait_for_terminal=journal is not None))

            return await outbox_answer(journal, envelope, "telegram", send) if journal is not None else await send()
        if journal is not None:
            if self.outbound_gate is not None:
                await self.outbound_gate.wait(f"{self.channel_id}.sendMessage")
            answer = DirectAnswer(journal, envelope, "telegram", str(chat_id), text)
            receipt = DeliveryReceipt("telegram", True)
            chunks = self._split_message(text, max_len=4000)
            last_part = len(chunks) - 1
            has_cards = bool(envelope.metadata.get("cards")) if envelope is not None else False
            for part, chunk in enumerate(chunks):
                async def send(formatted: bool, _chunk: str = chunk) -> str:
                    options = {"parse_mode": telegram.constants.ParseMode.MARKDOWN_V2} if formatted else {}
                    with classify_write_only():
                        message = await self._app.bot.send_message(chat_id=chat_id, text=_chunk, **options)
                    return str(message.message_id)

                receipt = await answer.send_part(
                    part,
                    send,
                    formatted=formatted,
                    checkpoint_success=(part < last_part) or has_cards,
                )
                if not receipt.success or receipt.pending:
                    break
            return await answer.complete(receipt)
        bot = self._app.bot
        use_markdown = formatted
        external_id: str | None = None
        for chunk in self._split_message(text, max_len=4000):
            while True:
                kwargs: dict[str, Any] = {"parse_mode": telegram.constants.ParseMode.MARKDOWN_V2} if use_markdown else {}
                try:
                    with classify_write_only():
                        msg = await bot.send_message(chat_id=chat_id, text=chunk, **kwargs)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    outcome = _post_outcome(exc)
                    if use_markdown and outcome is PostOutcome.REJECTED:
                        use_markdown = False
                        continue
                    logger.warning("telegram delivery failed: %s", exc)
                    return DeliveryReceipt(
                        channel="telegram",
                        success=False,
                        external_id=external_id,
                        error=redact(str(exc)),
                        outcome=PostOutcome.UNKNOWN if external_id is not None else outcome,
                    )
                external_id = str(msg.message_id)
                break
        return DeliveryReceipt(
            channel="telegram",
            success=True,
            external_id=external_id,
        )

    def _redact(self, text: str, *, paths: Sequence[str] = ()) -> str:
        return chat_attachments.redact(text, self._bus.runtime_root, paths=paths) if self._bus else text

    def healthcheck(self) -> dict[str, Any]:
        return {
            "channel": "telegram",
            "healthy": self._running and self._app is not None,
            "active_conversations": len(self._correlation_chat),
        }

    def _remember(self, correlation_id: str, chat_id: int) -> None:
        """Map a correlation to its chat for reply routing, bounded to the newest ``_CORRELATION_MAX``."""
        self._correlation_chat[correlation_id] = chat_id
        while len(self._correlation_chat) > _CORRELATION_MAX:
            self._correlation_chat.popitem(last=False)

    def _admits(self, update: Any, chat_senders: frozenset[str] = frozenset()) -> bool:
        """Whether the update's sender is on the allowlist; anyone else is logged and gets no reply."""
        user = getattr(update, "effective_user", None)
        return self._allowlist.admits(getattr(user, "id", None), chat_senders=chat_senders)

    def _acknowledge(self, update: Any) -> None:
        """React to an admitted message the Manager gets (private DM or group), in the background."""
        chat = update.effective_chat
        chat_type = getattr(chat, "type", None)
        if chat_type in ("private", "group", "supergroup") and update.message is not None:
            self._reactions.add(str(chat.id), str(update.message.message_id))

    # --- Telegram handlers ---

    async def _ignore_update(self, update: Any, context: Any) -> None:
        pass

    def _durable(self, callback: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
        async def handle(update: Any, context: Any) -> None:
            assert self._inbox is not None
            try:
                if hasattr(self._inbox, "inspect_update"):
                    already_processed, age_at_stop = await self._inbox.inspect_update(update.update_id)
                else:
                    already_processed = await self._inbox.processed(update.update_id)
                    age_at_stop = None if already_processed else await self._inbox.age_at_stop(update.update_id)
                if already_processed:
                    logger.info("%s: duplicate Telegram update_id=%s ignored", self.channel_id, update.update_id)
                    return
                message = update.effective_message
                # A button's press is as old as the card it is on; the card's own expiry bounds it.
                date = getattr(message, "date", None) if getattr(update, "callback_query", None) is None else None
                age = (datetime.now(timezone.utc) - date).total_seconds() if date is not None else 0
                if age_at_stop is not None:
                    age = age_at_stop
                if age > self._backlog_max_age_seconds:
                    logger.warning("%s: stale Telegram update_id=%s age_seconds=%.0f backlog_max_age_seconds=%s ignored",
                                   self.channel_id, update.update_id, age, self._backlog_max_age_seconds)
                else:
                    for attempt in range(3):
                        try:
                            await callback(update, context)
                        except Exception:
                            if (attempt < 2 and update.update_id not in self._reached_publish and self._running):
                                await asyncio.sleep(attempt + 1)
                                if self._running:
                                    continue
                            logger.exception("%s: Telegram update_id=%s handler failed", self.channel_id, update.update_id)
                            raise
                        break
                await self._inbox.finish(update.update_id)
            finally:
                self._reached_publish.discard(update.update_id)
        return handle

    def _is_group_mention(self, update: Any, text: str) -> bool:
        """Whether a Telegram group message explicitly addresses this bot (@mention, command, or reply to bot)."""
        message = getattr(update, "message", None)
        bot = getattr(self._app, "bot", None) if self._app is not None else None
        bot_username = (getattr(bot, "username", None) or "").lstrip("@").lower()
        bot_id = getattr(bot, "id", None)
        if message is not None:
            replied = getattr(message, "reply_to_message", None)
            replied_user = getattr(replied, "from_user", None) if replied is not None else None
            if bot_id is not None and getattr(replied_user, "id", None) == bot_id:
                return True
            entities = getattr(message, "entities", None) or ()
            for entity in entities:
                etype = getattr(entity, "type", "")
                offset = getattr(entity, "offset", 0)
                length = getattr(entity, "length", 0)
                if etype == "mention" and bot_username:
                    mention_text = text[offset:offset + length].lstrip("@").lower()
                    if mention_text == bot_username:
                        return True
                elif etype == "bot_command":
                    cmd_text = text[offset:offset + length]
                    if "@" not in cmd_text:
                        return True
                    _, _, target = cmd_text.partition("@")
                    if bot_username and target.lower() == bot_username:
                        return True
        if bot_username and f"@{bot_username}" in text.lower():
            return True
        return False

    async def _admitted(self, update: Any, *, text_required: bool = False) -> RouteDecision | None:
        chat_id = update.effective_chat.id
        route = (self._resolve_chat(self.channel_id, str(chat_id)) if self._resolve_chat is not None
                 else RouteDecision(RouteAction.ADMIT, self._manager_id))
        if route.global_router and not route.explicit and route.admission_sender_policy is AdmissionSenderPolicy.OPERATOR_ONLY:
            operator_id = await self._load_operator_id()
            user = getattr(update, "effective_user", None)
            is_bot = getattr(user, "is_bot", False) is True
            uid = str(user.id) if user is not None else None
            if is_bot or not is_operator_sender(uid, operator_id):
                return None
        elif not self._admits(update, route.senders):
            return None
        if text_required and (not update.message or not update.message.text):
            return None
        if route.action is RouteAction.SILENT:
            if self._resolve_chat is not None:
                await observe_chat(self.channel_id, str(chat_id), suppressed=True)
            log_route(logger, self.channel_id, str(chat_id), route)
            return None
        return route

    async def _cmd_start(self, update: Any, context: Any) -> None:
        route = await self._admitted(update)
        if route is None:
            return
        observe_task = (
            self._spawn_background(
                observe_chat(self.channel_id, str(update.effective_chat.id), suppressed=False),
                label="observe_chat",
            )
            if self._resolve_chat is not None
            else None
        )
        try:
            if route.explicit and await self._turned_off(update.effective_chat.id, route, "/start"):
                return
            log_route(logger, self.channel_id, str(update.effective_chat.id), route)
            text = ("Looper Agent 已就绪。直接发消息给我，或使用:\n"
                "/status — 查看当前任务进度\n"
                "/new — 开始新的 Manager 会话\n"
                "/stop — 停止管家当前的回复\n"
                "/profile — 查看或切换本会话的 Agent Profile\n"
                "/help — 帮助信息"
            )
            await self._command_reply(update, text)
        finally:
            if observe_task is not None:
                await self._await_bookkeeping([observe_task])

    async def _cmd_status(self, update: Any, context: Any) -> None:
        """``/status`` is the typed command while the status card is on; off, it is still the progress question."""
        from .. import status_card

        try:
            on = status_card.enabled()
        except Exception:
            logger.warning("%s: cannot read whether /status is on; forwarded as before", self._channel_id,
                           exc_info=True)
            on = False
        if on:
            await self._forward_command(update)
            return
        await self._forward(update, "当前任务进度怎么样？", status=True)

    async def _cmd_help(self, update: Any, context: Any) -> None:
        route = await self._admitted(update)
        if route is None:
            return
        observe_task = (
            self._spawn_background(
                observe_chat(self.channel_id, str(update.effective_chat.id), suppressed=False),
                label="observe_chat",
            )
            if self._resolve_chat is not None
            else None
        )
        try:
            if route.explicit and await self._turned_off(update.effective_chat.id, route, "/help"):
                return
            log_route(logger, self.channel_id, str(update.effective_chat.id), route)
            await self._command_reply(update, chat_commands.help_text())
        finally:
            if observe_task is not None:
                await self._await_bookkeeping([observe_task])

    async def _command_reply(self, update: Any, text: str) -> None:
        if chat_settings.outbound_enabled():
            receipt = await self._outbox_messages(
                str(update.effective_chat.id), text, reply_to=update.message.message_id,
                message_id=f'command:{update.update_id}', source=OutboxSource.ANSWER)
            if not receipt.success:
                raise RuntimeError(receipt.error or 'Telegram command reply failed')
            return
        await update.message.reply_text(text)

    async def _cmd_new(self, update: Any, context: Any) -> None:
        """/new goes to the Manager as the text ``/new``, which it answers itself by starting a new session."""
        await self._forward(update, "/new")

    async def _cmd_stop(self, update: Any, context: Any) -> None:
        """/stop goes to the selected Manager as text, which it answers itself, outside its queue."""
        await self._forward(update, "/stop")

    async def _cmd_gates(self, update: Any, context: Any) -> None:
        """/gates goes to the Manager as typed; it lists the gates and answers itself."""
        await self._forward_command(update)

    async def _cmd_gate(self, update: Any, context: Any) -> None:
        """/gate N <answer> and /gate N end go to the Manager as typed, which answers them itself."""
        await self._forward_command(update)

    async def _forward_command(self, update: Any) -> None:
        await self._forward(update, None)

    async def _cmd_profile(self, update: Any, context: Any) -> None:
        """/profile [choice] goes to the Manager as text, which it answers itself; ``CommandHandler`` has already
        dropped any ``@<bot>`` suffix, so the text is rebuilt from the parsed arguments."""
        args = getattr(context, "args", None) or []
        await self._forward(update, "/profile" + (" " + " ".join(args) if args else ""))

    async def _on_button(self, update: Any, context: Any) -> None:
        """A press of a card's button (``card_actions.respond``): a toast, and the card as it is now; a card whose
        action ends later is edited then. Only a sender this bot admits in that chat may press. While card buttons
        are off the press is left unanswered, as before cards."""
        started = asyncio.get_running_loop().time()
        try:
            if not await asyncio.wait_for(card_actions.enabled(), card_actions.AUTHORIZE_SECONDS):
                return
        except Exception:
            logger.warning("%s: cannot tell whether card buttons are on; a press is not answered", self.channel_id,
                           exc_info=True)
            return
        query = update.callback_query
        chat = getattr(update.effective_chat, "id", None)
        route = (self._resolve_chat(self.channel_id, str(chat)) if self._resolve_chat is not None and chat is not None
                 else None)
        if not self._admits(update, route.senders if route is not None else frozenset()):
            logger.info("%s: a card press by an unlisted sender was refused", self.channel_id)
            await self._answer_press(query, card_actions.Answer(card_actions.NOT_ALLOWED["confirmation"], "error"))
            return
        message = getattr(query, "message", None)

        async def update_card(card: card_actions.Card) -> None:
            if message is not None and chat is not None:
                await self._app.bot.edit_message_text(chat_id=chat, message_id=message.message_id,
                                                      text=self._redact(card.text)[:4000],
                                                      reply_markup=card_actions.telegram_markup(card))

        answer = await card_actions.respond(
            card_actions.Press(self.channel_id, str(update.effective_user.id), str(query.data or ""),
                               chat="" if chat is None else str(chat),
                               message_id=str(message.message_id) if message is not None else ""), update_card,
            started=started)
        await self._answer_press(query, answer)
        if answer.card is not None:
            try:
                await update_card(answer.card)
            except Exception as exc:
                logger.warning("%s: could not edit a card after its press: %s", self.channel_id, type(exc).__name__)
        card_actions.follow(answer, update_card)

    @staticmethod
    async def _answer_press(query: Any, answer: card_actions.Answer) -> None:
        try:
            await query.answer(text=answer.toast[:200])
        except Exception as exc:
            logger.info("telegram: a card press's answer failed: %s", type(exc).__name__)

    async def _cmd_todo(self, update: Any, context: Any) -> None:
        """/todo goes to the Manager as typed while the "needs you" summary is on (``attention``); off, it is dropped
        like any other unknown command."""
        from .. import attention

        try:
            on = await attention.enabled()
        except Exception:
            logger.warning("%s: cannot read whether /todo is on; dropped", self._channel_id, exc_info=True)
            return
        if on and attention.is_command(update.message.text or ""):
            await self._forward_command(update)

    async def _on_message(self, update: Any, context: Any) -> None:
        await self._forward_command(update)

    async def _forward(self, update: Any, text: str | None, *, status: bool = False) -> None:
        """Serialize same-chat ingress under concurrent_updates while letting different chats run in parallel."""
        chat_id = update.effective_chat.id
        chat_locks = getattr(self, "_chat_locks", None)
        if chat_locks is None:
            bookkeeping = await self._forward_locked(update, text, status=status)
        else:
            async with chat_locks.acquire(chat_id):
                bookkeeping = await self._forward_locked(update, text, status=status)
        if bookkeeping:
            await self._await_bookkeeping(bookkeeping)

    async def _forward_locked(
        self, update: Any, text: str | None, *, status: bool = False
    ) -> list[asyncio.Task[Any]]:
        """Pin admission once before observation or any visible side effect."""
        route = await self._admitted(update, text_required=text is None)
        if route is None:
            return []
        text = update.message.text if text is None else text
        assert self._bus is not None
        import uuid as _uuid

        chat_id = update.effective_chat.id
        group = chat_id < 0
        is_bot = getattr(update.effective_user, "is_bot", False) is True
        is_person = (
            not is_bot
            and getattr(update.message, "sender_chat", None) is None
        )
        resolved_pool = None
        resolved_global = None
        loaded_operator_id: str | None = None
        if route.global_router and not route.explicit:
            if group:
                mentioned = self._is_group_mention(update, text)
                if not mentioned:
                    if route.admit_mode is not AdmitMode.AMBIENT or is_bot:
                        if self._resolve_chat is not None:
                            return [self._spawn_background(
                                observe_chat(self.channel_id, str(chat_id), suppressed=False),
                                label="observe_chat",
                            )]
                        return []
                    trigger_kind = TriggerKind.AMBIENT
                else:
                    trigger_kind = TriggerKind.MENTION
            else:
                trigger_kind = TriggerKind.DIRECT
            loaded_operator_id = await self._load_operator_id()
            replied = getattr(update.message, "reply_to_message", None) if update.message is not None else None
            reply_refs = [str(replied.message_id)] if replied is not None else []
            resolved_global = await resolve_global_route(
                channel_id=self.channel_id,
                channel_type="telegram",
                chat_id=str(chat_id),
                text=text,
                sender_id=str(update.effective_user.id) if getattr(update, "effective_user", None) is not None else None,
                group=group,
                trigger_kind=trigger_kind,
                person=is_person,
                reply_refs=reply_refs,
                operator_id=loaded_operator_id,
                default_manager_id=self._manager_id,
                ambient_min_conf=route.ambient_min_conf,
                ambient_rate_limit=route.ambient_rate_limit,
                all_managers_loader=self._all_managers_loader,
                rules_loader=self._routing_rules_loader,
                route_lookup=self._route_lookup,
                gate_lookup=self._gate_lookup,
                manager_running=self._manager_running,
                verdict_runner=self._verdict_runner,
                event_recorder=self._routing_event_recorder,
            )
            if resolved_global.action is RouteOutcomeAction.IGNORE or resolved_global.manager_id is None:
                if self._resolve_chat is not None:
                    return [self._spawn_background(
                        observe_chat(self.channel_id, str(chat_id), suppressed=False),
                        label="observe_chat",
                    )]
                return []
            text = resolved_global.text
            route = replace(route, manager_id=resolved_global.manager_id, route_layer=resolved_global.route_layer)
        elif len(route.pool) > 1:
            loaded_operator_id = await self._load_operator_id()
            replied = getattr(update.message, "reply_to_message", None) if update.message is not None else None
            reply_refs = [str(replied.message_id)] if replied is not None else []
            resolved_pool = await resolve_message_route(
                channel_id=self.channel_id,
                channel_type="telegram",
                chat_id=str(chat_id),
                decision=route,
                text=text,
                sender_id=str(update.effective_user.id) if getattr(update, "effective_user", None) is not None else None,
                group=group,
                person=is_person,
                reply_refs=reply_refs,
                operator_id=loaded_operator_id,
                managers_loader=self._manager_info_loader,
                route_lookup=self._route_lookup,
                gate_lookup=self._gate_lookup,
                manager_running=self._manager_running,
                router_runner=self._router_runner,
            )
            text = resolved_pool.text
            route = replace(route, manager_id=resolved_pool.manager_id, route_layer=resolved_pool.route_layer)

        if await self._turned_off(update.effective_chat.id, route, text):
            if self._resolve_chat is not None:
                return [self._spawn_background(
                    observe_chat(self.channel_id, str(chat_id), suppressed=False),
                    label="observe_chat",
                )]
            return []
        active_route = resolved_global or resolved_pool
        handoff_context: dict[str, Any] | None = None
        if (active_route is not None
                and route.handoff_context_turns > 0
                and active_route.route_layer is not RouteLayer.STOP_ACTIVE):
            latest_lookup = self._latest_route_lookup or latest_chat_route_manager
            try:
                prev_manager_id = await latest_lookup(self.channel_id, str(chat_id))
            except Exception:
                prev_manager_id = None
            if prev_manager_id and prev_manager_id != route.manager_id:
                handoff_context = {
                    "previous_manager_id": prev_manager_id,
                    "turns": route.handoff_context_turns,
                    "bot_manager_id": self._manager_id,
                }
        log_route(logger, self.channel_id, str(update.effective_chat.id), route,
                  via_chat_senders=str(update.effective_user.id) not in self._allowlist.ids,
                  route_layer=active_route.route_layer if active_route is not None else None,
                  pool_size=active_route.pool_size if active_route is not None else None,
                  router_latency_ms=active_route.router_latency_ms if active_route is not None else None)
        has_active_turn = self._typing.has_active_turn(chat_id)
        correlation_id = str(_uuid.uuid4())
        self._remember(correlation_id, chat_id)
        self._acknowledge(update)
        self._typing.start(chat_id, correlation_id)
        # Start PG observation / route bookkeeping concurrently with Bus publish so T+0ms feedback
        # and Bus dispatch never wait on PG, then await them before _forward() returns.
        bookkeeping: list[asyncio.Task[Any]] = []
        if self._resolve_chat is not None:
            bookkeeping.append(self._spawn_background(
                observe_chat(self.channel_id, str(chat_id), suppressed=False),
                label="observe_chat",
            ))
        if (active_route is not None and update.message is not None
                and active_route.route_layer is not RouteLayer.STOP_ACTIVE):
            recorder = self._route_recorder or record_message_route_safe
            bookkeeping.append(self._spawn_background(
                recorder(
                    self.channel_id,
                    str(update.message.message_id),
                    str(chat_id),
                    route.manager_id,
                    direction="inbound",
                    route_layer=active_route.route_layer.value,
                ),
                label="record_inbound_route",
            ))

        context: dict[str, Any] = {"chat_id": chat_id}
        if not status:
            sender_kind = "bot" if getattr(update.effective_user, "is_bot", False) is True else "person"
            if getattr(update.message, "sender_chat", None) is not None:
                sender_kind = "chat"
            context.update(user_id=update.effective_user.id, username=update.effective_user.username or "",
                           sender_kind=sender_kind)
            if update.message is not None:  # None for an edited /new
                context["message_id"] = str(update.message.message_id)
                # Keep provenance without copying the original sender's identity or quoted content.
                for key in ("forward_origin", "quote", "external_reply"):
                    if getattr(update.message, key, None) is not None:
                        context[key] = True
                replied = getattr(update.message, "reply_to_message", None)
                if replied is not None:
                    context["reply_to_message_id"] = str(replied.message_id)
        metadata = {"origin_channel_id": self.channel_id}
        if chat_id < 0 and route.explicit:
            metadata["explicit_chat_binding"] = True
        if self._resolve_chat is not None:
            metadata["channel_manager_id"] = self._manager_id
            metadata["channel_thread_id"] = channel_thread_id(self.channel_id, str(chat_id), route.manager_id,
                                                              self._manager_id)
        if active_route is not None:
            metadata["route_layer"] = active_route.route_layer.value
        if handoff_context is not None:
            metadata["handoff_context"] = handoff_context
        if resolved_global is not None:
            metadata["global_routed"] = True
        payload: dict[str, Any] = {"text": text, "language": "zh", "channel_context": context}
        uid_str = str(update.effective_user.id) if getattr(update, "effective_user", None) is not None else None
        stripped_lower = text.lstrip().lower()
        is_operator_followup = (
            is_person
            and uid_str is not None
            and (
                is_operator_sender(uid_str, loaded_operator_id)
                if loaded_operator_id is not None
                else uid_str in self._allowlist.ids
            )
        )
        if (
            has_active_turn
            and not status
            and is_operator_followup
            and not stripped_lower.startswith("/queue")
            and not stripped_lower.startswith("/stop")
            and not stripped_lower.startswith("/new")
        ):
            payload["delivery"] = "steer"
        envelope = MessageEnvelope.create(
            source=self._address,
            target=manager_address(route.manager_id),
            message_type=MessageType.USER_MESSAGE,
            payload=payload,
            correlation_id=correlation_id,
            metadata=metadata,
        )
        self._reached_publish.add(update.update_id)
        await self._bus.publish(envelope)
        return bookkeeping

    # --- Outbound: Bus → Telegram ---

    def _outbound_chat_key(self, envelope: MessageEnvelope) -> str:
        if envelope.message_type is MessageType.CHAT_NOTICE:
            chat = envelope.payload.get("chat")
            return str(chat) if chat is not None and str(chat) else "__notice__"
        chat_id = self._correlation_chat.get(envelope.correlation_id)
        if chat_id is not None:
            return str(chat_id)
        route = envelope.metadata.get("reply_route")
        if isinstance(route, dict) and route.get("chat_id") is not None:
            return str(route["chat_id"])
        return f"__corr__:{envelope.correlation_id}"

    async def _deliver_outbound_envelope(self, envelope: MessageEnvelope) -> None:
        assert self._bus is not None
        # An answer is stored once it was sent, or as not delivered (the Manager names its record).
        with journal_answer(self._bus):
            receipt = await self.deliver(envelope)
        # Register without yielding so a stop cannot drop the mark, then wait for delivered.txt to flush
        # before post-processing or taking the next envelope. A cancellation during that wait still records
        # the accepted delivery with the observer.
        try:
            if not receipt.pending and (receipt.success or envelope.message_type == MessageType.CHAT_NOTICE):
                if (settlement := settle_sent(self._bus, envelope)) is not None:
                    await settlement
        finally:
            self.record_envelope_delivery(envelope, receipt)
        if envelope.metadata.get("proactive"):
            route = envelope.metadata.get("reply_route")
            route = route if isinstance(route, dict) else {}
            chat = str(route.get("chat_id") or self._correlation_chat.get(envelope.correlation_id) or "")
            record_delivery(self.channel_id, envelope, receipt, chat=chat, group=chat.startswith("-"))
        await record_reply(self.channel_type, envelope, receipt,
                           runtime_root=self._bus.runtime_root)

    async def _outbound_loop(self) -> None:
        assert self._bus is not None
        sem = asyncio.Semaphore(self._outbound_concurrency)
        queues: dict[str, asyncio.Queue[MessageEnvelope]] = {}
        workers: dict[str, asyncio.Task[None]] = {}
        stopping = False

        async def _chat_worker(chat_key: str) -> None:
            queue = queues[chat_key]
            try:
                while self._running and not stopping:
                    try:
                        envelope = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    try:
                        async with sem:
                            await self._deliver_outbound_envelope(envelope)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("%s: telegram outbound worker failed for chat %s", self._channel_id, chat_key)
                    finally:
                        queue.task_done()
            finally:
                if queue.empty() or stopping or not self._running:
                    queues.pop(chat_key, None)
                    if workers.get(chat_key) is asyncio.current_task():
                        workers.pop(chat_key, None)
                else:
                    workers[chat_key] = asyncio.create_task(_chat_worker(chat_key))

        try:
            # settle=False: a message is marked delivered only after its send finished, not when the loop is
            # cancelled mid-body, so a stop never replays (and sends a second time) what Telegram already sent.
            async for envelope in self._bus.subscribe(self.channel_id, settle=False):
                if not self._running:
                    break
                # Skip ignored STATUS_UPDATE envelopes (including merged_ack) before redact() or queueing.
                if envelope.message_type is MessageType.STATUS_UPDATE:
                    if is_merged_ack(envelope.payload):
                        self._typing.stop_turn(envelope.correlation_id)
                        continue
                    if is_ignored_status_payload(envelope.payload):
                        continue
                chat_key = self._outbound_chat_key(envelope)
                queue = queues.setdefault(chat_key, asyncio.Queue())
                queue.put_nowait(envelope)
                worker = workers.get(chat_key)
                if worker is None or worker.done():
                    workers[chat_key] = asyncio.create_task(_chat_worker(chat_key))
        except asyncio.CancelledError:
            stopping = True
            await cancel_tasks(list(workers.values()))
        finally:
            active = [task for task in workers.values() if not task.done()]
            if active:
                if self._running and not stopping:
                    await asyncio.gather(*active, return_exceptions=True)
                else:
                    stopping = True
                    await cancel_tasks(active)

    @staticmethod
    def _format_reply(envelope: MessageEnvelope) -> str:
        """The text of an answer; a status is handled by ``deliver``."""
        match envelope.message_type:
            case MessageType.AGENT_REPLY | MessageType.CLARIFICATION_REQUEST:
                return envelope.payload.get("text", "")
            case _:
                return ""

    def _outbound_chunks(self, text: str, idempotency_key: str | None, *, max_len: int = 4000) -> list[str]:
        """A body part already carries its ``(i/n)`` prefix and stays one message inside Telegram's 4,096 limit."""
        if isinstance(idempotency_key, str) and idempotency_key.startswith("body:") and len(text) <= 4096:
            return [text]
        return self._split_message(text, max_len=max_len)

    @staticmethod
    def _split_message(text: str, *, max_len: int = 4000) -> list[str]:
        if len(text) <= max_len:
            return [text]
        chunks: list[str] = []
        while text:
            if len(text) <= max_len:
                chunks.append(text)
                break
            # Try to split at newline
            cut = text.rfind("\n", 0, max_len)
            if cut < max_len // 2:
                cut = max_len
            chunks.append(text[:cut])
            text = text[cut:].lstrip("\n")
        return chunks
