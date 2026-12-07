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


async def _setup_completion_schedule(env: ScheduleEnv) -> tuple[str, Channel, list[tuple[str, str, str]]]:
    """Configure a task-backed schedule on an operator Telegram DM with a stand-in poster and completion scheduler."""
    import json

    from looper.agents import completion_events
    from looper.agents.channels.base import PostReceipt
    from looper.agents.scheduler import Scheduler
    from looper.agents.serve import seed_channel_configs

    channel = Channel("sent")
    posted: list[tuple[str, str, str]] = []

    async def poster(channel_id: str, chat: str, text: str, *, idempotency_key: str | None = None) -> PostReceipt:
        posted.append((channel_id, chat, text))
        return PostReceipt(success=True, external_ids=(f"msg-{len(posted)}",))

    env.scheduler = Scheduler(bus=env.bus, clock=env.clock, sender=channel, poster=poster,
                              day_zone="America/Los_Angeles", runtime_root=env.runtime_root)
    env.scheduler._commands.prepare()
    completion_events.set_scheduler(env.scheduler)
    await seed_channel_configs(env.pool)
    await env.pool.execute(
        "UPDATE channel_configs SET config = config || $1::jsonb WHERE channel_id = 'channel-telegram'",
        json.dumps({"allowed_user_ids": [TELEGRAM_CHAT], "operator_sender_id": TELEGRAM_CHAT}))
    schedule = await env.enabled(gate_command=None, notify="failures", notify_target=TARGET, alert_failures_after=10,
                                 alert_stale_after_seconds=2_592_000)
    return schedule["schedule_id"], channel, posted


async def _fail_task_run(env: ScheduleEnv, sid: str, summary: str = "task failed") -> str:
    from looper.db import schedules as db_schedules

    run_id = await env.scheduler.run_now(sid)
    run = await db_schedules.get_run(run_id)
    assert run is not None and run["task_id"] is not None
    await env.end_task(run["task_id"], "failed", summary=summary)
    await env.scheduler.idle()
    return run_id


def _completion_service(env: ScheduleEnv) -> Any:
    from looper.agents.completion_service import CompletionService

    return CompletionService(bus=env.bus, manager_running=lambda manager_id: True,
                             running_managers=lambda: ["manager"])


def _later_utc(seconds: float) -> Any:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


def _restore_completion_turns(monkeypatch: pytest.MonkeyPatch, explicit: bool) -> None:
    from looper.agents import chat_settings

    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.DEFAULT_COMPLETION_TURNS)
    monkeypatch.setattr(chat_settings, "_completion_turns_explicit", False)
    chat_settings.set_completion_turns(chat_settings.CompletionTurns.DM_ONLY, explicit=explicit)


