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
import errno
import fcntl
import json
import os
import plistlib
import signal
import stat
import sys
import threading
from pathlib import Path
from typing import Any

from .client import DesktopClient, probe_socket_listener
from .doctor import (
    install_launch_agent,
    request_desktop_permissions,
    restart_launch_agent,
    run_doctor,
    uninstall_launch_agent,
)
from .fake_driver import SimulatedDesktopDriver
from .lease import MachineLease
from .macos_driver import (
    MacOSDesktopDriver,
    compile_macos_helper,
    resolve_desktop_app_executable,
)
from .service import DEFAULT_IDLE_TIMEOUT_S, SERVICE_PID_FILENAME, DesktopService
from .smoke import DEFAULT_SMOKE_TARGET_BUNDLE, run_smoke

DEFAULT_DESKTOP_LABEL = "com.looper.desktop"
SERVICE_LOCK_FILENAME = "service.lock"


def _acquire_instance_lock(state_dir: Path) -> int | None:
    lock_path = state_dir / SERVICE_LOCK_FILENAME
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(lock_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            return None
        raise


def _release_instance_lock(lock_fd: int | None) -> None:
    if lock_fd is None:
        return
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(lock_fd)
    except OSError:
        pass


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
    app_bundle: str | Path | None = None,
) -> str:
    """Render an Aqua GUI LaunchAgent plist for ``com.looper.desktop``.

    Points ``ProgramArguments[0]`` directly at the native ``Looper Computer Use.app``
    executable (preferring ``/Applications/Looper.app/Contents/Resources/Looper Computer Use.app``
    when installed) with zero Python wrapper so macOS TCC attributes permissions exclusively
    to ``Looper Computer Use`` (``com.looper.desktop``).
    """
    del looper_bin  # Retained for CLI/API signature compatibility; plist always launches the native Swift bundle.
    resolved_state = Path(state_dir).expanduser().resolve() if state_dir else default_state_dir()
    resolved_socket = Path(socket_path).expanduser().resolve() if socket_path else (resolved_state / "desktop.sock")
    resolved_logs = Path(log_dir).expanduser().resolve() if log_dir else (resolved_state / "logs")
    executable, _ = resolve_desktop_app_executable(resolved_state, bundled_app_path=app_bundle)
    program_args = [
        str(executable),
        "--serve",
        "--socket",
        str(resolved_socket),
        "--state-dir",
        str(resolved_state),
    ]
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
    sub = getattr(args, "desktop_service_command", None) or getattr(args, "desktop_command", None)
    if sub == "print-launchd-plist":
        xml = render_launchd_plist(
            label=args.label,
            looper_bin=args.looper_bin,
            socket_path=args.socket,
            state_dir=args.state_dir,
            app_bundle=getattr(args, "app_bundle", None),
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
    if sub == "request-permissions":
        return _cmd_request_permissions(args)
    if sub == "smoke":
        return _cmd_smoke(args)
    print(f"error: unknown desktop-service command {sub!r}", file=sys.stderr)
    return 2


def _cmd_doctor(args: argparse.Namespace) -> int:
    prompt_result: dict[str, Any] | None = None
    if bool(getattr(args, "prompt", False)):
        prompt_result = request_desktop_permissions(
            socket_path=getattr(args, "socket", None),
            state_dir=getattr(args, "state_dir", None),
            app_bundle=getattr(args, "app_bundle", None),
        )
    report = run_doctor(
        socket_path=getattr(args, "socket", None),
        state_dir=getattr(args, "state_dir", None),
        label=getattr(args, "label", DEFAULT_DESKTOP_LABEL),
        plist_path=getattr(args, "plist_path", None),
    )
    if prompt_result is not None:
        report["permission_prompt"] = prompt_result
    if bool(getattr(args, "json", False)):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"desktop doctor ({report['label']}): {'OK' if report['ok'] else 'ISSUES FOUND'}")
        for check in report["checks"]:
            mark = "PASS" if check["ok"] else ("WARN" if check["status"] == "warn" else "FAIL")
            print(f"  [{mark}] {check['id']}: {check['detail']}")
        if report["remediation"]:
            print("remediation:")
            for item in report["remediation"]:
                print(f"  - {item}")
    return 0 if report["ok"] else 1


def _cmd_request_permissions(args: argparse.Namespace) -> int:
    result = request_desktop_permissions(
        socket_path=getattr(args, "socket", None),
        state_dir=getattr(args, "state_dir", None),
        app_bundle=getattr(args, "app_bundle", None),
    )
    _print_output(result, as_json=bool(getattr(args, "json", False)))
    return 0 if result.get("ok") else 1


