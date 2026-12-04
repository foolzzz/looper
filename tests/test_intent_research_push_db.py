"""An intent made for a lead is never offered unasked: not pushed, not listed as waiting, not a target or a hint for the
intents run. Each check has a positive control: the same row made by a subscription is."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from looper.agents import extraction
from looper.db import attention
from tests.db_support import DSN, run_db
from tests.test_intent_push_db import setup

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
NOW = datetime.now(timezone.utc)


@pytest.mark.parametrize("via,pushed", [("subscription", 1), ("lead", 0)])
def test_a_lead_made_intent_is_not_pushed_even_with_a_confirmed_target(monkeypatch, via, pushed):
    async def check(pool):
        env = await setup(pool, monkeypatch)
        await env.create(created_at=NOW, via=via)
        await env.service.run_once()
        assert len(env.channels.posts) == pushed
        assert await pool.fetchval("SELECT count(*) FROM intent_posts") == pushed
    run_db(check, monkeypatch)


@pytest.mark.parametrize("via,listed", [("subscription", 1), ("lead", 0)])
def test_a_lead_made_intent_is_not_listed_as_waiting(monkeypatch, via, listed):
    async def check(pool):
        env = await setup(pool, monkeypatch)
        await env.create(created_at=NOW, via=via)
        rows, total = await attention.pending_intents(10, db=pool)
        assert (len(rows), total) == (listed, listed)
        assert (await attention.earliest_pending_intent(db=pool) is not None) == bool(listed)
    run_db(check, monkeypatch)


@pytest.mark.parametrize("via,offered", [("subscription", 1), ("lead", 0)])
def test_a_lead_made_intent_is_not_offered_as_a_recent_intent_to_merge_into(monkeypatch, via, offered):
    async def check(pool):
        env = await setup(pool, monkeypatch)
        await env.create(created_at=NOW, via=via)
        async with pool.acquire() as conn:
            assert len(await extraction.recent_intents(conn, "stream", now=NOW)) == offered
    run_db(check, monkeypatch)


def test_the_via_check_takes_lead_and_nothing_else(monkeypatch):
    async def check(pool):
        env = await setup(pool, monkeypatch)
        await env.create(created_at=NOW, via="lead")
        with pytest.raises(Exception, match="intents_via_check"):
            await env.create(created_at=NOW, via="other")
        await env.create(created_at=NOW, via="lead", lead_id=None)  # many without a lead are allowed
    run_db(check, monkeypatch)
