"""Diagnostics and Aqua LaunchAgent lifecycle management for ``com.looper.desktop``.

Provides:
- ``run_doctor``: 7-point non-invasive health check for the Mode C desktop service
  (plist, launchctl runtime, Unix socket latency, helper signature/bundle ID,
  Accessibility trust, Screen Recording trust, and machine-wide exclusive lease);
- ``install_launch_agent`` / ``uninstall_launch_agent`` / ``restart_launch_agent``:
  macOS Aqua LaunchAgent management via ``launchctl bootstrap`` / ``bootout`` / ``kickstart -k``
  with bounded socket readiness polling.
"""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .client import DesktopClient
from .lease import MachineLease
from .macos_driver import (
    DEFAULT_HELPER_APP_BUNDLE_ID,
    HELPER_BINARY_NAME,
    default_helper_app_dir,
    inspect_helper_signature,
)

DEFAULT_DESKTOP_LABEL = "com.looper.desktop"
DEFAULT_RESTART_READY_TIMEOUT_S = 2.0

LaunchctlRunner = Callable[[Sequence[str]], tuple[int, str, str]]
ClientFactory = Callable[[Path], DesktopClient]
SignatureInspector = Callable[[Path], dict[str, Any]]

_PID_RE = re.compile(r"\bpid\s*=\s*(\d+)")
_STATE_RE = re.compile(r"\bstate\s*=\s*([A-Za-z0-9_-]+)")


