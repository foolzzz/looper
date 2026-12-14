"""End-to-end unit tests for Lark live ambient intake, allowlisted bots, bound-chat R2/ambient, polling, and [NO_REPLY]."""

from __future__ import annotations

import asyncio
import importlib
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from looper.agents.bus import MessageBus
from looper.agents.channels.allowlist import SenderAllowlist
from looper.agents.channels.chat_routing import (
    ChatAdmissionSnapshot,
    ManagerRouteInfo,
    RouteAction,
    RouteDecision,
    RouteLayer,
    RouteOutcomeAction,
    RoutingRuleInfo,
    RoutingSnapshot,
    SenderPolicy,
    admits_ambient_sender,
    resolve_bound_route,
)
from looper.agents.channels.lark import LarkChannelAdapter
from looper.agents.channels.lark_bot import make_adapter as make_lark_bot_adapter
from looper.agents.channels.lark_inbox import LarkInbox
from looper.agents.chat_router_role import RouterAction, RouterVerdict, TriggerKind
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address
from looper.agents.v1_domains import global_routing as v1_global_routing
from looper.db.chat_admissions import AdmissionSenderPolicy, AdmitMode, ChannelRoutingMode
from looper.db.routing_rules import RoutingRuleAction
from test_lark_transport import BOT_ID, BOT_MENTION, OPEN_ID, StubTransport

CHAT = "oc_syntheticambient12"
TEAMMATE = "ou_syntheticteammate1"
OTHER_BOT_OPEN = "ou_syntheticpartner12"
OTHER_BOT_APP = "cli_syntheticpartner12"
UNLISTED_BOT = "ou_syntheticunlisted1"
OWN_APP = "cli_syntheticselfapp1"


class AmbientHistoryTransport(StubTransport):
    def __init__(self) -> None:
        super().__init__()
        self.pages: dict[str, dict[str, Any]] = {}
        self.list_calls: list[dict[str, Any]] = []
        self.deleted: list[str] = []

    async def list_messages(
        self, chat_id: str, *, start: float, end: float, page_token: str = ""
    ) -> dict[str, Any]:
        self.list_calls.append({"chat_id": chat_id, "start": start, "end": end, "page_token": page_token})
        return self.pages.get(chat_id, {"chat_type": "group", "messages": [], "has_more": False})

    async def delete(self, message_id: str) -> None:
        self.deleted.append(message_id)
        await self._call("delete", message_id=message_id)


def _receive_event(
    message_id: str,
    *,
    chat_id: str = CHAT,
    sender_id: str = TEAMMATE,
    sender_type: str = "user",
    content: str = "please review PR #42",
    mentioned: bool = False,
) -> dict[str, Any]:
    return {
        "type": "im.message.receive_v1",
        "chat_id": chat_id,
        "chat_type": "group",
        "message_id": message_id,
        "message_type": "text",
        "sender_id": sender_id,
        "sender_type": sender_type,
        "mentions": [BOT_MENTION] if mentioned else [],
        "content": f"@HelperBot {content}" if mentioned else content,
    }


def _history_msg(
    message_id: str,
    *,
    sender_id: str = TEAMMATE,
    sender_type: str = "user",
    open_bot_id: str = "",
    content: str = "please review PR #42",
    mentioned: bool = False,
    at: float | None = None,
) -> dict[str, Any]:
    sender: dict[str, Any] = {"sender_type": sender_type, "id": sender_id}
    if open_bot_id:
        sender["open_bot_id"] = open_bot_id
    return {
        "message_id": message_id,
        "msg_type": "text",
        "sender": sender,
        "mentions": [BOT_MENTION] if mentioned else [],
        "content": f"@HelperBot {content}" if mentioned else content,
        "create_time": str(int((at or time.time()) * 1000)),
    }


