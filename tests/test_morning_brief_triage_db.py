"""The brief consumes only the triage events it read, and only for the operator DM."""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from looper.agents import attention, chat_settings, morning_brief, triage_settings
from looper.agents.channels.base import PostOutcome, PostReceipt
from looper.db import morning_briefs as store, triage_events
from tests.db_support import DSN, run_db, run_with_channel_configs
from tests.subscription_support import DM, add, source

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
ZONE = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 11, 23, 9, 15, tzinfo=ZONE)
DAY = NOW.date()
CHANNEL = "channel-lark"
BASELINE = Path(__file__).parent / "fixtures" / "morning_brief_before_triage.json"


async def baseline_observation(pool):
    """Fixed synthetic day, recorded before the triage section was implemented."""
    await baseline_digest(pool)
    deferred = await store.digests(pool, channel_id=CHANNEL, chat=DM, until=NOW, dates=[DAY])
    text = morning_brief.render(day=DAY, needs=attention.NOTHING, reminders=[], digests=deferred, tz=ZONE)
    assert await store.claim(pool, DAY, CHANNEL, DM, NOW, attempts_limit=3, read_ids=[9001])
    await pool.execute("UPDATE morning_briefs SET created_at = $1", NOW)
    claimed = dict(await pool.fetchrow("SELECT * FROM morning_briefs"))
    async with pool.acquire() as conn:
        assert await store.settle(conn, DAY, CHANNEL, DM, "sent", now=NOW, consumed_until=NOW, read_ids=[9001])
    settled = dict(await pool.fetchrow("SELECT * FROM morning_briefs"))
    return await observation(pool, text, claimed, settled)


async def baseline_digest(pool):
    await pool.execute(
        "INSERT INTO proactive_deliveries (id, dedupe_key, source, urgency, channel_id, chat, chat_kind, "
        "decision, reason, counted, local_date, digest_date, decided_at) VALUES "
        "(9001, 'baseline', 'task_notice', 'normal', $1, $2, 'direct', 'digest', 'quiet_hours', "
        "false, $3, $3, $4)", CHANNEL, DM, DAY, NOW)


async def observation(pool, text, claimed, settled):
    for row in (claimed, settled):
        # The send boundary is covered by the restart tests; compare the original payload and fields here.
        row.pop("send_started_at", None)
        if "triage_ids" in row:
            assert row.pop("triage_ids") == []
    return json.loads(json.dumps({"text": text, "claimed": claimed, "settled": settled,
                                 "consumed": [dict(r) for r in await pool.fetch(
                                     "SELECT * FROM morning_brief_consumed ORDER BY delivery_id")]}, default=str))


@pytest.mark.parametrize("enabled", [False, True])
def test_empty_triage_preserves_the_recorded_brief_and_rows(monkeypatch, enabled):
    # Captured on b4ebf13f938ddc357a9ccc7c90963f40eca53316, before this feature.
    async def check(pool):
        await triage_settings.update(enabled)
        assert await baseline_observation(pool) == json.loads(BASELINE.read_text())["observation"]
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage") == 0
    run_db(check, monkeypatch)


@pytest.mark.parametrize("enabled,has_event", [(False, True), (True, False)])
def test_service_matches_recorded_text_claim_settle_and_consumed_rows(monkeypatch, enabled, has_event):
    async def check(pool):
        if has_event:
            await events(pool, 1)
        await configure(pool, monkeypatch, enabled)
        await baseline_digest(pool)
        posts = []
        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                await pool.execute("UPDATE morning_briefs SET created_at = $1", NOW)
                posts.append((text, dict(await pool.fetchrow("SELECT * FROM morning_briefs"))))
                return PostReceipt(True)
        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
        [(text, claimed)] = posts
        settled = dict(await pool.fetchrow("SELECT * FROM morning_briefs"))
        assert await observation(pool, text, claimed, settled) == json.loads(BASELINE.read_text())["observation"]
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage") == 0
    run_with_channel_configs(check, monkeypatch)


async def configure(pool, monkeypatch, enabled=True):
    await triage_settings.update(enabled)
    await pool.execute("UPDATE channel_configs SET enabled = true, config = $1::jsonb "
                       "WHERE channel_id = $2", json.dumps({"operator_sender_id": DM}), CHANNEL)
    await pool.execute("INSERT INTO system_settings (key, value) VALUES "
                       "('user.timezone', 'America/Los_Angeles')")
    await chat_settings.load()
    chat_settings.set_morning_brief_enabled(True)
    async def collect(**kwargs):
        return {"total": 0, "sections": []}
    monkeypatch.setattr(attention, "collect", collect)