def default_launch_agent_plist_path(label: str = DEFAULT_DESKTOP_LABEL) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def _default_launchctl_runner(args: Sequence[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["/bin/launchctl", *args],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def _atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink(missing_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp, flags, mode)
    try:
        os.fchmod(fd, mode)
        raw = text.encode("utf-8")
        written = 0
        while written < len(raw):
            n = os.write(fd, raw[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.fsync(fd)
    except Exception:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.replace(tmp, path)


def _probe_socket(
    socket_path: Path,
    client_factory: ClientFactory,
) -> dict[str, Any]:
    started = time.monotonic()
    client = client_factory(socket_path)
    opened = client.open_session()
    latency_ms = round((time.monotonic() - started) * 1000.0, 2)
    if opened.code == "ok":
        try:
            health_resp = client.request("health")
            health = dict(health_resp.body) if health_resp.code == "ok" else {}
        finally:
            client.request("stop")
        return {
            "reachable": True,
            "busy": False,
            "code": opened.code,
            "latency_ms": latency_ms,
            "health": health,
        }
    is_busy = opened.code.startswith("in use by ")
    return {
        "reachable": is_busy,
        "busy": is_busy,
        "code": opened.code,
        "latency_ms": latency_ms,
        "holder_session_id": opened.body.get("holder_session_id"),
        "health": {},
    }


def _check_launch_agent_plist(plist_path: Path, label: str) -> dict[str, Any]:
    if not plist_path.is_file() or plist_path.is_symlink():
        return {
            "name": "launch_agent_plist",
            "status": "fail",
            "detail": f"plist missing at {plist_path}",
            "plist_path": str(plist_path),
            "remediation": "Run `looper desktop install-agent` to install the Aqua LaunchAgent.",
        }
    try:
        data = plistlib.loads(plist_path.read_bytes())
    except Exception as exc:
        return {
            "name": "launch_agent_plist",
            "status": "fail",
            "detail": f"failed to parse plist: {exc}",
            "plist_path": str(plist_path),
            "remediation": "Run `looper desktop install-agent` to regenerate a valid Aqua plist.",
        }
    session_type = data.get("LimitLoadToSessionType")
    plist_label = data.get("Label")
    if session_type != "Aqua" or plist_label != label:
        return {
            "name": "launch_agent_plist",
            "status": "fail",
            "detail": f"expected Label={label!r} and LimitLoadToSessionType='Aqua', got Label={plist_label!r}, SessionType={session_type!r}",
            "plist_path": str(plist_path),
            "remediation": "Run `looper desktop install-agent` to reinstall the Aqua LaunchAgent plist.",
        }
    return {
        "name": "launch_agent_plist",
        "status": "ok",
        "detail": f"installed Aqua LaunchAgent plist at {plist_path}",
        "plist_path": str(plist_path),
        "remediation": None,
    }


def _check_launchctl_service(
    label: str,
    uid: int,
    launchctl_runner: LaunchctlRunner,
    *,
    platform: str,
) -> dict[str, Any]:
    target = f"gui/{uid}/{label}"
    if platform != "darwin":
        return {
            "name": "launchctl_service",
            "status": "warn",
            "detail": f"launchctl is macOS-only (current platform: {platform})",
            "target": target,
            "pid": None,
            "remediation": None,
        }
    rc, stdout, stderr = launchctl_runner(["print", target])
    if rc != 0:
        detail = (stderr or stdout or f"exit {rc}").strip()[:200]
        return {
            "name": "launchctl_service",
            "status": "fail",
            "detail": f"{target} not loaded ({detail})",
            "target": target,
            "pid": None,
            "remediation": "Run `looper desktop install-agent` or `looper desktop restart`.",
        }
    pid_match = _PID_RE.search(stdout)
    state_match = _STATE_RE.search(stdout)
    pid = int(pid_match.group(1)) if pid_match else None
    svc_state = state_match.group(1) if state_match else "loaded"
    if pid is not None and pid > 0:
        return {
            "name": "launchctl_service",
            "status": "ok",
            "detail": f"{target} running (pid={pid}, state={svc_state})",
            "target": target,
            "pid": pid,
            "state": svc_state,
            "remediation": None,
        }
    return {
        "name": "launchctl_service",
        "status": "warn",
        "detail": f"{target} loaded without active PID (state={svc_state})",
        "target": target,
        "pid": pid,
        "state": svc_state,
        "remediation": "Run `looper desktop restart` to kickstart the service.",
    }


def _check_helper_signature(
    state_dir: Path,
    app_dir: Path,
    expected_bundle_id: str,
    inspector: SignatureInspector,
) -> dict[str, Any]:
    candidate = app_dir if app_dir.exists() else (state_dir / "bin" / HELPER_BINARY_NAME)
    info = inspector(candidate)
    if not info.get("exists"):
        return {
            "name": "helper_signature",
            "status": "warn",
            "detail": f"helper binary/bundle not built yet ({candidate})",
            "path": str(candidate),
            "signed": False,
            "bundle_id": None,
            "sha256": None,
            "remediation": "Start the desktop service or run `looper desktop install-agent` to build and sign the helper.",
        }
    identifier = info.get("identifier") or info.get("plist_bundle_id")
    signed = bool(info.get("signed"))
    id_matches = identifier == expected_bundle_id
    if signed and id_matches:
        return {
            "name": "helper_signature",
            "status": "ok",
            "detail": f"signed helper {identifier} at {candidate}",
            "path": str(candidate),
            "signed": True,
            "bundle_id": identifier,
            "sha256": info.get("sha256"),
            "authority": info.get("authority") or [],
            "remediation": None,
        }
    return {
        "name": "helper_signature",
        "status": "warn",
        "detail": f"helper at {candidate} signed={signed}, identifier={identifier!r} (expected {expected_bundle_id!r})",
        "path": str(candidate),
        "signed": signed,
        "bundle_id": identifier,
        "sha256": info.get("sha256"),
        "authority": info.get("authority") or [],
        "remediation": "Package and sign LooperDesktopHelper.app with `com.looper.desktop` to preserve macOS TCC grants.",
    }


def run_doctor(
    *,
    label: str = DEFAULT_DESKTOP_LABEL,
    plist_path: str | Path | None = None,
    socket_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    app_dir: str | Path | None = None,
    uid: int | None = None,
    platform: str | None = None,
    launchctl_runner: LaunchctlRunner | None = None,
    client_factory: ClientFactory | None = None,
    signature_inspector: SignatureInspector | None = None,
) -> dict[str, Any]:
    """Run the 7-point non-invasive diagnostics for ``com.looper.desktop``."""
    resolved_platform = platform or sys.platform
    resolved_uid = os.getuid() if uid is None else int(uid)
    resolved_state = (
        Path(state_dir).expanduser()
        if state_dir is not None
        else (Path.home() / ".looper" / "desktop-service")
    )
    resolved_socket = (
        Path(socket_path).expanduser()
        if socket_path is not None
        else (resolved_state / "desktop.sock")
    )
    resolved_plist = (
        Path(plist_path).expanduser()
        if plist_path is not None
        else default_launch_agent_plist_path(label)
    )
    resolved_app = (
        Path(app_dir).expanduser()
        if app_dir is not None
        else default_helper_app_dir()
    )
    runner = launchctl_runner or _default_launchctl_runner
    factory: ClientFactory = client_factory or (
        lambda path: DesktopClient(path, timeouts={"session.open": 1.5, "health": 2.0, "stop": 1.5})
    )
    inspector = signature_inspector or inspect_helper_signature

    # 1. LaunchAgent plist check
    check_plist = _check_launch_agent_plist(resolved_plist, label)

    # 2. launchctl runtime check
    check_launchctl = _check_launchctl_service(label, resolved_uid, runner, platform=resolved_platform)

    # 3. Unix socket reachability & latency
    probe = _probe_socket(resolved_socket, factory)
    health = probe.get("health") or {}
    if probe["reachable"]:
        sock_detail = (
            f"socket busy (holder={probe.get('holder_session_id')}, latency={probe['latency_ms']}ms)"
            if probe["busy"]
            else f"socket reachable (latency={probe['latency_ms']}ms)"
        )
        check_socket = {
            "name": "socket_reachable",
            "status": "ok",
            "detail": sock_detail,
            "socket": str(resolved_socket),
            "latency_ms": probe["latency_ms"],
            "busy": probe["busy"],
            "remediation": None,
        }
    else:
        check_socket = {
            "name": "socket_reachable",
            "status": "fail",
            "detail": f"socket unavailable at {resolved_socket} ({probe['code']})",
            "socket": str(resolved_socket),
            "latency_ms": probe["latency_ms"],
            "busy": False,
            "remediation": "Run `looper desktop restart` or `looper desktop-service serve`.",
        }

    # 4. Helper binary & code signature check
    check_sig = _check_helper_signature(
        resolved_state,
        resolved_app,
        DEFAULT_HELPER_APP_BUNDLE_ID if label == DEFAULT_DESKTOP_LABEL else label,
        inspector,
    )

    # 5. Accessibility (AXIsProcessTrusted) permission lamp
    ax_val = health.get("accessibility_trusted")
    if isinstance(ax_val, bool):
        check_ax = {
            "name": "accessibility_permission",
            "status": "ok" if ax_val else "fail",
            "trusted": ax_val,
            "detail": "AXIsProcessTrusted() == true" if ax_val else "Accessibility permission not granted",
            "remediation": None
            if ax_val
            else "Grant Accessibility permission in System Settings > Privacy & Security > Accessibility.",
        }
    else:
        check_ax = {
            "name": "accessibility_permission",
            "status": "warn",
            "trusted": None,
            "detail": "unable to query AXIsProcessTrusted() while desktop service is unreachable or busy",
            "remediation": "Ensure the desktop service is running and idle, then re-run `looper desktop doctor`.",
        }

    # 6. Screen Recording (CGPreflightScreenCaptureAccess) permission lamp
    sr_val = health.get("screen_recording_trusted")
    if isinstance(sr_val, bool):
        check_sr = {
            "name": "screen_recording_permission",
            "status": "ok" if sr_val else "fail",
            "trusted": sr_val,
            "detail": "CGPreflightScreenCaptureAccess() == true"
            if sr_val
            else "Screen Recording permission not granted",
            "remediation": None
            if sr_val
            else "Grant Screen Recording permission in System Settings > Privacy & Security > Screen Recording.",
        }
    else:
        check_sr = {
            "name": "screen_recording_permission",
            "status": "warn",
            "trusted": None,
            "detail": "unable to query CGPreflightScreenCaptureAccess() while desktop service is unreachable or busy",
            "remediation": "Ensure the desktop service is running and idle, then re-run `looper desktop doctor`.",
        }

    # 7. Machine-wide exclusive lease state
    lease_rec = MachineLease(resolved_state).current()
    if lease_rec is None:
        check_lease = {
            "name": "machine_lease",
            "status": "ok",
            "held": False,
            "holder_session_id": None,
            "detail": "machine lease is idle",
            "remediation": None,
        }
    else:
        check_lease = {
            "name": "machine_lease",
            "status": "ok",
            "held": True,
            "holder_session_id": lease_rec.session_id,
            "owner": lease_rec.owner,
            "detail": f"machine lease held by session {lease_rec.session_id} ({lease_rec.owner})",
            "remediation": "Run `looper desktop stop` to revoke the active lease if stuck.",
        }

    checks = [
        check_plist,
        check_launchctl,
        check_socket,
        check_sig,
        check_ax,
        check_sr,
        check_lease,
    ]
    failed = [c["name"] for c in checks if c["status"] == "fail"]
    warned = [c["name"] for c in checks if c["status"] == "warn"]
    return {
        "ok": len(failed) == 0,
        "platform": resolved_platform,
        "label": label,
        "socket": str(resolved_socket),
        "state_dir": str(resolved_state),
        "checks": checks,
        "summary": {
            "total": len(checks),
            "passed": sum(1 for c in checks if c["status"] == "ok"),
            "warned": len(warned),
            "failed": len(failed),
            "failed_checks": failed,
            "warned_checks": warned,
        },
    }


def install_launch_agent(
    *,
    plist_xml: str,
    label: str = DEFAULT_DESKTOP_LABEL,
    plist_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    uid: int | None = None,
    platform: str | None = None,
    launchctl_runner: LaunchctlRunner | None = None,
) -> dict[str, Any]:
    """Install the Aqua LaunchAgent plist and bootstrap it via ``launchctl``."""
    resolved_platform = platform or sys.platform
    resolved_uid = os.getuid() if uid is None else int(uid)
    resolved_state = (
        Path(state_dir).expanduser()
        if state_dir is not None
        else (Path.home() / ".looper" / "desktop-service")
    )
    resolved_plist = (
        Path(plist_path).expanduser()
        if plist_path is not None
        else default_launch_agent_plist_path(label)
    )
    (resolved_state / "logs").mkdir(parents=True, exist_ok=True, mode=0o700)
    _atomic_write_text(resolved_plist, plist_xml, mode=0o644)

    if resolved_platform != "darwin":
        return {
            "ok": True,
            "installed": True,
            "bootstrapped": False,
            "label": label,
            "plist_path": str(resolved_plist),
            "detail": f"plist written (launchctl skipped on {resolved_platform})",
        }

    runner = launchctl_runner or _default_launchctl_runner
    domain = f"gui/{resolved_uid}"
    service_target = f"{domain}/{label}"
    # Best-effort bootout of any prior definition before bootstrap.
    runner(["bootout", service_target])
    rc_boot, out_boot, err_boot = runner(["bootstrap", domain, str(resolved_plist)])
    if rc_boot != 0:
        return {
            "ok": False,
            "installed": True,
            "bootstrapped": False,
            "label": label,
            "plist_path": str(resolved_plist),
            "error": (err_boot or out_boot or f"launchctl bootstrap failed ({rc_boot})").strip(),
        }
    runner(["kickstart", "-k", service_target])
    return {
        "ok": True,
        "installed": True,
        "bootstrapped": True,
        "label": label,
        "plist_path": str(resolved_plist),
    }


def uninstall_launch_agent(
    *,
    label: str = DEFAULT_DESKTOP_LABEL,
    plist_path: str | Path | None = None,
    uid: int | None = None,
    platform: str | None = None,
    launchctl_runner: LaunchctlRunner | None = None,
) -> dict[str, Any]:
    """Unload the Aqua LaunchAgent via ``launchctl bootout`` and remove its plist."""
    resolved_platform = platform or sys.platform
    resolved_uid = os.getuid() if uid is None else int(uid)
    resolved_plist = (
        Path(plist_path).expanduser()
        if plist_path is not None
        else default_launch_agent_plist_path(label)
    )
    booted_out = False
    if resolved_platform == "darwin":
        runner = launchctl_runner or _default_launchctl_runner
        rc, _, _ = runner(["bootout", f"gui/{resolved_uid}/{label}"])
        booted_out = rc == 0

    removed_plist = False
    if resolved_plist.exists() or resolved_plist.is_symlink():
        resolved_plist.unlink(missing_ok=True)
        removed_plist = True

    return {
        "ok": True,
        "uninstalled": True,
        "booted_out": booted_out,
        "removed_plist": removed_plist,
        "label": label,
        "plist_path": str(resolved_plist),
    }


def restart_launch_agent(
    *,
    label: str = DEFAULT_DESKTOP_LABEL,
    plist_path: str | Path | None = None,
    socket_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    uid: int | None = None,
    platform: str | None = None,
    ready_timeout_s: float = DEFAULT_RESTART_READY_TIMEOUT_S,
    poll_interval_s: float = 0.05,
    launchctl_runner: LaunchctlRunner | None = None,
    client_factory: ClientFactory | None = None,
) -> dict[str, Any]:
    """Restart the Aqua LaunchAgent via ``launchctl kickstart -k`` and wait for socket readiness."""
    resolved_platform = platform or sys.platform
    resolved_uid = os.getuid() if uid is None else int(uid)
    resolved_state = (
        Path(state_dir).expanduser()
        if state_dir is not None
        else (Path.home() / ".looper" / "desktop-service")
    )
    resolved_socket = (
        Path(socket_path).expanduser()
        if socket_path is not None
        else (resolved_state / "desktop.sock")
    )
    resolved_plist = (
        Path(plist_path).expanduser()
        if plist_path is not None
        else default_launch_agent_plist_path(label)
    )
    if resolved_platform != "darwin":
        return {
            "ok": False,
            "restarted": False,
            "socket_ready": False,
            "label": label,
            "error": f"launchctl restart requires darwin (current platform: {resolved_platform})",
        }

    runner = launchctl_runner or _default_launchctl_runner
    domain = f"gui/{resolved_uid}"
    service_target = f"{domain}/{label}"
    started = time.monotonic()
    rc, out, err = runner(["kickstart", "-k", service_target])
    if rc != 0 and resolved_plist.is_file():
        # Service may not be bootstrapped yet; bootstrap then kickstart once.
        rc_boot, out_boot, err_boot = runner(["bootstrap", domain, str(resolved_plist)])
        if rc_boot != 0:
            return {
                "ok": False,
                "restarted": False,
                "socket_ready": False,
                "label": label,
                "error": (err_boot or out_boot or err or out or f"kickstart failed ({rc})").strip(),
            }
        rc, out, err = runner(["kickstart", "-k", service_target])
    if rc != 0:
        return {
            "ok": False,
            "restarted": False,
            "socket_ready": False,
            "label": label,
            "error": (err or out or f"launchctl kickstart failed ({rc})").strip(),
        }

    factory: ClientFactory = client_factory or (
        lambda path: DesktopClient(path, timeouts={"session.open": 0.5, "health": 0.5, "stop": 0.5})
    )
    deadline = started + max(0.05, float(ready_timeout_s))
    socket_ready = False
    while True:
        probe = _probe_socket(resolved_socket, factory)
        if probe["reachable"]:
            socket_ready = True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval_s, remaining))

    ready_latency_ms = round((time.monotonic() - started) * 1000.0, 2)
    return {
        "ok": socket_ready,
        "restarted": True,
        "socket_ready": socket_ready,
        "ready_latency_ms": ready_latency_ms,
        "label": label,
        "socket": str(resolved_socket),
        "error": None if socket_ready else f"desktop service socket not ready within {ready_timeout_s:.1f}s",
    }
