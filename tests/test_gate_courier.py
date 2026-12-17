"""What each message of a user gate's discussion says in a chat (``gate_courier.message_text``): code's words in
Chinese, the Planner's reply as written, the @-the-bot line in a Lark group only while the gate waits for an
answer, and nothing for the user's own messages."""

from __future__ import annotations

from typing import Any

import pytest

from looper.agents.gate_courier import ANSWER_LINE, COMMANDS_LINE, GROUP_LINE, message_text
from looper.agents.gate_service import GateChat
from looper.agents.links import DashboardUrl
from looper.agents.task_notice import NotifyChannel, NotifyTarget, TargetKind

DM = GateChat(NotifyChannel.LARK, NotifyTarget(TargetKind.USER, "ou_1"))
GROUP = GateChat(NotifyChannel.LARK, NotifyTarget(TargetKind.CHAT, "oc_1", "ou_1", group=True))
TELEGRAM = GateChat(NotifyChannel.TELEGRAM, NotifyTarget(TargetKind.CHAT, "42"))
AGENDA = [{"id": "q1", "question": "Which database?", "options": ["PostgreSQL", "SQLite"], "status": "open"},
          {"id": "q2", "question": "How long is history kept?", "options": [], "status": "resolved",
           "answer": "90 days"}]


def _row(kind: str, text: str = "", state: str = "discussing", **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "text": text, "state": state, "task_id": "task-a", "title": "settings file", "goal_id": "",
            "requirement": "write it", "topic": "storage", "agenda": AGENDA, "findings": "", "summary": None,
            "resolution": "", "plan_change": None, "opened_at": None, "failures": 0, **extra}


@pytest.mark.parametrize(("row", "chat", "expected"), [
    (_row("reply", "Which version?"), DM, "Which version?"),
    (_row("reply", "Which version?"), GROUP, f"Which version?\n{GROUP_LINE}"),
    (_row("reply", "Settled.", state="passed"), GROUP, "Settled."),
    (_row("resumed"), TELEGRAM, "▶️ 任务继续了，这个问题仍在等你：storage"),
    (_row("error", failures=1), DM, "⚠️ 规划者没能处理你的消息：约 1 分钟后会自动重试，你的下一条消息也会一起交给它。"),
    (_row("error", failures=2), DM, "⚠️ 规划者没能处理你的消息：约 5 分钟后会自动重试，你的下一条消息也会一起交给它。"),
    (_row("error", failures=3), GROUP, f"⚠️ 规划者没能处理你的消息：你的下一条消息会把它一起交给规划者。\n{GROUP_LINE}"),
    (_row("late", state="passed"), DM, "你在讨论结束时发的消息已作为补充说明交给规划者。"),
    (_row("cancelled", "No answer needed: s1 found it", state="cancelled", resolution="s1 found it"), GROUP,
     "✅ 不用回答了：s1 found it"),
    (_row("message", "PostgreSQL"), DM, None),
    (_row("end"), DM, None),
])
def test_each_kind_says_what_happened(row: dict[str, Any], chat: GateChat, expected: str | None) -> None:
    assert message_text(row, chat) == expected


@pytest.mark.parametrize(("chat", "base", "linked"), [
    (GROUP, "http://127.0.0.1:8767", False),  # a group cannot open the server's own address
    (GROUP, DashboardUrl("http://127.0.0.1:8767"), False),
    (GROUP, DashboardUrl("https://looper.example.com", public=True), True),
    (GateChat(NotifyChannel.TELEGRAM, NotifyTarget(TargetKind.CHAT, "-100", group=True)),
     DashboardUrl("http://127.0.0.1:8767"), False),  # nor a Telegram group
    (DM, DashboardUrl("http://127.0.0.1:8767"), False),  # loopback links are omitted on remote chats
    (TELEGRAM, "http://127.0.0.1:8767", False),
    (DM, DashboardUrl("https://looper.example.com", public=True), True),
    (TELEGRAM, "https://looper.example.com", True),
])
def test_a_group_gets_the_task_link_only_when_the_dashboard_is_public(chat: GateChat, base: str,
                                                                      linked: bool) -> None:
    for kind in ("opened", "reminder"):
        text = message_text(_row(kind, state="open"), chat, dashboard_url=base)
        assert ("#tasks/task-a" in text) is linked and text.endswith(COMMANDS_LINE)


def test_the_card_lists_the_open_questions_with_their_options_and_how_to_answer() -> None:
    card = message_text(_row("opened", state="open", findings="the service runs PostgreSQL 15"), GROUP,
                        dashboard_url=DashboardUrl("http://looper.test", public=True))
    assert card == ("⏸ 需要你决定 · settings file\nstorage\n1. Which database?（选项：PostgreSQL / SQLite）\n"
                    f"目前的发现：the service runs PostgreSQL 15\n{ANSWER_LINE}\n{GROUP_LINE}\n"
                    f"[http://looper.test/#tasks/task-a](http://looper.test/#tasks/task-a)\n{COMMANDS_LINE}")
    # Telegram gets the bare link and no @-the-bot line.
    assert message_text(_row("opened", state="open"), TELEGRAM).endswith(f"{ANSWER_LINE}\n/#tasks/task-a\n{COMMANDS_LINE}")


