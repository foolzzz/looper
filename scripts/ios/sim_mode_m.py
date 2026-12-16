#!/usr/bin/env python3
"""Mode M iOS Simulator loopback visual verification harness (stdlib only).

Selects or boots an available iPhone Simulator via ``xcrun simctl``, builds unsigned
``LooperApp`` for ``iphonesimulator``, installs it, launches each requested tab
(``inbox``, ``chat``, ``workbench``, ``servers``) with Simulator-only loopback pairing
flags, verifies the app process state, captures PNG screenshots, and writes
``manifest.json``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

VALID_TABS: tuple[str, ...] = ("inbox", "chat", "workbench", "servers")
DEFAULT_BUNDLE_ID = "dev.looper.ios"
_IOS_RUNTIME_RE = re.compile(r"SimRuntime\.iOS-(\d+)(?:-(\d+))?(?:-(\d+))?")
_IPHONE_MODEL_RE = re.compile(r"iPhone\s+(\d+)")
_LAUNCH_PID_RE = re.compile(r":\s*(\d+)\s*$")


class SimulatorUnavailableError(RuntimeError):
    """Raised when no usable iOS iPhone Simulator device is available."""


@dataclass(frozen=True)
class SimDevice:
    """Metadata describing an available iOS Simulator device."""

    udid: str
    name: str
    state: str
    runtime: str
    is_available: bool = True


def _parse_runtime_version(runtime_key: str) -> tuple[int, int, int]:
    match = _IOS_RUNTIME_RE.search(runtime_key)
    if not match:
        return (0, 0, 0)
    return tuple(int(part or 0) for part in match.groups())  # type: ignore[return-value]


def _iphone_rank(name: str) -> tuple[int, int, str]:
    match = _IPHONE_MODEL_RE.search(name)
    generation = int(match.group(1)) if match else 0
    pro_bonus = 2 if "Pro Max" in name else 1 if "Pro" in name else 0
    return (generation, pro_bonus, name)


def select_available_iphone_simulator(
    simctl_json: dict[str, Any],
    preferred_name: str | None = None,
) -> SimDevice:
    """Select the best available iPhone Simulator from ``xcrun simctl list devices available -j`` JSON.

    Selection priority:
      1. Matches ``preferred_name`` (if specified, case-insensitive exact then substring);
      2. Already ``Booted`` simulator;
      3. Highest iOS runtime version;
      4. Highest iPhone model generation.
    """
    devices_map = simctl_json.get("devices")
    if not isinstance(devices_map, dict):
        raise SimulatorUnavailableError(
            "Invalid simctl device list payload: missing 'devices' mapping."
        )

    candidates: list[SimDevice] = []
    for runtime_key, entries in devices_map.items():
        if not isinstance(runtime_key, str) or "SimRuntime.iOS-" not in runtime_key:
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            is_available = bool(entry.get("isAvailable", False))
            name = str(entry.get("name") or "").strip()
            udid = str(entry.get("udid") or "").strip()
            state = str(entry.get("state") or "Shutdown").strip()
            if not is_available or not udid or "iphone" not in name.lower():
                continue
            candidates.append(
                SimDevice(
                    udid=udid,
                    name=name,
                    state=state,
                    runtime=runtime_key,
                    is_available=is_available,
                )
            )

    if not candidates:
        raise SimulatorUnavailableError(
            "No available iPhone Simulator devices found. Install an iOS Simulator runtime in Xcode Settings -> Platforms."
        )

    preferred_clean = (preferred_name or "").strip().lower()

    def sort_key(device: SimDevice) -> tuple[int, int, int, tuple[int, int, int], tuple[int, int, str]]:
        exact_pref = 1 if preferred_clean and device.name.lower() == preferred_clean else 0
        substr_pref = 1 if preferred_clean and preferred_clean in device.name.lower() else 0
        booted = 1 if device.state.lower() == "booted" else 0
        return (
            exact_pref,
            substr_pref,
            booted,
            _parse_runtime_version(device.runtime),
            _iphone_rank(device.name),
        )

    if preferred_clean:
        matching = [d for d in candidates if preferred_clean in d.name.lower()]
        if not matching:
            available_names = ", ".join(sorted({d.name for d in candidates}))
            raise SimulatorUnavailableError(
                f"Preferred iPhone Simulator {preferred_name!r} not found. Available: {available_names}"
            )
        candidates = matching

    candidates.sort(key=sort_key, reverse=True)
    return candidates[0]


def build_sim_launch_args(
    server_url: str,
    device_id: str,
    device_token: str,
    tab: str,
) -> list[str]:
    """Build deterministic Simulator-only launch arguments consumed by ``LooperApp``."""
    clean_url = server_url.strip()
    clean_device_id = device_id.strip()
    clean_token = device_token.strip()
    clean_tab = tab.strip().lower()

    if not clean_url:
        raise ValueError("server_url must be non-empty")
    if not clean_device_id:
        raise ValueError("device_id must be non-empty")
    if not clean_token:
        raise ValueError("device_token must be non-empty")
    if clean_tab not in VALID_TABS:
        raise ValueError(f"Unsupported tab {tab!r}; expected one of {', '.join(VALID_TABS)}")

    return [
        "--looper-sim-server-url",
        clean_url,
        "--looper-sim-device-id",
        clean_device_id,
        "--looper-sim-device-token",
        clean_token,
        "--looper-sim-initial-tab",
        clean_tab,
    ]


def build_verification_manifest(
    *,
    device: SimDevice,
    server_url: str,
    bundle_id: str,
    tab_results: Sequence[dict[str, Any]],
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Assemble the machine-readable Mode M verification manifest."""
    timestamp = generated_at or dt.datetime.now(dt.timezone.utc).isoformat()
    normalized_tabs = [dict(item) for item in tab_results]
    all_ok = bool(normalized_tabs) and all(
        bool(item.get("running"))
        and bool(item.get("screenshot"))
        and not item.get("error")
        for item in normalized_tabs
    )
    return {
        "schema_version": 1,
        "mode": "mode_m_ios_simulator",
        "generated_at": timestamp,
        "server_url": server_url,
        "bundle_id": bundle_id,
        "device": {
            "udid": device.udid,
            "name": device.name,
            "runtime": device.runtime,
            "initial_state": device.state,
        },
        "tabs": normalized_tabs,
        "ok": all_ok,
    }


