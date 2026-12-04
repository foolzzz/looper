"""Failed sign-ins are counted per source, in a private file that a restart keeps; nobody is locked for the total."""

from __future__ import annotations

import asyncio
import json
import logging
import stat
from pathlib import Path

import pytest

from looper.agents import operator_auth
from tests.test_operator_auth import MemoryWriter, _login_server, _request

LIMITS = operator_auth.LOGIN_LIMITS_FILE


def _limiter(root: Path, now: list[float]) -> operator_auth.LoginLimiter:
    return operator_auth.LoginLimiter(root, clock=lambda: now[0])


def _fail(limiter: operator_auth.LoginLimiter, source: str, times: int) -> None:
    for _ in range(times):
        limiter.failure(source)


def test_the_counts_survive_a_restart(tmp_path: Path) -> None:
    now = [1000.0]
    _fail(_limiter(tmp_path, now), "10.0.0.9", 5)
    restarted = _limiter(tmp_path, now)
    assert restarted.retry_after("10.0.0.9") == 60
    now[0] += 61
    assert restarted.retry_after("10.0.0.9") == 0
    # The sixth failure keeps counting where the file left off: twice as long.
    restarted.failure("10.0.0.9")
    assert _limiter(tmp_path, now).retry_after("10.0.0.9") == 120


def test_a_success_clears_that_source_only(tmp_path: Path) -> None:
    now = [1000.0]
    limiter = _limiter(tmp_path, now)
    _fail(limiter, "a", 5)
    _fail(limiter, "b", 5)
    limiter.success("a")
    assert _limiter(tmp_path, now).retry_after("a") == 0
    assert _limiter(tmp_path, now).retry_after("b") == 60


def test_sources_do_not_lock_each_other_and_there_is_no_global_lock(tmp_path: Path, caplog) -> None:
    now = [1000.0]
    limiter = _limiter(tmp_path, now)
    with caplog.at_level(logging.WARNING):
        for i in range(40):  # 40 sources fail once each: far over the alert threshold, nobody is locked
            limiter.failure(f"10.1.0.{i}")
    assert limiter.retry_after("127.0.0.1") == 0 and limiter.retry_after("a-fresh-source") == 0
    assert all(limiter.retry_after(f"10.1.0.{i}") == 0 for i in range(40))
    assert limiter.recent_failures() == 40 > operator_auth.ATTEMPT_ALERT_FAILURES
    assert caplog.text.count("failed sign-ins") == 1  # one WARNING for the burst, not one per attempt


def test_failures_of_other_sources_never_lock_the_owner_on_loopback(tmp_path: Path) -> None:
    now = [1000.0]
    limiter = _limiter(tmp_path, now)
    _fail(limiter, "203.0.113.7", 200)
    assert limiter.retry_after("203.0.113.7") == 900
    assert limiter.retry_after("127.0.0.1") == 0 and limiter.retry_after("::1") == 0


def test_the_delay_doubles_to_a_cap(tmp_path: Path) -> None:
    now = [1000.0]
    limiter = _limiter(tmp_path, now)
    _fail(limiter, "s", 4)
    assert limiter.retry_after("s") == 0
    for delay in (60, 120, 240, 480, 900, 900):
        limiter.failure("s")
        assert limiter.retry_after("s") == delay
        now[0] += delay


def test_the_file_is_private_and_holds_no_secret(tmp_path: Path) -> None:
    _fail(_limiter(tmp_path, [1000.0]), "10.0.0.9", 1)
    path = tmp_path / LIMITS
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["sources"]["10.0.0.9"]["failures"] == 1


def test_idle_sources_are_forgotten_and_the_store_is_bounded(tmp_path: Path) -> None:
    now = [1000.0]
    limiter = _limiter(tmp_path, now)
    _fail(limiter, "old", 5)
    now[0] += operator_auth.LIMITS_IDLE_SECONDS + 1
    assert limiter.retry_after("old") == 0
    for i in range(operator_auth.LIMITS_ENTRIES + 20):
        now[0] += 1
        limiter.failure(f"s{i}")
    sources = json.loads((tmp_path / LIMITS).read_text())["sources"]
    assert len(sources) == operator_auth.LIMITS_ENTRIES
    assert "s0" not in sources and f"s{operator_auth.LIMITS_ENTRIES + 19}" in sources  # the idlest went first


@pytest.mark.parametrize("content", ["not json", '{"version": 2, "sources": {}}', '{"version": 1, "sources": []}',
                                     '{"version": 1, "sources": {"a": {"failures": 0, "until": 1, "last": 1}}}'])
def test_a_store_that_can_not_be_read_starts_again_and_is_replaced(tmp_path: Path, content: str, caplog) -> None:
    path = tmp_path / LIMITS
    path.write_text(content)
    path.chmod(0o600)
    limiter = _limiter(tmp_path, [1000.0])
    assert limiter.retry_after("a") == 0
    limiter.failure("a")
    assert json.loads(path.read_text())["sources"]["a"]["failures"] == 1


