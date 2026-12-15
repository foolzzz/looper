"""Unit and runtime tests for Mode A incremental browser snapshot deltas."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from looper.agents.browser import audit, browser_settings
from looper.agents.browser.driver import NavigationResult, RawSnapshot
from looper.agents.browser.policy import ElementFacts
from looper.agents.browser.sessions import BrowserCaller, BrowserRuntime
from looper.agents.browser.snapshot import compute_snapshot_delta
from looper.agents.browser.tools import BY_NAME


def test_compute_snapshot_delta_first_snapshot_returns_full() -> None:
    curr = "Title: Home\nURL: https://app.example.test/\n[ref=e1] button \"Save\""
    text, is_delta = compute_snapshot_delta(
        "",
        curr,
        prev_url="",
        curr_url="https://app.example.test/",
    )
    assert is_delta is False
    assert text == curr


def test_compute_snapshot_delta_url_change_returns_full() -> None:
    prev = "Title: Page A\nURL: https://app.example.test/a\n[ref=e1] button \"Next\""
    curr = "Title: Page B\nURL: https://app.example.test/b\n[ref=e1] button \"Next\""
    text, is_delta = compute_snapshot_delta(
        prev,
        curr,
        prev_url="https://app.example.test/a",
        curr_url="https://app.example.test/b",
    )
    assert is_delta is False
    assert text == curr


def test_compute_snapshot_delta_preserves_refs_and_emits_compact_diff() -> None:
    prev = "\n".join([
        "Title: Dashboard",
        "URL: https://app.example.test/dash",
        '[ref=e1] heading "Overview"',
        '[ref=e2] button "Refresh"',
        '[ref=e3] status "Pending: 2"',
        '[ref=e4] link "Docs" href=/docs',
        '[ref=e5] button "Export"',
    ])
    curr = "\n".join([
        "Title: Dashboard",
        "URL: https://app.example.test/dash",
        '[ref=e1] heading "Overview"',
        '[ref=e2] button "Refresh"',
        '[ref=e3] status "Pending: 3"',
        '[ref=e4] link "Docs" href=/docs',
        '[ref=e5] button "Export"',
        '[ref=e6] banner "Updated"',
    ])
    text, is_delta = compute_snapshot_delta(
        prev,
        curr,
        prev_url="https://app.example.test/dash",
        curr_url="https://app.example.test/dash",
    )
    assert is_delta is True
    assert "unchanged: 6" in text
    assert '- [ref=e3] status "Pending: 2"' in text
    assert '+ [ref=e3] status "Pending: 3"' in text
    assert '+ [ref=e6] banner "Updated"' in text
    assert '[ref=e1] heading "Overview"' not in text
    assert '[ref=e2] button "Refresh"' not in text


def test_compute_snapshot_delta_identical_page_reports_zero_changes() -> None:
    page = "Title: Same\nURL: https://app.example.test/x\n[ref=e1] button \"OK\""
    text, is_delta = compute_snapshot_delta(
        page,
        page,
        prev_url="https://app.example.test/x",
        curr_url="https://app.example.test/x",
    )
    assert is_delta is True
    assert "unchanged: 3" in text
    assert "added: 0" in text
    assert "removed: 0" in text


def test_compute_snapshot_delta_high_churn_falls_back_to_full() -> None:
    prev = "\n".join(f'[ref=e{i}] item "Old {i}"' for i in range(1, 11))
    # 7 out of 10 lines replaced => 70% churn > 60% threshold -> full snapshot.
    curr = "\n".join(
        [*(f'[ref=e{i}] item "Old {i}"' for i in range(1, 4)), *(f'[ref=e{i}] item "New {i}"' for i in range(4, 11))]
    )
    text, is_delta = compute_snapshot_delta(
        prev,
        curr,
        prev_url="https://app.example.test/list",
        curr_url="https://app.example.test/list",
        churn_threshold=0.6,
    )
    assert is_delta is False
    assert text == curr

    # Exactly 60% churn (4 unchanged out of 10) stays within threshold -> delta.
    curr_at_threshold = "\n".join(
        [*(f'[ref=e{i}] item "Old {i}"' for i in range(1, 5)), *(f'[ref=e{i}] item "New {i}"' for i in range(5, 11))]
    )
    delta_text, is_delta_at_threshold = compute_snapshot_delta(
        prev,
        curr_at_threshold,
        prev_url="https://app.example.test/list",
        curr_url="https://app.example.test/list",
        churn_threshold=0.6,
    )
    assert is_delta_at_threshold is True
    assert "unchanged: 4" in delta_text


def test_browser_snapshot_tool_schema_exposes_optional_delta_flag() -> None:
    spec = BY_NAME["browser_snapshot"]
    props = spec.schema["properties"]
    assert "delta" in props
    assert props["delta"]["type"] == "boolean"
    assert "delta" not in spec.schema.get("required", [])


class _MutableFakeDriver:
    def __init__(self) -> None:
        self.url = "https://app.example.test/board"
        self.title = "Board"
        self.elements: tuple[ElementFacts, ...] = ()

    async def open_tab(self, owner_key: str, url: str) -> NavigationResult:
        del owner_key
        self.url = url
        return NavigationResult(tab_id="tab-1", url=self.url, title=self.title, status_code=200)

    async def navigate(self, owner_key: str, tab_id: str, url: str) -> NavigationResult:
        del owner_key
        self.url = url
        return NavigationResult(tab_id=tab_id, url=self.url, title=self.title, status_code=200)

    async def current_url(self, owner_key: str, tab_id: str) -> str:
        del owner_key, tab_id
        return self.url

    async def snapshot(self, owner_key: str, tab_id: str) -> RawSnapshot:
        del owner_key, tab_id
        return RawSnapshot(url=self.url, title=self.title, elements=self.elements)

    async def list_tabs(self, owner_key: str) -> list[dict[str, str]]:
        del owner_key
        return [{"tab": "tab-1", "url": self.url, "title": self.title}]

    async def close_tab(self, owner_key: str, tab_id: str) -> None:
        del owner_key, tab_id

    async def blank_or_close_tab(self, owner_key: str, tab_id: str) -> None:
        del owner_key, tab_id

    async def close_session_tabs(self, owner_key: str) -> None:
        del owner_key

    async def close(self) -> None:
        return None


def test_runtime_browser_snapshot_delta_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = {
        "id": "profile-a",
        "directory": "browser/profile-a",
        "login_state": "logged_in",
        "login_url": None,
        "login_hosts": [],
        "allowed_hosts": ["app.example.test"],
        "write_hosts": [],
        "write_policy": "read_only",
        "external_web": False,
    }
    action_seq = [0]

    async def _ensure_profile(pool: Any = None) -> dict[str, Any]:
        del pool
        return dict(profile)

    async def _create_session(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        return {"id": 1}

    async def _insert_action(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        action_seq[0] += 1
        return {"id": action_seq[0]}

    async def _noop(*args: Any, **kwargs: Any) -> None:
        del args, kwargs

    monkeypatch.setattr(browser_settings, "enabled", lambda: True)
    monkeypatch.setattr(audit, "ensure_profile", _ensure_profile)
    monkeypatch.setattr(audit, "create_session", _create_session)
    monkeypatch.setattr(audit, "insert_action", _insert_action)
    monkeypatch.setattr(audit, "update_action_result", _noop)
    monkeypatch.setattr(audit, "update_session_counters", _noop)
    monkeypatch.setattr(audit, "close_session", _noop)

    driver = _MutableFakeDriver()
    driver.elements = tuple(
        ElementFacts(ref=f"e{i}", role="button", tag="button", name=f"Item {i}") for i in range(1, 9)
    )
    runtime = BrowserRuntime(tmp_path, driver=driver)  # type: ignore[arg-type]
    caller = BrowserCaller(owner_key="mgr:delta-test", initiator="manager_turn")

    async def run() -> None:
        opened = await runtime.call(caller, "browser_open", {"url": "https://app.example.test/board"})
        assert opened["ok"] is True
        tab = opened["tab"]

        # First snapshot with delta=True still returns full snapshot.
        first = await runtime.call(caller, "browser_snapshot", {"tab": tab, "delta": True})
        assert first["ok"] is True
        assert first["is_delta"] is False
        assert "[e1]" in first["content"]
        assert "[UNTRUSTED WEB CONTENT" in first["content"]

        # Minor change (1 of 8 elements) with delta=True returns compact delta.
        driver.elements = (
            *driver.elements[:2],
            ElementFacts(ref="e3", role="button", tag="button", name="Item 3 Updated"),
            *driver.elements[3:],
        )
        second = await runtime.call(caller, "browser_snapshot", {"tab": tab, "delta": True})
        assert second["ok"] is True
        assert second["is_delta"] is True
        assert "unchanged:" in second["content"]
        assert '- [e3] button "Item 3"' in second["content"]
        assert '+ [e3] button "Item 3 Updated"' in second["content"]
        assert '[e1] button "Item 1"' not in second["content"]
        assert "[UNTRUSTED WEB CONTENT" in second["content"]

        # Default (delta omitted) always returns full snapshot.
        full_default = await runtime.call(caller, "browser_snapshot", {"tab": tab})
        assert full_default["ok"] is True
        assert full_default["is_delta"] is False
        assert '[e1] button "Item 1"' in full_default["content"]

        # URL change forces full snapshot even when delta=True.
        nav = await runtime.call(caller, "browser_navigate", {"tab": tab, "url": "https://app.example.test/other"})
        assert nav["ok"] is True
        after_nav = await runtime.call(caller, "browser_snapshot", {"tab": tab, "delta": True})
        assert after_nav["ok"] is True
        assert after_nav["is_delta"] is False
        assert '[e1] button "Item 1"' in after_nav["content"]

    asyncio.run(run())
