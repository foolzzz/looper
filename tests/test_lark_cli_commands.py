"""The Lark (lark-cli) channel's lark-cli calls, as lark-cli 1.0.97 takes them: a stand-in ``lark-cli`` on PATH
answers from a small world of profiles, users and events (and anything else as lark-cli does, with a JSON error on
stderr and a non-zero exit), so nothing reaches a real chat, user or account."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lark_cli_stand_in import BOT_MENTION, BOT_OPEN_ID, OPEN_ID, OTHER
from looper.agents.bus import MessageBus
from looper.agents.channels import lark_cli, lark_settings, lark_transport
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_cli import (
    LarkCliError, bot_info_command, consume_command, reaction_command, reply_command, search_command, send_command,
    whoami_command, resource_command,
)
from looper.agents.channels.lark_inbox import LarkInbox
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.supervisor import RECANCEL_SEC
from tests.time_scale_support import time_scale


def _calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _adapter(tmp_path: Path, profile: str = "", **kwargs: Any) -> LarkChannelAdapter:
    return LarkChannelAdapter(profile=profile, runtime_root=tmp_path, bot_open_id=BOT_OPEN_ID,
                              allowlist=SenderAllowlist("channel-lark", frozenset({OPEN_ID})), **kwargs)


@pytest.mark.parametrize("sender_type,group,kind", [
    ("user", True, "person"), ("app", True, "bot"), ("bot", True, "bot"), ("user", False, "person"),
])
def test_lark_sender_kind(tmp_path: Path, lark_cli_stand_in: Path, sender_type, group, kind) -> None:
    world_file = tmp_path / "world.json"
    world = json.loads(world_file.read_text())
    world["events"] = [{"type": "im.message.receive_v1", "chat_id": "oc_synthetic",
                        "chat_type": "group" if group else "p2p", "message_id": "om_synthetic",
                        "message_type": "text", "sender_id": OPEN_ID, "sender_type": sender_type,
                        "content": "hello", "mentions": [BOT_MENTION] if group else []}]
    world_file.write_text(json.dumps(world))

    async def body():
        bus = MessageBus(runtime_root=tmp_path)
        adapter = _adapter(tmp_path)
        adapter._bus, adapter._running = bus, True
        try:
            await asyncio.wait_for(adapter._run_event_consumer(), 5)
            (message,) = bus.journal.undelivered()
            assert message.payload["channel_context"]["sender_kind"] == kind
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(body())


@pytest.mark.parametrize("enabled,created", [(True, "1700000000123"), (True, None), (True, "invalid"), (False, "1700000000123")])
def test_cli_ingress_timing_reads_stdout_without_additional_calls(
    tmp_path, lark_cli_stand_in, monkeypatch, caplog, enabled, created,
):
    from datetime import datetime, timezone
    from looper.agents import chat_settings

    monkeypatch.setattr(chat_settings, "_metrics_enabled", enabled)
    caplog.set_level("INFO", logger="looper.agents.channels.lark")
    world_file = tmp_path / "world.json"
    world = json.loads(world_file.read_text())
    world["events"] = [{**world["events"][0], **({"create_time": created} if created is not None else {})}]
    world_file.write_text(json.dumps(world))

    async def main():
        bus = MessageBus(runtime_root=tmp_path)
        adapter = _adapter(tmp_path)
        adapter._bus, adapter._running = bus, True
        before = datetime.now(timezone.utc)
        try:
            await asyncio.wait_for(adapter._run_event_consumer(), 5)
            await asyncio.gather(*adapter._reactions._pending)
            (message,) = bus.journal.undelivered()
            lines = [r.message for r in caplog.records if r.message.startswith("lark_ingress ")]
            assert ("lark_ingress" in message.metadata) is enabled
            assert len(lines) == int(enabled)
            if enabled:
                metrics = message.metadata["lark_ingress"]
                read = datetime.fromisoformat(metrics["stdout_read_at"])
                locked = datetime.fromisoformat(metrics["lock_acquired_at"])
                routed = datetime.fromisoformat(metrics["route_decided_at"])
                assert before <= read <= locked <= routed <= datetime.now(timezone.utc)
                assert metrics["sender_name_lookup_ms"] == metrics["attachment_download_ms"] == 0
                if created == "1700000000123":
                    assert metrics["platform_sent_at"] == "2023-11-14T22:13:20.123000+00:00"
                    sent = datetime.fromisoformat(metrics["platform_sent_at"])
                    assert metrics["platform_to_stdout_ms"] == round((read - sent).total_seconds() * 1000)
                else:
                    assert "platform_sent_at" not in metrics and "platform_to_stdout_ms" not in metrics
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(main())
    assert sorted(_calls(lark_cli_stand_in)) == sorted([
        consume_command()[1:], reaction_command("om_9")[1:]])


@pytest.mark.parametrize("profile", ["", "work"])
def test_every_command_carries_the_profile_when_there_is_one(profile: str) -> None:
    head = ["lark-cli", *(["--profile", profile] if profile else [])]
    assert send_command(chat_id="oc_1", markdown="**hi**", profile=profile) == [
        *head, "im", "+messages-send", "--as", "bot", "--chat-id", "oc_1", "--markdown", "**hi**"]
    assert send_command(user_id=OPEN_ID, text="hi", profile=profile)[len(head) + 4:] == [
        "--user-id", OPEN_ID, "--text", "hi"]
    assert reply_command("om_1", markdown="**hi**", profile=profile) == [
        *head, "im", "+messages-reply", "--as", "bot", "--message-id", "om_1", "--markdown", "**hi**"]
    assert consume_command(profile) == [*head, "event", "consume", "im.message.receive_v1", "--as", "bot"]
    assert whoami_command(profile) == [*head, "whoami"]
    assert bot_info_command(profile) == [*head, "api", "GET", "/open-apis/bot/v3/info", "--as", "bot"]
    assert search_command(query="ada", profile=profile) == [
        *head, "contact", "+search-user", "--as", "user", "--query", "ada", "--page-size", "10"]
    assert search_command(open_ids=[OPEN_ID, OTHER], profile=profile)[-2:] == ["--user-ids", f"{OPEN_ID},{OTHER}"]


@pytest.mark.parametrize("bad", [{}, {"chat_id": "oc_1", "user_id": OPEN_ID, "text": "x"},
                                 {"chat_id": "oc_1"}, {"chat_id": "oc_1", "text": "x", "markdown": "x"}])
def test_a_send_names_one_target_and_one_body(bad: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        send_command(**bad)


def test_thread_reply_preserves_message_target_profile_and_idempotency_key() -> None:
    command = reply_command("om_syntheticthreadreply", markdown="review received", profile="work",
                            idempotency_key="synthetic-thread-reply", reply_in_thread=True)
    assert command[:8] == ["lark-cli", "--profile", "work", "im", "+messages-reply", "--as", "bot", "--message-id"]
    assert command[8] == "om_syntheticthreadreply"
    assert command[command.index("--markdown") + 1] == "review received"
    assert command[command.index("--idempotency-key") + 1] == "synthetic-thread-reply"
    assert command.count("--reply-in-thread") == 1
    assert "--reply-in-thread" not in reply_command("om_syntheticgroupreply", text="received")


@pytest.mark.parametrize("key", ["x", "x" * 50, "x" * 51, "晨报" * 60])
def test_keys_are_stable_across_processes_and_short_keys_stay_unchanged(key: str) -> None:
    command = send_command(user_id=OPEN_ID, text="brief", idempotency_key=key)
    mapped = command[command.index("--idempotency-key") + 1]
    assert 0 < len(mapped) <= 50
    if len(key) <= 50:
        assert mapped == key
    reply = reply_command("om_synthetic", text="brief", idempotency_key=key)
    assert reply[reply.index("--idempotency-key") + 1] == mapped
    script = "from looper.agents.channels.lark_cli import _key; import sys; print(_key(sys.argv[1])[-1])"
    for seed in ("1", "2"):
        assert subprocess.check_output([sys.executable, "-c", script, key], text=True,
                                       env={**os.environ, "PYTHONHASHSEED": seed}).strip() == mapped


@pytest.mark.parametrize("reply_to", [None, "om_synthetic"])
def test_local_validation_is_a_rejected_post(tmp_path: Path, lark_cli_stand_in: Path, reply_to) -> None:
    from looper.agents.channels.base import PostOutcome
    from looper.agents.task_notice import NotifyTarget, TargetKind

    receipt = asyncio.run(_adapter(tmp_path).post(
        NotifyTarget(TargetKind.USER, OPEN_ID), "brief", reply_to=reply_to, idempotency_key=""))
    assert receipt.result is PostOutcome.REJECTED
    assert _calls(lark_cli_stand_in) == []


@pytest.mark.parametrize("method, kwargs", [("send", {"text": "brief"}),
                                          ("send", {"user_id": OPEN_ID}),
                                          ("reply", {"message_id": "om_synthetic"})])
def test_cli_argument_validation_is_typed_not_sent(lark_cli_stand_in, method, kwargs) -> None:
    from looper.agents.channels.lark_transport import CliTransport

    with pytest.raises(LarkCliError) as failure:
        asyncio.run(getattr(CliTransport(), method)(**kwargs))
    assert failure.value.not_sent and failure.value.refused
    assert _calls(lark_cli_stand_in) == []


@pytest.mark.parametrize("raw", ["work; rm -rf /", "-x", " " * 3 + "a b"])
def test_a_profile_is_a_name(raw: str) -> None:
    with pytest.raises(ValueError):
        lark_cli.profile_name(raw)
    assert lark_cli.profile_name("  cli_a945b6dd.prod@x ") == "cli_a945b6dd.prod@x"


@pytest.mark.parametrize(("subtype", "unsent"), [
    ("dns", True), ("tls", True), ("transport", False), ("timeout", False), ("server_error", False),
])
def test_only_dns_and_tls_prove_a_lark_call_was_not_sent(monkeypatch: pytest.MonkeyPatch, subtype: str,
                                                         unsent: bool) -> None:
    """Connection refused is ``network`` / ``transport``: lark-cli has no subtype that proves it was unsent."""
    from looper.agents.channels.lark_transport import CliTransport

    payload = json.dumps({"ok": False, "error": {"type": "network", "subtype": subtype, "message": "synthetic"}})
    monkeypatch.setattr(lark_cli, "send_command", lambda **_: ["/bin/sh", "-c",
                                                               f"printf '%s\\n' {json.dumps(payload)} >&2; exit 1"])

    async def main() -> None:
        with pytest.raises(LarkCliError) as failure:
            await CliTransport().send(chat_id="oc_synthetic", text="synthetic")
        error = failure.value
        assert error.not_sent is unsent and error.refused is unsent
        assert error.error_type == ("timeout" if subtype == "timeout" else "network")

    asyncio.run(main())


def test_a_schedule_notice_key_reaches_lark_cli(tmp_path: Path, lark_cli_stand_in: Path) -> None:
    from looper.agents.channels.outbound import derived_key

    adapter = _adapter(tmp_path)
    long_text = "a" * 2000 + "\n" + "b" * 2000
    assert asyncio.run(adapter.notify(OPEN_ID, "告警", idempotency_key="looper-notice-7")).success
    assert asyncio.run(adapter.notify(OPEN_ID, "告警", idempotency_key="looper-notice-7")).success
    assert asyncio.run(adapter.notify("oc_synthetic", long_text, idempotency_key="looper-notice-7")).success
    calls = _calls(lark_cli_stand_in)
    keys = [call[call.index("--idempotency-key") + 1] for call in calls]
    expect = [derived_key(adapter.channel_id, "looper-notice-7", part) for part in (0, 1)]
    assert keys == ["looper-notice-7", "looper-notice-7", *expect]


def test_replies_go_as_markdown_to_their_chat_and_messages_as_text_to_a_user(tmp_path: Path,
                                                                              lark_cli_stand_in: Path) -> None:
    adapter = _adapter(tmp_path, profile="other")
    adapter._correlation_chat["c1"] = "oc_dm"
    reply = MessageEnvelope.create(source=channel_address("lark"), target=channel_address("lark"),
                                   message_type=MessageType.AGENT_REPLY, payload={"text": "**2** tasks run"},
                                   correlation_id="c1")
    assert asyncio.run(adapter.deliver(reply)).success
    assert asyncio.run(adapter.notify(OPEN_ID, "告警")).success
    assert _calls(lark_cli_stand_in) == [
        ["--profile", "other", "im", "+messages-send", "--as", "bot", "--chat-id", "oc_dm", "--markdown",
         "**2** tasks run"],
        ["--profile", "other", "im", "+messages-send", "--as", "bot", "--user-id", OPEN_ID, "--text", "告警"],
    ]


@pytest.mark.parametrize("group_message", [None, "om_11"])
def test_an_answer_that_starts_with_an_at_mention_is_delivered(tmp_path: Path, lark_cli_stand_in: Path,
                                                               group_message: str | None) -> None:
    adapter = _adapter(tmp_path)
    adapter._correlation_chat["c1"] = "oc_group"
    if group_message:
        adapter._group_message["c1"] = group_message
    text = "@Ada Lovelace the task is done"
    reply = MessageEnvelope.create(source=channel_address("lark"), target=channel_address("lark"),
                                   message_type=MessageType.AGENT_REPLY, payload={"text": text}, correlation_id="c1")
    assert asyncio.run(adapter.deliver(reply)).success
    # lark-cli turns the leading "@@" back into "@", so the chat shows the answer as written.
    assert _calls(lark_cli_stand_in)[-1][-2:] == ["--markdown", "@" + text]


def test_a_failed_send_says_why(tmp_path: Path, lark_cli_stand_in: Path) -> None:
    adapter = _adapter(tmp_path)
    adapter._correlation_chat["c1"] = "oc_gone"
    reply = MessageEnvelope.create(source=channel_address("lark"), target=channel_address("lark"),
                                   message_type=MessageType.AGENT_REPLY, payload={"text": "x"}, correlation_id="c1")
    receipt = asyncio.run(adapter.deliver(reply))
    assert (receipt.success, receipt.error) == (False, "lark-cli exited 2: Bot/User can NOT be out of the chat")
    notified = asyncio.run(adapter.notify("ou_gone", "x"))
    assert (notified.success, notified.error) == (False, "lark-cli exited 2: Bot/User can NOT be out of the chat")


def test_direct_messages_and_group_mentions_of_the_bot_reach_the_manager(tmp_path: Path,
                                                                         lark_cli_stand_in: Path) -> None:
    rejected: list[tuple[str, str | None]] = []

    async def on_rejected(sender_id: str, chat_id: str | None) -> None:
        rejected.append((sender_id, chat_id))

    async def main() -> Any:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = _adapter(tmp_path, on_rejected=on_rejected)
        adapter._bus = bus  # what start() sets
        adapter._running = True
        await asyncio.wait_for(adapter._run_event_consumer(), timeout=10)  # the stand-in prints its events, exits
        queue = bus.get_queue("manager")
        messages = [queue.get_nowait() for _ in range(queue.qsize())]
        await asyncio.wait_for(asyncio.gather(*adapter._reactions._pending), timeout=10)
        await bus.shutdown()
        return messages, dict(adapter._correlation_chat), dict(adapter._group_message)

    messages, conversations, replies_to = asyncio.run(main())
    direct, group = messages
    assert direct.payload["text"] == "status please"
    assert direct.payload["channel_context"] == {"chat_id": "oc_dm", "chat_type": "p2p", "sender_id": OPEN_ID,
                                                 "message_id": "om_9", "sender_kind": "person"}
    # The @-mention is taken out; the Manager is told who wrote, by the name the contact search finds.
    assert group.payload["text"] == "what runs now?"
    assert group.payload["channel_context"] == {"chat_id": "oc_group", "chat_type": "group", "sender_id": OPEN_ID,
                                                "message_id": "om_11", "sender_name": "Ada Lovelace",
                                                "sender_kind": "person"}
    assert conversations == {direct.correlation_id: "oc_dm", group.correlation_id: "oc_group"}
    assert replies_to == {group.correlation_id: "om_11"}
    # The unlisted sender's @-mention: who and in which chat, never what; the other group messages: nothing.
    assert rejected == [(OTHER, "oc_group")]
    calls = _calls(lark_cli_stand_in)
    assert calls[0] == consume_command()[1:]
    assert sorted(calls[1:]) == sorted([reaction_command("om_9")[1:], reaction_command("om_11")[1:],
                                        ["contact", "+search-user", "--as", "user", "--user-ids", OPEN_ID]])


def _group_envelope(kind: MessageType, payload: dict[str, Any]) -> MessageEnvelope:
    return MessageEnvelope.create(source=channel_address("lark"), target=channel_address("lark"), message_type=kind,
                                  payload=payload, correlation_id="c1")


def test_rich_posts_and_unsupported_types_through_the_cli_event_stream(
    tmp_path: Path, lark_cli_stand_in: Path,
) -> None:
    post = ('Weekly\n**Hello** [Spec](https://example.com/spec)\n![Image](img_v3_a1)\n\n'
            '```go\n    fmt.Println(1)\n```\n<file key="file_v3_b2" name="a \\"q\\".pdf"/>')
    event = {"type": "im.message.receive_v1", "chat_id": "oc_dm", "chat_type": "p2p",
             "sender_id": OPEN_ID, "sender_type": "user"}
    events = [
        {**event, "message_id": "om_post", "message_type": "post", "content": post},
        {**event, "message_id": "om_group_post", "chat_id": "oc_group", "chat_type": "group",
         "message_type": "post", "content": "@@HelperBot 看看", "mentions": [BOT_MENTION]},
        {**event, "message_id": "om_sticker", "message_type": "sticker", "content": "[Sticker]"},
        {**event, "message_id": "om_image", "message_type": "image", "content": "[Image: img_v3_a1]"},
        {**event, "message_id": "om_file", "message_type": "file",
         "content": '<file key="file_v3_b2" name="notes.txt"/>'},
        {**event, "message_id": "om_refused", "sender_id": OTHER,
         "message_type": "sticker", "content": "[Sticker]"},
        {**event, "message_id": "om_bot", "sender_type": "bot", "sender_id": BOT_OPEN_ID,
         "message_type": "post", "content": post},
        {**event, "message_id": "om_unaddressed", "chat_type": "group", "message_type": "post", "content": post},
        {"schema": "2.0", "event": {"message": {"message_type": "interactive"}}},
    ]
    world_file = tmp_path / "world.json"
    world = json.loads(world_file.read_text())
    world["events"] = events
    world["resources"] = {
        "om_post/img_v3_a1": {"base64": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()},
        "om_post/file_v3_b2": {"base64": base64.b64encode(b"%PDF-1.7").decode()},
        "om_image/img_v3_a1": {"base64": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()},
        "om_file/file_v3_b2": {"base64": base64.b64encode(b"hello").decode()},
    }
    world_file.write_text(json.dumps(world))
    rejected: list[tuple[str, str | None]] = []

    async def on_rejected(sender_id: str, chat_id: str | None) -> None:
        rejected.append((sender_id, chat_id))

    async def main() -> list[MessageEnvelope]:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = _adapter(tmp_path, on_rejected=on_rejected)
        adapter._bus, adapter._running = bus, True
        try:
            await asyncio.wait_for(adapter._run_event_consumer(), 10)
            await asyncio.wait_for(asyncio.gather(*adapter._reactions._pending), 10)
            return bus.journal.undelivered()
        finally:
            await adapter.stop()
            await bus.shutdown()

    messages = asyncio.run(main())
    dm_ids = [
        m.payload["channel_context"]["message_id"]
        for m in messages
        if m.payload["channel_context"]["chat_id"] == "oc_dm"
    ]
    assert dm_ids == ["om_post", "om_image", "om_file"]
    by_id = {m.payload["channel_context"]["message_id"]: m for m in messages}
    direct, group, image, file = (by_id["om_post"], by_id["om_group_post"], by_id["om_image"], by_id["om_file"])
    assert direct.payload["text"] == (
        'Weekly\n**Hello** [Spec](https://example.com/spec)\n[image 1]\n\n'
        '```go\n    fmt.Println(1)\n```\n[file 2: a "q".pdf]')
    assert image.payload["attachments"][0]["state"] == "saved"
    assert file.payload["text"] == "[file 1: notes.txt]"
    assert file.payload["attachments"][0]["state"] == "saved"
    assert group.payload["text"] == "看看"
    assert group.payload["channel_context"]["sender_name"] == "Ada Lovelace"
    assert rejected == [(OTHER, None)]
    assert sorted(_calls(lark_cli_stand_in)) == sorted([
        consume_command()[1:], reaction_command("om_post")[1:], reaction_command("om_group_post")[1:],
        reaction_command("om_image")[1:], reaction_command("om_file")[1:],
        resource_command("om_post", "img_v3_a1", "image", "1.part")[1:],
        resource_command("om_post", "file_v3_b2", "file", "2.part")[1:],
        resource_command("om_image", "img_v3_a1", "image", "1.part")[1:],
        resource_command("om_file", "file_v3_b2", "file", "1.part")[1:],
        ["contact", "+search-user", "--as", "user", "--user-ids", OPEN_ID],
        *[send_command(chat_id="oc_dm", text=f"暂不支持这类飞书消息（{kind}），请发文字、富文本、图片或文件。")[1:]
          for kind in ("sticker",)],
    ])


def test_in_a_group_the_status_and_the_answer_reply_to_the_message_and_progress_goes_to_the_chat(
    tmp_path: Path, lark_cli_stand_in: Path,
) -> None:
    async def main() -> list[bool]:
        adapter = _adapter(tmp_path)
        adapter._correlation_chat["c1"] = "oc_group"
        adapter._group_message["c1"] = "om_11"
        phase = {"text": "thinking", "phase": True, "activity": "thinking"}
        return [(await adapter.deliver(_group_envelope(kind, payload))).success for kind, payload in (
            (MessageType.STATUS_UPDATE, phase),
            (MessageType.AGENT_REPLY, {"text": "任务已创建：**calc**"}),
            (MessageType.STATUS_UPDATE, {"text": "进度更新: 0/1 完成", "task_id": "t1", "status": "executing"}),
        )]

    assert asyncio.run(main()) == [True, True, True]
    calls = _calls(lark_cli_stand_in)
    status, final_edit, progress = calls
    assert status[:-1] == reply_command("om_11", text="")[1:-1] and status[-1].startswith("⏳ 处理中")
    # Single-bubble finalization replaces the status message in place with the Markdown answer.
    assert final_edit == [
        "im", "+messages-edit", "--as", "bot", "--message-id", "om_r0001", "--markdown", "任务已创建：**calc**",
    ]
    assert progress == send_command(chat_id="oc_group", markdown="进度更新: 0/1 完成")[1:]


def test_a_consumer_that_stops_is_started_again_after_a_pause(tmp_path: Path, lark_cli_stand_in: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    pauses: list[float] = []
    sleep = asyncio.sleep

    async def main() -> None:
        adapter = _adapter(tmp_path)
        adapter._bus = MessageBus(runtime_root=tmp_path)
        adapter._running = True

        async def pause(seconds: float) -> None:
            pauses.append(seconds)
            if len(pauses) == 2:
                adapter._running = False
            await sleep(0)

        monkeypatch.setattr(asyncio, "sleep", pause)
        await asyncio.wait_for(adapter._event_collector_loop(), timeout=10)
        await adapter.stop()  # with the reactions to the messages it got still running
        await adapter._bus.shutdown()

    asyncio.run(main())
    consumers = [c for c in _calls(lark_cli_stand_in) if c[:2] == ["event", "consume"]]
    assert pauses == [10, 10] and len(consumers) == 2  # not a tight loop of lark-cli processes


# --- The bot, and why the channel would not start ---


@pytest.mark.parametrize(("config", "problem", "bot"), [
    ({"profile": ""}, None, ("HelperBot", "cli_main", "cli_main")),
    ({"profile": "other"}, None, ("OtherBot", "cli_other", "other")),
    ({"profile": "out"}, "lark-cli cannot act as the bot: lark-cli is not signed in for this profile", None),
    ({"profile": "gone"}, 'lark-cli cannot act as the bot: lark-cli exited 3: profile "gone" not found', None),
    ({"profile": "other", "allowlist_app_id": "cli_main"},
     "the sender allowlist was made for app cli_main; profile other is app cli_other; open_ids differ per app",
     ("OtherBot", "cli_other", "other")),
])
def test_the_start_check(lark_cli_stand_in: Path, config: dict[str, str], problem: str | None,
                         bot: tuple[str, str, str] | None) -> None:
    found_problem, identity = asyncio.run(lark_cli.check(config, fresh=True))
    assert (found_problem or "").startswith(problem or "") and (found_problem is None) == (problem is None)
    assert (None if identity is None else (identity.bot_name, identity.app_id, identity.profile)) == bot


def test_the_identity_is_kept_briefly(lark_cli_stand_in: Path) -> None:
    asyncio.run(lark_cli.identity())
    asyncio.run(lark_cli.identity())
    assert len(_calls(lark_cli_stand_in)) == 2  # whoami and the bot's info, once
    asyncio.run(lark_cli.identity(fresh=True))
    assert len(_calls(lark_cli_stand_in)) == 4


# --- People ---


def test_search_and_names(lark_cli_stand_in: Path) -> None:
    found = asyncio.run(lark_cli.search_people("ada"))
    assert found == [{"open_id": OPEN_ID, "name": "Ada Lovelace", "email": "ada@example.test", "department": "R&D"}]
    assert asyncio.run(lark_cli.names([OPEN_ID, OTHER])) == {OPEN_ID: "Ada Lovelace", OTHER: "Alan Turing"}
    calls = len(_calls(lark_cli_stand_in))
    assert asyncio.run(lark_cli.names([OPEN_ID])) == {OPEN_ID: "Ada Lovelace"}  # remembered
    assert len(_calls(lark_cli_stand_in)) == calls


def test_one_unknown_id_does_not_hide_the_other_names(lark_cli_stand_in: Path) -> None:
    # lark-cli fails the whole batch for one id it cannot resolve; each is then looked up alone.
    assert asyncio.run(lark_cli.names([OPEN_ID, "ou_unknown0001"])) == {OPEN_ID: "Ada Lovelace"}


def test_people_search_refuses_an_empty_or_long_query() -> None:
    for query in ("  ", "x" * 51):
        with pytest.raises(ValueError):
            asyncio.run(lark_settings.people(query))


# --- The allowlist's app ---


@pytest.mark.parametrize(("before", "after", "bound"), [
    # A new allowlist is bound to the saved profile's app.
    ({}, {"allowed_open_ids": [OPEN_ID]}, "cli_main"),
    ({}, {"profile": "other", "allowed_open_ids": [OPEN_ID]}, "cli_other"),
    # An unchanged allowlist keeps its app, also under a profile of another app (which then does not start).
    ({"allowed_open_ids": [OPEN_ID], "allowlist_app_id": "cli_main"},
     {"profile": "other", "allowed_open_ids": [OPEN_ID], "allowlist_app_id": "cli_forged"}, "cli_main"),
    # A changed one takes the profile's app; an empty one has none; lark-cli unable to tell leaves it unknown.
    ({"allowed_open_ids": [OPEN_ID], "allowlist_app_id": "cli_main"},
     {"profile": "other", "allowed_open_ids": [OTHER]}, "cli_other"),
    ({"allowed_open_ids": [OPEN_ID], "allowlist_app_id": "cli_main"}, {"allowed_open_ids": []}, None),
    ({}, {"profile": "out", "allowed_open_ids": [OPEN_ID]}, None),
])
def test_the_allowlist_is_bound_to_an_app(lark_cli_stand_in: Path, before: dict[str, Any], after: dict[str, Any],
                                          bound: str | None) -> None:
    stored = asyncio.run(lark_settings.bound_config(before, after))
    assert stored.get("allowlist_app_id") == bound
    assert "app_id_env" not in stored and "profile" in stored


def test_without_lark_cli_the_check_says_so(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    lark_cli.forget()
    problem, identity = asyncio.run(lark_cli.check({}, fresh=True))
    assert identity is None and problem.startswith("lark-cli cannot act as the bot: lark-cli could not start")
    with pytest.raises(LarkCliError):
        asyncio.run(lark_cli.search_people("ada"))
    lark_cli.forget()


def test_a_cancelled_call_leaves_no_lark_cli_behind(tmp_path: Path) -> None:
    from fake_claude import fake_claude

    pid_file = tmp_path / "pid"
    slow = tmp_path / "lark-cli"
    fake_claude(slow, f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")

    async def main() -> None:
        call = asyncio.ensure_future(lark_cli.run([str(slow)]))
        while not pid_file.exists() or not pid_file.read_text():
            await asyncio.sleep(0.02)
        call.cancel()  # what the channel's stop() does to a reaction call still running
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(asyncio.wait_for(main(), timeout=20))
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def _cancel_with_next_result(monkeypatch: pytest.MonkeyPatch, task: asyncio.Task[Any],
                             from_this_thread: Callable[[], bool], *, result_ready: bool = True) -> list[bool]:
    """Cancel ``task`` in the same loop callback that hands it a result from a matching ``_off_loop`` thread.

    With ``result_ready`` the result is set first and the cancellation requested before the task runs again; without
    it the cancellation comes first, while the result is not set yet. The returned list is non-empty once that has
    happened.
    """
    loop = asyncio.get_running_loop()
    threadsafe = loop.call_soon_threadsafe
    fired: list[bool] = []

    def hand_over(callback: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if fired or threading.current_thread().name != "lark-off-loop" or not from_this_thread():
            return threadsafe(callback, *args, **kwargs)

        def hand_over_and_cancel() -> None:
            if result_ready:
                callback(*args)
            fired.append(True)
            task.cancel()
            if not result_ready:
                callback(*args)

        return threadsafe(hand_over_and_cancel)

    monkeypatch.setattr(loop, "call_soon_threadsafe", hand_over)
    return fired


def test_a_cancel_arriving_as_the_start_completes_ends_the_call_and_reaps_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fake_claude import fake_claude

    slow = tmp_path / "lark-cli"
    fake_claude(slow, "import time\ntime.sleep(60)\n")
    children: list[subprocess.Popen[bytes]] = []

    class Started(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            children.append(self)

    monkeypatch.setattr(subprocess, "Popen", Started)

    async def main() -> None:
        call = asyncio.create_task(lark_cli.run([str(slow)], timeout=5))
        fired = _cancel_with_next_result(monkeypatch, call, lambda: True)  # the first result is the start's
        done, _ = await asyncio.wait({call}, timeout=15)
        assert done and fired
        assert call.cancelled(), repr(call.exception())
        assert children[0].returncode == -signal.SIGKILL  # reaped before the call ended

    try:
        asyncio.run(main())
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(5)


@pytest.mark.parametrize("overtaken", [False, True], ids=["result-received", "result-overtaken"])
def test_a_stop_arriving_as_a_send_finishes_ends_and_records_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lark_cli_stand_in: Path, overtaken: bool,
) -> None:
    """A send that succeeded is recorded once, whether the stop's cancellation lands after the call received the
    result or before it did (without outbound delivery control, the send carries no idempotency key, so a replay
    would be a second message)."""
    joined, take = lark_cli._joined, lark_cli._take
    send_readers: set[int] = set()

    def reading(process: Any, *args: Any) -> tuple[str, bytes, bytes]:
        result = take(process, *args)
        if "+messages-send" in process.args:
            send_readers.add(threading.get_ident())
        return result

    async def main() -> None:
        sent, release = asyncio.Event(), asyncio.Event()

        async def held(process: Any, timeout: float, **kwargs: Any) -> tuple[bytes, bytes]:
            # Pause on this task, after it received the result, so stop() and the delivery record share a turn.
            result = await joined(process, timeout, **kwargs)
            if not overtaken and "+messages-send" in getattr(process, "args", ()):
                sent.set()
                await release.wait()
            return result

        monkeypatch.setattr(lark_cli, "_joined", held)
        monkeypatch.setattr(lark_cli, "_take", reading)
        bus = MessageBus(runtime_root=tmp_path)
        adapter = _adapter(tmp_path)
        recorded: list[bool] = []
        adapter.delivery_observer = recorded.append
        envelope = MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark"), message_type=MessageType.AGENT_REPLY,
            payload={"text": "synthetic reply"}, metadata={"reply_route": {"chat_id": "oc_synthetic"}})
        await bus.publish(envelope)
        adapter._bus, adapter._running = bus, True
        adapter._outbound_task = outbound = asyncio.create_task(adapter._outbound_loop())
        stopping = None
        scale = time_scale()
        try:
            if overtaken:
                fired = _cancel_with_next_result(monkeypatch, outbound,
                                                 lambda: threading.get_ident() in send_readers)
                async with asyncio.timeout(10 * scale):
                    while not fired:
                        await asyncio.sleep(0.01)
            else:
                await asyncio.wait_for(sent.wait(), 10 * scale)
                # The call finishes and stop() cancels the outbound loop in the same turn of the event loop.
                release.set()
            stopping = asyncio.create_task(adapter.stop())
            done, _ = await asyncio.wait({stopping}, timeout=(RECANCEL_SEC + 2) * scale)
            assert done, "stop() is still waiting for the outbound loop"
            stopping.result()
            assert outbound.done()
            sends = [call for call in _calls(lark_cli_stand_in) if "+messages-send" in call]
            assert len(sends) == 1 and "--idempotency-key" not in sends[0]
            await bus.wait_for_delivered()  # drain any in-flight settle_soon write-through batch
            delivered_log = tmp_path / ".local" / "agent-bus" / "delivered.txt"
            delivered = delivered_log.read_text().splitlines() if delivered_log.exists() else []
            assert recorded == [True]
            assert bus.journal.undelivered() == []  # a restart does not send it again
            assert delivered == [envelope.message_id]
            if not overtaken and sys.version_info < (3, 12):
                # The send is awaited directly, not through wait_for, so nothing swallows this cancellation.
                assert outbound.cancelling() == 1
        finally:
            for task in (stopping, outbound):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.wait({task}, timeout=5)
            await bus.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize("tracking", [False, True], ids=["bare", "thread-tracking"])
@pytest.mark.parametrize("route", ["private", "group"])
@pytest.mark.parametrize("result_ready", [True, False], ids=["result-ready", "result-not-ready"])
def test_a_send_that_succeeded_as_the_stop_cancelled_it_is_not_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lark_cli_stand_in: Path, result_ready: bool, route: str,
    tracking: bool,
) -> None:
    """lark-cli has exited successfully and the cancellation lands before the call resumes: the delivery is recorded,
    the stop ends within one repeat of its cancellation, and a restart does not send the message again."""
    take = lark_cli._take
    send_readers: set[int] = set()
    send_children: list[subprocess.Popen[bytes]] = []
    verb = "+messages-reply" if route == "group" else "+messages-send"

    def reading(process: Any, *args: Any) -> tuple[str, bytes, bytes]:
        result = take(process, *args)
        if verb in process.args:
            send_readers.add(threading.get_ident())
            send_children.append(process)
        return result

    async def remember(chat_id: str, thread_id: str) -> None:
        return None

    def adapter_on(bus: MessageBus, recorded: list[bool]) -> LarkChannelAdapter:
        adapter = _adapter(tmp_path)
        if tracking:
            adapter._transport.inner.on_thread_activity = remember
        adapter.delivery_observer = recorded.append
        adapter._bus, adapter._running = bus, True
        adapter._outbound_task = asyncio.create_task(adapter._outbound_loop())
        return adapter

    def reply(text: str) -> MessageEnvelope:
        meta = {"chat_id": "oc_synthetic", **({"reply_to": "om_synthetic"} if route == "group" else {})}
        return MessageEnvelope.create(
            source=MANAGER_ADDRESS, target=channel_address("lark"), message_type=MessageType.AGENT_REPLY,
            payload={"text": text}, metadata={"reply_route": meta})

    def sends() -> list[list[str]]:
        return [call for call in _calls(lark_cli_stand_in) if verb in call]

    async def main() -> None:
        monkeypatch.setattr(lark_cli, "_take", reading)
        bus = MessageBus(runtime_root=tmp_path)
        envelope = reply("synthetic reply")
        await bus.publish(envelope)
        recorded: list[bool] = []
        adapter = adapter_on(bus, recorded)
        outbound = adapter._outbound_task
        fired = _cancel_with_next_result(monkeypatch, outbound, lambda: threading.get_ident() in send_readers,
                                         result_ready=result_ready)
        scale = time_scale()
        try:
            async with asyncio.timeout(10 * scale):
                while not fired:
                    await asyncio.sleep(0.01)
            stopping = asyncio.create_task(adapter.stop())
            done, _ = await asyncio.wait({stopping}, timeout=(RECANCEL_SEC + 2) * scale)
            assert done, "stop() is still waiting for the outbound loop"
            stopping.result()
            assert outbound.done()
            # Drain any in-flight settle_soon write-through batch before inspecting delivered state.
            await bus.wait_for_delivered()
            assert [child.returncode for child in send_children] == [0]  # reaped
            assert recorded == [True]
            assert bus.journal.undelivered() == []
        finally:
            await adapter.stop()
            await bus.shutdown()

        # Restart over the same journal. A replay would be queued ahead of the next message.
        again = MessageBus(runtime_root=tmp_path)
        recorded = []
        second = adapter_on(again, recorded)
        try:
            await again.start()
            await again.publish(reply("next synthetic reply"))
            async with asyncio.timeout(10 * scale):
                while not recorded:
                    await asyncio.sleep(0.01)
                await again.wait_for_delivered()
                while again.journal.undelivered():
                    await asyncio.sleep(0.01)
        finally:
            await second.stop()
            await again.shutdown()
        assert recorded == [True]
        assert [call.count("synthetic reply") for call in sends()] == [1, 0]
        assert all("--idempotency-key" not in call for call in sends())
        looked_up = any("om_" in arg and "/messages/" in arg for call in _calls(lark_cli_stand_in) for arg in call)
        assert looked_up or not tracking, _calls(lark_cli_stand_in)

    asyncio.run(main())


def _hold_reader(monkeypatch: pytest.MonkeyPatch, pick: Callable[[int], bool]) -> list[Any]:
    """For the picked call (counted from 1): its child has exited and been read, and the reader hands the result
    over only once a cancellation has arrived. The returned list holds that child once its result is held."""
    take = lark_cli._take
    held: list[Any] = []
    count = [0]

    def reading(process: Any, timeout: float, cancelled: threading.Event) -> tuple[str, bytes, bytes]:
        count[0] += 1
        picked = pick(count[0])
        result = take(process, timeout, cancelled)
        if picked:
            held.append(process)
            cancelled.wait(30)
        return result

    monkeypatch.setattr(lark_cli, "_take", reading)
    return held


_OK_ANSWER = ["/bin/echo", '{"ok": true, "data": {"message_id": "om_synthetic_sent"}}']


def test_a_stop_during_a_thread_catch_up_read_is_not_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that finishes as the stop cancels it ends there: its scan asks for no further page."""
    held = _hold_reader(monkeypatch, lambda number: number == 1)
    calls: list[str] = []

    async def main() -> None:
        adapter = _adapter(tmp_path)
        adapter._inbox = await LarkInbox.open(tmp_path / "inbox.sqlite3")

        async def recent(*_: Any) -> list[str]:
            return ["omt_synthetic"]

        async def roots(*_: Any, **__: Any) -> dict[str, Any]:
            return {"roots": [], "has_more": False}

        async def thread(thread_id: str, page_token: str = "") -> dict[str, Any]:
            calls.append(page_token)
            await lark_cli.run(_OK_ANSWER if len(calls) == 1 else ["/bin/sleep", "20"])
            return {"messages": [], "has_more": True, "page_token": page_token + "x", "chat_type": "group"}

        monkeypatch.setattr(adapter._inbox, "recent_threads", recent)
        adapter._transport.list_threads = roots
        adapter._transport.list_thread_messages = thread
        stats = dict.fromkeys(("failures", "threads_scanned", "thread_failures", "thread_roots_capped",
                               "messages_found", "handled", "duplicates", "too_old"), 0)
        adapter._running = True
        adapter._catchup_task = catching = asyncio.create_task(
            adapter._catchup_threads("oc_synthetic", start=0, end=time.time(), stats=stats))
        async with asyncio.timeout(10):
            while not held:
                await asyncio.sleep(0.01)
        stopping = asyncio.create_task(adapter.stop())
        try:
            done, _ = await asyncio.wait({stopping}, timeout=10)
            assert done, "stop() is still waiting for the catch-up reads"
            stopping.result()
            assert catching.cancelled()
            assert calls == [""]
        finally:
            for task in (stopping, catching):
                while not task.done():
                    task.cancel()
                    await asyncio.wait({task}, timeout=1)

    asyncio.run(main())


