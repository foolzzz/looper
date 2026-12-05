"""A Manager skipped because the enabled limit is reached becomes one typed needs-you item, not only a log line.

The alert state is in-memory code (nothing is stored): it exists while at least one enabled Manager is kept from
running, and clears as soon as that is no longer true. No database.
"""

import pytest

from looper.agents import attention, manager_limit_alerts, manager_limit_settings


@pytest.fixture(autouse=True)
def clean_alerts():
    manager_limit_alerts.reset()
    yield
    manager_limit_alerts.reset()


def test_no_alert_means_the_section_is_off():
    assert manager_limit_alerts.skipped_items() == []

    async def check():
        read = await attention.read_section("manager_limit")
        assert read["state"] == "off" and read["count"] == 0
        assert await attention.earliest("manager_limit") is None
    import asyncio
    asyncio.run(check())


def test_one_aggregated_item_covers_every_skipped_manager():
    manager_limit_alerts.mark_skipped("manager-a", 2)
    manager_limit_alerts.mark_skipped("manager-b", 2)
    assert [item["manager_id"] for item in manager_limit_alerts.skipped_items()] == ["manager-a", "manager-b"]

    async def check():
        read = await attention.read_section("manager_limit")
        assert read["state"] == "ok" and read["count"] == 1 and len(read["pending"]) == 1
        item = read["pending"][0]
        assert item["key"] == "manager_limit:skipped"
        assert item["facts"]["limit"] == 2
        assert item["facts"]["skipped"] == ["manager-a", "manager-b"]
        assert item["href"] == "#settings/managers"
        summary = attention.summary_text(await attention.collect())
        assert "manager-a" in summary and "manager-b" in summary and "2" in summary
    import asyncio
    asyncio.run(check())


def test_the_item_clears_when_no_manager_is_skipped_anymore():
    manager_limit_alerts.mark_skipped("manager-a", 2)
    manager_limit_alerts.mark_skipped("manager-b", 2)
    manager_limit_alerts.clear("manager-a")

    async def check():
        read = await attention.read_section("manager_limit")
        assert read["count"] == 1 and read["pending"][0]["facts"]["skipped"] == ["manager-b"]
        manager_limit_alerts.clear("manager-b")
        read = await attention.read_section("manager_limit")
        assert read["state"] == "off"
    import asyncio
    asyncio.run(check())


def test_marking_the_same_manager_twice_keeps_one_entry():
    manager_limit_alerts.mark_skipped("manager-a", 2)
    manager_limit_alerts.mark_skipped("manager-a", 2)
    assert manager_limit_alerts.skipped_items() == [
        {"manager_id": "manager-a", "limit": 2}]


def test_the_kind_is_not_acknowledgeable_it_waits_for_a_decision():
    from looper.agents import attention_acks

    assert "manager_limit" in attention_acks.NOT_ACKABLE
    assert "manager_limit" not in attention_acks.ACKABLE
    assert manager_limit_settings.DEFAULT_LIMIT == 8
