"""Unit tests for the Mode M iOS Simulator loopback verification harness."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "ios" / "sim_mode_m.py"
SPEC = importlib.util.spec_from_file_location("sim_mode_m", SCRIPT_PATH)
assert SPEC and SPEC.loader
sim_mode_m = importlib.util.module_from_spec(SPEC)
sys.modules["sim_mode_m"] = sim_mode_m
SPEC.loader.exec_module(sim_mode_m)


SAMPLE_SIMCTL_JSON = {
    "devices": {
        "com.apple.CoreSimulator.SimRuntime.watchOS-11-0": [
            {
                "udid": "WATCH-1",
                "name": "Apple Watch Series 10",
                "state": "Booted",
                "isAvailable": True,
            }
        ],
        "com.apple.CoreSimulator.SimRuntime.iOS-17-5": [
            {
                "udid": "IPAD-17",
                "name": "iPad Pro 13-inch",
                "state": "Booted",
                "isAvailable": True,
            },
            {
                "udid": "IPHONE-15-BOOTED",
                "name": "iPhone 15 Pro",
                "state": "Booted",
                "isAvailable": True,
            },
        ],
        "com.apple.CoreSimulator.SimRuntime.iOS-18-2": [
            {
                "udid": "IPHONE-16-UNAVAILABLE",
                "name": "iPhone 16 Pro Max",
                "state": "Shutdown",
                "isAvailable": False,
            },
            {
                "udid": "IPHONE-16-PRO",
                "name": "iPhone 16 Pro",
                "state": "Shutdown",
                "isAvailable": True,
            },
            {
                "udid": "IPHONE-16",
                "name": "iPhone 16",
                "state": "Shutdown",
                "isAvailable": True,
            },
        ],
    }
}


def test_select_available_iphone_simulator_prefers_booted_then_newest_runtime():
    chosen = sim_mode_m.select_available_iphone_simulator(SAMPLE_SIMCTL_JSON)
    assert chosen.udid == "IPHONE-15-BOOTED"
    assert chosen.name == "iPhone 15 Pro"
    assert chosen.state == "Booted"

    # When none are booted, picks highest iOS runtime and newest Pro iPhone model.
    all_shutdown = json.loads(json.dumps(SAMPLE_SIMCTL_JSON))
    for entries in all_shutdown["devices"].values():
        for entry in entries:
            entry["state"] = "Shutdown"
    newest = sim_mode_m.select_available_iphone_simulator(all_shutdown)
    assert newest.udid == "IPHONE-16-PRO"
    assert newest.runtime == "com.apple.CoreSimulator.SimRuntime.iOS-18-2"


def test_select_available_iphone_simulator_honors_preferred_name():
    chosen = sim_mode_m.select_available_iphone_simulator(
        SAMPLE_SIMCTL_JSON,
        preferred_name="iPhone 16",
    )
    assert chosen.udid == "IPHONE-16"
    assert chosen.name == "iPhone 16"

    with pytest.raises(sim_mode_m.SimulatorUnavailableError, match="iPhone 99"):
        sim_mode_m.select_available_iphone_simulator(
            SAMPLE_SIMCTL_JSON,
            preferred_name="iPhone 99",
        )


def test_select_available_iphone_simulator_errors_when_no_available_iphone_exists():
    with pytest.raises(sim_mode_m.SimulatorUnavailableError, match="No available iPhone Simulator"):
        sim_mode_m.select_available_iphone_simulator({"devices": {}})

    only_unavailable = {
        "devices": {
            "com.apple.CoreSimulator.SimRuntime.iOS-18-2": [
                {"udid": "X", "name": "iPhone 16", "state": "Shutdown", "isAvailable": False},
                {"udid": "Y", "name": "iPad Air", "state": "Shutdown", "isAvailable": True},
            ]
        }
    }
    with pytest.raises(sim_mode_m.SimulatorUnavailableError, match="No available iPhone Simulator"):
        sim_mode_m.select_available_iphone_simulator(only_unavailable)

    with pytest.raises(sim_mode_m.SimulatorUnavailableError, match="missing 'devices'"):
        sim_mode_m.select_available_iphone_simulator({})


def test_build_sim_launch_args_formats_all_tabs_and_validates_inputs():
    for tab in ("inbox", "chat", "workbench", "servers"):
        args = sim_mode_m.build_sim_launch_args(
            server_url="http://127.0.0.1:8767",
            device_id="dev-sim-01",
            device_token="looper_dev_test123",
            tab=tab,
        )
        assert args == [
            "--looper-sim-server-url",
            "http://127.0.0.1:8767",
            "--looper-sim-device-id",
            "dev-sim-01",
            "--looper-sim-device-token",
            "looper_dev_test123",
            "--looper-sim-initial-tab",
            tab,
        ]

    with pytest.raises(ValueError, match="Unsupported tab"):
        sim_mode_m.build_sim_launch_args("http://127.0.0.1:8767", "d1", "looper_dev_x", "settings")
    with pytest.raises(ValueError, match="server_url"):
        sim_mode_m.build_sim_launch_args("   ", "d1", "looper_dev_x", "inbox")
    with pytest.raises(ValueError, match="device_token"):
        sim_mode_m.build_sim_launch_args("http://127.0.0.1:8767", "d1", "", "inbox")


def test_build_verification_manifest_tracks_pass_and_failure_states():
    device = sim_mode_m.SimDevice(
        udid="SIM-UDID-1",
        name="iPhone 16 Pro",
        state="Booted",
        runtime="com.apple.CoreSimulator.SimRuntime.iOS-18-2",
    )
    ok_manifest = sim_mode_m.build_verification_manifest(
        device=device,
        server_url="http://127.0.0.1:8767",
        bundle_id="dev.looper.ios",
        tab_results=[
            {"tab": "inbox", "screenshot": "inbox.png", "launched_pid": 4100, "running": True, "error": None},
            {"tab": "chat", "screenshot": "chat.png", "launched_pid": 4101, "running": True, "error": None},
        ],
        generated_at="2026-12-16T10:00:00Z",
    )
    assert ok_manifest["ok"] is True
    assert ok_manifest["schema_version"] == 1
    assert ok_manifest["device"]["udid"] == "SIM-UDID-1"
    assert len(ok_manifest["tabs"]) == 2

    failed_manifest = sim_mode_m.build_verification_manifest(
        device=device,
        server_url="http://127.0.0.1:8767",
        bundle_id="dev.looper.ios",
        tab_results=[
            {"tab": "inbox", "screenshot": "inbox.png", "launched_pid": 4100, "running": True, "error": None},
            {"tab": "servers", "screenshot": None, "launched_pid": None, "running": False, "error": "crash"},
        ],
        generated_at="2026-12-16T10:00:00Z",
    )
    assert failed_manifest["ok"] is False


def test_cli_runs_end_to_end_with_mocked_simctl_and_writes_manifest(tmp_path, monkeypatch):
    fake_app = tmp_path / "Looper.app"
    fake_app.mkdir()
    out_dir = tmp_path / "artifacts"
    commands: list[list[str]] = []

    def fake_run_cmd(args, *, cwd=None, check=True):
        cmd = list(args)
        commands.append(cmd)
        if cmd[:4] == ["xcrun", "simctl", "list", "devices"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(SAMPLE_SIMCTL_JSON), stderr="")
        if cmd[:3] == ["xcrun", "simctl", "launch"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="dev.looper.ios: 55123\n", stderr="")
        if cmd[:3] == ["xcrun", "simctl", "spawn"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="55123\t0\tUIKitApplication:dev.looper.ios[1234]\n", stderr="")
        if cmd[:3] == ["xcrun", "simctl", "io"] and "screenshot" in cmd:
            Path(cmd[-1]).write_bytes(b"\x89PNG\r\n\x1a\nfake-png")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sim_mode_m, "_run_cmd", fake_run_cmd)

    rc = sim_mode_m.main(
        [
            "--server-url",
            "http://127.0.0.1:8767",
            "--device-id",
            "dev-sim-99",
            "--device-token",
            "looper_dev_sim99",
            "--tabs",
            "inbox,chat",
            "--output-dir",
            str(out_dir),
            "--app-path",
            str(fake_app),
            "--settle-seconds",
            "0",
        ]
    )
    assert rc == 0
    manifest_path = out_dir / "manifest.json"
    assert manifest_path.exists()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["ok"] is True
    assert [t["tab"] for t in manifest["tabs"]] == ["inbox", "chat"]
    assert (out_dir / "inbox.png").exists()
    assert (out_dir / "chat.png").exists()
    assert any("--looper-sim-initial-tab" in cmd and "inbox" in cmd for cmd in commands)
    assert any("--looper-sim-initial-tab" in cmd and "chat" in cmd for cmd in commands)