def test_a_deadline_over_the_name_lookups_expires_on_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The batch lookup fails, and the first single lookup finishes as the deadline expires: no lookup follows."""
    held = _hold_reader(monkeypatch, lambda number: number == 2)
    lookups: list[list[str]] = []

    def search(*, open_ids: Any = (), **_: Any) -> list[str]:
        lookups.append(list(open_ids))
        if len(lookups) == 1:
            return ["/usr/bin/false"]
        return _OK_ANSWER if len(lookups) == 2 else ["/bin/sleep", "20"]

    monkeypatch.setattr(lark_cli, "search_command", search)
    lark_cli.forget()

    async def main() -> None:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(3):
                await lark_cli.names([f"ou_synthetic_{number}" for number in range(3)])
        assert held, "the deadline expired before the lookup under test"
        assert time.monotonic() - started < 10
        assert len(lookups) == 2

    asyncio.run(main())


@pytest.mark.parametrize("tracking", [False, True], ids=["bare", "thread-tracking"])
@pytest.mark.parametrize("script", [
    """echo '{"ok": false, "error": {"message": "synthetic refusal"}}'""",
    "echo 'not json'",
    """echo '["not an object"]'""",
    """echo '{"ok": true}'; exit 1""",
], ids=["ok-false", "not-json", "not-an-object", "non-zero-exit"])
def test_a_cancelled_send_that_did_not_succeed_stays_cancelled(
    monkeypatch: pytest.MonkeyPatch, script: str, tracking: bool,
) -> None:
    held = _hold_reader(monkeypatch, lambda number: number == 1)
    monkeypatch.setattr(lark_cli, "send_command", lambda **_: ["/bin/sh", "-c", script])

    async def main() -> None:
        transport = lark_transport.CliTransport()
        if tracking:
            async def remember(chat_id: str, thread_id: str) -> None:
                return None

            transport.on_thread_activity = remember
        sending = asyncio.create_task(transport.send(chat_id="oc_synthetic", text="synthetic"))
        async with asyncio.timeout(10):
            while not held:
                await asyncio.sleep(0.01)
        sending.cancel()
        done, _ = await asyncio.wait({sending}, timeout=10)
        assert done
        assert sending.cancelled(), repr(sending.exception())
        assert held[0].returncode is not None  # reaped

    asyncio.run(main())


def test_stop_leaves_the_event_consumer_time_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fake_claude import fake_claude

    pid_file = tmp_path / "pid"
    deaf = tmp_path / "lark-cli"
    # Ignores the end of its input, so only the SIGTERM that follows the stop grace ends it.
    fake_claude(deaf, f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    monkeypatch.setattr(lark_cli, "consume_command", lambda profile=None: [str(deaf)])

    async def main() -> None:
        adapter = _adapter(tmp_path)
        adapter._running = True
        adapter._collector_task = asyncio.create_task(adapter._event_collector_loop())
        while not pid_file.exists() or not pid_file.read_text():
            await asyncio.sleep(0.02)
        await adapter.stop()

    try:
        asyncio.run(asyncio.wait_for(main(), timeout=30))
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
    finally:
        if pid_file.exists() and pid_file.read_text():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_stopping_a_consumer_gives_up_when_the_child_never_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child that ignores stdin, SIGTERM and SIGKILL must not pin the caller past the stop grace."""
    monkeypatch.setattr(lark_transport, "_CONSUMER_STOP_GRACE_SEC", 0.05)

    class Child:
        stdin = None
        returncode = None
        killed = False

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            self.killed = True

        async def wait(self) -> int:
            await asyncio.Event().wait()
            return 0

    child = Child()

    async def main() -> None:
        await asyncio.wait_for(lark_transport._stop_consumer(child), timeout=2)

    asyncio.run(main())
    assert child.killed


