"""Durable channel ordering, idempotency and retention on disposable PostgreSQL."""
from datetime import datetime, timedelta, timezone

import pytest

from tests.db_support import DSN, dropped_tables, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


def row(key, chat="chat-a", **extra):
    return dict(channel_id="channel-test", idempotency_key=key, kind="send", chat=chat,
                body={"text": key}, source="answer", **extra)


def test_idempotency_ordering_and_terminal_states(monkeypatch):
    from looper.db import channel_outbox as db

    async def check(pool):
        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        first = await db.insert_or_get(row("one"))
        assert (await db.insert_or_get(row("one")))["id"] == first["id"]
        second = await db.insert_or_get(row("two"))
        other = await db.insert_or_get(row("other", "chat-b"))
        assert (await db.next_due("channel-test", now))["id"] == first["id"]
        assert await db.mark_sending(first["id"])
        assert not await db.mark_sending(first["id"])
        assert (await db.next_due("channel-test", now))["id"] == other["id"]
        await db.mark_failed(other["id"], "rejected", "denied")
        await db.retry_later(first["id"], now + timedelta(minutes=1), "rate_limited", "later")
        assert await db.next_due("channel-test", now) is None  # second must not overtake first
        await db.mark_sending(first["id"])
        await db.mark_sent(first["id"], "message-one")
        assert (await db.get(first["id"]))["external_id"] == "message-one"
        assert (await db.get(first["id"]))["attempts"] == 2
        assert (await db.next_due("channel-test", now))["id"] == second["id"]
        await db.mark_uncertain(second["id"], "delivery unknown")
        assert await db.counts("channel-test") == {"pending": 0, "sending": 0, "sent": 1, "failed": 1, "uncertain": 1, "superseded": 0}
    run_db(check, monkeypatch)


def test_recovery_window_and_retention(monkeypatch):
    from looper.db import channel_outbox as db

    async def check(pool):
        now = datetime.now(timezone.utc)
        recent = await db.insert_or_get(row("recent"))
        old = await db.insert_or_get(row("old", "chat-b"))
        for item in (recent, old):
            await db.mark_sending(item["id"])
            await db.mark_attempted(item["id"], now)
        await pool.execute("UPDATE channel_outbox SET created_at=$1, first_possible_at=$1 WHERE id=$2", now-timedelta(hours=2), old["id"])
        await db.recover("channel-test", now, 3600)
        assert (await db.get(recent["id"]))["state"] == "pending"
        assert (await db.get(old["id"]))["state"] == "uncertain"
        await db.mark_sending(recent["id"])
        await db.recover("channel-test", now, 0)
        assert (await db.get(recent["id"]))["state"] == "uncertain"
        sent = await db.insert_or_get(row("sent"))
        await db.mark_sent(sent["id"], "message-sent")
        await pool.execute("UPDATE channel_outbox SET created_at=$1, sent_at=$1 WHERE id=$2", now-timedelta(days=8), sent["id"])
        await pool.execute("UPDATE channel_outbox SET created_at=$1 WHERE id=$2", now-timedelta(days=31), old["id"])
        assert await db.purge(now) == 2
        assert await db.get(sent["id"]) is None
        assert await db.get(recent["id"]) is not None
    run_db(check, monkeypatch)


def test_upgrade_adds_outbox_and_marker_once(monkeypatch):
    from looper.db import connection

    async def check(pool):
        async with dropped_tables(pool, "channel_outbox"):
            await pool.execute("DELETE FROM schema_migrations WHERE name='channel_outbox'")
            async with pool.acquire() as conn:
                assert await connection.schema_change_pending(conn)
            await connection.ensure_schema(pool)
        assert await pool.fetchval("SELECT to_regclass('channel_outbox') IS NOT NULL")
        assert await pool.fetchval("SELECT count(*) FROM schema_migrations WHERE name='channel_outbox'") == 1
        await connection.ensure_schema(pool)
        async with pool.acquire() as conn:
            assert not await connection.schema_change_pending(conn)
    run_db(check, monkeypatch)


