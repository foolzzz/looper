"""Tests for split_message fence handling and gate target group flag preservation (#1414)."""

from __future__ import annotations

import json

from looper.agents import gate_service
from looper.agents.task_notice import NotifyChannel, TargetKind, split_message


def test_split_message_respects_limit_for_long_line_inside_code_fence() -> None:
    text = "```python\n" + ("x" * 8000) + "\n```"
    limit = 4000
    parts = split_message(text, limit=limit)
    assert len(parts) >= 3
    for part in parts:
        assert len(part) <= limit, f"part exceeded limit: {len(part)} > {limit}"
        assert part.startswith("```python\n")
        assert part.endswith("\n```")
    reconstructed = "".join(part.removeprefix("```python\n").removesuffix("\n```") for part in parts)
    assert reconstructed == "x" * 8000


def test_split_message_preserves_four_backtick_fence_around_nested_three_backtick_block() -> None:
    nested = "\n".join([
        "````markdown",
        "Intro line " + ("a" * 30),
        "```python",
        "print('hello') " + ("b" * 30),
        "```",
        "Outro line " + ("c" * 30),
        "````",
    ])
    limit = 70
    parts = split_message(nested, limit=limit)
    assert len(parts) >= 2
    for part in parts:
        assert len(part) <= limit, f"part exceeded limit: {len(part)} > {limit}"
        assert part.startswith("````markdown\n")
        assert part.endswith("\n````")
    # The inner 3-backtick fence must remain intact inside the 4-backtick outer fence.
    combined = "\n".join(part.removeprefix("````markdown\n").removesuffix("\n````") for part in parts)
    assert "```python" in combined and "\n```\n" in combined


def test_split_message_closes_unterminated_fence_in_last_part() -> None:
    text = "```json\n" + "\n".join(f'{{"k{i}": "{"v" * 25}"}}' for i in range(6))
    limit = 90
    parts = split_message(text, limit=limit)
    assert len(parts) >= 2
    for part in parts:
        assert len(part) <= limit, f"part exceeded limit: {len(part)} > {limit}"
        assert part.startswith("```json\n")
        assert part.endswith("\n```")


def test_split_message_supports_tilde_fences_and_ignores_inline_backticks() -> None:
    text = "Here is ```inline``` code\n" + ("y" * 60) + "\n~~~~sh\n" + ("z" * 120) + "\n~~~~"
    limit = 65
    parts = split_message(text, limit=limit)
    assert len(parts) >= 3
    for part in parts:
        assert len(part) <= limit, f"part exceeded limit: {len(part)} > {limit}"
    tilde_parts = [p for p in parts if "~~~~sh" in p]
    assert len(tilde_parts) >= 2
    for part in tilde_parts:
        assert part.endswith("\n~~~~")


def test_split_message_handles_tight_opening_and_wide_closing_fences_within_limit() -> None:
    # Tight opening fence that leaves no room for even 1 body char + closing fence falls back cleanly.
    parts = split_message("```python_long_l\nabc\n```", limit=20)
    assert parts and all(len(part) <= 20 for part in parts)

    parts = split_message("``````\nx\n``````", limit=14)
    assert parts and all(len(part) <= 14 for part in parts)

    # Wider closing fence that exceeds remaining room closes the block in place without reopening an empty fence.
    parts = split_message("```python\n" + "x" * 16 + "\n``````", limit=30)
    assert parts and all(len(part) <= 30 for part in parts)
    assert parts == ["```python\n" + "x" * 16 + "\n```"]

    parts = split_message("```python\n" + "x" * 10 + "\n" + "`" * 40, limit=30)
    assert parts and all(len(part) <= 30 for part in parts)
    assert parts == ["```python\n" + "x" * 10 + "\n```"]


def test_dashboard_chat_preserves_group_flag_for_telegram_and_lark_targets() -> None:
    tg_group = gate_service._dashboard_chat(json.dumps({"channel": "telegram", "chat": "-100123456"}))
    assert tg_group is not None
    assert tg_group.channel is NotifyChannel.TELEGRAM
    assert tg_group.target.kind is TargetKind.CHAT
    assert tg_group.target.group is True
    assert tg_group.in_group is True

    tg_dm = gate_service._dashboard_chat(json.dumps({"channel": "telegram", "chat": "42"}))
    assert tg_dm is not None
    assert tg_dm.target.group is False
    assert tg_dm.in_group is False

    lark_group = gate_service._dashboard_chat(json.dumps({"channel": "lark", "chat": "oc_group123"}))
    assert lark_group is not None
    assert lark_group.target.kind is TargetKind.CHAT
    assert lark_group.target.group is True
    assert lark_group.in_group is True

    lark_dm = gate_service._dashboard_chat(json.dumps({"channel": "lark", "chat": "ou_user123"}))
    assert lark_dm is not None
    assert lark_dm.target.kind is TargetKind.USER
    assert lark_dm.target.group is False
    assert lark_dm.in_group is False

    # Explicit stored group flag is honored.
    explicit = gate_service._dashboard_chat(json.dumps({"channel": "telegram", "chat": "42", "group": True}))
    assert explicit is not None and explicit.target.group is True and explicit.in_group is True

    # Scheduled gate_chat also preserves group=True for Telegram/Lark groups.
    sched = gate_service.gate_chat(
        {"schedule_id": "s1", "schedule_notify_channel": "telegram", "schedule_notify_chat": "-100999"},
        dashboard=None,
    )
    assert sched is not None and sched.target.group is True and sched.in_group is True
