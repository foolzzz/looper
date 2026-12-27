"""Tests for Track D Mode C background delivery: default-off gate, get_app_state, wait, and postToPid invariants."""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from looper.agents.browser import browser_settings
from looper.agents.browser.desktop.fake_driver import SimulatedDesktopDriver
from looper.agents.browser.desktop.macos_driver import HELPER_SOURCE
from looper.agents.browser.desktop.service import ACTIVE_INDICATOR, DesktopService
from looper.agents.browser.desktop.tools import (
    DESKTOP_BACKGROUND_V2_TOOL_NAMES,
    DESKTOP_TOOL_NAMES,
    TOOL_PRIORITY_CONTRACT,
    DesktopCaller,
    DesktopSession,
    DesktopToolRunner,
    desktop_tools_for,
)


def _socket() -> Path:
    return Path("/tmp") / f"looper-desktop-bg-{uuid.uuid4().hex[:8]}.sock"


@pytest.fixture(autouse=True)
def _reset_browser_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "_enabled", False)
    monkeypatch.setattr(browser_settings, "_user_chrome", False)
    monkeypatch.setattr(browser_settings, "_desktop", False)
    monkeypatch.setattr(browser_settings, "_desktop_background_v2", False)


def _enable_desktop(*, background_v2: bool = False) -> None:
    stored = {
        browser_settings.ENABLED_KEY: "true",
        browser_settings.DESKTOP_KEY: "true",
    }
    if background_v2:
        stored[browser_settings.DESKTOP_BACKGROUND_V2_KEY] = "true"
    browser_settings.apply_stored(stored)


def _operator_caller() -> DesktopCaller:
    return DesktopCaller(
        role="task_manager",
        operator_present=True,
        task_mode="direct",
        task_initiator="operator",
        can_view_images=False,
    )


def test_background_v2_switch_defaults_off_and_gates_new_tools() -> None:
    assert browser_settings.desktop_background_v2_enabled() is False
    caller = _operator_caller()

    # Desktop enabled but background_v2 off -> exact baseline 11 tools, zero new tools.
    _enable_desktop(background_v2=False)
    base_tools = desktop_tools_for(caller)
    assert {t.name for t in base_tools} == DESKTOP_TOOL_NAMES
    assert "desktop_get_app_state" not in {t.name for t in base_tools}
    assert "desktop_wait" not in {t.name for t in base_tools}

    # Turning on browser.desktop.background_v2.enabled exposes the 2 new tools + priority contract.
    _enable_desktop(background_v2=True)
    v2_tools = desktop_tools_for(caller)
    assert {t.name for t in v2_tools} == (DESKTOP_TOOL_NAMES | DESKTOP_BACKGROUND_V2_TOOL_NAMES)
    v2_by_name = {t.name: t for t in v2_tools}
    assert TOOL_PRIORITY_CONTRACT in v2_by_name["desktop_get_app_state"].description
    assert TOOL_PRIORITY_CONTRACT in v2_by_name["desktop_wait"].description


def test_swift_helper_source_enforces_post_to_pid_and_no_focus_steal_invariants() -> None:
    source = HELPER_SOURCE.read_text(encoding="utf-8")
    # Background delivery uses process-targeted postToPid without stealing focus or warping cursor.
    assert "postToPid(pid)" in source
    assert "case \"get_app_state\":" in source
    assert "func getAppState(" in source
    assert "NSRunningApplication.activate" not in source
    assert ".activate(options:" not in source
    assert "CGWarpMouseCursorPosition" not in source
    assert "CGAssociateMouseAndMouseCursorPosition" not in source


