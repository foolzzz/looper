"""lark-cli as the Lark channel's transport: its commands, the bot it acts as, and contact lookups.

lark-cli chooses the app, and so the bot, through a profile of its own
configuration; the channel's optional ``profile`` is passed as ``--profile`` on
every call, and without one lark-cli's active profile is used. Open_ids are
per app, so the sender allowlist records the app it was made for
(``allowlist_app_id``) and the channel does not start under another one.

Only read calls run here besides the adapter's receive, send, reply and reaction: ``whoami``,
the bot's info (``api GET /open-apis/bot/v3/info --as bot``), the history and the messages a message quotes
(``api GET /open-apis/im/v1/messages... --as bot``, ``im +messages-mget --as bot``) and
``contact +search-user --as user``; nothing reads lark-cli's configuration
file, which holds the app secret.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ... import child_env
from .markdown_images import neutralize_images

logger = logging.getLogger(__name__)

# The event the adapter consumes: a message sent to the bot.
RECEIVE_EVENT = "im.message.receive_v1"
PROFILE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}")
CALL_TIMEOUT_SECONDS = 20.0
# How often a call in another thread looks for cancellation. Short enough that stop() reaps lark-cli promptly,
# long enough that the wait is not a busy loop.
_POLL_SECONDS = 0.05
# A cancelled call waits this long for its reader to kill the child, and a reap waits this long for the child to
# die. The wait is bounded: the loop joins its default executor on shutdown, so a read that never returns would
# keep the process alive. Starts and reads run on a daemon thread instead (``_off_loop``).
_REAP_SECONDS = 2.0
# A start that never returns is a failed start. Long enough for a slow fork; a stuck one ends and is reaped.
_SPAWN_SECONDS = 60.0
IDENTITY_TTL_SECONDS = 30.0
NAMES_TTL_SECONDS = 300.0
SEARCH_MAX = 10
SINGLE_LOOKUPS_MAX = 20


class LarkCliError(RuntimeError):
    """A lark-cli call that failed, with lark-cli's reason, and the Lark API's error code when it gave one."""

    def __init__(self, message: str, *, code: int | None = None, error_type: str | None = None,
                 not_sent: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.error_type = error_type
        self.not_sent = not_sent  # the call never started: nothing reached Lark

    @property
    def refused(self) -> bool:
        """Whether the failure says the platform did not take the request (an API error code, lark-cli's own
        validation, or no start at all): a time-out, a lost or unreadable answer does not."""
        return self.code is not None or self.error_type == "validation" or self.not_sent


class LarkCliOutputError(LarkCliError):
    """A successful lark-cli process whose output cannot be decoded as a JSON object."""


# ``LarkCliError.error_type`` of a call that did not answer in time.
TIMEOUT = "timeout"


# The Lark API's code for a message that cannot be replied to because it is gone: 230011 "The message is recalled."
# (a message deleted through the API counts as recalled), from the reply API's error table:
# https://open.larksuite.com/document/server-docs/im-v1/message/reply
MESSAGE_GONE_CODES = frozenset({230011})


def profile_name(raw: Any) -> str:
    """The channel's ``profile``: ``""`` (lark-cli's active one) or a profile name; raises ``ValueError``."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError("profile must be a lark-cli profile name, or empty for lark-cli's active profile")
    text = raw.strip()
    if text and not PROFILE_PATTERN.fullmatch(text):
        raise ValueError(f"{text[:80]!r} is not a lark-cli profile name (`lark-cli profile list` lists them)")
    return text


def _base(profile: str | None) -> list[str]:
    return ["lark-cli", *(["--profile", profile] if profile else [])]


def consume_command(profile: str | None = None) -> list[str]:
    """The lark-cli argv that streams the messages the bot receives, one JSON object per line."""
    return [*_base(profile), "event", "consume", RECEIVE_EVENT, "--as", "bot"]


# The event a card's button press arrives as; lark-cli itself acknowledges the callback (no toast, no card in the answer).
CARD_EVENT = "card.action.trigger"


def card_consume_command(profile: str | None = None) -> list[str]:
    """The lark-cli argv that streams the presses of the buttons of the bot's cards, one JSON object per line."""
    return [*_base(profile), "event", "consume", CARD_EVENT, "--as", "bot"]


def _card_content(card: Mapping[str, Any]) -> str:
    return json.dumps(card, ensure_ascii=False, separators=(",", ":"))