def _run_cmd(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        cwd=str(cwd) if cwd else None,
        check=check,
        capture_output=True,
        text=True,
    )


def _parse_launch_pid(stdout: str) -> int | None:
    match = _LAUNCH_PID_RE.search(stdout.strip())
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _is_app_process_running(udid: str, bundle_id: str, pid: int | None) -> bool:
    proc = _run_cmd(["xcrun", "simctl", "spawn", udid, "launchctl", "list"], check=False)
    if proc.returncode != 0:
        return pid is not None
    for line in proc.stdout.splitlines():
        if bundle_id in line:
            parts = line.split()
            if parts and parts[0].isdigit():
                return True
            if pid is not None and str(pid) in parts:
                return True
    return False


def _build_simulator_app(ios_dir: Path, derived_data_dir: Path) -> Path:
    project_path = ios_dir / "Looper.xcodeproj"
    existed_before = project_path.exists()
    if not existed_before:
        _run_cmd(["xcodegen", "generate"], cwd=ios_dir)
    try:
        _run_cmd(
            [
                "xcodebuild",
                "-project",
                str(project_path),
                "-scheme",
                "LooperApp",
                "-configuration",
                "Debug",
                "-sdk",
                "iphonesimulator",
                "-destination",
                "generic/platform=iOS Simulator",
                "-derivedDataPath",
                str(derived_data_dir),
                "CODE_SIGNING_ALLOWED=NO",
                "build",
            ],
            cwd=ios_dir,
        )
    finally:
        if not existed_before and project_path.exists():
            shutil.rmtree(project_path, ignore_errors=True)

    app_path = derived_data_dir / "Build" / "Products" / "Debug-iphonesimulator" / "Looper.app"
    if not app_path.exists():
        raise FileNotFoundError(f"Built Simulator app bundle not found at {app_path}")
    return app_path


