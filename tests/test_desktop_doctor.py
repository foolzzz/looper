"""Tests for ``looper desktop doctor``, Aqua LaunchAgent lifecycle, and signed helper bundle."""

from __future__ import annotations

import json
import plistlib
import shutil
import sys
import uuid
from pathlib import Path

import pytest

from looper import cli
from looper.agents.browser.desktop.doctor import (
    DEFAULT_DESKTOP_LABEL,
    install_launch_agent,
    restart_launch_agent,
    run_doctor,
    uninstall_launch_agent,
)
from looper.agents.browser.desktop.fake_driver import SimulatedDesktopDriver
from looper.agents.browser.desktop.macos_driver import (
    HELPER_BUNDLE_ID,
    compile_macos_helper,
    ensure_signed_helper_bundle,
    inspect_code_signature,
)
from looper.agents.browser.desktop.service import DesktopService


def _socket() -> Path:
    return Path("/tmp") / f"looper-desktop-doc-{uuid.uuid4().hex[:8]}.sock"


def test_doctor_reports_all_seven_checks_green_when_healthy(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    audit_dir = tmp_path / "audit"
    plist_path = tmp_path / "LaunchAgents" / f"{DEFAULT_DESKTOP_LABEL}.plist"
    sock = _socket()

    installed = install_launch_agent(
        label=DEFAULT_DESKTOP_LABEL,
        looper_bin="/usr/local/bin/looper",
        socket_path=sock,
        state_dir=state_dir,
        plist_path=plist_path,
        load=False,
        platform="darwin",
    )
    assert installed["ok"] is True
    assert plist_path.is_file()
    parsed_plist = plistlib.loads(plist_path.read_bytes())
    assert parsed_plist["LimitLoadToSessionType"] == "Aqua"
    assert parsed_plist["Label"] == DEFAULT_DESKTOP_LABEL

    driver = SimulatedDesktopDriver(accessibility_trusted=True, screen_recording_trusted=True)
    with DesktopService(sock, driver, lease_dir=state_dir, audit_dir=audit_dir, enabled=True):
        def fake_run_cmd(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            assert argv[:2] == ["launchctl", "print"]
            return 0, "state = running\npid = 4242\n", ""

        def fake_sig(path: Path) -> dict[str, object]:
            return {
                "path": str(path),
                "exists": True,
                "signed": True,
                "identifier": HELPER_BUNDLE_ID,
                "authority": "Developer ID Application: Test",
                "cdhash": "deadbeef",
                "sha256": "0" * 64,
            }

        report = run_doctor(
            socket_path=sock,
            state_dir=state_dir,
            plist_path=plist_path,
            uid=501,
            platform="darwin",
            run_cmd=fake_run_cmd,
            signature_inspector=fake_sig,
        )

    assert report["ok"] is True
    assert report["remediation"] == []
    ids = [c["id"] for c in report["checks"]]
    assert ids == [
        "launch_agent_plist",
        "launchctl_service",
        "socket_ipc",
        "helper_signature",
        "accessibility_permission",
        "screen_recording_permission",
        "machine_lease",
    ]
    assert all(c["ok"] is True for c in report["checks"])
    lease_check = next(c for c in report["checks"] if c["id"] == "machine_lease")
    assert lease_check["state"] == "idle"
    sock.unlink(missing_ok=True)


def test_doctor_flags_missing_plist_permissions_and_socket(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    plist_path = tmp_path / "missing.plist"
    sock = _socket()

    report = run_doctor(
        socket_path=sock,
        state_dir=state_dir,
        plist_path=plist_path,
        uid=501,
        platform="darwin",
        run_cmd=lambda _argv, _t: (113, "", "Could not find service"),
        signature_inspector=lambda p: {"path": str(p), "exists": False, "signed": False, "identifier": None},
    )
    assert report["ok"] is False
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["launch_agent_plist"]["ok"] is False
    assert by_id["launchctl_service"]["ok"] is False
    assert by_id["socket_ipc"]["ok"] is False
    assert by_id["helper_signature"]["ok"] is False
    assert by_id["accessibility_permission"]["ok"] is False
    assert by_id["screen_recording_permission"]["ok"] is False
    assert by_id["machine_lease"]["ok"] is True
    assert len(report["remediation"]) >= 4


def test_install_restart_and_uninstall_launch_agent_commands(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    audit_dir = tmp_path / "audit"
    plist_path = tmp_path / "LaunchAgents" / f"{DEFAULT_DESKTOP_LABEL}.plist"
    sock = _socket()
    commands: list[list[str]] = []

    def fake_run_cmd(argv: list[str], _timeout: float) -> tuple[int, str, str]:
        commands.append(list(argv))
        return 0, "", ""

    res_install = install_launch_agent(
        label=DEFAULT_DESKTOP_LABEL,
        looper_bin="/opt/bin/looper",
        socket_path=sock,
        state_dir=state_dir,
        plist_path=plist_path,
        uid=501,
        load=True,
        platform="darwin",
        run_cmd=fake_run_cmd,
    )
    assert res_install["ok"] is True
    assert res_install["loaded"] is True
    assert ["launchctl", "bootstrap", "gui/501", str(plist_path)] in commands

    driver = SimulatedDesktopDriver()
    with DesktopService(sock, driver, lease_dir=state_dir, audit_dir=audit_dir, enabled=True):
        res_restart = restart_launch_agent(
            label=DEFAULT_DESKTOP_LABEL,
            socket_path=sock,
            state_dir=state_dir,
            plist_path=plist_path,
            uid=501,
            wait_ready_s=1.0,
            platform="darwin",
            run_cmd=fake_run_cmd,
        )
    assert res_restart["ok"] is True
    assert res_restart["ready"] is True
    assert ["launchctl", "kickstart", "-k", f"gui/501/{DEFAULT_DESKTOP_LABEL}"] in commands

    res_uninstall = uninstall_launch_agent(
        label=DEFAULT_DESKTOP_LABEL,
        plist_path=plist_path,
        uid=501,
        platform="darwin",
        run_cmd=fake_run_cmd,
    )
    assert res_uninstall["ok"] is True
    assert res_uninstall["plist_removed"] is True
    assert not plist_path.exists()
    sock.unlink(missing_ok=True)


def test_looper_desktop_cli_alias_parses_and_outputs_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_dir = tmp_path / "state"
    plist_path = tmp_path / "agent.plist"
    sock = _socket()

    rc = cli.main([
        "desktop",
        "install-agent",
        "--state-dir",
        str(state_dir),
        "--socket",
        str(sock),
        "--plist-path",
        str(plist_path),
        "--no-load",
        "--json",
    ])
    assert rc == 0
    installed = json.loads(capsys.readouterr().out)
    assert installed["installed"] is True
    assert Path(installed["plist_path"]).is_file()

    rc_doc = cli.main([
        "desktop",
        "doctor",
        "--state-dir",
        str(state_dir),
        "--socket",
        str(sock),
        "--plist-path",
        str(plist_path),
        "--json",
    ])
    # Socket is not running so doctor exits 1 with structured JSON diagnostics.
    assert rc_doc == 1
    doc_payload = json.loads(capsys.readouterr().out)
    assert len(doc_payload["checks"]) == 7
    assert doc_payload["label"] == DEFAULT_DESKTOP_LABEL


@pytest.mark.darwin_kernel
@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("/usr/bin/swiftc") is None or shutil.which("/usr/bin/codesign") is None,
    reason="requires macOS with swiftc and codesign",
)
def test_signed_helper_bundle_has_stable_identifier(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    binary = compile_macos_helper(state_dir)
    sig_bin = inspect_code_signature(binary)
    assert sig_bin["exists"] is True
    assert sig_bin["signed"] is True
    assert sig_bin["identifier"] == HELPER_BUNDLE_ID
    assert isinstance(sig_bin["sha256"], str) and len(sig_bin["sha256"]) == 64

    bundle_dir = ensure_signed_helper_bundle(
        binary,
        bundle_path=tmp_path / "LooperDesktopHelper.app",
    )
    sig_bundle = inspect_code_signature(bundle_dir)
    assert sig_bundle["exists"] is True
    assert sig_bundle["signed"] is True
    assert sig_bundle["identifier"] == HELPER_BUNDLE_ID
