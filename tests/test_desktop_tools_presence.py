"""Mode C presence gating, TaskManager direct->background revocation, operator-only grant/confirm, and CLI tests."""

from __future__ import annotations

import json
import plistlib
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from looper import cli
from looper.agents.browser import browser_settings
from looper.agents.browser.desktop.client import DesktopClient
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
    # Operator confirmation is never in the model-callable tool catalog.
    assert "desktop_confirm" not in DESKTOP_TOOL_NAMES
    for allowed in (operator_web_manager, operator_dm_manager, direct_task_manager):
        tools = desktop_tools_for(allowed)
        assert {t.name for t in tools} == DESKTOP_TOOL_NAMES

    # Disallowed callers ALWAYS receive empty tuple.
    disallowed = [
        DesktopCaller(role="task_manager", operator_present=True, task_mode="background", task_initiator="operator"),
        DesktopCaller(role="task_manager", operator_present=True, task_mode="direct", task_initiator="schedule"),
        DesktopCaller(role="task_manager", operator_present=True, task_mode="direct", task_initiator="colleague"),
        DesktopCaller(role="task_manager", operator_present=True, task_mode="direct", task_initiator="client"),
        DesktopCaller(role="worker", operator_present=True, task_initiator="operator"),
        DesktopCaller(role="planner", operator_present=True, task_initiator="operator"),
        DesktopCaller(role="reviewer", operator_present=True, task_initiator="operator"),
        DesktopCaller(role="processor", operator_present=True),
        DesktopCaller(role="subagent", operator_present=True),
        DesktopCaller(role="manager", operator_present=True, is_default_manager=False),
        DesktopCaller.from_turn(
            role="manager",
            channel="lark",
            group=True,
            sender="op-1",
            client_id=None,
            operator_id="op-1",
            is_default_manager=True,
        ),
        DesktopCaller.from_turn(
            role="manager",
            channel="web",
            group=False,
            sender=None,
            client_id="api-client-1",
            operator_id=None,
            is_default_manager=True,
        ),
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


def test_model_cannot_self_grant_or_self_confirm_and_pending_survives_end_turn(tmp_path: Path) -> None:
    _enable_desktop()
    sock = _socket()
    clock = {"now": 100.0}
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
        session = DesktopSession.connect(sock, caller, turn_id="turn-1", pending_ttl_s=300.0, clock=lambda: clock["now"])
        runner = DesktopToolRunner(session)

        opened = runner.call("desktop_open_session")
        assert opened["status"] == "ok"
        assert opened["active_indicator"] == ACTIVE_INDICATOR

        # desktop_list_windows never exposes raw unfenced window titles or owner names outside fenced_summary.
        listed = runner.call("desktop_list_windows")
        assert listed["status"] == "ok"
        assert "windows" not in listed
        assert listed["fenced_summary"].startswith("[UNTRUSTED DESKTOP CONTENT app=window-list")
        for meta in listed["window_metadata"]:
            assert "title" not in meta and "owner_name" not in meta

        # Model calling desktop_grant_app returns needs_confirmation and never grants directly.
        req_read = runner.call("desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "read"})
        assert req_read["status"] == "needs_confirmation"
        assert req_read["kind"] == "grant"
        # Snapshot is still forbidden until operator approves.
        assert runner.call("desktop_snapshot", {"bundle_id": "com.example.Notes"})["code"] == "forbidden"
        # Unapproved host call is refused.
        assert runner.grant_app_as_operator(req_read["grant_request_id"], operator_approved=False)["code"] == "forbidden"
        # Operator approval succeeds.
        assert runner.grant_app_as_operator(req_read["grant_request_id"], operator_approved=True)["status"] == "ok"

        req_ctrl = runner.call("desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "control"})
        assert req_ctrl["status"] == "needs_confirmation"
        assert runner.grant_app_as_operator(req_ctrl["grant_request_id"], operator_approved=True)["status"] == "ok"

        snap = runner.call("desktop_snapshot", {"bundle_id": "com.example.Notes"})
        assert snap["status"] == "ok"
        assert snap["content"].startswith("[UNTRUSTED DESKTOP CONTENT app=com.example.Notes")
        obs_id = snap["observation_id"]

        # Strict schema and type validation (additionalProperties: False, bools, NaN, partial/mixed coords).
        assert runner.call("desktop_snapshot", {"bundle_id": "com.example.Notes", "extra_field": 1})["code"] == "bad_request"
        assert runner.call("desktop_snapshot", {"bundle_id": "com.example.Notes", "window_id": True})["code"] == "bad_request"
        assert runner.call("desktop_click", {"observation_id": obs_id, "x": 10.0})["code"] == "bad_request"
        assert runner.call("desktop_click", {"observation_id": obs_id, "ref": "e2", "x": 10.0, "y": 10.0})["code"] == "bad_request"
        assert runner.call("desktop_click", {"observation_id": obs_id, "x": float("nan"), "y": 10.0})["code"] == "bad_request"

        # Non-vision profile gets screenshot metadata without image_base64 and cannot use coordinate fallback.
        shot = runner.call("desktop_screenshot", {"bundle_id": "com.example.Notes", "window_id": 101})
        assert shot["status"] == "ok"
        assert "image_base64" not in shot
        assert runner.call("desktop_click", {"observation_id": obs_id, "x": 10.0, "y": 10.0})["code"] == "forbidden"

        # Clicking AXButton returns needs_confirmation; model cannot call desktop_confirm.
        click = runner.call("desktop_click", {"observation_id": obs_id, "ref": "e2", "purpose": "Save the note"})
        assert click["status"] == "needs_confirmation"
        cid = click["confirmation_id"]
        assert runner.call("desktop_confirm", {"confirmation_id": cid})["code"] == "forbidden"
        assert runner.confirm_pending_action(cid, operator_approved=False)["code"] == "forbidden"

        # Requesting a control grant in turn-1 and approving it after end_turn() grants control for turn-2.
        req_ctrl_next = runner.call("desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "control"})
        assert req_ctrl_next["status"] == "needs_confirmation"

        # end_turn() revokes turn-1 control grant (blocking unconfirmed writes in turn-2),
        # while keeping pending confirmations and pending grants alive for the operator's reply.
        session.end_turn(next_turn_id="turn-2")
        assert runner.call("desktop_type", {"observation_id": obs_id, "ref": "e1", "text": "blocked"})["code"] == "forbidden"

        confirmed = runner.confirm_pending_action(cid, operator_approved=True)
        assert confirmed["status"] == "ok"
        assert confirmed["confirmed"] is True
        assert confirmed["approved_by_operator"] is True
        assert confirmed["active_indicator"] == ACTIVE_INDICATOR

        # Operator approving the pending control grant in turn-2 binds it to the active turn-2.
        approved_turn2 = runner.grant_app_as_operator(req_ctrl_next["grant_request_id"], operator_approved=True)
        assert approved_turn2["status"] == "ok"
        assert approved_turn2["turn_id"] == "turn-2"
        typed_turn2 = runner.call("desktop_type", {"observation_id": obs_id, "ref": "e1", "text": "allowed-in-turn-2"})
        assert typed_turn2["status"] == "ok"

        # Pending items expire cleanly past TTL.
        req_exp = runner.call("desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "control"})
        clock["now"] = 500.0
        assert runner.grant_app_as_operator(req_exp["grant_request_id"], operator_approved=True)["code"] == "forbidden"

        # Leaving direct mode revokes everything immediately!
        revoked = revoke_on_background(session)
        assert revoked["status"] == "revoked"
        assert revoked["stop_code"] == "ok"
        assert svc.lease.current() is None
        assert session.pending_confirmations == {}
        assert session.pending_grants == {}
        assert desktop_tools_for(session.caller) == ()
        assert runner.call("desktop_status")["code"] == "forbidden"
        assert runner.call("desktop_open_session")["code"] == "forbidden"
    finally:
        svc.close()
        sock.unlink(missing_ok=True)


def test_desktop_service_cli_plist_non_socket_refusal_and_daemon_emergency_stop(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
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
    plist = plistlib.loads(capsys.readouterr().out.encode("utf-8"))
    assert plist["Label"] == "com.looper.desktop"
    assert plist["LimitLoadToSessionType"] == "Aqua"
    assert plist["ProgramArguments"][0].endswith(
        "/bin/Looper Computer Use.app/Contents/MacOS/Looper Computer Use"
    )
    assert "--serve" in plist["ProgramArguments"]
    assert "desktop-service" not in plist["ProgramArguments"]
    assert not Path(plist["ProgramArguments"][0]).name.startswith("python")

    # 2. serve refuses to unlink a non-socket file at --socket.
    regular_file = tmp_path / "not-a-socket.txt"
    regular_file.write_text("keep-me", encoding="utf-8")
    rc_bad = cli.main([
        "desktop-service",
        "serve",
        "--socket",
        str(regular_file),
        "--state-dir",
        str(state_dir),
        "--fake-driver",
    ])
    assert rc_bad == 1
    assert regular_file.read_text(encoding="utf-8") == "keep-me"
    capsys.readouterr()

    # 3. Real standalone daemon process holding an active client session is halted by `looper desktop-service stop`.
    daemon_state = tmp_path / "daemon-state"
    daemon_sock = _socket()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "looper.cli",
            "desktop-service",
            "serve",
            "--socket",
            str(daemon_sock),
            "--state-dir",
            str(daemon_state),
            "--fake-driver",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Wait for socket to come up.
        deadline = time.monotonic() + 5.0
        while not daemon_sock.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert daemon_sock.exists()

        # Client 1 opens and holds the exclusive session.
        c1 = DesktopClient(daemon_sock)
        assert c1.open_session().code == "ok"
        assert c1.request("health").code == "ok"

        # Operator runs `looper desktop-service stop` while c1 is holding the lease.
        rc_stop = cli.main([
            "desktop-service",
            "stop",
            "--socket",
            str(daemon_sock),
            "--state-dir",
            str(daemon_state),
            "--json",
        ])
        assert rc_stop == 0
        stop_out = json.loads(capsys.readouterr().out)
        assert stop_out["daemon_signaled"] is True

        # Wait briefly for SIGUSR1 emergency_stop_all() to process in daemon loop.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if c1.request("health").code == "forbidden":
                break
            time.sleep(0.05)
        assert c1.request("health").code == "forbidden"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
        daemon_sock.unlink(missing_ok=True)
