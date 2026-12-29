"""Compile, symlink-harden, and run silent ``--self-check`` for the native macOS Swift AX/CG helper.

Skipped cleanly on non-macOS hosts. On macOS, compiles ``macos_ax_helper.swift`` into
``tmp_path`` via ``/usr/bin/swiftc`` and runs ``--self-check`` + resident ``health``/``shutdown``
without prompting for TCC permissions or interacting with any GUI window.
"""

from __future__ import annotations

import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from looper.agents.browser.desktop.client import DesktopClient
from looper.agents.browser.desktop.macos_driver import (
    HELPER_APP_NAME,
    HELPER_EXECUTABLE_NAME,
    HELPER_HASH_NAME,
    HELPER_SOURCE,
    DesktopUnavailableError,
    MacOSDesktopDriver,
    compile_macos_helper,
    desktop_app_bundle_path,
    helper_bundle_sha256,
)
from looper.agents.browser.desktop.service import SERVICE_PID_FILENAME

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("/usr/bin/swiftc") is None,
    reason="requires macOS with /usr/bin/swiftc",
)


@pytest.mark.darwin_kernel
def test_macos_swift_helper_compiles_caches_and_self_checks_silently(tmp_path: Path) -> None:
    assert HELPER_SOURCE.is_file()
    source_text = HELPER_SOURCE.read_text(encoding="utf-8")
    # Safety invariants in Swift source:
    # - Passive health checks never prompt; interactive TCC registration is strictly
    #   isolated to explicit requestPermissionsPayload() (invoked via --request-permissions
    #   or the request_permissions RPC op).
    assert source_text.count("kAXTrustedCheckOptionPrompt") == 1
    assert source_text.count("AXIsProcessTrustedWithOptions") == 1
    assert source_text.count("CGRequestScreenCaptureAccess") == 1
    health_fn_start = source_text.index("private func healthPayload()")
    req_fn_start = source_text.index("private func requestPermissionsPayload()")
    health_fn_body = source_text[health_fn_start:req_fn_start]
    assert "kAXTrustedCheckOptionPrompt" not in health_fn_body
    assert "AXIsProcessTrustedWithOptions" not in health_fn_body
    assert "CGRequestScreenCaptureAccess" not in health_fn_body
    # - Uses RTLD_DEFAULT (not dlopen(nil)) and validates CFGetTypeID before AXValue cast.
    assert "dlopen(nil" not in source_text
    assert "AXValueGetTypeID()" in source_text
    # - Foreground fallbacks verify live hit-test/frontmost ownership, observe targets window_id,
    #   and screenshot fails closed on missing window_id and passes explicit captureBounds.
    assert "verifyForegroundHit(" in source_text
    assert "verifyForegroundKeyboardTarget(" in source_text
    assert "_AXUIElementGetWindow" in source_text
    assert 'error": "window_not_found"' in source_text
    assert "captureWindowArray(windowIds: includedIds, bounds: captureBounds)" in source_text

    # Symlink hardening for state_dir, bin_dir, binary, and hash_file.
    real_dir = tmp_path / "real-target"
    real_dir.mkdir()
    sym_state = tmp_path / "symlink-state"
    sym_state.symlink_to(real_dir)
    with pytest.raises(DesktopUnavailableError, match="symlink"):
        compile_macos_helper(sym_state)

    state_with_sym_bin = tmp_path / "state-sym-bin"
    state_with_sym_bin.mkdir()
    (state_with_sym_bin / "bin").symlink_to(real_dir)
    with pytest.raises(DesktopUnavailableError, match="symlink"):
        compile_macos_helper(state_with_sym_bin)

    # Pre-existing symlink bundle / hash_file inside valid bin_dir are unlinked and replaced safely.
    build_state = tmp_path / "build-state"
    bin_dir = build_state / "bin"
    bin_dir.mkdir(parents=True)
    decoy = tmp_path / "decoy-file"
    decoy.write_text("decoy", encoding="utf-8")
    (bin_dir / HELPER_APP_NAME).symlink_to(decoy)
    (bin_dir / HELPER_HASH_NAME).symlink_to(decoy)

    binary = compile_macos_helper(build_state)
    app_dir = desktop_app_bundle_path(build_state)
    assert binary == app_dir / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME
    assert binary.is_file() and not binary.is_symlink()
    assert not app_dir.is_symlink()
    assert not (bin_dir / HELPER_HASH_NAME).is_symlink()
    assert decoy.read_text(encoding="utf-8") == "decoy"
    assert (binary.stat().st_mode & 0o777) == 0o700
    assert (bin_dir.stat().st_mode & 0o777) == 0o700
    mtime_first = binary.stat().st_mtime_ns

    # Second call hits SHA-256 cache without recompiling.
    binary_cached = compile_macos_helper(build_state)
    assert binary_cached == binary
    assert binary_cached.stat().st_mtime_ns == mtime_first
    assert (bin_dir / HELPER_HASH_NAME).read_text(encoding="utf-8").strip() == helper_bundle_sha256()

    driver = MacOSDesktopDriver(build_state)
    check = driver.self_check()
    assert check["ok"] is True
    assert check["platform"] == "darwin"
    assert isinstance(check["accessibility_trusted"], bool)
    assert isinstance(check["screen_recording_trusted"], bool)
    assert isinstance(check["pid"], int) and check["pid"] > 0
    assert isinstance(check["bundle_id"], str) and check["bundle_id"]
    assert isinstance(check["frontmost_bundle_id"], str)

    # Resident loop handles health and shuts down cleanly without leaving a child process.
    driver.start()
    try:
        health = driver.health()
        assert health["platform"] == "darwin"
        assert health["driver"] == "macos"
        assert isinstance(health["accessibility_trusted"], bool)
        assert isinstance(health["screen_recording_trusted"], bool)
    finally:
        driver.close()
    assert driver._proc is None


