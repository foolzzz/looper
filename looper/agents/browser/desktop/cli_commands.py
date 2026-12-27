"""Standalone ``looper desktop-service`` CLI for the Aqua LaunchAgent ``com.looper.desktop``.

Runs completely independently of ``looper serve``:
- ``serve``: starts ``DesktopService`` on the requested Unix domain socket and listens for
  ``SIGUSR1`` emergency stop signals in addition to ``SIGINT``/``SIGTERM``;
- ``status``: opens a transient status check against the running socket (or reports busy/unavailable);
- ``stop``: signals the running daemon via ``<state-dir>/service.pid`` (``SIGUSR1``) to halt
  any active session immediately, clears any active machine lease, and sends RPC ``stop`` if idle;
- ``print-launchd-plist``: renders the macOS Aqua ``LaunchAgent`` plist XML for ``com.looper.desktop``.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import signal
import stat
import sys
import threading
from pathlib import Path
from typing import Any

from .client import DesktopClient
from .doctor import (
    DEFAULT_DESKTOP_LABEL,
    DEFAULT_RESTART_READY_TIMEOUT_S,
    install_launch_agent,
    restart_launch_agent,
    run_doctor,
    uninstall_launch_agent,
)
from .fake_driver import SimulatedDesktopDriver
from .lease import MachineLease
from .macos_driver import MacOSDesktopDriver
from .service import DEFAULT_IDLE_TIMEOUT_S, SERVICE_PID_FILENAME, DesktopService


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
    if sub == "doctor":
        return _cmd_doctor(args)
    if sub == "install-agent":
        return _cmd_install_agent(args)
    if sub == "uninstall-agent":
        return _cmd_uninstall_agent(args)
    if sub == "restart":
        return _cmd_restart(args)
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


def _signal_daemon_emergency_stop(state_dir: Path) -> bool:
    pid_path = state_dir / SERVICE_PID_FILENAME
    try:
        if not pid_path.is_file() or pid_path.is_symlink():
            return False
        raw = pid_path.read_text(encoding="ascii").strip()
        pid = int(raw)
        if pid <= 0 or pid == os.getpid():
            return False
        sig = getattr(signal, "SIGUSR1", signal.SIGTERM)
        os.kill(pid, sig)
        return True
    except (OSError, ValueError):
        return False


def _cmd_stop(args: argparse.Namespace) -> int:
    socket_path = Path(args.socket).expanduser() if args.socket else default_socket_path()
    state_dir = Path(args.state_dir).expanduser() if args.state_dir else socket_path.parent

    # 1. Signal the running daemon (if separate process) to invoke emergency_stop_all() immediately.
    daemon_signaled = _signal_daemon_emergency_stop(state_dir)

    # 2. Revoke machine lease directly on disk.
    lease = MachineLease(state_dir)
    revoked_lease = lease.force_revoke(None)

    # 3. Also issue an RPC stop when the socket is reachable and idle.
    client = DesktopClient(socket_path, timeouts={"session.open": 1.0, "stop": 2.0})
    opened = client.open_session()
    stop_code = opened.code
    if opened.code == "ok":
        stop_resp = client.request("stop")
        stop_code = stop_resp.code

    payload = {
        "socket": str(socket_path),
        "daemon_signaled": daemon_signaled,
        "lease_revoked": revoked_lease,
        "stop_code": stop_code,
    }
    _print_output(payload, as_json=bool(args.json))
    return 0 if (daemon_signaled or revoked_lease or stop_code == "ok") else 1


def _cmd_serve(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir).expanduser() if args.state_dir else default_state_dir()
    socket_path = Path(args.socket).expanduser() if args.socket else (state_dir / "desktop.sock")
    audit_dir = Path(args.audit_dir).expanduser() if args.audit_dir else (state_dir / "audit")
    idle_timeout_s = float(args.idle_timeout) if args.idle_timeout is not None else DEFAULT_IDLE_TIMEOUT_S

    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state_dir, 0o700)
    if socket_path.exists() or socket_path.is_symlink():
        st = socket_path.lstat()
        if not stat.S_ISSOCK(st.st_mode):
            print(f"error: refusing to overwrite non-socket path {socket_path}", file=sys.stderr)
            return 1
        # Refuse to silently clobber a live listener; only clean stale socket if unconnectable.
        probe = DesktopClient(socket_path, timeouts={"session.open": 0.5}).open_session()
        if probe.code == "ok":
            DesktopClient(socket_path).request(
                "stop",
                session_id=probe.body.get("session_id"),
                capability=probe.body.get("capability"),
            )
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
    emergency_event = threading.Event()

    def _on_shutdown(_signum: int, _frame: Any) -> None:
        stop_event.set()

    def _on_emergency_stop(_signum: int, _frame: Any) -> None:
        emergency_event.set()

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    has_usr1 = hasattr(signal, "SIGUSR1")
    prev_usr1 = signal.getsignal(signal.SIGUSR1) if has_usr1 else None
    signal.signal(signal.SIGINT, _on_shutdown)
    signal.signal(signal.SIGTERM, _on_shutdown)
    if has_usr1:
        signal.signal(signal.SIGUSR1, _on_emergency_stop)

    try:
        service.start()
        print(f"looper desktop-service listening on {socket_path}", flush=True)
        while not stop_event.wait(timeout=0.25):
            if emergency_event.is_set():
                emergency_event.clear()
                service.emergency_stop_all()
            if service.endpoint.failure is not None:
                print(f"error: desktop listener failed: {service.endpoint.failure}", file=sys.stderr)
                return 1
    finally:
        service.close()
        if hasattr(driver, "close"):
            driver.close()
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        if has_usr1 and prev_usr1 is not None:
            signal.signal(signal.SIGUSR1, prev_usr1)
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = run_doctor(
        label=getattr(args, "label", None) or DEFAULT_DESKTOP_LABEL,
        plist_path=getattr(args, "plist_path", None),
        socket_path=getattr(args, "socket", None),
        state_dir=getattr(args, "state_dir", None),
        app_dir=getattr(args, "app_dir", None),
    )
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"label: {report['label']}  ok: {report['ok']}")
        for check in report["checks"]:
            line = f"[{check['status'].upper():4s}] {check['name']}: {check['detail']}"
            print(line)
            if check.get("remediation"):
                print(f"       fix: {check['remediation']}")
    return 0 if report["ok"] else 1


def _cmd_install_agent(args: argparse.Namespace) -> int:
    label = getattr(args, "label", None) or DEFAULT_DESKTOP_LABEL
    xml = render_launchd_plist(
        label=label,
        looper_bin=getattr(args, "looper_bin", None),
        socket_path=getattr(args, "socket", None),
        state_dir=getattr(args, "state_dir", None),
    )
    result = install_launch_agent(
        plist_xml=xml,
        label=label,
        plist_path=getattr(args, "plist_path", None),
        state_dir=getattr(args, "state_dir", None),
    )
    _print_output(result, as_json=bool(getattr(args, "json", False)))
    return 0 if result.get("ok") else 1


def _cmd_uninstall_agent(args: argparse.Namespace) -> int:
    label = getattr(args, "label", None) or DEFAULT_DESKTOP_LABEL
    result = uninstall_launch_agent(
        label=label,
        plist_path=getattr(args, "plist_path", None),
    )
    _print_output(result, as_json=bool(getattr(args, "json", False)))
    return 0 if result.get("ok") else 1


def _cmd_restart(args: argparse.Namespace) -> int:
    label = getattr(args, "label", None) or DEFAULT_DESKTOP_LABEL
    timeout = getattr(args, "timeout", None)
    result = restart_launch_agent(
        label=label,
        plist_path=getattr(args, "plist_path", None),
        socket_path=getattr(args, "socket", None),
        state_dir=getattr(args, "state_dir", None),
        ready_timeout_s=DEFAULT_RESTART_READY_TIMEOUT_S if timeout is None else float(timeout),
    )
    _print_output(result, as_json=bool(getattr(args, "json", False)))
    return 0 if result.get("ok") else 1


def _print_output(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for key, value in payload.items():
            print(f"{key}: {value}")
