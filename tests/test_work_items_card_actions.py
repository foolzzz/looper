"""Unit tests for ``work_item_needs_you`` interactive card actions (Lark / Telegram)."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import card_actions
from looper.db import card_actions as db_cards
from looper.db import work_items as db_work_items

BOT = "channel-lark_bot"
ASKER = "ou_asker123"
OTHER = "ou_other456"
CHAT = "oc_direct_chat"


def _sample_item(
    *,
    status: str = "needs_you",
    version: int = 2,
    asks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "item_id": "wi_a1b2c3d4e5f6",
        "title": "PR 测试连续失败 2 次，请选择处理方式",
        "summary": "自动化修复已达到上限，请决定下一步。",
        "status": status,
        "priority": "high",
        "manager_id": "manager",
        "version": version,
        "asks": asks
        if asks is not None
        else [
            {
                "id": "q1",
                "question": "希望如何继续处理这个 PR？",
                "options": [
                    {"key": "retry", "label": "继续排查", "description": "增加 1 次修复预算"},
                    {"key": "takeover", "label": "我来接管", "description": "暂停自动监控"},
                ],
                "recommended_index": 0,
                "multi_select": False,
                "allow_free_text": True,
            }
        ],
    }


def test_default_off_guard_and_preconditions(monkeypatch: pytest.MonkeyPatch) -> None:
    created = AsyncMock()
    monkeypatch.setattr(db_cards, "create", created)

    async def _run() -> None:
        monkeypatch.setattr(card_actions, "enabled", AsyncMock(return_value=False))
        assert await card_actions.work_item_needs_you_card(_sample_item(), BOT, CHAT) is None
        created.assert_not_awaited()

        monkeypatch.setattr(card_actions, "enabled", AsyncMock(return_value=True))
        # Non-button channel
        assert await card_actions.work_item_needs_you_card(_sample_item(), "web", CHAT) is None
        # Non-needs_you status
        assert await card_actions.work_item_needs_you_card(_sample_item(status="in_progress"), BOT, CHAT) is None
        # Empty asks
        assert await card_actions.work_item_needs_you_card(_sample_item(asks=[]), BOT, CHAT) is None
        created.assert_not_awaited()

    asyncio.run(_run())


def test_renders_recommended_button_and_strict_token_choice_value(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: dict[str, Any] = {}

    async def fake_create(**kwargs: Any) -> None:
        stored.update(kwargs)

    monkeypatch.setattr(card_actions, "enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(db_cards, "create", fake_create)

    async def _run() -> None:
        item = _sample_item()
        card = await card_actions.work_item_needs_you_card(item, BOT, CHAT, mention=ASKER, group=True)
        assert card is not None
        assert card.mention == ASKER
        assert len(card.buttons) == 2

        # Recommended option is primary and carries （推荐）
        assert card.buttons[0].style == "primary"
        assert "推荐" in card.buttons[0].label
        assert card.buttons[1].style == "default"
        assert "推荐" not in card.buttons[1].label

        # Button values strictly follow <token>:<ask_id>:<option_key>
        tok = card.token
        assert card.buttons[0].value == f"{tok}:q1:retry"
        assert card.buttons[1].value == f"{tok}:q1:takeover"

        # Persisted metadata
        assert stored["kind"] == "work_item_needs_you"
        assert stored["subject"] == item["item_id"]
        assert stored["payload"]["expected_version"] == 2
        assert stored["allowed"] == [ASKER]

        # Lark 2.0 JSON format renders cleanly
        lark_json = card_actions.lark_card(card)
        assert lark_json["schema"] == "2.0"
        assert any(el["tag"] == "column_set" for el in lark_json["body"]["elements"])

    asyncio.run(_run())


def test_press_submits_answer_with_optimistic_lock_and_idempotency(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, dict[str, Any]] = {}

    async def fake_create(**kwargs: Any) -> None:
        store[kwargs["token"]] = {
            **kwargs,
            "handled_at": None,
            "expired": False,
            "message_id": None,
        }

    async def fake_get(token: str, **_kwargs: Any) -> dict[str, Any] | None:
        return store.get(token)

    async def fake_claim(token: str, *, by: str | None, via: str, choice: str | None, outcome: str, **_kwargs: Any):
        row = store.get(token)
        if row is None or row["handled_at"] is not None:
            return None
        row["handled_at"] = "2026-12-27T00:00:00Z"
        row["handled_by"] = by
        row["handled_via"] = via
        row["choice"] = choice
        row["outcome"] = outcome
        return db_cards.ClaimedCard(row["chat"])

    async def fake_finish(token: str, outcome: str, **_kwargs: Any) -> None:
        if token in store:
            store[token]["outcome"] = outcome

    item = _sample_item()
    answer_mock = AsyncMock(return_value=({**item, "status": "in_progress", "version": 3}, {"event_id": 1}, True))

    monkeypatch.setattr(card_actions, "enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(db_cards, "create", fake_create)
    monkeypatch.setattr(db_cards, "get", fake_get)
    monkeypatch.setattr(db_cards, "claim", fake_claim)
    monkeypatch.setattr(db_cards, "finish", fake_finish)
    monkeypatch.setattr(db_work_items, "get_item", AsyncMock(return_value={"item": item}))
    from looper.agents import work_items as work_items_service
    monkeypatch.setattr(work_items_service, "answer_work_item", answer_mock)

    async def _run() -> None:
        card = await card_actions.work_item_needs_you_card(item, BOT, ASKER)
        assert card is not None

        # Unauthorized presser is rejected before claiming
        refused = await card_actions.press(card_actions.Press(BOT, OTHER, card.buttons[0].value, chat=ASKER))
        assert refused.level == "error"
        assert refused.toast == card_actions.NOT_ALLOWED["work_item_needs_you"]
        assert store[card.token]["handled_at"] is None
        answer_mock.assert_not_awaited()

        # Authorized presser succeeds
        ans = await card_actions.press(card_actions.Press(BOT, ASKER, card.buttons[0].value, chat=ASKER))
        assert ans.level == "success"
        assert ans.card is not None and ans.card.buttons == ()
        assert "已唤醒继续执行" in ans.card.text
        assert store[card.token]["outcome"] == "ok"

        answer_mock.assert_awaited_once()
        args, kwargs = answer_mock.call_args
        assert args[0] == item["item_id"]
        assert args[1] == [{"ask_id": "q1", "selected": ["retry"]}]
        assert kwargs["expected_version"] == 2
        assert kwargs["via"] == "lark"

        # Second click is idempotently rejected as HANDLED without re-submitting
        second = await card_actions.press(card_actions.Press(BOT, ASKER, card.buttons[0].value, chat=ASKER))
        assert second.toast == card_actions.HANDLED
        assert answer_mock.await_count == 1

    asyncio.run(_run())


def test_press_rejects_stale_version_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, dict[str, Any]] = {}

    async def fake_create(**kwargs: Any) -> None:
        store[kwargs["token"]] = {**kwargs, "handled_at": None, "expired": False, "message_id": None}

    async def fake_get(token: str, **_kwargs: Any) -> dict[str, Any] | None:
        return store.get(token)

    async def fake_claim(token: str, **kwargs: Any):
        row = store.get(token)
        if row is None or row["handled_at"] is not None:
            return None
        row["handled_at"] = "2026-12-27T00:00:00Z"
        row["outcome"] = kwargs["outcome"]
        return db_cards.ClaimedCard(row["chat"])

    item_v2 = _sample_item(version=2)
    item_v3 = _sample_item(version=3)
    answer_mock = AsyncMock()

    monkeypatch.setattr(card_actions, "enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(db_cards, "create", fake_create)
    monkeypatch.setattr(db_cards, "get", fake_get)
    monkeypatch.setattr(db_cards, "claim", fake_claim)
    monkeypatch.setattr(db_work_items, "get_item", AsyncMock(return_value={"item": item_v3}))
    from looper.agents import work_items as work_items_service
    monkeypatch.setattr(work_items_service, "answer_work_item", answer_mock)

    async def _run() -> None:
        card = await card_actions.work_item_needs_you_card(item_v2, BOT, ASKER)
        assert card is not None
        ans = await card_actions.press(card_actions.Press(BOT, ASKER, card.buttons[0].value, chat=ASKER))
        assert ans.level == "warning"
        assert ans.toast == card_actions.STALE
        assert ans.card is not None and ans.card.buttons == ()
        assert store[card.token]["outcome"] == "stale"
        answer_mock.assert_not_awaited()

    asyncio.run(_run())