def test_upgrade_adds_terminal_time_without_retimestamping_legacy_outcomes(monkeypatch):
    from looper.db import connection, channel_outbox as db

    async def check(pool):
        item = await db.insert_or_get(row("legacy-failure"))
        await db.mark_failed(item["id"], "rejected", "denied")
        created_at = item["created_at"]
        await pool.execute("ALTER TABLE channel_outbox DROP COLUMN terminal_at")
        async with pool.acquire() as conn:
            assert await connection.schema_change_pending(conn)
        await connection.ensure_schema(pool)
        migrated = await db.get(item["id"])
        assert migrated["terminal_at"] is None
        assert migrated["created_at"] == created_at
        assert (await db.metric_counts(created_at))["channel-test"]["failed_24h"] == {"rejected": 1}
        assert await db.metric_counts(created_at + timedelta(microseconds=1)) == {}
        await connection.ensure_schema(pool)
        async with pool.acquire() as conn:
            assert not await connection.schema_change_pending(conn)
        assert await pool.fetchval(
            "SELECT count(*) FROM schema_migrations WHERE name='channel_outbox_terminal_at'") == 1
    run_db(check, monkeypatch)


def test_circuit_deferral_preserves_attempt_budget_and_last_failure(monkeypatch):
    from looper.db import channel_outbox as db

    async def check(pool):
        item = await db.insert_or_get(row("deferred"))
        at = datetime.now(timezone.utc) + timedelta(seconds=60)
        await db.retry_later(item['id'], at, 'rate_limited', 'busy')
        await db.defer_unsent(item['id'], at)
        assert (await db.get(item['id']))['attempts'] == 0
        assert await db.mark_sending(item['id'])
        await db.defer_unsent(item['id'], at)
        actual = await db.get(item['id'])
        assert actual['state'] == 'pending' and actual['attempts'] == 0
        assert actual['error_class'] == 'rate_limited' and actual['error'] == 'busy'
        await db.mark_sent(item['id'], 'om_sent')
        await db.defer_unsent(item['id'], at)
        assert (await db.get(item['id']))['state'] == 'sent'
    run_db(check, monkeypatch)


def test_upgrade_backfills_possible_delivery_conservatively(monkeypatch):
    from looper.db import connection, channel_outbox as db

    async def check(pool):
        item = await db.insert_or_get(row('legacy-timeout'))
        await db.mark_sending(item['id'])
        now = datetime.now(timezone.utc)
        await db.retry_later(item['id'], now, 'unknown', 'response lost')
        await pool.execute("UPDATE channel_outbox SET created_at=$1 WHERE id=$2", now-timedelta(hours=2), item['id'])
        await pool.execute('ALTER TABLE channel_outbox DROP COLUMN first_possible_at, DROP COLUMN claim_token')
        async with pool.acquire() as conn:
            assert await connection.schema_change_pending(conn)
        await connection.ensure_schema(pool)
        migrated = await db.get(item['id'])
        assert migrated['first_possible_at'] == migrated['created_at']
        await db.recover('channel-test', now, 3600)
        assert (await db.get(item['id']))['state'] == 'uncertain'
        await connection.ensure_schema(pool)
        assert await pool.fetchval("SELECT count(*) FROM schema_migrations WHERE name='channel_outbox'") == 1
    run_db(check, monkeypatch)


@pytest.mark.parametrize("owned_successor", [False, True])
def test_restart_invalidates_pending_body_outbox_and_unblocks_chat(monkeypatch, owned_successor):
    from looper.db import channel_outbox as db, tasks

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
        await tasks.create_task(task_id="t", requirement="Write", project_id="p", status="failed")
        old = await db.insert_or_get(row("old", task_id="t", run_no=1))
        assert await tasks.reset_task_for_restart("t", keep_steps=True, expected_status="failed", notify=False)
        assert (await tasks.get_task("t"))["run_no"] == 2
        owner = {"task_id": "t", "run_no": 2} if owned_successor else {}
        successor = await db.insert_or_get(row("successor", **owner))
        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        assert (await db.next_due("channel-test", now))["id"] == successor["id"]
        assert await db.mark_sending(successor["id"])
        stale = await db.get(old["id"])
        assert stale["state"] == "superseded"
        assert stale["terminal_at"] is not None
        assert stale["sent_at"] is stale["claim_token"] is stale["error_class"] is None
        assert (await db.counts("channel-test"))["superseded"] == 1

    run_db(check, monkeypatch)


