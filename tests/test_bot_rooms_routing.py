"""Zero-DB unit tests for Track B: Multi-Bot Group Rooms routing, fanout, anti-echo, and CLI."""

from __future__ import annotations

import pytest

from looper.agents import bot_rooms as bot_rooms_service
from looper.agents import mobile_auth
from looper.agents.message import MessageEnvelope, MessageType
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.tiers.manager import ManagerAgent
from looper.agents.v1_domains import bot_rooms as v1_bot_rooms
from looper.loopercli import build_parser


def _sample_members() -> list[dict]:
    return [
        {
            "bot_id": "manager-coord",
            "name": "Coordinator Bot",
            "role": "coordinator",
            "muted": False,
            "enabled": True,
            "_aliases": ["coord"],
        },
        {
            "bot_id": "manager-alpha",
            "name": "Alpha Bot",
            "role": "member",
            "muted": False,
            "enabled": True,
            "_aliases": ["alpha"],
        },
        {
            "bot_id": "manager-beta",
            "name": "Beta Bot",
            "role": "member",
            "muted": False,
            "enabled": True,
            "_aliases": ["beta"],
        },
        {
            "bot_id": "manager-gamma",
            "name": "Gamma Bot",
            "role": "member",
            "muted": False,
            "enabled": True,
            "_aliases": ["gamma"],
        },
        {
            "bot_id": "manager-delta",
            "name": "Delta Bot",
            "role": "member",
            "muted": False,
            "enabled": True,
            "_aliases": ["delta"],
        },
        {
            "bot_id": "manager-observer",
            "name": "Observer Bot",
            "role": "observer",
            "muted": False,
            "enabled": True,
            "_aliases": ["obs"],
        },
        {
            "bot_id": "manager-muted",
            "name": "Muted Bot",
            "role": "member",
            "muted": True,
            "enabled": True,
            "_aliases": ["muted"],
        },
        {
            "bot_id": "manager-disabled",
            "name": "Disabled Bot",
            "role": "member",
            "muted": False,
            "enabled": False,
            "_aliases": ["disabled"],
        },
    ]


def test_bounded_fanout_caps_wakes_and_records_suppressed() -> None:
    members = _sample_members()
    plan = bot_rooms_service.compute_room_wake_plan(
        body="@alpha @beta @gamma @delta please review migration 2950 indexes?",
        sender_kind="bot",
        sender_id="manager-coord",
        members=members,
        max_wakes_per_message=2,
        auto_round_count=0,
        max_auto_rounds=6,
    )
    assert plan.mentions == ["manager-alpha", "manager-beta", "manager-gamma", "manager-delta"]
    assert plan.woken_bots == ["manager-alpha", "manager-beta"]
    assert plan.suppressed_bots == ["manager-gamma", "manager-delta"]
    assert plan.wake_suppressed_reason == bot_rooms_service.WAKE_SUPPRESSED_FANOUT_CAPPED
    assert plan.next_auto_round_count == 1
    assert plan.convergence_nudge is False
    assert plan.auto_round_limit_hit is False


def test_bot_without_explicit_mention_never_broadcast_wakes() -> None:
    members = _sample_members()
    plan = bot_rooms_service.compute_room_wake_plan(
        body="Status update: schema DDL is ready for review.",
        sender_kind="bot",
        sender_id="manager-alpha",
        members=members,
        max_wakes_per_message=2,
        auto_round_count=1,
        max_auto_rounds=6,
    )
    assert plan.mentions == []
    assert plan.woken_bots == []
    assert plan.suppressed_bots == []
    assert plan.wake_suppressed_reason == bot_rooms_service.WAKE_SUPPRESSED_NO_MENTION
    assert plan.next_auto_round_count == 1


def test_self_mention_and_code_block_mentions_are_ignored() -> None:
    members = _sample_members()
    plan = bot_rooms_service.compute_room_wake_plan(
        body="```\n@beta inside code\n```\n`@gamma` email user@delta.dev @alpha self-note",
        sender_kind="bot",
        sender_id="manager-alpha",
        members=members,
    )
    assert plan.mentions == ["manager-alpha"]
    assert plan.woken_bots == []
    assert plan.wake_suppressed_reason == bot_rooms_service.WAKE_SUPPRESSED_NO_MENTION


