"""Deletion survives re-ingest; source exclusions apply to every subscription window."""

import asyncio
from datetime import timedelta

import pytest

from looper.agents import source_service, subscription_rules
from looper.db import message_stream as store, subscriptions
from tests import leads_support, msgflow_support as sup
from tests.db_support import DSN, run_db, v1_api

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


async def setup(pool, directory):
    await store.save_source("src", {"name": "Synthetic stream", "ingest_mode": "bridge", "bridge_dir": str(directory),
                                    "bridge_start_from": "beginning"}, db=pool)


async def ingest(pool, **options):
    return await source_service.run_bridge_pass(await store.get_source("src", db=pool), db=pool, now=sup.NOW, **options)


async def selected(pool, window="cursor", rules=False):
    sub = dict(source_id="src", max_age_minutes=10080, chat_kinds=["unknown"], include_chats=[], exclude_chats=[],
               sender_kinds=["user", "app"], exclude_mentions_me=False, include_history=True, max_events=100, window=window)
    result = await subscriptions.window(pool, sub, from_seq=0, to_seq=100000, now=sup.NOW, own_apps=[],
                                        matcher=subscription_rules.Matcher(subscription_rules.parse_rules([{"name": "all"}]), me=None)
                                        if rules else None)
    return [r["text"] for r in result["rows"]]


def test_message_tombstone_blocks_overlap_and_later_import(monkeypatch, tmp_path):
    async def check(pool):
        path = sup.append(tmp_path, "chat_synthetic", sup.message("deleted_message"), sup.message("kept_message"))
        await ingest(pool)
        assert (await store.deletion_preview("src", "message", message_id="deleted_message", db=pool))["events"] == 1
        assert (await store.delete_events("src", "message", message_id="deleted_message", db=pool))["deleted"] == 1
        path.write_bytes(sup.line(sup.message("deleted_message")))
        await ingest(pool)
        await ingest(pool, days=7)
        assert [r[0] for r in await pool.fetch("SELECT external_id FROM source_events")] == ["kept_message"]
        assert await pool.fetchval("SELECT count(*) FROM source_deletions WHERE scope = 'message'") == 1

    run_db(check, monkeypatch, setup=lambda p: setup(p, tmp_path), timeout=30)


def test_range_is_half_open_and_limited_to_its_source_and_optional_chat(monkeypatch, tmp_path):
    async def check(pool):
        start, end = sup.NOW - timedelta(hours=2), sup.NOW - timedelta(hours=1)
        sup.append(tmp_path, "chat_synthetic", sup.message("before", sent_at=start-timedelta(seconds=1)),
                   sup.message("start", sent_at=start), sup.message("end", sent_at=end))
        sup.append(tmp_path, "other_synthetic", sup.message("other", sent_at=start))
        await ingest(pool)
        assert (await store.delete_events("src", "range", start=start, end=end, chat_id="chat_synthetic", db=pool))["deleted"] == 1
        await ingest(pool, days=7)
        assert {r[0] for r in await pool.fetch("SELECT external_id FROM source_events")} == {"before", "end", "other"}

    run_db(check, monkeypatch, setup=lambda p: setup(p, tmp_path), timeout=30)


def test_chat_delete_clears_name_excludes_and_cannot_be_repopulated(monkeypatch, tmp_path):
    async def check(pool):
        sup.append(tmp_path, "chat_synthetic", sup.message("m1", text="sensitive"))
        sup.write_names(tmp_path, chats={"chat_synthetic": {"name": "Synthetic name"}})
        await ingest(pool)
        assert await selected(pool) == ["sensitive"]
        assert (await store.delete_events("src", "chat", chat_id="chat_synthetic", db=pool))["deleted"] == 1
        chat = await pool.fetchrow("SELECT * FROM source_chats")
        assert (chat["name"], chat["inclusion"], chat["exclusion_reason"]) == ("", "excluded", "operator")
        assert await selected(pool) == []
        await ingest(pool, days=7)
        async with store.transaction(pool) as conn:
            await store.set_chat_directory(conn, "src", "chat_synthetic", kind="group", name="Synthetic name")
        assert await pool.fetchval("SELECT name FROM source_chats") == ""
        assert await pool.fetchval("SELECT count(*) FROM source_events") == 0

    run_db(check, monkeypatch, setup=lambda p: setup(p, tmp_path), timeout=30)