def send_card_command(card: Mapping[str, Any], *, chat_id: str | None = None, user_id: str | None = None,
                      profile: str | None = None, idempotency_key: str | None = None) -> list[str]:
    """The lark-cli argv that sends, as the bot, the interactive ``card`` (card JSON) to a chat or a user."""
    if (chat_id is None) == (user_id is None):
        raise ValueError("send to exactly one of a chat and a user")
    target = ["--chat-id", chat_id] if chat_id is not None else ["--user-id", user_id]
    return [*_base(profile), "im", "+messages-send", "--as", "bot", *target, "--msg-type", "interactive",
            "--content", _card_content(card), *_key(idempotency_key)]


def reply_card_command(message_id: str, card: Mapping[str, Any], *, profile: str | None = None,
                       idempotency_key: str | None = None, reply_in_thread: bool = False) -> list[str]:
    """The lark-cli argv that answers, as the bot, a message with the interactive ``card``."""
    return [*_base(profile), "im", "+messages-reply", "--as", "bot", "--message-id", message_id,
            "--msg-type", "interactive", "--content", _card_content(card),
            *(["--reply-in-thread"] if reply_in_thread else []), *_key(idempotency_key)]


def update_card_command(message_id: str, card: Mapping[str, Any], *, profile: str | None = None) -> list[str]:
    """The lark-cli argv that replaces, as the bot, the card of a message it sent (``im.messages.patch``: the app's
    own card, sent within the last 14 days, at most 30 KB)."""
    return [*_base(profile), "im", "messages", "patch", "--as", "bot",
            "--params", json.dumps({"message_id": message_id}),
            "--data", json.dumps({"content": _card_content(card)}, ensure_ascii=False)]


def history_command(chat_id: str, *, start: float, end: float, page_token: str = "",
                    profile: str | None = None) -> list[str]:
    # Raw history keeps parent/root ids that the formatted shortcut discards.
    params = {"container_id_type": "chat", "container_id": chat_id,
              "start_time": str(int(start)), "end_time": str(math.ceil(end)),
              "sort_type": "ByCreateTimeAsc", "page_size": 50}
    if page_token:
        params["page_token"] = page_token
    return [*_base(profile), "api", "GET", "/open-apis/im/v1/messages", "--as", "bot",
            "--params", json.dumps(params)]


def thread_roots_command(chat_id: str, *, page_token: str = "", profile: str | None = None) -> list[str]:
    # The adapter stops at roots older than 24 hours; our older active threads are stored separately.
    params = {"container_id_type": "chat", "container_id": chat_id,
              "sort_type": "ByCreateTimeDesc", "page_size": 50}
    if page_token:
        params["page_token"] = page_token
    return [*_base(profile), "api", "GET", "/open-apis/im/v1/messages", "--as", "bot",
            "--params", json.dumps(params)]


def thread_history_command(thread_id: str, *, page_token: str = "", profile: str | None = None) -> list[str]:
    # Thread containers do not support time filters. Scan newest first and filter locally.
    params = {"container_id_type": "thread", "container_id": thread_id,
              "sort_type": "ByCreateTimeDesc", "page_size": 50}
    if page_token:
        params["page_token"] = page_token
    return [*_base(profile), "api", "GET", "/open-apis/im/v1/messages", "--as", "bot",
            "--params", json.dumps(params)]


def message_command(message_id: str, *, profile: str | None = None) -> list[str]:
    """Read one message as the bot (``GET /open-apis/im/v1/messages/{id}``): a merged forward with its children."""
    return [*_base(profile), "api", "GET", f"/open-apis/im/v1/messages/{quote(message_id, safe='')}", "--as", "bot"]


def batch_message_command(message_id: str, *, profile: str | None = None) -> list[str]:
    """Read one message as the bot through the batch read (``GET /open-apis/im/v1/messages/mget``): the same raw
    item as ``message_command``, without a merged forward's children."""
    return [*_base(profile), "api", "GET", "/open-apis/im/v1/messages/mget", "--as", "bot",
            "--params", json.dumps({"message_ids": message_id})]


def mget_command(message_id: str, *, profile: str | None = None) -> list[str]:
    """Read one message as the bot through lark-cli's shortcut, which renders it (a merged forward as one block)."""
    return [*_base(profile), "im", "+messages-mget", "--as", "bot", "--no-reactions", "--message-ids", message_id]


