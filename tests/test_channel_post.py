"""A user gate's messages through Telegram and Lark (``ChannelAdapter.post``): what each adapter sends, to whom, and
the ids of the messages it sent, with stand-ins for the Telegram bot and for ``lark-cli`` (nothing reaches a real
chat or account); the registry's answer for a channel that is not running; and the default of a channel that cannot
post. The reply references of inbound messages are tested with the adapters' handlers (``test_agent_channels``)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from lark_cli_stand_in import OPEN_ID
from looper.agents.bus import MessageBus
from looper.agents.channels import lark_cli
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.base import ChannelAdapter, DeliveryReceipt, PostOutcome, PostReceipt
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.registry import ChannelRegistry
from looper.agents.channels.telegram import TelegramChannelAdapter
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.message import MessageEnvelope
from looper.agents.task_notice import NotifyTarget, TargetKind

LARK_USER = NotifyTarget(TargetKind.USER, OPEN_ID)
LARK_GROUP = NotifyTarget(TargetKind.CHAT, "oc_group", mention=OPEN_ID)
TELEGRAM_GROUP = NotifyTarget(TargetKind.CHAT, "-1001234567")
CARD = "⏸ 需要你决定 · calc\n1. 用哪个库？（选项：A / B）\n直接回复这条消息作答。"


@pytest.mark.parametrize("target", [LARK_USER, TELEGRAM_GROUP], ids=["lark-user", "telegram-group"])
def test_web_post_refuses_foreign_targets_without_writing(monkeypatch, target):
    save = AsyncMock()
    monkeypatch.setattr("looper.db.chat.save_message", save)
    web = WebChannelAdapter()
    registry = ChannelRegistry(bus=SimpleNamespace())
    registry._channels[web.channel_id] = web
    receipt = asyncio.run(registry.post(web.channel_id, target, CARD))
    save.assert_not_awaited()
    assert receipt == PostReceipt(False, error="the web channel cannot post messages", outcome=PostOutcome.REJECTED)


def test_web_notify_refuses_an_untyped_target_without_writing(monkeypatch):
    save = AsyncMock()
    monkeypatch.setattr("looper.db.chat.save_message", save)
    receipt = asyncio.run(WebChannelAdapter().notify(TELEGRAM_GROUP.id, CARD))
    save.assert_not_awaited()
    assert receipt == DeliveryReceipt(channel="web", success=False, error="the web channel cannot send notifications")


# --- Lark ---


def _lark(tmp_path: Path) -> LarkChannelAdapter:
    return LarkChannelAdapter(profile="other", runtime_root=tmp_path,
                              allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})))


def _calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.mark.parametrize(("target", "reply_to", "command", "sent"), [
    # A direct message to the user; a group @-mentions the requester, as a task's end notice does.
    (LARK_USER, None, ["+messages-send", "--as", "bot", "--user-id", OPEN_ID, "--markdown", CARD], "om_0001"),
    (LARK_GROUP, None, ["+messages-send", "--as", "bot", "--chat-id", "oc_group", "--markdown",
                        f'<at user_id="{OPEN_ID}"></at> {CARD}'], "om_0001"),
    (NotifyTarget(TargetKind.CHAT, "oc_group"), None,
     ["+messages-send", "--as", "bot", "--chat-id", "oc_group", "--markdown", CARD], "om_0001"),
    # A reply quotes the message it answers and @-mentions nobody, in a group too.
    (LARK_GROUP, "om_card", ["+messages-reply", "--as", "bot", "--message-id", "om_card", "--markdown", CARD],
     "om_r0001"),
    (LARK_USER, "om_card", ["+messages-reply", "--as", "bot", "--message-id", "om_card", "--markdown", CARD],
     "om_r0001"),
    # An empty reference is none.
    (LARK_USER, "", ["+messages-send", "--as", "bot", "--user-id", OPEN_ID, "--markdown", CARD], "om_0001"),
])
def test_lark_posts_markdown_as_the_bot_and_returns_the_message_it_sent(
    tmp_path: Path, lark_cli_stand_in: Path, target: NotifyTarget, reply_to: str | None, command: list[str],
    sent: str,
) -> None:
    receipt = asyncio.run(_lark(tmp_path).post(target, CARD, reply_to=reply_to))
    assert receipt == PostReceipt(True, external_ids=(sent,))
    assert _calls(lark_cli_stand_in) == [["--profile", "other", "im", *command]]


@pytest.mark.parametrize(("target", "reply_to", "error"), [
    (NotifyTarget(TargetKind.CHAT, "oc_gone"), None, "lark-cli exited 2: Bot/User can NOT be out of the chat"),
    (NotifyTarget(TargetKind.USER, "ou_gone"), None, "lark-cli exited 2: Bot/User can NOT be out of the chat"),
    (LARK_GROUP, "om_gone", "lark-cli exited 2: the message was recalled"),
])
def test_a_lark_post_that_lark_cli_refuses_says_why(
    tmp_path: Path, lark_cli_stand_in: Path, caplog: pytest.LogCaptureFixture, target: NotifyTarget,
    reply_to: str | None, error: str,
) -> None:
    with caplog.at_level("WARNING"):
        receipt = asyncio.run(_lark(tmp_path).post(target, CARD, reply_to=reply_to))
    # Only a reply whose message is gone (the API's code for a recalled one) may be posted on its own.
    assert receipt == PostReceipt(False, error=error, parent_gone=reply_to == "om_gone", outcome=PostOutcome.REJECTED)
    # The log names the chat and the kind of error; what lark-cli said is in the receipt.
    assert f"lark: a post to {target.id} failed: LarkCliError" in caplog.text and error not in caplog.text


@pytest.mark.parametrize(("target", "reply_to", "command"), [
    (LARK_USER, None, ["+messages-send", "--as", "bot", "--user-id", OPEN_ID, "--markdown", CARD]),
    (LARK_GROUP, None, ["+messages-send", "--as", "bot", "--chat-id", "oc_group", "--markdown",
                        f'<at user_id="{OPEN_ID}"></at> {CARD}']),
    (LARK_GROUP, "om_card", ["+messages-reply", "--as", "bot", "--message-id", "om_card", "--markdown", CARD]),
])
def test_a_lark_post_carries_its_idempotency_key(tmp_path: Path, lark_cli_stand_in: Path, target: NotifyTarget,
                                                 reply_to: str | None, command: list[str]) -> None:
    receipt = asyncio.run(_lark(tmp_path).post(target, CARD, reply_to=reply_to, idempotency_key="gate-42"))
    assert receipt.success
    assert _calls(lark_cli_stand_in) == [["--profile", "other", "im", *command, "--idempotency-key", "gate-42"]]


def test_a_lark_error_code_is_kept_and_an_idempotency_key_is_at_most_50_characters() -> None:
    assert lark_cli.failure_code(b'{"ok": false, "error": {"code": 230011, "message": "recalled"}}') == 230011
    assert lark_cli.failure_code(b'{"ok": false, "error": {"message": "no code"}}') is None
    assert lark_cli.failure_code(b"not json") is None

    def key(argv: list[str]) -> str:
        return argv[argv.index("--idempotency-key") + 1]

    # Keys of 1 to 50 characters pass unchanged; a longer key is shortened to 50 the same way every time.
    assert key(lark_cli.reply_command("om_1", text="x", idempotency_key="k" * 50)) == "k" * 50
    long_key = key(lark_cli.reply_command("om_1", text="x", idempotency_key="k" * 51))
    assert len(long_key) == 50 and long_key.startswith("looper:")
    assert key(lark_cli.reply_command("om_2", text="y", idempotency_key="k" * 51)) == long_key
    assert key(lark_cli.reply_command("om_1", text="x", idempotency_key="k" * 52)) != long_key
    with pytest.raises(ValueError, match="must not be empty"):
        lark_cli.reply_command("om_1", text="x", idempotency_key="")


@pytest.mark.parametrize("printed", [
    b'{"ok": true, "identity": "bot", "data": {"chat_id": "oc_group"}}',
    b'{"ok": true, "identity": "bot"}',
])
def test_a_lark_post_whose_answer_is_ok_was_sent_even_without_a_message_id(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, printed: bytes) -> None:
    async def run(argv: list[str], **_: Any) -> bytes:
        return printed

    monkeypatch.setattr(lark_cli, "run", run)
    # Sent, by its answer; replies to it just cannot be routed.
    assert asyncio.run(_lark(tmp_path).post(LARK_USER, CARD)) == PostReceipt(True, external_ids=())


@pytest.mark.parametrize(("printed", "error"), [
    (b'{"ok": false, "error": {"message": "rate limited"}}', "rate limited"),
    (b"sent!", "lark-cli printed something that is not JSON: b'sent!'"),
])
def test_a_lark_post_that_says_no_or_cannot_be_read_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                           printed: bytes, error: str) -> None:
    async def run(argv: list[str], **_: Any) -> bytes:
        return printed

    monkeypatch.setattr(lark_cli, "run", run)
    # It may have been accepted: an answer that is not a success is unknown, not a refusal.
    assert asyncio.run(_lark(tmp_path).post(LARK_USER, CARD)) == PostReceipt(False, error=error, outcome=PostOutcome.UNKNOWN)


# --- Telegram ---


class _Bot:
    """A stand-in Telegram bot: it records what it is asked to send, and fails the send number ``fail_at``."""

    def __init__(self, fail_at: int | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail_at = fail_at

    async def send_message(self, **kwargs: Any) -> Any:
        if len(self.sent) == self.fail_at:
            raise RuntimeError("httpx.ConnectError: https://api.telegram.org/bot123456:AAE-secret_token/sendMessage")
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=100 + len(self.sent))


def _telegram(bot: _Bot | None) -> TelegramChannelAdapter:
    adapter = TelegramChannelAdapter(bot_token="0:not-a-token",
                                     allowlist=SenderAllowlist("channel-telegram", frozenset({"7"})))
    adapter._app = None if bot is None else SimpleNamespace(bot=bot)  # what start() sets, without polling Telegram
    return adapter


# A reply is sent on its own when the message it answers is gone (Telegram's allow_sending_without_reply).
@pytest.mark.parametrize(("reply_to", "extra"), [
    (None, {}), ("", {}), ("55", {"reply_to_message_id": 55, "allow_sending_without_reply": True})])
def test_telegram_posts_plain_text_to_the_chat(reply_to: str | None, extra: dict[str, int]) -> None:
    bot = _Bot()
    receipt = asyncio.run(_telegram(bot).post(TELEGRAM_GROUP, "*not* Markdown", reply_to=reply_to))
    assert receipt == PostReceipt(True, external_ids=("101",))
    # No parse_mode: the text is sent as it is.
    assert bot.sent == [{"chat_id": -1001234567, "text": "*not* Markdown", **extra}]


def test_a_long_telegram_post_is_split_and_only_its_first_message_is_the_reply() -> None:
    bot = _Bot()
    receipt = asyncio.run(_telegram(bot).post(TELEGRAM_GROUP, "x" * 9_000, reply_to="55"))
    assert receipt == PostReceipt(True, external_ids=("101", "102", "103"))
    assert [len(sent["text"]) for sent in bot.sent] == [4_000, 4_000, 1_000]
    assert [sent.get("reply_to_message_id") for sent in bot.sent] == [55, None, None]
    assert all(set(sent) <= {"chat_id", "text", "reply_to_message_id", "allow_sending_without_reply"}
               for sent in bot.sent)


def test_a_telegram_post_that_fails_part_way_keeps_the_ids_sent_and_hides_the_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot = _Bot(fail_at=1)
    with caplog.at_level("WARNING"):
        receipt = asyncio.run(_telegram(bot).post(TELEGRAM_GROUP, "x" * 9_000))
    # The first message went out: a reply to it still routes back.
    assert receipt == PostReceipt(False, external_ids=("101",), outcome=PostOutcome.UNKNOWN,
                                  error="httpx.ConnectError: https://api.telegram.org/bot***/sendMessage")
    assert "secret_token" not in caplog.text and "failed (1 of its messages sent)" in caplog.text


@pytest.mark.parametrize(("bot", "target", "reply_to", "error"), [
    (None, TELEGRAM_GROUP, None, "the Telegram bot is not started"),
    (_Bot(), NotifyTarget(TargetKind.CHAT, "oc_group"), None, "not a Telegram chat id: 'oc_group'"),
    (_Bot(), TELEGRAM_GROUP, "om_card", "not a Telegram message id: 'om_card'"),
    (_Bot(fail_at=0), TELEGRAM_GROUP, None, "httpx.ConnectError: https://api.telegram.org/bot***/sendMessage"),
])
def test_a_telegram_post_that_cannot_be_sent_says_why(bot: _Bot | None, target: NotifyTarget, reply_to: str | None,
                                                      error: str) -> None:
    receipt = asyncio.run(_telegram(bot).post(target, "选 A", reply_to=reply_to))
    # What never left is rejected; a send that failed on the wire may have been accepted.
    assert receipt == PostReceipt(False, error=error, outcome=PostOutcome.UNKNOWN if bot is not None and bot.fail_at == 0
                                  else PostOutcome.REJECTED)
    assert bot is None or bot.sent == []


# --- The registry, and a channel that cannot post ---


class _Channel(ChannelAdapter):
    """A running channel that records what it is asked to post."""

    def __init__(self) -> None:
        self.posts: list[tuple[NotifyTarget, str, str | None]] = []

    @property
    def channel_type(self) -> str:
        return "lark"

    @property
    def channel_id(self) -> str:
        return "channel-lark"

    async def start(self, bus: MessageBus) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def deliver(self, envelope: MessageEnvelope) -> DeliveryReceipt:
        return DeliveryReceipt(channel="lark", success=True)

    async def post(self, target: NotifyTarget, text: str, *, reply_to: str | None = None,
                   idempotency_key: str | None = None) -> PostReceipt:
        self.posts.append((target, text, reply_to, idempotency_key))
        return PostReceipt(True, external_ids=("om_1",))


def test_the_registry_posts_through_the_running_channel_or_says_it_is_not_running(monkeypatch) -> None:
    from unittest.mock import AsyncMock
    from looper.agents.channels.chat_routing import RoutingSnapshot

    snapshot = RoutingSnapshot("channel-lark", "manager", True, {})
    monkeypatch.setattr("looper.agents.channels.registry.load_snapshot", AsyncMock(return_value=snapshot))
    async def main() -> tuple[PostReceipt, PostReceipt, list[Any]]:
        registry = ChannelRegistry(bus=SimpleNamespace())
        channel = _Channel()
        await registry.register(channel)
        posted = await registry.post("channel-lark", LARK_GROUP, CARD, reply_to="om_card", idempotency_key="gate-7")
        missing = await registry.post("channel-telegram", TELEGRAM_GROUP, CARD)
        return posted, missing, channel.posts

    posted, missing, posts = asyncio.run(main())
    assert posted == PostReceipt(True, external_ids=("om_1",))
    assert posts == [(LARK_GROUP, CARD, "om_card", "gate-7")]
    assert missing == PostReceipt(False, error="the telegram channel is not running: enable it in Settings → Channels",
                                  outcome=PostOutcome.REJECTED)


def test_a_channel_that_cannot_post_refuses() -> None:
    receipt = asyncio.run(WebChannelAdapter().post(LARK_USER, CARD, reply_to="om_card"))
    assert receipt == PostReceipt(False, error="the web channel cannot post messages", outcome=PostOutcome.REJECTED)