@pytest.mark.parametrize("window", ["cursor", "lookback"])
@pytest.mark.parametrize("rules", [False, True])
def test_exclusion_removes_existing_events_from_subscription_selection(monkeypatch, tmp_path, window, rules):
    async def check(pool):
        sup.append(tmp_path, "chat_synthetic", sup.message("m1"))
        await ingest(pool)
        assert await selected(pool, window, rules) == ["hello"]
        await pool.execute("UPDATE source_events SET sent_at = now()")
        chats = await store.list_chats("src", search="synthetic", db=pool)
        assert len(chats) == 1 and chats[0]["events_7d"] == 1
        await pool.execute("UPDATE source_events SET sent_at = $1", sup.NOW - timedelta(minutes=5))
        await store.set_chat_inclusion("src", "chat_synthetic", False, db=pool)
        assert await selected(pool, window, rules) == []
        await store.set_chat_inclusion("src", "chat_synthetic", True, db=pool)
        assert await selected(pool, window, rules) == ["hello"]

    run_db(check, monkeypatch, setup=lambda p: setup(p, tmp_path), timeout=30)


@pytest.mark.parametrize("kind", ["leads", "intents"])
def test_stream_inclusion_and_extraction_exclusion_both_filter_existing_events(monkeypatch, tmp_path, kind):
    async def check(pool):
        sup.append(tmp_path, "chat_synthetic", sup.message("m1"))
        await ingest(pool)
        await pool.execute("UPDATE source_events SET origin = 'live'")
        await pool.execute("UPDATE source_chats SET kind = 'p2p'")
        sub = dict(source_id="src", include_chats=[], exclude_chats=[], max_age_minutes=10080, max_events=100)

        async def picked():
            result = await subscriptions.extraction_window(
                pool, sub, output_kind=kind, from_seq=0, to_seq=100000, now=sup.NOW, own_apps=[])
            return [row["text"] for row in result["rows"]]

        async with v1_api(tmp_path / "api", pool) as call:
            status, answer = await call("leads.settings_put", {"enabled": True})
            assert status == 200, answer
            assert await picked() == ["hello"]
            # Exercise both operator controls, including each switch while the other excludes the chat.
            for operation, fields, expected in (
                ("message_stream.chat_update", {"included": False}, []),
                ("message_stream.chat_update", {"included": True}, ["hello"]),
                ("leads.set_chat", {"extraction": "excluded"}, []),
                ("message_stream.chat_update", {"included": False}, []),
                ("message_stream.chat_update", {"included": True}, []),
                ("message_stream.chat_update", {"included": False}, []),
                ("leads.set_chat", {"extraction": "included"}, []),
                ("message_stream.chat_update", {"included": True}, ["hello"]),
            ):
                status, answer = await call(operation, {"source_id": "src", "chat_id": "chat_synthetic", **fields})
                assert status == 200, answer
                assert await picked() == expected

    run_db(check, monkeypatch, setup=lambda p: setup(p, tmp_path), timeout=30)


def test_daily_retention_drops_only_expired_raw_bodies_and_preserves_text(monkeypatch, tmp_path):
    async def check(pool):
        old = sup.NOW - timedelta(days=31)
        sup.append(tmp_path, "chat_synthetic", sup.message("old_app", sent_at=old, sender_type="app"),
                   sup.message("boundary_app", sent_at=sup.NOW-timedelta(days=30), sender_type="app"),
                   sup.message("fresh_app", sender_type="app"), sup.message("old_user", sent_at=old))
        # Ingest earlier so retention, rather than ingest's age check, clears the expired body.
        await source_service.run_bridge_pass(await store.get_source("src", db=pool), db=pool, now=old)
        await pool.execute("UPDATE event_sources SET ingest_mode='off'")
        service = source_service.SourceService()
        await service.run_once(clock=lambda: sup.NOW)
        rows = {r["external_id"]: r for r in await pool.fetch("SELECT * FROM source_events")}
        assert rows["old_app"]["body"] is None and rows["old_app"]["body_dropped_at"] == sup.NOW
        assert all(rows[k]["body"] is not None for k in ("boundary_app", "fresh_app", "old_user"))
        assert all(r["text"] == "hello" for r in rows.values())
        assert (await store.get_source("src", db=pool))["retention_last_at"] == sup.NOW
        await service.run_once(clock=lambda: sup.NOW + timedelta(hours=1))
        assert (await store.get_source("src", db=pool))["retention_last_at"] == sup.NOW
        await store.save_source("src", {"body_retention_days": 1}, db=pool)
        await service.run_once(clock=lambda: sup.NOW + timedelta(days=1))
        assert await pool.fetchval("SELECT body IS NULL FROM source_events WHERE external_id='old_user'")

    run_db(check, monkeypatch, setup=lambda p: setup(p, tmp_path), timeout=30)


