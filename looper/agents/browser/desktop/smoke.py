"""Repeatable, read-only, zero-foreground-steal Mode C desktop smoke suite.

Provides ``run_smoke`` for both ``looper desktop smoke [--json]`` and pytest
verification (offline via ``SimulatedDesktopDriver`` and live on macOS via
``@pytest.mark.macos_live``).

Safety invariants:
- Honest skipping when not on darwin, when the desktop socket is unreachable,
  or when macOS Accessibility (AX) permission is not yet granted.
- Target bundle is validated through ``DesktopPolicy`` before opening any
  observation; browsers and forbidden apps (terminals, IDEs, password managers)
  are always refused.
- Strictly read-only: NEVER issues any ``act`` (click/type/press) RPC.
- Asserts 0 foreground focus steals across repeated background observations,
  browser hard-exclusion (``browser_app``), valid background AX state, and
  100% emergency stop lease/capability revocation within ``< 200ms``.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .client import DesktopClient
from .doctor import DEFAULT_DESKTOP_LABEL, run_doctor
from .lease import MachineLease
from .policy import DesktopPolicy
from .service import SERVICE_PID_FILENAME

DEFAULT_SMOKE_TARGET_BUNDLE = "com.apple.finder"
DEFAULT_EXCLUDED_BROWSER_BUNDLE = "com.google.Chrome"
EMERGENCY_STOP_BUDGET_MS = 200.0

DoctorRunner = Callable[..., dict[str, Any]]
ClientFactory = Callable[[Path], DesktopClient]
FrontmostProbe = Callable[[], str | None]
EmergencyStopFn = Callable[[DesktopClient, Path], None]


def probe_frontmost_bundle_id() -> str | None:
    """Return the current frontmost macOS application's bundle ID without stealing focus."""
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.run(
            [
                "osascript",
                "-e",
                'tell application "System Events" to get bundle identifier of first application process whose frontmost is true',
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            return val or None
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _default_emergency_stop(client: DesktopClient, state_dir: Path) -> None:
    """Trigger immediate session halt via RPC stop (and SIGUSR1 if a separate daemon PID exists)."""
    pid_path = state_dir / SERVICE_PID_FILENAME
    signaled = False
    try:
        if pid_path.is_file() and not pid_path.is_symlink():
            pid = int(pid_path.read_text(encoding="ascii").strip())
            if pid > 0 and pid != os.getpid():
                sig = getattr(signal, "SIGUSR1", signal.SIGTERM)
                os.kill(pid, sig)
                signaled = True
    except (OSError, ValueError):
        signaled = False

    resp = client.request("stop")
    if resp.code != "ok" and not signaled:
        MachineLease(state_dir).force_revoke(None)


def _check_by_id(doctor: dict[str, Any], check_id: str) -> dict[str, Any] | None:
    for item in doctor.get("checks") or ():
        if isinstance(item, dict) and item.get("id") == check_id:
            return item
    return None


def _skip_result(
    *,
    reason: str,
    target_bundle: str,
    doctor: dict[str, Any],
    remediation: list[str],
) -> dict[str, Any]:
    return {
        "ok": True,
        "status": "skipped",
        "skipped_reason": reason,
        "target_bundle": target_bundle,
        "foreground_steals": 0,
        "operator_switched_app": False,
        "emergency_stop_ms": None,
        "checks": [],
        "doctor": doctor,
        "remediation": remediation,
    }


def run_smoke(
    *,
    socket_path: str | Path | None = None,
    state_dir: str | Path | None = None,
    label: str = DEFAULT_DESKTOP_LABEL,
    plist_path: str | Path | None = None,
    target_bundle: str = DEFAULT_SMOKE_TARGET_BUNDLE,
    excluded_browser_bundle: str = DEFAULT_EXCLUDED_BROWSER_BUNDLE,
    platform: str | None = None,
    doctor_runner: DoctorRunner | None = None,
    client_factory: ClientFactory | None = None,
    frontmost_probe: FrontmostProbe | None = None,
    emergency_stop_fn: EmergencyStopFn | None = None,
    policy: DesktopPolicy | None = None,
) -> dict[str, Any]:
    """Run the read-only Mode C smoke suite with honest preflight skipping."""
    from .cli_commands import default_socket_path, default_state_dir

    resolved_platform = sys.platform if platform is None else platform
    resolved_state = Path(state_dir).expanduser() if state_dir else default_state_dir()
    resolved_socket = Path(socket_path).expanduser() if socket_path else (
        (resolved_state / "desktop.sock") if state_dir else default_socket_path()
    )
    run_doc = doctor_runner or run_doctor
    doctor = run_doc(
        socket_path=resolved_socket,
        state_dir=resolved_state,
        label=label,
        plist_path=plist_path,
        platform=resolved_platform,
    )

    if resolved_platform != "darwin":
        return _skip_result(
            reason="non_darwin",
            target_bundle=target_bundle,
            doctor=doctor,
            remediation=["Run `looper desktop smoke` on a macOS host with Mode C desktop service installed."],
        )

    ipc_check = _check_by_id(doctor, "socket_ipc")
    if not ipc_check or not ipc_check.get("ok"):
        remediation = list(doctor.get("remediation") or [])
        if not remediation:
            remediation.append("Start the desktop service with `looper desktop restart` or `looper desktop serve`.")
        return _skip_result(
            reason="service_unreachable",
            target_bundle=target_bundle,
            doctor=doctor,
            remediation=remediation,
        )

    ax_check = _check_by_id(doctor, "accessibility_permission")
    if not ax_check or not ax_check.get("ok"):
        remediation = [
            ax_check.get("remediation")
            or "Grant Accessibility (AX) permission to com.looper.desktop in System Settings > Privacy & Security > Accessibility."
        ]
        return _skip_result(
            reason="missing_accessibility_permission",
            target_bundle=target_bundle,
            doctor=doctor,
            remediation=remediation,
        )

    # Safety allowlist gate: refuse browsers and forbidden apps before opening any session.
    effective_policy = policy or DesktopPolicy()
    denied = effective_policy.check_bundle_access(target_bundle)
    if denied is not None:
        return {
            "ok": False,
            "status": "failed",
            "skipped_reason": None,
            "error": f"unsafe_target_bundle:{denied}",
            "target_bundle": target_bundle,
            "foreground_steals": 0,
            "operator_switched_app": False,
            "emergency_stop_ms": None,
            "checks": [
                {
                    "id": "target_safety_policy",
                    "ok": False,
                    "detail": f"Target bundle {target_bundle!r} rejected by policy ({denied}).",
                }
            ],
            "doctor": doctor,
            "remediation": ["Choose a safe read-only macOS app such as com.apple.finder."],
        }

    factory = client_factory or (
        lambda p: DesktopClient(
            p,
            timeouts={
                "session.open": 2.0,
                "health": 2.0,
                "grant": 2.0,
                "observe": 5.0,
                "stop": 2.0,
            },
        )
    )
    probe = frontmost_probe or probe_frontmost_bundle_id
    trigger_stop = emergency_stop_fn or _default_emergency_stop

    client = factory(resolved_socket)
    opened = client.open_session()
    if opened.code != "ok":
        return {
            "ok": False,
            "status": "failed",
            "skipped_reason": None,
            "error": f"session_open_failed:{opened.code}",
            "target_bundle": target_bundle,
            "foreground_steals": 0,
            "operator_switched_app": False,
            "emergency_stop_ms": None,
            "checks": [
                {
                    "id": "session_open",
                    "ok": False,
                    "detail": f"Could not open desktop smoke session ({opened.code}).",
                }
            ],
            "doctor": doctor,
            "remediation": ["Ensure no other Mode C session holds the exclusive machine lease."],
        }

    old_session_id = client.session_id
    old_capability = client.capability
    checks: list[dict[str, Any]] = []
    foreground_steals = 0
    operator_switched_app = False
    emergency_stop_ms: float | None = None
    stopped = False

    try:
        grant_resp = client.request("grant", {"bundle_id": target_bundle, "scope": "read"})
        if grant_resp.code != "ok":
            checks.append(
                {
                    "id": "read_grant",
                    "ok": False,
                    "detail": f"Failed to acquire read-only grant for {target_bundle}: {grant_resp.code}",
                }
            )
            return {
                "ok": False,
                "status": "failed",
                "skipped_reason": None,
                "target_bundle": target_bundle,
                "foreground_steals": 0,
                "operator_switched_app": False,
                "emergency_stop_ms": None,
                "checks": checks,
                "doctor": doctor,
                "remediation": ["Check desktop service audit directory permissions and policy configuration."],
            }

        # Case 1 & Case 3: 3 consecutive read-only background observations with 0 foreground steals.
        frontmost_before = probe()
        obs_steps = (
            ("list_windows", {"list_windows": True}),
            ("get_app_state", {"mode": "app_state", "bundle_id": target_bundle}),
            ("observe", {"bundle_id": target_bundle}),
        )
        step_responses: dict[str, Any] = {}
        target_lower = target_bundle.lower()

        for step_name, payload in obs_steps:
            before_step = probe()
            resp = client.request("observe", payload)
            after_step = probe()
            step_responses[step_name] = resp
            if before_step is not None and after_step is not None and after_step != before_step:
                if after_step.lower() == target_lower and before_step.lower() != target_lower:
                    foreground_steals += 1
                else:
                    operator_switched_app = True

        checks.append(
            {
                "id": "zero_foreground_steals",
                "ok": foreground_steals == 0,
                "foreground_steals": foreground_steals,
                "frontmost_before": frontmost_before,
                "operator_switched_app": operator_switched_app,
                "detail": (
                    f"0 foreground focus steals across 3 background observations (frontmost={frontmost_before or 'unknown'})"
                    if foreground_steals == 0
                    else f"Detected {foreground_steals} foreground focus steal(s) toward {target_bundle}"
                ),
            }
        )

        # Case 2: Browser hard-exclusion negative check.
        browser_resp = client.request("observe", {"bundle_id": excluded_browser_bundle})
        browser_ok = browser_resp.code == "browser_app"
        checks.append(
            {
                "id": "browser_exclusion",
                "ok": browser_ok,
                "code": browser_resp.code,
                "bundle_id": excluded_browser_bundle,
                "detail": (
                    f"Browser bundle {excluded_browser_bundle} hard-excluded with code='browser_app'"
                    if browser_ok
                    else f"Expected code='browser_app' for {excluded_browser_bundle}, got {browser_resp.code!r}"
                ),
            }
        )

        # Case 3: Background AX read-only observability check.
        app_state_resp = step_responses["get_app_state"]
        obs_id = app_state_resp.body.get("observation_id") if isinstance(app_state_resp.body, dict) else None
        requires_fg = bool(app_state_resp.body.get("requires_foreground")) if isinstance(app_state_resp.body, dict) else False
        ax_ok = app_state_resp.code == "ok" and isinstance(obs_id, str) and bool(obs_id.strip()) and not requires_fg
        checks.append(
            {
                "id": "background_ax_readonly",
                "ok": ax_ok,
                "code": app_state_resp.code,
                "observation_id": obs_id,
                "requires_foreground": requires_fg,
                "window_count": len(app_state_resp.body.get("windows") or []) if isinstance(app_state_resp.body, dict) else 0,
                "detail": (
                    f"Background get_app_state returned observation_id={obs_id} without foreground prompt"
                    if ax_ok
                    else f"Background get_app_state failed (code={app_state_resp.code!r}, observation_id={obs_id!r}, requires_foreground={requires_fg})"
                ),
            }
        )

        # Case 4: Emergency stop < 200ms, capability revoked, lease returns idle, health responds.
        t0 = time.monotonic()
        trigger_stop(client, resolved_state)
        emergency_stop_ms = round((time.monotonic() - t0) * 1000.0, 2)
        stopped = True

        # Wait briefly if SIGUSR1 was delivered asynchronously, still within budget.
        stale_resp = client.request(
            "health",
            session_id=old_session_id,
            capability=old_capability,
        )
        token_revoked = stale_resp.code != "ok"

        verify_client = factory(resolved_socket)
        reopened = verify_client.open_session()
        lease_idle_and_healthy = False
        if reopened.code == "ok":
            try:
                health_after = verify_client.request("health")
                lease_idle_and_healthy = health_after.code == "ok"
            finally:
                verify_client.request("stop")

        stop_within_budget = emergency_stop_ms < EMERGENCY_STOP_BUDGET_MS
        stop_ok = stop_within_budget and token_revoked and lease_idle_and_healthy
        checks.append(
            {
                "id": "emergency_stop",
                "ok": stop_ok,
                "elapsed_ms": emergency_stop_ms,
                "budget_ms": EMERGENCY_STOP_BUDGET_MS,
                "token_revoked": token_revoked,
                "stale_code": stale_resp.code,
                "lease_idle_and_healthy": lease_idle_and_healthy,
                "detail": (
                    f"Emergency stop completed in {emergency_stop_ms} ms; token revoked ({stale_resp.code}) and lease returned idle"
                    if stop_ok
                    else f"Emergency stop check failed (elapsed_ms={emergency_stop_ms}, token_revoked={token_revoked}, lease_idle_and_healthy={lease_idle_and_healthy})"
                ),
            }
        )
    finally:
        if not stopped:
            client.request("stop")

    all_ok = all(bool(item["ok"]) for item in checks)
    return {
        "ok": all_ok,
        "status": "passed" if all_ok else "failed",
        "skipped_reason": None,
        "target_bundle": target_bundle,
        "foreground_steals": foreground_steals,
        "operator_switched_app": operator_switched_app,
        "emergency_stop_ms": emergency_stop_ms,
        "checks": checks,
        "doctor": doctor,
        "remediation": [] if all_ok else ["Inspect failing smoke checks above and verify Mode C desktop service state."],
    }
