"""Tests for Mode C read-only smoke suite and ``browser.desktop_doctor`` v1 endpoint."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper import cli
from looper.agents import api_v1
from looper.agents.browser import browser_settings
from looper.agents.browser.desktop.doctor import DEFAULT_DESKTOP_LABEL
from looper.agents.browser.desktop.fake_driver import SimulatedDesktopDriver
from looper.agents.browser.desktop.service import DesktopService
from looper.agents.browser.desktop.smoke import run_smoke
from looper.agents.v1_domains import browser as browser_v1


def _socket() -> Path:
    return Path("/tmp") / f"looper-desktop-smoke-{uuid.uuid4().hex[:8]}.sock"


def _healthy_doctor_report(
    *,
    platform: str = "darwin",
    socket_ok: bool = True,
    ax_ok: bool = True,
) -> dict[str, Any]:
    return {
        "ok": socket_ok and ax_ok,
        "label": DEFAULT_DESKTOP_LABEL,
        "platform": platform,
        "socket": "/tmp/fake.sock",
        "state_dir": "/tmp/fake-state",
        "plist_path": "/tmp/fake.plist",
        "checks": [
            {"id": "launch_agent_plist", "status": "ok", "ok": True, "detail": "ok", "remediation": None},
            {"id": "launchctl_service", "status": "ok", "ok": True, "detail": "ok", "remediation": None},
            {
                "id": "socket_ipc",
                "status": "ok" if socket_ok else "fail",
                "ok": socket_ok,
                "latency_ms": 1.2 if socket_ok else None,
                "detail": "reachable" if socket_ok else "unreachable",
                "remediation": None if socket_ok else "Run `looper desktop restart`.",
            },
            {"id": "helper_signature", "status": "ok", "ok": True, "detail": "signed", "remediation": None},
            {
                "id": "accessibility_permission",
                "status": "ok" if ax_ok else "fail",
                "ok": ax_ok,
                "trusted": ax_ok,
                "detail": "granted" if ax_ok else "not granted",
                "remediation": None if ax_ok else "Grant Accessibility in System Settings.",
            },
            {"id": "screen_recording_permission", "status": "ok", "ok": True, "trusted": True, "detail": "granted", "remediation": None},
            {"id": "machine_lease", "status": "ok", "ok": True, "state": "idle", "detail": "idle", "remediation": None},
        ],
        "remediation": [] if (socket_ok and ax_ok) else ["Fix issues"],
    }


def _finder_driver() -> SimulatedDesktopDriver:
    return SimulatedDesktopDriver(
        windows=[
            {
                "window_id": 101,
                "pid": 500,
                "bundle_id": "com.apple.finder",
                "owner_name": "Finder",
                "title": "Desktop",
                "bounds": {"x": 0, "y": 0, "width": 1200, "height": 800},
                "layer": 0,
            }
        ],
        elements={
            101: [
                {
                    "ref": "e1",
                    "role": "AXStaticText",
                    "title": "Desktop",
                    "description": "Finder root",
                    "value": "Desktop",
                    "bounds": {"x": 10, "y": 10, "width": 200, "height": 30},
                    "enabled": True,
                }
            ]
        },
        accessibility_trusted=True,
        screen_recording_trusted=True,
    )


@pytest.mark.parametrize(
    ("platform", "socket_ok", "ax_ok", "expected_reason"),
    [
        ("linux", True, True, "non_darwin"),
        ("darwin", False, False, "service_unreachable"),
        ("darwin", True, False, "missing_accessibility_permission"),
    ],
)
def test_smoke_honestly_skips_when_prerequisites_missing(
    tmp_path: Path,
    platform: str,
    socket_ok: bool,
    ax_ok: bool,
    expected_reason: str,
) -> None:
    report = run_smoke(
        socket_path=tmp_path / "desktop.sock",
        state_dir=tmp_path,
        platform=platform,
        doctor_runner=lambda **_kw: _healthy_doctor_report(
            platform=platform,
            socket_ok=socket_ok,
            ax_ok=ax_ok,
        ),
    )
    assert report["ok"] is True
    assert report["status"] == "skipped"
    assert report["skipped_reason"] == expected_reason
    assert report["checks"] == []
    assert report["remediation"]


@pytest.mark.parametrize("unsafe_bundle", ["com.google.Chrome", "com.apple.Terminal"])
def test_smoke_refuses_browser_or_forbidden_target_bundle(tmp_path: Path, unsafe_bundle: str) -> None:
    report = run_smoke(
        socket_path=tmp_path / "desktop.sock",
        state_dir=tmp_path,
        target_bundle=unsafe_bundle,
        platform="darwin",
        doctor_runner=lambda **_kw: _healthy_doctor_report(),
    )
    assert report["ok"] is False
    assert report["status"] == "failed"
    assert str(report["error"]).startswith("unsafe_target_bundle:")


def test_smoke_passes_with_zero_steals_browser_exclusion_and_fast_emergency_stop(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    audit_dir = tmp_path / "audit"
    sock = _socket()
    driver = _finder_driver()

    with DesktopService(sock, driver, lease_dir=state_dir, audit_dir=audit_dir, enabled=True):
        report = run_smoke(
            socket_path=sock,
            state_dir=state_dir,
            target_bundle="com.apple.finder",
            platform="darwin",
            doctor_runner=lambda **_kw: _healthy_doctor_report(),
            frontmost_probe=lambda: "com.looper.desktop.host",
        )

    sock.unlink(missing_ok=True)
    assert report["ok"] is True
    assert report["status"] == "passed"
    assert report["skipped_reason"] is None
    assert report["foreground_steals"] == 0
    assert report["operator_switched_app"] is False
    assert isinstance(report["emergency_stop_ms"], float)
    assert report["emergency_stop_ms"] < 200.0

    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["zero_foreground_steals"]["ok"] is True
    assert by_id["browser_exclusion"]["ok"] is True
    assert by_id["browser_exclusion"]["code"] == "browser_app"
    assert by_id["background_ax_readonly"]["ok"] is True
    assert by_id["background_ax_readonly"]["observation_id"]
    assert by_id["emergency_stop"]["ok"] is True
    assert by_id["emergency_stop"]["token_revoked"] is True
    assert by_id["emergency_stop"]["lease_idle_and_healthy"] is True


def test_smoke_detects_foreground_focus_steal(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    audit_dir = tmp_path / "audit"
    sock = _socket()
    driver = _finder_driver()
    sequence = iter([
        "com.looper.desktop.host",  # frontmost_before
        "com.looper.desktop.host",  # step 1 before
        "com.apple.finder",         # step 1 after -> focus steal!
        "com.apple.finder",         # step 2 before
        "com.apple.finder",         # step 2 after
        "com.apple.finder",         # step 3 before
        "com.apple.finder",         # step 3 after
    ])

    with DesktopService(sock, driver, lease_dir=state_dir, audit_dir=audit_dir, enabled=True):
        report = run_smoke(
            socket_path=sock,
            state_dir=state_dir,
            target_bundle="com.apple.finder",
            platform="darwin",
            doctor_runner=lambda **_kw: _healthy_doctor_report(),
            frontmost_probe=lambda: next(sequence, "com.apple.finder"),
        )

    sock.unlink(missing_ok=True)
    assert report["ok"] is False
    assert report["status"] == "failed"
    assert report["foreground_steals"] == 1
    by_id = {c["id"]: c for c in report["checks"]}
    assert by_id["zero_foreground_steals"]["ok"] is False


def test_cli_desktop_smoke_json_outputs_skipped_when_socket_missing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sock = _socket()
    rc = cli.main([
        "desktop",
        "smoke",
        "--state-dir",
        str(tmp_path / "state"),
        "--socket",
        str(sock),
        "--plist-path",
        str(tmp_path / "missing.plist"),
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["status"] == "skipped"
    assert payload["skipped_reason"] in {"non_darwin", "service_unreachable"}


def test_v1_desktop_doctor_endpoint_is_switch_gated_and_redacts_local_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_settings, "_enabled", False)
    monkeypatch.setattr(browser_settings, "_desktop", False)
    assert "browser.desktop_doctor" not in {op.operation_id for op in api_v1.operations()}
    assert "browser.desktop_doctor" not in {op.operation_id for op in browser_v1.active_operations()}

    browser_settings.apply_stored({
        browser_settings.ENABLED_KEY: "true",
        browser_settings.DESKTOP_KEY: "true",
    })
    active_ids = {op.operation_id for op in browser_v1.active_operations()}
    assert "browser.desktop_doctor" in active_ids

    op = next(op for op in browser_v1.DESKTOP_OPERATIONS if op.operation_id == "browser.desktop_doctor")
    assert op.risk == "read"
    assert op.operator_only is True

    monkeypatch.setattr(
        "looper.agents.browser.desktop.doctor.run_doctor",
        lambda: {
            "ok": False,
            "label": "com.looper.desktop",
            "platform": "darwin",
            "socket": "/Users/alice/.looper/desktop-service/desktop.sock",
            "state_dir": "/Users/alice/.looper/desktop-service",
            "plist_path": "/Users/alice/Library/LaunchAgents/com.looper.desktop.plist",
            "checks": [
                {
                    "id": "helper_signature",
                    "status": "fail",
                    "ok": False,
                    "path": "/Users/alice/.looper/desktop-service/bin/looper-desktop-helper",
                    "detail": "Helper binary not built yet (/Users/alice/.looper/desktop-service/bin/looper-desktop-helper)",
                    "remediation": "Run `looper desktop restart`.",
                }
            ],
            "remediation": ["Run `looper desktop restart`."],
        },
    )

    result = asyncio.run(browser_v1.run(SimpleNamespace(), op, {}, None, {}))
    assert result["ok"] is False
    assert "socket" not in result
    assert "state_dir" not in result
    assert "plist_path" not in result
    assert len(result["checks"]) == 1
    assert "path" not in result["checks"][0]
    assert "/Users/alice" not in result["checks"][0]["detail"]
    assert "<local-path>" in result["checks"][0]["detail"]


@pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("LOOPER_DESKTOP_LIVE_SMOKE") != "1",
    reason="live macOS Mode C smoke requires darwin and LOOPER_DESKTOP_LIVE_SMOKE=1",
)
def test_live_macos_mode_c_readonly_smoke() -> None:
    report = run_smoke()
    if report["status"] == "skipped":
        pytest.skip(str(report["skipped_reason"]))
    assert report["ok"] is True
    assert report["status"] == "passed"
    assert report["foreground_steals"] == 0
    assert report["emergency_stop_ms"] is not None
    assert report["emergency_stop_ms"] < 200.0
