"""The Lark bot-token transport and its channel adapter."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .allowlist import SenderAllowlist
from .chat_routing import ChatResolver, admits_ambient_sender
from .lark import LarkChannelAdapter, RejectedListener
from .lark_bot_settings import stored_config
from .lark_cli import LarkCliError
from .lark_content import ResourceRef
from .lark_inbox import LarkInbox


from .lark_transport import LarkTransportKind


class BotTransport:
    """Use the open platform for messages and one deduplication set across connections."""

    kind = LarkTransportKind.BOT

    def __init__(self, app_id: str, app_secret: str, *, base_url: str | None = None,
                 admit: Callable[[dict[str, Any]], bool] | None = None,
                 prefilter: Callable[[dict[str, Any]], bool] | None = None) -> None:
        from .lark_api import LarkApi
        from .lark_stream import SeenEvents, StreamStats

        self._api = LarkApi(app_id, app_secret, **({"base_url": base_url} if base_url is not None else {}))
        self._seen = SeenEvents()
        self._admit = admit
        self._prefilter = prefilter
        self._stats = StreamStats()
        self.consumer_started = asyncio.Event()
        self.inbox: LarkInbox | None = None
        self._history_chat_types: dict[str, str] = {}
        # Answers a press of a card's button on the long connection (``LarkChannelAdapter._card_action``).
        self.on_card: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None

    async def send(self, *, chat_id: str | None = None, user_id: str | None = None,
                   text: str | None = None, markdown: str | None = None,
                   idempotency_key: str | None = None, return_id: bool = False) -> str | None:
        return await self._api.send(chat_id=chat_id, user_id=user_id, text=text, markdown=markdown,
                                    idempotency_key=idempotency_key)

    def user_chat_id(self, user_id: str) -> str | None:
        return self._api.user_chat_id(user_id)

    async def reply(self, message_id: str, *, text: str | None = None, markdown: str | None = None,
                    idempotency_key: str | None = None, return_id: bool = False,
                    reply_in_thread: bool = False) -> str | None:
        return await self._api.reply(message_id, text=text, markdown=markdown, idempotency_key=idempotency_key,
                                     **({"reply_in_thread": True} if reply_in_thread else {}))

    async def edit(self, message_id: str, *, text: str | None = None, markdown: str | None = None) -> None:
        await self._api.edit(message_id, text=text, markdown=markdown)

    async def delete(self, message_id: str) -> None:
        await self._api.delete(message_id)

    async def react(self, message_id: str) -> None:
        await self._api.react(message_id)

    async def upload_file(self, path: Path, *, filename: str | None = None) -> str:
        return await self._api.upload_file(path, filename=filename or path.name)

    async def send_file(self, file_key: str, *, chat_id: str | None = None, user_id: str | None = None,
                        idempotency_key: str | None = None, return_id: bool = False) -> str | None:
        return await self._api.send_file(file_key, chat_id=chat_id, user_id=user_id, idempotency_key=idempotency_key)

    async def send_card(self, card: dict[str, Any], *, chat_id: str | None = None, user_id: str | None = None,
                        idempotency_key: str | None = None) -> tuple[str | None, str | None]:
        return await self._api.send_card(card, chat_id=chat_id, user_id=user_id, idempotency_key=idempotency_key)

    async def reply_card(self, message_id: str, card: dict[str, Any], *, idempotency_key: str | None = None,
                         reply_in_thread: bool = False) -> tuple[str | None, str | None]:
        return await self._api.reply_card(message_id, card, idempotency_key=idempotency_key,
                                          reply_in_thread=reply_in_thread)

    async def chat_mode(self, chat_id: str) -> str | None:
        return await self._api.chat_mode(chat_id)

    async def update_card(self, message_id: str, card: dict[str, Any]) -> None:
        await self._api.update_card(message_id, card)

    @property
    def cardkit_supported(self) -> bool:
        return self._api.cardkit_supported

    async def create_streaming_card(self, card_json: dict[str, Any]) -> str:
        return await self._api.create_streaming_card(card_json)

    async def stream_card_element_content(
        self, card_id: str, element_id: str, content: str, sequence: int,
    ) -> None:
        await self._api.stream_card_element_content(card_id, element_id, content, sequence)

    async def close_streaming_card(
        self, card_id: str, settings_json: dict[str, Any], sequence: int,
    ) -> None:
        await self._api.close_streaming_card(card_id, settings_json, sequence)

    async def download(self, message_id: str, ref: ResourceRef, part: Path, *, max_bytes: int) -> None:
        await self._api.download(message_id, ref.key, ref.kind.value, part, max_bytes=max_bytes)

    async def get_message(self, message_id: str, *, timeout: float) -> list[dict[str, Any]]:
        """The message's raw items (a merged forward first, then its children); read once more, with the rest of
        ``timeout``, when the first read fails or times out."""
        from .lark_transport import READ_FIRST_SECONDS

        started = time.monotonic()
        path = f"/open-apis/im/v1/messages/{quote(message_id, safe='')}"
        try:
            answer = await asyncio.wait_for(self._api.call("GET", path), min(timeout, READ_FIRST_SECONDS))
        except (TimeoutError, LarkCliError):
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise
            answer = await asyncio.wait_for(self._api.call("GET", path), remaining)
        items = (answer.get("data") or {}).get("items")
        if not isinstance(items, list):
            raise LarkCliError("the message read returned no items")
        return items

    async def _history_chat_type(self, chat_id: str) -> str:
        if chat_id not in self._history_chat_types:
            mode = await self.chat_mode(chat_id)
            if mode not in {"group", "p2p", "topic"}:
                raise LarkCliError("history chat mode is unavailable to the bot")
            self._history_chat_types[chat_id] = "p2p" if mode == "p2p" else "group"
        return self._history_chat_types[chat_id]

    async def list_messages(self, chat_id: str, *, start: float, end: float,
                            page_token: str = "") -> dict[str, Any]:
        """A page of the chat's messages in ``[start, end]``, oldest first, as the CLI transport lists them."""
        from .lark_transport import CliTransport

        chat_type = await self._history_chat_type(chat_id)
        params: dict[str, Any] = {
            "container_id_type": "chat",
            "container_id": chat_id,
            "start_time": str(int(start)),
            "end_time": str(math.ceil(end)),
            "sort_type": "ByCreateTimeAsc",
            "page_size": 50,
        }
        if page_token:
            params["page_token"] = page_token
        answer = await self._api.call("GET", "/open-apis/im/v1/messages", params=params)
        return {**CliTransport._history_page(answer), "chat_type": chat_type}

    async def list_threads(self, chat_id: str, *, page_token: str = "") -> dict[str, Any]:
        """A page of recent thread roots in a group chat, newest first."""
        if await self._history_chat_type(chat_id) == "p2p":
            return {"roots": [], "has_more": False}
        params: dict[str, Any] = {
            "container_id_type": "chat",
            "container_id": chat_id,
            "sort_type": "ByCreateTimeDesc",
            "page_size": 50,
        }
        if page_token:
            params["page_token"] = page_token
        answer = await self._api.call("GET", "/open-apis/im/v1/messages", params=params)
        page = answer.get("data", answer)
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise LarkCliError("history did not return a thread root page")
        return {**page, "roots": page["items"][:50]}

    async def list_thread_messages(self, thread_id: str, *, page_token: str = "") -> dict[str, Any]:
        """A page of the thread's messages, newest first, as the CLI transport lists them."""
        from .lark_transport import CliTransport

        params: dict[str, Any] = {"container_id_type": "thread", "container_id": thread_id,
                                  "sort_type": "ByCreateTimeDesc", "page_size": 50}
        if page_token:
            params["page_token"] = page_token
        answer = await self._api.call("GET", "/open-apis/im/v1/messages", params=params)
        return {**CliTransport._history_page(answer), "chat_type": "group"}

    def events(self) -> AsyncIterator[dict[str, Any]]:
        from .lark_stream import stream_events

        extra: dict[str, Any] = {}
        if self._prefilter is not None:
            extra["prefilter"] = self._prefilter
        if self.on_card is not None:
            extra["on_card"] = self.on_card
        if self.inbox is not None:
            extra["persist"] = self.inbox.accept
            extra["connected"] = self.consumer_started
        return stream_events(self._api, seen=self._seen, admit=self._admit, stats=self._stats, **extra)

    async def names(self, open_ids: Iterable[str]) -> dict[str, str]:
        return await self._api.names(open_ids)

    def available(self) -> bool:
        return True

    async def aclose(self) -> None:
        self._history_chat_types.clear()
        await self._api.aclose()