def test_explicit_dm_only_second_failed_run_inside_window_sends_no_chat_via_manager_turn(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from uuid import uuid4

    from looper.agents import completion_events
    from looper.agents.channels.base import PostOutcome
    from looper.db import manager_events as db_events, managers as db_managers

    _restore_completion_turns(monkeypatch, explicit=True)

    async def test(env: ScheduleEnv) -> None:
        try:
            sid, channel, posted = await _setup_completion_schedule(env)
            run1 = await _fail_task_run(env, sid, "first failure")
            assert posted == [] and channel.attempts == []
            assert await _completion_service(env).run_once(now=_later_utc(db_events.WINDOW_SECONDS + 1)) == 1
            rows = await db_events.claim(db_managers.DEFAULT_MANAGER_ID, "channel-telegram", TELEGRAM_CHAT, uuid4(),
                                         pool=env.pool)
            assert [row["schedule_run_id"] for row in rows] == [run1]
            outcome, error = await completion_events.send_reply(None, None, rows, "第一次失败")
            assert (outcome, error) == (PostOutcome.SENT, None)
            await completion_events.record_reply(rows, outcome, error, record_id=None)
            assert len(posted) == 1

            # Second failed run inside 24 hours: leaves pending and triggers no Manager-turn send.
            env.clock.now += timedelta(minutes=10)
            run2 = await _fail_task_run(env, sid, "second failure")
            row2 = await env.pool.fetchrow(
                "SELECT state, reason, due_at FROM manager_events WHERE dedupe_key = $1", f"schedule_run:{run2}")
            assert row2 is not None
            moved = await _completion_service(env).run_once(now=_later_utc(db_events.WINDOW_SECONDS + 1))
            claimed = await db_events.claim(db_managers.DEFAULT_MANAGER_ID, "channel-telegram", TELEGRAM_CHAT, uuid4(),
                                            pool=env.pool)
            if claimed:
                await completion_events.send_reply(None, None, claimed, "第二次失败")
            assert len(posted) == 1 and channel.attempts == []
            assert moved == 0 and claimed == []
            assert (row2["state"], row2["reason"], row2["due_at"]) == ("skipped", "daily_cap", None)
            [latest] = await env.pool.fetch(
                "SELECT status, error FROM schedule_notifications WHERE schedule_id = $1 AND kind = 'run' "
                "ORDER BY created_at DESC, id DESC LIMIT 1", sid)
            assert (latest["status"], latest["error"]) == (
                "dashboard", "a run message of this schedule reached the chat within 24 hours")
        finally:
            completion_events.set_scheduler(None)

    run_scheduled(test, monkeypatch, tmp_path)


def test_explicit_dm_only_second_failed_run_inside_window_sends_no_chat_via_expire_fallback(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents import completion_events
    from looper.db import manager_events as db_events

    _restore_completion_turns(monkeypatch, explicit=True)

    async def test(env: ScheduleEnv) -> None:
        try:
            sid, channel, posted = await _setup_completion_schedule(env)
            await _fail_task_run(env, sid, "first failure")
            # No Manager takes the turn: expire falls back and sends the first failure notice.
            await _completion_service(env).run_once(now=_later_utc(db_events.QUEUE_SECONDS + 1))
            assert len(posted) == 1 and channel.attempts == []

            env.clock.now += timedelta(minutes=10)
            run2 = await _fail_task_run(env, sid, "second failure")
            await _completion_service(env).run_once(now=_later_utc(db_events.QUEUE_SECONDS + 1))
            assert len(posted) == 1 and channel.attempts == []
            row2 = await env.pool.fetchrow(
                "SELECT state, reason, delivery FROM manager_events WHERE dedupe_key = $1", f"schedule_run:{run2}")
            assert row2 is not None and (row2["state"], row2["reason"], row2["delivery"]) == (
                "skipped", "daily_cap", None)
            [latest] = await env.pool.fetch(
                "SELECT status, error FROM schedule_notifications WHERE schedule_id = $1 AND kind = 'run' "
                "ORDER BY created_at DESC, id DESC LIMIT 1", sid)
            assert (latest["status"], latest["error"]) == (
                "dashboard", "a run message of this schedule reached the chat within 24 hours")
        finally:
            completion_events.set_scheduler(None)

    run_scheduled(test, monkeypatch, tmp_path)


def test_builtin_default_completion_turns_keeps_existing_failed_run_repeat_behavior(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents import chat_settings, completion_events
    from looper.db import manager_events as db_events

    _restore_completion_turns(monkeypatch, explicit=False)
    assert not chat_settings.completion_turns_for_schedules()

    async def test(env: ScheduleEnv) -> None:
        try:
            sid, channel, posted = await _setup_completion_schedule(env)
            run1 = await _fail_task_run(env, sid, "first failure")
            assert len(channel.attempts) == 1 and posted == []

            env.clock.now += timedelta(minutes=10)
            run2 = await _fail_task_run(env, sid, "second failure")
            assert len(channel.attempts) == 1 and posted == []
            await _completion_service(env).run_once(now=_later_utc(db_events.QUEUE_SECONDS + 1))
            assert len(channel.attempts) == 1 and posted == []
            rows = await env.pool.fetch(
                "SELECT dedupe_key, state, reason FROM manager_events ORDER BY id")
            assert [(r["dedupe_key"], r["state"], r["reason"]) for r in rows] == [
                (f"schedule_run:{run1}", "skipped", "off"),
                (f"schedule_run:{run2}", "skipped", "off"),
            ]
            notes = await env.pool.fetch(
                "SELECT status, error FROM schedule_notifications WHERE schedule_id = $1 AND kind = 'run' "
                "ORDER BY created_at, id", sid)
            assert [(r["status"], r["error"]) for r in notes] == [
                ("sent", None), ("dashboard", "a run message of this schedule reached the chat within 24 hours")]
        finally:
            completion_events.set_scheduler(None)

    run_scheduled(test, monkeypatch, tmp_path)


def test_explicit_dm_only_second_failed_run_outside_window_still_sends(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from uuid import uuid4

    from looper.agents import completion_events
    from looper.agents.channels.base import PostOutcome
    from looper.db import manager_events as db_events, managers as db_managers

    _restore_completion_turns(monkeypatch, explicit=True)

    async def test(env: ScheduleEnv) -> None:
        try:
            sid, channel, posted = await _setup_completion_schedule(env)
            run1 = await _fail_task_run(env, sid, "first failure")
            rows1 = await db_events.claim(db_managers.DEFAULT_MANAGER_ID, "channel-telegram", TELEGRAM_CHAT, uuid4(),
                                          pool=env.pool)
            assert [row["schedule_run_id"] for row in rows1] == [run1]
            outcome, error = await completion_events.send_reply(None, None, rows1, "第一次失败")
            assert (outcome, error) == (PostOutcome.SENT, None)
            await completion_events.record_reply(rows1, outcome, error, record_id=None)
            assert len(posted) == 1

            # Outside the 24-hour window: the next failure waits for a turn and sends to the chat.
            env.clock.now += timedelta(hours=25)
            run2 = await _fail_task_run(env, sid, "later failure")
            assert await _completion_service(env).run_once(now=_later_utc(db_events.WINDOW_SECONDS + 1)) == 1
            rows2 = await db_events.claim(db_managers.DEFAULT_MANAGER_ID, "channel-telegram", TELEGRAM_CHAT, uuid4(),
                                          pool=env.pool)
            assert [row["schedule_run_id"] for row in rows2] == [run2]
            outcome2, error2 = await completion_events.send_reply(None, None, rows2, "25 小时后再次失败")
            assert (outcome2, error2) == (PostOutcome.SENT, None)
            await completion_events.record_reply(rows2, outcome2, error2, record_id=None)
            assert len(posted) == 2 and channel.attempts == []
        finally:
            completion_events.set_scheduler(None)

    run_scheduled(test, monkeypatch, tmp_path)


def test_post_run_message_rechecks_window_for_already_pending_failed_run(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents import completion_events
    from looper.db import manager_events as db_events

    _restore_completion_turns(monkeypatch, explicit=True)

    async def test(env: ScheduleEnv) -> None:
        try:
            sid, channel, posted = await _setup_completion_schedule(env)
            # Both runs fail before the first send opens the 24-hour window, so both start pending.
            run1 = await _fail_task_run(env, sid, "first failure")
            run2 = await _fail_task_run(env, sid, "second failure")
            states = await env.pool.fetch("SELECT schedule_run_id, state FROM manager_events ORDER BY id")
            assert [(r["schedule_run_id"], r["state"]) for r in states] == [(run1, "pending"), (run2, "pending")]

            # Expire delivers run1 (opening the window), then post_run_message keeps run2 on the dashboard.
            await _completion_service(env).run_once(now=_later_utc(db_events.QUEUE_SECONDS + 1))
            assert len(posted) == 1 and channel.attempts == []
            row2 = await env.pool.fetchrow(
                "SELECT state, reason, delivery FROM manager_events WHERE dedupe_key = $1", f"schedule_run:{run2}")
            assert row2 is not None and (row2["state"], row2["reason"], row2["delivery"]) == (
                "skipped", "daily_cap", None)
            # Later passes (even past 24 hours) never retry or send the suppressed run.
            env.clock.now += timedelta(hours=25)
            await _completion_service(env).run_once(now=_later_utc(db_events.QUEUE_SECONDS + 3600))
            assert len(posted) == 1
            notes = await env.pool.fetch(
                "SELECT status, error FROM schedule_notifications WHERE schedule_id = $1 AND kind = 'run' "
                "ORDER BY created_at, id", sid)
            assert [(r["status"], r["error"]) for r in notes] == [
                ("sent", None), ("dashboard", "a run message of this schedule reached the chat within 24 hours")]
        finally:
            completion_events.set_scheduler(None)

    run_scheduled(test, monkeypatch, tmp_path)


def test_post_run_message_fails_closed_when_repeat_window_check_raises(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.agents import completion_events
    from looper.agents.channels.base import PostOutcome
    from looper.db import manager_events as db_events

    _restore_completion_turns(monkeypatch, explicit=True)

    async def test(env: ScheduleEnv) -> None:
        try:
            sid, channel, posted = await _setup_completion_schedule(env)
            run1 = await _fail_task_run(env, sid, "first failure")
            row1 = await env.pool.fetchrow(
                "SELECT id FROM manager_events WHERE dedupe_key = $1", f"schedule_run:{run1}")
            assert row1 is not None

            async def broken(*args: Any, **kwargs: Any) -> bool:
                raise RuntimeError("pacing table unavailable")

            monkeypatch.setattr(env.scheduler._notifier, "_run_repeat_within_window", broken)
            outcome, error = await env.scheduler._notifier.post_run_message(
                run1, "channel-telegram", TELEGRAM_CHAT, "failed run text", row1["id"], send=True)
            assert outcome is PostOutcome.REJECTED
            assert error is not None and "RuntimeError" in error
            assert posted == [] and channel.attempts == []
            assert await env.pool.fetchrow(
                "SELECT * FROM schedule_notice_pacing WHERE schedule_id = $1 AND kind = 'run'", sid) is None
            [note] = await env.pool.fetch(
                "SELECT status, error FROM schedule_notifications WHERE schedule_id = $1 AND kind = 'run'", sid)
            assert note["status"] == "dashboard" and "RuntimeError" in (note["error"] or "")
        finally:
            completion_events.set_scheduler(None)

    run_scheduled(test, monkeypatch, tmp_path)
