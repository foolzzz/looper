"""Mode C presence gating, TaskManager direct->background revocation, bound confirmations, and CLI tests."""

from __future__ import annotations

import json
import plistlib
import uuid
from pathlib import Path

import pytest

from looper import cli
from looper.agents.browser import browser_settings
from looper.agents.browser.desktop.fake_driver import SimulatedDesktopDriver
from looper.agents.browser.desktop.service import ACTIVE_INDICATOR, DesktopService
from looper.agents.browser.desktop.tools import (
    DESKTOP_TOOL_NAMES,
    DesktopCaller,
    DesktopSession,
    DesktopToolRunner,
    desktop_tools_for,
    revoke_on_background,
)


def _socket() -> Path:
    return Path("/tmp") / f"looper-desktop-tools-{uuid.uuid4().hex[:8]}.sock"


@pytest.fixture(autouse=True)
def _reset_browser_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "_enabled", False)
    monkeypatch.setattr(browser_settings, "_user_chrome", False)
    monkeypatch.setattr(browser_settings, "_desktop", False)


def _enable_desktop() -> None:
    browser_settings.apply_stored(
        {
            browser_settings.ENABLED_KEY: "true",
            browser_settings.DESKTOP_KEY: "true",
        }
    )


def test_presence_gating_matrix_matches_rfc_section_4_2() -> None:
    operator_web_manager = DesktopCaller.from_turn(
        role="manager",
        channel="web",
        group=False,
        sender=None,
        client_id=None,
        operator_id=None,
        is_default_manager=True,
    )
    operator_dm_manager = DesktopCaller.from_turn(
        role="manager",
        channel="lark",
        group=False,
        sender="op-1",
        client_id=None,
        operator_id="op-1",
        is_default_manager=True,
    )
    direct_task_manager = DesktopCaller.from_turn(
        role="task_manager",
        channel="web",
        group=False,
        sender=None,
        client_id=None,
        operator_id=None,
        task_mode="direct",
        task_initiator="operator",
    )

    # Switches off -> ZERO tools even for eligible operator callers.
    assert desktop_tools_for(operator_web_manager) == ()
    assert desktop_tools_for(direct_task_manager) == ()

    # Only browser.enabled without browser.desktop -> still ZERO tools.
    browser_settings.apply_stored({browser_settings.ENABLED_KEY: "true"})
    assert desktop_tools_for(operator_web_manager) == ()

    # Both enabled -> allowed ONLY for Default Manager (operator present) and direct operator TaskManager.
    _enable_desktop()
    for allowed in (operator_web_manager, operator_dm_manager, direct_task_manager):
        tools = desktop_tools_for(allowed)
        assert {t.name for t in tools} == DESKTOP_TOOL_NAMES

    # Disallowed callers ALWAYS receive empty tuple.
    disallowed = [
        # Background TaskManager
        DesktopCaller(role="task_manager", operator_present=True, task_mode="background", task_initiator="operator"),
        # TaskManager on non-operator task
        DesktopCaller(role="task_manager", operator_present=True, task_mode="direct", task_initiator="schedule"),
        DesktopCaller(role="task_manager", operator_present=True, task_mode="direct", task_initiator="colleague"),
        DesktopCaller(role="task_manager", operator_present=True, task_mode="direct", task_initiator="client"),
        # Background Worker, Planner, Reviewer, processor, subagent
        DesktopCaller(role="worker", operator_present=True, task_initiator="operator"),
        DesktopCaller(role="planner", operator_present=True, task_initiator="operator"),
        DesktopCaller(role="reviewer", operator_present=True, task_initiator="operator"),
        DesktopCaller(role="processor", operator_present=True),
        DesktopCaller(role="subagent", operator_present=True),
        # Scenario Manager (even in operator DM)
        DesktopCaller(role="manager", operator_present=True, is_default_manager=False),
        # Group chat
        DesktopCaller.from_turn(
            role="manager",
            channel="lark",
            group=True,
            sender="op-1",
            client_id=None,
            operator_id="op-1",
            is_default_manager=True,
        ),
        # API client on web
        DesktopCaller.from_turn(
            role="manager",
            channel="web",
            group=False,
            sender=None,
            client_id="api-client-1",
            operator_id=None,
            is_default_manager=True,
        ),
        # Non-operator DM sender
        DesktopCaller.from_turn(
            role="manager",
            channel="lark",
            group=False,
            sender="other-user",
            client_id=None,
            operator_id="op-1",
            is_default_manager=True,
        ),
    ]
    for caller in disallowed:
        assert desktop_tools_for(caller) == (), f"expected no tools for {caller}"