async def events(pool, count=2, *, sender="ou_alice", run_id="r", now=NOW, title_prefix="Synthetic event"):
    await source(pool)
    await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Synthetic') ON CONFLICT DO NOTHING")
    await pool.execute("INSERT INTO schedules (id, project_id, name, cron, timezone, kind, requirement) "
                       "VALUES ('s', 'p', 'Synthetic', '0 * * * *', 'UTC', 'subscription', 'r') "
                       "ON CONFLICT DO NOTHING")
    await pool.execute("INSERT INTO schedule_runs (id, schedule_id, status, trigger, scheduled_for) "
                       "VALUES ($1, 's', 'completed', 'manual', $2)", run_id, now)
    seqs = [await add(pool, f"{title_prefix} {n}", sent_at=now, sender=sender) for n in range(count)]
    await pool.execute("INSERT INTO subscription_runs (run_id, from_seq, to_seq, window_seqs) "
                       "VALUES ($1, 0, 0, $2)", run_id, seqs)
    ids = []
    for n, seq in enumerate(seqs):
        eid = await pool.fetchval(
            "INSERT INTO triage_events (source_id, schedule_id, run_id, category, title, summary, reason, "
            "reason_kind, confidence, flagged, first_sent_at, last_sent_at, created_at) "
            "VALUES ('stream', 's', $1, 'digest', $2, 'A synthetic summary', 'r', 'model', 'high', true, "
            "$3, $3, $3) RETURNING id", run_id, f"{title_prefix} {n}", now)
        await pool.execute("INSERT INTO triage_event_sources (event_id, event_seq) VALUES ($1, $2)", eid, seq)
        ids.append(eid)
    return ids


@pytest.mark.parametrize("status", ["failed", "sent", "uncertain", "recovery", "unstarted"])
def test_claim_outcomes_record_exactly_the_read_ids(monkeypatch, status):
    async def check(pool):
        [first] = await events(pool, 1)
        async with pool.acquire() as conn:
            assert await store.claim(conn, DAY, CHANNEL, DM, NOW, attempts_limit=3, triage_ids=[first])
            # A producer commits another event after the brief read and claimed its set.
            seq = await add(pool, "Committed after the read", sent_at=NOW)
            await pool.execute("UPDATE subscription_runs SET window_seqs = window_seqs || $1::bigint WHERE run_id='r'", seq)
            later = await pool.fetchval(
                "INSERT INTO triage_events (source_id, run_id, category, title, summary, reason, reason_kind, "
                "confidence, first_sent_at, last_sent_at, created_at) SELECT source_id, run_id, category, "
                "'Later event', summary, reason, reason_kind, confidence, first_sent_at, last_sent_at, created_at "
                "FROM triage_events WHERE id = $1 RETURNING id", first)
            await pool.execute("INSERT INTO triage_event_sources (event_id, event_seq) VALUES ($1, $2)", later, seq)
            if status in {"recovery", "unstarted"}:
                if status == "recovery":
                    assert await store.mark_send_started(conn, DAY, CHANNEL, DM, NOW)
                assert await store.orphans_uncertain(conn, NOW) == int(status == "recovery")
            else:
                assert await store.settle(conn, DAY, CHANNEL, DM, status, now=NOW,
                                          triage_ids=[first])
            consumed = await conn.fetch("SELECT event_id, local_date, channel_id, chat FROM morning_brief_triage")
            assert [dict(r) for r in consumed] == ([] if status in {"failed", "unstarted"} else [
                {"event_id": first, "local_date": DAY, "channel_id": CHANNEL, "chat": DM}])
            remaining, _ = await triage_events.for_brief(conn, dates_start=NOW - timedelta(days=2))
            assert {e.id for e in remaining} == ({first, later} if status in {"failed", "unstarted"} else {later})
            if status in {"failed", "unstarted"}:
                assert await conn.fetchval("SELECT triage_ids FROM morning_briefs") == []
    run_db(check, monkeypatch)


