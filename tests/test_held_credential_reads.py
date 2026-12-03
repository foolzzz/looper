"""Status polls re-check the session store, the password record and the proxy state without an open() each time.

The caches must never outlive a change: every check re-reads the whole current content of a held file, so these
tests change the files in the ways a timestamp-and-size signature can miss (same size, same mtime, same inode
number after a replace) and expect the very next check to see the change.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import operator_auth
from looper.agents.held_file import HeldFile
from looper.agents.http_server import AgentHTTPServer
from looper.agents.llmrec import STATE_FILE, control

TOKEN = "unit-test-token"
NOW = 1_000_000.0


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "runtime"
    root.mkdir(mode=0o700)
    return root


def _store_bytes(sessions: operator_auth.Sessions, *ids: str, expires: int = int(NOW) + 600) -> bytes:
    entries = [{"digest": sessions._digest(i, operator_auth.LINK_SESSION), "source": "link",
                "created": int(NOW), "expires": expires} for i in ids]
    return (json.dumps({"version": 1, "sessions": entries}) + "\n").encode()


def _write_store(root: Path, data: bytes, *, how: str) -> None:
    """Change the store without touching its size or, where the variant says so, its mtime."""
    path = root / operator_auth.SESSIONS_FILE
    before = os.stat(path).st_mtime_ns if path.exists() else None
    if how == "in_place":
        with open(path, "r+b") as handle:
            handle.write(data)
    elif how == "replace":
        temporary = root / ".store.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.replace(temporary, path)
    elif how == "delete_and_recreate":
        os.unlink(path)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    else:
        raise AssertionError(how)
    if before is not None:
        os.utime(path, ns=(before, before))  # The second write lands "within the same tick".


def _sessions(root: Path, clock: Callable[[], float] = lambda: NOW) -> operator_auth.Sessions:
    return operator_auth.Sessions(root, token=TOKEN, clock=clock)


@pytest.mark.parametrize("how", ["in_place", "replace", "delete_and_recreate"])
def test_a_same_size_rewrite_with_the_old_mtime_is_seen_at_once(tmp_path: Path, how: str) -> None:
    root = _root(tmp_path)
    sessions = _sessions(root)
    first, second = "a" * 43, "b" * 43
    path = root / operator_auth.SESSIONS_FILE
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, _store_bytes(sessions, first))
    os.close(fd)
    assert sessions.valid(first, operator_auth.LINK_SESSION)
    assert sessions.valid(first, operator_auth.LINK_SESSION)  # Warm: answered from the held descriptor.
    old = _store_bytes(sessions, first)
    new = _store_bytes(sessions, second)
    assert len(old) == len(new)

    _write_store(root, new, how=how)  # Another process signed the first browser out and a second one in.

    assert not sessions.valid(first, operator_auth.LINK_SESSION)
    assert sessions.valid(second, operator_auth.LINK_SESSION)


def test_sign_out_and_sign_out_everywhere_by_this_process_apply_to_the_next_check(tmp_path: Path) -> None:
    root = _root(tmp_path)
    sessions = _sessions(root)
    one, two = sessions.create(operator_auth.LINK_SESSION), sessions.create(operator_auth.LINK_SESSION)
    assert sessions.valid(one, operator_auth.LINK_SESSION) and sessions.valid(two, operator_auth.LINK_SESSION)
    sessions.end(one)
    assert not sessions.valid(one, operator_auth.LINK_SESSION) and sessions.valid(two, operator_auth.LINK_SESSION)
    sessions.clear()
    assert not sessions.valid(two, operator_auth.LINK_SESSION)


def test_a_session_written_by_another_process_is_accepted_and_one_ended_by_it_is_refused(tmp_path: Path) -> None:
    root = _root(tmp_path)
    server_side, cli_side = _sessions(root), _sessions(root)
    assert not server_side.valid("nobody", operator_auth.LINK_SESSION)  # Warm with no store at all.
    sid = cli_side.create(operator_auth.LINK_SESSION)
    assert server_side.valid(sid, operator_auth.LINK_SESSION)
    cli_side.end(sid)
    assert not server_side.valid(sid, operator_auth.LINK_SESSION)


def test_an_expired_session_is_refused_without_any_file_change(tmp_path: Path) -> None:
    root = _root(tmp_path)
    now = [NOW]
    sessions = _sessions(root, clock=lambda: now[0])
    sid = sessions.create(operator_auth.LINK_SESSION)
    assert sessions.valid(sid, operator_auth.LINK_SESSION)
    path = root / operator_auth.SESSIONS_FILE
    before = (os.stat(path).st_mtime_ns, os.stat(path).st_ino)
    now[0] = NOW + operator_auth.SESSION_TTL_SECONDS + 1
    assert not sessions.valid(sid, operator_auth.LINK_SESSION)
    assert (os.stat(path).st_mtime_ns, os.stat(path).st_ino) == before


def test_a_credential_file_that_becomes_group_readable_is_not_trusted_any_more(tmp_path: Path) -> None:
    root = _root(tmp_path)
    sessions = _sessions(root)
    sid = sessions.create(operator_auth.LINK_SESSION)
    assert sessions.valid(sid, operator_auth.LINK_SESSION)
    os.chmod(root / operator_auth.SESSIONS_FILE, 0o644)
    assert not sessions.valid(sid, operator_auth.LINK_SESSION)


def test_a_failing_stat_takes_the_ordinary_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _root(tmp_path)
    sessions = _sessions(root)
    sid = sessions.create(operator_auth.LINK_SESSION)
    assert sessions.valid(sid, operator_auth.LINK_SESSION)
    real_lstat, real_read_private = os.lstat, operator_auth._read_private
    ordinary: list[str] = []

    def lstat(path, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == operator_auth.SESSIONS_FILE:
            raise OSError(errno.EIO, "injected")
        return real_lstat(path, *args, **kwargs)

    def read_private(*args, **kwargs):
        ordinary.append(args[1])
        return real_read_private(*args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(operator_auth, "_read_private", read_private)
    assert sessions.valid(sid, operator_auth.LINK_SESSION)
    assert ordinary == [operator_auth.SESSIONS_FILE]
    sessions.end(sid)  # The change is still seen on the same path.
    assert not sessions.valid(sid, operator_auth.LINK_SESSION)


def test_a_password_change_is_seen_by_the_next_check_and_ends_old_sessions(tmp_path: Path) -> None:
    root = _root(tmp_path)
    operator_auth.set_password(root, "admin", "first password")
    cache = operator_auth.PasswordCache(root)
    sessions = _sessions(root)
    first = cache.get()
    assert first is not None and cache.get() == first
    sid = sessions.create(first.hash)
    assert sessions.valid(sid, first.hash)

    operator_auth.set_password(root, "admin", "other password")  # As the CLI does, in another process.

    second = cache.get()
    assert second is not None and second.hash != first.hash
    assert not sessions.valid(sid, first.hash) and not sessions.valid(sid, second.hash)
    operator_auth.clear_password(root)
    assert cache.get() is None


@pytest.mark.parametrize("how", ["in_place", "replace"])
def test_a_same_size_password_rewrite_is_seen_at_once(tmp_path: Path, how: str) -> None:
    root = _root(tmp_path)
    operator_auth.set_password(root, "admin", "first password")
    cache = operator_auth.PasswordCache(root)
    first = cache.get()
    path = root / operator_auth.PASSWORD_FILE
    other = path.read_bytes().replace(b'"admin"', b'"bdmin"')
    assert len(other) == len(path.read_bytes())
    before = os.stat(path).st_mtime_ns
    if how == "in_place":
        with open(path, "r+b") as handle:
            handle.write(other)
    else:
        temporary = root / ".pw.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, other)
        os.close(fd)
        os.replace(temporary, path)
    os.utime(path, ns=(before, before))
    second = cache.get()
    assert first is not None and second is not None and (first.user, second.user) == ("admin", "bdmin")


def test_a_password_record_that_does_not_parse_is_never_kept(tmp_path: Path) -> None:
    root = _root(tmp_path)
    operator_auth.set_password(root, "admin", "first password")
    cache = operator_auth.PasswordCache(root)
    good = (root / operator_auth.PASSWORD_FILE).read_bytes()
    assert cache.get() is not None
    with open(root / operator_auth.PASSWORD_FILE, "r+b") as handle:
        handle.write(b"x" * len(good))
    with pytest.raises(operator_auth.OperatorTokenError):
        cache.get()
    with pytest.raises(operator_auth.OperatorTokenError):
        cache.get()


def _state(port: int) -> dict:
    return {"pid": os.getpid(), "start_time": "t", "port": port, "instance": "i"}


def test_a_proxy_state_change_is_visible_on_the_next_poll_and_a_missing_file_is_none(tmp_path: Path) -> None:
    proxy = control.ProxyControl(tmp_path, "", enabled=False)
    assert proxy._state() is None
    (tmp_path / STATE_FILE).parent.mkdir(parents=True)
    control.write_json(tmp_path / STATE_FILE, _state(41001))
    assert proxy._state()["port"] == 41001 and proxy._state()["port"] == 41001
    control.write_json(tmp_path / STATE_FILE, _state(41002))  # Same size, atomically replaced.
    assert proxy._state()["port"] == 41002
    (tmp_path / STATE_FILE).write_text("{not json")
    assert proxy._state() is None
    (tmp_path / STATE_FILE).unlink()
    assert proxy._state() is None


def test_the_state_the_caller_gets_is_a_copy(tmp_path: Path) -> None:
    proxy = control.ProxyControl(tmp_path, "", enabled=False)
    (tmp_path / STATE_FILE).parent.mkdir(parents=True)
    control.write_json(tmp_path / STATE_FILE, _state(41001))
    proxy._state()["port"] = 1
    assert proxy._state()["port"] == 41001


class _Opens:
    """Counts every open() of the three polled files, by name, however it is made."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.names: list[str] = []
        watched = {operator_auth.SESSIONS_FILE, operator_auth.PASSWORD_FILE, "proxy.json"}
        real_os_open, real_read_json = os.open, control.read_json

        def os_open(path, *args, **kwargs):
            if os.path.basename(os.fspath(path)) in watched:
                self.names.append(os.path.basename(os.fspath(path)))
            return real_os_open(path, *args, **kwargs)

        def read_json(path):
            if os.path.basename(os.fspath(path)) in watched:
                self.names.append(os.path.basename(os.fspath(path)))
            return real_read_json(path)

        monkeypatch.setattr(os, "open", os_open)
        monkeypatch.setattr(control, "read_json", read_json)