def _managers() -> list[ManagerRouteInfo]:
    return [
        ManagerRouteInfo(
            id="manager",
            name="Default",
            routing_aliases=("main",),
            routing_hint="General operator assistant",
            routing_mode="global",
            access_scope="operator_only",
            routing_priority=100,
        ),
        ManagerRouteInfo(
            id="manager-review",
            name="Review",
            routing_aliases=("review",),
            routing_hint="Code review and config ticket approval",
            routing_mode="global",
            access_scope="all_admitted",
            default_scope_id="task_reader",
            routing_priority=50,
        ),
    ]


@pytest.fixture(autouse=True)
def isolate_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    importlib.import_module("looper.agents.tiers.manager")
    monkeypatch.setattr("looper.agents.channels.lark.observe_chat", AsyncMock())


@asynccontextmanager
async def _adapter(
    root: Path,
    *,
    resolve_chat,
    allowed: frozenset[str] = frozenset({OPEN_ID}),
    rules: list[RoutingRuleInfo] | None = None,
    verdict_runner=None,
    bound_chats: list[str] | None = None,
):
    transport = AmbientHistoryTransport()
    instance = LarkChannelAdapter(
        runtime_root=root,
        transport=transport,
        bot_open_id=BOT_ID,
        bot_app_id=OWN_APP,
        allowlist=SenderAllowlist("channel-lark", allowed),
        manager_running=lambda _: True,
        resolve_chat=resolve_chat,
    )
    bus = MessageBus(runtime_root=root)
    instance._bus = bus
    instance._inbox = await LarkInbox.open(root / "inbox.sqlite3")
    instance._reactions = SimpleNamespace(add=MagicMock(), stop=AsyncMock())
    instance._all_managers_loader = AsyncMock(return_value=_managers())
    instance._manager_info_loader = AsyncMock(
        return_value={m.id: m for m in _managers()}
    )
    instance._operator_id_loader = AsyncMock(return_value=OPEN_ID)
    instance._route_recorder = AsyncMock()
    instance._routing_rules_loader = AsyncMock(return_value=list(rules or ()))
    if verdict_runner is not None:
        instance._verdict_runner = verdict_runner
    if bound_chats is not None:
        instance._bound_chats = AsyncMock(return_value=list(bound_chats))  # type: ignore[method-assign]
    try:
        yield instance, transport, bus
    finally:
        await instance.stop()
        await bus.shutdown()


# --- 1. Live _handle_lark_event path in ambient mode ---


def test_live_handle_lark_event_ambient_ignore_is_silent_and_route_publishes(tmp_path: Path) -> None:
    snap = RoutingSnapshot(
        channel_id="channel-lark",
        bot_manager_id="manager",
        bound_only=False,
        bindings={},
        routing_mode=ChannelRoutingMode.GLOBAL_ROUTER,
        default_admit_mode=AdmitMode.MENTION_ONLY,
        admissions={
            CHAT: ChatAdmissionSnapshot(
                admit_mode=AdmitMode.AMBIENT,
                sender_policy=AdmissionSenderPolicy.CHAT,
                ambient_min_conf=0.75,
            )
        },
    )

    async def run() -> None:
        verdict = AsyncMock(return_value=RouterVerdict(RouterAction.IGNORE, None, 0.92, "chatter"))
        async with _adapter(
            tmp_path,
            resolve_chat=lambda _ch, cid: snap.resolve(cid),
            verdict_runner=verdict,
        ) as (instance, _transport, bus):
            ignored_ev = _receive_event("om_amb_ignore", content="good morning everyone")
            outcome = await instance._handle_lark_event(ignored_ev)
            assert outcome == "ignored"
            assert instance._reactions.add.call_count == 0
            assert bus.journal.undelivered() == []
            assert instance._route_recorder.call_count == 0
            assert await instance._inbox.processed("om_amb_ignore")

            instance._verdict_runner = AsyncMock(
                return_value=RouterVerdict(RouterAction.ROUTE, "manager-review", 0.91, "review request")
            )
            routed_ev = _receive_event("om_amb_route", content="please review PR #42")
            outcome2 = await instance._handle_lark_event(routed_ev)
            assert outcome2 == "handled"
            assert instance._reactions.add.call_count == 1
            assert instance._route_recorder.call_count == 1
            assert await instance._inbox.processed("om_amb_route")
            (turn,) = bus.journal.undelivered()
            assert turn.target == manager_address("manager-review")
            assert turn.payload["text"] == "please review PR #42"
            assert turn.metadata["global_routed"] is True

    asyncio.run(asyncio.wait_for(run(), 5))