@pytest.mark.parametrize("outcome", [PostOutcome.SENT, PostOutcome.REJECTED, PostOutcome.UNKNOWN])
def test_service_settlement_retries_refusals_and_never_repeats_consumed_events(monkeypatch, outcome):
    async def check(pool):
        ids = await events(pool)
        await configure(pool, monkeypatch)
        manager_id = await pool.fetchval(
            "INSERT INTO manager_events (manager_id, kind, origin, target_kind, channel_id, chat, dedupe_key, "
            "payload, fallback, state, reason) VALUES ('manager', 'triage', 'chat', 'dm', $1, $2, 'fallback', "
            "'{}', '[]', 'fallback', 'delivery_deferred') RETURNING id", CHANNEL, DM)
        await pool.execute("UPDATE triage_events SET category='important', manager_event_id=$2 WHERE id=$1",
                           ids[0], manager_id)
        await pool.execute(
            "INSERT INTO proactive_deliveries (dedupe_key, source, urgency, channel_id, chat, chat_kind, "
            "decision, reason, counted, local_date, digest_date, decided_at) VALUES "
            "('triage', 'triage', 'normal', $1, $2, 'direct', 'digest', 'quiet_hours', false, $3, $3, $4)",
            CHANNEL, DM, DAY, NOW)
        posts = []
        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                posts.append(text)
                return PostReceipt(outcome is PostOutcome.SENT, outcome=outcome)
        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
        [text] = posts
        assert text.count("E-") == 2 and "（重要，未能及时告诉你）" in text
        assert "推迟到这份晨报的消息" not in text
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_consumed") == 0
        consumed = await pool.fetchval("SELECT count(*) FROM morning_brief_triage")
        assert consumed == (0 if outcome is PostOutcome.REJECTED else 2)
        # Restart on the following day: rejected events remain in the original window; consumed ones do not.
        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW + timedelta(days=1)).run_once()
        assert len(posts) == (2 if outcome is PostOutcome.REJECTED else 1)
        if outcome is PostOutcome.REJECTED:
            assert posts[1].count("E-") == 2
    run_with_channel_configs(check, monkeypatch)


def test_releasing_a_retry_restores_the_refusal_and_clears_triage_ids(monkeypatch):
    async def check(pool):
        [eid] = await events(pool, 1)
        async with pool.acquire() as conn:
            assert await store.claim(conn, DAY, CHANNEL, DM, NOW, attempts_limit=3, triage_ids=[eid])
            await store.release(conn, DAY, CHANNEL, DM)
            assert await store.get(conn, DAY, CHANNEL, DM) is None
            assert await store.claim(conn, DAY, CHANNEL, DM, NOW, attempts_limit=3, triage_ids=[eid])
            await store.settle(conn, DAY, CHANNEL, DM, "failed", now=NOW)
            assert await store.claim(conn, DAY, CHANNEL, DM, NOW, attempts_limit=3, triage_ids=[eid])
            await store.release(conn, DAY, CHANNEL, DM)
            row = await conn.fetchrow("SELECT status, attempts, triage_ids FROM morning_briefs")
            assert dict(row) == {"status": "failed", "attempts": 1, "triage_ids": []}
            assert await conn.fetchval("SELECT count(*) FROM morning_brief_triage") == 0
    run_db(check, monkeypatch)


@pytest.mark.parametrize("enabled,dm", [(True, True), (False, True), (True, False)])
def test_only_the_enabled_operator_dm_gets_and_consumes_events(monkeypatch, enabled, dm):
    async def check(pool):
        ids = await events(pool, 12)
        await triage_settings.update(enabled)
        await pool.execute("UPDATE channel_configs SET enabled = true, config = $1::jsonb "
                           "WHERE channel_id IN ('channel-lark', 'channel-telegram')",
                           json.dumps({"operator_sender_id": DM}))
        await pool.execute("INSERT INTO system_settings (key, value) VALUES "
                           "('user.timezone', 'America/Los_Angeles')")
        await chat_settings.load()
        chat_settings.set_morning_brief_enabled(True)
        async def collect(**kwargs):
            return {"total": 0, "sections": []}
        monkeypatch.setattr(attention, "collect", collect)
        if not dm:
            async def no_target():
                return None
            monkeypatch.setattr(morning_brief, "operator_dm_target", no_target)
        posts = []
        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                posts.append((channel_id, text))
                return PostReceipt(True)
        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
        if enabled and dm:
            assert len(posts) == 1 and posts[0][0] == CHANNEL
            assert posts[0][1].count("E-") == 10 and "另有 2 条，见消息流页" in posts[0][1]
            assert "（含要求助手做事的话）" in posts[0][1]
            assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage") == 10
            await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
            assert len(posts) == 1
        else:
            assert posts == [] and await pool.fetchval("SELECT count(*) FROM morning_brief_triage") == 0
        assert await pool.fetchval("SELECT count(*) FROM triage_events") == len(ids)
    run_with_channel_configs(check, monkeypatch)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("settlement", ["sent", "recovery"])
