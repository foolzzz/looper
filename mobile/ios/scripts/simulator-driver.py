#!/usr/bin/env python3
"""Mode M iOS Simulator build, boot, launch, screenshot, and smoke verification driver.

Usage:
    python3 mobile/ios/scripts/simulator-driver.py build [--device "iPhone 18 Pro"]
    python3 mobile/ios/scripts/simulator-driver.py boot [--device "iPhone 18 Pro"]
    python3 mobile/ios/scripts/simulator-driver.py launch [--app <path>] [--deeplink looper://...]
    python3 mobile/ios/scripts/simulator-driver.py screenshot <out.png>
    python3 mobile/ios/scripts/simulator-driver.py smoke [--output /tmp/looper_sim_smoke.png]
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

IOS_DIR = Path(__file__).resolve().parents[1]
DEFAULT_SCHEME = "Looper"
DEFAULT_DEVICE_NAME = "iPhone 18 Pro"
DEFAULT_BUNDLE_ID = "dev.looper.ios"
DEFAULT_DERIVED_DATA = Path("/tmp/looper-ios-simulator-derived")
DEFAULT_SMOKE_OUTPUT = Path("/tmp/looper_sim_smoke.png")


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    capture: bool = True,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=capture,
        check=False,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(cmd)}\n{detail}")
    return result


def list_available_simulators() -> list[dict[str, Any]]:
    """Return available iOS simulator devices from ``xcrun simctl list devices -j``."""
    proc = _run(["xcrun", "simctl", "list", "devices", "-j"])
    payload = json.loads(proc.stdout)
    devices_by_runtime: dict[str, list[dict[str, Any]]] = payload.get("devices", {})
    available: list[dict[str, Any]] = []
    for runtime_id, entries in devices_by_runtime.items():
        if "iOS" not in runtime_id:
            continue
        for entry in entries:
            if not entry.get("isAvailable", False):
                continue
            item = dict(entry)
            item["runtime"] = runtime_id
            available.append(item)
    return available


def select_simulator(preferred_name: str = DEFAULT_DEVICE_NAME) -> dict[str, Any]:
    """Select an available iOS simulator, preferring an already-booted match or ``preferred_name``."""
    devices = list_available_simulators()
    if not devices:
        raise RuntimeError("No available iOS Simulator devices found via xcrun simctl.")

    exact_matches = [d for d in devices if d.get("name") == preferred_name]
    for dev in exact_matches:
        if dev.get("state") == "Booted":
            return dev
    if exact_matches:
        return exact_matches[0]

    booted_iphones = [d for d in devices if d.get("state") == "Booted" and "iPhone" in str(d.get("name", ""))]
    if booted_iphones:
        return booted_iphones[0]

    iphones = [d for d in devices if "iPhone" in str(d.get("name", ""))]
    if iphones:
        return iphones[0]
    return devices[0]


def find_built_app(derived_data: Path = DEFAULT_DERIVED_DATA) -> Path:
    """Locate the built ``Looper.app`` bundle under ``derived_data``."""
    direct = derived_data / "Build" / "Products" / "Debug-iphonesimulator" / "Looper.app"
    if direct.is_dir():
        return direct
    matches = sorted(derived_data.glob("Build/Products/*-iphonesimulator/*.app"))
    if matches:
        return matches[0]
    raise FileNotFoundError(f"No built iOS Simulator .app found under {derived_data}")


def read_bundle_id(app_path: Path, override: str | None = None) -> str:
    if override:
        return override
    info_plist = app_path / "Info.plist"
    if info_plist.is_file():
        with info_plist.open("rb") as fh:
            data = plistlib.load(fh)
        bundle_id = str(data.get("CFBundleIdentifier") or "").strip()
        if bundle_id:
            return bundle_id
    return DEFAULT_BUNDLE_ID


def cmd_boot(device_name: str) -> dict[str, Any]:
    device = select_simulator(device_name)
    udid = str(device["udid"])
    name = str(device["name"])
    if device.get("state") != "Booted":
        print(f"[boot] Booting simulator {name} ({udid})...")
        boot_proc = _run(["xcrun", "simctl", "boot", udid], check=False)
        if boot_proc.returncode != 0 and "Unable to boot device in current state: Booted" not in (
            boot_proc.stderr or ""
        ):
            raise RuntimeError(f"Failed to boot simulator {udid}: {boot_proc.stderr.strip()}")
    _run(["xcrun", "simctl", "bootstatus", udid, "-b"])
    print(f"[boot] Ready: {name} ({udid})")
    return device


def cmd_build(
    *,
    scheme: str = DEFAULT_SCHEME,
    device_name: str = DEFAULT_DEVICE_NAME,
    derived_data: Path = DEFAULT_DERIVED_DATA,
    configuration: str = "Debug",
) -> Path:
    device = select_simulator(device_name)
    resolved_name = str(device["name"])
    print(f"[build] Running xcodegen generate in {IOS_DIR}...")
    _run(["xcodegen", "generate"], cwd=IOS_DIR)

    destination = f"platform=iOS Simulator,name={resolved_name}"
    print(f"[build] Running xcodebuild -scheme {scheme} -destination '{destination}' build...")
    cmd = [
        "xcodebuild",
        "-project",
        str(IOS_DIR / "Looper.xcodeproj"),
        "-scheme",
        scheme,
        "-configuration",
        configuration,
        "-destination",
        destination,
        "-derivedDataPath",
        str(derived_data),
        "build",
        "CODE_SIGNING_ALLOWED=NO",
        "CODE_SIGNING_REQUIRED=NO",
        "CODE_SIGN_IDENTITY=",
    ]
    _run(cmd, cwd=IOS_DIR)
    app_path = find_built_app(derived_data)
    print(f"[build] Built app bundle: {app_path}")
    return app_path


def _parse_launch_pid(output: str) -> int | None:
    match = re.search(r":\s*(\d+)\s*$", output.strip())
    if match:
        return int(match.group(1))
    return None


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def cmd_launch(
    *,
    udid: str | None = None,
    device_name: str = DEFAULT_DEVICE_NAME,
    app_path: Path | None = None,
    derived_data: Path = DEFAULT_DERIVED_DATA,
    bundle_id: str | None = None,
    deeplink: str | None = None,
) -> tuple[str, str, int | None]:
    target_udid = udid or str(cmd_boot(device_name)["udid"])
    resolved_app = app_path or find_built_app(derived_data)
    resolved_bundle_id = read_bundle_id(resolved_app, override=bundle_id)

    print(f"[launch] Installing {resolved_app.name} ({resolved_bundle_id}) on {target_udid}...")
    _run(["xcrun", "simctl", "terminate", target_udid, resolved_bundle_id], check=False)
    _run(["xcrun", "simctl", "install", target_udid, str(resolved_app)])

    launch_proc = _run(["xcrun", "simctl", "launch", target_udid, resolved_bundle_id])
    pid = _parse_launch_pid(launch_proc.stdout)
    print(f"[launch] Launched {resolved_bundle_id} (pid={pid})")

    if deeplink:
        print(f"[launch] Opening deeplink: {deeplink}")
        _run(["xcrun", "simctl", "openurl", target_udid, deeplink])

    return target_udid, resolved_bundle_id, pid


def cmd_screenshot(output_path: Path, *, udid: str | None = None) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    target = udid or "booted"
    _run(["xcrun", "simctl", "io", target, "screenshot", str(output_path)])
    if not output_path.is_file():
        raise RuntimeError(f"Screenshot was not written to {output_path}")
    header = output_path.read_bytes()[:8]
    if header != b"\x89PNG\r\n\x1a\n":
        raise RuntimeError(f"Screenshot at {output_path} is not a valid PNG file")
    size = output_path.stat().st_size
    print(f"[screenshot] Captured {output_path} ({size} bytes)")
    return output_path


def cmd_smoke(
    *,
    scheme: str = DEFAULT_SCHEME,
    device_name: str = DEFAULT_DEVICE_NAME,
    derived_data: Path = DEFAULT_DERIVED_DATA,
    bundle_id: str | None = None,
    deeplink: str | None = None,
    output_path: Path = DEFAULT_SMOKE_OUTPUT,
    stay_alive_seconds: float = 3.5,
) -> dict[str, Any]:
    app_path = cmd_build(scheme=scheme, device_name=device_name, derived_data=derived_data)
    device = cmd_boot(device_name)
    udid = str(device["udid"])
    _, resolved_bundle_id, pid = cmd_launch(
        udid=udid,
        app_path=app_path,
        derived_data=derived_data,
        bundle_id=bundle_id,
        deeplink=deeplink,
    )

    if pid is None:
        raise RuntimeError(f"simctl launch did not report a PID for {resolved_bundle_id}")

    deadline = time.monotonic() + max(3.1, stay_alive_seconds)
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            raise RuntimeError(f"App process {resolved_bundle_id} (pid={pid}) crashed before {stay_alive_seconds:.1f}s")
        time.sleep(0.25)

    # Confirm process is still running after the >3s soak window.
    if not _is_pid_alive(pid):
        raise RuntimeError(f"App process {resolved_bundle_id} (pid={pid}) exited unexpectedly")

    screenshot = cmd_screenshot(output_path, udid=udid)
    summary = {
        "ok": True,
        "scheme": scheme,
        "device": device["name"],
        "udid": udid,
        "bundle_id": resolved_bundle_id,
        "pid": pid,
        "stay_alive_seconds": stay_alive_seconds,
        "screenshot": str(screenshot),
        "screenshot_bytes": screenshot.stat().st_size,
    }
    print(json.dumps(summary, indent=2))
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Mode M iOS Simulator verification driver for Looper.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="Generate Xcode project via xcodegen and build for iOS Simulator.")
    p_build.add_argument("--scheme", default=DEFAULT_SCHEME)
    p_build.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_build.add_argument("--derived-data", type=Path, default=DEFAULT_DERIVED_DATA)
    p_build.add_argument("--configuration", default="Debug")

    p_boot = sub.add_parser("boot", help="Find and boot an available iOS Simulator.")
    p_boot.add_argument("--device", default=DEFAULT_DEVICE_NAME)

    p_launch = sub.add_parser("launch", help="Install and launch built Looper.app in iOS Simulator.")
    p_launch.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_launch.add_argument("--udid", default=None)
    p_launch.add_argument("--app", type=Path, default=None)
    p_launch.add_argument("--derived-data", type=Path, default=DEFAULT_DERIVED_DATA)
    p_launch.add_argument("--bundle-id", default=None)
    p_launch.add_argument("--deeplink", default=None, help="Optional looper:// deeplink to open after launch.")

    p_shot = sub.add_parser("screenshot", help="Capture PNG screenshot of booted iOS Simulator.")
    p_shot.add_argument("output", type=Path)
    p_shot.add_argument("--udid", default=None)

    p_smoke = sub.add_parser("smoke", help="End-to-end build, boot, launch, >3s liveness check, and screenshot.")
    p_smoke.add_argument("--scheme", default=DEFAULT_SCHEME)
    p_smoke.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_smoke.add_argument("--derived-data", type=Path, default=DEFAULT_DERIVED_DATA)
    p_smoke.add_argument("--bundle-id", default=None)
    p_smoke.add_argument("--deeplink", default=None)
    p_smoke.add_argument("--output", type=Path, default=DEFAULT_SMOKE_OUTPUT)
    p_smoke.add_argument("--stay-alive-seconds", type=float, default=3.5)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "build":
            cmd_build(
                scheme=args.scheme,
                device_name=args.device,
                derived_data=args.derived_data,
                configuration=args.configuration,
            )
        elif args.command == "boot":
            cmd_boot(args.device)
        elif args.command == "launch":
            cmd_launch(
                udid=args.udid,
                device_name=args.device,
                app_path=args.app,
                derived_data=args.derived_data,
                bundle_id=args.bundle_id,
                deeplink=args.deeplink,
            )
        elif args.command == "screenshot":
            cmd_screenshot(args.output, udid=args.udid)
        elif args.command == "smoke":
            cmd_smoke(
                scheme=args.scheme,
                device_name=args.device,
                derived_data=args.derived_data,
                bundle_id=args.bundle_id,
                deeplink=args.deeplink,
                output_path=args.output,
                stay_alive_seconds=args.stay_alive_seconds,
            )
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
