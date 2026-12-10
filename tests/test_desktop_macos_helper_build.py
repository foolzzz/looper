"""Compile, symlink-harden, and run silent ``--self-check`` for the native macOS Swift AX/CG helper.

Skipped cleanly on non-macOS hosts. On macOS, compiles ``macos_ax_helper.swift`` into
``tmp_path`` via ``/usr/bin/swiftc`` and runs ``--self-check`` + resident ``health``/``shutdown``
without prompting for TCC permissions or interacting with any GUI window.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from looper.agents.browser.desktop.macos_driver import (
    HELPER_BINARY_NAME,
    HELPER_HASH_NAME,
    HELPER_SOURCE,
    DesktopUnavailableError,
    MacOSDesktopDriver,
    compile_macos_helper,
    helper_source_sha256,
)

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("/usr/bin/swiftc") is None,
    reason="requires macOS with /usr/bin/swiftc",
)


@pytest.mark.darwin_kernel
def test_macos_swift_helper_compiles_caches_and_self_checks_silently(tmp_path: Path) -> None:
    assert HELPER_SOURCE.is_file()
    source_text = HELPER_SOURCE.read_text(encoding="utf-8")
    # Safety invariants in Swift source:
    # - Never request or prompt for TCC permissions.
    assert "kAXTrustedCheckOptionPrompt" not in source_text
    assert "AXIsProcessTrustedWithOptions" not in source_text
    assert "CGRequestScreenCaptureAccess" not in source_text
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

    # Pre-existing symlink binary / hash_file inside valid bin_dir are unlinked and replaced safely.
    build_state = tmp_path / "build-state"
    bin_dir = build_state / "bin"
    bin_dir.mkdir(parents=True)
    decoy = tmp_path / "decoy-file"
    decoy.write_text("decoy", encoding="utf-8")
    (bin_dir / HELPER_BINARY_NAME).symlink_to(decoy)
    (bin_dir / HELPER_HASH_NAME).symlink_to(decoy)

    binary = compile_macos_helper(build_state)
    assert binary.is_file() and not binary.is_symlink()
    assert not (bin_dir / HELPER_HASH_NAME).is_symlink()
    assert decoy.read_text(encoding="utf-8") == "decoy"
    assert (binary.stat().st_mode & 0o777) == 0o700
    assert (binary.parent.stat().st_mode & 0o777) == 0o700
    mtime_first = binary.stat().st_mtime_ns

    # Second call hits SHA-256 cache without recompiling.
    binary_cached = compile_macos_helper(build_state)
    assert binary_cached == binary
    assert binary_cached.stat().st_mtime_ns == mtime_first
    assert (bin_dir / HELPER_HASH_NAME).read_text(encoding="utf-8").strip() == helper_source_sha256()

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