def test_deferred_triage_exclusion_requires_the_switch_for_read_and_consumption(monkeypatch, enabled, settlement):
    async def check(pool):
        await triage_settings.update(enabled)
        await pool.execute(
            "INSERT INTO proactive_deliveries (dedupe_key, source, urgency, channel_id, chat, chat_kind, "
            "decision, reason, counted, local_date, digest_date, decided_at) VALUES "
            "('deferred-triage', 'triage', 'normal', $1, $2, 'direct', 'digest', 'quiet_hours', false, $3, $3, $4)",
            CHANNEL, DM, DAY, NOW)
        row_id = await pool.fetchval("SELECT id FROM proactive_deliveries")
        deferred = await store.digests(pool, channel_id=CHANNEL, chat=DM, until=NOW, dates=[DAY])
        assert [row["id"] for row in deferred] == ([] if enabled else [row_id])
        async with pool.acquire() as conn:
            assert await store.claim(conn, DAY, CHANNEL, DM, NOW, attempts_limit=3, read_ids=[row_id])
            if settlement == "recovery":
                assert await store.mark_send_started(conn, DAY, CHANNEL, DM, NOW)
                assert await store.orphans_uncertain(conn, NOW) == 1
            else:
                await store.settle(conn, DAY, CHANNEL, DM, "sent", now=NOW, read_ids=[row_id])
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_consumed") == (0 if enabled else 1)
        assert await store.digests(pool, channel_id=CHANNEL, chat=DM, until=NOW, dates=[DAY]) == []
    run_db(check, monkeypatch)


@pytest.mark.parametrize("object_sql", ["DROP TABLE morning_brief_triage",
                                       "ALTER TABLE morning_briefs DROP COLUMN triage_ids"])
def test_upgrade_repairs_each_object_even_with_a_marker(monkeypatch, object_sql):
    from looper.db import connection
    from looper.db.migrations import morning_brief_triage as migration
    async def check(pool):
        assert await pool.fetch("SELECT name FROM schema_migrations")
        assert not await pool.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations WHERE name=$1)", migration.name)
        await pool.execute(object_sql)
        await pool.execute("INSERT INTO schema_migrations (name) VALUES ($1)", migration.name)
        async with pool.acquire() as conn:
            assert await migration.pending(conn)
            assert await connection.schema_change_pending(conn)
        await connection.ensure_schema(pool)
        assert not await migration.pending(pool)
    run_db(check, monkeypatch)


@pytest.mark.parametrize("other_kind", ["digest", "peer_triage", "reminder"])
def test_only_own_progress_day_sends_nothing_and_carries_notes_to_next_nonempty_brief(monkeypatch, other_kind):
    """Option b: an empty weekday with only the operator's own progress notes sends 0 briefs, leaves the notes
    unconsumed, and carries them into the next non-empty brief without repeating them on day 3."""
    async def check(pool):
        [own_id] = await events(pool, 1, sender=DM, run_id="day1-own", now=NOW, title_prefix="Own progress")
        await configure(pool, monkeypatch, enabled=True)
        posts: list[str] = []

        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                posts.append(text)
                return PostReceipt(True)

        # (a) Day 1: only the operator's own progress note -> 0 messages, skipped, note unconsumed.
        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
        assert posts == []
        row = await pool.fetchrow("SELECT status, detail FROM morning_briefs WHERE local_date = $1", DAY)
        assert dict(row) == {"status": "skipped", "detail": "nothing to say"}
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage") == 0

        # (b) Day 2: other content arrives -> brief is sent and includes Day 1's carried own-progress note.
        day2_now = NOW + timedelta(days=1)
        day2 = day2_now.date()
        if other_kind == "digest":
            await pool.execute(
                "INSERT INTO proactive_deliveries (id, dedupe_key, source, urgency, channel_id, chat, chat_kind, "
                "decision, reason, counted, local_date, digest_date, decided_at) VALUES "
                "(9101, 'day2-digest', 'task_notice', 'normal', $1, $2, 'direct', 'digest', 'quiet_hours', "
                "false, $3, $3, $4)", CHANNEL, DM, day2, day2_now)
        elif other_kind == "peer_triage":
            await events(pool, 1, sender="ou_alice", run_id="day2-peer", now=day2_now, title_prefix="Peer event")
        else:
            from looper.db import reminders as reminder_store
            await reminder_store.create(
                text="Day 2 reminder", due_at=day2_now + timedelta(hours=2), timezone="America/Los_Angeles",
                channel_id=CHANNEL, chat=DM, created_channel="lark", created_message_id=None, db=pool)

        await morning_brief.MorningBriefService(Channel(), clock=lambda: day2_now).run_once()
        assert len(posts) == 1
        assert f"E-{own_id} Own progress 0" in posts[0]
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage WHERE event_id = $1", own_id) == 1

        # Day 3: nothing new -> carried note is already consumed, so 0 new messages.
        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW + timedelta(days=2)).run_once()
        assert len(posts) == 1
    run_with_channel_configs(check, monkeypatch)


