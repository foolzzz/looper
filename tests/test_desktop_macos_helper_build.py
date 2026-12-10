"""Compile and run silent ``--self-check`` for the native macOS Swift AX/CG helper.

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
    HELPER_SOURCE,
    MacOSDesktopDriver,
    compile_macos_helper,
    helper_source_sha256,
)

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("/usr/bin/swiftc") is None,
    reason="requires macOS with /usr/bin/swiftc",
)


def test_macos_swift_helper_compiles_caches_and_self_checks_silently(tmp_path: Path) -> None:
    assert HELPER_SOURCE.is_file()
    source_text = HELPER_SOURCE.read_text(encoding="utf-8")
    # Safety invariant: never request or prompt for TCC permissions.
    assert "kAXTrustedCheckOptionPrompt" not in source_text
    assert "AXIsProcessTrustedWithOptions" not in source_text
    assert "CGRequestScreenCaptureAccess" not in source_text

    binary = compile_macos_helper(tmp_path)
    assert binary.is_file()
    assert (binary.stat().st_mode & 0o777) == 0o700
    assert (binary.parent.stat().st_mode & 0o777) == 0o700
    mtime_first = binary.stat().st_mtime_ns

    # Second call hits SHA-256 cache without recompiling.
    binary_cached = compile_macos_helper(tmp_path)
    assert binary_cached == binary
    assert binary_cached.stat().st_mtime_ns == mtime_first
    assert (binary.parent / "looper-desktop-helper.sha256").read_text(encoding="utf-8").strip() == helper_source_sha256()

    driver = MacOSDesktopDriver(tmp_path)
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
