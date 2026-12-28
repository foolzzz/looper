"""Unit tests for ``browser.annotation_updated`` SSE broadcasts (N2 Track B)."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents.broadcast import Broadcaster
from looper.agents.v1_domains import browser_annotations as v1_browser_annotations


def _ops_map() -> dict[str, Any]:
    return {op.operation_id: op for op in v1_browser_annotations.OPERATIONS}


def test_annotation_create_update_inject_broadcast_sse_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broadcaster = Broadcaster()
    sub = broadcaster.subscribe_events(task_id="*")
    server = SimpleNamespace(_runtime_root=None, _live_workers=None, _broadcaster=broadcaster)
    ops = _ops_map()

    fake_ann = {
        "annotation_id": "bta_a1b2c3d4e5f6",
        "tab_id": "ebt_0123456789ab",
        "worktree_key": "feat/checkout-ui",
        "session_key": "sess-checkout",
        "selection_mode": "element",
        "page_url": "http://localhost:3000/checkout",
        "page_title": "Checkout",
        "css_selector": "#pay-btn",
        "ax_role": "button",
        "ax_name": "Pay now",
        "snapshot_ref": None,
        "element_text_excerpt": "Pay now",
        "viewport_rect": {"x": 10, "y": 20, "width": 120, "height": 40},
        "crop_screenshot_path": "",
        "severity": "bug",
        "comment_text": "Align button with total price",
        "status": "open",
        "created_by": "operator",
        "consumed_by_session": None,
        "consumed_by_dispatch": None,
        "consumed_at": None,
        "created_at": "2026-12-28T10:15:00+00:00",
        "updated_at": "2026-12-28T10:15:00+00:00",
    }

    async def fake_create(**_kwargs: Any) -> dict[str, Any]:
        return dict(fake_ann)

    async def fake_update(_ann_id: str, **kwargs: Any) -> dict[str, Any]:
        updated = dict(fake_ann)
        if kwargs.get("status"):
            updated["status"] = kwargs["status"]
        if kwargs.get("comment_text"):
            updated["comment_text"] = kwargs["comment_text"]
        return updated

    async def fake_inject(**_kwargs: Any) -> dict[str, Any]:
        return {
            "injected_count": 1,
            "annotation_ids": ["bta_a1b2c3d4e5f6"],
            "delivery_channel": "live_worker",
            "target_dispatch_id": "lw_001",
            "target_task_id": "task_001",
            "target_session_key": "sess-checkout",
            "consumed_at": "2026-12-28T10:16:00+00:00",
            "message_preview": "[OPERATOR PAGE ANNOTATIONS] ...",
        }

    monkeypatch.setattr(v1_browser_annotations.browser_annotations, "create_annotation", fake_create)
    monkeypatch.setattr(v1_browser_annotations.browser_annotations, "update_annotation", fake_update)
    monkeypatch.setattr(v1_browser_annotations.browser_annotations, "inject_annotations", fake_inject)

    async def check() -> None:
        t0 = time.perf_counter()
        await v1_browser_annotations.run(
            server,
            ops["browser.annotation_create"],
            {
                "tab_id": "ebt_0123456789ab",
                "worktree_key": "feat/checkout-ui",
                "page_url": "http://localhost:3000/checkout",
                "comment_text": "Align button with total price",
            },
            principal=None,
            headers={},
        )
        _eid1, tid1, ev1 = sub.get_nowait()
        assert tid1 == "*"
        assert ev1["type"] == "browser.annotation_updated"
        assert ev1["action"] == "created"
        assert ev1["worktree_key"] == "feat/checkout-ui"
        assert ev1["tab_id"] == "ebt_0123456789ab"
        assert ev1["annotation_ids"] == ["bta_a1b2c3d4e5f6"]
        assert ev1["status"] == "open"
        assert ev1["delivery_channel"] == "none"

        await v1_browser_annotations.run(
            server,
            ops["browser.annotation_update"],
            {"annotation_id": "bta_a1b2c3d4e5f6", "status": "dismissed"},
            principal=None,
            headers={},
        )
        _eid2, _tid2, ev2 = sub.get_nowait()
        assert ev2["type"] == "browser.annotation_updated"
        assert ev2["action"] == "updated"
        assert ev2["status"] == "dismissed"

        await v1_browser_annotations.run(
            server,
            ops["browser.annotation_inject"],
            {
                "annotation_ids": ["bta_a1b2c3d4e5f6"],
                "tab_id": "ebt_0123456789ab",
                "worktree_key": "feat/checkout-ui",
            },
            principal=None,
            headers={},
        )
        _eid3, tid3, ev3 = sub.get_nowait()
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 2000
        assert tid3 == "task_001"
        assert ev3["type"] == "browser.annotation_updated"
        assert ev3["action"] == "injected"
        assert ev3["status"] == "consumed"
        assert ev3["delivery_channel"] == "live_worker"
        assert ev3["target_dispatch_id"] == "lw_001"
        assert ev3["consumed_at"] == "2026-12-28T10:16:00+00:00"
        assert ev3["annotation_ids"] == ["bta_a1b2c3d4e5f6"]

    try:
        asyncio.run(check())
    finally:
        broadcaster.unsubscribe_events(sub, task_id="*")


def test_annotation_inject_zero_count_does_not_broadcast_and_broadcaster_error_is_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, dict[str, Any], str]] = []

    class _RecorderBroadcaster:
        def publish_topic(self, topic: str, payload: dict[str, Any], *, task_id: str = "*") -> str:
            events.append((topic, payload, task_id))
            return "ev:1"

    class _FailingBroadcaster:
        def publish_topic(self, topic: str, payload: dict[str, Any], *, task_id: str = "*") -> str:
            raise RuntimeError("broadcaster down")

    async def fake_inject_empty(**_kwargs: Any) -> dict[str, Any]:
        return {
            "injected_count": 0,
            "annotation_ids": [],
            "delivery_channel": "none",
            "target_dispatch_id": None,
            "target_task_id": None,
            "target_session_key": None,
            "consumed_at": None,
            "message_preview": "",
        }

    async def fake_create(**_kwargs: Any) -> dict[str, Any]:
        return {
            "annotation_id": "bta_err000000001",
            "tab_id": "ebt_0123456789ab",
            "worktree_key": "feat/ui",
            "status": "open",
        }

    monkeypatch.setattr(v1_browser_annotations.browser_annotations, "inject_annotations", fake_inject_empty)
    monkeypatch.setattr(v1_browser_annotations.browser_annotations, "create_annotation", fake_create)
    ops = _ops_map()

    async def check() -> None:
        res = await v1_browser_annotations.run(
            SimpleNamespace(_broadcaster=_RecorderBroadcaster()),
            ops["browser.annotation_inject"],
            {"worktree_key": "feat/ui"},
            principal=None,
            headers={},
        )
        assert res["injected_count"] == 0
        assert events == []

        created = await v1_browser_annotations.run(
            SimpleNamespace(_broadcaster=_FailingBroadcaster()),
            ops["browser.annotation_create"],
            {
                "tab_id": "ebt_0123456789ab",
                "worktree_key": "feat/ui",
                "page_url": "http://localhost:3000",
                "comment_text": "Still succeeds even if SSE fails",
            },
            principal=None,
            headers={},
        )
        assert created["annotation"]["annotation_id"] == "bta_err000000001"

    asyncio.run(check())
