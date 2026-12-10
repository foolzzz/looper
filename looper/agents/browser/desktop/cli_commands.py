"""Standalone ``looper desktop-service`` CLI for the Aqua LaunchAgent ``com.looper.desktop``.

Runs completely independently of ``looper serve``:
- ``serve``: starts ``DesktopService`` on the requested Unix domain socket;
- ``status``: opens a transient status check against the running socket (or reports unavailable);
- ``stop``: sends emergency stop and revokes any active machine lease;
- ``print-launchd-plist``: renders the macOS Aqua ``LaunchAgent`` plist XML for ``com.looper.desktop``.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from .client import DesktopClient
from .fake_driver import SimulatedDesktopDriver
from .lease import MachineLease
from .macos_driver import MacOSDesktopDriver
from .service import DEFAULT_IDLE_TIMEOUT_S, DesktopService

DEFAULT_DESKTOP_LABEL = "com.looper.desktop"


def default_state_dir() -> Path:
    return Path.home() / ".looper" / "desktop-service"


def default_socket_path() -> Path:
    return default_state_dir() / "desktop.sock"


def render_launchd_plist(
    *,
    label: str = DEFAULT_DESKTOP_LABEL,
    looper_bin: str | Path | None = None,
    socket_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    log_dir: str | Path | None = None,
) -> str:
    """Render an Aqua GUI LaunchAgent plist for ``com.looper.desktop``."""
    resolved_state = Path(state_dir).expanduser().resolve() if state_dir else default_state_dir()
    resolved_socket = Path(socket_path).expanduser().resolve() if socket_path else (resolved_state / "desktop.sock")
    resolved_logs = Path(log_dir).expanduser().resolve() if log_dir else (resolved_state / "logs")
    if looper_bin is not None:
        exe = str(Path(looper_bin).expanduser())
    else:
        exe = shutil.which("looper") or sys.executable
    program_args = (
        [exe, "-m", "looper.cli"]
        if Path(exe).name.startswith("python")
        else [exe]
    )
    program_args.extend([
        "desktop-service",
        "serve",
        "--socket",
        str(resolved_socket),
        "--state-dir",
        str(resolved_state),
    ])
    plist: dict[str, Any] = {
        "Label": label,
        "LimitLoadToSessionType": "Aqua",
        "ProgramArguments": program_args,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(resolved_logs / "desktop-service.out.log"),
        "StandardErrorPath": str(resolved_logs / "desktop-service.err.log"),
        "ProcessType": "Interactive",
        "EnvironmentVariables": {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        },
    }
    return plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")


def run(args: argparse.Namespace) -> int:
    sub = args.desktop_service_command
    if sub == "print-launchd-plist":
        xml = render_launchd_plist(
            label=args.label,
            looper_bin=args.looper_bin,
            socket_path=args.socket,
            state_dir=args.state_dir,
        )
        print(xml, end="")
        return 0
    if sub == "status":
        return _cmd_status(args)
    if sub == "stop":
        return _cmd_stop(args)
    if sub == "serve":
        return _cmd_serve(args)
    print(f"error: unknown desktop-service command {sub!r}", file=sys.stderr)
    return 2


def _cmd_status(args: argparse.Namespace) -> int:
    socket_path = Path(args.socket).expanduser() if args.socket else default_socket_path()
    client = DesktopClient(socket_path)
    opened = client.open_session()
    if opened.code == "ok":
        try:
            health = client.request("health")
            payload: dict[str, Any] = {
                "running": True,
                "socket": str(socket_path),
                "code": health.code,
                "health": dict(health.body),
            }
        finally:
            client.request("stop")
        _print_output(payload, as_json=bool(args.json))
        return 0 if payload["code"] == "ok" else 1

    # Socket may be busy (held by another active session) or unavailable.
    is_busy = opened.code.startswith("in use by ")
    payload = {
        "running": is_busy,
        "socket": str(socket_path),
        "code": opened.code,
        "holder_session_id": opened.body.get("holder_session_id"),
    }
    _print_output(payload, as_json=bool(args.json))
    return 0 if is_busy else 1


def _cmd_stop(args: argparse.Namespace) -> int:
    socket_path = Path(args.socket).expanduser() if args.socket else default_socket_path()
    state_dir = Path(args.state_dir).expanduser() if args.state_dir else socket_path.parent
    lease = MachineLease(state_dir)
    revoked_lease = lease.force_revoke(None)
    client = DesktopClient(socket_path)
    opened = client.open_session()
    stop_code = opened.code
    if opened.code == "ok":
        stop_resp = client.request("stop")
        stop_code = stop_resp.code
    payload = {
        "socket": str(socket_path),
        "lease_revoked": revoked_lease,
        "stop_code": stop_code,
    }
    _print_output(payload, as_json=bool(args.json))
    return 0 if (revoked_lease or stop_code == "ok") else 1


def _cmd_serve(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir).expanduser() if args.state_dir else default_state_dir()
    socket_path = Path(args.socket).expanduser() if args.socket else (state_dir / "desktop.sock")
    audit_dir = Path(args.audit_dir).expanduser() if args.audit_dir else (state_dir / "audit")
    idle_timeout_s = float(args.idle_timeout) if args.idle_timeout is not None else DEFAULT_IDLE_TIMEOUT_S

    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state_dir, 0o700)
    if socket_path.exists():
        # Refuse to silently clobber a live listener; only clean stale socket on explicit startup if unconnectable.
        probe = DesktopClient(socket_path, timeouts={"session.open": 0.5}).open_session()
        if probe.code == "ok":
            DesktopClient(socket_path).request("stop", session_id=probe.body.get("session_id"), capability=probe.body.get("capability"))
            print(f"error: desktop-service already running on {socket_path}", file=sys.stderr)
            return 1
        if probe.code.startswith("in use by "):
            print(f"error: desktop-service already running on {socket_path} ({probe.code})", file=sys.stderr)
            return 1
        socket_path.unlink(missing_ok=True)

    driver: Any
    if args.fake_driver:
        driver = SimulatedDesktopDriver()
    else:
        driver = MacOSDesktopDriver(state_dir)

    service = DesktopService(
        socket_path,
        driver,
        lease_dir=state_dir,
        audit_dir=audit_dir,
        idle_timeout_s=idle_timeout_s,
        enabled=True,
    )
    stop_event = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    try:
        service.start()
        print(f"looper desktop-service listening on {socket_path}", flush=True)
        while not stop_event.wait(timeout=0.5):
            if service.endpoint.failure is not None:
                print(f"error: desktop listener failed: {service.endpoint.failure}", file=sys.stderr)
                return 1
    finally:
        service.close()
        if hasattr(driver, "close"):
            driver.close()
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
    return 0


def _print_output(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for key, value in payload.items():
            print(f"{key}: {value}")