def test_a_cancel_arriving_as_a_killed_consumer_exits_is_not_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lark_transport, "_CONSUMER_STOP_GRACE_SEC", 0.05)

    class Child:
        stdin = None
        returncode = None
        killed = False
        stopping: asyncio.Task[None]

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            self.killed = True

        async def wait(self) -> int:
            loop = asyncio.get_running_loop()
            exited: asyncio.Future[int] = loop.create_future()
            if self.killed:

                def exit_then_cancel() -> None:
                    exited.set_result(-9)
                    self.stopping.cancel()

                loop.call_soon(exit_then_cancel)
            return await exited

    async def main() -> None:
        child = Child()
        child.stopping = asyncio.create_task(lark_transport._stop_consumer(child))
        done, _ = await asyncio.wait({child.stopping}, timeout=5)
        assert done and child.killed
        assert child.stopping.cancelled()

    asyncio.run(main())


def test_cancel_does_not_wait_out_a_reader_that_never_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling a call whose reader never returns still ends, and shutting the loop does too.

    The assertion runs only after ``asyncio.run`` has shut the loop down. A reader parked on the default
    executor would still be joined there, so this would not return.
    """

    entered = threading.Event()

    def stuck(process: object, timeout: float, cancelled: object) -> tuple[str, bytes, bytes]:
        entered.set()
        threading.Event().wait()
        return "done", b"", b""

    monkeypatch.setattr(lark_cli, "_take", stuck)
    started = time.monotonic()

    async def main() -> None:
        task = asyncio.create_task(lark_cli._joined(SimpleNamespace(), 1))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert entered.is_set()
    assert time.monotonic() - started < 5


def test_a_spawn_that_never_returns_fails_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """A start that never returns fails like an exec the operating system refused, and the loop can shut down."""
    async def refused() -> LarkCliError:
        with pytest.raises(LarkCliError) as failure:
            await lark_cli.run(["/not/a/real-lark-cli"])
        return failure.value

    refused_error = asyncio.run(refused())
    monkeypatch.setattr(lark_cli, "_SPAWN_SECONDS", 0.05)

    entered = threading.Event()

    def hang(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        entered.set()
        threading.Event().wait()
        raise OSError("still starting")

    monkeypatch.setattr(subprocess, "Popen", hang)
    started = time.monotonic()
    with pytest.raises(LarkCliError, match="could not start") as failure:
        asyncio.run(lark_cli.run(["lark-cli", "whoami"]))
    assert entered.wait(2)
    assert failure.value.not_sent and refused_error.not_sent
    assert type(failure.value) is type(refused_error)
    assert time.monotonic() - started < 5


def test_a_stop_still_raises_what_a_loop_failed_with(tmp_path: Path) -> None:
    async def fail() -> None:
        raise RuntimeError("synthetic loop failure")

    async def main() -> None:
        adapter = _adapter(tmp_path)
        adapter._outbound_task = asyncio.create_task(fail())
        await asyncio.wait({adapter._outbound_task})
        with pytest.raises(RuntimeError, match="synthetic loop failure"):
            await adapter.stop()

    asyncio.run(main())


@pytest.mark.parametrize("key", ["app_id_env", "app_secret_env"])
def test_retired_app_settings_are_rejected(key: str) -> None:
    with pytest.raises(ValueError, match="unsupported Lark setting"):
        lark_cli.lark_config({key: "OLD"})


@pytest.mark.parametrize("kind,output", [("video", "1.part"), ("image", "a/b"),
                                        ("file", r"a\b"), ("file", ".."), ("file", ".")])
def test_resource_command_confines_download(kind: str, output: str) -> None:
    with pytest.raises(ValueError):
        resource_command("om_in", "img_test", kind, output)


def test_post_downloads_private_attachments_and_recreates_redelivery(
    tmp_path: Path, lark_cli_stand_in: Path,
) -> None:
    import stat

    world_file = tmp_path / "world.json"
    world = json.loads(world_file.read_text())
    world["resources"] = {
        "om_in/img_v3_ok": {"base64": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()},
        "om_in/file_v3_ok": {"base64": base64.b64encode("你好".encode()).decode()},
    }
    world_file.write_text(json.dumps(world))

    async def main() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = _adapter(tmp_path)
        adapter._bus = bus
        event = {"type": "im.message.receive_v1", "chat_id": "oc_dm", "chat_type": "p2p",
                 "sender_id": OPEN_ID, "sender_type": "user", "message_id": "om_in", "message_type": "post",
                 "content": '![Image](img_v3_ok)\n<file key="file_v3_ok" name="notes.txt"/>'}
        try:
            await adapter._handle_lark_event(event)
            message, = bus.journal.undelivered()
            assert message.payload["text"] == "[image 1]\n[file 2: notes.txt]"
            image, file = message.payload["attachments"]
            directory = tmp_path / "chat-attachments/channel-lark/om_in"
            for item, name, mime, kind in [(image, "1-image.png", "image/png", "image"),
                                           (file, "2-notes.txt", "text/plain", "file")]:
                path = Path(item["path"])
                assert item["state"] == "saved" and item["mime"] == mime and item["kind"] == kind
                assert path == directory / name
                assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
            (directory / "leftover").write_text("stale")
            await adapter._handle_lark_event(event)
            assert not (directory / "leftover").exists()
            assert {path.name for path in directory.iterdir()} == {"1-image.png", "2-notes.txt"}
            await asyncio.gather(*adapter._reactions._pending)
            calls = _calls(lark_cli_stand_in)
            downloads = [call for call in calls if "+messages-resources-download" in call]
            assert downloads == [resource_command("om_in", key, kind, output)[1:]
                                 for _ in range(2) for key, kind, output in (
                                     ("img_v3_ok", "image", "1.part"), ("file_v3_ok", "file", "2.part"))]
            assert not any("+messages-send" in call or "+messages-reply" in call for call in calls)
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(main(), 10))


@pytest.mark.parametrize("case", ["unknown", "noscope", "exe", "large", "over_limit", "timeout"])
def test_attachment_failures_are_reported_and_still_reach_manager(
    tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from looper.agents import chat_attachments as files

    count = 11 if case == "over_limit" else 2 if case == "timeout" else 1
    key = "file_exe" if case == "exe" else "img_" + ("slow" if case == "timeout" else case)
    marker = f'<file key="{key}" name="program.exe"/>' if case == "exe" else f"[Image: {key}]"
    content = b"MZ\x00" if case == "exe" else b"\x89PNG\r\n\x1a\n"
    if case == "large":
        content += b"x" * (files.IMAGE_MAX_BYTES + 1 - len(content))
    world_file = tmp_path / "world.json"
    world = json.loads(world_file.read_text())
    world["resources"] = {"om_in/" + key: {"base64": base64.b64encode(content).decode()}}
    if case == "unknown":
        world["resources"] = {}
    world_file.write_text(json.dumps(world))

    async def main() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = _adapter(tmp_path)
        adapter._bus = bus
        jumper: asyncio.Task[None] | None = None
        if case == "timeout":
            from looper.agents.channels import lark

            # Move the deadline only after the subprocess has started. The stand-in writes a file, then sleeps;
            # a sibling task moves the clock. The loop does not read the child's stdout.
            ready = tmp_path / "download-ready"
            script = tmp_path / "bin" / "lark-cli.py"
            script.write_text(script.read_text().replace(
                "time.sleep(3)", f"open({str(ready)!r}, 'w').close()\n        time.sleep(30)"))
            clock = [0.0]
            deadline: asyncio.Timeout | None = None
            monkeypatch.setattr(lark, "monotonic", lambda: clock[0])

            async def jump_when_started() -> None:
                nonlocal deadline
                for _ in range(250):
                    if ready.exists():
                        break
                    await asyncio.sleep(0.02)
                else:
                    return
                clock[0] = lark._DOWNLOAD_MESSAGE_SECONDS + 1
                for _ in range(50):
                    if deadline is not None:
                        deadline.reschedule(asyncio.get_running_loop().time())
                        return
                    await asyncio.sleep(0.02)

            jumper = asyncio.create_task(jump_when_started())
            download = adapter._transport.download

            async def expired_download(*args: Any, **kwargs: Any) -> None:
                nonlocal deadline
                async with asyncio.timeout(None) as deadline:
                    await download(*args, **kwargs)

            monkeypatch.setattr(adapter._transport, "download", expired_download)
        try:
            await adapter._handle_lark_event({"type": "im.message.receive_v1", "chat_id": "oc_dm", "chat_type": "p2p",
                "sender_id": OPEN_ID, "sender_type": "user", "message_id": "om_in", "message_type": "post",
                "content": "\n".join([marker] * count)})
            message, = bus.journal.undelivered()
            items = message.payload["attachments"]
            states = {"unknown": "failed", "noscope": "failed", "exe": "not_accepted", "large": "too_large",
                      "over_limit": "over_limit", "timeout": "failed"}
            assert len(items) == count and items[-1]["state"] == states[case]
            assert all(item["told"] for item in items if item["state"] != "saved")
            if case == "noscope":
                assert "im:message:readonly" in items[0]["reason"]
            if case == "timeout":
                assert [item["reason"] for item in items] == ["timed out"] * 2
            await asyncio.gather(*adapter._reactions._pending)
            calls = _calls(lark_cli_stand_in)
            replies = [call for call in calls if "+messages-send" in call]
            assert len(replies) == 1
            assert replies[0][-1].startswith(f"有 {1 if case == 'over_limit' else count} 个附件没有收下：")
            if case == "unknown":
                assert replies[0][-1] == "有 1 个附件没有收下：图片 1 下载失败。其余内容已交给 Manager。"
            if case == "noscope":
                assert "im:message:readonly" in replies[0][-1]
            downloads = [call for call in calls if "+messages-resources-download" in call]
            assert len(downloads) == (10 if case == "over_limit" else 1)
            directory = tmp_path / "chat-attachments/channel-lark/om_in"
            assert not list(directory.glob("*.part"))
            if case != "over_limit":
                assert not list(directory.iterdir())
        finally:
            if jumper is not None and not jumper.done():
                jumper.cancel()
                await asyncio.gather(jumper, return_exceptions=True)
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(main(), 15))


@pytest.mark.parametrize("route", ["unlisted", "silent", "unaddressed", "off"])
def test_resources_are_not_downloaded_before_admission(
    tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    from looper.agents.channels.chat_routing import RouteAction, RouteDecision

    async def observe(*args: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr("looper.agents.channels.lark.observe_chat", observe)

    async def main() -> None:
        bus = MessageBus(runtime_root=tmp_path)
        adapter = _adapter(tmp_path, resolve_chat=lambda *_: RouteDecision(
            RouteAction.SILENT if route == "silent" else RouteAction.ADMIT, "manager-helper", True),
            manager_running=lambda _: route != "off")
        adapter._bus = bus
        try:
            await adapter._handle_lark_event({"type": "im.message.receive_v1", "chat_id": "oc_dm",
                "chat_type": "group" if route == "unaddressed" else "p2p",
                "sender_id": OTHER if route == "unlisted" else OPEN_ID, "sender_type": "user",
                "message_id": "om_in", "message_type": "post", "content": "![Image](img_ok)"})
            assert not bus.journal.undelivered()
            assert not (tmp_path / "chat-attachments").exists()
            assert not any("+messages-resources-download" in call for call in _calls(lark_cli_stand_in))
        finally:
            await adapter.stop()
            await bus.shutdown()

    asyncio.run(asyncio.wait_for(main(), 5))


@pytest.mark.parametrize("elsewhere", ["unexpected.part", "../outside.part"])
def test_cli_rejects_unexpected_saved_path_and_only_cleans_inside_message_directory(
    tmp_path: Path, lark_cli_stand_in: Path, elsewhere: str,
) -> None:
    import shutil
    from looper.agents.channels.lark_content import ResourceKind, ResourceRef
    from looper.agents.channels.lark_transport import CliTransport

    world_file = tmp_path / "world.json"
    world = json.loads(world_file.read_text())
    world["resources"] = {"om_in/img_ok": {"base64": base64.b64encode(b"png").decode()}}
    world_file.write_text(json.dumps(world))
    executable = Path(f"{shutil.which('lark-cli')}.py")
    executable.write_text(executable.read_text().replace('os.getcwd(), output)', f'os.getcwd(), {elsewhere!r})'))
    directory = tmp_path / "message"
    directory.mkdir()
    with pytest.raises(LarkCliError, match="somewhere else"):
        asyncio.run(CliTransport().download("om_in", ResourceRef(1, ResourceKind.IMAGE, "img_ok"),
                                            directory / "1.part", max_bytes=1024))
    assert not list(directory.iterdir())
    assert (tmp_path / "outside.part").exists() is elsewhere.startswith("..")


def test_cli_transport_edits_markdown_posts_as_markdown(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from looper.agents.channels import lark_cli
    from looper.agents.channels.lark_transport import CliTransport

    async def run():
        call = AsyncMock()
        monkeypatch.setattr(lark_cli, "run", call)
        transport = CliTransport(profile="synthetic")
        await transport.edit("om_synthetic_post", markdown="final")
        assert call.await_args.args[0] == lark_cli.edit_command(
            "om_synthetic_post", markdown="final", profile="synthetic")
    asyncio.run(run())
