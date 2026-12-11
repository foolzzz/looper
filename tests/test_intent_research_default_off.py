"""Research is off until the operator turns it on; off, it writes nothing and the existing intent paths read as before."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import intent_research, intents
from looper.db import system_settings
from tests import leads_support as leads
from tests.db_support import DSN, run_db
from tests.subscription_support import add, source

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
NOW = datetime.now(timezone.utc)


def test_a_fresh_installation_has_research_off_and_a_request_writes_nothing(monkeypatch):
    async def check(pool):
        await source(pool)
        seq = await add(pool, "Please look into the login error", sent_at=NOW)
        lead_id = await leads.lead(pool, [seq])
        assert await intent_research.settings_get(db=pool) == {
            "enabled": False, "budget_usd": 3.0, "day_max": 10, "concurrent_max": 2}
        # Leads and intents on is not enough: research has its own switch.
        await system_settings.put_settings({"leads.enabled": "true", "intents.enabled": "true"}, pool=pool)
        publish = AsyncMock()
        result = await intent_research.research_intent(lead_id=lead_id, db=pool, platform=SimpleNamespace(
            bus=SimpleNamespace(publish=publish)))
        assert (result["outcome"], result["reason"]) == ("refused", "off")
        assert [await pool.fetchval(f"SELECT count(*) FROM {t}") for t in ("intents", "tasks")] == [0, 0]
        assert publish.await_count == 0
        assert await pool.fetchval("SELECT count(*) FROM system_settings WHERE key LIKE 'intents.research.%'") == 0
    run_db(check, monkeypatch)


def test_existing_intents_keep_their_kind_and_the_ordinary_stats_shape(monkeypatch):
    async def check(pool):
        await source(pool)
        seq = await add(pool, "Synthetic", sent_at=NOW)
        iid = await leads.intent(pool, [seq])
        assert await pool.fetchval("SELECT via FROM intents WHERE id=$1", iid) == "subscription"
        assert await pool.fetchval("SELECT research_task_id FROM intents WHERE id=$1", iid) is None
        stats = await intents.stats(db=pool)
        assert [row["key"] for row in stats["types"]][:1] == ["alert_triage"]
        assert set(stats) == {"days", "types"}  # as before: the research figures come with research
        await system_settings.put_settings({intent_research.ENABLED_KEY: "true"}, pool=pool)
        assert (await intents.stats(db=pool))["research"] == {
            "started": 0, "cost_p50_usd": None, "cost_p95_usd": None, "built": 0, "build_rate": None}
    run_db(check, monkeypatch)