# --- 2. admits_ambient_sender: unlisted bot blocked, allowlisted bot admitted & obeys R2 ---


def test_admits_ambient_sender_allows_only_listed_bots_and_obeys_ignore_rules(tmp_path: Path) -> None:
    open_chat = RouteDecision(
        RouteAction.ADMIT,
        "manager-review",
        explicit=False,
        admit_mode=AdmitMode.AMBIENT,
        admission_sender_policy=AdmissionSenderPolicy.CHAT,
        senders=frozenset(),
    )
    assert admits_ambient_sender(open_chat, TEAMMATE, bot=False) is True
    assert admits_ambient_sender(open_chat, UNLISTED_BOT, bot=True) is False

    listed_chat = RouteDecision(
        RouteAction.ADMIT,
        "manager-review",
        explicit=True,
        sender_policy=SenderPolicy.LISTED,
        admit_mode=AdmitMode.AMBIENT,
        senders=frozenset({TEAMMATE, OTHER_BOT_OPEN, OTHER_BOT_APP}),
    )
    assert admits_ambient_sender(listed_chat, OTHER_BOT_OPEN, bot=True) is True
    assert admits_ambient_sender(listed_chat, OTHER_BOT_APP, bot=True) is True
    assert admits_ambient_sender(listed_chat, UNLISTED_BOT, bot=True) is False

    snap = RoutingSnapshot(
        channel_id="channel-lark_bot",
        bot_manager_id="manager",
        bound_only=False,
        bindings={},
        routing_mode=ChannelRoutingMode.GLOBAL_ROUTER,
        default_admit_mode=AdmitMode.MENTION_ONLY,
        admissions={
            CHAT: ChatAdmissionSnapshot(
                admit_mode=AdmitMode.AMBIENT,
                sender_policy=AdmissionSenderPolicy.LISTED,
                allowed_senders=frozenset({TEAMMATE, OTHER_BOT_OPEN}),
                ambient_min_conf=0.75,
            )
        },
    )
    bot_adapter = make_lark_bot_adapter(
        {"app_id": OWN_APP, "domain": "feishu", "operator_sender_id": OPEN_ID},
        "secret",
        runtime_root=tmp_path,
        allowlist=SenderAllowlist("channel-lark_bot", frozenset({OPEN_ID})),
        on_rejected=None,
        bot_open_id=BOT_ID,
        resolve_chat=lambda _ch, cid: snap.resolve(cid),
    )
    listed_ev = _receive_event(
        "om_listed_bot", sender_id=OTHER_BOT_OPEN, sender_type="bot", content="review PR #99"
    )
    unlisted_ev = _receive_event(
        "om_unlisted_bot", sender_id=UNLISTED_BOT, sender_type="bot", content="review PR #99"
    )
    assert bot_adapter._transport.inner._prefilter(listed_ev) is True
    assert bot_adapter._transport.inner._prefilter(unlisted_ev) is False


# --- 3. Explicitly bound chat + ambient + R2 rules (+ routing.simulate parity) ---