def test_a_store_with_the_wrong_mode_is_not_trusted(tmp_path: Path) -> None:
    path = tmp_path / LIMITS
    path.write_text(json.dumps({"version": 1, "sources": {"a": {"failures": 9, "until": 9e9, "last": 9e9}}}))
    path.chmod(0o644)
    assert _limiter(tmp_path, [1000.0]).retry_after("a") == 0


def test_without_a_runtime_root_the_counts_are_in_memory() -> None:
    limiter = operator_auth.LoginLimiter(clock=lambda: 1000.0)
    _fail(limiter, "a", 5)
    assert limiter.retry_after("a") == 60 and operator_auth.LoginLimiter(clock=lambda: 1000.0).retry_after("a") == 0


# --- who a failure counts against -----------------------------------------------------------------------------


@pytest.mark.parametrize(("peer", "headers", "expected"), [
    ("203.0.113.7", {}, "203.0.113.7"),
    ("203.0.113.7", {"x-forwarded-for": "198.51.100.1"}, "203.0.113.7"),            # anyone can write the header
    ("203.0.113.7", {"forwarded": "for=198.51.100.1"}, "203.0.113.7"),
    ("127.0.0.1", {}, "127.0.0.1"),                                                  # the owner at this machine
    ("::1", {}, "::/64"),
    ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", {}, "2001:db8:1:2::/64"),                   # IPv6: one /64 is one source
    ("2001:db8:1:2:1:1:1:1", {}, "2001:db8:1:2::/64"),
    ("2001:db8:1:3::1", {}, "2001:db8:1:3::/64"),
    ("::ffff:203.0.113.7", {}, "203.0.113.7"),
    ("fe80::1%en0", {}, "fe80::/64"),
    (None, {}, "unknown"),
    ("not-an-address", {}, "unknown"),
    # Without a trusted proxy a forwarding header chooses nothing: every forwarded request shares one count that is
    # never the owner's direct loopback count.
    ("127.0.0.1", {"x-forwarded-for": "198.51.100.1"}, "fwd:unknown"),
    ("127.0.0.1", {"x-forwarded-for": "127.0.0.1"}, "fwd:unknown"),
    ("127.0.0.1", {"forwarded": "for=198.51.100.1"}, "fwd:unknown"),
    ("127.0.0.1", {"x-real-ip": "198.51.100.1"}, "fwd:unknown"),
    ("127.0.0.1", {"via": "1.1 proxy"}, "fwd:unknown"),
    ("127.0.0.1", {"x-forwarded-proto": "https"}, "fwd:unknown"),
    ("127.0.0.1", {"x-forwarded-host": "example.test"}, "fwd:unknown"),
])
def test_source_key(peer, headers, expected) -> None:
    assert operator_auth.source_key(peer, headers) == expected


@pytest.mark.parametrize(("peer", "headers", "expected"), [
    ("203.0.113.7", {"x-forwarded-for": "198.51.100.1"}, "203.0.113.7"),            # still no header from a remote peer
    ("127.0.0.1", {"x-forwarded-for": "198.51.100.1"}, "fwd:198.51.100.1"),         # a trusted proxy on this machine
    ("127.0.0.1", {"x-forwarded-for": "198.51.100.1, 192.0.2.8"}, "fwd:192.0.2.8"),  # the proxy's own entry: rightmost
    ("127.0.0.1", {"x-forwarded-for": "6.6.6.6, 198.51.100.1"}, "fwd:198.51.100.1"),  # a forged left entry is ignored
    ("127.0.0.1", {"forwarded": 'for=6.6.6.6, for="198.51.100.1:4711";proto=https'}, "fwd:198.51.100.1"),
    ("127.0.0.1", {"x-forwarded-for": "[2001:db8:1:2:3:4:5:6]"}, "fwd:2001:db8:1:2::/64"),
    ("127.0.0.1", {"x-forwarded-for": "127.0.0.1"}, "fwd:127.0.0.1"),               # never the direct loopback count
    ("127.0.0.1", {"x-forwarded-for": "unknown"}, "fwd:unknown"),                   # not an address
    ("127.0.0.1", {"x-forwarded-for": ""}, "fwd:unknown"),
    ("127.0.0.1", {"x-real-ip": "198.51.100.1"}, "fwd:unknown"),
    ("127.0.0.1", {"via": "1.1 proxy"}, "fwd:unknown"),
    ("127.0.0.1", {"x-forwarded-proto": "https"}, "fwd:unknown"),
    ("127.0.0.1", {"x-forwarded-host": "example.test"}, "fwd:unknown"),
    ("127.0.0.1", {}, "127.0.0.1"),
])
def test_source_key_with_a_trusted_proxy(peer, headers, expected) -> None:
    assert operator_auth.source_key(peer, headers, trusted_proxy=True) == expected


def test_a_locked_source_can_not_reset_its_count_by_cycling_through_sources(tmp_path: Path) -> None:
    now = [1000.0]
    limiter = _limiter(tmp_path, now)
    _fail(limiter, "locked", 5)
    for i in range(operator_auth.LIMITS_ENTRIES + 50):
        now[0] += 0.01
        limiter.failure(f"cycle{i}")
    assert limiter.retry_after("locked") > 0


