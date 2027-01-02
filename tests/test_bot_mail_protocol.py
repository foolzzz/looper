"""Unit and protocol contract tests for Async Bot Mail & shared anti-echo/anti-loop guards (Track A)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import bot_collab_guards as guards
from looper.agents import bot_mail as bot_mail_service
from looper.agents import mobile_auth
from looper.agents.ops import ErrorCode, OpError, PublicOpError
from looper.agents.ops import bot_mail as ops_bot_mail
from looper.agents.tiers.manager import ManagerAgent
from looper.agents.v1_domains import bot_mail as v1_bot_mail
from looper.agents.message import MessageEnvelope, MessageType, manager_address
from looper.db import work_items as db_work_items


def _op(op_id: str):
    return next(op for op in v1_bot_mail.OPERATIONS if op.operation_id == op_id)


@pytest.mark.parametrize(
    "body",
    [
        "收到",
        "收到，谢谢！",
        "谢谢",
        "thanks",
        "Thanks!",
        "ack",
        "ack, lgtm",
        "ok",
        "got it",
        "已确认，无需再回复",
        "@bot-architect 收到，多谢",
        "No further reply needed, settled.",
    ],
)
def test_is_polite_ack_echo_detects_pure_acknowledgements(body: str) -> None:
    assert guards.is_polite_ack_echo(body) is True


@pytest.mark.parametrize(
    "body",
    [
        "收到，但 migration 2940 的外键需要再确认一下吗？",
        "Thanks! Could you please check the retry logic?",
        "OK, I found the root cause in looper/db/bot_mail.py line 210: the cursor tuple ordering was reversed.",
        "Ack. Please update the schema before we ship.",
        "LGTM? Wait, is max_hops validated on settings_set?",
        "",
        "   ",
        "a" * 250,
    ],
)
def test_is_polite_ack_echo_allows_substantive_or_actionable_replies(body: str) -> None:
    assert guards.is_polite_ack_echo(body) is False


def test_validate_mail_send_kind_rejects_status_with_clear_reason() -> None:
    assert guards.validate_mail_send_kind("question") == "question"
    assert guards.validate_mail_send_kind("handoff") == "handoff"
    with pytest.raises(PublicOpError) as exc_info:
        guards.validate_mail_send_kind("status")
    assert exc_info.value.code is ErrorCode.INVALID
    assert (exc_info.value.details or {}).get("reason") == "status_never_mailed_use_work_item"


def test_validate_no_self_send_rejects_same_bot() -> None:
    assert guards.validate_no_self_send("bot-a", "bot-b") == ("bot-a", "bot-b")
    with pytest.raises(PublicOpError) as exc_info:
        guards.validate_no_self_send("bot-a", "bot-a")
    assert exc_info.value.code is ErrorCode.INVALID
    assert (exc_info.value.details or {}).get("reason") == "self_mail_forbidden"


def test_worker_handoff_forbidden_with_403() -> None:
    with pytest.raises(PublicOpError) as exc_info:
        guards.validate_handoff_caller_tier("handoff", "worker")
    assert exc_info.value.code is ErrorCode.FORBIDDEN
    assert (exc_info.value.details or {}).get("reason") == "worker_handoff_forbidden"
    assert guards.validate_handoff_caller_tier("question", "worker").value == "worker"
    assert guards.validate_handoff_caller_tier("handoff", "manager").value == "manager"


def test_hop_limit_evaluation_and_clamping() -> None:
    assert guards.clamp_max_hops(None) == 3
    assert guards.clamp_max_hops(5) == 5
    for bad in (0, 11, -1, True):
        with pytest.raises(PublicOpError):
            guards.clamp_max_hops(bad)  # type: ignore[arg-type]

    d2 = guards.evaluate_hop_limit(1, 3)
    assert d2.allowed is True and d2.next_hop == 2 and d2.circuit_broken is False
    d3 = guards.evaluate_hop_limit(2, 3)
    assert d3.allowed is True and d3.next_hop == 3 and d3.circuit_broken is False
    d4 = guards.evaluate_hop_limit(3, 3)
    assert d4.allowed is False and d4.circuit_broken is True
    assert d4.wake_suppressed_reason == guards.WAKE_SUPPRESSED_HOP_LIMIT


def test_monotonic_capability_intersection() -> None:
    eff = guards.compute_effective_capabilities(
        ["tasks", "settings", "bot_mail"],
        ["tasks", "bot_mail"],
    )
    assert eff == ["bot_mail", "tasks"]
    assert guards.compute_effective_capabilities(["*"], ["tasks", "bot_mail"]) == ["bot_mail", "tasks"]


def test_extract_mentions_ignores_code_and_emails() -> None:
    body = "Hey @bot-reviewer and @bot-architect, ignore `@fake-bot` and ```@block-bot``` and user@example.com"
    assert guards.extract_mentions(body) == ["bot-reviewer", "bot-architect"]


def test_rate_limiter_enforces_window() -> None:
    now = [100.0]
    limiter = guards.BotCollabRateLimiter(max_per_window=2, window_seconds=60.0, clock=lambda: now[0])
    assert limiter.check_and_record("mail:bot-a") == (True, 0)
    assert limiter.check_and_record("mail:bot-a") == (True, 0)
    allowed, retry = limiter.check_and_record("mail:bot-a")
    assert allowed is False and retry == 60
    now[0] += 61.0
    assert limiter.check_and_record("mail:bot-a") == (True, 0)


def test_default_off_feature_flag_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_get_settings(keys, *, pool=None):
        return {}

    monkeypatch.setattr("looper.db.system_settings.get_settings", _fake_get_settings)

    async def _run() -> None:
        assert await bot_mail_service.enabled() is False
        cfg = await v1_bot_mail.run(SimpleNamespace(), _op("bot_mail.settings_get"), {}, None, {})
        assert cfg == {"enabled": False, "max_hops": 3}

        for op_id, body in (
            ("bot_mail.directory", {}),
            ("bot_mail.threads_list", {}),
            ("bot_mail.thread_get", {"thread_id": "bmt_000000000001"}),
            (
                "bot_mail.send",
                {
                    "from_bot_id": "bot-a",
                    "to_bot_id": "bot-b",
                    "kind": "question",
                    "subject": "hello",
                    "body": "world",
                },
            ),
            (
                "bot_mail.reply",
                {"message_id": "bmm_000000000001", "from_bot_id": "bot-b", "body": "answer"},
            ),
            ("bot_mail.thread_close", {"thread_id": "bmt_000000000001"}),
        ):
            with pytest.raises(PublicOpError) as exc_info:
                await v1_bot_mail.run(SimpleNamespace(), _op(op_id), body, None, {})
            assert exc_info.value.code is ErrorCode.FORBIDDEN
            assert (exc_info.value.details or {}).get("reason") == "feature_disabled"

    asyncio.run(_run())


def test_mobile_read_only_device_cannot_write_bot_mail() -> None:
    for op_id in ("bot_mail.settings_set", "bot_mail.send", "bot_mail.reply", "bot_mail.thread_close"):
        assert mobile_auth.is_read_only_allowed(_op(op_id)) is False
    for op_id in ("bot_mail.settings_get", "bot_mail.directory", "bot_mail.threads_list", "bot_mail.thread_get"):
        assert mobile_auth.is_read_only_allowed(_op(op_id)) is True


def test_work_item_valid_target_kinds_include_bot_collab() -> None:
    assert "bot_mail_thread" in db_work_items.VALID_TARGET_KINDS
    assert "bot_group_room" in db_work_items.VALID_TARGET_KINDS


def test_peer_bot_directory_formatting_respects_budget() -> None:
    bots = [
        {
            "id": f"bot-{i}",
            "name": f"Specialist Bot {i}",
            "description": "Handles domain tasks " * 10,
            "routing_hint": "Use for domain verification and architecture review " * 4,
            "scope": "all",
            "aliases": [f"alias{i}", f"b{i}"],
        }
        for i in range(40)
    ]
    lines = bot_mail_service.format_peer_bot_directory_section(bots, max_chars=2000)
    assert lines and lines[0].startswith("Peer Bots Directory")
    for line in lines[1:]:
        if line:
            assert len(line) <= bot_mail_service.DIRECTORY_ENTRY_MAX_CHARS
    assert sum(len(line) + 1 for line in lines) <= 2005


def test_manager_recognizes_bot_mail_wake_envelope() -> None:
    env = MessageEnvelope.create(
        source=manager_address("bot-a"),
        target=manager_address("bot-b"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "question"},
        metadata={"bot_mail_wake": {"thread_id": "bmt_1234567890ab", "message_id": "bmm_1234567890ab"}},
    )
    wake = ManagerAgent._bot_mail_wake(env)
    assert wake is not None and wake["thread_id"] == "bmt_1234567890ab"
    assert ManagerAgent._bot_mail_wake(None) is None


def test_bot_mail_tools_export_expected_names() -> None:
    assert ops_bot_mail.TOOL_NAMES == frozenset({
        "looper_bot_list",
        "looper_bot_mail_send",
        "looper_bot_mail_reply",
        "looper_bot_work_item_read",
    })


def test_rethrow_op_error_preserves_code_message_details_and_field() -> None:
    err = PublicOpError(
        ErrorCode.CONFLICT,
        "bot mail thread is closed",
        details={"thread_id": "bmt_000000000001"},
        field="message_id",
    )
    with pytest.raises(OpError) as exc_info:
        ops_bot_mail._rethrow_op_error(err)
    raised = exc_info.value
    assert type(raised) is OpError
    assert raised.code is ErrorCode.CONFLICT
    assert str(raised) == "bot mail thread is closed"
    assert raised.details == {"thread_id": "bmt_000000000001"}
    assert raised.field == "message_id"
    assert raised.__cause__ is None


def test_bot_mail_ops_convert_public_op_error_without_attribute_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _make_call(arguments: dict[str, Any]) -> Any:
        return SimpleNamespace(
            arguments=arguments,
            scope=SimpleNamespace(manager_id="bot-a"),
            platform=SimpleNamespace(bus=None, broadcaster=None),
        )

    async def _fail_list(*args: Any, **kwargs: Any) -> Any:
        raise PublicOpError(ErrorCode.FORBIDDEN, "bot mail is disabled", details={"reason": "feature_disabled"})

    async def _fail_send(*args: Any, **kwargs: Any) -> Any:
        raise PublicOpError(ErrorCode.INVALID, "cannot mail self", details={"reason": "self_mail_forbidden"})

    async def _fail_reply(*args: Any, **kwargs: Any) -> Any:
        raise PublicOpError(ErrorCode.CONFLICT, "bot mail thread is closed", details={"thread_id": "bmt_closed"})

    async def _fail_work_item(*args: Any, **kwargs: Any) -> Any:
        raise PublicOpError(ErrorCode.NOT_FOUND, "work item not found")

    monkeypatch.setattr(bot_mail_service, "require_enabled", _fail_list)
    monkeypatch.setattr(bot_mail_service, "send_mail", _fail_send)
    monkeypatch.setattr(bot_mail_service, "reply_mail", _fail_reply)
    monkeypatch.setattr(bot_mail_service, "read_work_item_for_bot", _fail_work_item)

    async def _run() -> None:
        with pytest.raises(OpError) as list_exc:
            await ops_bot_mail._run_bot_list(_make_call({}))
        assert type(list_exc.value) is OpError
        assert list_exc.value.code is ErrorCode.FORBIDDEN
        assert str(list_exc.value) == "bot mail is disabled"
        assert list_exc.value.details == {"reason": "feature_disabled"}

        with pytest.raises(OpError) as send_exc:
            await ops_bot_mail._run_bot_mail_send(
                _make_call({"to_bot": "bot-a", "type": "question", "subject": "hi", "body": "hello"})
            )
        assert type(send_exc.value) is OpError
        assert send_exc.value.code is ErrorCode.INVALID
        assert str(send_exc.value) == "cannot mail self"
        assert send_exc.value.details == {"reason": "self_mail_forbidden"}

        with pytest.raises(OpError) as reply_exc:
            await ops_bot_mail._run_bot_mail_reply(
                _make_call({"message_id": "bmm_000000000001", "body": "answer"})
            )
        assert type(reply_exc.value) is OpError
        assert reply_exc.value.code is ErrorCode.CONFLICT
        assert str(reply_exc.value) == "bot mail thread is closed"
        assert reply_exc.value.details == {"thread_id": "bmt_closed"}

        with pytest.raises(OpError) as wi_exc:
            await ops_bot_mail._run_bot_work_item_read(_make_call({"work_item_id": "wi_000000000001"}))
        assert type(wi_exc.value) is OpError
        assert wi_exc.value.code is ErrorCode.NOT_FOUND
        assert str(wi_exc.value) == "work item not found"

    asyncio.run(_run())
