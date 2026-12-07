"""The Lark (lark-cli) channel's settings against a real PostgreSQL, with the stand-in lark-cli: the old app keys
dropped at startup, the allowlist bound to an app on save, the channel's status with names and refused senders,
and the people search.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database. Each test works in a new schema.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lark_cli_stand_in import OPEN_ID, OTHER

from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


class _Writer:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass


async def _call(method: str, path: str, body: Any = None, query: dict[str, str] | None = None) -> tuple[int, Any]:
    from looper.agents import api_v1
    from looper.agents.http_server import AgentHTTPServer
    from looper.agents.ops.clients import ClientOps
    from looper.agents.ops.service import Platform
    from looper.agents.tiers.task import TaskRouter

    server = AgentHTTPServer(web_adapter=SimpleNamespace(), supervisor=SimpleNamespace(),
                             task_router=TaskRouter(runtime_root=Path(tempfile.mkdtemp())))
    # Channel configuration fixtures name a channel (or the collection); dispatch the real v1 operation.
    channel_config = path == "channel_configs" or path.startswith("channel-")
    if channel_config:
        action = {"GET": "list" if path == "channel_configs" else "get", "POST": "create",
                  "PUT": "update", "DELETE": "delete"}[method]
        if action == "update":
            body = {"channel_id": path, "fields": body}
        elif action in {"get", "delete"}:
            body = {"channel_id": path}
        elif action == "list":
            body = {}
        method, path = "POST", f"/api/v1/channel_configs/{action}"
    writer = _Writer()
    payload = b"" if body is None else json.dumps(body).encode()
    if path.startswith("/api/v1/"):
        server._client_ops = ClientOps(Platform(bus=SimpleNamespace(), task_router=server._task_router))
        await server._handle_v1(method, path, query or {}, {}, payload, writer, api_v1.OPERATOR)
    else:
        await server._route_api(method, path, query or {}, payload, writer)
    head, _, payload = writer.data.partition(b"\r\n\r\n")
    status, answer = int(head.split()[1]), json.loads(payload)
    if channel_config and status != 200:
        return status, {"error": answer["error"]["message"], "code": answer["error"]["code"]}
    return status, answer["result"] if path.startswith("/api/v1/") and status == 200 else answer


def test_saving_binds_the_allowlist_and_the_status_names_people(monkeypatch: pytest.MonkeyPatch,
                                                                lark_cli_stand_in: Path) -> None:
    from looper.agents.serve import seed_channel_configs
    from looper.db.channel_configs import record_rejected

    async def test(pool: Any) -> None:
        await seed_channel_configs(pool)
        status, view = await _call("PUT", "channel-lark", {
            "enabled": True, "config": {"profile": "", "allowed_open_ids": [OPEN_ID]}})
        assert status == 200, view
        assert view["config"]["allowlist_app_id"] == "cli_main" and "app_id_env" not in view["config"]

        await record_rejected("channel-lark", OTHER)
        await record_rejected("channel-lark", OTHER, chat_id="oc_team")  # an @-mention of the bot in a group
        await record_rejected("channel-lark", OPEN_ID)  # on the allowlist meanwhile: not shown
        status, lark = await _call("POST", "/api/v1/channels/status", {"channel_type": "lark"})
        assert status == 200
        assert lark["bot"] == {"name": "HelperBot", "app_id": "cli_main", "open_id": "ou_bot0000001",
                               "profile": "cli_main"}
        assert lark["problem"] is None
        assert lark["names"] == {OPEN_ID: "Ada Lovelace", OTHER: "Alan Turing"}
        [rejected] = lark["rejected"]
        assert (rejected["open_id"], rejected["name"], rejected["count"], rejected["chat_id"]) == (
            OTHER, "Alan Turing", 2, "oc_team")
        assert set(rejected) == {"open_id", "name", "count", "last_at", "chat_id"}  # never what they wrote

        # Another app's profile, the allowlist unchanged: it does not start, and says why.
        status, view = await _call("PUT", "channel-lark", {
            "config": {**view["config"], "profile": "other"}})
        assert status == 200 and view["config"]["allowlist_app_id"] == "cli_main"
        status, lark = await _call("POST", "/api/v1/channels/status", {"channel_type": "lark"})
        assert lark["problem"].startswith("the sender allowlist was made for app cli_main; profile other is app "
                                          "cli_other")

        status, found = await _call("POST", "/api/v1/channels/people", {"channel_type": "lark", "q": "alan"})
        assert status == 200 and [p["open_id"] for p in found["people"]] == [OTHER]
        assert (await _call("POST", "/api/v1/channels/people", {"channel_type": "lark", "q": ""}))[0] == 400
        status, payload = await _call("PUT", "channel-lark", {
            "config": {"profile": "bad profile", "allowed_open_ids": [OPEN_ID]}})
        assert status == 400 and payload["code"] == "invalid", payload
        assert payload["error"] == "invalid channel configuration; check the sender allowlist and bot settings"

    run_db(test, monkeypatch)


def test_only_the_newest_refused_senders_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.db.channel_configs import REJECTED_KEPT, record_rejected, rejected_senders

    async def test(pool: Any) -> None:
        for n in range(REJECTED_KEPT + 5):
            await record_rejected("channel-lark", f"ou_sender{n:06d}")
        kept = await rejected_senders("channel-lark")
        assert len(kept) == REJECTED_KEPT and kept[0]["sender_id"] == f"ou_sender{REJECTED_KEPT + 4:06d}"

    run_db(test, monkeypatch)


@pytest.mark.parametrize("accepted", [False, True], ids=["rejected", "accepted"])
def test_on_demand_outbox_scanner_tracks_only_the_notice_receipt(tmp_path, monkeypatch, accepted):
    import asyncio
    from contextlib import suppress
    from unittest.mock import AsyncMock

    from looper.agents import chat_settings
    from looper.agents.bus import MessageBus
    from looper.agents.channels import lark_cli
    from looper.agents.channels.base import PostOutcome
    from looper.agents.channels.lark import LarkChannelAdapter
    from looper.agents.channels.allowlist import SenderAllowlist
    from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
    from looper.agents.task_notice import Notice, NotifyChannel, NotifyTarget, TargetKind

    async def check(pool):
        enabled = False
        reject_notice = not accepted
        attempts = []
        activity_pending = asyncio.Event()

        async def record_thread(chat, thread):
            activity_pending.set()
            await asyncio.Future()

        async def run_json(argv, **kwargs):
            text = argv[argv.index("--markdown") + 1]
            attempts.append(text)
            if text == "notice" and reject_notice:
                raise lark_cli.LarkCliError("notice refused", code=999)
            return {"data": {"message_id": "om_sent", "chat_id": "oc_test", "thread_id": "omt_test"}}

        monkeypatch.setattr(chat_settings, "outbound_enabled", lambda: enabled)
        monkeypatch.setattr(lark_cli, "run_json", run_json)
        channel_id = "channel-lark"
        adapter = LarkChannelAdapter(allowlist=SenderAllowlist(channel_id, frozenset()), runtime_root=tmp_path)
        bus = MessageBus(tmp_path)
        adapter._bus = bus
        notice = Notice(NotifyChannel.LARK, NotifyTarget(TargetKind.USER, "ou_test"), "notice", channel_id)
        envelope = MessageEnvelope.create(source=MANAGER_ADDRESS, target=channel_address("lark", channel_id),
                                          message_type=MessageType.CHAT_NOTICE, payload=notice.payload())
        await bus.start()
        await bus.publish(envelope)
        outbox = adapter._channel_outbox
        try:
            await outbox.start_if_needed()
            await outbox._recovery_task
            assert outbox._task is None
            enabled = True
            if accepted:
                adapter._transport.inner.on_thread_activity = record_thread
                delivery = asyncio.create_task(adapter.deliver(envelope))
                try:
                    async with asyncio.timeout(5):
                        await activity_pending.wait()
                finally:
                    delivery.cancel()
                    with suppress(asyncio.CancelledError):
                        await delivery
            else:
                assert (await adapter.deliver(envelope)).result is PostOutcome.REJECTED
                assert (await adapter.post(notice.target, "unrelated")).success
            assert outbox._task is not None
        finally:
            await outbox.stop()
            bus.mark_send_returned()
            await bus.shutdown()
        restarted = MessageBus(tmp_path)
        adapter._bus = restarted
        enabled = False
        reject_notice = False
        adapter._transport.inner.on_thread_activity = AsyncMock()
        try:
            pending, = restarted.journal.undelivered()
            assert (await adapter.deliver(pending)).success
            assert attempts == (["notice"] if accepted else ["notice", "unrelated", "notice"])
        finally:
            await restarted.shutdown()

    run_db(check, monkeypatch, timeout=10)
