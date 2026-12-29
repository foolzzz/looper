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
    request_desktop_permissions,
    restart_launch_agent,
    run_doctor,
    uninstall_launch_agent,
)
from looper.agents.browser.desktop.fake_driver import SimulatedDesktopDriver
from looper.agents.browser.desktop.macos_driver import (
    HELPER_APP_NAME,
    HELPER_BINARY_NAME,
    HELPER_BUNDLE_ID,
    HELPER_EXECUTABLE_NAME,
    compile_macos_helper,
    desktop_app_bundle_path,
    ensure_signed_helper_bundle,
    inspect_code_signature,
)
from looper.agents.browser.desktop.service import DesktopService


def _socket() -> Path:
    return Path("/tmp") / f"looper-desktop-doc-{uuid.uuid4().hex[:8]}.sock"


def test_doctor_reports_all_seven_checks_green_when_healthy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOPER_COMPUTER_USE_APP", "none")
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
        build_helper=False,
        platform="darwin",
    )
    assert installed["ok"] is True
    assert plist_path.is_file()
    parsed_plist = plistlib.loads(plist_path.read_bytes())
    assert parsed_plist["LimitLoadToSessionType"] == "Aqua"
    assert parsed_plist["Label"] == DEFAULT_DESKTOP_LABEL
    assert parsed_plist["ProgramArguments"][0].endswith(
        f"/bin/{HELPER_APP_NAME}/Contents/MacOS/{HELPER_EXECUTABLE_NAME}"
    )
    assert "--serve" in parsed_plist["ProgramArguments"]
    assert "desktop-service" not in parsed_plist["ProgramArguments"]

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
        build_helper=False,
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


