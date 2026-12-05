"""Card buttons on the lark-cli channel: the argv, the second consumer and its events, the outbound gateway and who
may press. Transport: ``CliTransport`` against the native CLI stand-in (``lark_cli_stand_in``) unless a test says
it uses a stub."""

from __future__ import annotations

import asyncio
import inspect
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


def _adapter(tmp_path: Path) -> LarkChannelAdapter:
    return LarkChannelAdapter(runtime_root=tmp_path, channel_type="lark",
                              allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})),
                              bot_open_id="ou_bot0000001")


def test_press_consumer_runs_only_while_the_switch_is_on_and_is_restarted(
        lark_cli_stand_in: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LarkChannelAdapter, "_CARD_POLL_SECONDS", 0.05)
    monkeypatch.setattr(LarkChannelAdapter, "_CARD_RESTART_SECONDS", 0.05)
    monkeypatch.setattr(LarkChannelAdapter, "_CARD_RESTART_CAP", 0.2)
    _world(lark_cli_stand_in, card_events=[_press("evA"), _press("evB", json.dumps({"looper": "tok:no"}))])
    state = {"on": False}
    pressed: list[dict[str, Any]] = []

    async def enabled() -> bool:
        return state["on"]

    monkeypatch.setattr(card_actions, "enabled", enabled)

    async def main() -> None:
        adapter = _adapter(tmp_path)

        async def record(event: dict[str, Any]) -> None:
            pressed.append(event)

        adapter._card_press = record  # type: ignore[method-assign]
        task = asyncio.create_task(adapter._card_supervisor())
        await asyncio.sleep(1.0)
        assert _consumers(lark_cli_stand_in, "card.action.trigger") == 0 and pressed == []  # switch off
        state["on"] = True
        for _ in range(150):
            await asyncio.sleep(0.1)
            if _consumers(lark_cli_stand_in, "card.action.trigger") >= 2 and len(pressed) >= 2:
                break
        # The stand-in's consumer ends after one delivery and is started again: its repeats are dropped.
        assert _consumers(lark_cli_stand_in, "card.action.trigger") >= 2
        assert [e["event_id"] for e in pressed] == ["evA", "evB"]
        state["on"] = False
        await asyncio.sleep(1.0)
        started = _consumers(lark_cli_stand_in, "card.action.trigger")
        await asyncio.sleep(0.5)
        assert _consumers(lark_cli_stand_in, "card.action.trigger") == started  # stopped with the switch
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(main())