def _cmd_install_agent(args: argparse.Namespace) -> int:
    result = install_launch_agent(
        label=getattr(args, "label", DEFAULT_DESKTOP_LABEL),
        looper_bin=getattr(args, "looper_bin", None),
        socket_path=getattr(args, "socket", None),
        state_dir=getattr(args, "state_dir", None),
        plist_path=getattr(args, "plist_path", None),
        app_bundle=getattr(args, "app_bundle", None),
        load=not bool(getattr(args, "no_load", False)),
    )
    _print_output(result, as_json=bool(getattr(args, "json", False)))
    return 0 if result["ok"] else 1


def _cmd_uninstall_agent(args: argparse.Namespace) -> int:
    result = uninstall_launch_agent(
        label=getattr(args, "label", DEFAULT_DESKTOP_LABEL),
        plist_path=getattr(args, "plist_path", None),
    )
    _print_output(result, as_json=bool(getattr(args, "json", False)))
    return 0 if result["ok"] else 1


def _cmd_restart(args: argparse.Namespace) -> int:
    result = restart_launch_agent(
        label=getattr(args, "label", DEFAULT_DESKTOP_LABEL),
        socket_path=getattr(args, "socket", None),
        state_dir=getattr(args, "state_dir", None),
        plist_path=getattr(args, "plist_path", None),
    )
    _print_output(result, as_json=bool(getattr(args, "json", False)))
    return 0 if result["ok"] else 1


def _cmd_smoke(args: argparse.Namespace) -> int:
    report = run_smoke(
        socket_path=getattr(args, "socket", None),
        state_dir=getattr(args, "state_dir", None),
        label=getattr(args, "label", DEFAULT_DESKTOP_LABEL),
        plist_path=getattr(args, "plist_path", None),
        target_bundle=getattr(args, "target_bundle", DEFAULT_SMOKE_TARGET_BUNDLE),
    )
    if bool(getattr(args, "json", False)):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        status = str(report.get("status") or "failed").upper()
        if report.get("status") == "skipped":
            print(f"desktop smoke: SKIPPED ({report.get('skipped_reason')})")
        else:
            print(f"desktop smoke ({report.get('target_bundle')}): {status}")
        for check in report.get("checks") or ():
            mark = "PASS" if check.get("ok") else "FAIL"
            print(f"  [{mark}] {check.get('id')}: {check.get('detail')}")
        if report.get("remediation"):
            print("remediation:")
            for item in report["remediation"]:
                print(f"  - {item}")
    return 0 if report.get("ok") else 1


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
    lock_fd = _acquire_instance_lock(state_dir)
    if lock_fd is None:
        print(
            f"error: desktop-service already running on {socket_path} (instance lock held)",
            file=sys.stderr,
        )
        return 1

    try:
        if socket_path.exists() or socket_path.is_symlink():
            st = socket_path.lstat()
            if not stat.S_ISSOCK(st.st_mode):
                print(f"error: refusing to overwrite non-socket path {socket_path}", file=sys.stderr)
                return 1
            # Never mutate session state or unlink a live/busy socket on probe timeout.
            probe = probe_socket_listener(socket_path, timeout=0.5)
            if probe == "live":
                print(f"error: desktop-service already running on {socket_path}", file=sys.stderr)
                return 1
            if probe in ("busy", "error"):
                print(
                    f"error: desktop-service socket {socket_path} is {probe}; refusing to remove",
                    file=sys.stderr,
                )
                return 1
            if probe == "stale":
                try:
                    st_after = socket_path.lstat()
                except FileNotFoundError:
                    st_after = None
                if (
                    st_after is not None
                    and stat.S_ISSOCK(st_after.st_mode)
                    and st_after.st_dev == st.st_dev
                    and st_after.st_ino == st.st_ino
                ):
                    socket_path.unlink(missing_ok=True)

        if not args.fake_driver and sys.platform == "darwin":
            executable, is_bundled = resolve_desktop_app_executable(state_dir)
            if not is_bundled:
                executable = compile_macos_helper(state_dir)
            argv = [
                str(executable),
                "--serve",
                "--socket",
                str(socket_path),
                "--state-dir",
                str(state_dir),
                "--audit-dir",
                str(audit_dir),
                "--idle-timeout",
                str(idle_timeout_s),
            ]
            # Release the startup lock right before exec so the native daemon
            # acquires and holds it for the full process lifetime.
            _release_instance_lock(lock_fd)
            lock_fd = None
            os.execv(str(executable), argv)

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
    finally:
        _release_instance_lock(lock_fd)


def _print_output(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for key, value in payload.items():
            print(f"{key}: {value}")