def send_command(*, chat_id: str | None = None, user_id: str | None = None, text: str | None = None,
                 markdown: str | None = None, profile: str | None = None,
                 idempotency_key: str | None = None) -> list[str]:
    """The lark-cli argv that sends, as the bot, ``text`` or ``markdown`` (a rich-text post that renders it) to a
    chat (``oc_...``) or a user (an open_id, ``ou_...``): exactly one target and one body. With
    ``idempotency_key`` Lark sends one message for the key within an hour; long keys are hashed to fit."""
    if (chat_id is None) == (user_id is None):
        raise ValueError("send to exactly one of a chat and a user")
    if (text is None) == (markdown is None):
        raise ValueError("send exactly one of text and markdown")
    target = ["--chat-id", chat_id] if chat_id is not None else ["--user-id", user_id]
    body = _body(text, markdown)
    return [*_base(profile), "im", "+messages-send", "--as", "bot", *target, *body, *_key(idempotency_key)]


def reply_command(message_id: str, *, text: str | None = None, markdown: str | None = None,
                  profile: str | None = None, idempotency_key: str | None = None,
                  reply_in_thread: bool = False) -> list[str]:
    """The lark-cli argv that answers, as the bot, a message (``om_...``) with ``text`` or ``markdown``: a message in
    the same chat that quotes it; ``idempotency_key`` as for ``send_command``."""
    if (text is None) == (markdown is None):
        raise ValueError("reply with exactly one of text and markdown")
    body = _body(text, markdown)
    return [*_base(profile), "im", "+messages-reply", "--as", "bot", "--message-id", message_id, *body,
            *(["--reply-in-thread"] if reply_in_thread else []), *_key(idempotency_key)]


def _body(text: str | None, markdown: str | None) -> list[str]:
    """The flag and value of a message body. lark-cli reads a value that starts with ``@`` from a file and takes
    ``@@`` for a literal ``@``, so a body that starts with an @-mention gets one more ``@``."""
    flag, value = ("--text", text) if text is not None else ("--markdown", neutralize_images(markdown))
    return [flag, "@" + value if value.startswith("@") else value]


def normalize_key(idempotency_key: str | None) -> str | None:
    if idempotency_key is None:
        return None
    if not idempotency_key:
        raise ValueError("an idempotency key must not be empty")
    if len(idempotency_key) > 50:
        # Preserve existing short keys; hash the full long key identically across processes and restarts.
        idempotency_key = "looper:" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:43]
    return idempotency_key


def _key(idempotency_key: str | None) -> list[str]:
    key = normalize_key(idempotency_key)
    return ["--idempotency-key", key] if key is not None else []


def mention(open_id: str) -> str:
    """How a Markdown message @-mentions the user ``open_id``: Lark shows their name."""
    return f'<at user_id="{open_id}"></at>'


def edit_command(message_id: str, *, text: str | None = None, markdown: str | None = None,
                 profile: str | None = None) -> list[str]:
    """The lark-cli argv that replaces, as the bot, the content of a message it sent (``om_...``) with ``text`` or
    ``markdown``. Feishu edits one message at most 20 times."""
    if (text is None) == (markdown is None):
        raise ValueError("edit with exactly one of text and markdown")
    body = _body(text, markdown)
    return [*_base(profile), "im", "+messages-edit", "--as", "bot", "--message-id", message_id, *body]


def delete_command(message_id: str, *, profile: str | None = None) -> list[str]:
    """The lark-cli argv that recalls/deletes, as the bot, a message it sent (``om_...``)."""
    return [*_base(profile), "api", "DELETE", f"/open-apis/im/v1/messages/{quote(message_id, safe='')}", "--as", "bot"]


def reaction_command(message_id: str, emoji: str = "Get", *, profile: str | None = None) -> list[str]:
    """The lark-cli argv that adds, as the bot, the reaction ``emoji`` (a Feishu emoji type) to a message
    (``om_...``). It needs the app's ``im:message.reactions:write_only`` scope."""
    data = json.dumps({"reaction_type": {"emoji_type": emoji}})
    return [*_base(profile), "im", "reactions", "create", "--as", "bot", "--message-id", message_id, "--data", data]