def test_day_with_other_content_and_own_progress_sends_both_unchanged(monkeypatch):
    """(c) A day that already has other content sends its brief with the operator's own progress notes included."""
    async def check(pool):
        [own_id] = await events(pool, 1, sender=DM, run_id="same-day-own", now=NOW, title_prefix="Own progress")
        await configure(pool, monkeypatch, enabled=True)
        await baseline_digest(pool)
        posts: list[str] = []

        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                posts.append(text)
                return PostReceipt(True)

        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
        assert len(posts) == 1
        assert "推迟到这份晨报的消息" in posts[0]
        assert f"E-{own_id} Own progress 0" in posts[0]
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage WHERE event_id = $1", own_id) == 1
    run_with_channel_configs(check, monkeypatch)


def test_only_own_progress_over_limit_sends_nothing_while_older_peer_event_sends(monkeypatch):
    """Beyond the 10-event brief cap: 11 own-only notes still send 0; 10 own + 1 older peer event sends 1."""
    async def check(pool):
        await events(pool, 11, sender=DM, run_id="many-own", now=NOW + timedelta(minutes=1), title_prefix="Own note")
        await configure(pool, monkeypatch, enabled=True)
        posts: list[str] = []

        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                posts.append(text)
                return PostReceipt(True)

        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
        assert posts == []
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage") == 0

        # Day 2 adds one older peer event behind the 11 newer own notes -> non-empty brief must send.
        await events(pool, 1, sender="ou_alice", run_id="older-peer", now=NOW, title_prefix="Older peer")
        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW + timedelta(days=1)).run_once()
        assert len(posts) == 1
        assert "另有 2 条，见消息流页" in posts[0]
    run_with_channel_configs(check, monkeypatch)


def test_second_render_after_rule_digest_filter_refuses_sending_only_own_progress(monkeypatch):
    """Negative entry point: when the pre-post filter removes the last deferred rule digest and only operator-own
    progress notes remain, the second render returns None and releases the claim without posting."""
    async def check(pool):
        [own_id] = await events(pool, 1, sender=DM, run_id="filtered-own", now=NOW, title_prefix="Own progress")
        await configure(pool, monkeypatch, enabled=True)
        await pool.execute(
            "INSERT INTO proactive_deliveries (id, dedupe_key, source, urgency, channel_id, chat, chat_kind, "
            "decision, reason, counted, local_date, digest_date, decided_at, source_ref) VALUES "
            "(9201, 'rule-ref', 'intent', 'normal', $1, $2, 'direct', 'digest', 'quiet_hours', "
            "false, $3, $3, $4, '99999')", CHANNEL, DM, DAY, NOW)

        async def drop_all(conn, rows, *, channel_id, chat):
            return []

        monkeypatch.setattr(store, "filter_rule_digests", drop_all)
        posts: list[str] = []

        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                posts.append(text)
                return PostReceipt(True)

        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
        assert posts == []
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage WHERE event_id = $1", own_id) == 0
        assert await store.get(pool, DAY, CHANNEL, DM) is None
    run_with_channel_configs(check, monkeypatch)


