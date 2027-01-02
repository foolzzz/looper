"""Regression tests for desktop daemon socket probing, instance locking, and native lease resilience."""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from looper.agents.browser.desktop.cli_commands import (
    SERVICE_LOCK_FILENAME,
    _acquire_instance_lock,
    _cmd_serve,
    _release_instance_lock,
)
from looper.agents.browser.desktop.client import DesktopClient, probe_socket_listener
from looper.agents.browser.desktop.lease import LEASE_FILENAME


def _short_tmp_dir(prefix: str = "looper-ds-") -> Path:
    # Keep Unix domain socket paths well under macOS 104-byte sun_path limit.
    return Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))


def test_probe_socket_listener_classifies_live_stale_and_missing() -> None:
    root = _short_tmp_dir()
    sock_path = root / "desktop.sock"
    try:
        assert probe_socket_listener(sock_path) == "missing"

        # A live listener that accepts connections without speaking RPC must still
        # be classified as live, never stale.
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(sock_path))
        server.listen(4)
        try:
            assert probe_socket_listener(sock_path, timeout=0.2) == "live"
        finally:
            server.close()

        # After the listener closes while leaving the socket file behind, connect
        # raises ECONNREFUSED and probe classifies it as stale.
        assert sock_path.exists()
        assert probe_socket_listener(sock_path, timeout=0.2) == "stale"
    finally:
        sock_path.unlink(missing_ok=True)
        root.rmdir()


def test_cmd_serve_refuses_to_unlink_live_or_locked_socket() -> None:
    root = _short_tmp_dir()
    sock_path = root / "desktop.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(sock_path))
        server.listen(4)
        original_ino = sock_path.lstat().st_ino

        args = argparse.Namespace(
            socket=str(sock_path),
            state_dir=str(root),
            audit_dir=str(root / "audit"),
            idle_timeout=60.0,
            fake_driver=True,
        )
        rc = _cmd_serve(args)
        assert rc == 1
        assert sock_path.exists()
        assert sock_path.lstat().st_ino == original_ino

        # Holding the instance lock must also block duplicate startup without
        # touching the socket path.
        lock_fd = _acquire_instance_lock(root)
        assert lock_fd is not None
        try:
            rc2 = _cmd_serve(args)
            assert rc2 == 1
            assert sock_path.exists()
            assert sock_path.lstat().st_ino == original_ino
        finally:
            _release_instance_lock(lock_fd)
    finally:
        server.close()
        sock_path.unlink(missing_ok=True)
        (root / SERVICE_LOCK_FILENAME).unlink(missing_ok=True)
        if (root / "audit").exists():
            (root / "audit").rmdir()
        root.rmdir()


@pytest.mark.darwin_kernel
@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native Swift helper test")
def test_native_swift_daemon_instance_lock_pending_lease_and_renew_feedback() -> None:
    from looper.agents.browser.desktop.macos_driver import compile_macos_helper

    root = _short_tmp_dir("looper-sw-")
    sock_path = root / "desktop.sock"
    audit_dir = root / "audit"
    proc: subprocess.Popen[str] | None = None
    try:
        helper_bin = compile_macos_helper(root)
        proc = subprocess.Popen(
            [
                str(helper_bin),
                "--serve",
                "--socket",
                str(sock_path),
                "--state-dir",
                str(root),
                "--audit-dir",
                str(audit_dir),
                "--idle-timeout",
                "120",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Wait for socket to come up.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if sock_path.exists() and probe_socket_listener(sock_path, timeout=0.2) == "live":
                break
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=2)
                pytest.fail(f"native helper exited early ({proc.returncode}): {out} {err}")
            time.sleep(0.05)
        assert probe_socket_listener(sock_path, timeout=0.2) == "live"
        original_ino = sock_path.lstat().st_ino

        # Duplicate daemon startup must fail cleanly and preserve the live socket inode.
        dup = subprocess.run(
            [
                str(helper_bin),
                "--serve",
                "--socket",
                str(sock_path),
                "--state-dir",
                str(root),
                "--audit-dir",
                str(audit_dir),
                "--idle-timeout",
                "120",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert dup.returncode != 0
        assert sock_path.exists()
        assert sock_path.lstat().st_ino == original_ino

        # Normal session open uses short pending confirmation TTL until first valid RPC,
        # then promotes to full 1800s lease TTL.
        client = DesktopClient(sock_path)
        opened = client.open_session()
        assert opened.code == "ok"
        lease_path = root / LEASE_FILENAME
        assert lease_path.exists()
        initial_lease = json.loads(lease_path.read_text(encoding="utf-8"))
        assert initial_lease["session_id"] == client.session_id
        assert initial_lease["ttl_s"] <= 30.0

        health = client.request("health")
        assert health.code == "ok"
        promoted_lease = json.loads(lease_path.read_text(encoding="utf-8"))
        assert promoted_lease["session_id"] == client.session_id
        assert promoted_lease["ttl_s"] == 1800.0

        # If the lease file is externally cleared/lost, subsequent RPC surfaces an
        # explicit error instead of silently ignoring renew failure.
        lease_path.write_text("", encoding="utf-8")
        health_after_clear = client.request("health")
        assert health_after_clear.code != "ok"

        # Clean shutdown via SIGTERM removes the owned socket.
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
        assert not sock_path.exists()
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        for child in root.rglob("*"):
            if child.is_file() or child.is_symlink() or child.is_socket():
                child.unlink(missing_ok=True)
        for child in sorted(root.rglob("*"), reverse=True):
            if child.is_dir():
                child.rmdir()
        if root.exists():
            root.rmdir()
