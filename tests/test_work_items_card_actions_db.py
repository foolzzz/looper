"""PostgreSQL integration tests for ``work_item_needs_you`` interactive card actions."""

from __future__ import annotations

from typing import Any

import pytest

from looper.agents import card_actions
from looper.agents import work_items as work_items_service
from looper.db import system_settings
from looper.db import work_items as db_work_items
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

BOT = "channel-lark_bot"
ASKER = "ou_asker123"
OTHER = "ou_other456"


def test_work_item_needs_you_card_end_to_end_db(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        # Default-off guard: when cards.actions.enabled is false, no card is created.
        await system_settings.put_settings({card_actions.ENABLED_KEY: "false"}, pool=pool)
        item, _created = await work_items_service.create_work_item(
            title="发布前需要你确认方案",
            summary="请确认是否按默认灰度发布。",
            status="needs_you",
            asks=[
                {
                    "id": "q1",
                    "question": "是否执行灰度发布？",
                    "options": [
                        {"key": "canary", "label": "按灰度发布"},
                        {"key": "hold", "label": "先暂缓"},
                    ],
                    "recommended_index": 0,
                    "multi_select": False,
                    "allow_free_text": True,
                }
            ],
            pool=pool,
        )
        assert await card_actions.work_item_needs_you_card(item, BOT, ASKER, pool=pool) is None

        # Enable cards and issue a card.
        await system_settings.put_settings({card_actions.ENABLED_KEY: "true"}, pool=pool)
        card = await card_actions.work_item_needs_you_card(item, BOT, ASKER, pool=pool)
        assert card is not None
        assert len(card.buttons) == 2

        # Wrong presser is refused.
        refused = await card_actions.press(card_actions.Press(BOT, OTHER, card.buttons[0].value, chat=ASKER))
        assert refused.level == "error"

        # Authorized press advances work item status and persists answer.
        ans = await card_actions.press(card_actions.Press(BOT, ASKER, card.buttons[0].value, chat=ASKER))
        assert ans.level == "success"
        assert ans.card is not None and ans.card.buttons == ()

        refreshed = (await db_work_items.get_item(item["item_id"], pool=pool))["item"]
        assert refreshed["status"] == "in_progress"
        assert refreshed["version"] == item["version"] + 1
        assert refreshed["answers"] == [{"ask_id": "q1", "selected": ["canary"], "free_text": ""}]

        # Duplicate click returns HANDLED idempotently.
        dup = await card_actions.press(card_actions.Press(BOT, ASKER, card.buttons[0].value, chat=ASKER))
        assert dup.toast == card_actions.HANDLED

    run_db(test, monkeypatch, timeout=30)