def resource_command(message_id: str, file_key: str, kind: str, output: str, *,
                     profile: str | None = None) -> list[str]:
    """Download a resource as the bot, confined to a bare output filename."""
    if kind not in {"image", "file"} or not output or output in {".", ".."} or re.search(r"[/\\\x00]", output):
        raise ValueError("resource kind must be image or file and output must be a bare filename")
    return [*_base(profile), "im", "+messages-resources-download", "--as", "bot", "--message-id", message_id,
            "--file-key", file_key, "--type", kind, "--output", output]


def upload_file_command(filename: str, *, file_type: str = "stream", profile: str | None = None) -> list[str]:
    """Upload a local file strictly as the bot (``im files create --as bot``), confined to a bare filename."""
    if not filename or filename in {".", ".."} or re.search(r"[/\\\x00]", filename):
        raise ValueError("filename must be a bare filename")
    if file_type not in {"opus", "mp4", "pdf", "doc", "xls", "ppt", "stream"}:
        raise ValueError(f"unsupported Lark file_type: {file_type!r}")
    data = json.dumps({"file_type": file_type, "file_name": filename}, ensure_ascii=False)
    return [*_base(profile), "im", "files", "create", "--as", "bot", "--data", data, "--file", f"file={filename}"]


def send_file_command(file_key: str, *, chat_id: str | None = None, user_id: str | None = None,
                      profile: str | None = None, idempotency_key: str | None = None) -> list[str]:
    """Send an uploaded file strictly as the bot (``im +messages-send --as bot --msg-type file``)."""
    if (chat_id is None) == (user_id is None):
        raise ValueError("send to exactly one of a chat and a user")
    if not isinstance(file_key, str) or not file_key:
        raise ValueError("file_key must be a nonempty string")
    target = ["--chat-id", chat_id] if chat_id is not None else ["--user-id", user_id]
    content = json.dumps({"file_key": file_key}, ensure_ascii=False, separators=(",", ":"))
    return [*_base(profile), "im", "+messages-send", "--as", "bot", *target, "--msg-type", "file",
            "--content", content, *_key(idempotency_key)]


def uploaded_file_key(answer: Mapping[str, Any]) -> str | None:
    """Extract ``file_key`` from ``im files create`` JSON output."""
    data = answer.get("data") if isinstance(answer.get("data"), Mapping) else answer
    key = data.get("file_key") if isinstance(data, Mapping) else None
    return str(key) if isinstance(key, str) and key else None


def sent_message_id(answer: Mapping[str, Any]) -> str | None:
    """The id of the message ``+messages-send`` or ``+messages-reply`` sent, from its JSON answer."""
    data = answer.get("data") if isinstance(answer.get("data"), Mapping) else answer
    message_id = data.get("message_id") if isinstance(data, Mapping) else None
    return str(message_id) if message_id else None


def whoami_command(profile: str | None = None) -> list[str]:
    return [*_base(profile), "whoami"]


def bot_info_command(profile: str | None = None) -> list[str]:
    return [*_base(profile), "api", "GET", "/open-apis/bot/v3/info", "--as", "bot"]


def search_command(*, query: str | None = None, open_ids: Iterable[str] = (), profile: str | None = None
                   ) -> list[str]:
    """``contact +search-user --as user`` by keyword (a name or an email) or by open_ids (at most 100)."""
    argv = [*_base(profile), "contact", "+search-user", "--as", "user"]
    if query is not None:
        argv += ["--query", query, "--page-size", str(SEARCH_MAX)]
    ids = list(open_ids)
    if ids:
        argv += ["--user-ids", ",".join(ids)]
    return argv


def failure(stderr: bytes | str) -> str:
    """lark-cli's reason for a failed call: its JSON error's message, with the scopes it reports missing
    (``missing_scopes``, ``required_scope``), else the tail of what it printed."""
    text = (stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr).strip()
    try:
        error = json.loads(text).get("error")
    except (ValueError, AttributeError):
        error = None
    message = error.get("message") if isinstance(error, Mapping) else None
    if not message:
        return text[-300:]
    message = str(message)
    scopes: list[str] = []
    for key in ("missing_scopes", "required_scope"):
        value = error.get(key)
        scopes += [str(scope) for scope in (value if isinstance(value, list) else [value]) if scope]
    unnamed = [scope for scope in dict.fromkeys(scopes) if scope not in message]
    return f"{message} (missing scope: {', '.join(unnamed)})" if unnamed else message


