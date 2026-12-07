"""The repeat limits on one schedule's chat messages, on a real PostgreSQL.

One alert kind reaches the chat at most once per 24 hours: the later episodes and their recoveries stay on the
dashboard, and the first push after a suppressed period names its rank. A stale alert never goes out while the
schedule's failures alert is open, and a failed run's per-run message shares the same 24-hour window. The throttle
state is the typed ``schedule_notice_pacing`` table and the retry rows' ``suppressed`` flag, never message text.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database. The channels are a stand-in: nothing is
sent anywhere.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.db_support import DSN
from tests.schedule_support import TELEGRAM_CHAT, ScheduleEnv, run_scheduled
from tests.test_schedule_notice_retry_db import TARGET, Channel, _fire, _outbox, _pass, _recover, _retries, _setup

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


def _chat_alerts(channel: Channel) -> list[str]:
    return [text for text in channel.got if "告警" in text]


def _chat_recoveries(channel: Channel) -> list[str]:
    return [text for text in channel.got if text.startswith("恢复")]


async def _fail_again(env: ScheduleEnv, sid: str) -> None:
    await env.ok("POST", "/api/v1/schedule_admin/update",
                 {"schedule_id": sid, "fields": {"gate_command": "exit 3"}})
    await _fire(env, sid)


def test_a_flapping_schedule_pushes_one_failures_alert_to_the_chat_per_24_hours(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env)
        for _episode in range(10):  # ten "three failures in a row, recovered minutes later" episodes
            await _fail_again(env, sid)
            await _recover(env, sid)

        # Exactly one alert and one recovery reached the chat; every later episode stayed on the dashboard.
        assert len(_chat_alerts(channel)) == 1
        assert len(_chat_recoveries(channel)) == 1
        rows = await env.pool.fetch(
            "SELECT role, state, suppressed FROM schedule_notice_retries "
            "WHERE schedule_id = $1 AND kind = 'failures' ORDER BY episode, role", sid)
        assert [(r["role"], r["state"], r["suppressed"]) for r in rows] == (
            [("alert", "sent", False), ("recovery", "sent", False)]
            + [("alert", "dashboard", True), ("recovery", "dashboard", True)] * 9)
        assert await _outbox(env, sid, "failures_alert") == ["sent"] + ["dashboard"] * 9
        assert await _outbox(env, sid, "failures_recovered") == ["sent"] + ["dashboard"] * 9
        # The typed throttle state, not anything parsed from a message: nine episodes kept off since the push.
        pacing = await env.pool.fetchrow(
            "SELECT * FROM schedule_notice_pacing WHERE schedule_id = $1 AND kind = 'failures'", sid)
        assert pacing is not None and pacing["suppressed_episodes"] == 9

        # Past the window the next episode reaches the chat again and names its rank in the flapping series.
        env.clock.now += timedelta(hours=25)
        await _fail_again(env, sid)
        assert len(_chat_alerts(channel)) == 2
        assert _chat_alerts(channel)[-1].startswith("24 小时内第 10 次告警：\n")
        pacing = await env.pool.fetchrow(
            "SELECT * FROM schedule_notice_pacing WHERE schedule_id = $1 AND kind = 'failures'", sid)
        assert pacing["suppressed_episodes"] == 0  # the push restarted the window and cleared the count

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_stale_alert_stays_on_the_dashboard_while_a_failures_alert_is_open(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env, gate_command="true", alert_stale_after_seconds=300)
        await _fire(env, sid)  # one good run: the baseline the stale deadline is measured from
        await _fail_again(env, sid)  # the failures alert opens and reaches the chat
        failures_alert = (await _retries(env, "failures_alert"))[0]
        assert failures_alert["state"] == "sent"

        await _pass(env, sid, 10)  # past the stale window, with no successful run since
        [stale] = await _retries(env, "stale_alert")
        assert (stale["state"], stale["suppressed"]) == ("dashboard", True)
        assert await _outbox(env, sid, "stale_alert") == ["dashboard"]
        assert len(_chat_alerts(channel)) == 1  # the failures alert only; no stale alert reached the chat

        # The schedule recovers: the failures recovery follows its sent alert to the chat; the stale recovery
        # follows its own suppressed alert onto the dashboard.
        await _recover(env, sid)
        [failures_recovery] = await _retries(env, "failures_recovered")
        [stale_recovery] = await _retries(env, "stale_recovered")
        assert failures_recovery["state"] == "sent" and failures_recovery["suppressed"] is False
        assert (stale_recovery["state"], stale_recovery["suppressed"]) == ("dashboard", True)
        assert await _outbox(env, sid, "stale_recovered") == ["dashboard"]
        assert len(_chat_recoveries(channel)) == 1

    run_scheduled(test, monkeypatch, tmp_path)


def test_failed_run_messages_share_the_schedules_24_hour_window(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env, notify="failures", alert_failures_after=10)
        await _fire(env, sid)  # the first failed run's message reaches the chat
        attempts_after_first = len(channel.attempts)
        await _fire(env, sid)  # the next failed run, minutes later: its message stays on the dashboard

        assert len(channel.attempts) == attempts_after_first  # the sender was not called again
        notes = await env.pool.fetch(
            "SELECT status, error FROM schedule_notifications WHERE schedule_id = $1 AND kind = 'run' "
            "ORDER BY created_at, id", sid)
        assert [(r["status"], r["error"]) for r in notes] == [
            ("sent", None), ("dashboard", "a run message of this schedule reached the chat within 24 hours")]
        pacing = await env.pool.fetchrow(
            "SELECT * FROM schedule_notice_pacing WHERE schedule_id = $1 AND kind = 'run'", sid)
        assert pacing is not None and pacing["suppressed_episodes"] == 0

        # A schedule without a chat target is not throttled: its row is the ordinary no-target dashboard one,
        # without the repeat-limit reason.
        await env.ok("POST", "/api/v1/schedule_admin/update",
                     {"schedule_id": sid, "fields": {"notify_target": None}})
        await _fire(env, sid)
        [untargeted] = await env.pool.fetch(
            "SELECT status, error FROM schedule_notifications WHERE schedule_id = $1 AND kind = 'run' "
            "ORDER BY created_at DESC, id DESC LIMIT 1", sid)
        assert (untargeted["status"], untargeted["error"]) == ("dashboard", None)

    run_scheduled(test, monkeypatch, tmp_path)


def test_a_dashboard_only_failed_run_does_not_open_the_24_hour_window(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        sid, channel = await _setup(env, notify="failures", alert_failures_after=10)
        # First failure while the schedule has no chat target: recorded on the dashboard only, never sent.
        await env.ok("POST", "/api/v1/schedule_admin/update",
                     {"schedule_id": sid, "fields": {"notify_target": None}})
        await _fire(env, sid)
        assert channel.attempts == []
        assert await env.pool.fetchrow(
            "SELECT * FROM schedule_notice_pacing WHERE schedule_id = $1 AND kind = 'run'", sid) is None

        # Once a chat target is configured, the next failure still reaches the chat and opens the 24-hour window.
        await env.ok("POST", "/api/v1/schedule_admin/update",
                     {"schedule_id": sid, "fields": {"notify_target": TARGET}})
        await _fire(env, sid)
        assert len(channel.attempts) == 1
        notes = await env.pool.fetch(
            "SELECT status, error FROM schedule_notifications WHERE schedule_id = $1 AND kind = 'run' "
            "ORDER BY created_at, id", sid)
        assert [(r["status"], r["error"]) for r in notes] == [("dashboard", None), ("sent", None)]
        assert await env.pool.fetchrow(
            "SELECT * FROM schedule_notice_pacing WHERE schedule_id = $1 AND kind = 'run'", sid) is not None

    run_scheduled(test, monkeypatch, tmp_path)


def test_batched_completion_reply_for_failed_run_opens_the_24_hour_window(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(env: ScheduleEnv) -> None:
        from uuid import uuid4

        from looper.agents.channels.base import PostOutcome
        from looper.db import manager_events as db_events, managers as db_managers, schedules as db_schedules

        sid, channel = await _setup(env, gate_command=None, notify="failures", alert_failures_after=10)
        await env.ok("POST", "/api/v1/schedule_admin/update",
                     {"schedule_id": sid, "fields": {"notify_target": None}})
        run_id = await env.scheduler.run_now(sid)
        run = await db_schedules.get_run(run_id)
        assert run is not None and run["task_id"] is not None
        await env.end_task(run["task_id"], "failed", summary="task failed")
        await env.scheduler.idle()
        assert await env.pool.fetchrow(
            "SELECT * FROM schedule_notice_pacing WHERE schedule_id = $1 AND kind = 'run'", sid) is None

        await env.ok("POST", "/api/v1/schedule_admin/update",
                     {"schedule_id": sid, "fields": {"notify_target": TARGET}})
        recorded = await db_events.record(
            manager_id=db_managers.DEFAULT_MANAGER_ID,
            task_id=run["task_id"],
            origin="schedule",
            schedule_run_id=run_id,
            target_kind="dm",
            channel_id="channel-telegram",
            chat=TELEGRAM_CHAT,
            dedupe_key=f"schedule_run:{run_id}",
            payload={"version": "completion_v1", "task_id": run["task_id"], "name": "s", "status": "failed",
                     "schedule_run_id": run_id, "result": {"lead": "task failed"}},
            fallback=[{"via": "schedule", "run_id": run_id, "kind": "run", "text": "failed run text"}],
            state="pending",
            reason=None,
            pool=env.pool,
        )
        batch = uuid4()
        claimed = await db_events.claim(db_managers.DEFAULT_MANAGER_ID, "channel-telegram", TELEGRAM_CHAT, batch,
                                        pool=env.pool)
        assert [row["id"] for row in claimed] == [recorded.row["id"]]
        assert await db_events.claim_reply(batch, pool=env.pool) == 1
        event_id = recorded.row["id"]

        outcome, error = await env.scheduler._notifier.post_run_message(
            run_id, "channel-telegram", TELEGRAM_CHAT, "failed run text", event_id, send=False)
        assert (outcome, error) == (PostOutcome.SENT, None)
        assert await env.pool.fetchrow(
            "SELECT * FROM schedule_notice_pacing WHERE schedule_id = $1 AND kind = 'run'", sid) is not None
        # A subsequent failed run within 24 hours now stays on the dashboard.
        next_run_id = await env.scheduler.run_now(sid)
        next_run = await db_schedules.get_run(next_run_id)
        assert next_run is not None and next_run["task_id"] is not None
        await env.end_task(next_run["task_id"], "failed", summary="task failed again")
        await env.scheduler.idle()
        assert channel.attempts == []
        [latest] = await env.pool.fetch(
            "SELECT status, error FROM schedule_notifications WHERE schedule_id = $1 AND kind = 'run' "
            "ORDER BY created_at DESC, id DESC LIMIT 1", sid)
        assert (latest["status"], latest["error"]) == (
            "dashboard", "a run message of this schedule reached the chat within 24 hours")

    run_scheduled(test, monkeypatch, tmp_path)