def test_an_ipv6_network_shares_one_count(tmp_path: Path) -> None:
    limiter = _limiter(tmp_path, [1000.0])
    for host in range(5):
        limiter.failure(operator_auth.source_key(f"2001:db8:1:2::{host + 1}", {}))
    assert limiter.retry_after(operator_auth.source_key("2001:db8:1:2:ffff::9", {})) == 60
    assert limiter.retry_after(operator_auth.source_key("2001:db8:1:3::1", {})) == 0


# --- through the server ---------------------------------------------------------------------------------------


async def _login(server, peer: str, password: str = "wrong", **headers: str) -> int:
    body = f"username=owner&password={password}"
    fields = {"Origin": f"http://127.0.0.1:{server._port}",
              "Content-Type": "application/x-www-form-urlencoded", **headers}
    reader = asyncio.StreamReader()
    reader.feed_data(_request(server._port, "POST /login", fields, body).encode())
    reader.feed_eof()
    writer = MemoryWriter()
    writer.peer = peer
    await server._handle_connection(reader, writer)
    return int(writer.data.decode().split()[1])


def test_the_server_counts_per_source_and_a_restart_keeps_the_lock(tmp_path: Path) -> None:
    operator_auth.set_password(tmp_path, "owner", "correct horse battery")

    async def run() -> None:
        async with _login_server(tmp_path, "memory") as server:
            server._host = "0.0.0.0"
            for _ in range(5):
                assert await _login(server, "203.0.113.7") == 401
            assert await _login(server, "203.0.113.7", "correct horse battery") == 429
            # Another source, and the owner on loopback, are not locked by it.
            assert await _login(server, "203.0.113.8", "correct horse battery") == 303
            assert await _login(server, "127.0.0.1", "correct horse battery") == 303
        async with _login_server(tmp_path, "memory") as restarted:
            restarted._host = "0.0.0.0"
            assert await _login(restarted, "203.0.113.7", "correct horse battery") == 429

    asyncio.run(run())


def test_forwarded_failures_never_lock_the_owner_at_this_machine(tmp_path: Path) -> None:
    operator_auth.set_password(tmp_path, "owner", "correct horse battery")

    async def run() -> None:
        async with _login_server(tmp_path, "memory") as server:
            server._host = "0.0.0.0"
            # No trusted proxy: a forwarding header chooses nothing, however it is written.
            for value in ("127.0.0.1", "198.51.100.1", "198.51.100.2", "::1", "unknown"):
                assert await _login(server, "127.0.0.1", **{"X-Forwarded-For": value}) == 401
            assert await _login(server, "127.0.0.1", "correct horse battery",
                                **{"X-Forwarded-For": "198.51.100.9"}) == 429  # they share one count
            assert await _login(server, "127.0.0.1", "correct horse battery") == 303  # the owner's own is untouched
            # A header from a peer that is not this machine names nobody: that peer's own count.
            for _ in range(5):
                assert await _login(server, "203.0.113.7", **{"X-Forwarded-For": "198.51.100.2"}) == 401
            assert await _login(server, "203.0.113.7", "correct horse battery",
                                **{"X-Forwarded-For": "198.51.100.3"}) == 429

    asyncio.run(run())


def test_a_trusted_proxy_counts_each_forwarded_client_apart_from_the_owner(tmp_path: Path) -> None:
    operator_auth.set_password(tmp_path, "owner", "correct horse battery")

    async def run() -> None:
        async with _login_server(tmp_path, "memory") as server:
            server._host = "0.0.0.0"
            server._trusted_proxy = True
            for _ in range(5):
                assert await _login(server, "127.0.0.1", **{"X-Forwarded-For": "198.51.100.1"}) == 401
            assert await _login(server, "127.0.0.1", "correct horse battery",
                                **{"X-Forwarded-For": "198.51.100.1"}) == 429
            assert await _login(server, "127.0.0.1", "correct horse battery",
                                **{"X-Forwarded-For": "198.51.100.2"}) == 303  # another client
            for _ in range(5):  # a forwarded "127.0.0.1" is its own count, not the owner's direct one
                assert await _login(server, "127.0.0.1", **{"X-Forwarded-For": "127.0.0.1"}) == 401
            assert await _login(server, "127.0.0.1", "correct horse battery") == 303

    asyncio.run(run())


def test_a_burst_from_many_sources_is_reported_and_locks_nobody(tmp_path: Path) -> None:
    operator_auth.set_password(tmp_path, "owner", "correct horse battery")

    async def run() -> None:
        async with _login_server(tmp_path, "memory") as server:
            server._host = "0.0.0.0"
            assert not any(c["id"] == "sign_in_attempts" for c in await server._checks_now())
            for i in range(operator_auth.ATTEMPT_ALERT_FAILURES + 1):
                assert await _login(server, f"203.0.113.{i + 1}") == 401
            alert = [c for c in await server._checks_now() if c["id"] == "sign_in_attempts"]
            assert len(alert) == 1 and alert[0]["status"] == "warn" and "31 failed" in alert[0]["detail"]
            assert await _login(server, "198.51.100.99", "correct horse battery") == 303

    asyncio.run(run())
