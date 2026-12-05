"""Card buttons on the lark-cli channel: the argv, the second consumer and its events, the outbound gateway and who
may press. Transport: ``CliTransport`` against the native CLI stand-in (``lark_cli_stand_in``) unless a test says
it uses a stub."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from lark_cli_stand_in import OPEN_ID, OTHER
from looper.agents import card_actions
from looper.agents.channels import lark_cli
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_transport import (LARK_WRITE_METHODS, CliTransport, GatedLarkTransport,
                                                   LarkTransportKind)

CARD = {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "pick"}]}}


def _press(event_id: str = "ev1", value: Any = None, **fields: Any) -> dict[str, Any]:
    action = json.dumps({"looper": "tok:yes"}) if value is None else value
    return {"event_id": event_id, "operator_id": OPEN_ID, "chat_id": "oc_dm", "message_id": "om_c0001",
            "action_tag": "button", "action_value": action, **fields}


def _calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _consumers(log: Path, event: str) -> int:
    return sum("consume" in call and event in call for call in _calls(log))


def test_card_argv_shapes() -> None:
    send = lark_cli.send_card_command(CARD, chat_id="oc_x", profile="p", idempotency_key="k")
    assert send[:9] == ["lark-cli", "--profile", "p", "im", "+messages-send", "--as", "bot", "--chat-id", "oc_x"]
    assert send[9:11] == ["--msg-type", "interactive"] and json.loads(send[12]) == CARD
    assert send[-2:] == ["--idempotency-key", "k"]
    reply = lark_cli.reply_card_command("om_1", CARD, reply_in_thread=True)
    assert reply[1:7] == ["im", "+messages-reply", "--as", "bot", "--message-id", "om_1"] and "--reply-in-thread" in reply
    patch = lark_cli.update_card_command("om_1", CARD)
    assert patch[1:6] == ["im", "messages", "patch", "--as", "bot"]
    assert json.loads(patch[7]) == {"message_id": "om_1"} and json.loads(json.loads(patch[9])["content"]) == CARD
    assert lark_cli.card_consume_command()[1:] == ["event", "consume", "card.action.trigger", "--as", "bot"]
    with pytest.raises(ValueError):
        lark_cli.send_card_command(CARD, chat_id="oc_x", user_id="ou_x")


def test_cards_are_sent_replied_and_patched_through_lark_cli(lark_cli_stand_in: Path) -> None:
    async def main() -> None:
        transport = CliTransport()
        assert await transport.send_card(CARD, chat_id="oc_dm", idempotency_key="k1") == ("om_c0001", "oc_dm")
        message, chat = await transport.reply_card("om_9", CARD)
        assert message and chat == "oc_group"
        await transport.update_card("om_c0001", CARD)
        assert await transport.chat_mode("oc_dm") == "p2p"
        with pytest.raises(lark_cli.LarkCliError):
            await transport.update_card("om_gone", CARD)

    asyncio.run(main())


def test_press_events_map_and_malformed_or_repeated_ones_are_dropped() -> None:
    transport = CliTransport()
    line = json.dumps(_press())
    assert transport._card_press(line) == {"type": "card.action.trigger", "event_id": "ev1", "operator_id": OPEN_ID,
                                           "chat_id": "oc_dm", "message_id": "om_c0001", "value": "tok:yes"}
    assert transport._card_press(line) is None  # redelivered
    for bad in ("not json", json.dumps(_press("ev2", "not json")), json.dumps(_press("ev3", "[1]")),
                json.dumps(_press("ev4", json.dumps({"other": "x"}))), json.dumps(_press("ev5", json.dumps({"looper": 3}))),
                json.dumps(_press("ev6", None, action_value=None)), "[]"):
        assert transport._card_press(bad) is None, bad


def _world(log: Path, **changes: Any) -> None:
    path = log.parent / "world.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


async def _drain(transport: CliTransport, *, seconds: float, until: Any = None) -> list[dict[str, Any]]:
    """The events ``transport`` yields for ``seconds``, or until ``until()`` holds (checked every 0.1 s, at most
    ``seconds``)."""
    seen: list[dict[str, Any]] = []

    async def read() -> None:
        async for event in transport.events():
            seen.append(event)

    task = asyncio.create_task(read())
    for _ in range(int(seconds * 10)):
        await asyncio.sleep(0.1)
        if until is not None and until():
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return seen


def test_second_consumer_runs_only_while_the_switch_is_on_and_is_restarted(
        lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LARK_EVAL_FOLLOW", "1")  # the message consumer stays up, as the real one does
    monkeypatch.setattr(CliTransport, "CARD_POLL_SECONDS", 0.05)
    monkeypatch.setattr(CliTransport, "CARD_RESTART_SECONDS", 0.05)
    _world(lark_cli_stand_in, card_events=[_press("evA"), _press("evB", json.dumps({"looper": "tok:no"}))])

    async def main() -> None:
        off = CliTransport()  # no switch wired: the message stream alone, as before cards
        await _drain(off, seconds=1.5)
        assert _consumers(lark_cli_stand_in, "card.action.trigger") == 0
        for enabled in (False, True):
            transport = CliTransport()

            async def switch(on: bool = enabled) -> bool:
                return on

            transport.cards_enabled = switch
            events = await _drain(
                transport, seconds=15.0 if enabled else 2.0,
                until=lambda: enabled and _consumers(lark_cli_stand_in, "card.action.trigger") >= 2)
            started = _consumers(lark_cli_stand_in, "card.action.trigger")
            presses = [e for e in events if e.get("type") == "card.action.trigger"]
            if not enabled:
                assert started == 0 and presses == []
            else:
                # The stand-in's consumer ends after one delivery and is started again: its repeats are dropped.
                assert started >= 2
                assert [e["event_id"] for e in presses] == ["evA", "evB"]

    asyncio.run(main())


def test_every_card_write_is_gated_like_a_text_write() -> None:
    assert {"send_card", "reply_card", "update_card"} <= LARK_WRITE_METHODS

    class Inner:
        kind = LarkTransportKind.CLI
        sent: list[str] = []

        async def send_card(self, card: Any, **kwargs: Any) -> tuple[str, str]:
            self.sent.append("send")
            return "om_1", "oc_1"

        async def reply_card(self, message_id: str, card: Any, **kwargs: Any) -> tuple[str, str]:
            self.sent.append("reply")
            return "om_1", "oc_1"

        async def update_card(self, message_id: str, card: Any) -> None:
            self.sent.append("update")

    class Gateway:
        refuse = True
        kinds: list[str] = []

        async def write(self, kind: str, call: Any, *, keyed: bool = False) -> Any:
            self.kinds.append(kind)
            if self.refuse:
                raise RuntimeError("the gateway refused")
            return await call()

        async def edit(self, message_id: str, call: Any) -> Any:
            self.kinds.append("edit")
            if self.refuse:
                raise RuntimeError("the gateway refused")
            return await call()

    async def main() -> None:
        inner, gateway = Inner(), Gateway()
        on = GatedLarkTransport(inner, gateway, enabled=lambda: True)
        for call in (on.send_card(CARD, chat_id="oc"), on.reply_card("om", CARD), on.update_card("om", CARD)):
            with pytest.raises(RuntimeError):
                await call
        assert inner.sent == [] and gateway.kinds == ["send", "reply", "edit"]  # nothing left the process
        gateway.refuse = False
        await on.send_card(CARD, chat_id="oc")
        await on.update_card("om", CARD)
        assert inner.sent == ["send", "update"]
        inner.sent.clear()
        off = GatedLarkTransport(inner, Gateway(), enabled=lambda: False)  # switch off: straight through
        await off.send_card(CARD, chat_id="oc")
        assert inner.sent == ["send"]

    asyncio.run(main())


class _Cli:
    """A CLI-kind transport stub that records card patches."""

    kind = LarkTransportKind.CLI

    def __init__(self) -> None:
        self.patches: list[tuple[str, dict[str, Any]]] = []

    async def send_card(self, card: Any, **kwargs: Any) -> tuple[str, str]:
        return "om_1", "oc_dm"

    async def update_card(self, message_id: str, card: dict[str, Any]) -> None:
        self.patches.append((message_id, card))

    async def aclose(self) -> None:
        pass


def _press_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: card_actions.Answer
                   ) -> tuple[LarkChannelAdapter, _Cli, list[Any]]:
    async def on() -> bool:
        return True

    acted: list[Any] = []

    async def respond(press: Any, update: Any, **kwargs: Any) -> card_actions.Answer:
        acted.append(press)
        return answer

    monkeypatch.setattr(card_actions, "enabled", on)
    monkeypatch.setattr(card_actions, "respond", respond)
    transport = _Cli()
    adapter = LarkChannelAdapter(runtime_root=tmp_path, channel_type="lark", transport=transport,  # type: ignore[arg-type]
                                 allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})),
                                 bot_open_id="ou_bot0000001")
    return adapter, transport, acted


def test_a_press_patches_the_card_and_a_non_operator_press_changes_nothing(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settled = card_actions.Card("done")
    adapter, transport, acted = _press_adapter(tmp_path, monkeypatch, card_actions.Answer("ok", "success", card=settled))
    event = {"type": "card.action.trigger", "operator_id": OPEN_ID, "chat_id": "oc_dm", "message_id": "om_1",
             "value": "tok:yes"}

    async def main() -> None:
        assert await adapter._card_action(event) is None  # lark-cli acknowledged the callback itself
        assert [m for m, _ in transport.patches] == ["om_1"] and len(acted) == 1
        refused = await adapter._card_action({**event, "operator_id": OTHER})
        assert refused is not None and refused["toast"]["type"] == "error"  # computed as on lark_bot; not deliverable
        assert len(transport.patches) == 1 and len(acted) == 1  # no check, no action, no patch

    asyncio.run(main())


def test_the_lark_channel_wires_the_switch_to_its_transport_and_a_stub_without_cards_stays_without(
        tmp_path: Path) -> None:
    adapter = LarkChannelAdapter(runtime_root=tmp_path, channel_type="lark",
                                 allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})),
                                 bot_open_id="ou_bot0000001")
    assert adapter._transport.inner.cards_enabled is card_actions.enabled
    assert adapter._cards is not None  # the CLI transport has card writes
    assert "lark" in card_actions.BUTTON_CHANNELS and card_actions.has_buttons(adapter.channel_id)