def test_task_manager_direct_to_background_revokes_immediately_and_bound_confirmations(tmp_path: Path) -> None:
    _enable_desktop()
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
        caller = DesktopCaller(
            role="task_manager",
            operator_present=True,
            task_mode="direct",
            task_initiator="operator",
            can_view_images=False,
        )
        session = DesktopSession.connect(sock, caller, turn_id="turn-1")
        runner = DesktopToolRunner(session)

        opened = runner.call("desktop_open_session")
        assert opened["status"] == "ok"
        assert opened["active_indicator"] == ACTIVE_INDICATOR

        status = runner.call("desktop_status")
        assert status["status"] == "ok"
        assert status["active_indicator"] == ACTIVE_INDICATOR

        listed = runner.call("desktop_list_windows")
        assert listed["status"] == "ok"
        assert listed["fenced_summary"].startswith("[UNTRUSTED DESKTOP CONTENT app=window-list")

        assert runner.call("desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "read"})["status"] == "ok"
        assert runner.call("desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "control"})["status"] == "ok"

        snap = runner.call("desktop_snapshot", {"bundle_id": "com.example.Notes"})
        assert snap["status"] == "ok"
        assert snap["content"].startswith("[UNTRUSTED DESKTOP CONTENT app=com.example.Notes")
        obs_id = snap["observation_id"]

        # Non-vision profile gets screenshot metadata without raw image_base64 and cannot use coordinate fallback.
        shot = runner.call("desktop_screenshot", {"bundle_id": "com.example.Notes", "window_id": 101})
        assert shot["status"] == "ok"
        assert "image_base64" not in shot
        coord_denied = runner.call("desktop_click", {"observation_id": obs_id, "x": 10, "y": 10})
        assert coord_denied["status"] == "error" and coord_denied["code"] == "forbidden"

        # Clicking AXButton returns needs_confirmation bound to observation_id & params.
        click = runner.call("desktop_click", {"observation_id": obs_id, "ref": "e2", "purpose": "Save the note"})
        assert click["status"] == "needs_confirmation"
        assert click["observation_id"] == obs_id
        assert click["effect"] == "activate"
        assert click["active_indicator"] == ACTIVE_INDICATOR
        cid = click["confirmation_id"]

        confirmed = runner.call("desktop_confirm", {"confirmation_id": cid})
        assert confirmed["status"] == "ok"
        assert confirmed["confirmed"] is True
        assert confirmed["active_indicator"] == ACTIVE_INDICATOR

        # Queue another pending confirmation, then leave direct mode -> immediate revocation!
        click2 = runner.call("desktop_click", {"observation_id": obs_id, "ref": "e2"})
        assert click2["status"] == "needs_confirmation"
        cid2 = click2["confirmation_id"]

        revoked = revoke_on_background(session)
        assert revoked["status"] == "revoked"
        assert revoked["stop_code"] == "ok"
        assert svc.lease.current() is None
        assert session.pending_confirmations == {}
        assert desktop_tools_for(session.caller) == ()

        # Further calls on the revoked session handle fail immediately with forbidden.
        assert runner.call("desktop_confirm", {"confirmation_id": cid2})["code"] == "forbidden"
        assert runner.call("desktop_status")["code"] == "forbidden"
        assert runner.call("desktop_open_session")["code"] == "forbidden"
    finally:
        svc.close()
        sock.unlink(missing_ok=True)


def test_desktop_service_cli_plist_status_and_stop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # 1. print-launchd-plist outputs valid Aqua LaunchAgent XML for com.looper.desktop.
    state_dir = tmp_path / "svc-state"
    sock = _socket()
    rc = cli.main([
        "desktop-service",
        "print-launchd-plist",
        "--socket",
        str(sock),
        "--state-dir",
        str(state_dir),
        "--looper-bin",
        "/usr/local/bin/looper",
    ])
    assert rc == 0
    xml = capsys.readouterr().out
    plist = plistlib.loads(xml.encode("utf-8"))
    assert plist["Label"] == "com.looper.desktop"
    assert plist["LimitLoadToSessionType"] == "Aqua"
    assert "desktop-service" in plist["ProgramArguments"]
    assert "serve" in plist["ProgramArguments"]
    assert "looper serve" not in " ".join(plist["ProgramArguments"])

    # 2. status reports not running when socket is absent.
    rc_down = cli.main(["desktop-service", "status", "--socket", str(sock), "--json"])
    assert rc_down == 1
    down_payload = json.loads(capsys.readouterr().out)
    assert down_payload["running"] is False
    assert down_payload["code"] == "desktop_unavailable"

    # 3. status & stop work against a running DesktopService with SimulatedDesktopDriver.
    svc = DesktopService(
        sock,
        SimulatedDesktopDriver(),
        lease_dir=state_dir,
        audit_dir=state_dir / "audit",
        enabled=True,
    )
    svc.start()
    try:
        rc_up = cli.main(["desktop-service", "status", "--socket", str(sock), "--json"])
        assert rc_up == 0
        up_payload = json.loads(capsys.readouterr().out)
        assert up_payload["running"] is True
        assert up_payload["health"]["active_indicator"] == ACTIVE_INDICATOR

        rc_stop = cli.main(["desktop-service", "stop", "--socket", str(sock), "--state-dir", str(state_dir), "--json"])
        assert rc_stop == 0
        stop_payload = json.loads(capsys.readouterr().out)
        assert stop_payload["stop_code"] == "ok"
    finally:
        svc.close()
        sock.unlink(missing_ok=True)