def test_carry_window_bounds_own_progress_to_last_seven_local_days(monkeypatch):
    """Nine consecutive own-only weekdays then a day with other content: only notes from the last 7 local days
    (starting at day - 6 local midnight) are shown and consumed; older notes never widen the window."""
    async def check(pool):
        await configure(pool, monkeypatch, enabled=True)
        seen_starts: list[datetime] = []
        orig_for_brief = triage_events.for_brief

        async def spy_for_brief(conn, *, dates_start, limit=10):
            seen_starts.append(dates_start)
            return await orig_for_brief(conn, dates_start=dates_start, limit=limit)

        monkeypatch.setattr(triage_events, "for_brief", spy_for_brief)
        posts: list[str] = []

        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                posts.append(text)
                return PostReceipt(True)

        # Nine consecutive own-only weekdays starting Monday 2026-11-23:
        # 11-23..11-27 (5 days) and 11-30..12-03 (4 days).
        own_weekdays = [NOW + timedelta(days=offset) for offset in (0, 1, 2, 3, 4, 7, 8, 9, 10)]
        own_ids: list[tuple[datetime, int]] = []
        for idx, when in enumerate(own_weekdays):
            [eid] = await events(pool, 1, sender=DM, run_id=f"own-wd-{idx}", now=when,
                                 title_prefix=f"Own day {idx}")
            own_ids.append((when, eid))
            await morning_brief.MorningBriefService(Channel(), clock=lambda w=when: w).run_once()
        assert posts == []
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage") == 0

        # Day 10 (Friday 2026-12-04): other content arrives -> brief sends.
        # 7 local days ending 2026-12-04 start at 2026-11-28 00:00 in America/Los_Angeles.
        day10_now = NOW + timedelta(days=11)
        day10 = day10_now.date()
        expected_start = datetime.combine(day10 - timedelta(days=6), time.min, tzinfo=ZONE)
        await pool.execute(
            "INSERT INTO proactive_deliveries (id, dedupe_key, source, urgency, channel_id, chat, chat_kind, "
            "decision, reason, counted, local_date, digest_date, decided_at) VALUES "
            "(9301, 'day10-digest', 'task_notice', 'normal', $1, $2, 'direct', 'digest', 'quiet_hours', "
            "false, $3, $3, $4)", CHANNEL, DM, day10, day10_now)
        await morning_brief.MorningBriefService(Channel(), clock=lambda: day10_now).run_once()

        assert len(posts) == 1
        assert seen_starts[-1] == expected_start
        expected_kept = [eid for when, eid in own_ids if when >= expected_start]
        expected_dropped = [eid for when, eid in own_ids if when < expected_start]
        assert len(expected_kept) == 4 and len(expected_dropped) == 5
        for eid in expected_kept:
            assert f"E-{eid} " in posts[0]
        for eid in expected_dropped:
            assert f"E-{eid} " not in posts[0]
        assert "另有" not in posts[0]
        consumed = {row["event_id"] for row in await pool.fetch("SELECT event_id FROM morning_brief_triage")}
        assert consumed == set(expected_kept)

    run_with_channel_configs(check, monkeypatch)


def test_carry_window_exact_midnight_boundary_in_operator_timezone(monkeypatch):
    """Exactly at the 7-local-day bound in the operator's timezone: day - 6 at local 00:00:00 is included,
    day - 7 at local 23:59:59 is excluded (even though both share the same UTC date)."""
    async def check(pool):
        await configure(pool, monkeypatch, enabled=True)
        seen_starts: list[datetime] = []
        orig_for_brief = triage_events.for_brief

        async def spy_for_brief(conn, *, dates_start, limit=10):
            seen_starts.append(dates_start)
            return await orig_for_brief(conn, dates_start=dates_start, limit=limit)

        monkeypatch.setattr(triage_events, "for_brief", spy_for_brief)
        posts: list[str] = []

        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                posts.append(text)
                return PostReceipt(True)

        # Establish an older first_attempt_date (Monday 2026-11-23) via an own-only day.
        await events(pool, 1, sender=DM, run_id="origin-own", now=NOW, title_prefix="Origin own")
        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
        assert posts == []

        # Target brief day: Friday 2026-12-04. day - 6 = 2026-11-28, day - 7 = 2026-11-27.
        day10_now = NOW + timedelta(days=11)
        day10 = day10_now.date()
        bound_start = datetime.combine(day10 - timedelta(days=6), time.min, tzinfo=ZONE)
        just_before = datetime.combine(day10 - timedelta(days=7), time(23, 59, 59), tzinfo=ZONE)
        [outside_id] = await events(pool, 1, sender=DM, run_id="just-before", now=just_before,
                                    title_prefix="Outside bound")
        [at_bound_id] = await events(pool, 1, sender=DM, run_id="at-bound", now=bound_start,
                                     title_prefix="At bound")
        await pool.execute(
            "INSERT INTO proactive_deliveries (id, dedupe_key, source, urgency, channel_id, chat, chat_kind, "
            "decision, reason, counted, local_date, digest_date, decided_at) VALUES "
            "(9302, 'bound-digest', 'task_notice', 'normal', $1, $2, 'direct', 'digest', 'quiet_hours', "
            "false, $3, $3, $4)", CHANNEL, DM, day10, day10_now)

        await morning_brief.MorningBriefService(Channel(), clock=lambda: day10_now).run_once()
        assert len(posts) == 1
        assert seen_starts[-1] == bound_start
        assert f"E-{at_bound_id} At bound 0" in posts[0]
        assert f"E-{outside_id} " not in posts[0]
        assert "Outside bound" not in posts[0]
        assert "Origin own" not in posts[0]
        assert "另有" not in posts[0]
        consumed = {row["event_id"] for row in await pool.fetch("SELECT event_id FROM morning_brief_triage")}
        assert consumed == {at_bound_id}

    run_with_channel_configs(check, monkeypatch)


