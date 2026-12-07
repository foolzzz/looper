"""Telegram's non-polling request seam; reads and disabled writes stay untouched."""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from typing import Any

import httpx
from telegram.error import TelegramError
from telegram.request import HTTPXRequest

from .base import note_transport_accepted
from .outbound import ErrorClass, WriteKind


class TelegramMethod(StrEnum):
    SEND_MESSAGE = 'sendMessage'
    EDIT_MESSAGE = 'editMessageText'
    REACTION = 'setMessageReaction'
    DOCUMENT = 'sendDocument'
    PHOTO = 'sendPhoto'
    ACTION = 'sendChatAction'
    COMMANDS = 'setMyCommands'
    CALLBACK = 'answerCallbackQuery'


WRITE_METHODS = {
    TelegramMethod.SEND_MESSAGE: WriteKind.SEND,
    TelegramMethod.EDIT_MESSAGE: WriteKind.EDIT,
    TelegramMethod.REACTION: WriteKind.REACT,
    TelegramMethod.DOCUMENT: WriteKind.SEND,
    TelegramMethod.PHOTO: WriteKind.SEND,
    TelegramMethod.ACTION: WriteKind.REACT,
    TelegramMethod.COMMANDS: WriteKind.REACT,
    TelegramMethod.CALLBACK: WriteKind.REACT,
}

# Outbox already owns the gateway slot and persisted retry schedule. Classify
# its HTTP attempt here, without acquiring the same slot a second time.
outbox_attempt: ContextVar[bool] = ContextVar('telegram_outbox_attempt', default=False)


@contextmanager
def classify_write_only():
    token = outbox_attempt.set(True)
    try:
        yield
    finally:
        outbox_attempt.reset(token)


class TelegramWriteError(TelegramError):
    def __init__(self, message: str, error_class: ErrorClass, retry_after: float | None = None):
        super().__init__(message)
        self.error_class = error_class
        self.retry_after = retry_after


def failed_before_send(exc: Exception) -> bool:
    if isinstance(exc, TelegramWriteError):
        return exc.error_class is ErrorClass.TRANSIENT
    cause = exc.__cause__ or exc
    return isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


def _http_write_error(code: int, payload: bytes) -> TelegramWriteError | None:
    """The one status classification for a Telegram write. ``None`` means the call succeeded.

    HTTP 408 is unknown even when the body carries ``retry_after``. Callers raise that error
    before python-telegram-bot parses the body, because the library raises ``RetryAfter`` for
    any ``retry_after`` field before it reads the status.
    """
    if code < 400:
        return None
    try:
        response = json.loads(payload)
    except (ValueError, TypeError):
        response = {}
    if not isinstance(response, dict):
        response = {}
    parameters = response.get('parameters')
    retry_after = parameters.get('retry_after') if isinstance(parameters, dict) else None
    if code == 429:
        classification = ErrorClass.RATE_LIMITED
    elif code == 408:
        classification = ErrorClass.UNKNOWN
    elif code < 500:
        classification = ErrorClass.REJECTED
    else:
        classification = ErrorClass.UNKNOWN
    return TelegramWriteError(response.get('description') or f'Telegram HTTP {code}',
                              classification, retry_after)


class GatedRequest(HTTPXRequest):
    def __init__(self, gateway, *, enabled, inner=None, startup_gate=None, **kwargs):
        super().__init__(**kwargs)
        self.gateway, self.enabled, self.inner = gateway, enabled, inner
        self.startup_gate = startup_gate

    async def do_request(self, url: str, **kwargs: Any) -> tuple[int, bytes]:
        raw = self.inner or super().do_request
        method = url.rsplit('/', 1)[-1]
        # PTB's deleteWebhook(drop_pending_updates=False) belongs to polling
        # bootstrap. It allows getUpdates to receive and sends no channel content.
        if method in WRITE_METHODS and self.startup_gate is not None:
            await self.startup_gate.wait(f"{self.gateway.channel_id}.{method}")
        if method not in WRITE_METHODS or not (self.enabled() or outbox_attempt.get()):
            code, payload = await raw(url=url, **kwargs)
            if method in WRITE_METHODS:
                # Unknown statuses stay unknown before the library parses them. A 408 body
                # that carries retry_after would otherwise become RetryAfter and look rejected.
                error = _http_write_error(code, payload)
                if error is not None and error.error_class is ErrorClass.UNKNOWN:
                    raise error
                if code < 400:
                    note_transport_accepted()
            return code, payload

        async def call():
            try:
                code, payload = await raw(url=url, **kwargs)
            except Exception as exc:
                safe = failed_before_send(exc)
                raise TelegramWriteError(str(exc), ErrorClass.TRANSIENT if safe else ErrorClass.UNKNOWN) from exc
            error = _http_write_error(code, payload)
            if error is not None:
                raise error
            note_transport_accepted()
            return code, payload

        if outbox_attempt.get():
            return await call()
        if method == TelegramMethod.EDIT_MESSAGE:
            request_data = kwargs.get('request_data')
            data = request_data.parameters if request_data else {}
            return await self.gateway.edit(f"{data.get('chat_id')}:{data.get('message_id')}", call)
        return await self.gateway.write(WRITE_METHODS[method], call)


class TelegramOutboxTransport:
    def __init__(self, bot):
        self.bot = bot

    async def send(self, *, idempotency_key: str, return_id: bool, **body) -> str:
        with classify_write_only():
            message = await self.bot().send_message(**body)
            return str(message.message_id)
