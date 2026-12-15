"""Fail-closed Mode C dangerous shortcut guard tests (policy, service RPC, and tool runner)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from looper.agents.browser import browser_settings
from looper.agents.browser.desktop.client import DesktopClient
from looper.agents.browser.desktop.fake_driver import SimulatedDesktopDriver
from looper.agents.browser.desktop.policy import is_blocked_key_combo, normalize_key_combo
from looper.agents.browser.desktop.service import DesktopService
from looper.agents.browser.desktop.tools import DesktopCaller, DesktopSession, DesktopToolRunner


def _socket() -> Path:
    return Path("/tmp") / f"looper-desktop-shortcut-{uuid.uuid4().hex[:8]}.sock"


@pytest.mark.parametrize(
    "combo",
    [
        "cmd+q",
        "command+q",
        "meta+q",
        "ctrl+cmd+q",
        "cmd+alt+esc",
        "cmd+option+esc",
        "cmd+shift+q",
        "alt+f4",
        # Case, whitespace, order, hyphen, and macOS symbol variants
        "CMD + Q",
        "Command-Q",
        "q+meta",
        "Option+Command+Escape",
        "shift+cmd+q",
        "Ctrl+Command+Q",
        "⌘Q",
        "⌃⌘Q",
        "⌘⌥⎋",
        "⌘⇧Q",
        ["cmd", "q"],
        ["Command", "Option", "Escape"],
        ("ctrl", "meta", "q"),
        ("alt", "F4"),
        ["cmd", "shift", "q"],
    ],
)
def test_is_blocked_key_combo_rejects_dangerous_shortcuts(combo: str | list[str] | tuple[str, ...]) -> None:
    assert is_blocked_key_combo(combo) is True


@pytest.mark.parametrize(
    "safe_combo",
    [
        "Enter",
        "Return",
        "Tab",
        "Escape",
        "Space",
        "ArrowDown",
        "cmd+c",
        "cmd+v",
        "cmd+s",
        "ctrl+a",
        ["cmd", "c"],
        ("shift", "tab"),
        "",
        None,
    ],
)
def test_is_blocked_key_combo_allows_safe_keys(safe_combo: str | list[str] | tuple[str, ...] | None) -> None:
    assert is_blocked_key_combo(safe_combo) is False


def test_is_blocked_key_combo_fails_closed_on_malformed_sequence() -> None:
    assert normalize_key_combo([123]) is None  # type: ignore[list-item]
    assert is_blocked_key_combo([123]) is True  # type: ignore[list-item]


@pytest.mark.parametrize(
    "act_payload",
    [
        {"action": "press", "key": "cmd+q"},
        {"action": "press", "key": "command+q"},
        {"action": "press", "key": "meta+q"},
        {"action": "press", "key": "ctrl+cmd+q"},
        {"action": "press", "key": "cmd+alt+esc"},
        {"action": "press", "key": "cmd+option+esc"},
        {"action": "press", "key": "cmd+shift+q"},
        {"action": "press", "key": "alt+f4"},
        {"action": "press", "key": "q", "modifiers": ["cmd"]},
        {"action": "hotkey", "keys": ["cmd", "q"]},
        {"action": "hotkey", "keys": "cmd+option+esc"},
    ],
)
def test_desktop_service_blocks_dangerous_shortcut_before_driver(
    tmp_path: Path, act_payload: dict[str, object]
) -> None:
    sock = _socket()
    drv = SimulatedDesktopDriver()
    svc = DesktopService(
        sock,
        drv,
        lease_dir=tmp_path / "lease",
        audit_dir=tmp_path / "audit",
        enabled=True,
    )
    svc.start()
    try:
        client = DesktopClient(sock)
        assert client.open_session().code == "ok"
        assert client.request("grant", {"bundle_id": "com.example.Notes", "scope": "read"}).code == "ok"
        assert (
            client.request("grant", {"bundle_id": "com.example.Notes", "scope": "control", "turn_id": "t1"}).code
            == "ok"
        )
        obs = client.request("observe", {"bundle_id": "com.example.Notes"})
        assert obs.code == "ok"
        obs_id = obs.body["observation_id"]

        resp = client.request(
            "act",
            {
                "observation_id": obs_id,
                "ref": "e1",
                "turn_id": "t1",
                **act_payload,
            },
        )
        assert resp.code == "dangerous_shortcut"
        assert resp.body["reason"] == "dangerous_shortcut"
        assert drv.applied_actions == []
    finally:
        svc.close()
        sock.unlink(missing_ok=True)


def test_desktop_tool_runner_blocks_dangerous_shortcut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "enabled", lambda: True)
    monkeypatch.setattr(browser_settings, "desktop_enabled", lambda: True)

    sock = _socket()
    drv = SimulatedDesktopDriver()
    svc = DesktopService(
        sock,
        drv,
        lease_dir=tmp_path / "lease",
        audit_dir=tmp_path / "audit",
        enabled=True,
    )
    svc.start()
    try:
        caller = DesktopCaller(role="manager", operator_present=True, is_default_manager=True)
        session = DesktopSession(caller=caller, client=DesktopClient(sock), turn_id="t1")
        runner = DesktopToolRunner(session)
        assert runner.call("desktop_open_session")["status"] == "ok"

        res = runner.call(
            "desktop_press",
            {"observation_id": "obs-any", "ref": "e1", "key": "cmd+q"},
        )
        assert res["status"] == "error"
        assert res["code"] == "dangerous_shortcut"
        assert drv.applied_actions == []
    finally:
        svc.close()
        sock.unlink(missing_ok=True)