def test_doctor_flags_legacy_python_wrapped_plist_and_install_cleans_stale_binary(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    bin_dir = state_dir / "bin"
    bin_dir.mkdir(parents=True)
    stale_bin = bin_dir / HELPER_BINARY_NAME
    stale_bin.write_text("stale", encoding="utf-8")

    plist_path = tmp_path / "LaunchAgents" / f"{DEFAULT_DESKTOP_LABEL}.plist"
    plist_path.parent.mkdir(parents=True)
    legacy_plist = {
        "Label": DEFAULT_DESKTOP_LABEL,
        "LimitLoadToSessionType": "Aqua",
        "ProgramArguments": ["/usr/bin/python3", "-m", "looper.cli", "desktop-service", "serve"],
    }
    plist_path.write_bytes(plistlib.dumps(legacy_plist, fmt=plistlib.FMT_XML))

    report = run_doctor(
        socket_path=_socket(),
        state_dir=state_dir,
        plist_path=plist_path,
        uid=501,
        platform="darwin",
        run_cmd=lambda _argv, _t: (113, "", "not loaded"),
        signature_inspector=lambda p: {"path": str(p), "exists": False, "signed": False, "identifier": None},
    )
    plist_check = next(c for c in report["checks"] if c["id"] == "launch_agent_plist")
    assert plist_check["ok"] is False
    assert "Legacy Python-wrapped" in plist_check["detail"]
    assert "install-agent" in (plist_check["remediation"] or "")

    installed = install_launch_agent(
        label=DEFAULT_DESKTOP_LABEL,
        socket_path=_socket(),
        state_dir=state_dir,
        plist_path=plist_path,
        load=False,
        build_helper=False,
        platform="darwin",
    )
    assert installed["ok"] is True
    assert not stale_bin.exists()


def test_install_agent_and_doctor_prefer_bundled_app_and_clean_stale_state_bin(
    tmp_path: Path,
) -> None:
    bundled_app = tmp_path / "Applications" / "Looper.app" / "Contents" / "Resources" / HELPER_APP_NAME
    bundled_exe = bundled_app / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME
    bundled_exe.parent.mkdir(parents=True)
    bundled_exe.write_bytes(b"#!/bin/sh\n")

    state_dir = tmp_path / "state"
    stale_app = desktop_app_bundle_path(state_dir)
    stale_exe = stale_app / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME
    stale_exe.parent.mkdir(parents=True)
    stale_exe.write_bytes(b"old")
    stale_bin = state_dir / "bin" / HELPER_BINARY_NAME
    stale_bin.write_text("stale", encoding="utf-8")

    plist_path = tmp_path / "LaunchAgents" / f"{DEFAULT_DESKTOP_LABEL}.plist"
    sock = _socket()

    installed = install_launch_agent(
        label=DEFAULT_DESKTOP_LABEL,
        socket_path=sock,
        state_dir=state_dir,
        plist_path=plist_path,
        app_bundle=bundled_app,
        load=False,
        platform="darwin",
    )
    assert installed["ok"] is True
    assert installed["bundled"] is True
    assert installed["app_bundle"] == str(bundled_app)
    assert installed["executable"] == str(bundled_exe)
    assert not stale_app.exists()
    assert not stale_bin.exists()

    parsed_plist = plistlib.loads(plist_path.read_bytes())
    assert parsed_plist["ProgramArguments"][0] == str(bundled_exe)

    inspected_paths: list[Path] = []

    def fake_sig(path: Path) -> dict[str, object]:
        inspected_paths.append(path)
        return {
            "path": str(path),
            "exists": True,
            "signed": True,
            "identifier": HELPER_BUNDLE_ID,
            "authority": "adhoc",
            "cdhash": "cafebabe",
            "sha256": "1" * 64,
        }

    driver = SimulatedDesktopDriver(accessibility_trusted=True, screen_recording_trusted=True)
    with DesktopService(sock, driver, lease_dir=state_dir, audit_dir=tmp_path / "audit", enabled=True):
        report = run_doctor(
            socket_path=sock,
            state_dir=state_dir,
            plist_path=plist_path,
            uid=501,
            platform="darwin",
            run_cmd=lambda _argv, _t: (0, "state = running\npid = 9001\n", ""),
            signature_inspector=fake_sig,
        )

    assert report["ok"] is True
    assert inspected_paths == [bundled_app]
    sock.unlink(missing_ok=True)


def test_request_desktop_permissions_rpc_and_binary_fallback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_dir = tmp_path / "state"
    sock = _socket()

    # 1. RPC path against a live DesktopService.
    driver = SimulatedDesktopDriver(accessibility_trusted=False, screen_recording_trusted=False)
    with DesktopService(sock, driver, lease_dir=state_dir, audit_dir=tmp_path / "audit", enabled=True):
        res_rpc = request_desktop_permissions(
            socket_path=sock,
            state_dir=state_dir,
            platform="darwin",
        )
        assert res_rpc["ok"] is True
        assert res_rpc["prompted"] is True
        assert res_rpc["method"] == "rpc"
        assert res_rpc["accessibility_trusted"] is False
        assert res_rpc["screen_recording_trusted"] is False

        if sys.platform == "darwin":
            rc = cli.main([
                "desktop",
                "request-permissions",
                "--socket",
                str(sock),
                "--state-dir",
                str(state_dir),
                "--json",
            ])
            assert rc == 0
            cli_payload = json.loads(capsys.readouterr().out)
            assert cli_payload["ok"] is True
            assert cli_payload["method"] == "rpc"

    sock.unlink(missing_ok=True)

    # 2. Fallback to binary --request-permissions when socket is unreachable.
    bundled_app = tmp_path / "Looper.app" / "Contents" / "Resources" / HELPER_APP_NAME
    bundled_exe = bundled_app / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME
    bundled_exe.parent.mkdir(parents=True)
    bundled_exe.write_bytes(b"#!/bin/sh\n")
    invoked: list[list[str]] = []

    def fake_run_cmd(argv: list[str], _timeout: float) -> tuple[int, str, str]:
        invoked.append(list(argv))
        return (
            0,
            json.dumps({
                "ok": True,
                "prompted": True,
                "accessibility_trusted": True,
                "screen_recording_trusted": False,
                "bundle_id": HELPER_BUNDLE_ID,
            }),
            "",
        )

    res_bin = request_desktop_permissions(
        socket_path=sock,
        state_dir=state_dir,
        app_bundle=bundled_app,
        platform="darwin",
        run_cmd=fake_run_cmd,
    )
    assert res_bin["ok"] is True
    assert res_bin["prompted"] is True
    assert res_bin["method"] == "binary"
    assert res_bin["bundled"] is True
    assert res_bin["accessibility_trusted"] is True
    assert res_bin["screen_recording_trusted"] is False
    assert invoked == [[str(bundled_exe), "--request-permissions"]]


@pytest.mark.darwin_kernel
@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("/usr/bin/swiftc") is None or shutil.which("/usr/bin/codesign") is None,
    reason="requires macOS with swiftc and codesign",
)
def test_signed_helper_bundle_has_stable_identifier(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    binary = compile_macos_helper(state_dir)
    app_dir = desktop_app_bundle_path(state_dir)
    assert binary == app_dir / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME
    assert (app_dir / "Contents" / "Resources" / "AppIcon.icns").is_file()
    info = plistlib.loads((app_dir / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleName"] == HELPER_EXECUTABLE_NAME
    assert info["CFBundleDisplayName"] == HELPER_EXECUTABLE_NAME
    assert info["CFBundleExecutable"] == HELPER_EXECUTABLE_NAME
    assert info["CFBundleIdentifier"] == HELPER_BUNDLE_ID
    assert info["LSUIElement"] is True
    assert info["CFBundleIconFile"] == "AppIcon"

    sig_app = inspect_code_signature(app_dir)
    assert sig_app["exists"] is True
    assert sig_app["signed"] is True
    assert sig_app["identifier"] == HELPER_BUNDLE_ID
    assert isinstance(sig_app["sha256"], str) and len(sig_app["sha256"]) == 64

    # Idempotent rebuild must not churn cdhash.
    cdhash_first = sig_app["cdhash"]
    binary_second = compile_macos_helper(state_dir)
    assert binary_second == binary
    assert inspect_code_signature(app_dir)["cdhash"] == cdhash_first

    bundle_dir = ensure_signed_helper_bundle(
        binary,
        bundle_path=tmp_path / HELPER_APP_NAME,
    )
    sig_bundle = inspect_code_signature(bundle_dir)
    assert sig_bundle["exists"] is True
    assert sig_bundle["signed"] is True
    assert sig_bundle["identifier"] == HELPER_BUNDLE_ID