@pytest.mark.parametrize(("task_variant", "heading"), [
    ("anomalies", "异常"),
    ("ended_tasks", "昨天结束的任务"),
    ("anomalies_overflow", "异常"),
    ("ended_overflow", "昨天结束的任务"),
])
@pytest.mark.parametrize("render_path", ["first_render", "pre_delivery_rerender"])
@pytest.mark.parametrize("outcome", [PostOutcome.SENT, PostOutcome.UNKNOWN])
def test_task_section_only_brief_includes_own_triage_and_never_settles_unshown_ids(
        monkeypatch, task_variant, heading, render_path, outcome):
    """When a task section (including an overflow-only section) is the only other content — on the first render or
    after pre-delivery rule-digest filtering — operator-own triage notes render before it and only shown ids settle."""
    async def check(pool):
        [own_id] = await events(pool, 1, sender=DM, run_id="task-only-own", now=NOW, title_prefix="Own progress")
        await configure(pool, monkeypatch, enabled=True)
        monkeypatch.setattr(chat_settings, "_morning_brief_task_sections", True)
        yesterday = NOW - timedelta(days=1)
        if task_variant == "anomalies":
            await pool.execute(
                "INSERT INTO tasks (id, project_id, requirement, status, title, error, attempt_ended_at) "
                "VALUES ('task-bad', 'p', 'r', 'failed', 'Failed task', 'boom', $1)", yesterday)
        elif task_variant == "ended_tasks":
            await pool.execute(
                "INSERT INTO tasks (id, project_id, requirement, status, title, result_summary, "
                "attempt_ended_at, completed_at) "
                "VALUES ('task-good', 'p', 'r', 'completed', 'Done task', 'All done.', $1, $1)", yesterday)
        else:
            overflow = (morning_brief.TaskSections(anomalies_more=2) if task_variant == "anomalies_overflow"
                        else morning_brief.TaskSections(ended_more=2))

            async def read_overflow(**kwargs):
                return overflow

            monkeypatch.setattr(morning_brief, "read_task_sections", read_overflow)

        if render_path == "pre_delivery_rerender":
            await pool.execute(
                "INSERT INTO proactive_deliveries (id, dedupe_key, source, urgency, channel_id, chat, chat_kind, "
                "decision, reason, counted, local_date, digest_date, decided_at, source_ref) VALUES "
                "(9250, 'rule-ref', 'intent', 'normal', $1, $2, 'direct', 'digest', 'quiet_hours', "
                "false, $3, $3, $4, '99999')", CHANNEL, DM, DAY, NOW)

            async def drop_all(conn, rows, *, channel_id, chat):
                return []

            monkeypatch.setattr(store, "filter_rule_digests", drop_all)

        posts: list[str] = []

        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                posts.append(text)
                return PostReceipt(outcome is PostOutcome.SENT, outcome=outcome)

        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
        assert len(posts) == 1
        sent = posts[0]
        settled = {row["event_id"] for row in await pool.fetch("SELECT event_id FROM morning_brief_triage")}
        shown = {eid for eid in (own_id,) if f"E-{eid} " in sent}
        assert settled <= shown, f"settled unshown triage ids {settled - shown} not in brief:\n{sent}"
        assert f"E-{own_id} Own progress 0" in sent
        assert sent.index("进摘要的事件") < sent.index(f"{heading}\n")
        assert settled == {own_id}

    run_with_channel_configs(check, monkeypatch)


