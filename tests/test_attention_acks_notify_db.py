"""An acknowledged schedule's failure messages and alerts stay on the dashboard while the acknowledgement covers
them; a new kind of alert, an undone acknowledgement and a lapsed one are sent as before."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from looper.agents import attention, attention_acks
from looper.db import schedules as db_schedules
from tests.db_support import DSN
from tests.schedule_support import TELEGRAM_CHAT, ScheduleEnv, allow_telegram, run_scheduled, with_sender

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


async def configured(env: ScheduleEnv) -> str:
    await allow_telegram(env)
    async with env.pool.acquire() as conn, conn.transaction():
        sid = await db_schedules.create_schedule(conn, project_id=env.project_id, profiles={}, fields={
            "name": "daily", "kind": "command", "command": "exit 1", "requirement": "", "cron": "30 5 * * *",
            "timezone": "America/Los_Angeles", "run_timeout_mode": "none", "notify": "failures",
            "notify_channel": "telegram", "notify_chat": TELEGRAM_CHAT})
        await db_schedules.update_schedule(conn, sid, {"enabled": True, "enabled_at": env.clock.now})
    return sid


async def failed(env: ScheduleEnv, sid: str, run_id: str, *, streak: int) -> None:
    await env.pool.execute(
        "INSERT INTO schedule_runs (id, schedule_id, scheduled_for, trigger, status, finished_at, exit_code) "
        "VALUES ($1, $2, $3, 'scheduled', 'failed', $3, 1)", run_id, sid, env.clock.now)
    await env.pool.execute("UPDATE schedules SET consecutive_failures = $2 WHERE id = $1", sid, streak)
    await env.scheduler._notifier.run_ended(run_id)
    await env.scheduler._notifier.retry_due(env.clock.now)


async def kinds(env: ScheduleEnv, sid: str) -> list[tuple[str, str]]:
    rows = await db_schedules.list_notifications(sid, limit=100, pool=env.pool)
    return [(row["kind"], row["status"]) for row in reversed(rows)]


def test_without_an_acknowledgement_the_failure_and_the_alert_are_sent(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv):
        sender = with_sender(env)
        sid = await configured(env)
        await failed(env, sid, "run-1", streak=3)
        assert len(sender.sent) == 2
        assert [kind for kind, _ in await kinds(env, sid)] == ["run", "failures_alert"]

    run_scheduled(test, monkeypatch, tmp_path)


def test_an_acknowledged_schedule_keeps_failure_messages_alerts_and_recovery_on_the_dashboard(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv):
        sender = with_sender(env)
        sid = await configured(env)
        await failed(env, sid, "run-1", streak=3)  # the first alert goes out: it opens the episode
        sent = len(sender.sent)
        done = await attention_acks.acknowledge(keys=[f"schedule:{sid}"], via="web", operator="operator")
        assert done["count"] == 1
        await failed(env, sid, "run-2", streak=4)
        assert len(sender.sent) == sent  # the failure message of run-2 did not go to the chat
        assert ("run", "dashboard") in await kinds(env, sid)
        await env.pool.execute("INSERT INTO schedule_runs (id, schedule_id, scheduled_for, trigger, status, finished_at) "
                               "VALUES ('run-3', $1, $2, 'scheduled', 'succeeded', $2)", sid, env.clock.now)
        await env.pool.execute("UPDATE schedules SET consecutive_failures = 0 WHERE id = $1", sid)
        await env.scheduler._notifier.run_ended("run-3")
        await env.scheduler._notifier.retry_due(env.clock.now)
        assert len(sender.sent) == sent  # nor did the recovery
        assert [status for kind, status in await kinds(env, sid) if kind == "failures_recovered"] == ["dashboard"]

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_new_kind_of_alert_is_sent_even_when_the_schedule_is_acknowledged(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv):
        sender = with_sender(env)
        sid = await configured(env)
        await env.pool.execute("UPDATE schedules SET consecutive_failures = 1 WHERE id = $1", sid)
        assert (await attention_acks.acknowledge(keys=[f"schedule:{sid}"], via="web", operator="operator"))["count"] == 1
        await failed(env, sid, "run-1", streak=3)  # acknowledged with no alert: "failures" is a new kind
        assert [kind for kind, _ in await kinds(env, sid)] == ["run", "failures_alert"]
        assert [status for kind, status in await kinds(env, sid) if kind == "failures_alert"] != ["dashboard"]
        assert len(sender.sent) == 1  # the alert; the failure message itself is covered
        schedules = next(s for s in (await attention.collect())["sections"] if s["kind"] == "schedules")
        assert [item["key"] for item in schedules["items"]] == [f"schedule:{sid}"]  # and it shows again

    run_scheduled(test, monkeypatch, tmp_path)


@pytest.mark.parametrize("how", ["undone", "a day later"])
def test_an_undone_or_lapsed_acknowledgement_covers_nothing(monkeypatch, tmp_path, how):
    async def test(env: ScheduleEnv):
        sender = with_sender(env)
        sid = await configured(env)
        await failed(env, sid, "run-1", streak=3)
        sent = len(sender.sent)
        await attention_acks.acknowledge(keys=[f"schedule:{sid}"], via="web", operator="operator")
        if how == "undone":
            await attention_acks.undo(keys=[f"schedule:{sid}"])
        else:
            await env.pool.execute("UPDATE attention_acks SET acked_at = $1", env.clock.now - timedelta(hours=25))
        # Isolate acknowledgement coverage from the 24-hour failed-run repeat limit opened by run-1.
        await env.pool.execute("DELETE FROM schedule_notice_pacing WHERE schedule_id = $1", sid)
        await failed(env, sid, "run-2", streak=4)
        assert len(sender.sent) == sent + 1  # the failure message goes out again

    run_scheduled(test, monkeypatch, tmp_path)


def test_the_failure_messages_reach_the_chat_again_once_a_new_kind_of_alert_shows_the_item_again(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv):
        sender = with_sender(env)
        sid = await configured(env)
        await failed(env, sid, "run-1", streak=3)  # alert kind "failures"
        await attention_acks.acknowledge(keys=[f"schedule:{sid}"], via="web", operator="operator")
        # Isolate acknowledgement coverage from the 24-hour failed-run repeat limit opened by run-1.
        await env.pool.execute("DELETE FROM schedule_notice_pacing WHERE schedule_id = $1", sid)
        sent = len(sender.sent)
        await failed(env, sid, "run-2", streak=4)
        assert len(sender.sent) == sent  # same alert kinds: still covered
        await env.pool.execute("UPDATE schedules SET stale_alert_at = $2 WHERE id = $1", sid, env.clock.now)
        await failed(env, sid, "run-3", streak=5)  # a new kind of alert: the item is pending again
        assert len(sender.sent) == sent + 1
        assert not await attention_acks.schedule_covers(sid, "run", env.clock.now, ["failures", "stale"])
        assert await attention_acks.schedule_covers(sid, "run", env.clock.now, ["failures"])

    run_scheduled(test, monkeypatch, tmp_path)


def test_an_acknowledged_schedule_still_sends_its_success_message_when_notify_is_always(monkeypatch, tmp_path):
    async def test(env: ScheduleEnv):
        sender = with_sender(env)
        sid = await configured(env)
        await env.pool.execute("UPDATE schedules SET notify = 'always' WHERE id = $1", sid)
        await failed(env, sid, "run-1", streak=3)
        await attention_acks.acknowledge(keys=[f"schedule:{sid}"], via="web", operator="operator")
        sent = len(sender.sent)
        await env.pool.execute("INSERT INTO schedule_runs (id, schedule_id, scheduled_for, trigger, status, finished_at) "
                               "VALUES ('run-2', $1, $2, 'scheduled', 'succeeded', $2)", sid, env.clock.now)
        await env.pool.execute("UPDATE schedules SET consecutive_failures = 0 WHERE id = $1", sid)
        await env.scheduler._notifier.run_ended("run-2")
        await env.scheduler._notifier.retry_due(env.clock.now)
        assert len(sender.sent) == sent + 1  # the success message; the recovery stays on the dashboard
        assert ("run", "sent") in await kinds(env, sid)

    run_scheduled(test, monkeypatch, tmp_path)