def test_cards_and_reminders_end_with_the_commands_line() -> None:
    assert COMMANDS_LINE == "/gates 查看所有等你回答的关卡；/gate 编号 回答，/gate 编号 end 结束讨论"
    for kind in ("opened", "reminder"):
        assert message_text(_row(kind, state="open"), GROUP).endswith(COMMANDS_LINE)
        assert message_text(_row(kind, state="open"), TELEGRAM).endswith(COMMANDS_LINE)


@pytest.mark.parametrize(("channel", "target", "kind"), [
    ("telegram", "4242", TargetKind.CHAT),
    ("lark", "ou_test", TargetKind.USER),
    ("lark_bot", "ou_test", TargetKind.USER),
])
def test_a_scheduled_gates_chat_prefers_its_notify_target_then_the_dashboard(
    channel: str, target: str, kind: TargetKind,
) -> None:
    from looper.agents.gate_service import gate_chat

    task = {"schedule_id": "sched-a", "origin_channel_id": "channel-lark", "chat_id": "ou_origin",
            "chat_kind": "user"}
    configured = {**task, "schedule_notify_channel": channel, "schedule_notify_chat": target}
    assert gate_chat(configured, TELEGRAM) == GateChat(NotifyChannel(channel), NotifyTarget(kind, target))
    assert gate_chat(task, TELEGRAM) == TELEGRAM
    assert gate_chat(task, None) is None


def test_error_notice_surfaces_planner_reason_when_present() -> None:
    raw = (
        "The Planner could not take this "
        "(Agent Profile 'claude-code/opus' cannot run: provider 'example' is disabled); "
        "your message is kept, and your next message sends it again."
    )
    rendered = message_text(_row("error", text=raw, failures=3), GROUP)
    assert rendered == (
        "⚠️ 规划者没能处理你的消息：你的下一条消息会把它一起交给规划者。\n"
        "原因：Agent Profile 'claude-code/opus' cannot run: provider 'example' is disabled\n"
        f"{GROUP_LINE}"
    )


def test_gate_turn_skips_timed_retries_on_environment_profile_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from looper.agents import failures
    from looper.agents.tiers import planner as planner_mod
    from looper.agents.tiers.planner import PlanStep, TaskPlan
    from looper.agents.user_gates import Gate, GateState
    from looper.db import user_gates as db_user_gates

    recorded_messages: list[dict[str, Any]] = []
    failure_counter = {"n": 0}

    async def fake_record_failure(
        step_id: str,
        task_id: str,
        *,
        failed_through: int,
        failed_at: Any,
        build_message: Any,
        pool: Any = None,
    ) -> dict[str, Any]:
        failure_counter["n"] += 1
        updated = {
            "step_id": step_id,
            "state": "discussing",
            "topic": "t",
            "agenda": [],
            "findings": "",
            "failures": failure_counter["n"],
            "failed_through": failed_through,
            "failed_at": failed_at,
        }
        recorded_messages.append(dict(build_message(updated)))
        return updated

    async def scenario() -> None:
        monkeypatch.setattr(planner_mod, "load_override_settings", AsyncMock(return_value=None))
        monkeypatch.setattr(db_user_gates, "record_failure", fake_record_failure)

        step = PlanStep(step_id="step-g1", index=0, instruction="gate", key="g1", status="waiting_user")
        step.gate = Gate(state=GateState.OPEN, topic="t", agenda=())
        plan = TaskPlan(
            plan_id="plan-env-err", goal_id="goal-env-err", requirement="r",
            work_dir=str(tmp_path), status="executing", steps=[step],
        )

        p = planner_mod.PlannerAgent(task_id="task-env-err", runtime_root=tmp_path)
        p._plan = plan
        monkeypatch.setattr(p, "_read_run_deadline", AsyncMock(return_value=None))
        monkeypatch.setattr(p, "_activity", AsyncMock(return_value=None))
        monkeypatch.setattr(
            p,
            "_ask",
            AsyncMock(
                side_effect=planner_mod.PlannerTurnError(
                    "Agent Profile 'x' cannot run: provider is disabled",
                    failure=failures.Failure(failures.FailureCause.PROFILE),
                )
            ),
        )

        await p._gate_turn(plan, step, [{"id": 10, "kind": "message", "text": "retry"}])
        assert step.gate is not None
        assert step.gate.failures == 1
        assert step.gate.auto_retry is False
        assert step.gate.retry_at(planner_mod.GATE_RETRY_WAIT_SEC) is None
        assert "your message is kept" in recorded_messages[-1]["text"]
        assert "tries again in" not in recorded_messages[-1]["text"]
        assert "provider is disabled" in recorded_messages[-1]["text"]

        # Transient error without FailureClass.ENVIRONMENT keeps normal 1-min / 5-min retry backoff.
        monkeypatch.setattr(p, "_ask", AsyncMock(side_effect=planner_mod.PlannerTurnError("temporary timeout")))
        await p._gate_turn(plan, step, [{"id": 11, "kind": "message", "text": "retry2"}])
        assert step.gate.failures == 2
        assert step.gate.auto_retry is True
        assert step.gate.retry_at(planner_mod.GATE_RETRY_WAIT_SEC) is not None
        assert "tries again in" in recorded_messages[-1]["text"]

    asyncio.run(scenario())
