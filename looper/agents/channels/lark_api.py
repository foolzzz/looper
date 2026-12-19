"""The Lark open platform's bot messages and contacts, using a tenant token."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from .. import file_io
from ..chat_attachments import TooLarge
from .markdown_images import neutralize_images
from .lark_cli import LarkCliError, MESSAGE_GONE_CODES, normalize_key, sent_message_id

__all__ = ["BASE_URLS", "CARDKIT_UNSUPPORTED_CODES", "FEISHU_BASE_URL", "LARK_BASE_URL", "MESSAGE_GONE_CODES",
           "BotInfo", "LarkApi", "LarkApiError", "is_cardkit_unsupported_error"]

logger = logging.getLogger(__name__)

FEISHU_BASE_URL = "https://open.feishu.cn"
LARK_BASE_URL = "https://open.larksuite.com"
BASE_URLS = {"feishu": FEISHU_BASE_URL, "lark": LARK_BASE_URL}
TOKEN_INVALID_CODES = frozenset({99991661, 99991663})
CARDKIT_UNSUPPORTED_CODES = frozenset({99991672, 99991668, 200100, 200300, 200301, 200302, 300301})
_RATE_LIMIT_CODES = frozenset({230020, 99991400})
SCAN_CALLS_MAX = 40
MAX_RETRY_HINT = 86400  # Reject implausible seconds/epoch/millisecond values.


def is_cardkit_unsupported_error(exc: BaseException, *, allow_400: bool = False) -> bool:
    """Return True when a CardKit v1 error indicates missing scope, permission, or unsupported API.

    HTTP 400 is only treated as permanent unsupported during card creation (``allow_400=True``);
    mid-stream 400s (e.g. sequence conflict or payload size) must not permanently disable CardKit.
    """
    if not isinstance(exc, LarkCliError):
        return False
    if exc.code in _RATE_LIMIT_CODES or exc.code in TOKEN_INVALID_CODES:
        return False
    if exc.code in CARDKIT_UNSUPPORTED_CODES:
        return True
    status = getattr(exc, "http_status", None)
    if status in {403, 404}:
        return True
    return bool(allow_400 and status == 400)


class LarkApiError(LarkCliError):
    """A platform failure, including its API code and HTTP status when known."""

    def __init__(self, message: str, *, code: int | None = None, http_status: int | None = None) -> None:
        super().__init__(f"{message} (code {code})" if code is not None else message, code=code)
        self.http_status = http_status
        self.retry_after: float | None = None


class BotInfo(NamedTuple):
    app_name: str
    open_id: str


_CLEANUP_TASKS: set[asyncio.Task[Any]] = set()


def _open_download_part(part: Path, cancelled: threading.Event | None = None):
    if cancelled is not None and cancelled.is_set():
        return None
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        stream = os.fdopen(fd, "wb")
    except BaseException:
        try:
            os.close(fd)
        finally:
            part.unlink(missing_ok=True)
        raise
    if cancelled is not None and cancelled.is_set():
        try:
            stream.close()
        finally:
            part.unlink(missing_ok=True)
        return None
    return stream


def _close_and_unlink(stream: Any, part: Path) -> None:
    try:
        stream.close()
    finally:
        part.unlink(missing_ok=True)


class LarkApi:
    """One app's HTTP client, tenant token and cached contact names."""

    def __init__(self, app_id: str, app_secret: str, *, base_url: str = FEISHU_BASE_URL,
                 http: httpx.AsyncClient | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._base_url = base_url.rstrip("/")
        self._http = http if http is not None else httpx.AsyncClient(trust_env=False)
        self._owns_http = http is None
        self._clock = clock
        self._token: str | None = None
        self._refresh_at = 0.0
        self._token_lock = asyncio.Lock()
        self._names: dict[str, tuple[float, str]] = {}
        self._user_chats: dict[str, str] = {}
        self._cardkit_unsupported: bool = False
        self._cardkit_fallback_logged: bool = False

    @property
    def cardkit_supported(self) -> bool:
        return not getattr(self, "_cardkit_unsupported", False)

    def mark_cardkit_unsupported(self, reason: str = "") -> None:
        self._cardkit_unsupported = True
        if not getattr(self, "_cardkit_fallback_logged", False):
            self._cardkit_fallback_logged = True
            logger.warning(
                "Lark CardKit v1 streaming unavailable for app_id=%s (%s); falling back to interactive card PATCH mode",
                getattr(self, "_app_id", ""),
                reason or "unsupported",
            )

    @property
    def app_id(self) -> str:
        return self._app_id

    @property
    def base_url(self) -> str:
        return self._base_url

    def __repr__(self) -> str:
        return "LarkApi()"

    def _error(self, answer: dict[str, Any], status: int, default: str = "the Lark platform call failed", *,
               token: str | None = None) -> LarkApiError:
        message = str(answer.get("msg") or default)
        for credential in (self._app_secret, self._token, token, answer.get("tenant_access_token")):
            if isinstance(credential, str) and credential:
                message = message.replace(credential, "[redacted]")
        code = answer.get("code")
        return LarkApiError(message, code=code if type(code) is int else None, http_status=status)

    async def _request(self, method: str, path: str, *, headers: dict[str, str] | None = None,
                       params: Any = None, body: Any = None) -> httpx.Response:
        try:
            return await self._http.request(method, self._base_url + path, headers=headers, params=params,
                                            json=body, timeout=20.0)
        except httpx.HTTPError as exc:
            raise LarkApiError(f"could not reach the Lark platform: {type(exc).__name__}") from exc

    @staticmethod
    def _json(response: httpx.Response) -> dict[str, Any]:
        try:
            answer = response.json()
        except ValueError:
            raise LarkApiError("the Lark platform answered with invalid JSON",
                               http_status=response.status_code) from None
        if not isinstance(answer, dict):
            raise LarkApiError("the Lark platform answered with JSON that is not an object",
                               http_status=response.status_code)
        return answer

    async def tenant_token(self) -> str:
        """Reuse the token until its refresh window; concurrent calls share a refresh."""
        async with self._token_lock:
            if self._token is not None and self._clock() <= self._refresh_at:
                return self._token
            response = await self._request("POST", "/open-apis/auth/v3/tenant_access_token/internal",
                                           body={"app_id": self.app_id, "app_secret": self._app_secret})
            answer = self._json(response)
            token = answer.get("tenant_access_token")
            if answer.get("code") != 0 or response.is_error or not isinstance(token, str) or not token:
                raise self._error(answer, response.status_code, "the Lark platform returned no tenant token")
            expire = answer.get("expire")
            if not isinstance(expire, (int, float)) or isinstance(expire, bool) or not math.isfinite(expire) or expire <= 0:
                raise LarkApiError("the Lark platform returned an invalid token lifetime",
                                   http_status=response.status_code)
            self._token = token
            self._refresh_at = self._clock() + expire - (300 if expire > 300 else expire / 2)
            return token

    async def call(self, method: str, path: str, *, params: Any = None, body: Any = None) -> dict[str, Any]:
        """Call an API as the bot, refreshing an invalid token and retrying once."""
        from .outbound import authorize_send

        for attempt in range(2):
            token = await self.tenant_token()
            if method != "GET":
                await authorize_send()
            response = await self._request(method, path, params=params, body=body,
                                           headers={"Authorization": f"Bearer {token}"})
            if response.status_code == 429:
                try:
                    answer = self._json(response)
                except LarkApiError as exc:
                    error = exc
                    answer = {}
                else:
                    error = self._error(answer, response.status_code, token=token)
                self._retry_delay(error, response, answer)
                raise error
            if response.status_code == 401:
                if self._token == token:
                    self._token = None
                if attempt == 0:
                    continue
                raise self._error(self._json(response), response.status_code, token=token)
            answer = self._json(response)
            if type(answer.get("code")) is int and answer["code"] in TOKEN_INVALID_CODES:
                error = self._error(answer, response.status_code, token=token)
                if self._token == token:
                    self._token = None
                if attempt == 0:
                    continue
                raise error
            if answer.get("code") != 0 or response.is_error:
                error = self._error(answer, response.status_code, token=token)
                self._retry_delay(error, response, answer)
                raise error
            return answer
        raise AssertionError("unreachable token retry")

    @staticmethod
    def _retry_delay(error: LarkApiError, response: httpx.Response, answer: dict[str, Any]) -> None:
        # The gateway may return application throttling (99991400) with HTTP 200. Keep its reset delay
        # independently of HTTP status; malformed headers must not hide a usable Retry-After.
        delays = []
        for raw in (response.headers.get("x-ogw-ratelimit-reset"), response.headers.get("Retry-After"),
                    answer.get("retry_after")):
            if isinstance(raw, bool):
                continue
            try:
                delay = float(raw)
            except (ValueError, TypeError, OverflowError):
                continue
            if math.isfinite(delay) and 0 <= delay <= MAX_RETRY_HINT:
                delays.append(delay)
        if delays:
            error.retry_after = max(delays)

    @staticmethod
    def _message(text: str | None, markdown: str | None, key: str | None = None) -> dict[str, Any]:
        if (text is None) == (markdown is None):
            raise ValueError("send exactly one of text and markdown")
        key = normalize_key(key)  # the same long-key rule as the CLI transport: one message per logical key
        content = {"text": text} if text is not None else {"zh_cn": {"content": [[{"tag": "md", "text": neutralize_images(markdown)}]]}}
        body = {"msg_type": "text" if text is not None else "post", "content": json.dumps(content)}
        if key is not None:
            body["uuid"] = key
        return body

    def _note_user_chat(self, user_id: str | None, chat_id: str | None) -> None:
        if not user_id or not chat_id:
            return
        chats = getattr(self, "_user_chats", None)
        if chats is None:
            chats = {}
            self._user_chats = chats
        chats.pop(user_id, None)
        chats[user_id] = chat_id
        while len(chats) > 1_000:
            del chats[next(iter(chats))]

    def user_chat_id(self, user_id: str) -> str | None:
        chats = getattr(self, "_user_chats", None)
        return chats.get(user_id) if chats is not None else None

    async def send(self, *, chat_id: str | None = None, user_id: str | None = None, text: str | None = None,
                   markdown: str | None = None, idempotency_key: str | None = None) -> str | None:
        if (chat_id is None) == (user_id is None):
            raise ValueError("send to exactly one of a chat and a user")
        body = self._message(text, markdown, idempotency_key)
        body["receive_id"] = chat_id if chat_id is not None else user_id
        answer = await self.call("POST", "/open-apis/im/v1/messages",
                                 params={"receive_id_type": "chat_id" if chat_id is not None else "open_id"},
                                 body=body)
        sent_id, sent_chat = self._sent(answer)
        if user_id is not None:
            self._note_user_chat(user_id, sent_chat)
        return sent_id

    async def reply(self, message_id: str, *, text: str | None = None, markdown: str | None = None,
                    idempotency_key: str | None = None, reply_in_thread: bool = False) -> str | None:
        body = self._message(text, markdown, idempotency_key)
        if reply_in_thread:
            body["reply_in_thread"] = True
        return sent_message_id(await self.call("POST", f"/open-apis/im/v1/messages/{quote(message_id, safe='')}/reply",
                                               body=body))

    async def edit(self, message_id: str, *, text: str | None = None, markdown: str | None = None) -> None:
        await self.call("PUT", f"/open-apis/im/v1/messages/{quote(message_id, safe='')}", body=self._message(text, markdown))

    async def delete(self, message_id: str) -> None:
        await self.call("DELETE", f"/open-apis/im/v1/messages/{quote(message_id, safe='')}")

    @staticmethod
    def _card(card: dict[str, Any], key: str | None) -> dict[str, Any]:
        key = normalize_key(key)
        body = {"msg_type": "interactive", "content": json.dumps(card, ensure_ascii=False)}
        if key is not None:
            body["uuid"] = key
        return body

    @staticmethod
    def _sent(answer: dict[str, Any]) -> tuple[str | None, str | None]:
        """The message a send made and the chat it is in (a user's open_id is sent to in their direct chat)."""
        data = answer.get("data") if isinstance(answer.get("data"), dict) else {}
        chat = data.get("chat_id")
        return sent_message_id(answer), str(chat) if chat else None

    async def send_card(self, card: dict[str, Any], *, chat_id: str | None = None, user_id: str | None = None,
                        idempotency_key: str | None = None) -> tuple[str | None, str | None]:
        """Send an interactive card (card JSON) to a chat or a user: the message it became and its chat."""
        if (chat_id is None) == (user_id is None):
            raise ValueError("send to exactly one of a chat and a user")
        body = self._card(card, idempotency_key)
        body["receive_id"] = chat_id if chat_id is not None else user_id
        sent_id, sent_chat = self._sent(await self.call(
            "POST", "/open-apis/im/v1/messages",
            params={"receive_id_type": "chat_id" if chat_id is not None else "open_id"},
            body=body))
        if user_id is not None:
            self._note_user_chat(user_id, sent_chat)
        return sent_id, sent_chat

    async def reply_card(self, message_id: str, card: dict[str, Any], *, idempotency_key: str | None = None,
                         reply_in_thread: bool = False) -> tuple[str | None, str | None]:
        body = self._card(card, idempotency_key)
        if reply_in_thread:
            body["reply_in_thread"] = True
        return self._sent(await self.call("POST", f"/open-apis/im/v1/messages/{quote(message_id, safe='')}/reply",
                                          body=body))

    async def chat_mode(self, chat_id: str) -> str | None:
        """A chat's mode as the platform says it (``p2p``, ``group``, ``topic``)."""
        data = (await self.call("GET", f"/open-apis/im/v1/chats/{quote(chat_id, safe='')}")).get("data") or {}
        return data.get("chat_mode") if isinstance(data, dict) else None

    async def update_card(self, message_id: str, card: dict[str, Any]) -> None:
        """Replace a card the bot sent (a shared card: everyone in the chat sees the new one)."""
        await self.call("PATCH", f"/open-apis/im/v1/messages/{quote(message_id, safe='')}",
                        body={"content": json.dumps(card, ensure_ascii=False)})

    async def create_streaming_card(self, card_json: dict[str, Any]) -> str:
        """Create a CardKit v1 streaming card entity and return its ``card_id``."""
        try:
            answer = await self.call(
                "POST",
                "/open-apis/cardkit/v1/cards",
                body={"type": "card_json", "data": json.dumps(card_json, ensure_ascii=False)},
            )
        except LarkApiError as exc:
            if is_cardkit_unsupported_error(exc, allow_400=True):
                self.mark_cardkit_unsupported(str(exc))
            raise
        data = answer.get("data") if isinstance(answer.get("data"), dict) else {}
        card_id = data.get("card_id")
        if not isinstance(card_id, str) or not card_id:
            raise LarkApiError("the Lark platform returned no card_id")
        return card_id

    async def stream_card_element_content(
        self, card_id: str, element_id: str, content: str, sequence: int,
    ) -> None:
        """Push incremental markdown content to a CardKit v1 streaming card element."""
        path = f"/open-apis/cardkit/v1/cards/{quote(card_id, safe='')}/elements/{quote(element_id, safe='')}/content"
        try:
            await self.call(
                "PUT",
                path,
                body={"content": neutralize_images(content), "sequence": int(sequence)},
            )
        except LarkApiError as exc:
            if is_cardkit_unsupported_error(exc, allow_400=False):
                self.mark_cardkit_unsupported(str(exc))
            raise

    async def close_streaming_card(
        self, card_id: str, settings_json: dict[str, Any], sequence: int,
    ) -> None:
        """Update CardKit v1 card settings (e.g. ``streaming_mode=False``) to finalize streaming."""
        path = f"/open-apis/cardkit/v1/cards/{quote(card_id, safe='')}/settings"
        try:
            await self.call(
                "PATCH",
                path,
                body={"settings": json.dumps(settings_json, ensure_ascii=False), "sequence": int(sequence)},
            )
        except LarkApiError as exc:
            if is_cardkit_unsupported_error(exc, allow_400=False):
                self.mark_cardkit_unsupported(str(exc))
            raise

    async def react(self, message_id: str, emoji: str = "Get") -> None:
        await self.call("POST", f"/open-apis/im/v1/messages/{quote(message_id, safe='')}/reactions",
                        body={"reaction_type": {"emoji_type": emoji}})

    async def upload_file(self, path: Path, *, filename: str | None = None, file_type: str = "stream") -> str:
        """Upload a local file as the bot (tenant access token only) and return its ``file_key``."""
        from .outbound import authorize_send

        upload_name = filename or path.name
        raw = await asyncio.to_thread(path.read_bytes)
        if not raw:
            raise LarkApiError("cannot upload an empty file")
        for attempt in range(2):
            token = await self.tenant_token()
            await authorize_send()
            try:
                response = await self._http.request(
                    "POST",
                    self._base_url + "/open-apis/im/v1/files",
                    headers={"Authorization": f"Bearer {token}"},
                    data={"file_type": file_type, "file_name": upload_name},
                    files={"file": (upload_name, raw, "text/markdown; charset=utf-8")},
                    timeout=30.0,
                )
            except httpx.HTTPError as exc:
                raise LarkApiError(f"could not reach the Lark platform: {type(exc).__name__}") from exc
            if response.status_code == 429:
                try:
                    answer = self._json(response)
                except LarkApiError as exc:
                    error = exc
                    answer = {}
                else:
                    error = self._error(answer, response.status_code, token=token)
                self._retry_delay(error, response, answer)
                raise error
            if response.status_code == 401:
                if self._token == token:
                    self._token = None
                if attempt == 0:
                    continue
                raise self._error(self._json(response), response.status_code, token=token)
            answer = self._json(response)
            if type(answer.get("code")) is int and answer["code"] in TOKEN_INVALID_CODES:
                error = self._error(answer, response.status_code, token=token)
                if self._token == token:
                    self._token = None
                if attempt == 0:
                    continue
                raise error
            if answer.get("code") != 0 or response.is_error:
                error = self._error(answer, response.status_code, token=token)
                self._retry_delay(error, response, answer)
                raise error
            data = answer.get("data") if isinstance(answer.get("data"), dict) else {}
            file_key = data.get("file_key")
            if not isinstance(file_key, str) or not file_key:
                raise LarkApiError("the Lark platform returned no file_key", http_status=response.status_code)
            return file_key
        raise AssertionError("unreachable token retry")

    async def send_file(self, file_key: str, *, chat_id: str | None = None, user_id: str | None = None,
                        idempotency_key: str | None = None) -> str | None:
        """Send an uploaded file message as the bot (tenant access token only) to a chat or user."""
        if (chat_id is None) == (user_id is None):
            raise ValueError("send to exactly one of a chat and a user")
        if not isinstance(file_key, str) or not file_key:
            raise ValueError("file_key must be a nonempty string")
        body: dict[str, Any] = {
            "receive_id": chat_id if chat_id is not None else user_id,
            "msg_type": "file",
            "content": json.dumps({"file_key": file_key}),
        }
        if (key := normalize_key(idempotency_key)) is not None:
            body["uuid"] = key
        answer = await self.call(
            "POST",
            "/open-apis/im/v1/messages",
            params={"receive_id_type": "chat_id" if chat_id is not None else "open_id"},
            body=body,
        )
        sent_id, sent_chat = self._sent(answer)
        if user_id is not None:
            self._note_user_chat(user_id, sent_chat)
        return sent_id

    async def download(self, message_id: str, file_key: str, kind: str, part: Path, *, max_bytes: int) -> None:
        """Stream one message-bound resource, refreshing its bot token at most once."""
        path = f"/open-apis/im/v1/messages/{quote(message_id, safe='')}/resources/{quote(file_key, safe='')}"
        created = False
        try:
            for attempt in range(2):
                token = await self.tenant_token()
                async with self._http.stream("GET", self._base_url + path, params={"type": kind},
                        headers={"Authorization": f"Bearer {token}"}, timeout=30.0) as response:
                    length = response.headers.get("content-length")
                    if response.status_code == 200 and length is not None and length.isdecimal() and int(length) > max_bytes:
                        raise TooLarge
                    chunks = response.aiter_bytes(chunk_size=65536)
                    first = b""
                    answer: dict[str, Any] = {}
                    if response.status_code != 200 or "application/json" in response.headers.get("content-type", ""):
                        first = await anext(chunks, b"")
                        try:
                            parsed = json.loads(first)
                            answer = parsed if isinstance(parsed, dict) else {}
                        except ValueError:
                            pass
                    code = answer.get("code")
                    invalid = response.status_code == 401 or (type(code) is int and code in TOKEN_INVALID_CODES)
                    if invalid:
                        if self._token == token:
                            self._token = None
                        if attempt == 0:
                            continue
                    if invalid or response.status_code != 200:
                        if code == 99991672:
                            answer["msg"] = "missing scope im:message:readonly: " + str(answer.get("msg") or "access denied")
                        raise self._error(answer, response.status_code, token=token)
                    cancelled = threading.Event()
                    open_task = asyncio.create_task(asyncio.to_thread(_open_download_part, part, cancelled))
                    try:
                        stream = await asyncio.shield(open_task)
                    except BaseException:
                        cancelled.set()

                        def _cleanup_abandoned(fut: asyncio.Task[Any]) -> None:
                            if fut.cancelled() or fut.exception() is not None:
                                return
                            abandoned = fut.result()
                            if abandoned is not None:
                                try:
                                    cleanup = asyncio.create_task(asyncio.to_thread(_close_and_unlink, abandoned, part))
                                except RuntimeError:
                                    _close_and_unlink(abandoned, part)
                                    return
                                _CLEANUP_TASKS.add(cleanup)
                                cleanup.add_done_callback(_CLEANUP_TASKS.discard)

                        open_task.add_done_callback(_cleanup_abandoned)
                        raise
                    created = True
                    try:
                        size = len(first)
                        if size > max_bytes:
                            raise TooLarge
                        if first:
                            await asyncio.to_thread(stream.write, first)
                        async for chunk in chunks:
                            size += len(chunk)
                            if size > max_bytes:
                                raise TooLarge
                            await asyncio.to_thread(stream.write, chunk)
                    finally:
                        await asyncio.to_thread(stream.close)
                    return
        except BaseException as exc:
            if created:
                await file_io.unlink(part, missing_ok=True)
            if isinstance(exc, httpx.HTTPError):
                raise LarkApiError(f"could not reach the Lark platform: {type(exc).__name__}") from None
            raise

    async def bot_info(self) -> BotInfo:
        bot = (await self.call("GET", "/open-apis/bot/v3/info")).get("bot")
        if not isinstance(bot, dict) or not bot.get("open_id"):
            raise LarkApiError("the app has no bot: enable its bot capability in the Lark developer console")
        return BotInfo(str(bot.get("app_name") or ""), str(bot["open_id"]))

    async def _lookup_names(self, ids: list[str]) -> list[dict[str, Any]]:
        answer = await self.call("GET", "/open-apis/contact/v3/users/batch",
                                 params=[("user_id_type", "open_id"), *(("user_ids", item) for item in ids)])
        return (answer.get("data") or {}).get("items") or []

    async def names(self, open_ids: Iterable[str]) -> dict[str, str]:
        """Resolve up to 100 missing ids, keeping successful names for five minutes."""
        wanted = list(dict.fromkeys(open_ids))
        now = self._clock()
        known = {item: self._names[item][1] for item in wanted
                 if item in self._names and now - self._names[item][0] < 300}
        missing = [item for item in wanted if item not in known][:100]
        for start in range(0, len(missing), 50):
            chunk = missing[start:start + 50]
            try:
                users = await self._lookup_names(chunk)
            except LarkApiError:
                users = []
                for item in chunk[:20]:
                    try:
                        users += await self._lookup_names([item])
                    except LarkApiError:
                        continue
            for user in users:
                open_id, name = user.get("open_id"), user.get("name") or user.get("en_name")
                if open_id in chunk and name:
                    known[open_id] = str(name)
                    self._names[open_id] = (self._clock(), str(name))
        return known

    async def search_people(self, query: str) -> tuple[list[dict[str, str]], bool]:
        """Find an email exactly, or scan the visible directory within a fixed call budget."""
        if "@" in query:
            answer = await self.call("POST", "/open-apis/contact/v3/users/batch_get_id",
                                     params={"user_id_type": "open_id"}, body={"emails": [query]})
            users = (answer.get("data") or {}).get("user_list") or []
            ids = list(dict.fromkeys(user["user_id"] for user in users if str(user.get("user_id", "")).startswith("ou_")))
            names = await self.names(ids)
            by_id = {user.get("user_id"): user for user in users}
            return [{"open_id": item, "name": names.get(item, ""), "email": str(by_id[item].get("email") or query),
                     "department": ""} for item in ids], True
        calls = 0
        departments = ["0"]
        token = ""
        while True:
            if calls >= SCAN_CALLS_MAX:
                return [], False
            data = (await self.call("GET", "/open-apis/contact/v3/departments/0/children",
                                   params={"fetch_child": "true", "department_id_type": "open_department_id",
                                           "page_size": 50, "page_token": token})).get("data") or {}
            calls += 1
            departments += [str(item["open_department_id"]) for item in data.get("items", [])
                            if item.get("open_department_id")]
            if not data.get("has_more"):
                break
            next_token = data.get("page_token")
            if not isinstance(next_token, str) or not next_token or next_token == token:
                raise LarkApiError("the Lark directory returned an invalid page token")
            token = next_token
        people: dict[str, dict[str, str]] = {}
        needle = query.casefold()
        for department in dict.fromkeys(departments):
            token = ""
            while True:
                if calls >= SCAN_CALLS_MAX:
                    return list(people.values()), False
                data = (await self.call("GET", "/open-apis/contact/v3/users/find_by_department",
                                       params={"department_id": department, "department_id_type": "open_department_id",
                                               "user_id_type": "open_id", "page_size": 50,
                                               "page_token": token})).get("data") or {}
                calls += 1
                for user in data.get("items", []):
                    open_id = str(user.get("open_id") or "")
                    if not open_id.startswith("ou_") or not any(needle in str(user.get(key) or "").casefold()
                                                               for key in ("name", "en_name", "email")):
                        continue
                    people[open_id] = {"open_id": open_id, "name": str(user.get("name") or user.get("en_name") or ""),
                                       "email": str(user.get("enterprise_email") or user.get("email") or ""), "department": ""}
                    if len(people) == 10:
                        return list(people.values()), True
                if not data.get("has_more"):
                    break
                next_token = data.get("page_token")
                if not isinstance(next_token, str) or not next_token or next_token == token:
                    raise LarkApiError("the Lark directory returned an invalid page token")
                token = next_token
        return list(people.values()), True

    async def stream_endpoint(self) -> tuple[str, dict[str, Any]]:
        """Get a connection ticket without exposing the app secret to the stream client."""
        response = await self._request("POST", "/callback/ws/endpoint", headers={"locale": "zh"},
                                       body={"AppID": self.app_id, "AppSecret": self._app_secret})
        answer = self._json(response)
        if response.status_code != 200 or answer.get("code") != 0:
            raise self._error(answer, response.status_code)
        data = answer.get("data")
        url = data.get("URL") if isinstance(data, dict) else None
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
            params = parse_qs(parsed.query) if parsed is not None else {}
            int(params["service_id"][0])
            if parsed is None or parsed.scheme not in ("ws", "wss") or not parsed.netloc or not params["device_id"][0]:
                raise ValueError
        except (ValueError, KeyError):
            raise LarkApiError("the Lark platform returned an invalid stream endpoint",
                               http_status=response.status_code) from None
        config = data.get("ClientConfig")
        return url, config if isinstance(config, dict) else {}

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()