def make_adapter(config: Mapping[str, Any], app_secret: str, *, runtime_root: Path,
                 allowlist: SenderAllowlist, on_rejected: RejectedListener | None,
                 bot_open_id: str, base_url: str | None = None,
                 channel_id: str | None = None, manager_id: str = "manager",
                 manager_running: Callable[[str], bool] | None = None,
                 resolve_chat: ChatResolver | None = None,
                 stop_chat: Callable[..., Awaitable[Any]] | None = None,
                 single_card_streaming: bool | None = None) -> LarkChannelAdapter:
    """Build a bot-token channel with its app, sender policy and event identity."""
    from ...db.chat_admissions import AdmissionSenderPolicy, AdmitMode
    from ..operator_identity import is_operator_sender
    from .lark_api import BASE_URLS

    operator_sender = config.get("operator_sender_id")

    def admit(event: dict[str, Any]) -> bool:
        # The registry installs the live resolver on the adapter after construction.
        decision = (adapter._resolve_chat(adapter.channel_id, event["chat_id"])
                    if adapter._resolve_chat is not None else None)
        sender_id = event["sender_id"]
        if decision is not None and decision.global_router and not decision.explicit:
            if decision.admission_sender_policy is AdmissionSenderPolicy.OPERATOR_ONLY:
                return (
                    event.get("sender_type") not in ("app", "bot")
                    and isinstance(sender_id, str)
                    and is_operator_sender(sender_id, operator_sender if isinstance(operator_sender, str) else None)
                )
            if event.get("chat_type") == "group" and decision.admission_sender_policy is AdmissionSenderPolicy.CHAT:
                return True
        return sender_id in allowlist.ids or (decision is not None and (sender_id in decision.senders or (event.get("chat_type") == "group"
                    and decision.explicit and decision.sender_policy == "chat")))

    def prefilter(event: dict[str, Any]) -> bool:
        """Drop group chatter that does not @-mention this bot (unless admitted as ambient) and own-bot echoes."""
        chat_type = event.get("chat_type")
        if chat_type not in {"p2p", "group"}:
            return False
        if bot_open_id and event.get("sender_id") == bot_open_id:
            return False
        if chat_type == "group":
            mentions = event.get("mentions")
            mentioned = (
                bool(bot_open_id)
                and isinstance(mentions, list)
                and any(isinstance(m, dict) and m.get("id") == bot_open_id for m in mentions)
            )
            if not mentioned:
                raw_chat = event.get("chat_id")
                if isinstance(raw_chat, str):
                    decision = (
                        adapter._resolve_chat(adapter.channel_id, raw_chat)
                        if adapter._resolve_chat is not None
                        else None
                    )
                    if admits_ambient_sender(
                        decision,
                        event.get("sender_id"),
                        bot=event.get("sender_type") in ("app", "bot"),
                    ):
                        return True
                    adapter._note_chat_activity(raw_chat)
                return False
            return True
        if chat_type == "p2p":
            raw_chat, raw_sender = event.get("chat_id"), event.get("sender_id")
            if isinstance(raw_chat, str) and isinstance(raw_sender, str):
                adapter._remember_user_chat(raw_sender, raw_chat)
        return True

    raw_streaming = single_card_streaming
    if raw_streaming is None and "single_card_streaming" in config:
        raw_streaming = bool(config["single_card_streaming"])
    clean_config = {k: v for k, v in config.items() if k != "single_card_streaming"}
    config = stored_config(clean_config)
    transport = BotTransport(config["app_id"], app_secret, base_url=base_url or BASE_URLS[config["domain"]],
                             admit=admit, prefilter=prefilter)
    adapter = LarkChannelAdapter(channel_type="lark_bot", transport=transport, runtime_root=runtime_root,
                              allowlist=allowlist, on_rejected=on_rejected, bot_open_id=bot_open_id, bot_app_id=config["app_id"], backoff=True,
                              channel_id=channel_id, manager_id=manager_id, manager_running=manager_running,
                              resolve_chat=resolve_chat, stop_chat=stop_chat,
                              single_card_streaming=(True if raw_streaming is None else bool(raw_streaming)))

    async def card_response(event: dict[str, Any]) -> dict[str, Any] | None:
        response = await adapter._card_action(event)
        if response is not None and adapter.outbound_gate is not None:
            # The stream can still acknowledge receipt at its protocol deadline.
            await adapter.outbound_gate.wait(f"{adapter.channel_id}.card_response")
        return response

    transport.on_card = card_response
    return adapter
