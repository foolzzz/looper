"""``manager.completion_turns`` defaults to ``dm_only``: a service whose settings table is empty tells a direct chat's
task end by the Manager's completion turn, a group chat still gets the code notice, and an explicit ``off`` is the
earlier behaviour (``skipped``/``off``, the recorded notice sent unchanged)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import subprocess
import sys

import pytest

from looper.agents import chat_settings
from looper.agents.delivery_state import TRIGGER_CHARS
from looper.agents.message import MANAGER_ADDRESS, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType
from looper.agents.task_notice import Notice, NotifyChannel, NotifyTarget, TargetKind, web_end_text
from looper.db import projects, task_delivery, tasks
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
            assert "规划者的说明：" not in text
            assert text.split(fact + "\n", 1)[1].startswith(REPLY.split("\n", 1)[1])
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
            assert "规划者的说明：" not in text
            assert text.split(fact + "\n", 1)[1].startswith(REPLY.split("\n", 1)[1])
            assert "结果共 36000" not in _input(chat.model.requests[0])

    run_db(run, monkeypatch, timeout=90)


def test_an_expired_long_result_bound_still_sends_the_completion_turn(monkeypatch, tmp_path, caplog) -> None:
    """The turn bound expiring keeps the reply, records no error, and leaves the task status as it was."""
    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)
    monkeypatch.setattr("looper.agents.task_notice.LONG_RESULT_TURN_SECONDS", 0.25)
    calls = {"n": 0}

    real_load = task_delivery.load_delivery_inputs

    async def slow(task_id: str):
        calls["n"] += 1
        # The goal-status path reads once before the turn. The turn's own read is the one that expires.
        if calls["n"] == 1:
            return await real_load(task_id)
        await asyncio.sleep(2)
        return await real_load(task_id)

    monkeypatch.setattr("looper.db.task_delivery.load_delivery_inputs", slow)

    async def run(pool):
        async with _manager(pool, tmp_path, monkeypatch, [_text(REPLY)]) as chat:
            await _task(pool, tmp_path, origin_thread=THREAD)
            await pool.execute(
                "INSERT INTO task_steps (id, task_id, step_index, instruction, status, result) "
                "VALUES ('step-long', 't1', 0, 'deliver', 'verified', $1::jsonb)",
                json.dumps({"summary": "x" * 36000}))
            status_before = await pool.fetchval("SELECT status FROM tasks WHERE id = 't1'")
            step_before = await pool.fetchval("SELECT status FROM task_steps WHERE id = 'step-long'")
            with caplog.at_level(logging.ERROR):
                await _end_and_tell(chat, _goal_status())
            (reply,) = _drain(chat.bus, "channel-web")
            plain = f"{REPLY}\n\n[/#tasks/t1](/#tasks/t1)"
            assert reply.payload == {"text": plain, "chat_session_id": THREAD}
            assert reply.payload["text"].encode() == plain.encode()
            assert "结果共" not in reply.payload["text"]
            (row,) = await _events(pool)
            assert (row["state"], row["reason"], row["delivery"], row["delivery_error"]) == (
                "delivered", None, "sent", None)
            record = await pool.fetchrow("SELECT status, error FROM llm_records WHERE id = $1", row["record_id"])
            assert (record["status"], record["error"]) == ("completed", None)
            assert await pool.fetchval("SELECT status FROM tasks WHERE id = 't1'") == status_before == "completed"
            assert await pool.fetchval("SELECT status FROM task_steps WHERE id = 'step-long'") == step_before
            assert calls["n"] >= 2
            assert not any(record.levelno >= logging.ERROR for record in caplog.records)
            assert "the completion turn" not in caplog.text

    run_db(run, monkeypatch, timeout=90)


def _origin_main_completion_events():
    source = subprocess.check_output(
        ["git", "show", "origin/main:looper/agents/completion_events.py"], text=True)
    name = "origin_main_completion_events"
    spec = importlib.util.spec_from_loader(name, loader=None)
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "looper.agents"
    sys.modules[name] = module
    exec(compile(source, "origin/main/looper/agents/completion_events.py", "exec"), module.__dict__)
    return module


def _web_goal_status(task_id: str, title: str, *, thread: str = THREAD) -> MessageEnvelope:
    return MessageEnvelope.create(
        source=TASK_ROUTER_ADDRESS, target=MANAGER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": task_id, "goal_id": f"g-{task_id}", "status": "completed",
                 "summary": "## Done\nadd and sub pass"},
        correlation_id=f"c-{task_id}",
        metadata={"task_title": title, "origin_thread": thread, "origin_channel_id": "channel-web"})


def test_two_task_completion_batch_attributes_each_length_and_link_in_order(monkeypatch, tmp_path) -> None:
    """Two tasks with distinct stored lengths (4101 and 5202) each get their own length and link in old->new order."""
    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)
    origin_main_completion = _origin_main_completion_events()
    task_specs = (("t1", "first", 4101), ("t2", "second", 5202))

    async def run(pool):
        async with _manager(pool, tmp_path, monkeypatch, [_text(REPLY)]) as chat:
            project = await projects.create_project(name="calc", work_dir=str(tmp_path), pool=pool)
            for task_id, title, length in task_specs:
                await tasks.create_task(
                    task_id=task_id, requirement="r", project_id=project["id"], work_dir=str(tmp_path),
                    status="completed", title=title, pool=pool, manager_id="manager", origin_thread=THREAD)
                await pool.execute(
                    "INSERT INTO task_steps (id, task_id, step_index, instruction, status, result) "
                    "VALUES ($1, $2, 0, 'deliver', 'verified', $3::jsonb)",
                    f"step-{task_id}", task_id, json.dumps({"summary": "x" * length}))
                await chat.manager._handle(_web_goal_status(task_id, title))
            (due,) = await _due(chat.bus)
            await chat.manager._handle(due)
            (reply,) = _drain(chat.bus, "channel-web")
            rows = await _events(pool)
            main_links = origin_main_completion.link_block(rows, base=chat.manager._config.dashboard_url)
            main_body = "\n\n".join(part for part in (REPLY.strip(), main_links) if part)
            first_line, rest_reply = REPLY.split("\n", 1)
            fact_t1 = "结果共 4101 个字符，没有随这条消息发送，完整文本在任务页：/#tasks/t1"
            fact_t2 = "结果共 5202 个字符，没有随这条消息发送，完整文本在任务页：/#tasks/t2"
            expected_links = "「first」[/#tasks/t1](/#tasks/t1)\n「second」[/#tasks/t2](/#tasks/t2)"
            assert main_links == expected_links
            expected = f"{first_line}\n{fact_t1}\n{fact_t2}\n{rest_reply}\n\n{expected_links}"
            text = reply.payload["text"]
            assert text == expected
            assert text.encode() == expected.encode()
            assert text.index(fact_t1) < text.index(fact_t2) < text.index(rest_reply) < text.index(expected_links)
            assert text.index("「first」[/#tasks/t1](/#tasks/t1)") < text.index("「second」[/#tasks/t2](/#tasks/t2)")
            assert "规划者的说明：" not in text
            stripped = text.replace(f"{fact_t1}\n{fact_t2}\n", "", 1)
            assert stripped == main_body
            assert stripped.encode() == main_body.encode()

    run_db(run, monkeypatch, timeout=90)


def test_three_task_completion_batch_expiry_drops_earliest_and_reverses_to_main(monkeypatch, tmp_path) -> None:
    """When the turn bound allows only two reads across three tasks, t3 and t2 keep facts and t1 gets none.

    The baseline is origin/main's real link builder plus this version's body-join rule, rebuilt here; it is not
    a captured outbound body from origin/main, so a later change to how the body is joined has to update it."""
    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)
    origin_main_completion = _origin_main_completion_events()
    task_specs = (("t1", "first", 4101), ("t2", "second", 5202), ("t3", "third", 6303))

    async def run(pool):
        async with _manager(pool, tmp_path, monkeypatch, [_text(REPLY)]) as chat:
            project = await projects.create_project(name="calc", work_dir=str(tmp_path), pool=pool)
            for task_id, title, length in task_specs:
                await tasks.create_task(
                    task_id=task_id, requirement="r", project_id=project["id"], work_dir=str(tmp_path),
                    status="completed", title=title, pool=pool, manager_id="manager", origin_thread=THREAD)
                await pool.execute(
                    "INSERT INTO task_steps (id, task_id, step_index, instruction, status, result) "
                    "VALUES ($1, $2, 0, 'deliver', 'verified', $3::jsonb)",
                    f"step-{task_id}", task_id, json.dumps({"summary": "x" * length}))
                await chat.manager._handle(_web_goal_status(task_id, title))
            (due,) = await _due(chat.bus)

            real_load = task_delivery.load_delivery_inputs
            read_order: list[str] = []

            async def bounded_load(task_id: str):
                read_order.append(task_id)
                if len(read_order) <= 2:
                    return await real_load(task_id)
                await asyncio.sleep(2)
                return await real_load(task_id)

            monkeypatch.setattr("looper.agents.task_notice.LONG_RESULT_TURN_SECONDS", 0.25)
            monkeypatch.setattr("looper.db.task_delivery.load_delivery_inputs", bounded_load)
            await chat.manager._handle(due)

            (reply,) = _drain(chat.bus, "channel-web")
            rows = await _events(pool)
            assert read_order == ["t3", "t2", "t1"]
            main_links = origin_main_completion.link_block(rows, base=chat.manager._config.dashboard_url)
            main_body = "\n\n".join(part for part in (REPLY.strip(), main_links) if part)
            first_line, rest_reply = REPLY.split("\n", 1)
            fact_t2 = "结果共 5202 个字符，没有随这条消息发送，完整文本在任务页：/#tasks/t2"
            fact_t3 = "结果共 6303 个字符，没有随这条消息发送，完整文本在任务页：/#tasks/t3"
            expected = f"{first_line}\n{fact_t2}\n{fact_t3}\n{rest_reply}\n\n{main_links}"
            text = reply.payload["text"]
            assert text == expected
            assert text.encode() == expected.encode()
            assert "4101" not in text
            assert [line for line in text.split("\n") if line.startswith("结果共 ")] == [fact_t2, fact_t3]
            assert "规划者的说明：" not in text
            stripped = text.replace(f"{fact_t2}\n{fact_t3}\n", "", 1)
            assert stripped == main_body
            assert stripped.encode() == main_body.encode()
            assert [(row["state"], row["delivery"]) for row in rows] == [("delivered", "sent")] * 3

    run_db(run, monkeypatch, timeout=90)


def test_completion_turn_with_short_stored_summary_is_byte_identical_to_origin_main(monkeypatch, tmp_path) -> None:
    """Baseline contract for _tell_completion: at or below TRIGGER_CHARS, the outgoing body is
    byte-identical to what origin/main builds."""
    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)
    origin_main_completion = _origin_main_completion_events()

    async def run(pool):
        async with _manager(pool, tmp_path, monkeypatch, [_text(REPLY)]) as chat:
            await _task(pool, tmp_path, origin_thread=THREAD)
            await pool.execute(
                "INSERT INTO task_steps (id, task_id, step_index, instruction, status, result) "
                "VALUES ('step-short', 't1', 0, 'deliver', 'verified', $1::jsonb)",
                json.dumps({"summary": "y" * TRIGGER_CHARS}))
            await _end_and_tell(chat, _goal_status())
            (reply,) = _drain(chat.bus, "channel-web")
            rows = await _events(pool)
            main_links = origin_main_completion.link_block(rows, base=chat.manager._config.dashboard_url)
            main_body = "\n\n".join(part for part in (REPLY.strip(), main_links) if part)
            assert main_body == f"{REPLY}\n\n[/#tasks/t1](/#tasks/t1)"
            assert reply.payload == {"text": main_body, "chat_session_id": THREAD}
            assert reply.payload["text"].encode() == main_body.encode()
            assert "结果共" not in reply.payload["text"]
            assert "规划者的说明：" not in reply.payload["text"]

    run_db(run, monkeypatch, timeout=90)


def test_completion_turn_without_chat_notice_target_but_with_web_thread_deliberately_adds_fact_line(
        monkeypatch, tmp_path) -> None:
    """Accepted behaviour (not a regression): when a task has no chat notice target (notice=None) but a
    Web thread is present, _tell_completion deliberately adds the long-result fact line where origin/main did not."""
    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)
    origin_main_completion = _origin_main_completion_events()

    async def run(pool):
        async with _manager(pool, tmp_path, monkeypatch, [_text(REPLY)]) as chat:
            await _task(pool, tmp_path, origin_thread=THREAD, origin_channel_id="channel-web",
                        chat_id=None, chat_kind=None)
            await pool.execute(
                "INSERT INTO task_steps (id, task_id, step_index, instruction, status, result) "
                "VALUES ('step-long', 't1', 0, 'deliver', 'verified', $1::jsonb)",
                json.dumps({"summary": "x" * 4500}))
            envelope = _goal_status(thread=THREAD, notice=None)
            assert "notice" not in envelope.payload
            assert envelope.metadata["origin_thread"] == THREAD
            await _end_and_tell(chat, envelope)
            (reply,) = _drain(chat.bus, "channel-web")
            rows = await _events(pool)
            assert rows[0]["target_kind"] == "web"
            main_links = origin_main_completion.link_block(rows, base=chat.manager._config.dashboard_url)
            main_body = "\n\n".join(part for part in (REPLY.strip(), main_links) if part)
            first_line, rest_reply = REPLY.split("\n", 1)
            fact = "结果共 4500 个字符，没有随这条消息发送，完整文本在任务页：/#tasks/t1"
            expected = f"{first_line}\n{fact}\n{rest_reply}\n\n[/#tasks/t1](/#tasks/t1)"
            text = reply.payload["text"]
            assert reply.payload == {"text": expected, "chat_session_id": THREAD}
            assert text.encode() == expected.encode()
            assert text != main_body
            assert text.replace(f"{fact}\n", "", 1).encode() == main_body.encode()
            assert "规划者的说明：" not in text

    run_db(run, monkeypatch, timeout=90)
