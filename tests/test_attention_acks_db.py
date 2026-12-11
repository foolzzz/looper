"""Acknowledging "needs you" items on a disposable PostgreSQL: what moves between pending and acknowledged, counts
beyond the 20 shown, the selectors and their refusals, undo, the operator-only API, schedule notices, intents and
housekeeping."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, attention, attention_acks, housekeeping
from looper.agents.ops import ErrorCode, OpError
from looper.db import attention_acks as store, connection, ledger
from tests import ledger_support as sup, leads_support as leads, subscription_support as stream
from tests.db_support import DSN, run_db, v1_api

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

NOW = datetime.now(timezone.utc)
DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def no_status_reader(monkeypatch):
    monkeypatch.setattr(attention, "_status_checks", None)
    monkeypatch.setattr(attention, "_catchup_checks", None, raising=False)


def section(summary, kind):
    return next((s for s in summary["sections"] if s["kind"] == kind), None)


def keys(summary, kind, field="items"):
    return [item["key"] for item in section(summary, kind)[field]]


async def schedule(pool, schedule_id, **columns):
    names = ["id", "project_id", "name", "cron", "timezone", "requirement", *columns]
    values = [schedule_id, "proj", schedule_id, "0 9 * * *", "UTC", "Check it", *columns.values()]
    await pool.execute(f"INSERT INTO schedules ({', '.join(names)}) "
                       f"VALUES ({', '.join(f'${i + 1}' for i in range(len(names)))})", *values)


async def failed_run(pool, schedule_id, run_id):
    await pool.execute("INSERT INTO schedule_runs (id, schedule_id, scheduled_for, trigger, status) "
                       "VALUES ($1, $2, now(), 'scheduled', 'failed')", run_id, schedule_id)


async def ack(**kwargs):
    return await attention_acks.acknowledge(via="web", operator="operator", **kwargs)


def test_acknowledging_moves_an_item_out_of_the_pending_list_and_the_count(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        await schedule(pool, "nightly", enabled=True, consecutive_failures=2)
        await schedule(pool, "weekly", enabled=True, consecutive_failures=1)
        before = await attention.collect()
        assert (section(before, "schedules")["count"], before["total"]) == (2, 3)  # + the gate
        assert section(before, "schedules")["acknowledged_count"] == 0 and section(before, "schedules")["acknowledged"] == []
        done = await ack(keys=["schedule:nightly"])
        assert done["count"] == 1 and done["batch_id"] and done["not_ackable"] == [] and done["not_found"] == []
        after = await attention.collect()
        schedules = section(after, "schedules")
        assert (schedules["count"], keys(after, "schedules"), schedules["acknowledged_count"]) == (
            1, ["schedule:weekly"], 1)
        assert keys(after, "schedules", "acknowledged") == ["schedule:nightly"]
        assert after["total"] == before["total"] - 1
        shown = schedules["acknowledged"][0]
        assert shown["via"] == "web" and isinstance(shown["acknowledged_at"], datetime)
        # The source is untouched: the schedule is still failing and enabled.
        row = await pool.fetchrow("SELECT enabled, consecutive_failures FROM schedules WHERE id = 'nightly'")
        assert (row["enabled"], row["consecutive_failures"]) == (True, 2)
        # The text carries the one extra line and no acknowledged title.
        text = attention.summary_text(after)
        assert "weekly" in text and "nightly" not in text and "另有 1 项已确认" in text

    run_db(check, monkeypatch, timeout=30)


def test_counts_stay_right_beyond_the_twenty_shown(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        for number in range(25):
            await schedule(pool, f"s{number:02d}", enabled=True, consecutive_failures=1)
        await ack(keys=["schedule:s00", "schedule:s01", "schedule:s02"])
        summary = await attention.collect()
        schedules = section(summary, "schedules")
        assert schedules["count"] == 22 and len(schedules["items"]) == attention.SHOWN
        assert schedules["acknowledged_count"] == 3
        assert not {"schedule:s00", "schedule:s01", "schedule:s02"} & set(keys(summary, "schedules"))
        assert "另有 2 项，见控制台" in attention.summary_text(summary)
        # The oldest pending item skips the acknowledged ones.
        earliest = await attention.earliest("schedules")
        assert earliest["key"] not in {"schedule:s00", "schedule:s01", "schedule:s02"}

    run_db(check, monkeypatch, timeout=30)


def test_a_schedule_shows_again_for_a_new_alert_kind_and_after_a_day_for_a_new_failure(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        await schedule(pool, "nightly", enabled=True, consecutive_failures=3, failures_alert_at=NOW - 2 * DAY)
        await failed_run(pool, "nightly", "run-1")
        await ack(keys=["schedule:nightly"])
        assert keys(await attention.collect(), "schedules") == []
        # A failure within the day does not show it again ...
        await failed_run(pool, "nightly", "run-2")
        assert keys(await attention.collect(), "schedules") == []
        # ... a new kind of alert does, at once.
        await pool.execute("UPDATE schedules SET stale_alert_at = now() WHERE id = 'nightly'")
        assert keys(await attention.collect(), "schedules") == ["schedule:nightly"]
        await pool.execute("UPDATE schedules SET stale_alert_at = NULL WHERE id = 'nightly'")
        assert keys(await attention.collect(), "schedules") == []
        # A day later it shows again because it failed since; without a later failure it would stay hidden.
        await pool.execute("UPDATE attention_acks SET acked_at = now() - interval '25 hours'")
        assert keys(await attention.collect(), "schedules") == ["schedule:nightly"]
        await ack(keys=["schedule:nightly"])  # acknowledged again: covered again
        await pool.execute("UPDATE attention_acks SET acked_at = now() - interval '25 hours'")
        assert keys(await attention.collect(), "schedules") == []

    run_db(check, monkeypatch, timeout=30)


def test_a_schedule_the_operator_turned_off_leaves_the_list_whatever_its_acknowledgement(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        await schedule(pool, "nightly", enabled=True, consecutive_failures=3)
        await ack(keys=["schedule:nightly"])
        await pool.execute("UPDATE schedules SET enabled = false WHERE id = 'nightly'")
        summary = await attention.collect()
        assert keys(summary, "schedules") == [] and section(summary, "schedules")["acknowledged_count"] == 0

    run_db(check, monkeypatch, timeout=30)


@pytest.mark.parametrize("key,kind", [
    ("gate:gate-1", "gates"), ("confirmation:c-1", "confirmations"), ("cost:3", "cost"),
    ("failure:9", "failure_holds"), ("network_pause:t", "failure_holds"), ("tm_refs:4", "task_manager_refs")])
def test_kinds_that_wait_for_a_decision_answer_not_ackable_with_the_operation_to_use(monkeypatch, key, kind):
    async def check(pool):
        await sup.seed(pool)
        done = await ack(keys=[key])
        assert done["count"] == 0 and done["batch_id"] is None and done["not_found"] == []
        (refused,) = done["not_ackable"]
        assert refused["key"] == key and refused["kind"] == kind and refused["use"] == attention_acks.NOT_ACKABLE[kind]
        assert await pool.fetchval("SELECT count(*) FROM attention_acks") == 0
        summary = await attention.collect()
        assert section(summary, "gates")["count"] == 1  # still waiting

    run_db(check, monkeypatch, timeout=30)


def test_a_key_no_section_lists_is_reported_and_writes_nothing(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        done = await ack(keys=["schedule:nope", "intent:99"])
        assert done["count"] == 0 and done["not_found"] == ["schedule:nope", "intent:99"]
        assert await pool.fetchval("SELECT count(*) FROM attention_acks") == 0

    run_db(check, monkeypatch, timeout=30)


def test_a_filter_acknowledges_only_when_the_count_is_what_the_operator_saw(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        for number in range(4):
            await schedule(pool, f"s{number}", enabled=True, consecutive_failures=1)
        for wrong in (3, 5, 0):
            with pytest.raises(OpError) as conflict:
                await ack(filter={"kinds": ["schedules"]}, expect_count=wrong)
            assert conflict.value.code is ErrorCode.CONFLICT and "4 items match now" in str(conflict.value)
        assert await pool.fetchval("SELECT count(*) FROM attention_acks") == 0
        done = await ack(filter={"kinds": ["schedules"]}, expect_count=4)
        assert done["count"] == 4
        summary = await attention.collect()
        assert (section(summary, "schedules")["count"], section(summary, "schedules")["acknowledged_count"]) == (0, 4)
        row = await pool.fetchrow("SELECT filter, batch_id FROM attention_acks LIMIT 1")
        assert row["batch_id"] == done["batch_id"] and '"schedules"' in row["filter"]
        # Nothing pending is left: the same filter now matches 0 and a count of 4 conflicts.
        with pytest.raises(OpError):
            await ack(filter={"kinds": ["schedules"]}, expect_count=4)

    run_db(check, monkeypatch, timeout=30)


def test_a_filter_can_hold_back_what_is_newer_than_a_number_of_days(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        await schedule(pool, "old", enabled=True, stale_alert_at=NOW - 10 * DAY)
        await schedule(pool, "new", enabled=True, stale_alert_at=NOW - DAY)
        done = await ack(filter={"kinds": ["schedules"], "older_than_days": 5}, expect_count=1)
        assert [row["key"] for row in done["acknowledged"]] == ["schedule:old"]
        assert keys(await attention.collect(), "schedules") == ["schedule:new"]

    run_db(check, monkeypatch, timeout=30)


def test_undo_by_batch_or_key_puts_items_back_and_keeps_the_row_for_the_audit(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        for number in range(3):
            await schedule(pool, f"s{number}", enabled=True, consecutive_failures=1)
        first = await ack(keys=["schedule:s0"])
        second = await ack(filter={"kinds": ["schedules"]}, expect_count=2)
        assert keys(await attention.collect(), "schedules") == []
        undone = await attention_acks.undo(batch_id=second["batch_id"])
        assert undone["count"] == 2
        assert sorted(keys(await attention.collect(), "schedules")) == ["schedule:s1", "schedule:s2"]
        assert await pool.fetchval("SELECT count(*) FROM attention_acks WHERE undone_at IS NOT NULL") == 2
        assert (await attention_acks.undo(keys=["schedule:s0"]))["count"] == 1
        assert first["batch_id"] != second["batch_id"] and len(keys(await attention.collect(), "schedules")) == 3
        with pytest.raises(OpError) as missing:
            await attention_acks.undo(keys=["schedule:s0"])  # already undone
        assert missing.value.code is ErrorCode.NOT_FOUND
        # Acknowledging again overwrites the undone row.
        await ack(keys=["schedule:s0"])
        assert await pool.fetchval("SELECT undone_at FROM attention_acks WHERE item_key = 'schedule:s0'") is None

    run_db(check, monkeypatch, timeout=30)


def test_undo_latest_takes_back_only_the_newest_batch(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        for number in range(2):
            await schedule(pool, f"s{number}", enabled=True, consecutive_failures=1)
        await ack(keys=["schedule:s0"])
        await ack(keys=["schedule:s1"])
        done = await attention_acks.undo(latest=True)
        assert [row["key"] for row in done["undone"]] == ["schedule:s1"]
        assert keys(await attention.collect(), "schedules") == ["schedule:s1"]

    run_db(check, monkeypatch, timeout=30)


def test_a_ledger_item_shows_again_when_it_turns_overdue(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        await pool.execute("INSERT INTO system_settings (key, value) VALUES ('ledger.enabled', 'true')")
        await sup.add_own(pool, due_at=NOW + timedelta(hours=1))
        pending = keys(await attention.collect(), "ledger")
        assert len(pending) == 1
        key = pending[0]
        await ack(keys=[key])
        assert keys(await attention.collect(), "ledger") == []
        await pool.execute("UPDATE ledger_items SET due_at = now() - interval '1 minute'")
        assert keys(await attention.collect(), "ledger") == [key]

    run_db(check, monkeypatch, timeout=30)


def test_an_unreadable_acknowledgement_table_hides_nothing(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        await schedule(pool, "nightly", enabled=True, consecutive_failures=3)
        await ack(keys=["schedule:nightly"])
        monkeypatch.setattr(store, "active", AsyncMock(side_effect=ConnectionError("down")))
        summary = await attention.collect()
        assert keys(summary, "schedules") == ["schedule:nightly"]
        assert section(summary, "schedules")["acknowledged_count"] == 0

    run_db(check, monkeypatch, timeout=30)


def test_the_api_is_the_operators_validates_and_conflicts_while_off(monkeypatch, tmp_path):
    async def check(pool):
        await sup.seed(pool)
        await schedule(pool, "nightly", enabled=True, consecutive_failures=3)
        body = {"keys": ["schedule:nightly"]}
        async with v1_api(tmp_path, pool) as call:
            await pool.execute("INSERT INTO system_settings (key, value) VALUES ($1, 'false')", attention.ENABLED_KEY)
            for action, arguments in (("attention.ack", body), ("attention.undo", {"keys": ["schedule:nightly"]}),
                                      ("attention.intents_reject", {"filter": {"kinds": ["intents"]}, "expect_count": 0})):
                status, answer = await call(action, arguments, client=True)
                assert status == 403, (action, answer)
                status, answer = await call(action, arguments)
                assert status == 409 and "not enabled" in str(answer), (action, answer)
            await pool.execute("UPDATE system_settings SET value = 'true' WHERE key = $1", attention.ENABLED_KEY)
            for action, arguments in (("attention.ack", body), ("attention.undo", {"keys": ["schedule:nightly"]})):
                status, answer = await call(action, arguments, client=True)
                assert status == 403, (action, answer)
            assert await pool.fetchval("SELECT count(*) FROM attention_acks") == 0  # the client wrote nothing
            status, answer = await call("attention.ack", body)
            assert status == 200, answer
            declared = next(op for op in api_v1.operations() if op.operation_id == "attention.ack")
            api_v1.validate_arguments(declared.result, answer["result"])
            assert answer["result"]["count"] == 1
            status, answer = await call("attention.summary")
            assert status == 200, answer
            declared = next(op for op in api_v1.operations() if op.operation_id == "attention.summary")
            api_v1.validate_arguments(declared.result, answer["result"])
            schedules = next(s for s in answer["result"]["sections"] if s["kind"] == "schedules")
            assert schedules["acknowledged_count"] == 1 and schedules["items"] == []
            status, answer = await call("attention.ack", {"keys": ["schedule:nightly"], "filter": {"kinds": ["schedules"]}})
            assert status == 400, answer
            status, answer = await call("attention.ack", {"filter": {"kinds": ["schedules"]}, "expect_count": 5})
            assert status == 409, answer
            status, answer = await call("attention.undo", {"batch_id": "nothing"})
            assert status == 404, answer
            status, answer = await call("attention.undo", {"keys": ["schedule:nightly"]})
            assert status == 200 and answer["result"]["count"] == 1, answer

    run_db(check, monkeypatch, timeout=90)


def test_bulk_reject_goes_through_the_intents_own_reject_and_checks_the_count(monkeypatch):
    async def check(pool):
        await stream.source(pool)
        await pool.execute("INSERT INTO system_settings (key, value) VALUES ('intents.enabled', 'true')")
        event = await stream.add(pool, "Synthetic request", sent_at=NOW)
        ids = [await leads.intent(pool, [event], title=f"Request {n}") for n in range(3)]
        from looper.agents import intents

        monkeypatch.setattr(intents, "_final", AsyncMock())
        await ack(keys=[f"intent:{ids[2]}"])  # acknowledged: pending in its source, left alone by a reject
        summary = await attention.collect()
        assert section(summary, "intents")["count"] == 2 and section(summary, "intents")["acknowledged_count"] == 1
        with pytest.raises(OpError) as conflict:
            await attention_acks.reject_intents(filter={"kinds": ["intents"]}, expect_count=3)
        assert conflict.value.code is ErrorCode.CONFLICT
        assert await pool.fetchval("SELECT count(*) FROM intents WHERE state = 'rejected'") == 0
        with pytest.raises(OpError) as other:
            await attention_acks.reject_intents(filter={"kinds": ["schedules"]}, expect_count=0)
        assert other.value.code is ErrorCode.INVALID
        done = await attention_acks.reject_intents(filter={"kinds": ["intents"]}, expect_count=2, reason="noise")
        assert done["count"] == 2 and done["skipped"] == []
        states = {row["id"]: (row["state"], row["reject_reason"], row["handled_via"])
                  for row in await pool.fetch("SELECT id, state, reject_reason, handled_via FROM intents")}
        assert states[ids[0]] == states[ids[1]] == ("rejected", "noise", "dashboard")
        assert states[ids[2]][0] == "pending"
        # The acknowledgement kept its own row and did not turn into a rejection.
        assert await pool.fetchval("SELECT count(*) FROM attention_acks WHERE undone_at IS NULL") == 1

    run_db(check, monkeypatch, timeout=60)


def test_acknowledging_an_intent_changes_nothing_about_the_intent(monkeypatch):
    async def check(pool):
        await stream.source(pool)
        await pool.execute("INSERT INTO system_settings (key, value) VALUES ('intents.enabled', 'true')")
        event = await stream.add(pool, "Synthetic request", sent_at=NOW)
        intent_id = await leads.intent(pool, [event], title="Request")
        before = dict(await pool.fetchrow("SELECT * FROM intents WHERE id = $1", intent_id))
        await ack(keys=[f"intent:{intent_id}"])
        assert dict(await pool.fetchrow("SELECT * FROM intents WHERE id = $1", intent_id)) == before
        # An urgent type shows it again at once.
        await pool.execute("UPDATE intent_type_versions SET priority = 'urgent'")
        assert keys(await attention.collect(), "intents") == [f"intent:{intent_id}"]

    run_db(check, monkeypatch, timeout=60)


def test_housekeeping_drops_what_was_undone_or_gone_for_thirty_days_and_keeps_the_rest(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        for name in ("keep", "undone-old", "undone-new", "gone-old", "gone-new"):
            await schedule(pool, name, enabled=True, consecutive_failures=1)
        await ack(keys=[f"schedule:{name}" for name in ("keep", "undone-old", "undone-new", "gone-old", "gone-new")])
        await pool.execute("UPDATE attention_acks SET undone_at = now() - interval '31 days' WHERE item_key = 'schedule:undone-old'")
        await pool.execute("UPDATE attention_acks SET undone_at = now() - interval '29 days' WHERE item_key = 'schedule:undone-new'")
        await pool.execute("UPDATE schedules SET enabled = false WHERE id IN ('gone-old', 'gone-new')")  # leaves the list
        await pool.execute("UPDATE attention_acks SET missing_since = now() - interval '31 days' WHERE item_key = 'schedule:gone-old'")
        await pool.execute("UPDATE attention_acks SET missing_since = now() - interval '29 days' WHERE item_key = 'schedule:gone-new'")
        await attention_acks.housekeeping(NOW)
        left = {row["item_key"] for row in await pool.fetch("SELECT item_key FROM attention_acks")}
        assert left == {"schedule:keep", "schedule:undone-new", "schedule:gone-new"}
        # An item the source lists again loses its "missing" note.
        await pool.execute("UPDATE schedules SET enabled = true WHERE id = 'gone-new'")
        await attention_acks.housekeeping(NOW)
        assert await pool.fetchval("SELECT missing_since FROM attention_acks WHERE item_key = 'schedule:gone-new'") is None
        # A first sighting of an item's absence starts the clock instead of deleting it.
        await pool.execute("UPDATE schedules SET enabled = false WHERE id = 'keep'")
        await attention_acks.housekeeping(NOW)
        assert await pool.fetchval("SELECT missing_since FROM attention_acks WHERE item_key = 'schedule:keep'") is not None

    run_db(check, monkeypatch, timeout=60)


def test_housekeeping_leaves_acknowledgements_of_a_source_it_cannot_read(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        await pool.execute("INSERT INTO attention_acks (item_key, kind, title, operator, via, batch_id, missing_since) "
                           "VALUES ('login:codex_login', 'logins', 'Codex', 'operator', 'web', 'b', now() - interval '40 days')")
        await attention_acks.housekeeping(NOW)  # logins are unknown here: no clock reads them
        assert await pool.fetchval("SELECT count(*) FROM attention_acks") == 0  # an old missing note is still honoured
        await pool.execute("INSERT INTO attention_acks (item_key, kind, title, operator, via, batch_id) "
                           "VALUES ('login:codex_login', 'logins', 'Codex', 'operator', 'web', 'b')")
        await attention_acks.housekeeping(NOW)
        assert await pool.fetchval("SELECT missing_since FROM attention_acks") is None  # unreadable is not gone

    run_db(check, monkeypatch, timeout=60)


def test_housekeeping_runs_the_step_once_a_pass(monkeypatch, tmp_path):
    async def check(pool):
        await sup.seed(pool)
        await pool.execute("INSERT INTO attention_acks (item_key, kind, title, operator, via, batch_id, undone_at) "
                           "VALUES ('login:x', 'logins', 'x', 'operator', 'web', 'b', now() - interval '40 days')")
        report = await housekeeping.run_once(tmp_path, datetime.now(timezone.utc), current_runner=None, commands=None)
        assert report.attention_acks == 1 and "attention acknowledgements" not in report.failed_steps

    run_db(check, monkeypatch, timeout=60)


def test_the_migration_creates_the_table_and_an_old_database_gets_it(monkeypatch):
    async def check(pool):
        from looper.db.migrations import attention_acks as migration

        assert migration.order == 2280
        assert await pool.fetchval("SELECT to_regclass('attention_acks') IS NOT NULL")
        await pool.execute(migration.rollback_ddl)
        await pool.execute("DELETE FROM schema_migrations WHERE name = $1", migration.name)
        assert await migration.pending(pool)
        async with pool.acquire() as conn:
            assert await migration.apply(conn, sql="", state=None) is True
            assert await migration.apply(conn, sql="", state=None) is False
        assert await pool.fetchval("SELECT count(*) FROM attention_acks") == 0

    run_db(check, monkeypatch, timeout=60)


def test_undo_ignores_stale_acknowledgements_marked_missing(monkeypatch):
    async def check(pool):
        await sup.seed(pool)
        await schedule(pool, "s0", enabled=True, consecutive_failures=1)
        await schedule(pool, "s1", enabled=True, consecutive_failures=1)
        first = await ack(keys=["schedule:s0"])
        second = await ack(keys=["schedule:s1"])
        # s1 resolves on its own and housekeeping stamps missing_since on it.
        await store.sweep("schedules", ["schedule:s0"], NOW, db=pool)
        assert await store.latest_batch(db=pool) == first["batch_id"]
        # Undoing latest skips the missing batch (s1) and restores the live one (s0).
        undone = await attention_acks.undo(latest=True)
        assert [row["key"] for row in undone["undone"]] == ["schedule:s0"]
        # With only the missing s1 left, undo reports nothing to undo rather than claiming a restore.
        assert await store.latest_batch(db=pool) is None
        with pytest.raises(OpError) as latest_err:
            await attention_acks.undo(latest=True)
        assert latest_err.value.code is ErrorCode.NOT_FOUND
        with pytest.raises(OpError) as batch_err:
            await attention_acks.undo(batch_id=second["batch_id"])
        assert batch_err.value.code is ErrorCode.NOT_FOUND
        with pytest.raises(OpError) as key_err:
            await attention_acks.undo(keys=["schedule:s1"])
        assert key_err.value.code is ErrorCode.NOT_FOUND
        assert await attention._undo_reply() == "没有可撤销的确认。"

    run_db(check, monkeypatch, timeout=30)
