"""Cross-process machine-wide exclusive lease tests for Mode C desktop service."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from looper.agents.browser.desktop.client import DesktopClient
from looper.agents.browser.desktop.contract import (
    LeaseNotInstalled,
    acquire_machine_lease,
    in_use_code,
)
from looper.agents.browser.desktop.fake_driver import SimulatedDesktopDriver
from looper.agents.browser.desktop.lease import (
    LeaseExpiredError,
    LeaseHeldError,
    LeaseNotHeldError,
    MachineLease,
)
from looper.agents.browser.desktop.service import DesktopService


def _socket() -> Path:
    return Path("/tmp") / f"looper-desktop-lease-{uuid.uuid4().hex[:8]}.sock"


def test_lease_acquire_renew_release_permissions_and_contract_seam(tmp_path: Path) -> None:
    clock = {"now": 1000.0}
    state_dir = tmp_path / "lease-state"
    lease = MachineLease(state_dir, clock=lambda: clock["now"])

    # Contract seam remains backward-compatible when no store is passed.
    with pytest.raises(LeaseNotInstalled):
        acquire_machine_lease("session-a", "owner-a", 30.0)

    # Delegating via explicit store acquires the real lease.
    token = acquire_machine_lease("session-a", "owner-a", 30.0, store=lease)
    assert isinstance(token, str) and len(token) >= 16
    assert (state_dir.stat().st_mode & 0o777) == 0o700
    assert (lease.path.stat().st_mode & 0o777) == 0o600

    cur = lease.current()
    assert cur is not None
    assert cur.session_id == "session-a"
    assert cur.owner == "owner-a"
    assert cur.expires_at == 1030.0
    assert "token" not in cur.to_public_dict()

    # Contention from another session returns typed in_use_code.
    with pytest.raises(LeaseHeldError) as held:
        lease.acquire("session-b", "owner-b", 30.0)
    assert held.value.holder_session_id == "session-a"
    assert held.value.code == in_use_code("session-a") == "in use by session-a"

    # Renew extends expiry; bad token is refused.
    clock["now"] = 1020.0
    with pytest.raises(LeaseNotHeldError):
        lease.renew("session-a", "wrong-token", 60.0)
    renewed = lease.renew("session-a", token, 60.0)
    assert renewed.expires_at == 1080.0

    # Release rejects wrong token and clears on matching token.
    with pytest.raises(LeaseNotHeldError):
        lease.release("session-a", token="wrong-token")
    assert lease.release("session-a", token=token) is True
    assert lease.current() is None
    assert lease.release("session-a") is False


def test_lease_ttl_expiry_and_force_revoke(tmp_path: Path) -> None:
    clock = {"now": 500.0}
    lease = MachineLease(tmp_path / "state", clock=lambda: clock["now"])
    token = lease.acquire("session-1", "owner-1", 10.0)

    clock["now"] = 510.0
    with pytest.raises(LeaseExpiredError):
        lease.renew("session-1", token, 10.0)
    assert lease.current() is None

    # After expiry, a new session can acquire cleanly.
    lease.acquire("session-2", "owner-2", 20.0)
    assert lease.is_held_by("session-2") is True
    assert lease.force_revoke("session-other") is False
    assert lease.force_revoke("session-2") is True
    assert lease.current() is None


def test_cross_process_lease_contention_returns_in_use_holder(tmp_path: Path) -> None:
    state_dir = tmp_path / "cross-proc"
    lease = MachineLease(state_dir)
    token = lease.acquire("proc-parent", "parent-service", 60.0)
    try:
        script = (
            "import json, sys\n"
            "from looper.agents.browser.desktop.lease import LeaseHeldError, MachineLease\n"
            "lease = MachineLease(sys.argv[1])\n"
            "try:\n"
            "    lease.acquire('proc-child', 'child-service', 60.0)\n"
            "    print(json.dumps({'acquired': True}))\n"
            "except LeaseHeldError as exc:\n"
            "    print(json.dumps({'acquired': False, 'code': exc.code, 'holder': exc.holder_session_id}))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script, str(state_dir)],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        result = json.loads(proc.stdout.strip())
        assert result == {
            "acquired": False,
            "code": "in use by proc-parent",
            "holder": "proc-parent",
        }
    finally:
        lease.release("proc-parent", token=token)

    # Once parent releases, child process acquires cleanly and releases.
    script_ok = (
        "import json, sys\n"
        "from looper.agents.browser.desktop.lease import MachineLease\n"
        "lease = MachineLease(sys.argv[1])\n"
        "tok = lease.acquire('proc-child', 'child-service', 60.0)\n"
        "held = lease.is_held_by('proc-child', tok)\n"
        "released = lease.release('proc-child', tok)\n"
        "print(json.dumps({'held': held, 'released': released}))\n"
    )
    proc2 = subprocess.run(
        [sys.executable, "-c", script_ok, str(state_dir)],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert json.loads(proc2.stdout.strip()) == {"held": True, "released": True}
    assert lease.current() is None


def test_service_contention_stop_disconnect_and_idle_revocation(tmp_path: Path) -> None:
    sock = _socket()
    clock = {"now": 100.0}
    driver = SimulatedDesktopDriver()
    svc = DesktopService(
        sock,
        driver,
        lease_dir=tmp_path / "lease",
        audit_dir=tmp_path / "audit",
        idle_timeout_s=30.0,
        capability_ttl_s=120.0,
        lease_ttl_s=120.0,
        clock=lambda: clock["now"],
        enabled=True,
    )
    svc.start()
    try:
        c1 = DesktopClient(sock)
        opened1 = c1.open_session()
        assert opened1.code == "ok"
        sid1 = c1.session_id
        assert sid1 is not None

        # Second client receives typed "in use by <session>".
        c2 = DesktopClient(sock)
        contended = c2.open_session()
        assert contended.code == f"in use by {sid1}"
        assert contended.body["holder_session_id"] == sid1

        # Explicit stop revokes lease immediately so second client can open.
        assert c1.request("stop").code == "ok"
        assert svc.lease.current() is None

        opened2 = c2.open_session()
        assert opened2.code == "ok"
        sid2 = c2.session_id
        assert sid2 is not None

        # Protocol violation / disconnect (e.g. replayed nonce) revokes session and lease.
        assert c2.request("health", nonce="r" * 16).code == "ok"
        replayed = c2.request("health", nonce="r" * 16)
        assert replayed.code == "nonce_replay"
        assert svc.lease.current() is None
        assert c2.request("health").code == "forbidden"

        # Idle timeout revokes session and allows a fresh opener to take the lease.
        c3 = DesktopClient(sock)
        assert c3.open_session().code == "ok"
        clock["now"] = 135.0
        c4 = DesktopClient(sock)
        assert c4.open_session().code == "ok"
        assert c3.request("health").code == "forbidden"
    finally:
        svc.close()
        sock.unlink(missing_ok=True)
