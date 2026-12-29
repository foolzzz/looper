"""Diagnostics and Aqua LaunchAgent lifecycle helpers for ``looper desktop``.

Provides:
- ``run_doctor``: non-intrusive 7-point health check covering LaunchAgent plist,
  ``launchctl`` service state, Unix socket IPC reachability & latency, helper binary
  code-signature identity, macOS Accessibility (AX) permission, Screen Recording
  permission, and machine-wide exclusive lease state;
- ``install_launch_agent`` / ``uninstall_launch_agent`` / ``restart_launch_agent``:
  deterministic macOS Aqua GUI LaunchAgent management via ``launchctl bootstrap``,
  ``bootout``, and ``kickstart -k`` (zero shell interpolation).
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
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
    HELPER_APP_NAME,
    HELPER_BINARY_NAME,
    HELPER_BUNDLE_ID,
    HELPER_EXECUTABLE_NAME,
    HELPER_HASH_NAME,
    compile_macos_helper,
    desktop_app_bundle_path,
    desktop_app_executable_path,
    inspect_code_signature,
    resolve_desktop_app_bundle,
    resolve_desktop_app_executable,
)

DEFAULT_DESKTOP_LABEL = "com.looper.desktop"

CommandRunner = Callable[[Sequence[str], float], tuple[int, str, str]]
ClientFactory = Callable[[Path], DesktopClient]

_PID_RE = re.compile(r"\bpid\s*=\s*(\d+)")
_STATE_RE = re.compile(r"\bstate\s*=\s*([A-Za-z0-9_-]+)")


def default_launch_agent_path(label: str = DEFAULT_DESKTOP_LABEL) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def _default_run_cmd(argv: Sequence[str], timeout_s: float = 10.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except OSError as exc:
        return 127, "", str(exc)
    except subprocess.SubprocessError as exc:
        return 124, "", str(exc)


def _write_atomic_plist(path: Path, xml: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    if path.is_symlink():
        path.unlink(missing_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp, flags, 0o644)
    try:
        os.fchmod(fd, 0o644)
        raw = xml.encode("utf-8")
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


def _is_native_desktop_program_args(program_args: Any) -> tuple[bool, str]:
    if not isinstance(program_args, list) or not program_args or not all(isinstance(x, str) for x in program_args):
        return False, "LaunchAgent ProgramArguments is missing or invalid"
    exe = program_args[0]
    exe_name = Path(exe).name
    is_legacy_python = (
        exe_name.startswith("python")
        or exe_name == "looper"
        or "desktop-service" in program_args
        or "-m" in program_args
    )
    if is_legacy_python:
        return (
            False,
            f"Legacy Python-wrapped LaunchAgent detected ({exe}); upgrade to native {HELPER_APP_NAME}",
        )
    if exe_name != HELPER_EXECUTABLE_NAME or f"{HELPER_APP_NAME}/Contents/MacOS/{HELPER_EXECUTABLE_NAME}" not in exe:
        return (
            False,
            f"LaunchAgent ProgramArguments[0] does not point to {HELPER_APP_NAME} ({exe})",
        )
    if "--serve" not in program_args:
        return False, f"LaunchAgent ProgramArguments missing --serve ({program_args})"
    return True, f"Native Aqua LaunchAgent plist installed ({HELPER_APP_NAME})"


def _check_launch_agent_plist(plist_path: Path, *, expected_label: str) -> dict[str, Any]:
    if not plist_path.exists() or plist_path.is_symlink():
        return {
            "id": "launch_agent_plist",
            "status": "fail",
            "ok": False,
            "path": str(plist_path),
            "detail": "LaunchAgent plist is not installed",
            "remediation": "Run `looper desktop install-agent` to install the Aqua LaunchAgent.",
        }
    try:
        data = plistlib.loads(plist_path.read_bytes())
    except Exception as exc:
        return {
            "id": "launch_agent_plist",
            "status": "fail",
            "ok": False,
            "path": str(plist_path),
            "detail": f"LaunchAgent plist could not be parsed: {exc}",
            "remediation": "Run `looper desktop install-agent` to regenerate the LaunchAgent plist.",
        }
    session_type = data.get("LimitLoadToSessionType")
    label = data.get("Label")
    program_args = data.get("ProgramArguments")
    header_ok = session_type == "Aqua" and label == expected_label
    native_ok, native_detail = _is_native_desktop_program_args(program_args)
    ok = header_ok and native_ok
    if not header_ok:
        detail = f"Expected Label={expected_label!r} and LimitLoadToSessionType='Aqua' (got {label!r}, {session_type!r})"
        remediation = "Run `looper desktop install-agent` to repair the Aqua LaunchAgent plist."
    elif not native_ok:
        detail = native_detail
        remediation = f"Run `looper desktop install-agent` to upgrade to native {HELPER_APP_NAME} (zero Python daemon)."
    else:
        detail = native_detail
        remediation = None
    return {
        "id": "launch_agent_plist",
        "status": "ok" if ok else "fail",
        "ok": ok,
        "path": str(plist_path),
        "label": label,
        "session_type": session_type,
        "program_arguments": program_args if isinstance(program_args, list) else None,
        "detail": detail,
        "remediation": remediation,
    }


def _check_launchctl_service(
    *,
    label: str,
    uid: int,
    platform: str,
    run_cmd: CommandRunner,
) -> dict[str, Any]:
    target = f"gui/{uid}/{label}"
    if platform != "darwin":
        return {
            "id": "launchctl_service",
            "status": "warn",
            "ok": False,
            "target": target,
            "running": False,
            "pid": None,
            "detail": f"launchctl is macOS-only (current platform: {platform})",
            "remediation": None,
        }
    rc, stdout, stderr = run_cmd(["launchctl", "print", target], 5.0)
    if rc != 0:
        return {
            "id": "launchctl_service",
            "status": "fail",
            "ok": False,
            "target": target,
            "running": False,
            "pid": None,
            "detail": (stderr or stdout or "LaunchAgent is not loaded").strip()[:240],
            "remediation": "Run `looper desktop install-agent` or `looper desktop restart`.",
        }
    pid_match = _PID_RE.search(stdout)
    state_match = _STATE_RE.search(stdout)
    pid = int(pid_match.group(1)) if pid_match else None
    state = state_match.group(1) if state_match else ("running" if pid else "loaded")
    running = pid is not None or state == "running"
    return {
        "id": "launchctl_service",
        "status": "ok" if running else "warn",
        "ok": running,
        "target": target,
        "running": running,
        "state": state,
        "pid": pid,
        "detail": f"LaunchAgent {state}" + (f" (pid={pid})" if pid is not None else ""),
        "remediation": None if running else "Run `looper desktop restart` to start the LaunchAgent.",
    }


def _probe_socket_ipc(
    socket_path: Path,
    *,
    client_factory: ClientFactory,
) -> tuple[dict[str, Any], dict[str, Any]]:
    started = time.monotonic()
    client = client_factory(socket_path)
    opened = client.open_session()
    health_body: dict[str, Any] = {}
    if opened.code == "ok":
        try:
            health = client.request("health")
            if health.code == "ok":
                health_body = dict(health.body)
        finally:
            client.request("stop")
        latency_ms = round((time.monotonic() - started) * 1000.0, 2)
        return (
            {
                "id": "socket_ipc",
                "status": "ok",
                "ok": True,
                "socket": str(socket_path),
                "reachable": True,
                "code": "ok",
                "latency_ms": latency_ms,
                "detail": f"Socket reachable ({latency_ms} ms)",
                "remediation": None,
            },
            health_body,
        )

    latency_ms = round((time.monotonic() - started) * 1000.0, 2)
    is_busy = opened.code.startswith("in use by ")
    return (
        {
            "id": "socket_ipc",
            "status": "ok" if is_busy else "fail",
            "ok": is_busy,
            "socket": str(socket_path),
            "reachable": is_busy,
            "code": opened.code,
            "holder_session_id": opened.body.get("holder_session_id"),
            "latency_ms": latency_ms,
            "detail": (
                f"Socket reachable (active session: {opened.code})"
                if is_busy
                else f"Socket unreachable ({opened.code})"
            ),
            "remediation": None if is_busy else "Start the service with `looper desktop restart` or `looper desktop serve`.",
        },
        health_body,
    )


def _bundle_from_program_args(program_args: Any) -> Path | None:
    if not isinstance(program_args, list) or not program_args or not isinstance(program_args[0], str):
        return None
    exe = Path(program_args[0])
    marker = f"{HELPER_APP_NAME}/Contents/MacOS/{HELPER_EXECUTABLE_NAME}"
    if exe.name == HELPER_EXECUTABLE_NAME and marker in str(exe) and len(exe.parents) >= 3:
        return exe.parents[2]
    return None


def _check_helper_signature(
    state_dir: Path,
    *,
    helper_bundle_path: Path | None,
    plist_program_args: Any = None,
    expected_bundle_id: str,
    signature_inspector: Callable[[Path], dict[str, Any]],
) -> dict[str, Any]:
    if helper_bundle_path is not None:
        target = helper_bundle_path
    else:
        from_plist = _bundle_from_program_args(plist_program_args)
        if from_plist is not None:
            target = from_plist
        else:
            target, _ = resolve_desktop_app_bundle(state_dir)
    info = signature_inspector(target)
    exists = bool(info.get("exists"))
    signed = bool(info.get("signed"))
    identifier = info.get("identifier")
    id_matches = identifier == expected_bundle_id
    ok = exists and signed and id_matches
    if not exists:
        detail = f"{HELPER_EXECUTABLE_NAME} bundle not built yet ({target})"
        remediation = f"Run `looper desktop install-agent` to build and sign {HELPER_APP_NAME}."
    elif not signed:
        detail = f"{HELPER_EXECUTABLE_NAME} bundle is unsigned ({target})"
        remediation = f"Re-sign {HELPER_APP_NAME} via `looper desktop install-agent` (set LOOPER_DESKTOP_SIGN_IDENTITY for a developer cert)."
    elif not id_matches:
        detail = f"{HELPER_EXECUTABLE_NAME} identifier mismatch: expected {expected_bundle_id!r}, got {identifier!r}"
        remediation = f"Re-sign {HELPER_APP_NAME} with identifier {expected_bundle_id} via `looper desktop install-agent`."
    else:
        detail = f"Signed {HELPER_EXECUTABLE_NAME} verified ({identifier}, authority={info.get('authority') or 'adhoc'})"
        remediation = None
    return {
        "id": "helper_signature",
        "status": "ok" if ok else "warn" if exists else "fail",
        "ok": ok,
        "path": str(target),
        "exists": exists,
        "signed": signed,
        "identifier": identifier,
        "authority": info.get("authority"),
        "cdhash": info.get("cdhash"),
        "sha256": info.get("sha256"),
        "detail": detail,
        "remediation": remediation,
    }


def _check_tcc_permission(
    *,
    check_id: str,
    label: str,
    trusted: bool | None,
    settings_pane: str,
) -> dict[str, Any]:
    if trusted is True:
        return {
            "id": check_id,
            "status": "ok",
            "ok": True,
            "trusted": True,
            "detail": f"{label} permission granted",
            "remediation": None,
        }
    if trusted is False:
        return {
            "id": check_id,
            "status": "fail",
            "ok": False,
            "trusted": False,
            "detail": f"{label} permission not granted",
            "remediation": (
                f"Grant {label} to \"{HELPER_EXECUTABLE_NAME}\" ({HELPER_BUNDLE_ID}) in "
                f"System Settings > Privacy & Security > {settings_pane}."
            ),
        }
    return {
        "id": check_id,
        "status": "warn",
        "ok": False,
        "trusted": None,
        "detail": f"{label} permission unknown (desktop service unreachable)",
        "remediation": "Start the desktop service first, then re-run `looper desktop doctor`.",
    }


def _check_machine_lease(state_dir: Path, *, ipc_check: dict[str, Any]) -> dict[str, Any]:
    lease = MachineLease(state_dir)
    current = lease.current()
    if current is not None:
        return {
            "id": "machine_lease",
            "status": "ok",
            "ok": True,
            "state": "held",
            "holder_session_id": current.session_id,
            "owner": current.owner,
            "expires_at": current.expires_at,
            "detail": f"Exclusive lease currently held by {current.session_id}",
            "remediation": "Run `looper desktop stop` to revoke the active lease if stuck.",
        }
    holder = ipc_check.get("holder_session_id")
    if holder:
        return {
            "id": "machine_lease",
            "status": "ok",
            "ok": True,
            "state": "held",
            "holder_session_id": holder,
            "detail": f"Exclusive lease currently held by {holder}",
            "remediation": "Run `looper desktop stop` to revoke the active lease if stuck.",
        }
    return {
        "id": "machine_lease",
        "status": "ok",
        "ok": True,
        "state": "idle",
        "holder_session_id": None,
        "detail": "Machine lease is idle (available)",
        "remediation": None,
    }


def run_doctor(
    *,
    socket_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    label: str = DEFAULT_DESKTOP_LABEL,
    plist_path: str | Path | None = None,
    helper_bundle_path: str | Path | None = None,
    uid: int | None = None,
    platform: str | None = None,
    run_cmd: CommandRunner = _default_run_cmd,
    client_factory: ClientFactory | None = None,
    signature_inspector: Callable[[Path], dict[str, Any]] = inspect_code_signature,
) -> dict[str, Any]:
    """Run the 7-point non-intrusive diagnostic check for ``com.looper.desktop``."""
    from .cli_commands import default_socket_path, default_state_dir

    resolved_state = Path(state_dir).expanduser() if state_dir else default_state_dir()
    resolved_socket = Path(socket_path).expanduser() if socket_path else (
        (resolved_state / "desktop.sock") if state_dir else default_socket_path()
    )
    resolved_plist = Path(plist_path).expanduser() if plist_path else default_launch_agent_path(label)
    resolved_bundle = Path(helper_bundle_path).expanduser() if helper_bundle_path else None
    resolved_uid = os.getuid() if uid is None else int(uid)
    resolved_platform = sys.platform if platform is None else platform
    factory = client_factory or (lambda p: DesktopClient(p, timeouts={"session.open": 1.5, "health": 2.0, "stop": 1.5}))

    plist_check = _check_launch_agent_plist(resolved_plist, expected_label=label)
    launchctl_check = _check_launchctl_service(
        label=label,
        uid=resolved_uid,
        platform=resolved_platform,
        run_cmd=run_cmd,
    )
    ipc_check, health_body = _probe_socket_ipc(resolved_socket, client_factory=factory)
    sig_check = _check_helper_signature(
        resolved_state,
        helper_bundle_path=resolved_bundle,
        plist_program_args=plist_check.get("program_arguments"),
        expected_bundle_id=HELPER_BUNDLE_ID,
        signature_inspector=signature_inspector,
    )
    ax_trusted = health_body.get("accessibility_trusted") if isinstance(health_body.get("accessibility_trusted"), bool) else None
    screen_trusted = (
        health_body.get("screen_recording_trusted")
        if isinstance(health_body.get("screen_recording_trusted"), bool)
        else None
    )
    ax_check = _check_tcc_permission(
        check_id="accessibility_permission",
        label="Accessibility (AX)",
        trusted=ax_trusted,
        settings_pane="Accessibility",
    )
    screen_check = _check_tcc_permission(
        check_id="screen_recording_permission",
        label="Screen Recording",
        trusted=screen_trusted,
        settings_pane="Screen & System Audio Recording",
    )
    lease_check = _check_machine_lease(resolved_state, ipc_check=ipc_check)

    checks = [
        plist_check,
        launchctl_check,
        ipc_check,
        sig_check,
        ax_check,
        screen_check,
        lease_check,
    ]
    remediations = [c["remediation"] for c in checks if not c["ok"] and c.get("remediation")]
    all_ok = all(bool(c["ok"]) for c in checks)
    return {
        "ok": all_ok,
        "label": label,
        "platform": resolved_platform,
        "socket": str(resolved_socket),
        "state_dir": str(resolved_state),
        "plist_path": str(resolved_plist),
        "checks": checks,
        "remediation": remediations,
    }


def install_launch_agent(
    *,
    label: str = DEFAULT_DESKTOP_LABEL,
    looper_bin: str | Path | None = None,
    socket_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    plist_path: str | Path | None = None,
    app_bundle: str | Path | None = None,
    uid: int | None = None,
    load: bool = True,
    build_helper: bool | None = None,
    platform: str | None = None,
    run_cmd: CommandRunner = _default_run_cmd,
) -> dict[str, Any]:
    """Install ``Looper Computer Use.app``, write the Aqua LaunchAgent plist, and bootstrap it."""
    from .cli_commands import default_state_dir, render_launchd_plist

    resolved_state = Path(state_dir).expanduser().resolve() if state_dir else default_state_dir()
    resolved_socket = (
        Path(socket_path).expanduser().resolve() if socket_path else (resolved_state / "desktop.sock")
    )
    resolved_logs = resolved_state / "logs"
    resolved_plist = Path(plist_path).expanduser() if plist_path else default_launch_agent_path(label)
    resolved_uid = os.getuid() if uid is None else int(uid)
    resolved_platform = sys.platform if platform is None else platform

    resolved_state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(resolved_state, 0o700)
    resolved_logs.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(resolved_logs, 0o700)

    # Remove stale bare looper-desktop-helper binary if present (replaced by Looper Computer Use.app).
    bin_dir = resolved_state / "bin"
    for stale_name in (HELPER_BINARY_NAME, f"{HELPER_BINARY_NAME}.sha256"):
        stale_path = bin_dir / stale_name
        if stale_path.exists() or stale_path.is_symlink():
            try:
                stale_path.unlink(missing_ok=True)
            except OSError:
                pass

    resolved_bundle, is_bundled = resolve_desktop_app_bundle(resolved_state, bundled_app_path=app_bundle)
    built_executable: Path | None = None
    build_error: str | None = None

    if is_bundled:
        # Clean up any legacy hidden <state_dir>/bin/Looper Computer Use.app when switching
        # to the pre-built bundle inside Looper.app/Contents/Resources/.
        stale_app = desktop_app_bundle_path(resolved_state)
        if stale_app.resolve() != resolved_bundle.resolve() if stale_app.exists() else False:
            try:
                if stale_app.is_symlink():
                    stale_app.unlink(missing_ok=True)
                elif stale_app.is_dir():
                    shutil.rmtree(stale_app, ignore_errors=True)
            except OSError:
                pass
        stale_hash = bin_dir / HELPER_HASH_NAME
        if stale_hash.exists() or stale_hash.is_symlink():
            try:
                stale_hash.unlink(missing_ok=True)
            except OSError:
                pass
        built_executable = resolved_bundle / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME
    else:
        should_build = (resolved_platform == "darwin" and sys.platform == "darwin") if build_helper is None else build_helper
        if should_build:
            try:
                built_executable = compile_macos_helper(resolved_state, bundle_id=label)
            except Exception as exc:
                build_error = str(exc)

    xml = render_launchd_plist(
        label=label,
        looper_bin=looper_bin,
        socket_path=resolved_socket,
        state_dir=resolved_state,
        log_dir=resolved_logs,
        app_bundle=resolved_bundle if is_bundled else "none",
    )
    _write_atomic_plist(resolved_plist, xml)

    loaded = False
    error: str | None = build_error
    if error is None and load and resolved_platform == "darwin":
        domain = f"gui/{resolved_uid}"
        run_cmd(["launchctl", "bootout", f"{domain}/{label}"], 5.0)
        rc, stdout, stderr = run_cmd(["launchctl", "bootstrap", domain, str(resolved_plist)], 10.0)
        if rc == 0:
            loaded = True
        else:
            error = (stderr or stdout or f"launchctl bootstrap failed ({rc})").strip()
    elif error is None and load and resolved_platform != "darwin":
        error = f"launchctl bootstrap skipped on non-darwin platform ({resolved_platform})"

    return {
        "ok": error is None or (not load and build_error is None),
        "installed": True,
        "loaded": loaded,
        "bundled": is_bundled,
        "label": label,
        "plist_path": str(resolved_plist),
        "app_bundle": str(resolved_bundle),
        "executable": str(built_executable or desktop_app_executable_path(resolved_state)),
        "socket": str(resolved_socket),
        "state_dir": str(resolved_state),
        "error": error,
    }


def uninstall_launch_agent(
    *,
    label: str = DEFAULT_DESKTOP_LABEL,
    plist_path: str | Path | None = None,
    uid: int | None = None,
    platform: str | None = None,
    run_cmd: CommandRunner = _default_run_cmd,
) -> dict[str, Any]:
    """Unload the Aqua LaunchAgent via ``launchctl bootout`` and remove its plist."""
    resolved_plist = Path(plist_path).expanduser() if plist_path else default_launch_agent_path(label)
    resolved_uid = os.getuid() if uid is None else int(uid)
    resolved_platform = sys.platform if platform is None else platform

    booted_out = False
    if resolved_platform == "darwin":
        rc, _stdout, _stderr = run_cmd(["launchctl", "bootout", f"gui/{resolved_uid}/{label}"], 10.0)
        booted_out = rc == 0

    removed = False
    if resolved_plist.exists() or resolved_plist.is_symlink():
        resolved_plist.unlink(missing_ok=True)
        removed = True

    return {
        "ok": True,
        "label": label,
        "plist_path": str(resolved_plist),
        "booted_out": booted_out,
        "plist_removed": removed,
    }


def restart_launch_agent(
    *,
    label: str = DEFAULT_DESKTOP_LABEL,
    socket_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    plist_path: str | Path | None = None,
    uid: int | None = None,
    wait_ready_s: float = 2.0,
    platform: str | None = None,
    run_cmd: CommandRunner = _default_run_cmd,
    client_factory: ClientFactory | None = None,
) -> dict[str, Any]:
    """Restart the Aqua LaunchAgent via ``launchctl kickstart -k`` and wait for socket readiness."""
    from .cli_commands import default_socket_path, default_state_dir

    resolved_state = Path(state_dir).expanduser() if state_dir else default_state_dir()
    resolved_socket = Path(socket_path).expanduser() if socket_path else (
        (resolved_state / "desktop.sock") if state_dir else default_socket_path()
    )
    resolved_plist = Path(plist_path).expanduser() if plist_path else default_launch_agent_path(label)
    resolved_uid = os.getuid() if uid is None else int(uid)
    resolved_platform = sys.platform if platform is None else platform
    factory = client_factory or (lambda p: DesktopClient(p, timeouts={"session.open": 0.5, "stop": 0.5}))

    if resolved_platform != "darwin":
        return {
            "ok": False,
            "label": label,
            "restarted": False,
            "ready": False,
            "error": f"launchctl restart requires darwin (current: {resolved_platform})",
        }

    domain = f"gui/{resolved_uid}"
    target = f"{domain}/{label}"
    rc, stdout, stderr = run_cmd(["launchctl", "kickstart", "-k", target], 10.0)
    if rc != 0 and resolved_plist.is_file():
        rc, stdout, stderr = run_cmd(["launchctl", "bootstrap", domain, str(resolved_plist)], 10.0)
    if rc != 0:
        return {
            "ok": False,
            "label": label,
            "restarted": False,
            "ready": False,
            "error": (stderr or stdout or f"launchctl kickstart failed ({rc})").strip(),
        }

    deadline = time.monotonic() + max(0.0, float(wait_ready_s))
    ready = False
    while True:
        client = factory(resolved_socket)
        opened = client.open_session()
        if opened.code == "ok":
            client.request("stop")
            ready = True
            break
        if opened.code.startswith("in use by "):
            ready = True
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)

    return {
        "ok": ready,
        "label": label,
        "restarted": True,
        "ready": ready,
        "socket": str(resolved_socket),
        "error": None if ready else "LaunchAgent restarted but desktop socket did not become ready in time",
    }


def request_desktop_permissions(
    *,
    socket_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    app_bundle: str | Path | None = None,
    platform: str | None = None,
    run_cmd: CommandRunner = _default_run_cmd,
    client_factory: ClientFactory | None = None,
) -> dict[str, Any]:
    """Trigger macOS TCC registration / prompts for Accessibility & Screen Recording.

    Prefers sending ``request_permissions`` over the running ``Looper Computer Use.app``
    Unix socket so the active LaunchAgent process registers itself directly; falls back to
    invoking the resolved ``Looper Computer Use`` executable with ``--request-permissions``.
    """
    from .cli_commands import default_socket_path, default_state_dir

    resolved_platform = sys.platform if platform is None else platform
    if resolved_platform != "darwin":
        return {
            "ok": False,
            "prompted": False,
            "platform": resolved_platform,
            "error": f"macOS TCC permission registration requires darwin (current: {resolved_platform})",
        }

    resolved_state = Path(state_dir).expanduser() if state_dir else default_state_dir()
    resolved_socket = Path(socket_path).expanduser() if socket_path else (
        (resolved_state / "desktop.sock") if state_dir else default_socket_path()
    )
    factory = client_factory or (
        lambda p: DesktopClient(p, timeouts={"session.open": 1.5, "request_permissions": 5.0, "stop": 1.5})
    )

    client = factory(resolved_socket)
    opened = client.open_session()
    if opened.code == "ok":
        try:
            resp = client.request("request_permissions")
            if resp.code == "ok":
                body = dict(resp.body)
                return {
                    "ok": True,
                    "prompted": bool(body.get("prompted", True)),
                    "method": "rpc",
                    "platform": "darwin",
                    "accessibility_trusted": bool(body.get("accessibility_trusted", False)),
                    "screen_recording_trusted": bool(body.get("screen_recording_trusted", False)),
                    "bundle_id": str(body.get("bundle_id") or HELPER_BUNDLE_ID),
                    "status": str(body.get("status") or "permissions_missing"),
                }
        finally:
            client.request("stop")

    executable, is_bundled = resolve_desktop_app_executable(resolved_state, bundled_app_path=app_bundle)
    if not executable.is_file() and not is_bundled and sys.platform == "darwin":
        try:
            executable = compile_macos_helper(resolved_state)
        except Exception as exc:
            return {
                "ok": False,
                "prompted": False,
                "method": "binary",
                "platform": "darwin",
                "error": str(exc),
            }

    if not executable.is_file():
        return {
            "ok": False,
            "prompted": False,
            "method": "binary",
            "platform": "darwin",
            "executable": str(executable),
            "error": f"{HELPER_APP_NAME} executable not found ({executable}); run `looper desktop install-agent` first.",
        }

    rc, stdout, stderr = run_cmd([str(executable), "--request-permissions"], 10.0)
    if rc != 0:
        return {
            "ok": False,
            "prompted": False,
            "method": "binary",
            "platform": "darwin",
            "executable": str(executable),
            "error": (stderr or stdout or f"helper exited with code {rc}").strip()[:300],
        }
    try:
        parsed = json.loads(stdout.strip()) if stdout.strip() else {}
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    ax_trusted = bool(parsed.get("accessibility_trusted", False))
    screen_trusted = bool(parsed.get("screen_recording_trusted", False))
    return {
        "ok": True,
        "prompted": bool(parsed.get("prompted", True)),
        "method": "binary",
        "bundled": is_bundled,
        "platform": "darwin",
        "executable": str(executable),
        "accessibility_trusted": ax_trusted,
        "screen_recording_trusted": screen_trusted,
        "bundle_id": str(parsed.get("bundle_id") or HELPER_BUNDLE_ID),
        "status": "ok" if (ax_trusted and screen_trusted) else "permissions_missing",
    }