@pytest.mark.parametrize(
    "body",
    [
        "@alpha 收到，谢谢",
        "@alpha @beta ack, lgtm!",
        "@beta thanks, got it",
        "@alpha 好的明白了",
    ],
)
def test_polite_ack_echo_suppresses_wakes_even_with_mentions(body: str) -> None:
    members = _sample_members()
    plan = bot_rooms_service.compute_room_wake_plan(
        body=body,
        sender_kind="bot",
        sender_id="manager-coord",
        members=members,
        auto_round_count=2,
        max_auto_rounds=6,
    )
    assert plan.woken_bots == []
    assert plan.wake_suppressed_reason == bot_rooms_service.WAKE_SUPPRESSED_POLITE_ACK
    assert plan.next_auto_round_count == 2
    assert len(plan.suppressed_bots) >= 1


def test_operator_without_mention_wakes_only_coordinator_and_resets_rounds() -> None:
    members = _sample_members()
    plan = bot_rooms_service.compute_room_wake_plan(
        body="Please align on the rollout checklist.",
        sender_kind="operator",
        sender_id="operator",
        members=members,
        auto_round_count=5,
        max_auto_rounds=6,
    )
    assert plan.woken_bots == ["manager-coord"]
    assert plan.suppressed_bots == []
    assert plan.wake_suppressed_reason is None
    assert plan.next_auto_round_count == 0
    assert plan.convergence_nudge is False


def test_operator_without_mention_and_no_coordinator_wakes_nobody() -> None:
    members = [m for m in _sample_members() if m["role"] != "coordinator"]
    plan = bot_rooms_service.compute_room_wake_plan(
        body="General note without mention.",
        sender_kind="operator",
        sender_id="operator",
        members=members,
        auto_round_count=4,
        max_auto_rounds=6,
    )
    assert plan.woken_bots == []
    assert plan.wake_suppressed_reason == bot_rooms_service.WAKE_SUPPRESSED_NO_MENTION
    assert plan.next_auto_round_count == 0


def test_observer_muted_disabled_and_archived_bots_are_excluded() -> None:
    members = _sample_members()
    plan = bot_rooms_service.compute_room_wake_plan(
        body="@obs @muted @disabled @delta please check this?",
        sender_kind="bot",
        sender_id="manager-coord",
        members=members,
        archived_bot_ids=frozenset({"manager-delta"}),
    )
    assert plan.woken_bots == []
    assert plan.suppressed_bots == [
        "manager-observer",
        "manager-muted",
        "manager-disabled",
        "manager-delta",
    ]
    assert plan.wake_suppressed_reason == bot_rooms_service.WAKE_SUPPRESSED_OBSERVER_OR_MUTED


def test_convergence_nudge_and_auto_round_circuit_breaker() -> None:
    members = _sample_members()

    # Round 4 -> 5 with max_auto_rounds=6 triggers convergence nudge.
    nudge_plan = bot_rooms_service.compute_room_wake_plan(
        body="@beta can you verify the rollback script?",
        sender_kind="bot",
        sender_id="manager-alpha",
        members=members,
        auto_round_count=4,
        max_auto_rounds=6,
    )
    assert nudge_plan.woken_bots == ["manager-beta"]
    assert nudge_plan.next_auto_round_count == 5
    assert nudge_plan.convergence_nudge is True
    assert nudge_plan.auto_round_limit_hit is False

    # Round 6 with max_auto_rounds=6 hard-blocks further automatic wakes.
    blocked_plan = bot_rooms_service.compute_room_wake_plan(
        body="@alpha one more question?",
        sender_kind="bot",
        sender_id="manager-beta",
        members=members,
        auto_round_count=6,
        max_auto_rounds=6,
    )
    assert blocked_plan.woken_bots == []
    assert blocked_plan.suppressed_bots == ["manager-alpha"]
    assert blocked_plan.wake_suppressed_reason == bot_rooms_service.WAKE_SUPPRESSED_AUTO_ROUND_LIMIT
    assert blocked_plan.auto_round_limit_hit is True
    assert blocked_plan.next_auto_round_count == 6