def test_bound_chat_ambient_and_r2_rules_live_and_simulate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules = [
        RoutingRuleInfo(
            id="rule-ignore-bot-ack",
            name="Ignore partner bot ack",
            priority=10,
            channel_id="channel-lark",
            chat_id=CHAT,
            sender_kind="bot",
            text_regex=r"(?i)received review request",
            action=RoutingRuleAction.IGNORE,
        ),
        RoutingRuleInfo(
            id="rule-route-ticket",
            name="Route review links",
            priority=15,
            channel_id="channel-lark",
            chat_id=CHAT,
            text_regex=r"(?i)(pull/\d+|ticket/\d+)",
            action=RoutingRuleAction.ROUTE_TO,
            target_manager_id="manager-review",
        ),
        RoutingRuleInfo(
            id="rule-global-hijack",
            name="Global catch-all must not hijack bound chat",
            priority=5,
            channel_id="channel-lark",
            chat_id=None,
            text_regex=r"pull/\d+",
            action=RoutingRuleAction.ROUTE_TO,
            target_manager_id="manager",
        ),
    ]
    decision = RouteDecision(
        RouteAction.ADMIT,
        "manager-review",
        explicit=True,
        sender_policy=SenderPolicy.LISTED,
        senders=frozenset({TEAMMATE, OTHER_BOT_OPEN, OTHER_BOT_APP}),
        admit_mode=AdmitMode.AMBIENT,
        ambient_min_conf=0.75,
        ambient_rate_limit=20,
    )

    async def run() -> None:
        # 3a. Live adapter path on an explicitly bound ambient chat.
        verdict = AsyncMock(return_value=RouterVerdict(RouterAction.ROUTE, "manager-review", 0.40, "unsure"))
        async with _adapter(
            tmp_path,
            resolve_chat=lambda _ch, cid: decision if cid == CHAT else RouteDecision(RouteAction.SILENT, "manager", False),
            rules=rules,
            verdict_runner=verdict,
            bound_chats=[CHAT],
        ) as (instance, _transport, bus):
            # Partner bot status ack -> R2 IGNORE at 0ms even when @mentioning our bot.
            ack_ev = _receive_event(
                "om_bot_ack",
                sender_id=OTHER_BOT_OPEN,
                sender_type="bot",
                content="Received review request, working on it",
                mentioned=True,
            )
            assert await instance._handle_lark_event(ack_ev) == "ignored"
            assert verdict.call_count == 0
            assert instance._reactions.add.call_count == 0
            assert bus.journal.undelivered() == []

            # Teammate ambient ticket link -> R2 ROUTE_TO at 0ms (global rule ignored because chat_id=None).
            ticket_ev = _receive_event(
                "om_ticket_link",
                sender_id=TEAMMATE,
                content="please check ticket/12345",
                mentioned=False,
            )
            assert await instance._handle_lark_event(ticket_ev) == "handled"
            assert verdict.call_count == 0
            (turn,) = bus.journal.undelivered()
            assert turn.target == manager_address("manager-review")
            assert turn.metadata["route_layer"] == RouteLayer.RULE_ROUTE.value

            # Casual chatter -> misses R2, hits R4 low confidence -> fail-closed IGNORE.
            chatter_ev = _receive_event("om_chatter", sender_id=TEAMMATE, content="lunch anyone?", mentioned=False)
            assert await instance._handle_lark_event(chatter_ev) == "ignored"
            assert verdict.call_count == 1
            assert len(bus.journal.undelivered()) == 1

        # 3b. Verify resolve_bound_route directly returns None for non-ambient unmatched mentions.
        mention_none = await resolve_bound_route(
            channel_id="channel-lark",
            channel_type="lark",
            chat_id=CHAT,
            decision=decision,
            text="hello there",
            sender_id=TEAMMATE,
            group=True,
            trigger_kind=TriggerKind.MENTION,
            person=True,
            rules=rules,
            managers_loader=AsyncMock(return_value={m.id: m for m in _managers()}),
            emit_log=False,
        )
        assert mention_none is None

        # 3c. Verify routing.simulate matches live bound-chat ambient & R2 behavior.
        from looper.agents.channels import chat_routing as mod_routing

        @asynccontextmanager
        async def _fake_tx(*_a: Any, **_kw: Any):
            yield

        class _FakeConn:
            def transaction(self, *args: Any, **kwargs: Any):
                return _fake_tx()

            async def fetchrow(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
                return {"manager_id": "manager-review", "default_scope": "legacy"}

        class _FakePool:
            @asynccontextmanager
            async def acquire(self):
                yield _FakeConn()

        snap = RoutingSnapshot(
            channel_id="channel-lark",
            bot_manager_id="manager",
            bound_only=False,
            bindings={CHAT: "manager-review"},
            senders={CHAT: frozenset({TEAMMATE, OTHER_BOT_OPEN, OTHER_BOT_APP})},
            sender_policies={CHAT: SenderPolicy.LISTED},
            routing_mode=ChannelRoutingMode.GLOBAL_ROUTER,
            default_admit_mode=AdmitMode.MENTION_ONLY,
            admissions={
                CHAT: ChatAdmissionSnapshot(
                    admit_mode=AdmitMode.AMBIENT,
                    sender_policy=AdmissionSenderPolicy.LISTED,
                    allowed_senders=frozenset({TEAMMATE, OTHER_BOT_OPEN, OTHER_BOT_APP}),
                    ambient_min_conf=0.75,
                    ambient_rate_limit=20,
                )
            },
        )
        monkeypatch.setattr(v1_global_routing, "get_pool", lambda: _FakePool())
        monkeypatch.setattr(
            v1_global_routing.bindings_storage,
            "_channel",
            AsyncMock(
                return_value={
                    "channel_type": "lark",
                    "manager_id": "manager",
                    "bound_chats_only": False,
                    "routing_mode": "global_router",
                    "default_admit_mode": "mention_only",
                }
            ),
        )
        monkeypatch.setattr(
            v1_global_routing.bindings_storage,
            "binding_pool_manager_ids",
            AsyncMock(return_value=["manager-review"]),
        )
        monkeypatch.setattr(
            v1_global_routing.admissions_storage,
            "get_admission",
            AsyncMock(
                return_value={
                    "admit_mode": AdmitMode.AMBIENT,
                    "sender_policy": AdmissionSenderPolicy.LISTED,
                    "allowed_senders": [TEAMMATE, OTHER_BOT_OPEN, OTHER_BOT_APP],
                    "ambient_min_conf": 0.75,
                    "ambient_rate_limit": 20,
                    "handoff_context_turns": 0,
                }
            ),
        )
        monkeypatch.setattr(mod_routing, "load_snapshot", AsyncMock(return_value=snap))
        monkeypatch.setattr(mod_routing, "load_all_manager_route_infos", AsyncMock(return_value=_managers()))
        monkeypatch.setattr(mod_routing, "load_active_routing_rules", AsyncMock(return_value=rules))

        fake_server = SimpleNamespace(_channels=SimpleNamespace(route_with_verdict=None))
        sim_route = await v1_global_routing._simulate(
            fake_server,
            {
                "channel_id": "channel-lark",
                "chat_id": CHAT,
                "chat_kind": "group",
                "text": "please approve ticket/999",
                "sender_id": TEAMMATE,
                "trigger_kind": "ambient",
                "is_operator": False,
                "person": True,
                "use_llm": False,
            },
        )
        assert sim_route["action"] == "route"
        assert sim_route["manager_id"] == "manager-review"
        assert sim_route["route_layer"] == RouteLayer.RULE_ROUTE.value

        sim_bot_ack = await v1_global_routing._simulate(
            fake_server,
            {
                "channel_id": "channel-lark",
                "chat_id": CHAT,
                "chat_kind": "group",
                "text": "Received review request",
                "sender_id": OTHER_BOT_OPEN,
                "trigger_kind": "mention",
                "is_operator": False,
                "person": False,
                "use_llm": False,
            },
        )
        assert sim_bot_ack["action"] == "ignore"
        assert sim_bot_ack["route_layer"] == RouteLayer.RULE_IGNORE.value

        sim_bot_unlisted = await v1_global_routing._simulate(
            fake_server,
            {
                "channel_id": "channel-lark",
                "chat_id": CHAT,
                "chat_kind": "group",
                "text": "please approve ticket/999",
                "sender_id": UNLISTED_BOT,
                "trigger_kind": "ambient",
                "is_operator": False,
                "person": False,
                "use_llm": False,
            },
        )
        assert sim_bot_unlisted["action"] == "ignore"
        assert sim_bot_unlisted["reason"] == "bot_sender_ambient_ignored"

        sim_chatter = await v1_global_routing._simulate(
            fake_server,
            {
                "channel_id": "channel-lark",
                "chat_id": CHAT,
                "chat_kind": "group",
                "text": "nice weather today",
                "sender_id": TEAMMATE,
                "trigger_kind": "ambient",
                "is_operator": False,
                "person": True,
                "use_llm": False,
            },
        )
        assert sim_chatter["action"] == "ignore"
        assert sim_chatter["route_layer"] == RouteLayer.AMBIENT_FALLBACK_IGNORE.value

    asyncio.run(asyncio.wait_for(run(), 5))


# --- 4. _poll_bot_chats polls ambient chats with bots_only=False and deduplicates ---


def test_poll_bot_chats_polls_ambient_chat_humans_and_listed_bots_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    clock = [now]
    monkeypatch.setattr("looper.agents.channels.lark.time", lambda: clock[0])

    admission_chat = "oc_syntheticadmitonly1"
    from looper.db import chat_admissions as db_admissions

    monkeypatch.setattr(
        db_admissions,
        "list_admissions",
        AsyncMock(
            return_value=[
                {"chat_id": admission_chat, "admit_mode": AdmitMode.AMBIENT},
                {"chat_id": "oc_off_chat", "admit_mode": AdmitMode.OFF},
            ]
        ),
    )

    rules = [
        RoutingRuleInfo(
            id="rule-route-any",
            name="Route ticket",
            priority=10,
            channel_id="channel-lark",
            chat_id=CHAT,
            text_regex=r"ticket/\d+",
            action=RoutingRuleAction.ROUTE_TO,
            target_manager_id="manager-review",
        )
    ]
    bound_decision = RouteDecision(
        RouteAction.ADMIT,
        "manager-review",
        explicit=True,
        sender_policy=SenderPolicy.LISTED,
        senders=frozenset({TEAMMATE, OTHER_BOT_OPEN, OTHER_BOT_APP}),
        admit_mode=AdmitMode.AMBIENT,
    )
    admit_only_decision = RouteDecision(
        RouteAction.ADMIT,
        "manager",
        explicit=False,
        global_router=True,
        admit_mode=AdmitMode.AMBIENT,
        admission_sender_policy=AdmissionSenderPolicy.CHAT,
    )

    def resolve(_ch: str, cid: str) -> RouteDecision:
        if cid == CHAT:
            return bound_decision
        if cid == admission_chat:
            return admit_only_decision
        return RouteDecision(RouteAction.SILENT, "manager", False)

    async def run() -> None:
        async with _adapter(
            tmp_path,
            resolve_chat=resolve,
            rules=rules,
            verdict_runner=AsyncMock(return_value=RouterVerdict(RouterAction.ROUTE, "manager-review", 0.9, "ok")),
            bound_chats=[CHAT],
        ) as (instance, transport, bus):
            transport.pages[CHAT] = {
                "chat_type": "group",
                "has_more": False,
                "messages": [
                    _history_msg(
                        "om_human_ambient",
                        sender_id=TEAMMATE,
                        sender_type="user",
                        content="please check ticket/101",
                        mentioned=False,
                        at=clock[0],
                    ),
                    _history_msg(
                        "om_partner_bot_ambient",
                        sender_id=OTHER_BOT_APP,
                        sender_type="app",
                        content="please check ticket/102",
                        mentioned=False,
                        at=clock[0],
                    ),
                    _history_msg(
                        "om_unlisted_bot_ambient",
                        sender_id=UNLISTED_BOT,
                        sender_type="app",
                        content="please check ticket/103",
                        mentioned=False,
                        at=clock[0],
                    ),
                ],
            }
            transport.pages[admission_chat] = {
                "chat_type": "group",
                "has_more": False,
                "messages": [
                    _history_msg(
                        "om_admit_only_human",
                        sender_id=TEAMMATE,
                        sender_type="user",
                        content="please review PR #55",
                        mentioned=False,
                        at=clock[0],
                    ),
                ],
            }
            last_poll: dict[str, float] = {}
            await instance._poll_bot_chats(last_poll)
            # Second poll after 30s must NOT duplicate already-processed messages.
            clock[0] += 30
            await instance._poll_bot_chats(last_poll)

            polled_ids = {call["chat_id"] for call in transport.list_calls}
            assert polled_ids == {CHAT, admission_chat}
            delivered_mids = {
                turn.payload["channel_context"]["message_id"] for turn in bus.journal.undelivered()
            }
            assert delivered_mids == {"om_human_ambient", "om_partner_bot_ambient", "om_admit_only_human"}
            assert await instance._inbox.processed("om_human_ambient")
            assert await instance._inbox.processed("om_partner_bot_ambient")
            assert await instance._inbox.processed("om_admit_only_human")

    asyncio.run(asyncio.wait_for(run(), 5))


# --- 5. [NO_REPLY] suppresses body send and retracts the temporary status bubble ---


def test_no_reply_suppresses_body_and_retracts_status_bubble(tmp_path: Path) -> None:
    async def run() -> None:
        async with _adapter(
            tmp_path,
            resolve_chat=lambda *_: RouteDecision(RouteAction.ADMIT, "manager-review", True),
            bound_chats=[CHAT],
        ) as (instance, transport, _bus):
            corr = "corr-no-reply"
            instance._correlation_chat[corr] = CHAT
            instance._group_message[corr] = "om_incoming_1"

            # Manager starts a turn and emits a status phase -> creates a temporary status bubble.
            status_env = MessageEnvelope.create(
                source=manager_address("manager-review"),
                target=channel_address("lark"),
                message_type=MessageType.STATUS_UPDATE,
                correlation_id=corr,
                payload={"phase": True, "activity": "thinking", "text": "thinking"},
            )
            await instance.deliver(status_env)
            assert len(transport.calls) == 1
            assert transport.calls[0][0] == "reply"

            # Manager decides to stay silent by returning [NO_REPLY].
            reply_env = MessageEnvelope.create(
                source=manager_address("manager-review"),
                target=channel_address("lark"),
                message_type=MessageType.AGENT_REPLY,
                correlation_id=corr,
                payload={"text": "  [NO_REPLY] \n"},
            )
            receipt = await instance.deliver(reply_env)
            assert receipt.success
            # No body reply/send was emitted; the status bubble was deleted instead.
            send_or_reply = [name for name, _ in transport.calls if name in ("send", "reply")]
            assert len(send_or_reply) == 1  # only the initial status bubble
            assert len(transport.deleted) == 1

            # Also verify [NO_REPLY] when no status bubble existed at all.
            corr2 = "corr-no-reply-no-status"
            instance._correlation_chat[corr2] = CHAT
            receipt2 = await instance.deliver(
                MessageEnvelope.create(
                    source=manager_address("manager-review"),
                    target=channel_address("lark"),
                    message_type=MessageType.AGENT_REPLY,
                    correlation_id=corr2,
                    payload={"text": "[NO_REPLY]"},
                )
            )
            assert receipt2.success
            assert len([name for name, _ in transport.calls if name in ("send", "reply")]) == 1

    asyncio.run(asyncio.wait_for(run(), 5))
