"""Tests for KeeperServer zero-gap atomic Unix domain socket publication."""

from __future__ import annotations

import asyncio
import errno
import os
import socket
import stat
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import keeper
from looper.agents.keeper import server as keeper_server
from looper.agents.keeper.server import KeeperServer


@pytest.fixture
def short_run_dir() -> Path:
    with tempfile.TemporaryDirectory(prefix="ks-", dir="/tmp") as directory:
        run_dir = Path(directory)
        run_dir.chmod(0o700)
        yield run_dir


def _dummy_keeper(run_dir: Path) -> SimpleNamespace:
    writes: list[dict] = []

    def write_state(**changes):
        writes.append(changes)

    return SimpleNamespace(run_dir=run_dir, _write_state=write_state, writes=writes)


def test_atomic_socket_publish_sets_mode_0600_and_leaves_no_tmp(short_run_dir: Path) -> None:
    async def scenario() -> None:
        dummy = _dummy_keeper(short_run_dir)
        srv = KeeperServer(dummy)
        await srv.start()
        try:
            sock_path = short_run_dir / keeper.SOCKET
            assert sock_path.exists()
            assert stat.S_ISSOCK(sock_path.stat().st_mode)
            assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600
            assert not list(short_run_dir.glob("*.tmp.*"))
            assert dummy.writes == [{"socket": str(sock_path)}]

            # Confirm a client can immediately connect to the published socket.
            reader, writer = await asyncio.open_unix_connection(str(sock_path))
            writer.close()
            await writer.wait_closed()
        finally:
            await srv.close()

    asyncio.run(scenario())


def test_atomic_socket_replaces_stale_socket_without_gap(short_run_dir: Path) -> None:
    sock_path = short_run_dir / keeper.SOCKET
    # Create a dead/stale socket left behind by a crashed keeper.
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(os.fsencode(sock_path))
    stale.close()
    assert sock_path.exists()

    async def scenario() -> None:
        dummy = _dummy_keeper(short_run_dir)
        srv = KeeperServer(dummy)
        await srv.start()
        try:
            assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600
            assert not list(short_run_dir.glob("*.tmp.*"))
            reader, writer = await asyncio.open_unix_connection(str(sock_path))
            writer.close()
            await writer.wait_closed()
        finally:
            await srv.close()

    asyncio.run(scenario())


def test_atomic_socket_refuses_to_replace_live_keeper_and_cleans_tmp(short_run_dir: Path) -> None:
    async def scenario() -> None:
        live_srv = KeeperServer(_dummy_keeper(short_run_dir))
        await live_srv.start()
        try:
            rival = KeeperServer(_dummy_keeper(short_run_dir))
            with pytest.raises(OSError) as exc_info:
                await rival.start()
            assert exc_info.value.errno == errno.EADDRINUSE
            assert not list(short_run_dir.glob("*.tmp.*"))

            # The original live keeper socket remains intact and connectable.
            reader, writer = await asyncio.open_unix_connection(str(short_run_dir / keeper.SOCKET))
            writer.close()
            await writer.wait_closed()
        finally:
            await live_srv.close()

    asyncio.run(scenario())


def test_atomic_socket_cleans_tmp_on_replace_failure(short_run_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_replace(_src, _dst):
        raise OSError(errno.EACCES, "simulated replace failure")

    monkeypatch.setattr(keeper_server.os, "replace", failing_replace)

    async def scenario() -> None:
        srv = KeeperServer(_dummy_keeper(short_run_dir))
        with pytest.raises(OSError, match="simulated replace failure"):
            await srv.start()
        assert not (short_run_dir / keeper.SOCKET).exists()
        assert not list(short_run_dir.glob("*.tmp.*"))

    asyncio.run(scenario())


def test_atomic_socket_rejects_overlong_path(short_run_dir: Path) -> None:
    overlong = short_run_dir / ("a" * keeper.SOCKET_PATH_MAX)
    overlong.mkdir(mode=0o700)

    async def scenario() -> None:
        srv = KeeperServer(_dummy_keeper(overlong))
        with pytest.raises(OSError, match="socket path too long"):
            await srv.start()
        assert not list(overlong.glob("*.tmp.*"))

    asyncio.run(scenario())