@pytest.mark.darwin_kernel
def test_native_swift_uds_server_lifecycle_lease_and_interruptible_wait(tmp_path: Path) -> None:
    """Exercise the standalone native Swift UDS server directly (zero Python daemon)."""
    state_dir = tmp_path / "native-state"
    sock = Path("/tmp") / f"looper-swift-uds-{uuid.uuid4().hex[:8]}.sock"
    binary = compile_macos_helper(state_dir)

    proc = subprocess.Popen(
        [
            str(binary),
            "--serve",
            "--socket",
            str(sock),
            "--state-dir",
            str(state_dir),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not sock.exists() and time.monotonic() < deadline:
            assert proc.poll() is None, f"native server exited early: {proc.stderr.read() if proc.stderr else ''}"
            time.sleep(0.05)
        assert sock.exists()
        assert (sock.stat().st_mode & 0o777) == 0o600

        pid_file = state_dir / SERVICE_PID_FILENAME
        assert pid_file.is_file()
        assert int(pid_file.read_text(encoding="ascii").strip()) == proc.pid

        # 1. Client 1 opens session and checks health + list_windows + browser exclusion.
        c1 = DesktopClient(sock)
        opened1 = c1.open_session()
        assert opened1.code == "ok"
        assert c1.session_id and c1.capability

        health1 = c1.request("health")
        assert health1.code == "ok"
        assert health1.body["driver"] == "macos"
        assert health1.body["pid"] == proc.pid
        assert health1.body["session_id"] == c1.session_id
        assert isinstance(health1.body["lease"], dict)
        assert health1.body["lease"]["session_id"] == c1.session_id

        # 2. Client 2 is rejected with typed `in use by <sid>` while Client 1 holds the lease.
        c2 = DesktopClient(sock)
        opened2 = c2.open_session()
        assert opened2.code == f"in use by {c1.session_id}"
        assert opened2.body.get("holder_session_id") == c1.session_id

        # 3. list_windows & browser exclusion work directly in Swift.
        wins = c1.request("observe", {"list_windows": True})
        assert wins.code == "ok"
        assert isinstance(wins.body.get("windows"), list)

        browser_obs = c1.request("observe", {"bundle_id": "com.google.Chrome"})
        assert browser_obs.code == "browser_app"

        # 4. Grant read for Finder; test get_app_state (if AX trusted) and interruptible wait.
        grant_resp = c1.request("grant", {"bundle_id": "com.apple.finder", "scope": "read"})
        assert grant_resp.code == "ok"

        if health1.body.get("accessibility_trusted") is True:
            state_resp = c1.request("observe", {"mode": "app_state", "bundle_id": "com.apple.finder"})
            assert state_resp.code in {"ok", "no_effect"}
            if state_resp.code == "ok":
                assert state_resp.body.get("observation_id")

            # Launch a 10s wait for a nonexistent element, verify concurrent health responds
            # immediately, then cancel with priority out-of-band `stop` in < 500ms.
            wait_result: dict[str, object] = {}

            def _run_wait() -> None:
                wait_client = DesktopClient(sock)
                wait_result["resp"] = wait_client.request(
                    "observe",
                    {
                        "mode": "wait",
                        "bundle_id": "com.apple.finder",
                        "condition": "text_appears",
                        "query": {"text": "__looper_never_matches_9f8e7d6c__"},
                        "timeout_ms": 10000,
                        "poll_interval_ms": 200,
                    },
                    session_id=c1.session_id,
                    capability=c1.capability,
                )

            t = threading.Thread(target=_run_wait, daemon=True)
            t.start()
            time.sleep(0.15)

            # Concurrent health must NOT block behind the active wait.
            t_h0 = time.monotonic()
            h_concurrent = c1.request("health")
            assert h_concurrent.code == "ok"
            assert (time.monotonic() - t_h0) < 1.0

            # Priority stop immediately revokes session and wakes the waiting thread.
            t_stop = time.monotonic()
            stop_resp = c1.request("stop")
            assert stop_resp.code == "ok"
            assert stop_resp.body.get("stopped") is True
            t.join(timeout=2.0)
            assert not t.is_alive()
            assert (time.monotonic() - t_stop) < 1.0
            assert wait_result["resp"].code == "forbidden"  # type: ignore[union-attr]
        else:
            # Even without AX permission, stop releases lease and revokes capability cleanly.
            stop_resp = c1.request("stop")
            assert stop_resp.code == "ok"

        # 5. Stale capability is rejected; Client 2 can now acquire the lease; SIGUSR1 revokes it.
        assert c1.request("health").code == "forbidden"
        opened2_after = c2.open_session()
        assert opened2_after.code == "ok"
        proc.send_signal(signal.SIGUSR1)
        deadline_usr1 = time.monotonic() + 2.0
        while time.monotonic() < deadline_usr1:
            if c2.request("health").code == "forbidden":
                break
            time.sleep(0.05)
        assert c2.request("health").code == "forbidden"

        # 6. Clean SIGTERM unlinks socket, removes service.pid, and exits 0.
        proc.terminate()
        rc = proc.wait(timeout=5.0)
        assert rc == 0
        assert not sock.exists()
        assert not pid_file.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        sock.unlink(missing_ok=True)