def test_released_v2_15_68_outbox_queries_read_migrated_terminal_rows(monkeypatch):
    import json
    from pathlib import Path
    from uuid import uuid4

    from looper.db import channel_outbox as db, connection, tasks
    from looper.db.migrations import channel_outbox_task_run

    queries = json.loads((Path(__file__).parent / "fixtures/channel_outbox_v2_15_68_queries.json").read_text())

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
        await tasks.create_task(task_id="t", requirement="Write", project_id="p", status="failed")
        await pool.execute("""
            DELETE FROM schema_migrations WHERE name = 'channel_outbox_task_run';
            ALTER TABLE channel_outbox DROP COLUMN task_id, DROP COLUMN run_no;
            ALTER TABLE channel_outbox DROP CONSTRAINT channel_outbox_state_check;
            ALTER TABLE channel_outbox ADD CONSTRAINT channel_outbox_state_check
                CHECK (state IN ('pending', 'sending', 'sent', 'failed', 'uncertain'));
            """)
        async with pool.acquire() as conn:
            assert await channel_outbox_task_run.pending(conn)
            await connection.ensure_schema(conn)
            assert not await channel_outbox_task_run.pending(conn)
        sent = await db.insert_or_get(row("sent", task_id="t", run_no=1))
        token = uuid4()
        assert await db.mark_sending(sent["id"], claim_token=token)
        await db.mark_sent(sent["id"], "message", claim_token=token)
        stale = await db.insert_or_get(row("stale", task_id="t", run_no=1))
        assert await tasks.reset_task_for_restart("t", keep_steps=True, expected_status="failed", notify=False)
        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        assert await db.next_due("channel-test", now) is None
        assert await pool.fetchval(
            "SELECT count(*) FROM schema_migrations WHERE name='channel_outbox_task_run'") == 1

        read, = queries["get"]
        scan, = queries["next_due"]
        claim, = queries["mark_sending"]
        unfinished, = queries["has_unfinished"]
        next_attempt, = queries["next_attempt"]
        recover, = queries["recover"]
        insert = next(sql for sql in queries["insert_or_get"] if "INSERT INTO" in sql)
        assert (await pool.fetchrow(read, stale["id"]))["state"] == "superseded"
        assert (await pool.fetchrow(read, sent["id"]))["external_id"] == "message"
        assert await pool.fetchrow(scan, "channel-test", now, None) is None
        assert await pool.fetchval(claim, stale["id"], uuid4()) is None
        assert not await pool.fetchval(unfinished, "channel-test")
        assert await pool.fetchval(next_attempt, "channel-test", 900) is None
        await pool.execute(recover, "channel-test", now, now - timedelta(hours=1), True)
        await pool.execute(insert, "channel-test", "legacy", "send", "chat-a", None, "{}", "post")
        old = await pool.fetchrow(scan, "channel-test", now, None)
        assert (old["idempotency_key"], old["task_id"], old["run_no"]) == ("legacy", None, None)
        assert (await pool.fetchrow(read, stale["id"]))["state"] == "superseded"

    run_db(check, monkeypatch, migrate=True)


def test_body_outbox_key_cannot_adopt_a_legacy_row(monkeypatch):
    from looper.db import channel_outbox as db, tasks

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
        await tasks.create_task(task_id="t", requirement="Write", project_id="p")
        original = await db.insert_or_get(row("collision"))
        with pytest.raises(db.BindingMismatch):
            await db.insert_or_get(row("collision", task_id="t", run_no=1))
        assert (await db.get(original["id"]))["task_id"] is None

    run_db(check, monkeypatch)


@pytest.mark.parametrize("reopen", [True, False])
def test_rejected_outbox_row_cannot_reopen_after_its_task_restarts(monkeypatch, reopen):
    from uuid import uuid4

    from looper.db import channel_outbox as db, tasks

    async def check(pool):
        await pool.execute("INSERT INTO projects (id, name) VALUES ('p', 'Project')")
        await tasks.create_task(task_id="t", requirement="Write", project_id="p", status="failed")
        old = await db.insert_or_get(row("rejected", task_id="t", run_no=1))
        token = uuid4()
        assert await db.mark_sending(old["id"], claim_token=token)
        await db.mark_failed(old["id"], "rejected", "denied", claim_token=token)
        assert await tasks.reset_task_for_restart("t", keep_steps=True, expected_status="failed", notify=False)
        if reopen:
            await db.reopen_rejected(old["id"])
        else:
            await db.replace_rejected_body(old["id"], {"text": "replacement"})
        actual = await db.get(old["id"])
        assert actual["state"] == "failed"
        assert actual["body"] == old["body"]

    run_db(check, monkeypatch)


