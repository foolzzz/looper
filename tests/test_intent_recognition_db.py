"""One-off recognition on disposable PostgreSQL, with synthetic messages and a scripted processor."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from looper.agents import extraction, intent_push, intent_recognition, processor, subscriptions
from looper.agents.channels.base import PostOutcome, PostReceipt
from looper.agents.serve import seed_role_configs
from looper.db import connection
from looper.db import intents as db_intents, schedules as db_schedules, subscriptions as db_subs
from looper.db.migrations import intent_recognitions as migration
from tests.db_support import DSN, run_db
from tests.leads_support import intent
from tests.subscription_support import DM, SOURCE, add, chat, processor_says, source

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
NOW = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
SINCE = NOW - timedelta(days=7)
REPLY = json.dumps({"intents": [{"type": "bug_triage", "title": "Synthetic upload bug",
    "summary": "Synthetic problem report", "confidence": "high", "sources": ["m1"]}]})


async def configured(pool):
    await source(pool)
    await chat(pool, "g", name="Synthetic group")
    await pool.execute("INSERT INTO projects(id,name) VALUES('p','Synthetic project')")
    await pool.execute("INSERT INTO system_settings(key,value) VALUES('intents.enabled','true'),"
                       "('intents.on_request.enabled','true')")
    await pool.execute("INSERT INTO schedules(id,project_id,name,cron,timezone,requirement,kind,run_budget_usd,"
                       "run_timeout_mode,run_timeout_seconds) VALUES('s','p','Synthetic intents','*/10 * * * *',"
                       "'UTC',$1,'subscription',0.3,'seconds',20)", extraction.INTENTS_INSTRUCTIONS)
    await db_subs.create(pool, "s", subscriptions.preset("intents", source_id=SOURCE, zone_name="UTC")["subscription"])
    row = await db_schedules.get_schedule("s")
    await db_subs.update(pool, "s", {"target_confirmed_at": NOW,
                                    "target_confirmed_version": await subscriptions.config_version(row)})
    return await db_schedules.get_schedule("s")


async def many(pool, count, *, same_time=False):
    await pool.execute("INSERT INTO source_events(source_id,external_id,chat_id,sender_id,sender_kind,sent_at,"
        "msg_type,mentions_me,text,body_bytes,origin) SELECT $1,'synthetic-' || n,'g','ou_synthetic','user',"
        "$3::timestamptz + CASE WHEN $4 THEN interval '0 seconds' ELSE n * interval '1 second' END,"
        "'text',false,'Synthetic request ' || n,1,'live' FROM generate_series(1,$2::integer) n", SOURCE, count,
        NOW - timedelta(hours=2), same_time)
    await pool.execute("UPDATE event_sources SET committed_seq=(SELECT max(seq) FROM source_events) WHERE id=$1", SOURCE)


async def finished(service, pool):
    # Join the actual background work, including result delivery, instead of assuming a green start is completion.
    await asyncio.wait_for(asyncio.gather(*tuple(service._tasks)), timeout=15)
    return dict(await pool.fetchrow("SELECT * FROM intent_recognitions ORDER BY id DESC LIMIT 1"))


def test_recognize_once_reads_only_the_range_and_moves_nothing(monkeypatch, tmp_path):
    fake = processor_says(monkeypatch, REPLY)
    async def check(pool):
        await configured(pool)
        await pool.execute("INSERT INTO intent_group_reads(source_id,chat_id,added_at,read_from) VALUES($1,'g',$2,$2)",
                           SOURCE, NOW - timedelta(hours=1))
        before = dict(await pool.fetchrow("SELECT * FROM intent_group_reads"))
        cursor = await pool.fetchval("SELECT cursor_seq FROM subscriptions WHERE schedule_id='s'")
        await add(pool, "Outside earlier context", chat_id="g", sent_at=SINCE - timedelta(seconds=1))
        live = await add(pool, "Live request before followed start", chat_id="g", sent_at=SINCE)
        history = await add(pool, "History request", chat_id="g", sent_at=SINCE + timedelta(minutes=1), origin="history")
        await add(pool, "Imported forbidden", chat_id="g", sent_at=SINCE + timedelta(minutes=2), origin="import")
        await add(pool, "Bot forbidden", chat_id="g", sent_at=SINCE + timedelta(minutes=3), sender_kind="app")
        await add(pool, "Other sender forbidden", chat_id="g", sent_at=SINCE + timedelta(minutes=4), sender_kind="other")
        await add(pool, "Outside upper boundary", chat_id="g", sent_at=NOW)
        await add(pool, "Another group forbidden", chat_id="h", sent_at=SINCE + timedelta(minutes=5))
        service = intent_recognition.IntentRecognitions(SimpleNamespace(), runtime_root=tmp_path,
                                                        claude_bin="unused", clock=lambda: NOW)
        await service.start()
        try:
            preview = await intent_recognition.preview(source_id=SOURCE, chat_id="g", db=pool, now=NOW)
            assert preview["events"] == 2 and preview["truncated"] is None
            assert datetime.fromisoformat(preview["range_from"]) == SINCE
            await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            record = await finished(service, pool)
            assert record["state"] == "done" and record["events_read"] == 2
            stored = await pool.fetchrow("SELECT * FROM intents")
            assert stored["via"] == "on_request" and stored["recognition_id"] == record["id"]
            assert stored["schedule_id"] == "s" and stored["run_id"] is None
            assert [r["event_seq"] for r in await pool.fetch("SELECT event_seq FROM intent_sources")] == [live]
            assert "Live request before followed start" in fake.calls[0]["input_text"]
            assert "History request" in fake.calls[0]["input_text"]
            assert all(text not in fake.calls[0]["input_text"] for text in (
                "Outside earlier context", "Imported forbidden", "Bot forbidden", "Other sender forbidden",
                "Outside upper boundary", "Another group forbidden"))
            assert extraction.GROUP_REQUESTS_NOTE in fake.calls[0]["instructions"]
            assert dict(await pool.fetchrow("SELECT * FROM intent_group_reads")) == before
            assert await pool.fetchval("SELECT cursor_seq FROM subscriptions WHERE schedule_id='s'") == cursor
            assert await pool.fetchval("SELECT count(*) FROM intent_group_read_days") == 0
            # Force a usable private push target, then prove the normal sender still sends a control intent.
            async def target(_):
                return "channel-lark", DM
            monkeypatch.setattr(intent_push, "target_for", target)
            posts = []
            async def post(channel, target, text, **kwargs):
                posts.append(text)
                return PostReceipt(PostOutcome.SENT, ("om_synthetic",))
            sender = intent_push.IntentPushService(SimpleNamespace(post=post), clock=lambda: NOW)
            await sender.run_once()
            assert await pool.fetchval("SELECT count(*) FROM intent_posts") == 0 and posts == []
            await intent(pool, [history], schedule_id="s", created_at=NOW)
            await sender.run_once()
            assert await pool.fetchval("SELECT count(*) FROM intent_posts") == 1 and len(posts) == 1
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


@pytest.mark.parametrize("speaker", ["operator", "mentions_me", "third_person"])
@pytest.mark.parametrize("rules_on", [False, True])
def test_recognize_once_uses_current_group_contract_for_every_human_sender(monkeypatch, tmp_path, speaker, rules_on):
    fake = processor_says(monkeypatch, json.dumps({"intents": [
        {"type": key, "title": key, "summary": "Synthetic request", "confidence": "high", "sources": [f"m{n}"]}
        for n, key in enumerate(("dev_task", "bug_triage", "alert_triage", "mr_review"), 1)]}))

    async def check(pool):
        schedule = await configured(pool)
        if rules_on:
            await pool.execute("INSERT INTO system_settings(key,value) VALUES('intents.rules.enabled','true')")
        fields = {"sender": DM} if speaker == "operator" else {"mentions_me": speaker == "mentions_me"}
        seqs = [await add(pool, text, chat_id="g", sent_at=SINCE + timedelta(minutes=n), **fields)
                for n, text in enumerate(("Morgan, please change the login copy. Morgan: accepted.",
                                          "Morgan, the upload is broken. Morgan: I will fix it.",
                                          "Synthetic alert control", "Please review the synthetic MR"), 1)]
        service = intent_recognition.IntentRecognitions(SimpleNamespace(), runtime_root=tmp_path,
                                                        claude_bin="unused", clock=lambda: NOW)
        await service.start()
        try:
            await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            record = await finished(service, pool)
            assert record["state"] == "done" and record["events_read"] == 4
            assert len(fake.calls) == 1
            assert fake.calls[0]["instructions"] == extraction.instructions(
                "intents", schedule["requirement"], await extraction.intent_types(pool, rules_on=False), group=True, rules=False)
            assert fake.calls[0]["contract"] == extraction.INTENTS_CONTRACT
            assert "mr_review" not in fake.calls[0]["instructions"]
            assert extraction.MR_REQUESTS_NOTE not in fake.calls[0]["instructions"]
            assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
            assert await pool.fetchval("SELECT count(*) FROM intent_posts") == 0
            assert extraction.GROUP_LABEL in fake.calls[0]["input_text"]
            assert [(r["type_key"], r["via"]) for r in await pool.fetch(
                "SELECT type_key,via FROM intents ORDER BY id")] == [
                    ("dev_task", "on_request"), ("bug_triage", "on_request")]
            assert [r["event_seq"] for r in await pool.fetch(
                "SELECT event_seq FROM intent_sources ORDER BY event_seq")] == seqs[:2]
            assert json.loads(record["counts"])["dropped"] == {"group_type": 1, "unknown_type": 1}
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


@pytest.mark.parametrize("guard", ["context_seqs", "read_from"])
def test_recognize_once_range_guards_work_independently(monkeypatch, tmp_path, guard):
    fake = processor_says(monkeypatch, "NONE")
    batch = extraction.batch

    async def with_one_guard(conn, kind, sub, picked, **kwargs):
        # Leave the real batch renderer in place, disabling only the companion guard.
        if guard == "context_seqs":
            picked = {**picked, "rows": [{**row, "read_from": SINCE - timedelta(days=1)}
                                        for row in picked["rows"]]}
        else:
            kwargs.pop("context_seqs", None)
        return await batch(conn, kind, sub, picked, **kwargs)

    monkeypatch.setattr(extraction, "batch", with_one_guard)

    async def check(pool):
        await configured(pool)
        parent = await add(pool, "Outside parent", chat_id="g", sent_at=SINCE - timedelta(hours=1))
        await add(pool, "Outside preceding context", chat_id="g", sent_at=SINCE - timedelta(seconds=1))
        selected = await add(pool, "Selected request", chat_id="g", sent_at=SINCE)
        await pool.execute("UPDATE source_events SET parent_id=(SELECT external_id FROM source_events WHERE seq=$1) "
                           "WHERE seq=$2", parent, selected)
        service = intent_recognition.IntentRecognitions(SimpleNamespace(), runtime_root=tmp_path,
                                                        claude_bin="unused", clock=lambda: NOW)
        await service.start()
        try:
            await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            record = await finished(service, pool)
            assert record["state"] == "done" and record["events_read"] == 1
            text = fake.calls[0]["input_text"]
            assert "Selected request" in text
            assert "Outside parent" not in text and "Outside preceding context" not in text
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


@pytest.mark.parametrize("same_time", [False, True])
def test_recognize_once_caps_at_the_latest_two_thousand_messages(monkeypatch, tmp_path, same_time):
    fake = processor_says(monkeypatch, "NONE")
    async def check(pool):
        await configured(pool)
        await many(pool, 2001, same_time=same_time)
        service = intent_recognition.IntentRecognitions(SimpleNamespace(), runtime_root=tmp_path,
                                                        claude_bin="unused", clock=lambda: NOW)
        await service.start()
        try:
            preview = await intent_recognition.preview(source_id=SOURCE, chat_id="g", db=pool, now=NOW)
            assert preview["events"] == 2001 and preview["truncated"] == "messages"
            assert max(preview["estimate_usd"]) <= 1
            await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            record = await finished(service, pool)
            assert record["state"] == "done" and record["events_read"] == 2000
            assert record["truncated"] == "messages" and len(fake.calls) == 4
            text = "\n".join(call["input_text"] for call in fake.calls)
            assert "Synthetic request 2001" in text
            assert not any(line.endswith("Synthetic request 1") for line in text.splitlines())
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


def test_recognize_once_stops_at_the_remaining_budget(monkeypatch, tmp_path):
    fake = processor_says(monkeypatch, REPLY)
    fake.cost = 0.6
    async def check(pool):
        await configured(pool)
        await many(pool, 1500)
        service = intent_recognition.IntentRecognitions(SimpleNamespace(), runtime_root=tmp_path,
                                                        claude_bin="unused", clock=lambda: NOW)
        await service.start()
        try:
            await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            record = await finished(service, pool)
            assert record["state"] == "done" and record["truncated"] == "budget"
            assert record["events_read"] == 1000 and len(fake.calls) == 2
            assert [round(call["budget_usd"], 4) for call in fake.calls] == [1.0, 0.4]
            assert await pool.fetchval("SELECT count(*) FROM intents WHERE recognition_id=$1", record["id"]) == 2
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


@pytest.mark.parametrize("reason", ["long_range", "future", "reversed", "unconfirmed", "intents_off", "recognition_off"])
def test_recognize_once_refuses_invalid_or_unconfirmed_requests(monkeypatch, reason):
    async def check(pool):
        await configured(pool)
        values = {"source_id": SOURCE, "chat_id": "g", "db": pool, "now": NOW}
        if reason == "long_range":
            values["since"] = NOW - timedelta(days=31)
        elif reason == "future":
            values["until"] = NOW + timedelta(seconds=1)
        elif reason == "reversed":
            values.update(since=NOW, until=SINCE)
        elif reason == "unconfirmed":
            await pool.execute("UPDATE subscriptions SET target_confirmed_version=NULL")
        else:
            key = "intents.enabled" if reason == "intents_off" else "intents.on_request.enabled"
            await pool.execute("UPDATE system_settings SET value='false' WHERE key=$1", key)
        with pytest.raises((ValueError, db_intents.IntentRefused)):
            await intent_recognition.preview(**values)
        assert await pool.fetchval("SELECT count(*) FROM intent_recognitions") == 0
    run_db(check, monkeypatch, setup=seed_role_configs)


@pytest.mark.parametrize("repair_index", [False, True])
def test_recognize_once_refuses_overlap_and_marks_interrupted_work_failed(monkeypatch, tmp_path, repair_index):
    fake = processor_says(monkeypatch, REPLY)
    entered, release = asyncio.Event(), asyncio.Event()
    async def during():
        entered.set()
        await release.wait()
    fake.during = during
    async def check(pool):
        await configured(pool)
        if repair_index:
            await pool.execute("INSERT INTO schema_migrations(name) VALUES('intent_recognitions') "
                               "ON CONFLICT DO NOTHING")
            assert not await migration.pending(pool)
            await pool.execute("DROP INDEX idx_intent_recognitions_running")
            assert await pool.fetchval("SELECT EXISTS (SELECT 1 FROM schema_migrations "
                                      "WHERE name='intent_recognitions')")
            assert await migration.pending(pool)
            await connection.ensure_schema(pool)
            assert not await migration.pending(pool)
        await add(pool, "Synthetic request", chat_id="g", sent_at=NOW - timedelta(hours=1))
        service = intent_recognition.IntentRecognitions(SimpleNamespace(), runtime_root=tmp_path,
                                                        claude_bin="unused", clock=lambda: NOW)
        await service.start()
        try:
            await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            await asyncio.wait_for(entered.wait(), timeout=5)
            with pytest.raises(db_intents.IntentRefused, match="already running"):
                await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            await service.stop()
            row = await pool.fetchrow("SELECT * FROM intent_recognitions")
            assert row["state"] == "failed" and row["finished_at"] is not None
            # Simulate a persisted running record after a process crash and recover it on startup.
            await pool.execute("UPDATE intent_recognitions SET state='running',finished_at=NULL,error=NULL")
            await service.start()
            row = await pool.fetchrow("SELECT * FROM intent_recognitions")
            assert row["state"] == "failed" and "restart" in row["error"]
        finally:
            release.set()
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


@pytest.mark.parametrize("requested_via,reply", [("manager", ("channel-lark", DM)), ("dashboard", None)])
def test_recognize_once_posts_one_result_message_to_the_asking_dm(monkeypatch, tmp_path, requested_via, reply):
    processor_says(monkeypatch, REPLY)
    async def check(pool):
        await configured(pool)
        await add(pool, "Synthetic request", chat_id="g", sent_at=NOW - timedelta(hours=1))
        sent = []
        async def post(channel, target, text, **kwargs):
            sent.append((channel, target, text))
            return PostReceipt(PostOutcome.SENT, ("om_synthetic_result",))
        service = intent_recognition.IntentRecognitions(SimpleNamespace(post=post), runtime_root=tmp_path,
                                                        claude_bin="unused", clock=lambda: NOW)
        await service.start()
        try:
            await service.begin(source_id=SOURCE, chat_id="g", requested_via=requested_via, reply=reply)
            record = await finished(service, pool)
            iid = await pool.fetchval("SELECT id FROM intents WHERE recognition_id=$1", record["id"])
            assert record["state"] == "done" and iid is not None
            assert len(sent) == (1 if reply else 0)
            if reply:
                channel, target, text = sent[0]
                assert channel == reply[0] and target.id == reply[1]
                assert f"R-{record['id']}" in text and f"I-{iid:04}" in text
                assert "Synthetic upload bug" in text and "识别完成" in text
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


@pytest.mark.parametrize("failure", ["runtime", "blocked", "invalid_reply"])
def test_recognize_once_keeps_committed_windows_when_a_later_window_fails(monkeypatch, tmp_path, failure):
    fake = processor_says(monkeypatch, REPLY)
    later = ((None, processor.ProcessorFailure.FAILED) if failure == "runtime" else
             (None, processor.ProcessorFailure.BLOCKED) if failure == "blocked" else ("unreadable", None))
    fake.outcomes = [(REPLY, None), later, later]
    async def check(pool):
        await configured(pool)
        await many(pool, 1001)
        service = intent_recognition.IntentRecognitions(SimpleNamespace(), runtime_root=tmp_path,
                                                        claude_bin="unused", clock=lambda: NOW)
        await service.start()
        try:
            await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            record = await finished(service, pool)
            assert record["state"] == "failed" and record["error"] and record["finished_at"] is not None
            assert record["events_read"] == 500
            assert await pool.fetchval("SELECT count(*) FROM intents WHERE recognition_id=$1", record["id"]) == 1
            assert await pool.fetchval("SELECT cursor_seq FROM subscriptions WHERE schedule_id='s'") == 0
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


def test_recognize_once_records_spend_but_stores_nothing_when_disabled_during_a_call(monkeypatch, tmp_path):
    fake = processor_says(monkeypatch, REPLY)
    async def check(pool):
        await configured(pool)
        await add(pool, "Synthetic request", chat_id="g", sent_at=NOW - timedelta(hours=1))
        async def disable():
            await pool.execute("UPDATE system_settings SET value='false' WHERE key='intents.on_request.enabled'")
        fake.during = disable
        service = intent_recognition.IntentRecognitions(SimpleNamespace(), runtime_root=tmp_path,
                                                        claude_bin="unused", clock=lambda: NOW)
        await service.start()
        try:
            await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            record = await finished(service, pool)
            assert record["state"] == "failed" and record["events_read"] == 0
            assert record["cost_usd"] == fake.cost
            assert await pool.fetchval("SELECT count(*) FROM intents") == 0
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


async def booked(pool, cost, *, at, state="done"):
    """A recognition row of this chat that started at ``at`` and cost ``cost``."""
    await pool.execute(
        "INSERT INTO intent_recognitions(source_id,chat_id,range_from,range_to,requested_via,state,events_in_range,"
        "cost_usd,created_at,finished_at) VALUES($1,'g',$2,$3,'dashboard',$4,1,$5,$6,$7)", SOURCE,
        at - timedelta(hours=2), at - timedelta(hours=1), state, cost, at, None if state == "running" else at)


def cap_service(tmp_path):
    return intent_recognition.IntentRecognitions(SimpleNamespace(), runtime_root=tmp_path, claude_bin="unused",
                                                 clock=lambda: NOW)


def test_the_daily_cap_refuses_a_run_that_could_pass_it_and_admits_one_that_cannot(monkeypatch, tmp_path):
    fake = processor_says(monkeypatch, REPLY)
    async def check(pool):
        await configured(pool)
        await many(pool, 3)
        await booked(pool, 4.5, at=NOW - timedelta(hours=3))  # default cap 5: 4.5 spent plus the $1 ceiling is over
        service = cap_service(tmp_path)
        await service.start()
        try:
            with pytest.raises(db_intents.IntentRefused, match="daily cap") as refused:
                await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            assert refused.value.code == "conflict" and fake.calls == []
            assert await pool.fetchval("SELECT count(*) FROM intent_recognitions") == 1
            await pool.execute("UPDATE intent_recognitions SET cost_usd=3.9")  # 3.9 + 1 fits
            await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
            assert (await finished(service, pool))["state"] == "done" and len(fake.calls) == 1
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


def test_the_daily_cap_counts_only_the_last_24_hours_and_reserves_a_running_run(monkeypatch, tmp_path):
    processor_says(monkeypatch, REPLY)
    async def check(pool):
        await configured(pool)
        await booked(pool, 4.9, at=NOW - timedelta(hours=25))  # outside the window: not counted
        assert await intent_recognition.spent_in_window(pool, NOW) == 0
        await booked(pool, 0.1, at=NOW - timedelta(hours=1), state="running")  # counted at its $1 ceiling
        assert await intent_recognition.spent_in_window(pool, NOW) == 1.0
        await pool.execute("INSERT INTO system_settings(key,value) VALUES('intents.on_request.daily_cap_usd','1.5')")
        service = cap_service(tmp_path)
        with pytest.raises(db_intents.IntentRefused, match="daily cap"):  # 1.0 reserved + 1.0 > 1.5, not "already running"
            await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
    run_db(check, monkeypatch, setup=seed_role_configs)


OTHER = "stream_two"


async def other_source(pool):
    """A second source with the same group name and its own confirmed intents subscription."""
    await source(pool, OTHER)
    await chat(pool, "g", name="Synthetic group", source_id=OTHER)
    await pool.execute("INSERT INTO schedules(id,project_id,name,cron,timezone,requirement,kind,run_budget_usd,"
                       "run_timeout_mode,run_timeout_seconds) VALUES('s2','p','Synthetic intents two','*/10 * * * *',"
                       "'UTC',$1,'subscription',0.3,'seconds',20)", extraction.INTENTS_INSTRUCTIONS)
    await db_subs.create(pool, "s2", subscriptions.preset("intents", source_id=OTHER, zone_name="UTC")["subscription"])
    row = await db_schedules.get_schedule("s2")
    await db_subs.update(pool, "s2", {"target_confirmed_at": NOW,
                                     "target_confirmed_version": await subscriptions.config_version(row)})


def held_runs(monkeypatch):
    """Admitted runs stay running (reserved at their $1 ceiling) and call no processor."""
    async def idle(self, rid):
        return None

    monkeypatch.setattr(intent_recognition.IntentRecognitions, "_run", idle)


def test_two_sources_starting_at_once_get_one_admission_when_the_cap_has_room_for_one(monkeypatch, tmp_path):
    held_runs(monkeypatch)
    real, checked, both = intent_recognition._within_daily_cap, [], asyncio.Event()

    async def racing(conn, now):
        await real(conn, now)
        checked.append(now)
        if len(checked) == 2:
            both.set()
        try:  # keep the checked admission open: without the lock, the other start passes its check meanwhile
            await asyncio.wait_for(both.wait(), 1.0)
        except asyncio.TimeoutError:
            pass

    monkeypatch.setattr(intent_recognition, "_within_daily_cap", racing)

    async def check(pool):
        await configured(pool)
        await other_source(pool)
        await pool.execute("INSERT INTO system_settings(key,value) VALUES('intents.on_request.daily_cap_usd','1.5')")
        service = cap_service(tmp_path)
        try:
            results = await asyncio.gather(*(service.begin(source_id=sid, chat_id="g", requested_via="dashboard",
                                                           reply=None) for sid in (SOURCE, OTHER)),
                                           return_exceptions=True)
            admitted = [result for result in results if isinstance(result, dict)]
            refused = [result for result in results if isinstance(result, db_intents.IntentRefused)]
            assert (len(admitted), len(refused)) == (1, 1), results
            assert "daily cap" in str(refused[0]) and refused[0].code == "conflict"
            assert await pool.fetchval("SELECT count(*) FROM intent_recognitions") == 1
            assert len(checked) == 1  # the second start checked only after the first was stored
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


def test_the_daily_cap_sums_the_runs_of_every_source(monkeypatch, tmp_path):
    held_runs(monkeypatch)

    async def check(pool):
        await configured(pool)
        await other_source(pool)
        await booked(pool, 0.8, at=NOW - timedelta(hours=2))  # spent on the first source
        await pool.execute("INSERT INTO system_settings(key,value) VALUES('intents.on_request.daily_cap_usd','1.5')")
        service = cap_service(tmp_path)
        try:
            with pytest.raises(db_intents.IntentRefused, match="daily cap"):  # 0.8 elsewhere + the $1 ceiling > 1.5
                await service.begin(source_id=OTHER, chat_id="g", requested_via="dashboard", reply=None)
            assert await pool.fetchval("SELECT count(*) FROM intent_recognitions WHERE source_id=$1", OTHER) == 0
            await pool.execute("UPDATE system_settings SET value='2' WHERE key='intents.on_request.daily_cap_usd'")
            await service.begin(source_id=OTHER, chat_id="g", requested_via="dashboard", reply=None)  # 1.8 fits 2
            assert await intent_recognition.spent_in_window(pool, NOW) == pytest.approx(1.8)
            with pytest.raises(db_intents.IntentRefused, match="daily cap"):  # the running one counts on both sources
                await service.begin(source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
        finally:
            await service.stop()
    run_db(check, monkeypatch, setup=seed_role_configs)


def test_the_daily_cap_setting_is_validated_stored_and_read_back(monkeypatch):
    async def check(pool):
        await configured(pool)
        assert (await intent_recognition.list_recognitions(db=pool))["daily_cap_usd"] == 5.0
        await booked(pool, 0.4, at=datetime.now(timezone.utc) - timedelta(hours=1))
        shown = await intent_recognition.settings_put(daily_cap_usd=2.5, db=pool)
        assert (shown["daily_cap_usd"], shown["spent_24h_usd"], shown["enabled"]) == (2.5, 0.4, True)
        shown = await intent_recognition.settings_put(False, db=pool)  # the switch alone leaves the cap
        assert (shown["daily_cap_usd"], shown["enabled"]) == (2.5, False)
        for bad in (-1, 100.5, True, "3", float("nan"), float("inf")):
            with pytest.raises(ValueError):
                await intent_recognition.settings_put(daily_cap_usd=bad, db=pool)
        with pytest.raises(ValueError):
            await intent_recognition.settings_put(db=pool)
        for stored in ("abc", "-3", "nan", "1000"):  # a stored value that is not a usable cap is the default
            await pool.execute("UPDATE system_settings SET value=$1 WHERE key='intents.on_request.daily_cap_usd'", stored)
            assert (await intent_recognition.list_recognitions(db=pool))["daily_cap_usd"] == 5.0
        await intent_recognition.settings_put(True, daily_cap_usd=0, db=pool)  # 0 refuses every run
        with pytest.raises(db_intents.IntentRefused, match="daily cap"):
            await intent_recognition.IntentRecognitions(SimpleNamespace(), runtime_root=None).begin(
                source_id=SOURCE, chat_id="g", requested_via="dashboard", reply=None)
    run_db(check, monkeypatch, setup=seed_role_configs)