def test_retain_bodies_rechecks_extended_retention_days_between_batches(monkeypatch, tmp_path):
    async def check(pool):
        aged = sup.NOW - timedelta(days=45)
        sup.append(tmp_path, "chat_synthetic", *(sup.message(f"m{i}", sent_at=aged) for i in range(5)))
        await store.save_source("src", {"body_retention_days": 30}, db=pool)
        await source_service.run_bridge_pass(await store.get_source("src", db=pool), db=pool, now=aged)

        real_transaction = store.transaction
        batches = 0

        class _ExtendAfterFirstBatch:
            def __init__(self, db):
                self._inner = real_transaction(db)
                self._db = db

            async def __aenter__(self):
                return await self._inner.__aenter__()

            async def __aexit__(self, *exc):
                nonlocal batches
                await self._inner.__aexit__(*exc)
                batches += 1
                if batches == 1:
                    # Extend retention from 30 to 90 days before batch 2 starts.
                    await store.save_source("src", {"body_retention_days": 90}, db=self._db)

        monkeypatch.setattr(store, "transaction", _ExtendAfterFirstBatch)
        dropped = await store.retain_bodies("src", now=sup.NOW, db=pool, batch_size=2)
        assert dropped == 2
        kept = await pool.fetchval("SELECT count(*) FROM source_events WHERE source_id = 'src' AND body IS NOT NULL")
        cleared = await pool.fetchval("SELECT count(*) FROM source_events WHERE source_id = 'src' AND body IS NULL")
        assert (kept, cleared) == (3, 2)
        assert (await store.get_source("src", db=pool))["retention_last_at"] == sup.NOW

    run_db(check, monkeypatch, setup=lambda p: setup(p, tmp_path), timeout=30)


def test_delete_waits_for_an_ingest_chunk_then_removes_its_committed_event(monkeypatch, tmp_path):
    async def check(pool):
        sup.append(tmp_path, "chat_synthetic", sup.message("in_flight"))
        inserted, release = asyncio.Event(), asyncio.Event()
        real_insert = store.insert_events

        async def pause_after_insert(*args, **kwargs):
            result = await real_insert(*args, **kwargs)
            inserted.set()
            await release.wait()
            return result

        monkeypatch.setattr(store, "insert_events", pause_after_insert)
        writer = asyncio.create_task(ingest(pool))
        await inserted.wait()
        deletion = asyncio.create_task(store.delete_events("src", "message", message_id="in_flight", db=pool))
        # Prove the deletion cannot complete while the uncommitted chunk owns the mutation lock.
        done, _ = await asyncio.wait({deletion}, timeout=0.05)
        assert not done
        release.set()
        assert (await writer).events_new == 1
        assert (await deletion)["deleted"] == 1
        assert await pool.fetchval("SELECT count(*) FROM source_events") == 0

    run_db(check, monkeypatch, setup=lambda p: setup(p, tmp_path), timeout=30)


@pytest.mark.parametrize("scope", ["message", "range", "chat"])
def test_stream_deletion_detaches_intents_merged_into_deleted_targets(monkeypatch, tmp_path, scope):
    async def check(pool):
        sup.append(tmp_path, "chat_synthetic", sup.message("target_message"), sup.message("shared_message"))
        sup.append(tmp_path, "other_synthetic", sup.message("kept_message"))
        await ingest(pool)
        seqs = {row["external_id"]: row["seq"] for row in await pool.fetch("SELECT seq, external_id FROM source_events")}
        target = await leads_support.intent(pool, [seqs["target_message"]], source_id="src")
        # Both the merge target and another intent share the message that will be deleted.
        await pool.execute("INSERT INTO intent_sources (intent_id, event_seq) VALUES ($1, $2)",
                           target, seqs["shared_message"])
        shared = await leads_support.intent(pool, [seqs["shared_message"]], source_id="src",
                                            state="merged", merged_into=target)
        kept = await leads_support.intent(pool, [seqs["kept_message"]], source_id="src",
                                          state="merged", merged_into=target)
        options = {"message_id": "shared_message"} if scope == "message" else {"chat_id": "chat_synthetic"}
        if scope == "range":
            options.update(start=sup.NOW - timedelta(hours=1), end=sup.NOW)
        assert (await store.delete_events("src", scope, db=pool, **options))["deleted"] == (1 if scope == "message" else 2)
        assert await pool.fetchval("SELECT count(*) FROM intents WHERE id = ANY($1::bigint[])", [target, shared]) == 0
        assert dict(await pool.fetchrow("SELECT state, merged_into, handled_at FROM intents WHERE id = $1", kept)) == {
            "state": "pending", "merged_into": None, "handled_at": None}

    run_db(check, monkeypatch, setup=lambda p: setup(p, tmp_path), timeout=30)
