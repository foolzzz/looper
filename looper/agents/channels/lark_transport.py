"""The Lark adapter's send and receive boundary, including the lark-cli transport."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Awaitable, Protocol
from enum import Enum
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote
from uuid import uuid4

from .. import chat_settings
from . import lark_cli
from .lark_content import ResourceRef
from .lark_inbox import LarkInbox
from .startup_gate import OutboundStartupGate

logger = logging.getLogger(__name__)
_CONSUMER_STDERR_LINES = 5
_CONSUMER_STOP_GRACE_SEC = 5.0
# Card-press event ids remembered to drop a redelivered press.
_CARD_EVENTS_KEPT = 1024
# A message read's first try; the rest of its time goes to the second. Measured through lark-cli: a single read
# takes 4–5 s (about 1.5 s of it lark-cli's own start and sign-in, the rest the platform's), the batch read of
# the same message about 3 s; on a long merged forward the platform sometimes gives up after about 5 s.
READ_FIRST_SECONDS = 7.0
SENT_THREAD_READ_SECONDS = 8.0
# One event is one JSON line on lark-cli's stdout. ASSUMPTION: no official figure for the open platform's event or
# message body size was found (a text message is documented at roughly 150 KB, a rich post or card at roughly
# 30 KB); JSON escaping can inflate that several times, so the default cap is 4 MiB. A longer line is never
# buffered whole and never stops the stream: the transport reports it (``OVERSIZED_EVENT``, with the ids read from
# the line's first bytes) and the channel fetches that message by id. asyncio's own default (64 KiB) is too small:
# a pasted long text overran it and the resulting ValueError ended the whole consumer. The channel's
# ``max_event_bytes`` setting changes the cap within these bounds.
DEFAULT_MAX_EVENT_BYTES = 4 * 1024 * 1024
MIN_MAX_EVENT_BYTES = 64 * 1024
MAX_MAX_EVENT_BYTES = 64 * 1024 * 1024
OVERSIZED_EVENT = "looper.oversized_event"
_OVERSIZED_HEAD_BYTES = 4096
_FIELD = r'"%s"\s*:\s*"([A-Za-z0-9_.\-]{1,128})"'
_MESSAGE_ID = re.compile((_FIELD % "message_id").encode())
_CHAT_ID = re.compile((_FIELD % "chat_id").encode())
_CHAT_TYPE = re.compile((_FIELD % "chat_type").encode())
_SENDER_ID = re.compile((_FIELD % "sender_id").encode())


def _check_downloaded_path(part: Path, saved: str) -> bool:
    path = (part.parent / saved).resolve()
    if path != part.resolve():
        if path.is_relative_to(part.parent.resolve()) and path.is_file():
            path.unlink()
        return False
    return True


def event_line_cap(value: Any) -> int:
    """The configured ``max_event_bytes`` when it is an integer within bounds; otherwise the default, with one
    warning (a bad value never stops the channel)."""
    if value is None:
        return DEFAULT_MAX_EVENT_BYTES
    if (isinstance(value, int) and not isinstance(value, bool)
            and MIN_MAX_EVENT_BYTES <= value <= MAX_MAX_EVENT_BYTES):
        return value
    logger.warning("ignoring max_event_bytes=%r (an integer from %s to %s); using %s", value,
                   MIN_MAX_EVENT_BYTES, MAX_MAX_EVENT_BYTES, DEFAULT_MAX_EVENT_BYTES)
    return DEFAULT_MAX_EVENT_BYTES


def _oversized_event(over: "_Oversized", limit: int) -> dict[str, Any]:
    """What is known about a skipped line, from its bounded prefix only; a field cut by the prefix is unknown."""
    def field(pattern: re.Pattern[bytes]) -> str:
        found = pattern.search(over.head)
        return found.group(1).decode("ascii") if found else ""

    return {"type": OVERSIZED_EVENT, "message_id": field(_MESSAGE_ID), "chat_id": field(_CHAT_ID),
            "chat_type": field(_CHAT_TYPE), "sender_id": field(_SENDER_ID), "size": over.size, "limit": limit}


class LarkTransportKind(str, Enum):
    CLI = "cli"
    BOT = "bot"


class LarkTransport(Protocol):
    kind: LarkTransportKind
    async def send(self, *, chat_id: str | None = None, user_id: str | None = None,
                   text: str | None = None, markdown: str | None = None,
                   idempotency_key: str | None = None, return_id: bool = False) -> str | None: ...
    async def reply(self, message_id: str, *, text: str | None = None, markdown: str | None = None,
                    idempotency_key: str | None = None, return_id: bool = False,
                    reply_in_thread: bool = False) -> str | None: ...
    async def edit(self, message_id: str, *, text: str | None = None, markdown: str | None = None) -> None: ...
    async def delete(self, message_id: str) -> None: ...
    async def react(self, message_id: str) -> None: ...
    async def upload_file(self, path: Path, *, filename: str | None = None) -> str: ...
    async def send_file(self, file_key: str, *, chat_id: str | None = None, user_id: str | None = None,
                        idempotency_key: str | None = None, return_id: bool = False) -> str | None: ...
    async def download(self, message_id: str, ref: ResourceRef, part: Path, *, max_bytes: int) -> None: ...
    def events(self) -> AsyncIterator[dict[str, Any]]: ...
    async def names(self, open_ids: Iterable[str]) -> dict[str, str]: ...
    def available(self) -> bool: ...
    async def aclose(self) -> None: ...


# All protocol writes require explicit wrappers. Forward only reviewed reads/receive state, so a newly added
# transport write cannot silently bypass the gateway even before it is added to the protocol.
# The card writes of a transport that has cards (``CliTransport``, ``BotTransport``), gated like the text writes.
LARK_CARD_WRITE_METHODS: frozenset[str] = frozenset({
    'send_card', 'reply_card', 'update_card',
    'create_streaming_card', 'stream_card_element_content', 'close_streaming_card',
})
LARK_FILE_WRITE_METHODS: frozenset[str] = frozenset({'upload_file', 'send_file'})
LARK_WRITE_METHODS: frozenset[str] = (
    frozenset({'send', 'reply', 'edit', 'delete', 'react'}) | LARK_CARD_WRITE_METHODS | LARK_FILE_WRITE_METHODS
)
_LARK_READ_ATTRIBUTES = frozenset({'download', 'events', 'names', 'available', 'consumer_started',
                                 'get_message', 'list_messages', 'list_threads', 'list_thread_messages',
                                 'chat_mode', 'user_chat_id', 'cardkit_supported'})  # card authorization checks whether the source chat is direct


def _batch_items(batch: asyncio.Future[dict[str, Any]], message_id: str) -> list[dict[str, Any]] | None:
    """The batch read's answer when it stands for the single read's: the message alone, not recalled (the single
    read says why), and neither a merged forward nor a card; else None."""
    if not batch.done() or batch.cancelled() or batch.exception() is not None:
        return None
    data = batch.result().get("data")
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or len(items) != 1 or not isinstance(item := items[0], dict):
        return None
    if item.get("message_id") != message_id or item.get("deleted") or item.get("msg_type") in {
            "merge_forward", "interactive"}:
        return None
    return items


def _message_item(items: list[dict[str, Any]], message_id: str) -> dict[str, Any]:
    return next((item for item in items if isinstance(item, dict) and item.get("message_id") == message_id), {})


def _read_done(task: asyncio.Future) -> None:
    if not task.cancelled():
        task.exception()


def _pending_write_done(write: asyncio.Future) -> None:
    try:
        write.result()
    except Exception:
        logger.exception("could not persist pending sent Lark thread")


class _Child(Protocol):
    stdin: Any
    returncode: int | None

    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    async def wait(self) -> int: ...


class _Stdin:
    """The write end of a consumer's stdin, closed once so lark-cli sees EOF."""

    def __init__(self, popen: subprocess.Popen[bytes]) -> None:
        self._popen = popen
        self._closed = False

    def is_closing(self) -> bool:
        pipe = self._popen.stdin
        return self._closed or pipe is None or pipe.closed

    def close(self) -> None:
        self._closed = True
        pipe = self._popen.stdin
        if pipe is not None and not pipe.closed:
            pipe.close()


