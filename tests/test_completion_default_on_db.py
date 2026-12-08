"""``manager.completion_turns`` defaults to ``dm_only``: a service whose settings table is empty tells a direct chat's
task end by the Manager's completion turn, a group chat still gets the code notice, and an explicit ``off`` is the
earlier behaviour (``skipped``/``off``, the recorded notice sent unchanged)."""

from __future__ import annotations

import json

import pytest

from looper.agents import chat_settings
from looper.agents.message import MessageType
from looper.agents.task_notice import Notice, NotifyChannel, NotifyTarget, TargetKind, web_end_text
from tests.api_manager_support import _manager
from tests.db_support import DSN, run_db
from tests.test_completion_turn_db import (REPLY, THREAD, _dm_notice, _drain, _due, _end_and_tell, _events,
                                           _goal_status, _input, _operator_is_the_lark_person, _task, _text)

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


def test_the_built_in_default_is_dm_only() -> None:
    assert chat_settings.DEFAULT_COMPLETION_TURNS is chat_settings.CompletionTurns.DM_ONLY


def test_with_an_empty_settings_table_a_direct_chats_end_waits_for_the_managers_turn_and_a_groups_does_not(
        monkeypatch, tmp_path):
    async def run(pool):
        async with _manager(pool, tmp_path, monkeypatch, [_text(REPLY)]) as chat:
            assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key = $1",
                                       chat_settings.COMPLETION_TURNS_KEY) == 0
            await chat_settings.load()  # the settings of a service that never set the key
            assert chat_settings.completion_turns() is chat_settings.CompletionTurns.DM_ONLY
            await _operator_is_the_lark_person(pool)
            await _task(pool, tmp_path)
            await chat.manager._handle(_goal_status(thread=None, notice=_dm_notice(),
                                                    reply_route={"chat_id": "oc_dm0001"},
                                                    origin_channel_id="channel-lark"))
            assert _drain(chat.bus, "channel-lark") == []  # no code notice: the Manager's turn is due
            (row,) = await _events(pool)
            assert (row["target_kind"], row["state"], row["due_at"] is not None) == ("dm", "pending", True)
            assert len(await _due(chat.bus)) == 1

            await pool.execute("DELETE FROM manager_events")
            group = Notice(NotifyChannel.LARK, NotifyTarget(TargetKind.CHAT, "oc_team", mention="ou_abcdefgh12",
                                                            group=True), "✅ 任务完成 · calc", channel_id="channel-lark")
            await chat.manager._handle(_goal_status(thread=None, notice=group))
            (sent,) = _drain(chat.bus, "channel-lark")
            assert sent.message_type is MessageType.CHAT_NOTICE and sent.payload == group.payload()
            (row,) = await _events(pool)
            assert (row["state"], row["reason"]) == ("skipped", "group_chat")

    run_db(run, monkeypatch, timeout=60)


def test_an_explicit_off_is_the_earlier_behaviour_byte_for_byte(monkeypatch, tmp_path):
    async def run(pool):
        async with _manager(pool, tmp_path, monkeypatch, []) as chat:
            await pool.execute("INSERT INTO system_settings (key, value) VALUES ($1, 'off')",
                               chat_settings.COMPLETION_TURNS_KEY)
            await chat_settings.load()
            assert chat_settings.completion_turns() is chat_settings.CompletionTurns.OFF
            await _task(pool, tmp_path, origin_thread=THREAD)
            await chat.manager._handle(_goal_status())
            (notice,) = _drain(chat.bus, "channel-web")
            assert notice.payload["text"] == web_end_text("completed", "calc", "## Done\nadd and sub pass")
            (row,) = await _events(pool)
            assert (row["state"], row["reason"], row["sent_at"] is not None) == ("skipped", "off", True)
            assert row["due_at"] is None and await _due(chat.bus) == []
            assert chat.model.requests == []  # no model turn

    run_db(run, monkeypatch, timeout=60)


def test_an_explicit_dm_only_is_unchanged(monkeypatch, tmp_path):
    async def run(pool):
        async with _manager(pool, tmp_path, monkeypatch, [_text(REPLY)]) as chat:
            await pool.execute("INSERT INTO system_settings (key, value) VALUES ($1, 'dm_only')",
                               chat_settings.COMPLETION_TURNS_KEY)
            await chat_settings.load()
            await _task(pool, tmp_path, origin_thread=THREAD)
            await chat.manager._handle(_goal_status())
            (row,) = await _events(pool)
            assert row["state"] == "pending"

    run_db(run, monkeypatch, timeout=60)


def test_a_successful_web_completion_turn_states_a_long_stored_result(monkeypatch, tmp_path):
    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)

    async def run(pool):
        async with _manager(pool, tmp_path, monkeypatch, [_text(REPLY)]) as chat:
            await _task(pool, tmp_path, origin_thread=THREAD)
            await pool.execute(
                "INSERT INTO task_steps (id, task_id, step_index, instruction, status, result) "
                "VALUES ('step-long', 't1', 0, 'deliver', 'verified', $1::jsonb)",
                json.dumps({"summary": "x" * 36000}))
            await _end_and_tell(chat, _goal_status())
            (reply,) = _drain(chat.bus, "channel-web")
            text = reply.payload["text"]
            fact = next(line for line in text.split("\n") if line.startswith("结果共 "))
            assert fact.startswith("结果共 36000 个字符，没有随这条消息发送")
            assert "/#tasks/t1" in fact
            assert "规划者的说明：" in text
            assert text.split("规划者的说明：\n", 1)[1].startswith(REPLY.split("\n", 1)[1])
            sent = _input(chat.model.requests[0])
            assert "结果共 36000" not in sent
            assert "add and sub pass" in sent

    run_db(run, monkeypatch, timeout=90)


def test_a_successful_direct_completion_turn_names_the_task_when_the_base_is_empty(
        monkeypatch, tmp_path):
    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)

    async def run(pool):
        async with _manager(pool, tmp_path, monkeypatch, [_text(REPLY)]) as chat:
            await _operator_is_the_lark_person(pool)
            await _task(pool, tmp_path)
            await pool.execute(
                "INSERT INTO task_steps (id, task_id, step_index, instruction, status, result) "
                "VALUES ('step-long', 't1', 0, 'deliver', 'verified', $1::jsonb)",
                json.dumps({"summary": "x" * 36000}))
            await _end_and_tell(chat, _goal_status(thread=None, notice=_dm_notice(),
                                                   reply_route={"chat_id": "oc_dm0001"},
                                                   origin_channel_id="channel-lark"))
            (sent,) = _drain(chat.bus, "channel-lark")
            text = sent.payload["text"]
            fact = next(line for line in text.split("\n") if line.startswith("结果共 "))
            assert "36000" in fact and "没有随这条消息发送" in fact and "t1" in fact
            assert "http" not in fact and "#tasks" not in fact
            assert text.split("规划者的说明：\n", 1)[1].startswith(REPLY.split("\n", 1)[1])
            assert "结果共 36000" not in _input(chat.model.requests[0])

    run_db(run, monkeypatch, timeout=90)