def failure_code(stderr: bytes | str) -> int | None:
    """The Lark API's error code in lark-cli's JSON error (``error.code``); None when it printed none."""
    text = (stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr).strip()
    try:
        code = json.loads(text).get("error", {}).get("code")
    except (ValueError, AttributeError):
        return None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _error_type(error: Mapping[str, Any]) -> str | None:
    """lark-cli's error type; ``TIMEOUT`` for the platform's own time-out (``"subtype": "timeout"``)."""
    return TIMEOUT if error.get("subtype") == "timeout" else error.get("type")


# lark-cli classifies a failure before the request is written as ``network`` with one of these subtypes
# (errs/subtypes.go, classifyNetworkSubtype). ``transport`` is the fallback and includes connection refused
# and a reset after the request may already have been written, so it does not prove the send did not happen.
_UNSENT_NETWORK = frozenset({"dns", "tls"})


def _parsed_error(payload: bytes | str | Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """lark-cli's ``error`` object, or None when the output has none."""
    if isinstance(payload, Mapping):
        error = payload.get("error") if "error" in payload else payload
    else:
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else (payload or "")
        try:
            parsed = json.loads(text)
        except (ValueError, AttributeError):
            return None
        error = parsed.get("error") if isinstance(parsed, Mapping) else None
    return error if isinstance(error, Mapping) else None


def _unsent_network(error: Mapping[str, Any] | None) -> bool:
    """Whether lark-cli's own type says the call never left this process."""
    return error is not None and error.get("type") == "network" and error.get("subtype") in _UNSENT_NETWORK


def environment() -> dict[str, str]:
    """What lark-cli starts with: a child's variables (``child_env``) and the server's ``LARK_*``."""
    return {**child_env.inherited(), **{k: v for k, v in os.environ.items() if k.startswith("LARK_")}}


def _kill_and_reap(process: subprocess.Popen[bytes]) -> None:
    """SIGKILL ``process`` and wait for it. One thread owns the ``Popen``; this runs on that thread.

    ``communicate`` without a timeout holds the process lock inside ``waitpid``. A later ``poll`` then never
    observes the exit, so the wait is bounded and a child that does not die is left for the caller to give up on.
    """
    with contextlib.suppress(OSError):
        process.kill()
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        process.communicate(timeout=_REAP_SECONDS)


async def _off_loop(func: Any, /, *args: Any) -> Any:
    """Run ``func`` on a daemon thread and wait for it. The loop stays free while it runs.

    The default executor's threads are not daemons: shutting the loop joins them. A lark-cli start or read that
    never returns would keep the process alive after the caller has already given up.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()
    ctx = contextvars.copy_context()

    def run() -> None:
        try:
            result = ctx.run(func, *args)
        except BaseException as exc:
            outcome: tuple[bool, Any] = (False, exc)
        else:
            outcome = (True, result)

        def publish() -> None:
            if future.done():
                return
            ok, value = outcome
            if ok:
                future.set_result(value)
            else:
                future.set_exception(value)

        try:
            loop.call_soon_threadsafe(publish)
        except RuntimeError:
            return  # the loop is closed; the caller is already gone

    threading.Thread(target=run, name="lark-off-loop", daemon=True).start()
    return await future


async def _spawn(program: str, *args: str, env: Mapping[str, str], cwd: Path | None = None,
                 stdin: int = subprocess.DEVNULL, stdout: int = subprocess.PIPE,
                 stderr: int = subprocess.PIPE, authorize: bool = False) -> subprocess.Popen[bytes]:
    """Start ``program`` off the event-loop thread.

    ``asyncio.create_subprocess_exec`` still calls ``Popen`` on the loop thread, and that fork (closing the
    parent's other descriptors) stalls the loop for the whole spawn. A start that does not return within
    ``_SPAWN_SECONDS`` is the same failure as an exec the operating system refused.

    When ``authorize`` is true (outbound sends), ``authorize_send`` runs inside the worker thread
    immediately before ``subprocess.Popen`` after every wait, so a superseded run never spawns a child.
    """
    box: list[subprocess.Popen[bytes] | BaseException] = []
    started = threading.Event()
    cancelled = threading.Event()
    auth_future: list[Any] = []
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()

    def start() -> None:
        try:
            import contextlib

            owner = None
            if authorize:
                from .outbound import SupersededDelivery, authorize_send, body_owner, is_send_revoked, send_handoff_lock

                owner = ctx.get(body_owner)
                fut = ctx.run(asyncio.run_coroutine_threadsafe, authorize_send(), loop)
                auth_future.append(fut)
                if cancelled.is_set():
                    fut.cancel()
                    return
                fut.result()
                lock_cm = send_handoff_lock(owner)
            else:
                lock_cm = contextlib.nullcontext()
            with lock_cm:
                if cancelled.is_set():
                    return
                if authorize and owner is not None and is_send_revoked(*owner):
                    raise SupersededDelivery
                box.append(subprocess.Popen(
                    (program, *args), env=dict(env), cwd=cwd, stdin=stdin, stdout=stdout, stderr=stderr))
        except BaseException as exc:
            box.append(exc)
        finally:
            started.set()

    def cancel_auth() -> None:
        cancelled.set()
        if auth_future:
            auth_future[0].cancel()

    def reap_if_started() -> None:
        cancel_auth()
        if not started.wait(_REAP_SECONDS):
            # Still inside the fork. Keep waiting on a daemon so this call can return.
            threading.Thread(target=_reap_when_started, name="lark-cli-reap", daemon=True).start()
            return
        _reap_box()

    def _reap_when_started() -> None:
        started.wait()
        _reap_box()

    def _reap_box() -> None:
        if box and isinstance(box[0], subprocess.Popen):
            _kill_and_reap(box[0])

    try:
        # Not asyncio.wait_for: on Python 3.11 it returns the result when a cancellation arrives as the start
        # completes, and the cancellation is lost.
        async with asyncio.timeout(_SPAWN_SECONDS):
            await _off_loop(start)
    except asyncio.TimeoutError:
        cancel_auth()
        threading.Thread(target=reap_if_started, name="lark-cli-reap", daemon=True).start()
        raise OSError(f"lark-cli did not start within {_SPAWN_SECONDS:g} s") from None
    except asyncio.CancelledError:
        cancel_auth()
        await _off_loop(reap_if_started)
        raise
    except GeneratorExit:
        # The caller may be an async generator (the event consumer). Awaiting here would make it yield out of
        # GeneratorExit. A daemon thread reaps the child if the fork already happened.
        cancel_auth()
        threading.Thread(target=reap_if_started, name="lark-cli-reap", daemon=True).start()
        raise
    outcome = box[0]
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome


def _take(process: subprocess.Popen[bytes], timeout: float, cancelled: threading.Event) -> tuple[str, bytes, bytes]:
    """Read ``process`` until it ends, ``timeout`` passes, or ``cancelled`` is set. The process is reaped either way."""
    if cancelled.is_set():
        _kill_and_reap(process)
        return "cancelled", b"", b""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _kill_and_reap(process)
            return "timeout", b"", b""
        try:
            stdout, stderr = process.communicate(timeout=min(_POLL_SECONDS, remaining))
        except subprocess.TimeoutExpired:
            if cancelled.is_set():
                _kill_and_reap(process)
                return "cancelled", b"", b""
            continue
        return "done", stdout or b"", stderr or b""


def _answered_ok(stdout: bytes) -> bool:
    """Whether ``stdout`` is an answer ``run_json`` accepts: a JSON object that does not say ``ok: false``."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("ok") is not False


async def _joined(process: subprocess.Popen[bytes], timeout: float, *,
                  keep_result: bool = False) -> tuple[bytes, bytes]:
    """``process``'s stdout and stderr, read off the loop.

    ``asyncio.TimeoutError`` when it outlives ``timeout`` (the process is already killed and reaped). A
    cancellation tells that thread to kill and reap it, then waits ``_REAP_SECONDS`` for the thread to finish.
    With ``keep_result`` (a send), a call found by then to have exited 0 with a successful answer returns its
    output instead of raising the cancellation.
    The same thread owns every ``Popen`` call: ``kill`` from the loop while this thread is in ``communicate``
    is not safe. A reader that ignores the cancellation does not keep the process alive (``_off_loop``).
    """
    cancelled = threading.Event()
    finished = threading.Event()
    box: list[tuple[str, bytes, bytes]] = []

    def wait() -> None:
        try:
            box.append(_take(process, timeout, cancelled))
        finally:
            finished.set()

    try:
        await _off_loop(wait)
    except asyncio.CancelledError:
        cancelled.set()
        await _off_loop(finished.wait, _REAP_SECONDS)
        # A send that already succeeded returns its result: one nobody records is sent again after a restart.
        # The cancellation is dropped here, and a stop that is still waiting cancels again (``cancel_and_wait``).
        # Reads never ask for this: a dropped cancellation would outlive a deadline or a stop.
        if not (keep_result and box and box[0][0] == "done" and process.returncode == 0
                and _answered_ok(box[0][1])):
            raise
    kind, stdout, stderr = box[0]
    if kind == "timeout":
        raise asyncio.TimeoutError
    if kind == "cancelled":
        raise asyncio.CancelledError
    return stdout, stderr


async def run(argv: list[str], *, timeout: float = CALL_TIMEOUT_SECONDS, cwd: Path | None = None,
              keep_result: bool = False) -> bytes:
    """Run a lark-cli call; its stdout, or ``LarkCliError`` with lark-cli's reason. ``keep_result`` is for sends
    only (``_joined``)."""
    started = time.monotonic()
    try:
        try:
            process = await _spawn(
                *argv, env=environment(), cwd=cwd, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, authorize=keep_result)
        except OSError as exc:
            raise LarkCliError(f"lark-cli could not start: {exc}", not_sent=True) from None
        try:
            stdout, stderr = await _joined(process, timeout, keep_result=keep_result)
        except asyncio.TimeoutError:
            raise LarkCliError(f"lark-cli did not answer within {timeout:g} s", error_type=TIMEOUT) from None
        if process.returncode != 0:
            parsed = _parsed_error(stderr or b"")
            raise LarkCliError(f"lark-cli exited {process.returncode}: {failure(stderr or b'')}",
                               code=failure_code(stderr or b""),
                               error_type=_error_type(parsed) if parsed is not None else None,
                               not_sent=_unsent_network(parsed))
        return stdout
    finally:
        # Log the command family without profile names, message bodies, IDs or raw output.
        index = 3 if argv[1:2] == ["--profile"] else 1
        family = argv[index] if argv[:1] == ["lark-cli"] and index < len(argv) else "subprocess"
        elapsed_ms = (time.monotonic() - started) * 1000
        logger.info("lark-cli %s elapsed_ms=%.1f", family, elapsed_ms, extra={"elapsed_ms": elapsed_ms})


async def run_json(argv: list[str], *, timeout: float = CALL_TIMEOUT_SECONDS,
                   cwd: Path | None = None, keep_result: bool = False) -> dict[str, Any]:
    out = await run(argv, timeout=timeout, cwd=cwd, keep_result=keep_result)
    try:
        data = json.loads(out)
    except ValueError:
        raise LarkCliOutputError(f"lark-cli printed something that is not JSON: {out[:200]!r}") from None
    if not isinstance(data, dict):
        raise LarkCliOutputError("lark-cli printed JSON that is not an object")
    if data.get("ok") is False:
        error = _parsed_error(data) or {}
        raise LarkCliError(failure(out) or "lark-cli answered ok: false",
                           code=failure_code(out), error_type=_error_type(error),
                           not_sent=_unsent_network(error))
    return data


# --- The bot it acts as ---


@dataclass(frozen=True)
class Identity:
    """The app and bot a profile acts as."""

    profile: str  # the profile lark-cli used (the active one when the channel names none)
    app_id: str
    bot_name: str
    bot_open_id: str


_identities: dict[str, tuple[float, Identity | LarkCliError]] = {}


async def identity(profile: str | None = None, *, fresh: bool = False) -> Identity:
    """The app and bot ``profile`` acts as, from ``whoami`` and the bot's info; ``LarkCliError`` when lark-cli is
    missing, the profile is unknown, or it is not signed in. Kept ``IDENTITY_TTL_SECONDS`` unless ``fresh``."""
    key = profile or ""
    cached = _identities.get(key)
    if not fresh and cached is not None and time.monotonic() - cached[0] < IDENTITY_TTL_SECONDS:
        if isinstance(cached[1], LarkCliError):
            raise cached[1]
        return cached[1]
    try:
        found = await _identity(profile)
    except LarkCliError as exc:
        _identities[key] = (time.monotonic(), exc)
        raise
    _identities[key] = (time.monotonic(), found)
    return found


async def _identity(profile: str | None) -> Identity:
    me = await run_json(whoami_command(profile))
    if me.get("available") is False or not me.get("appId"):
        raise LarkCliError("lark-cli is not signed in for this profile: run `lark-cli auth login`"
                           + (f" --profile {profile}" if profile else ""))
    bot = (await run_json(bot_info_command(profile))).get("data") or {}
    if not isinstance(bot, Mapping) or not bot.get("open_id"):
        raise LarkCliError("the app has no bot: enable its bot capability in the Lark developer console")
    return Identity(profile=str(me.get("profile") or profile or ""), app_id=str(me["appId"]),
                    bot_name=str(bot.get("app_name") or ""), bot_open_id=str(bot["open_id"]))


# --- Contacts ---


def _people(data: Mapping[str, Any]) -> list[dict[str, str]]:
    users = (data.get("data") or {}).get("users") if isinstance(data.get("data"), Mapping) else None
    people = []
    for user in users or []:
        if not isinstance(user, Mapping) or not str(user.get("open_id") or "").startswith("ou_"):
            continue
        people.append({"open_id": str(user["open_id"]), "name": str(user.get("localized_name") or user.get("name")
                                                                     or ""),
                       "email": str(user.get("enterprise_email") or user.get("email") or ""),
                       "department": str(user.get("department") or "")})
    return people


async def search_people(query: str, profile: str | None = None) -> list[dict[str, str]]:
    """The users ``query`` (a name or an email) finds, as the signed-in user sees them: each ``open_id`` (for
    this app), ``name``, ``email`` and ``department``."""
    return _people(await run_json(search_command(query=query, profile=profile)))[:SEARCH_MAX]


_names: dict[tuple[str, str], tuple[float, str]] = {}


async def names(open_ids: Iterable[str], profile: str | None = None) -> dict[str, str]:
    """The names of ``open_ids`` (each kept ``NAMES_TTL_SECONDS``), looked up in one call for those not known. One
    id lark-cli cannot resolve (another app's, or a bad one) fails the whole call, so then each of the first
    ``SINGLE_LOOKUPS_MAX`` is looked up alone; an id still unresolved is left out."""
    now = time.monotonic()
    key = profile or ""
    wanted = list(dict.fromkeys(open_ids))
    known = {open_id: _names[(key, open_id)][1] for open_id in wanted
             if (key, open_id) in _names and now - _names[(key, open_id)][0] < NAMES_TTL_SECONDS}
    missing = [open_id for open_id in wanted if open_id not in known][:100]
    if not missing:
        return known
    try:
        people = _people(await run_json(search_command(open_ids=missing, profile=profile)))
    except LarkCliError:
        people = []
        for open_id in missing[:SINGLE_LOOKUPS_MAX]:
            try:
                people += _people(await run_json(search_command(open_ids=[open_id], profile=profile)))
            except LarkCliError:
                continue
    for person in people:
        if person["open_id"] in missing and person["name"]:
            _names[(key, person["open_id"])] = (now, person["name"])
            known[person["open_id"]] = person["name"]
    return known


def forget() -> None:
    """Drop what is cached (after a profile change, and in tests)."""
    _identities.clear()
    _names.clear()


# --- The channel's configuration ---

def lark_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the current Lark configuration, rejecting retired app settings."""
    for key in ("app_id_env", "app_secret_env"):
        if key in config:
            raise ValueError(f"unsupported Lark setting {key!r}; lark-cli's profile chooses the app")
    stored = dict(config)
    stored["profile"] = profile_name(stored.get("profile"))
    return stored


def mismatch(built_for: str | None, identity: Identity) -> str | None:
    """Why an allowlist made for app ``built_for`` cannot be used with ``identity``'s app, if so."""
    if built_for and built_for != identity.app_id:
        return (f"the sender allowlist was made for app {built_for}; profile {identity.profile} is app "
                f"{identity.app_id}; open_ids differ per app, so rebuild the allowlist for this app")
    return None


async def check(config: Mapping[str, Any], *, fresh: bool = False,
                raise_errors: bool = False) -> tuple[str | None, Identity | None]:
    """Whether lark-cli can run the channel as configured: (why not, or None; the bot it acts as, when known)."""
    try:
        found = await identity(config.get("profile") or None, fresh=fresh)
    except LarkCliError as exc:
        if raise_errors:
            from .startup import ChannelStartError, transient
            raise ChannelStartError(f"lark-cli cannot act as the bot: {exc}", transient=transient(exc)) from exc
        return f"lark-cli cannot act as the bot: {exc}", None
    return mismatch(config.get("allowlist_app_id"), found), found
