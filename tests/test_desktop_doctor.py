"""Tests for ``looper desktop doctor``, Aqua LaunchAgent lifecycle, and signed helper bundle packaging."""

from __future__ import annotations

import json
import plistlib
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from looper import child_env, cli
from looper.agents.browser.desktop.cli_commands import render_launchd_plist
from looper.agents.browser.desktop.doctor import (
    DEFAULT_DESKTOP_LABEL,
    install_launch_agent,
    restart_launch_agent,
    run_doctor,
    uninstall_launch_agent,
)
from looper.agents.browser.desktop.fake_driver import SimulatedDesktopDriver
from looper.agents.browser.desktop.macos_driver import (
    DEFAULT_HELPER_APP_BUNDLE_ID,
    inspect_helper_signature,
    package_signed_helper_app,
)
from looper.agents.browser.desktop.service import DesktopService


def _socket() -> Path:
    return Path("/tmp") / f"looper-desktop-doc-{uuid.uuid4().hex[:8]}.sock"


def test_doctor_reports_all_seven_checks_healthy_when_service_and_plist_are_valid(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    sock = _socket()
    plist_path = tmp_path / "LaunchAgents" / f"{DEFAULT_DESKTOP_LABEL}.plist"
    app_dir = tmp_path / "LooperDesktopHelper.app"
    app_dir.mkdir(parents=True)

    xml = render_launchd_plist(
        label=DEFAULT_DESKTOP_LABEL,
        looper_bin="/usr/local/bin/looper",
        socket_path=sock,
        state_dir=state_dir,
    )
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_text(xml, encoding="utf-8")

    drv = SimulatedDesktopDriver(accessibility_trusted=True, screen_recording_trusted=True)
    svc = DesktopService(sock, drv, lease_dir=state_dir, audit_dir=tmp_path / "audit", enabled=True)
    svc.start()
    try:
        def fake_launchctl(args: Any) -> tuple[int, str, str]:
            assert args[0] == "print"
            return 0, "state = running\npid = 4242\n", ""

        def fake_inspector(path: Path) -> dict[str, Any]:
            return {
                "path": str(path),
                "exists": True,
                "signed": True,
                "identifier": DEFAULT_HELPER_APP_BUNDLE_ID,
                "authority": ["Apple Development: Test"],
                "sha256": "abc123",
            }

        report = run_doctor(
            label=DEFAULT_DESKTOP_LABEL,
            plist_path=plist_path,
            socket_path=sock,
            state_dir=state_dir,
            app_dir=app_dir,
            uid=501,
            platform="darwin",
            launchctl_runner=fake_launchctl,
            signature_inspector=fake_inspector,
        )
        assert report["ok"] is True
        assert report["summary"]["total"] == 7
        assert report["summary"]["passed"] == 7
        assert report["summary"]["failed"] == 0
        check_names = [c["name"] for c in report["checks"]]
        assert check_names == [
            "launch_agent_plist",
            "launchctl_service",
            "socket_reachable",
            "helper_signature",
            "accessibility_permission",
            "screen_recording_permission",
            "machine_lease",
        ]
        by_name = {c["name"]: c for c in report["checks"]}
        assert by_name["launchctl_service"]["pid"] == 4242
        assert by_name["socket_reachable"]["latency_ms"] >= 0.0
        assert by_name["accessibility_permission"]["trusted"] is True
        assert by_name["screen_recording_permission"]["trusted"] is True
        assert by_name["machine_lease"]["held"] is False
    finally:
        svc.close()
        sock.unlink(missing_ok=True)


def test_doctor_detects_missing_plist_tcc_permissions_and_unreachable_socket(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    sock = _socket()
    plist_path = tmp_path / "missing.plist"

    # Case 1: unreachable socket + missing plist + launchctl not loaded
    report_down = run_doctor(
        label=DEFAULT_DESKTOP_LABEL,
        plist_path=plist_path,
        socket_path=sock,
        state_dir=state_dir,
        app_dir=tmp_path / "missing.app",
        uid=501,
        platform="darwin",
        launchctl_runner=lambda _args: (113, "", "Could not find service"),
        signature_inspector=lambda p: {"path": str(p), "exists": False, "signed": False},
    )
    assert report_down["ok"] is False
    by_name = {c["name"]: c for c in report_down["checks"]}
    assert by_name["launch_agent_plist"]["status"] == "fail"
    assert by_name["launchctl_service"]["status"] == "fail"
    assert by_name["socket_reachable"]["status"] == "fail"
    assert by_name["helper_signature"]["status"] == "warn"
    assert by_name["accessibility_permission"]["status"] == "warn"
    assert by_name["screen_recording_permission"]["status"] == "warn"

    # Case 2: reachable service but TCC permissions missing
    drv = SimulatedDesktopDriver(accessibility_trusted=False, screen_recording_trusted=False)
    svc = DesktopService(sock, drv, lease_dir=state_dir, audit_dir=tmp_path / "audit", enabled=True)
    svc.start()
    try:
        report_tcc = run_doctor(
            label=DEFAULT_DESKTOP_LABEL,
            plist_path=plist_path,
            socket_path=sock,
            state_dir=state_dir,
            app_dir=tmp_path / "missing.app",
            uid=501,
            platform="darwin",
            launchctl_runner=lambda _args: (0, "state = running\npid = 123\n", ""),
            signature_inspector=lambda p: {"path": str(p), "exists": True, "signed": False, "identifier": None},
        )
        assert report_tcc["ok"] is False
        by_name_tcc = {c["name"]: c for c in report_tcc["checks"]}
        assert by_name_tcc["socket_reachable"]["status"] == "ok"
        assert by_name_tcc["accessibility_permission"]["status"] == "fail"
        assert by_name_tcc["screen_recording_permission"]["status"] == "fail"
    finally:
        svc.close()
        sock.unlink(missing_ok=True)


def test_install_restart_and_uninstall_launch_agent_lifecycle(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    sock = _socket()
    plist_path = tmp_path / "LaunchAgents" / f"{DEFAULT_DESKTOP_LABEL}.plist"
    xml = render_launchd_plist(
        label=DEFAULT_DESKTOP_LABEL,
        looper_bin="/usr/local/bin/looper",
        socket_path=sock,
        state_dir=state_dir,
    )
    calls: list[list[str]] = []

    def fake_launchctl(args: Any) -> tuple[int, str, str]:
        calls.append(list(args))
        return 0, "", ""

    installed = install_launch_agent(
        plist_xml=xml,
        label=DEFAULT_DESKTOP_LABEL,
        plist_path=plist_path,
        state_dir=state_dir,
        uid=501,
        platform="darwin",
        launchctl_runner=fake_launchctl,
    )
    assert installed["ok"] is True
    assert installed["bootstrapped"] is True
    assert plist_path.is_file()
    parsed = plistlib.loads(plist_path.read_bytes())
    assert parsed["LimitLoadToSessionType"] == "Aqua"
    assert ["bootstrap", "gui/501", str(plist_path)] in calls
    assert ["kickstart", "-k", f"gui/501/{DEFAULT_DESKTOP_LABEL}"] in calls

    # Restart waits for socket readiness within <= 2.0s.
    drv = SimulatedDesktopDriver()
    svc = DesktopService(sock, drv, lease_dir=state_dir, audit_dir=tmp_path / "audit", enabled=True)
    svc.start()
    try:
        restarted = restart_launch_agent(
            label=DEFAULT_DESKTOP_LABEL,
            plist_path=plist_path,
            socket_path=sock,
            state_dir=state_dir,
            uid=501,
            platform="darwin",
            ready_timeout_s=2.0,
            launchctl_runner=fake_launchctl,
        )
        assert restarted["ok"] is True
        assert restarted["socket_ready"] is True
        assert restarted["ready_latency_ms"] <= 2000.0
    finally:
        svc.close()
        sock.unlink(missing_ok=True)

    uninstalled = uninstall_launch_agent(
        label=DEFAULT_DESKTOP_LABEL,
        plist_path=plist_path,
        uid=501,
        platform="darwin",
        launchctl_runner=fake_launchctl,
    )
    assert uninstalled["ok"] is True
    assert uninstalled["removed_plist"] is True
    assert not plist_path.exists()
    assert ["bootout", f"gui/501/{DEFAULT_DESKTOP_LABEL}"] in calls


def test_cli_desktop_alias_and_desktop_service_doctor_subcommand(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sock = _socket()
    state_dir = tmp_path / "state"
    plist_path = tmp_path / "missing.plist"

    # Both `looper desktop doctor --json` and `looper desktop-service doctor --json` parse and run.
    for cmd_name in ("desktop", "desktop-service"):
        rc = cli.main([
            cmd_name,
            "doctor",
            "--plist-path",
            str(plist_path),
            "--socket",
            str(sock),
            "--state-dir",
            str(state_dir),
            "--app-dir",
            str(tmp_path / "missing.app"),
            "--json",
        ])
        assert rc == 1
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False
        assert out["summary"]["total"] == 7

    # TaskManager CLI policy refuses all desktop / desktop-service subcommands.
    for cmd in ("desktop", "desktop-service"):
        for sub in ("doctor", "install-agent", "uninstall-agent", "restart", "serve", "status", "stop"):
            denial = cli.task_manager_denial(cmd, sub, environ={child_env.TASK_MANAGER_ENV: "task-1"})
            assert denial is not None and denial[0] == 4


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("/usr/bin/swiftc") is None,
    reason="requires macOS with /usr/bin/swiftc",
)
@pytest.mark.darwin_kernel
def test_package_signed_helper_app_creates_stable_bundle_and_signature(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    app_dir = tmp_path / "LooperDesktopHelper.app"
    info = package_signed_helper_app(
        state_dir,
        app_dir=app_dir,
        bundle_id=DEFAULT_HELPER_APP_BUNDLE_ID,
        sign_identity="-",
    )
    assert info["bundle_id"] == DEFAULT_HELPER_APP_BUNDLE_ID
    assert Path(info["executable_path"]).is_file()
    assert (app_dir / "Contents" / "Info.plist").is_file()
    assert info["signed"] is True

    inspected = inspect_helper_signature(app_dir)
    assert inspected["exists"] is True
    assert inspected["signed"] is True
    assert inspected["identifier"] == DEFAULT_HELPER_APP_BUNDLE_ID
    assert inspected["sha256"] == info["binary_sha256"]