def test_validation_helpers_and_prompt_formatting() -> None:
    assert bot_rooms_service.clamp_max_wakes(None) == 2
    assert bot_rooms_service.clamp_max_wakes(4) == 4
    with pytest.raises(PublicOpError) as exc_w:
        bot_rooms_service.clamp_max_wakes(5)
    assert exc_w.value.code == ErrorCode.INVALID

    assert bot_rooms_service.clamp_max_auto_rounds(None) == 6
    assert bot_rooms_service.clamp_max_auto_rounds(2) == 2
    with pytest.raises(PublicOpError) as exc_r:
        bot_rooms_service.clamp_max_auto_rounds(1)
    assert exc_r.value.code == ErrorCode.INVALID

    with pytest.raises(PublicOpError):
        bot_rooms_service.validate_room_name("   ")

    assert bot_rooms_service.validate_member_role("Coordinator") == "coordinator"
    with pytest.raises(PublicOpError):
        bot_rooms_service.validate_member_role("admin")

    sample = {
        "room_id": "bgr_1234567890ab",
        "room_name": "Release War Room",
        "room_topic": "Coordinate v2.19.0",
        "message_id": "bgrm_1234567890ab",
        "sender_kind": "bot",
        "sender_id": "manager-alpha",
        "work_item_id": "wi_abc",
        "body": "@beta please verify?",
        "auto_round_count": 5,
        "max_auto_rounds": 6,
    }
    prompt_nudge = bot_rooms_service._format_room_wake_prompt(sample, convergence_nudge=True)
    assert "[CONVERGENCE NUDGE]" in prompt_nudge
    assert "bgr_1234567890ab" in prompt_nudge
    prompt_normal = bot_rooms_service._format_room_wake_prompt(sample, convergence_nudge=False)
    assert "[CONVERGENCE NUDGE]" not in prompt_normal


def test_manager_silent_wake_detection_and_read_only_mobile_auth() -> None:
    env = MessageEnvelope.create(
        source="manager:manager-alpha",
        target="manager:manager-beta",
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "ping"},
        metadata={"bot_room_wake": {"room_id": "bgr_123456", "message_id": "bgrm_123456"}},
    )
    assert ManagerAgent._bot_room_wake(env) == {"room_id": "bgr_123456", "message_id": "bgrm_123456"}
    assert ManagerAgent._is_silent_bot_collab_wake(env) is True

    for op_id in (
        "bot_rooms.settings_set",
        "bot_rooms.create",
        "bot_rooms.members_update",
        "bot_rooms.post",
        "bot_rooms.archive",
    ):
        assert op_id in mobile_auth._READ_ONLY_DENIED_OPS

    op_ids = {op.operation_id for op in v1_bot_rooms.OPERATIONS}
    assert op_ids == {
        "bot_rooms.settings_get",
        "bot_rooms.settings_set",
        "bot_rooms.list",
        "bot_rooms.create",
        "bot_rooms.get",
        "bot_rooms.members_update",
        "bot_rooms.post",
        "bot_rooms.archive",
    }


def test_cli_bot_rooms_parser() -> None:
    parser = build_parser(None)
    ns_list = parser.parse_args(["bot-rooms", "list", "--status", "active", "--limit", "10"])
    assert ns_list.bot_rooms_command == "list"
    assert ns_list.status == "active"
    assert ns_list.limit == 10

    ns_create = parser.parse_args([
        "bot-rooms", "create",
        "--name", "Design Review",
        "--members", "manager-alpha,manager-beta",
        "--coordinator", "manager-alpha",
        "--work-item", "wi_123",
    ])
    assert ns_create.bot_rooms_command == "create"
    assert ns_create.name == "Design Review"
    assert ns_create.members == "manager-alpha,manager-beta"
    assert ns_create.coordinator_bot_id == "manager-alpha"
    assert ns_create.work_item_id == "wi_123"

    ns_post = parser.parse_args(["bot-rooms", "post", "bgr_123", "--body", "@manager-beta hi"])
    assert ns_post.bot_rooms_command == "post"
    assert ns_post.room_id == "bgr_123"
    assert ns_post.body == "@manager-beta hi"