class _OffLoopProcess:
    """A ``Popen`` started off the loop, with stdout and stderr the consumer can iterate.

    The pipes stay in ``Popen`` (detaching them makes its cleanup touch a dead wrapper). The loop only
    ``os.read``s the non-blocking descriptors into ``StreamReader``s; it never calls ``communicate``.
    """

    def __init__(self, popen: subprocess.Popen[bytes]) -> None:
        self._popen = popen
        self._loop = asyncio.get_running_loop()
        self.stdin = _Stdin(popen)
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self._pipes: list[tuple[int, asyncio.StreamReader]] = []
        for pipe, reader in ((popen.stdout, self.stdout), (popen.stderr, self.stderr)):
            if pipe is None:
                continue
            fd = pipe.fileno()
            os.set_blocking(fd, False)
            self._loop.add_reader(fd, self._on_readable, fd, reader)
            self._pipes.append((fd, reader))

    def _on_readable(self, fd: int, reader: asyncio.StreamReader) -> None:
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        if not chunk:
            if not reader.at_eof():
                reader.feed_eof()
            self._loop.remove_reader(fd)
            return
        reader.feed_data(chunk)

    @property
    def returncode(self) -> int | None:
        return self._popen.poll()

    def terminate(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            self._popen.terminate()

    def kill(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            self._popen.kill()

    async def wait(self) -> int:
        """Wait until the child exits. Cancellation stops this wait; it does not kill the child."""
        cancel = threading.Event()

        def poll_until() -> int | None:
            while True:
                code = self._popen.poll()
                if code is not None or cancel.is_set():
                    return code
                cancel.wait(0.05)

        try:
            code = await lark_cli._off_loop(poll_until)
        except asyncio.CancelledError:
            cancel.set()
            raise
        if code is None:
            raise asyncio.CancelledError
        return code

    def close_pipes(self) -> None:
        """Drain what the child already wrote, then close the parent's pipe ends."""
        for fd, reader in self._pipes:
            while True:
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    break
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                reader.feed_data(chunk)
            if not reader.at_eof():
                reader.feed_eof()
            with contextlib.suppress(Exception):
                self._loop.remove_reader(fd)
        for pipe in (self._popen.stdout, self._popen.stderr, self._popen.stdin):
            if pipe is None:
                continue
            with contextlib.suppress(OSError):
                pipe.close()
        self._pipes.clear()


@dataclass(frozen=True)
class _Oversized:
    """A line over the bound: its size and its first bytes (enough to name the message)."""
    size: int
    head: bytes


async def _bounded_lines(reader: asyncio.StreamReader, limit: int) -> AsyncIterator[bytes | _Oversized]:
    """Yield each newline-terminated line of ``reader``; a line longer than ``limit`` bytes is dropped while it
    streams in (never held whole) and reported as one ``_Oversized``. The last line may lack its newline."""
    line = bytearray()
    skipped = 0
    head = b""
    while chunk := await reader.read(65536):
        while chunk:
            end = chunk.find(b"\n")
            piece, chunk = (chunk, b"") if end < 0 else (chunk[:end], chunk[end + 1:])
            if skipped:
                skipped += len(piece)
            else:
                line += piece
                if len(line) > limit:
                    skipped, head = len(line), bytes(line[:_OVERSIZED_HEAD_BYTES])
                    line.clear()
            if end >= 0:
                if skipped:
                    yield _Oversized(skipped, head)
                    skipped = 0
                else:
                    yield bytes(line)
                    line.clear()
    if skipped:
        yield _Oversized(skipped, head)
    elif line:
        yield bytes(line)


async def _spawn_consumer(argv: list[str], env: Mapping[str, str]) -> _OffLoopProcess:
    """Start ``lark-cli event consume`` off the loop thread (see ``lark_cli._spawn``)."""
    popen = await lark_cli._spawn(
        *argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return _OffLoopProcess(popen)


async def _stop_consumer(process: _Child) -> None:
    """Stop ``lark-cli event consume`` the way it asks: close its stdin, then SIGTERM; SIGKILL only if both fail
    (it skips lark-cli's cleanup of the server-side subscription)."""
    if process.returncode is not None:
        return
    for step in ("stdin", "term"):
        try:
            if step == "stdin":
                if process.stdin is not None and not process.stdin.is_closing():
                    process.stdin.close()
            else:
                process.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=_CONSUMER_STOP_GRACE_SEC)
            return
        except asyncio.TimeoutError:
            continue
    try:
        process.kill()
    except ProcessLookupError:
        pass
    # Same grace as the earlier steps. A child that ignores SIGKILL must not leave the caller waiting on it.
    try:
        async with asyncio.timeout(_CONSUMER_STOP_GRACE_SEC):  # wait_for would drop a cancel arriving with the exit
            await process.wait()
    except asyncio.TimeoutError:
        return


class CliTransport:
    """Send through lark-cli and consume one event subprocess per connection."""

    kind = LarkTransportKind.CLI

    def __init__(self, profile: str = "", *, max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES) -> None:
        self._profile = profile
        self._max_event_bytes = max_event_bytes
        self.consumer_started = asyncio.Event()
        self._history_chat_types: dict[str, str] = {}
        self.on_thread_activity: Callable[[str, str], Awaitable[None]] | None = None
        self.thread_inbox: LarkInbox | None = None
        self._card_events_seen: dict[str, None] = {}
        self._user_chats: dict[str, str] = {}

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

    async def _history_chat_type(self, chat_id: str) -> str:
        # History omits chat mode. Never infer p2p from a missing mention: that would admit group chatter.
        if chat_id not in self._history_chat_types:
            info = await lark_cli.run_json([
                *lark_cli._base(self._profile), "api", "GET", f"/open-apis/im/v1/chats/{chat_id}", "--as", "bot"])
            mode = (info.get("data") or {}).get("chat_mode")
            if mode not in {"group", "p2p", "topic"}:
                raise lark_cli.LarkCliError("history chat mode is unavailable to the bot")
            self._history_chat_types[chat_id] = "p2p" if mode == "p2p" else "group"
        return self._history_chat_types[chat_id]

    async def list_messages(self, chat_id: str, *, start: float, end: float,
                            page_token: str = "") -> dict[str, Any]:
        chat_type = await self._history_chat_type(chat_id)
        result = await lark_cli.run_json(lark_cli.history_command(
            chat_id, start=start, end=end, page_token=page_token, profile=self._profile))
        return {**self._history_page(result), "chat_type": chat_type}

    @staticmethod
    def _history_page(result: dict[str, Any]) -> dict[str, Any]:
        page = result.get("data", result)
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise lark_cli.LarkCliError("history did not return a message page")
        return {**page, "messages": [CliTransport._history_message(message) for message in page["items"]]}

    @staticmethod
    def _history_message(message: dict[str, Any]) -> dict[str, Any]:
        # Use the live renderer while preserving the raw history routing fields.
        from .lark_stream import _render

        kind = message["msg_type"]
        mentions = [{**mention, "key": mention.get("key") or "", "name": mention.get("name") or ""}
                    for mention in message.get("mentions") or []]
        content = (message.get("body") or {}).get("content") or ""
        if kind == "text":
            try:
                body = json.loads(content) if content else {}
            except (ValueError, TypeError):
                body = {}
            content = body.get("text") if isinstance(body, dict) else ""
            content = content if isinstance(content, str) else ""
            for mention in sorted(mentions, key=lambda item: len(item["key"]), reverse=True):
                if mention["key"]:
                    content = content.replace(mention["key"], "@" + mention["name"])
        else:
            content = _render(kind, content, mentions)
        return {**message, "content": content, "mentions": mentions,
                "thread_replies": [CliTransport._history_message(reply)
                                   for reply in message.get("thread_replies") or []]}

    async def list_threads(self, chat_id: str, *, page_token: str = "") -> dict[str, Any]:
        if await self._history_chat_type(chat_id) == "p2p":
            return {"roots": [], "has_more": False}
        result = await lark_cli.run_json(lark_cli.thread_roots_command(
            chat_id, page_token=page_token, profile=self._profile))
        page = result.get("data", result)
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise lark_cli.LarkCliError("history did not return a thread root page")
        # Keep every root's time, including roots without a thread, for the age cutoff.
        return {**page, "roots": page["items"][:50]}

    async def list_thread_messages(self, thread_id: str, *, page_token: str = "") -> dict[str, Any]:
        result = await lark_cli.run_json(lark_cli.thread_history_command(
            thread_id, page_token=page_token, profile=self._profile))
        return {**self._history_page(result), "chat_type": "group"}

    async def get_message(self, message_id: str, *, timeout: float) -> list[dict[str, Any]]:
        """The message's raw items as the bot reads it: a merged forward first, then its children (each naming it in
        ``upper_message_id``). The batch read runs beside that read and answers instead when it returns the
        message, not recalled, and it is neither a merged forward (whose children only the single read returns) nor
        a card; otherwise the single read answers (``_read_message``)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        single = asyncio.ensure_future(self._read_message(message_id, timeout=timeout))
        batch = asyncio.ensure_future(lark_cli.run_json(lark_cli.batch_message_command(
            message_id, profile=self._profile), timeout=min(timeout, READ_FIRST_SECONDS)))
        async with asyncio.timeout_at(deadline):
            try:
                await asyncio.wait((single, batch), return_when=asyncio.FIRST_COMPLETED)
                items = None if single.done() else _batch_items(batch, message_id)
                if items is None:
                    items = await asyncio.shield(single)
            finally:
                for task in (single, batch):
                    task.add_done_callback(_read_done)
                    task.cancel()  # lark-cli's process is killed (``lark_cli.run``)
            await asyncio.wait((single, batch))
        if (inbox := self.thread_inbox) is not None:
            item = _message_item(items, message_id)
            if thread_id := item.get("thread_id"):
                try:
                    async with asyncio.timeout_at(deadline):
                        if route := await inbox.pending_sent_route(message_id):
                            known_chat, parent_id = route
                            chat_id = item.get("chat_id") or known_chat
                            remaining = deadline - loop.time()
                            if not chat_id and parent_id and remaining > 0:
                                parent = asyncio.create_task(self._read_message(parent_id, timeout=remaining))
                                parent.add_done_callback(_read_done)
                                try:
                                    parent_items = await asyncio.shield(parent)
                                finally:
                                    if not parent.done():
                                        parent.cancel()
                                chat_id = _message_item(parent_items, parent_id).get("chat_id")
                            if chat_id:
                                await inbox.finish_sent_thread(message_id, chat_id, thread_id, time.time())
                except Exception:
                    logger.debug("could not resolve pending sent Lark thread", exc_info=True)
        return items

    async def _read_message(self, message_id: str, *, timeout: float) -> list[dict[str, Any]]:
        """The single read (``GET /open-apis/im/v1/messages/{id}``). When it fails or times out, the rest of
        ``timeout`` goes to ``+messages-mget``, whose item has lark-cli's rendering (``rendered``: a merged forward
        as one block) and the sender's ``name``; when that fails too, the first failure is raised."""
        started = time.monotonic()
        try:
            answer = await lark_cli.run_json(lark_cli.message_command(message_id, profile=self._profile),
                                             timeout=min(timeout, READ_FIRST_SECONDS))
            items = answer.get("data", answer).get("items")
            if not isinstance(items, list):
                raise lark_cli.LarkCliError("the message read returned no items")
            return items
        except lark_cli.LarkCliError as first:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise
            try:
                answer = await lark_cli.run_json(lark_cli.mget_command(message_id, profile=self._profile),
                                                 timeout=remaining)
            except lark_cli.LarkCliError:
                raise first from None
            messages = (answer.get("data") or {}).get("messages") if isinstance(answer.get("data"), dict) else None
            if not isinstance(messages, list):
                raise first from None
            return [{"message_id": item.get("message_id") or "", "msg_type": item.get("msg_type") or "",
                     "create_time": item.get("create_time") or "", "sender": item.get("sender") or {},
                     "deleted": bool(item.get("deleted")), "rendered": str(item.get("content") or "")}
                    for item in messages if isinstance(item, dict)]

    async def send(self, *, chat_id: str | None = None, user_id: str | None = None,
                   text: str | None = None, markdown: str | None = None,
                   idempotency_key: str | None = None, return_id: bool = False) -> str | None:
        try:
            argv = lark_cli.send_command(
                chat_id=chat_id, user_id=user_id, text=text, markdown=markdown, profile=self._profile,
                idempotency_key=idempotency_key)
        except ValueError as exc:
            raise lark_cli.LarkCliError(str(exc), not_sent=True) from exc
        return await self._message(argv, return_id=return_id, resolve_thread=chat_id is not None, chat_id=chat_id,
                                   user_id=user_id)

    async def reply(self, message_id: str, *, text: str | None = None, markdown: str | None = None,
                    idempotency_key: str | None = None, return_id: bool = False,
                    reply_in_thread: bool = False, chat_id: str | None = None) -> str | None:
        try:
            argv = lark_cli.reply_command(
                message_id, text=text, markdown=markdown, profile=self._profile,
                idempotency_key=idempotency_key, reply_in_thread=reply_in_thread)
        except ValueError as exc:
            raise lark_cli.LarkCliError(str(exc), not_sent=True) from exc
        return await self._message(argv, return_id=return_id, resolve_thread=True, chat_id=chat_id,
                                   parent_id=message_id)

    async def _sent_thread_item(self, message_id: str) -> dict[str, Any]:
        async def read() -> dict[str, Any]:
            async with asyncio.timeout(SENT_THREAD_READ_SECONDS):
                items = await self.get_message(message_id, timeout=SENT_THREAD_READ_SECONDS)
            item = _message_item(items, message_id)
            # The formatted fallback can return the content without routing metadata.
            if not (item.get("chat_id") or item.get("thread_id")):
                raise lark_cli.LarkCliError("the sent message read returned no routing metadata")
            return item

        # Retry the read once, even when the CLI reports a platform failure without a timeout subtype.
        try:
            return await read()
        except (lark_cli.LarkCliError, TimeoutError):
            return await read()

    async def _message(self, argv: list[str], *, return_id: bool, resolve_thread: bool = False,
                       chat_id: str | None = None, parent_id: str = "", user_id: str | None = None) -> str | None:
        """Remember successful thread sends without turning a bookkeeping error into a send retry."""
        from .base import note_transport_accepted

        inbox, on_activity = self.thread_inbox, self.on_thread_activity
        if return_id or inbox is not None or on_activity is not None:
            answer = await lark_cli.run_json(argv, keep_result=True)
            sent_id = lark_cli.sent_message_id(answer)
            # The platform has the message. Thread bookkeeping below is another await a stop can land on.
            note_transport_accepted(sent_id)
            data = answer.get("data")
            if not isinstance(data, dict):
                data = answer
            if user_id and isinstance(sent_chat := data.get("chat_id"), str) and sent_chat:
                self._note_user_chat(user_id, sent_chat)
            if inbox is not None or on_activity is not None:
                known_chat = data.get("chat_id") or chat_id
                thread_id = data.get("thread_id")
                try:
                    # Some shortcut versions return only the sent id and chat, omitting thread metadata.
                    if resolve_thread and not (thread_id and known_chat) and sent_id:
                        data = await self._sent_thread_item(sent_id)
                    known_chat = data.get("chat_id") or known_chat
                    thread_id = data.get("thread_id") or thread_id
                    if known_chat and thread_id:
                        if inbox is not None:
                            await asyncio.shield(inbox.finish_sent_thread(sent_id, known_chat, thread_id, time.time()))
                        elif on_activity is not None:
                            await on_activity(known_chat, thread_id)
                except asyncio.CancelledError:
                    if inbox is not None and sent_id and resolve_thread and not (known_chat and thread_id):
                        # The inbox submits eagerly and owns the write even after the caller exits.
                        inbox.defer_sent_thread(sent_id, known_chat or "", parent_id).add_done_callback(_pending_write_done)
                    raise
                except Exception:
                    thread_id = None
                    logger.warning("could not remember sent Lark thread", exc_info=True)
                if inbox is not None and sent_id and resolve_thread and not (known_chat and thread_id):
                    write = inbox.defer_sent_thread(sent_id, known_chat or "", parent_id)
                    try:
                        await asyncio.shield(write)
                    except asyncio.CancelledError:
                        write.add_done_callback(_pending_write_done)
                        raise
                    except Exception:
                        logger.exception("could not persist pending sent Lark thread")
            from .lark_quote import capture_sent

            if data.get("message_id") == sent_id:
                capture_sent(data)
            return sent_id if return_id else None
        raw = await lark_cli.run(argv, keep_result=True)
        note_transport_accepted()
        if user_id and raw:
            try:
                answer = json.loads(raw)
            except (ValueError, TypeError):
                answer = None
            if isinstance(answer, dict):
                data = answer.get("data") if isinstance(answer.get("data"), dict) else answer
                if isinstance(sent_chat := data.get("chat_id"), str) and sent_chat:
                    self._note_user_chat(user_id, sent_chat)
        return None

    async def edit(self, message_id: str, *, text: str | None = None, markdown: str | None = None) -> None:
        await lark_cli.run(lark_cli.edit_command(message_id, text=text, markdown=markdown, profile=self._profile))

    async def delete(self, message_id: str) -> None:
        await lark_cli.run(lark_cli.delete_command(message_id, profile=self._profile))

    async def react(self, message_id: str) -> None:
        await lark_cli.run(lark_cli.reaction_command(message_id, profile=self._profile))

    async def upload_file(self, path: Path, *, filename: str | None = None) -> str:
        """Upload a file strictly as the bot via ``lark-cli im files create --as bot``."""
        try:
            argv = lark_cli.upload_file_command(path.name, profile=self._profile)
        except ValueError as exc:
            raise lark_cli.LarkCliError(str(exc), not_sent=True) from exc
        answer = await lark_cli.run_json(argv, timeout=30.0, cwd=path.parent)
        file_key = lark_cli.uploaded_file_key(answer)
        if not file_key:
            raise lark_cli.LarkCliError("lark-cli did not return a file_key")
        return file_key

    async def send_file(self, file_key: str, *, chat_id: str | None = None, user_id: str | None = None,
                        idempotency_key: str | None = None, return_id: bool = False) -> str | None:
        """Send an uploaded file strictly as the bot via ``lark-cli im +messages-send --as bot``."""
        try:
            argv = lark_cli.send_file_command(
                file_key, chat_id=chat_id, user_id=user_id, profile=self._profile, idempotency_key=idempotency_key)
        except ValueError as exc:
            raise lark_cli.LarkCliError(str(exc), not_sent=True) from exc
        return await self._message(
            argv, return_id=return_id, resolve_thread=chat_id is not None, chat_id=chat_id, user_id=user_id)

    async def send_card(self, card: dict[str, Any], *, chat_id: str | None = None, user_id: str | None = None,
                        idempotency_key: str | None = None) -> tuple[str | None, str | None]:
        """Send an interactive card as the bot: the message it became and its chat."""
        try:
            argv = lark_cli.send_card_command(card, chat_id=chat_id, user_id=user_id, profile=self._profile,
                                              idempotency_key=idempotency_key)
        except ValueError as exc:
            raise lark_cli.LarkCliError(str(exc), not_sent=True) from exc
        sent_id, sent_chat = self._sent_card(await lark_cli.run_json(argv, keep_result=True))
        if user_id is not None:
            self._note_user_chat(user_id, sent_chat)
        return sent_id, sent_chat

    async def reply_card(self, message_id: str, card: dict[str, Any], *, idempotency_key: str | None = None,
                         reply_in_thread: bool = False) -> tuple[str | None, str | None]:
        try:
            argv = lark_cli.reply_card_command(message_id, card, profile=self._profile,
                                               idempotency_key=idempotency_key, reply_in_thread=reply_in_thread)
        except ValueError as exc:
            raise lark_cli.LarkCliError(str(exc), not_sent=True) from exc
        return self._sent_card(await lark_cli.run_json(argv, keep_result=True))

    @staticmethod
    def _sent_card(answer: dict[str, Any]) -> tuple[str | None, str | None]:
        data = answer.get("data") if isinstance(answer.get("data"), dict) else answer
        chat = data.get("chat_id") if isinstance(data, dict) else None
        return lark_cli.sent_message_id(answer), str(chat) if chat else None

    async def update_card(self, message_id: str, card: dict[str, Any]) -> None:
        """Replace a card the bot sent (everyone in the chat sees the new one)."""
        await lark_cli.run(lark_cli.update_card_command(message_id, card, profile=self._profile))

    async def chat_mode(self, chat_id: str) -> str | None:
        """A chat's mode as the platform says it (``p2p``, ``group``, ``topic``)."""
        info = await lark_cli.run_json([
            *lark_cli._base(self._profile), "api", "GET", f"/open-apis/im/v1/chats/{quote(chat_id, safe='')}",
            "--as", "bot"])
        data = info.get("data")
        return data.get("chat_mode") if isinstance(data, dict) else None

    async def download(self, message_id: str, ref: ResourceRef, part: Path, *, max_bytes: int) -> None:
        answer = await lark_cli.run_json(lark_cli.resource_command(
            message_id, ref.key, ref.kind.value, part.name, profile=self._profile), timeout=30, cwd=part.parent)
        data = answer.get("data")
        saved = data.get("saved_path") if isinstance(data, dict) else None
        if not isinstance(saved, str) or not saved:
            raise lark_cli.LarkCliError("lark-cli did not say where it saved the resource")
        if not await asyncio.to_thread(_check_downloaded_path, part, saved):
            raise lark_cli.LarkCliError("lark-cli saved the resource somewhere else")

    async def names(self, open_ids: Iterable[str]) -> dict[str, str]:
        return await lark_cli.names(open_ids, self._profile or None)

    def available(self) -> bool:
        from .lark import _check_lark_cli_available

        return _check_lark_cli_available()

    async def aclose(self) -> None:
        self._history_chat_types.clear()

    def _card_press(self, line: str) -> dict[str, Any] | None:
        """One press as the adapter's ``_card_action`` takes it, or None for a line that is not a press of one of
        our buttons (not JSON, no ``looper`` value in ``action_value``) or one seen before (by ``event_id``)."""
        try:
            raw = json.loads(line)
            action = raw.get("action_value")
            value = (json.loads(action) if isinstance(action, str) else action).get("looper")
        except (ValueError, AttributeError):
            logger.debug("skipping a card event that is not a press of our buttons")
            return None
        if not isinstance(value, str) or not value:
            return None
        event_id = raw.get("event_id")
        if isinstance(event_id, str) and event_id:
            if event_id in self._card_events_seen:
                return None
            self._card_events_seen[event_id] = None
            while len(self._card_events_seen) > _CARD_EVENTS_KEPT:
                del self._card_events_seen[next(iter(self._card_events_seen))]
        return {"type": lark_cli.CARD_EVENT, "event_id": event_id if isinstance(event_id, str) else "",
                "operator_id": str(raw.get("operator_id") or ""), "chat_id": str(raw.get("chat_id") or ""),
                "message_id": str(raw.get("message_id") or ""), "value": value}

    async def card_events(self) -> AsyncIterator[dict[str, Any]]:
        """The presses one card consumer reports, until it ends; the process is stopped whenever this ends."""
        process = await _spawn_consumer(lark_cli.card_consume_command(self._profile), lark_cli.environment())
        assert process.stdout is not None and process.stderr is not None
        stderr_tail: deque[str] = deque(maxlen=_CONSUMER_STDERR_LINES)

        async def _read_stderr() -> None:
            assert process.stderr is not None
            async for raw in process.stderr:
                text = raw.decode("utf-8", errors="replace").strip()
                if text:
                    stderr_tail.append(text[:300])

        stderr_task = asyncio.create_task(_read_stderr())
        stopped = False
        try:
            async for raw_line in _bounded_lines(process.stdout, self._max_event_bytes):
                if isinstance(raw_line, _Oversized):
                    continue  # a press is small; a line over the cap is not one
                line = raw_line.decode("utf-8", errors="replace").strip()
                if line and (press := self._card_press(line)) is not None:
                    yield press
        except (asyncio.CancelledError, GeneratorExit):
            stopped = True
            raise
        finally:
            await _stop_consumer(process)
            close_pipes = getattr(process, "close_pipes", None)
            if close_pipes is not None:
                close_pipes()
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            if not stopped and stderr_tail:
                logger.warning("lark card consumer stopped (exit %s); its last output: %s",
                               process.returncode, " | ".join(stderr_tail))

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        """Keep stdin open until cancellation, then let lark-cli end its subscription."""
        self.consumer_started.clear()
        process = await _spawn_consumer(lark_cli.consume_command(self._profile), lark_cli.environment())
        assert process.stdout is not None and process.stderr is not None
        stderr_tail: deque[str] = deque(maxlen=_CONSUMER_STDERR_LINES)

        async def _read_stderr() -> None:
            assert process.stderr is not None
            async for raw in process.stderr:
                text = raw.decode("utf-8", errors="replace").strip()
                if text:
                    if text == f"[event] ready event_key={lark_cli.RECEIVE_EVENT}":
                        self.consumer_started.set()
                    stderr_tail.append(text[:300])

        stderr_task = asyncio.create_task(_read_stderr())
        stopped = False
        try:
            async for raw_line in _bounded_lines(process.stdout, self._max_event_bytes):
                read_at = datetime.now(timezone.utc).isoformat() if chat_settings.metrics_enabled() else None
                if isinstance(raw_line, _Oversized):
                    # Handed to the channel, which fetches the message by id (or tells the sender); never silent.
                    yield _oversized_event(raw_line, self._max_event_bytes)
                    continue
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                    # Older CLIs may omit the ready marker; a live event also proves subscription.
                    if isinstance(event, dict) and event.get("type") == lark_cli.RECEIVE_EVENT:
                        self.consumer_started.set()
                        if read_at is not None:
                            event["_lark_stdout_read_at"] = read_at
                    yield event
                except Exception:
                    logger.debug("skipping non-JSON lark event line")
        except (asyncio.CancelledError, GeneratorExit):
            stopped = True
            raise
        finally:
            self.consumer_started.clear()
            await _stop_consumer(process)
            close_pipes = getattr(process, "close_pipes", None)
            if close_pipes is not None:
                close_pipes()
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            if not stopped and stderr_tail:
                logger.warning("lark event consumer stopped (exit %s); its last output: %s",
                               process.returncode, " | ".join(stderr_tail))



@dataclass
class _MessageScope:
    message_id: str
    source: str = "answer"
    chat: str | None = None
    durable: bool = True
    part: int = 0
    answer_preview: str | None = None
    answer_outbox: bool | None = None


class OutboundDeliveryError(lark_cli.LarkCliError):
    """Keep the outbox receipt's refusal/unknown distinction for existing callers."""

    def __init__(self, receipt: Any) -> None:
        from .base import PostOutcome

        super().__init__(receipt.error or "outbound delivery is still pending",
                         code=230011 if receipt.parent_gone else None)
        self.receipt = receipt
        self._rejected = receipt.result is PostOutcome.REJECTED

    @property
    def refused(self) -> bool:
        return self._rejected


class GatedLarkTransport:
    """One switch for both Lark transports; reads keep the inner transport's behavior."""

    def __init__(self, inner: LarkTransport, gateway: Any, *, enabled: Callable[[], bool],
                 outbox: Any = None) -> None:
        self.inner = inner
        self.startup_gate: OutboundStartupGate | None = None
        self.gateway = gateway
        self.outbox = outbox
        self._enabled = enabled
        self._scope: ContextVar[_MessageScope | None] = ContextVar("lark_outbound_scope", default=None)

    @property
    def kind(self) -> LarkTransportKind | None:
        return getattr(self.inner, "kind", None)

    async def _wait_for_startup(self, operation: str) -> None:
        if self.startup_gate is not None:
            await self.startup_gate.wait(f"{self.gateway.channel_id}.{operation}")

    def __getattr__(self, name: str) -> Any:
        if name in LARK_WRITE_METHODS or name not in _LARK_READ_ATTRIBUTES:
            raise AttributeError(f"{type(self).__name__} has no gated method {name!r}")
        return getattr(self.inner, name)

    @contextmanager
    def message_scope(self, message_id: str, *, source: str = "answer", chat: str | None = None,
                      durable: bool = True):
        token = self._scope.set(_MessageScope(message_id, source, chat, durable))
        try:
            yield
        finally:
            self._scope.reset(token)

    @contextmanager
    def answer_body(self, preview: str | None, *, outbox: bool | None = None):
        scope = self._scope.get()
        if scope is None:
            yield
            return
        scope.answer_preview, scope.answer_outbox = preview, outbox
        try:
            yield
        finally:
            scope.answer_preview = scope.answer_outbox = None

    async def _message(self, kind: str, body: dict[str, Any], reply_to: str | None = None) -> str | None:
        from .base import current_transport_receipt
        from .outbound import body_post_retry, derived_key, durable_post

        if body.get("idempotency_key") is not None:
            try:
                body["idempotency_key"] = lark_cli.normalize_key(body["idempotency_key"])
            except ValueError as exc:
                raise lark_cli.LarkCliError(str(exc), not_sent=True) from exc

        async def direct():
            if reply_to is not None:
                return await self.inner.reply(reply_to, **body)
            return await self.inner.send(**body)

        await self._wait_for_startup(kind)
        scope = self._scope.get()
        enabled = scope.answer_outbox if scope is not None and scope.answer_outbox is not None else self._enabled()
        if durable_post.get() and self.outbox is None:
            from .base import PostOutcome, PostReceipt

            raise OutboundDeliveryError(PostReceipt(False, outcome=PostOutcome.UNKNOWN, error="outbox unavailable"))
        if not enabled and not durable_post.get():
            return await direct()
        if scope is not None and not scope.durable:
            body["idempotency_key"] = body.get("idempotency_key") or derived_key(
                self.gateway.channel_id, f"status:{scope.message_id}", scope.part)
            scope.part += 1
            return await self.gateway.write(kind, direct, keyed=True)
        if self.outbox is None:
            return await self.gateway.write(kind, direct, keyed=bool(body.get("idempotency_key")))
        scope = scope or _MessageScope(str(uuid4()))
        key = body.get("idempotency_key") or derived_key(self.gateway.channel_id, scope.message_id, scope.part)
        scope.part += 1
        chat = scope.chat or body.get("chat_id") or body.get("user_id") or reply_to
        payload = {k: v for k, v in body.items() if k not in {"idempotency_key", "return_id"} and v is not None}
        wait_for_terminal = scope.answer_preview is not None
        if wait_for_terminal:
            payload["answer_preview"] = scope.answer_preview
        opts = {"wait_for_terminal": True} if wait_for_terminal else {}
        retry_rejected = True if durable_post.get() else body_post_retry.get()
        if retry_rejected is not None:
            opts.update(require_persistence=True, retry_rejected=retry_rejected)
        with self.outbox.track_transport_receipt(key, current_transport_receipt()):
            receipt = await self.outbox.send(kind, chat, payload, reply_to, key, scope.source, **opts)
        if not receipt.success:
            raise OutboundDeliveryError(receipt)
        return receipt.external_ids[0] if body.get("return_id") and receipt.external_ids else None

    def skip_message_part(self) -> None:
        """Keep the next outbox key in position when the journal already recorded a send."""
        scope = self._scope.get()
        if scope is not None and self._enabled() and self.outbox is not None:
            scope.part += 1

    async def send(self, **kwargs: Any) -> str | None:
        return await self._message("send", kwargs)

    async def reply(self, message_id: str, **kwargs: Any) -> str | None:
        return await self._message("reply", kwargs, message_id)

    async def edit(self, message_id: str, **kwargs: Any) -> None:
        await self._wait_for_startup("edit")
        if not self._enabled():
            return await self.inner.edit(message_id, **kwargs)
        await self.gateway.edit(message_id, lambda: self.inner.edit(message_id, **kwargs))

    async def delete(self, message_id: str) -> None:
        from .outbound import WriteKind

        await self._wait_for_startup("delete")
        if not self._enabled():
            return await self.inner.delete(message_id)
        await self.gateway.write(WriteKind.DELETE, lambda: self.inner.delete(message_id))

    async def aclose(self) -> None:
        await self.gateway.stop()
        await self.inner.aclose()

    async def send_card(self, card: dict[str, Any], **kwargs: Any) -> tuple[str | None, str | None]:
        await self._wait_for_startup("send_card")
        if not self._enabled():
            return await self.inner.send_card(card, **kwargs)
        return await self.gateway.write("send", lambda: self.inner.send_card(card, **kwargs),
                                        keyed=kwargs.get("idempotency_key") is not None)

    async def reply_card(self, message_id: str, card: dict[str, Any], **kwargs: Any) -> tuple[str | None, str | None]:
        await self._wait_for_startup("reply_card")
        if not self._enabled():
            return await self.inner.reply_card(message_id, card, **kwargs)
        return await self.gateway.write("reply", lambda: self.inner.reply_card(message_id, card, **kwargs),
                                        keyed=kwargs.get("idempotency_key") is not None)

    async def update_card(self, message_id: str, card: dict[str, Any]) -> None:
        await self._wait_for_startup("update_card")
        if not self._enabled():
            return await self.inner.update_card(message_id, card)
        await self.gateway.edit(message_id, lambda: self.inner.update_card(message_id, card))

    async def create_streaming_card(self, card_json: dict[str, Any]) -> str:
        await self._wait_for_startup("create_streaming_card")
        if not self._enabled():
            return await self.inner.create_streaming_card(card_json)
        return await self.gateway.write("send", lambda: self.inner.create_streaming_card(card_json), keyed=False)

    async def stream_card_element_content(
        self, card_id: str, element_id: str, content: str, sequence: int,
    ) -> None:
        await self._wait_for_startup("stream_card_element_content")
        if not self._enabled():
            return await self.inner.stream_card_element_content(card_id, element_id, content, sequence)
        await self.gateway.write(
            "edit",
            lambda: self.inner.stream_card_element_content(card_id, element_id, content, sequence),
            keyed=True,
        )

    async def close_streaming_card(
        self, card_id: str, settings_json: dict[str, Any], sequence: int,
    ) -> None:
        await self._wait_for_startup("close_streaming_card")
        if not self._enabled():
            return await self.inner.close_streaming_card(card_id, settings_json, sequence)
        await self.gateway.write(
            "edit",
            lambda: self.inner.close_streaming_card(card_id, settings_json, sequence),
            keyed=True,
        )

    async def react(self, message_id: str) -> None:
        await self._wait_for_startup("react")
        if not self._enabled():
            return await self.inner.react(message_id)
        await self.gateway.write("react", lambda: self.inner.react(message_id))

    async def upload_file(self, path: Path, *, filename: str | None = None) -> str:
        await self._wait_for_startup("upload_file")
        if not self._enabled():
            return await self.inner.upload_file(path, filename=filename)
        return await self.gateway.write("send", lambda: self.inner.upload_file(path, filename=filename), keyed=False)

    async def send_file(self, file_key: str, **kwargs: Any) -> str | None:
        await self._wait_for_startup("send_file")
        if not self._enabled():
            return await self.inner.send_file(file_key, **kwargs)
        return await self.gateway.write(
            "send", lambda: self.inner.send_file(file_key, **kwargs), keyed=kwargs.get("idempotency_key") is not None)