def run_mode_m_verification(
    *,
    server_url: str,
    device_id: str,
    device_token: str,
    tabs: Sequence[str],
    output_dir: Path,
    ios_dir: Path,
    bundle_id: str = DEFAULT_BUNDLE_ID,
    preferred_device_name: str | None = None,
    app_path: Path | None = None,
    settle_seconds: float = 3.0,
) -> dict[str, Any]:
    """Execute end-to-end iOS Simulator build, install, per-tab launch, screenshot capture, and manifest write."""
    output_dir.mkdir(parents=True, exist_ok=True)

    sim_list_proc = _run_cmd(["xcrun", "simctl", "list", "devices", "available", "-j"])
    simctl_json = json.loads(sim_list_proc.stdout)
    device = select_available_iphone_simulator(simctl_json, preferred_name=preferred_device_name)

    if device.state.lower() != "booted":
        _run_cmd(["xcrun", "simctl", "boot", device.udid], check=False)
        _run_cmd(["xcrun", "simctl", "bootstatus", device.udid, "-b"])

    temp_derived: Path | None = None
    try:
        resolved_app_path = app_path
        if resolved_app_path is None:
            temp_derived = Path(tempfile.mkdtemp(prefix="looper-sim-derived-"))
            resolved_app_path = _build_simulator_app(ios_dir, temp_derived)

        _run_cmd(["xcrun", "simctl", "install", device.udid, str(resolved_app_path)])

        tab_results: list[dict[str, Any]] = []
        for tab in tabs:
            launch_args = build_sim_launch_args(server_url, device_id, device_token, tab)
            screenshot_path = output_dir / f"{tab}.png"
            _run_cmd(["xcrun", "simctl", "terminate", device.udid, bundle_id], check=False)

            error_message: str | None = None
            launched_pid: int | None = None
            running = False

            launch_proc = _run_cmd(
                ["xcrun", "simctl", "launch", device.udid, bundle_id, *launch_args],
                check=False,
            )
            if launch_proc.returncode != 0:
                error_message = (launch_proc.stderr or launch_proc.stdout or "simctl launch failed").strip()
            else:
                launched_pid = _parse_launch_pid(launch_proc.stdout)
                if settle_seconds > 0:
                    time.sleep(settle_seconds)
                running = _is_app_process_running(device.udid, bundle_id, launched_pid)
                shot_proc = _run_cmd(
                    ["xcrun", "simctl", "io", device.udid, "screenshot", str(screenshot_path)],
                    check=False,
                )
                if shot_proc.returncode != 0:
                    error_message = (shot_proc.stderr or shot_proc.stdout or "screenshot capture failed").strip()
                elif not screenshot_path.exists() or screenshot_path.stat().st_size == 0:
                    error_message = "captured screenshot file is missing or empty"

            tab_results.append(
                {
                    "tab": tab,
                    "screenshot": screenshot_path.name if screenshot_path.exists() and not error_message else None,
                    "launched_pid": launched_pid,
                    "running": running,
                    "error": error_message,
                }
            )

        manifest = build_verification_manifest(
            device=device,
            server_url=server_url,
            bundle_id=bundle_id,
            tab_results=tab_results,
        )
        manifest_path = output_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return manifest
    finally:
        if temp_derived is not None and temp_derived.exists():
            shutil.rmtree(temp_derived, ignore_errors=True)


def _parse_tabs_arg(raw: str) -> list[str]:
    tabs = [item.strip().lower() for item in raw.split(",") if item.strip()]
    if not tabs:
        raise argparse.ArgumentTypeError("at least one tab must be specified")
    for tab in tabs:
        if tab not in VALID_TABS:
            raise argparse.ArgumentTypeError(
                f"invalid tab {tab!r}; valid choices: {', '.join(VALID_TABS)}"
            )
    return tabs


def build_arg_parser() -> argparse.ArgumentParser:
    repo_root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(
        description="Run Mode M iOS Simulator loopback verification and capture per-tab screenshots."
    )
    parser.add_argument("--server-url", required=True, help="Loopback Looper URL (e.g. http://127.0.0.1:8767)")
    parser.add_argument("--device-id", required=True, help="Mobile device ID for Simulator auto-pairing")
    parser.add_argument("--device-token", required=True, help="Mobile device token (looper_dev_...)")
    parser.add_argument(
        "--tabs",
        type=_parse_tabs_arg,
        default=list(VALID_TABS),
        help=f"Comma-separated tabs to launch and capture (default: {','.join(VALID_TABS)})",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="Directory where per-tab PNG screenshots and manifest.json will be written",
    )
    parser.add_argument(
        "--ios-dir",
        type=Path,
        default=repo_root / "mobile" / "ios",
        help="Path to mobile/ios directory containing project.yml",
    )
    parser.add_argument("--device-name", default=None, help="Preferred iPhone Simulator name (e.g. 'iPhone 16 Pro')")
    parser.add_argument("--bundle-id", default=DEFAULT_BUNDLE_ID, help=f"App bundle ID (default: {DEFAULT_BUNDLE_ID})")
    parser.add_argument(
        "--app-path",
        type=Path,
        default=None,
        help="Optional pre-built Looper.app bundle path to skip xcodebuild",
    )
    parser.add_argument(
        "--settle-seconds",
        type=float,
        default=3.0,
        help="Seconds to wait after launch before checking process state and taking screenshot",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        manifest = run_mode_m_verification(
            server_url=args.server_url,
            device_id=args.device_id,
            device_token=args.device_token,
            tabs=args.tabs,
            output_dir=args.output_dir,
            ios_dir=args.ios_dir,
            bundle_id=args.bundle_id,
            preferred_device_name=args.device_name,
            app_path=args.app_path,
            settle_seconds=args.settle_seconds,
        )
    except (SimulatorUnavailableError, ValueError, FileNotFoundError, subprocess.CalledProcessError) as exc:
        print(f"sim_mode_m error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(manifest, indent=2))
    return 0 if manifest.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