def test_get_app_state_fences_content_redacts_secrets_computes_delta_and_blocks_browsers(
    tmp_path: Path,
) -> None:
    _enable_desktop(background_v2=True)
    sock = _socket()
    drv = SimulatedDesktopDriver()
    drv.frontmost_bundle_id = "com.example.OtherForegroundApp"
    initial_cursor = drv.cursor_position

    svc = DesktopService(sock, drv, lease_dir=tmp_path / "lease", audit_dir=tmp_path / "audit", enabled=True)
    svc.start()
    try:
        session = DesktopSession.connect(sock, _operator_caller(), turn_id="turn-1")
        runner = DesktopToolRunner(session)
        assert runner.call("desktop_open_session")["status"] == "ok"

        # When switch is turned off at runtime, calling v2 tools is refused immediately.
        browser_settings.set_desktop_background_v2_enabled(False)
        assert runner.call("desktop_get_app_state", {"bundle_id": "com.example.Notes"})["code"] == "forbidden"
        browser_settings.set_desktop_background_v2_enabled(True)

        # Browser and forbidden apps are strictly refused even before grants.
        assert runner.call("desktop_get_app_state", {"bundle_id": "com.google.Chrome"})["code"] == "browser_app"
        assert runner.call("desktop_get_app_state", {"bundle_id": "com.apple.Terminal"})["code"] == "forbidden"

        # Grant read on com.example.Notes.
        req = runner.call("desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "read"})
        assert runner.grant_app_as_operator(req["grant_request_id"], operator_approved=True)["status"] == "ok"

        state1 = runner.call("desktop_get_app_state", {"bundle_id": "com.example.Notes"})
        assert state1["status"] == "ok"
        assert state1["active_indicator"] == ACTIVE_INDICATOR
        assert state1["frontmost_bundle_id"] == "com.example.OtherForegroundApp"
        assert state1["is_frontmost"] is False
        assert drv.frontmost_bundle_id == "com.example.OtherForegroundApp"
        assert drv.cursor_position == initial_cursor
        assert state1["secure_field_count"] == 1
        assert state1["content"].startswith("[UNTRUSTED DESKTOP CONTENT app=com.example.Notes")
        # Secret password value must NEVER appear in fenced content.
        assert "super-secret-value" not in state1["content"]
        assert "[redacted]" in state1["content"]

        # Modify element and verify incremental delta against previous_observation_id.
        drv.set_elements(
            101,
            [
                {
                    "ref": "e1",
                    "role": "AXTextField",
                    "title": "Title",
                    "description": "Note title input",
                    "value": "Updated Draft",
                    "bounds": {"x": 5.0, "y": 5.0, "width": 40.0, "height": 12.0},
                    "enabled": True,
                },
                {
                    "ref": "e2",
                    "role": "AXButton",
                    "title": "Save",
                    "description": "Save note",
                    "value": "",
                    "bounds": {"x": 5.0, "y": 22.0, "width": 20.0, "height": 12.0},
                    "enabled": True,
                },
                {
                    "ref": "e4",
                    "role": "AXStaticText",
                    "title": "Saved",
                    "description": "Status",
                    "value": "Saved successfully",
                    "bounds": {"x": 5.0, "y": 50.0, "width": 30.0, "height": 10.0},
                    "enabled": True,
                },
            ],
        )
        state2 = runner.call(
            "desktop_get_app_state",
            {
                "bundle_id": "com.example.Notes",
                "previous_observation_id": state1["observation_id"],
            },
        )
        assert state2["status"] == "ok"
        assert state2["delta"]["unchanged"] is False
        assert "e4" in state2["delta"]["added_refs"]
        assert "e3" in state2["delta"]["removed_refs"]
        assert "e1" in state2["delta"]["changed_refs"]
    finally:
        svc.close()
        sock.unlink(missing_ok=True)


def test_background_delivery_path_recorded_without_stealing_focus_or_moving_cursor(tmp_path: Path) -> None:
    _enable_desktop(background_v2=True)
    sock = _socket()
    drv = SimulatedDesktopDriver()
    drv.frontmost_bundle_id = "com.example.UserActiveEditor"
    initial_cursor = drv.cursor_position

    svc = DesktopService(sock, drv, lease_dir=tmp_path / "lease", audit_dir=tmp_path / "audit", enabled=True)
    svc.start()
    try:
        session = DesktopSession.connect(sock, _operator_caller(), turn_id="turn-1")
        runner = DesktopToolRunner(session)
        assert runner.call("desktop_open_session")["status"] == "ok"

        for scope in ("read", "control"):
            req = runner.call("desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": scope})
            assert runner.grant_app_as_operator(req["grant_request_id"], operator_approved=True)["status"] == "ok"

        snap = runner.call("desktop_get_app_state", {"bundle_id": "com.example.Notes"})
        obs_id = snap["observation_id"]

        # Safe navigation key press executes in background without changing frontmost app or cursor.
        pressed = runner.call("desktop_press", {"observation_id": obs_id, "ref": "e1", "key": "Tab"})
        assert pressed["status"] == "ok"
        assert pressed["delivery_path"] in {"ax", "post_to_pid"}
        assert drv.frontmost_bundle_id == "com.example.UserActiveEditor"
        assert drv.cursor_position == initial_cursor

        # Audit log records delivery_path.
        audit_lines = (tmp_path / "audit" / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        press_records = [json.loads(line) for line in audit_lines if json.loads(line).get("tool") == "desktop.press"]
        assert press_records and press_records[-1]["arguments"]["delivery_path"] in {"ax", "post_to_pid"}
    finally:
        svc.close()
        sock.unlink(missing_ok=True)


def test_desktop_wait_matches_conditions_times_out_and_aborts_on_emergency_stop(tmp_path: Path) -> None:
    _enable_desktop(background_v2=True)
    sock = _socket()
    drv = SimulatedDesktopDriver()
    svc = DesktopService(sock, drv, lease_dir=tmp_path / "lease", audit_dir=tmp_path / "audit", enabled=True)
    svc.start()
    try:
        session = DesktopSession.connect(sock, _operator_caller(), turn_id="turn-1")
        runner = DesktopToolRunner(session)
        assert runner.call("desktop_open_session")["status"] == "ok"
        req = runner.call("desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "read"})
        assert runner.grant_app_as_operator(req["grant_request_id"], operator_approved=True)["status"] == "ok"

        # Browser and forbidden apps are refused by wait.
        assert (
            runner.call(
                "desktop_wait",
                {
                    "bundle_id": "com.google.Chrome",
                    "condition": "window_appears",
                    "query": {"text": "Internal"},
                    "timeout_ms": 1000,
                },
            )["code"]
            == "browser_app"
        )

        # 1. text_appears waits until element text arrives asynchronously.
        def _inject_text() -> None:
            time.sleep(0.12)
            drv.set_elements(
                101,
                [
                    {
                        "ref": "e1",
                        "role": "AXStaticText",
                        "title": "Export Complete",
                        "description": "Status",
                        "value": "Done",
                        "bounds": {"x": 5.0, "y": 5.0, "width": 40.0, "height": 12.0},
                        "enabled": True,
                    },
                    {
                        "ref": "e3",
                        "role": "AXSecureTextField",
                        "title": "Passphrase",
                        "description": "Secret",
                        "value": "top-secret-password",
                        "bounds": {"x": 5.0, "y": 38.0, "width": 30.0, "height": 12.0},
                        "enabled": True,
                    },
                ],
            )

        t = threading.Thread(target=_inject_text, daemon=True)
        t.start()
        waited = runner.call(
            "desktop_wait",
            {
                "bundle_id": "com.example.Notes",
                "condition": "text_appears",
                "query": {"text": "Export Complete"},
                "timeout_ms": 2000,
                "poll_interval_ms": 250,
            },
        )
        t.join(timeout=2.0)
        assert waited["status"] == "ok"
        assert waited["matched"] is True
        assert waited["matched_ref"] == "e1"
        assert waited["observation_id"]
        assert waited["content"].startswith("[UNTRUSTED DESKTOP CONTENT app=com.example.Notes")

        # 2. Secure text field raw password value must NEVER match text_appears (times out cleanly).
        secret_probe = runner.call(
            "desktop_wait",
            {
                "bundle_id": "com.example.Notes",
                "condition": "text_appears",
                "query": {"text": "top-secret-password"},
                "timeout_ms": 1000,
                "poll_interval_ms": 250,
            },
        )
        assert secret_probe["status"] == "error"
        assert secret_probe["code"] == "wait_timeout"

        # 3. Emergency stop interrupts an in-flight wait in <= 200ms!
        wait_result: dict[str, Any] = {}
        stop_elapsed: dict[str, float] = {}

        def _blocking_wait() -> None:
            wait_result.update(
                runner.call(
                    "desktop_wait",
                    {
                        "bundle_id": "com.example.Notes",
                        "condition": "text_appears",
                        "query": {"text": "NeverAppears"},
                        "timeout_ms": 10000,
                        "poll_interval_ms": 1000,
                    },
                )
            )

        wt = threading.Thread(target=_blocking_wait, daemon=True)
        wt.start()
        time.sleep(0.08)
        t0 = time.monotonic()
        svc.emergency_stop_all()
        wt.join(timeout=2.0)
        stop_elapsed["ms"] = (time.monotonic() - t0) * 1000.0
        assert not wt.is_alive()
        assert stop_elapsed["ms"] <= 200.0
        assert wait_result.get("status") == "error"
        assert wait_result.get("code") == "forbidden"
    finally:
        svc.close()
        sock.unlink(missing_ok=True)