@pytest.mark.parametrize("render_path", ["first_render", "pre_delivery_rerender"])
def test_empty_task_sections_still_suppress_own_only_brief_and_consume_nothing(monkeypatch, render_path):
    """With task sections enabled but empty, operator-own triage still sends nothing and settles nothing."""
    async def check(pool):
        [own_id] = await events(pool, 1, sender=DM, run_id="empty-task-own", now=NOW, title_prefix="Own progress")
        await configure(pool, monkeypatch, enabled=True)
        monkeypatch.setattr(chat_settings, "_morning_brief_task_sections", True)
        if render_path == "pre_delivery_rerender":
            await pool.execute(
                "INSERT INTO proactive_deliveries (id, dedupe_key, source, urgency, channel_id, chat, chat_kind, "
                "decision, reason, counted, local_date, digest_date, decided_at, source_ref) VALUES "
                "(9251, 'rule-ref', 'intent', 'normal', $1, $2, 'direct', 'digest', 'quiet_hours', "
                "false, $3, $3, $4, '99999')", CHANNEL, DM, DAY, NOW)

            async def drop_all(conn, rows, *, channel_id, chat):
                return []

            monkeypatch.setattr(store, "filter_rule_digests", drop_all)

        posts: list[str] = []

        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                posts.append(text)
                return PostReceipt(True)

        await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
        assert posts == []
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage WHERE event_id = $1", own_id) == 0

    run_with_channel_configs(check, monkeypatch)


@pytest.mark.parametrize("render_path", ["first_render", "pre_delivery_rerender"])
@pytest.mark.parametrize("settlement", ["sent", "uncertain", "recovery"])
def test_unrendered_triage_ids_are_never_claimed_or_settled(monkeypatch, render_path, settlement):
    """Even when a brief renders non-empty text without triage, claim, re-render update, settlement (sent and
    uncertain), and crash recovery must never consume triage ids that were absent from the rendered brief."""
    async def check(pool):
        [own_id] = await events(pool, 1, sender=DM, run_id="unrendered-own", now=NOW, title_prefix="Own progress")
        await configure(pool, monkeypatch, enabled=True)
        if render_path == "pre_delivery_rerender":
            await pool.execute(
                "INSERT INTO proactive_deliveries (id, dedupe_key, source, urgency, channel_id, chat, chat_kind, "
                "decision, reason, counted, local_date, digest_date, decided_at, source_ref) VALUES "
                "(9252, 'rule-ref', 'intent', 'normal', $1, $2, 'direct', 'digest', 'quiet_hours', "
                "false, $3, $3, $4, '99999')", CHANNEL, DM, DAY, NOW)

            async def drop_all(conn, rows, *, channel_id, chat):
                return []

            monkeypatch.setattr(store, "filter_rule_digests", drop_all)

        orig_render = morning_brief._render_brief
        calls = 0

        def render_without_triage(**kwargs):
            nonlocal calls
            calls += 1
            if render_path == "pre_delivery_rerender" and calls == 1:
                return orig_render(**kwargs)
            return morning_brief._RenderedBrief("晨报 · 11-23（周一）\n\n异常\n- synthetic", ())

        monkeypatch.setattr(morning_brief, "_render_brief", render_without_triage)

        class _CrashAfterStart(BaseException):
            pass

        class Channel:
            async def post(self, channel_id, target, text, **kwargs):
                if settlement == "recovery":
                    raise _CrashAfterStart()
                outcome = PostOutcome.SENT if settlement == "sent" else PostOutcome.UNKNOWN
                return PostReceipt(outcome is PostOutcome.SENT, outcome=outcome)

        if settlement == "recovery":
            with pytest.raises(_CrashAfterStart):
                await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()
            async with pool.acquire() as conn:
                assert await store.orphans_uncertain(conn, NOW) == 1
        else:
            await morning_brief.MorningBriefService(Channel(), clock=lambda: NOW).run_once()

        assert await pool.fetchval("SELECT triage_ids FROM morning_briefs WHERE local_date = $1", DAY) == []
        assert await pool.fetchval("SELECT count(*) FROM morning_brief_triage WHERE event_id = $1", own_id) == 0

    run_with_channel_configs(check, monkeypatch)