def test_a_press_consumer_that_cannot_start_backs_off_and_its_failure_is_logged(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(LarkChannelAdapter, "_CARD_POLL_SECONDS", 0.01)
    monkeypatch.setattr(LarkChannelAdapter, "_CARD_RESTART_SECONDS", 0.05)
    monkeypatch.setattr(LarkChannelAdapter, "_CARD_RESTART_CAP", 0.4)
    starts: list[float] = []

    async def on() -> bool:
        return True

    monkeypatch.setattr(card_actions, "enabled", on)

    async def main() -> None:
        adapter = _adapter(tmp_path)

        async def broken() -> None:
            starts.append(asyncio.get_running_loop().time())
            raise FileNotFoundError("lark-cli")

        adapter._consume_cards = broken  # type: ignore[method-assign]
        task = asyncio.create_task(adapter._card_supervisor())
        await asyncio.sleep(1.5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(main())
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert len(starts) >= 3 and gaps[1] > gaps[0] * 1.5 and max(gaps) < 1.0  # doubling, capped
    assert "the press consumer failed" in caplog.text


def test_presses_are_taken_at_most_a_few_at_a_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LarkChannelAdapter, "_CARD_PRESSES", 2)
    pulled: list[int] = []
    running = {"now": 0, "most": 0}
    release = asyncio.Event()

    async def main() -> None:
        adapter = _adapter(tmp_path)

        async def card_events() -> Any:
            for number in range(10):
                pulled.append(number)
                yield {"type": "card.action.trigger", "event_id": str(number)}

        async def slow(event: dict[str, Any]) -> None:
            running["now"] += 1
            running["most"] = max(running["most"], running["now"])
            await release.wait()
            running["now"] -= 1

        adapter._transport.inner.card_events = card_events  # type: ignore[attr-defined,method-assign]
        adapter._card_press = slow  # type: ignore[method-assign]
        task = asyncio.create_task(adapter._consume_cards())
        await asyncio.sleep(0.3)
        assert running["most"] == 2 and len(pulled) <= 3  # the rest wait in the pipe, not in memory
        release.set()
        await asyncio.wait_for(task, 5)
        assert len(pulled) == 10 and running["most"] == 2

    asyncio.run(main())


def test_with_the_switch_off_the_message_stream_is_the_plain_stream(
        lark_cli_stand_in: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pre-PR behaviour, pinned: no wrapper or queue on the message stream, no switch read while it runs, no press
    subscription, and a consumer that is slow holds back the reader (nothing is read ahead)."""
    reads = {"settings": 0, "lines": 0}

    async def enabled() -> bool:
        reads["settings"] += 1
        return False

    monkeypatch.setattr(card_actions, "enabled", enabled)
    assert not hasattr(CliTransport, "cards_enabled") and not hasattr(CliTransport(), "cards_enabled")
    assert inspect.isasyncgenfunction(CliTransport.events) and "Queue" not in inspect.getsource(CliTransport.events)

    async def main() -> None:
        events = await _drain(CliTransport(), seconds=1.5)
        assert [e["message_id"] for e in events] == ["om_9", "om_10", "om_11", "om_12", "om_13"]
        assert reads["settings"] == 0 and _consumers(lark_cli_stand_in, "card.action.trigger") == 0

        async def lines(reader: Any, limit: int) -> Any:
            for number in range(50):
                reads["lines"] += 1
                yield json.dumps({"type": "im.message.receive_v1", "message_id": f"om_{number}"}).encode()

        monkeypatch.setattr("looper.agents.channels.lark_transport._bounded_lines", lines)
        stream = CliTransport().events()
        for _ in range(2):
            await stream.__anext__()
            await asyncio.sleep(0.2)  # a slow consumer
        assert reads["lines"] <= 3  # before the PR: 2; a pre-read queue read all 50
        await stream.aclose()
        assert reads["settings"] == 0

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


def test_the_lark_channel_has_card_writes_and_buttons_but_no_switch_on_its_transport(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)
    assert not hasattr(adapter._transport.inner, "cards_enabled")
    assert adapter._cards is not None  # the CLI transport has card writes
    assert "lark" in card_actions.BUTTON_CHANNELS and card_actions.has_buttons(adapter.channel_id)


# --- Who may change the card on the lark-cli channel: only a press that passed every check ---

_EVENT = {"type": "card.action.trigger", "operator_id": OPEN_ID, "chat_id": "oc_dm", "message_id": "om_1",
          "value": "tok:yes"}
_SENT = card_actions.Card("pick", (card_actions.Button("Yes", "tok:yes"),))


def _real_press(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, check: Any, handler: Any,
                lookup_seconds: float = 0.0) -> tuple[LarkChannelAdapter, _Cli]:
    """An adapter whose press runs the real ``respond``/``press`` with ``check`` (the card checks) and ``handler``
    (the action), the answer window shortened so the tests run fast: checks by 0.2 s, answer by 0.4 s."""
    async def on() -> bool:
        return True

    async def sent(value: str, channel_id: str) -> card_actions.Card:
        await asyncio.sleep(lookup_seconds)  # the card's lookup for the "working" patch
        return _SENT

    monkeypatch.setattr(card_actions, "enabled", on)
    monkeypatch.setattr(card_actions, "pressed_card", sent)
    monkeypatch.setattr(card_actions, "_authorize", check)
    monkeypatch.setattr(card_actions, "AUTHORIZE_SECONDS", 0.2)
    monkeypatch.setattr(card_actions, "ANSWER_SECONDS", 0.4)
    transport = _Cli()
    adapter = LarkChannelAdapter(runtime_root=tmp_path, channel_type="lark", transport=transport,  # type: ignore[arg-type]
                                 allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})),
                                 bot_open_id="ou_bot0000001")
    return adapter, transport


async def _settle() -> None:
    """Wait for everything a press left running (its late answer and card update)."""
    while card_actions._kept:
        await asyncio.gather(*tuple(card_actions._kept), return_exceptions=True)


def _texts(transport: _Cli) -> list[str]:
    return [json.dumps(card, ensure_ascii=False) for _, card in transport.patches]


@pytest.mark.parametrize("stop_after", [0.0, 0.8])
def test_a_refused_press_never_changes_the_card_even_when_its_check_stops_slowly(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_after: float) -> None:
    async def refusing(event: Any) -> Any:
        try:
            await asyncio.sleep(10)  # the check is slow: it is cancelled at its deadline
        except asyncio.CancelledError:
            await asyncio.sleep(stop_after)  # and stops slowly, past the answer's deadline
            raise
        return card_actions.Answer(card_actions.NOT_ALLOWED["confirmation"], "error")

    async def never(*args: Any) -> Any:
        raise AssertionError("a refused press reached its action")

    adapter, transport = _real_press(tmp_path, monkeypatch, check=refusing, handler=never)

    async def main() -> None:
        await adapter._card_action(dict(_EVENT))
        await _settle()
        assert transport.patches == []  # zero card updates

    asyncio.run(main())


def test_a_check_that_refuses_in_time_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refusing(event: Any) -> Any:
        return card_actions.Answer(card_actions.NOT_ALLOWED["confirmation"], "error")

    adapter, transport = _real_press(tmp_path, monkeypatch, check=refusing, handler=None)

    async def main() -> None:
        await adapter._card_action(dict(_EVENT))
        await _settle()
        assert transport.patches == []

    asyncio.run(main())


def test_a_cancelled_press_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def hanging(event: Any) -> Any:
        await asyncio.sleep(30)

    adapter, transport = _real_press(tmp_path, monkeypatch, check=hanging, handler=None)

    async def main() -> None:
        task = asyncio.create_task(adapter._card_action(dict(_EVENT)))
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await _settle()
        assert transport.patches == []

    asyncio.run(main())


def _passing(handler: Any) -> Any:
    async def check(event: Any) -> Any:
        return handler, {}, "yes"

    return check


def test_an_authorised_slow_press_shows_working_then_its_result_and_the_result_is_never_overwritten(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    done = card_actions.Card("done")

    async def slow(row: Any, event: Any, choice: str) -> card_actions.Answer:
        await asyncio.sleep(0.6)  # past the answer's deadline
        return card_actions.Answer("ok", "success", card=done)

    adapter, transport = _real_press(tmp_path, monkeypatch, check=_passing(slow), handler=slow)

    async def main() -> None:
        await adapter._card_action(dict(_EVENT))
        await _settle()
        texts = _texts(transport)
        assert len(texts) == 2 and "⏳" in texts[0] and "done" in texts[1] and "⏳" not in texts[1]

    asyncio.run(main())


def test_a_result_that_lands_before_the_working_patch_is_not_overwritten(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The settled flag: the press's result is patched while the ``working`` patch is still looking its card up."""
    done = card_actions.Card("done")

    async def slow(row: Any, event: Any, choice: str) -> card_actions.Answer:
        await asyncio.sleep(0.55)
        return card_actions.Answer("ok", "success", card=done)

    adapter, transport = _real_press(tmp_path, monkeypatch, check=_passing(slow), handler=slow, lookup_seconds=0.4)

    async def main() -> None:
        await adapter._card_action(dict(_EVENT))
        await _settle()
        texts = _texts(transport)
        assert len(texts) == 1 and "done" in texts[0] and "⏳" not in texts[0]

    asyncio.run(main())


def test_a_press_that_ends_without_a_card_before_the_working_patch_leaves_the_card_alone(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(row: Any, event: Any, choice: str) -> card_actions.Answer:
        await asyncio.sleep(0.55)
        return card_actions.Answer(card_actions.HANDLED)

    adapter, transport = _real_press(tmp_path, monkeypatch, check=_passing(slow), handler=slow, lookup_seconds=0.4)

    async def main() -> None:
        await adapter._card_action(dict(_EVENT))
        await _settle()
        assert transport.patches == []  # no stuck "working" card

    asyncio.run(main())


def test_an_authorised_press_that_ends_without_a_card_puts_the_card_back(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(row: Any, event: Any, choice: str) -> card_actions.Answer:
        await asyncio.sleep(0.6)
        return card_actions.Answer(card_actions.HANDLED)  # no card

    adapter, transport = _real_press(tmp_path, monkeypatch, check=_passing(slow), handler=slow)

    async def main() -> None:
        await adapter._card_action(dict(_EVENT))
        await _settle()
        texts = _texts(transport)
        assert len(texts) == 2 and "⏳" in texts[0]
        assert "⏳" not in texts[1] and "pick" in texts[1] and "Yes" in texts[1]  # as it was sent, with its button

    asyncio.run(main())


def test_a_fast_press_with_no_card_never_touches_the_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def quick(row: Any, event: Any, choice: str) -> card_actions.Answer:
        return card_actions.Answer(card_actions.HANDLED)

    adapter, transport = _real_press(tmp_path, monkeypatch, check=_passing(quick), handler=quick)

    async def main() -> None:
        await adapter._card_action(dict(_EVENT))
        await _settle()
        assert transport.patches == []

    asyncio.run(main())


def test_a_card_patched_in_place_is_cut_to_the_platform_limit() -> None:
    from looper.agents.channels.lark import _PATCH_CARD_BYTES, _fitted

    for text in ("short", "长" * 40_000, "x" * 90_000):
        content = _fitted(card_actions.Card(text, (card_actions.Button("Yes", "tok:yes"),)))
        assert len(json.dumps(content, ensure_ascii=False).encode()) <= _PATCH_CARD_BYTES
    assert "short" in json.dumps(_fitted(card_actions.Card("short")))
    assert json.dumps(_fitted(card_actions.Card("长" * 40_000)), ensure_ascii=False).count("…") == 1