def test_an_unchanged_poll_opens_none_of_the_three_files_after_the_first(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        root = _root(tmp_path)
        operator_auth.ensure_token(root)
        (root / "index.html").write_text("<html></html>")
        server = AgentHTTPServer(port=0, operator_token=TOKEN, static_dir=root, runtime_root=root,
                                 web_adapter=SimpleNamespace(), task_router=SimpleNamespace(),
                                 supervisor=SimpleNamespace())
        operator_auth.set_password(root, "admin", "first password")
        record = server._password_record()
        sid = server._sessions.create(record.hash)  # A password session: both files are consulted per check.
        proxy = control.ProxyControl(root, "", enabled=False)
        (root / STATE_FILE).parent.mkdir(parents=True)
        control.write_json(root / STATE_FILE, _state(41001))

        opens = _Opens(monkeypatch)
        assert await asyncio.to_thread(server._has_session_blocking, sid)
        assert proxy._state() is not None
        first = len(opens.names)
        assert first >= 1
        for _ in range(20):
            assert await asyncio.to_thread(server._has_session_blocking, sid)
            assert proxy._state()["port"] == 41001
        assert len(opens.names) == first, opens.names[first:]

        # The revocation and the password change are still seen by the very next check.
        await asyncio.to_thread(server._sessions.end, sid, record.hash)
        assert not await asyncio.to_thread(server._has_session_blocking, sid)
        sid = server._sessions.create(record.hash)
        assert await asyncio.to_thread(server._has_session_blocking, sid)
        await asyncio.to_thread(operator_auth.set_password, root, "admin", "other password")
        assert not await asyncio.to_thread(server._has_session_blocking, sid)

    asyncio.run(run())


def test_held_file_reports_missing_and_refuses_what_is_not_a_small_regular_file(tmp_path: Path) -> None:
    from looper.agents.held_file import Unusable

    path = tmp_path / "f"
    held = HeldFile(path, limit=8)
    assert held.read() is None
    path.write_bytes(b"12345678")
    assert held.read() == b"12345678"
    path.write_bytes(b"123456789")
    with pytest.raises(Unusable):
        held.read()
    path.unlink()
    path.mkdir()
    with pytest.raises(Unusable):
        held.read()


def _open_fds() -> int:
    return len(os.listdir("/dev/fd"))


def test_close_releases_the_descriptor_and_a_later_read_opens_again(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"abc")
    held = HeldFile(path, limit=8)
    before = _open_fds()
    assert held.read() == b"abc"
    assert _open_fds() == before + 1
    held.close()
    assert _open_fds() == before
    assert held.read() == b"abc"
    held.close()
    assert _open_fds() == before


def test_a_throwaway_held_file_does_not_pin_a_descriptor_once_dropped(tmp_path: Path) -> None:
    path = tmp_path / "f"
    path.write_bytes(b"abc")
    before = _open_fds()
    for _ in range(20):
        assert HeldFile(path, limit=8).read() == b"abc"
    assert _open_fds() == before


def test_repeated_gateway_checks_without_an_installed_controller_do_not_grow_the_fd_count(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from looper.agents import self_check
    from looper.db import system_settings

    root = _root(tmp_path)
    (root / STATE_FILE).parent.mkdir(parents=True)
    (root / STATE_FILE).write_text(json.dumps(_state(4242)))
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(return_value={"gateway.enabled": "true"}))
    monkeypatch.setattr(self_check, "_translated_profile_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(control, "_control", None)

    async def run() -> None:
        await self_check.gateway_check(runtime_root=root)  # warm imports and caches
        before = _open_fds()
        for _ in range(200):
            await self_check.gateway_check(runtime_root=root)
        assert _open_fds() == before

    asyncio.run(run())


def test_a_held_read_refuses_a_runtime_root_that_became_group_writable(tmp_path: Path) -> None:
    root = _root(tmp_path)
    sessions = _sessions(root)
    sid = sessions.create(operator_auth.LINK_SESSION)
    assert sessions.valid(sid, operator_auth.LINK_SESSION)  # warm: the descriptor is held now
    os.chmod(root, 0o770)
    try:
        assert not operator_auth._root_trusted(root)
        assert not sessions.valid(sid, operator_auth.LINK_SESSION)
    finally:
        os.chmod(root, 0o700)
    assert sessions.valid(sid, operator_auth.LINK_SESSION)