def test_channel_outbox_task_run_migration_records_marker_on_fresh_and_upgrade(monkeypatch):
    from looper.db import connection
    from looper.db.migrations import channel_outbox_task_run

    async def check(pool):
        # Fresh database: ensure_schema recorded the marker even though fresh_ddl already satisfied the DDL.
        fresh_marker = await pool.fetchval(
            "SELECT count(*) FROM schema_migrations WHERE name = 'channel_outbox_task_run'")
        assert fresh_marker == 1

        # Verify the DDL-skip branch on a fresh database without its marker: apply records the marker without re-running DDL.
        await pool.execute("DELETE FROM schema_migrations WHERE name = 'channel_outbox_task_run'")
        async with pool.acquire() as conn:
            assert not await channel_outbox_task_run.pending(conn)
            executed: list[str] = []

            class RecordingConn:
                def __init__(self, inner):
                    self._inner = inner

                async def fetchval(self, query, *args):
                    return await self._inner.fetchval(query, *args)

                async def execute(self, query, *args):
                    executed.append(query)
                    return await self._inner.execute(query, *args)

            assert await channel_outbox_task_run.apply(RecordingConn(conn), sql="", state="empty") is True
            assert not any("ALTER TABLE" in q for q in executed)
            assert any("INSERT INTO schema_migrations" in q for q in executed)
            assert await channel_outbox_task_run.apply(conn, sql="", state="current") is False
            fresh_skip_marker = await conn.fetchval(
                "SELECT count(*) FROM schema_migrations WHERE name = 'channel_outbox_task_run'")

        # Upgrade database: columns, constraints and marker absent before ensure_schema.
        await pool.execute("""
            DELETE FROM schema_migrations WHERE name = 'channel_outbox_task_run';
            ALTER TABLE channel_outbox DROP COLUMN task_id, DROP COLUMN run_no;
            ALTER TABLE channel_outbox DROP CONSTRAINT channel_outbox_state_check;
            ALTER TABLE channel_outbox ADD CONSTRAINT channel_outbox_state_check
                CHECK (state IN ('pending', 'sending', 'sent', 'failed', 'uncertain'));
            """)
        async with pool.acquire() as conn:
            assert await channel_outbox_task_run.pending(conn) is True
            await connection.ensure_schema(conn)
            assert await channel_outbox_task_run.pending(conn) is False
            upgrade_marker = await conn.fetchval(
                "SELECT count(*) FROM schema_migrations WHERE name = 'channel_outbox_task_run'")

        assert fresh_marker == fresh_skip_marker == upgrade_marker == 1

    run_db(check, monkeypatch, migrate=True)


def test_reopen_transient_notice_is_bounded_and_selective(monkeypatch):
    from looper.db import channel_outbox as db

    async def check(pool):
        # 1. Provably unsent transient notice reopens up to max_reopens times, then stays failed.
        notice = await db.insert_or_get({**row('notice-transient'), 'source': 'notice'})
        for expected_reopen in range(1, 4):
            await db.mark_failed(notice['id'], 'transient', 'connect failed', clear_possible=True)
            reopened = await db.reopen_transient_notice(notice['id'], max_reopens=3)
            assert reopened['state'] == 'pending'
            assert reopened['reopen_count'] == expected_reopen
            assert reopened['attempts'] == 0
        await db.mark_failed(notice['id'], 'transient', 'still unreachable', clear_possible=True)
        capped = await db.reopen_transient_notice(notice['id'], max_reopens=3)
        assert capped['state'] == 'failed' and capped['reopen_count'] == 3

        # 2. Never reopens answers, sent/uncertain rows, rejected rows, or rows with first_possible_at set.
        answer_row = await db.insert_or_get({**row('answer-transient'), 'source': 'answer'})
        await db.mark_failed(answer_row['id'], 'transient', 'connect failed', clear_possible=True)
        assert (await db.reopen_transient_notice(answer_row['id']))['state'] == 'failed'

        possible_row = await db.insert_or_get({**row('notice-possible'), 'source': 'notice'})
        await db.mark_sending(possible_row['id'])
        await db.mark_attempted(possible_row['id'], datetime.now(timezone.utc))
        await db.mark_failed(possible_row['id'], 'transient', 'late failure', clear_possible=False)
        assert (await db.reopen_transient_notice(possible_row['id']))['state'] == 'failed'

        uncertain_row = await db.insert_or_get({**row('notice-uncertain'), 'source': 'notice'})
        await db.mark_uncertain(uncertain_row['id'], 'response lost')
        assert (await db.reopen_transient_notice(uncertain_row['id']))['state'] == 'uncertain'

        sent_row = await db.insert_or_get({**row('notice-sent'), 'source': 'notice'})
        await db.mark_sent(sent_row['id'], 'm1')
        assert (await db.reopen_transient_notice(sent_row['id']))['state'] == 'sent'

        rejected_row = await db.insert_or_get({**row('notice-rejected'), 'source': 'notice'})
        await db.mark_failed(rejected_row['id'], 'rejected', 'bad request', clear_possible=True)
        assert (await db.reopen_transient_notice(rejected_row['id']))['state'] == 'failed'
    run_db(check, monkeypatch)
