"""Dashboard static bytes come from a stat-keyed cache; the blocking file open never runs on the event loop.

The first open() after the filesystem has been idle can stall for hundreds of milliseconds on this host,
so a cache miss reads in a worker thread and a cache hit performs no open() at all.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import http_server
from looper.agents.http_server import AgentHTTPServer


@asynccontextmanager
async def _serving(static: Path, runtime: Path) -> AsyncIterator[AgentHTTPServer]:
    server = AgentHTTPServer(
        port=0, static_dir=static, runtime_root=runtime,
        web_adapter=SimpleNamespace(), task_router=SimpleNamespace(), supervisor=SimpleNamespace(),
    )
    await server.start()
    try:
        assert server._port != 8767
        yield server
    finally:
        await server.stop()


async def _raw_get(port: int, target: str) -> bytes:
    # Write the request target verbatim, like the path-traversal tests do.
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        await writer.drain()
        return await asyncio.wait_for(reader.read(), timeout=5)
    finally:
        writer.close()
        await writer.wait_closed()


def _split(raw: bytes) -> tuple[bytes, bytes]:
    head, separator, body = raw.partition(b"\r\n\r\n")
    assert separator
    return head, body


class _ReadBytesRecorder:
    """Counts Path.read_bytes calls and records which thread each one ran on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, int]] = []
        real_read_bytes = Path.read_bytes

        def read_bytes(self: Path) -> bytes:
            self.calls.append((str(self), threading.get_ident()))
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", read_bytes)

    @property
    def count(self) -> int:
        return len(self.calls)

    @property
    def threads(self) -> list[int]:
        return [thread for _path, thread in self.calls]


def test_cached_hit_does_not_open_the_file_and_is_byte_identical(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    asset = static / "assets" / "app.js"
    asset.write_bytes(b"console.log('dashboard');")
    reads = _ReadBytesRecorder(monkeypatch)

    async def run() -> None:
        async with _serving(static, tmp_path / "runtime") as server:
            first = await _raw_get(server._port, "/assets/app.js")
            second = await _raw_get(server._port, "/assets/app.js")
            assert second == first
            head, body = _split(second)
            assert body == b"console.log('dashboard');"
            assert b"Cache-Control: public, max-age=3600" in head
        assert reads.count == 1

    asyncio.run(run())


def test_changed_mtime_re_reads_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    static = tmp_path / "static"
    static.mkdir()
    asset = static / "app.js"
    asset.write_bytes(b"v1")
    reads = _ReadBytesRecorder(monkeypatch)

    async def run() -> None:
        async with _serving(static, tmp_path / "runtime") as server:
            _head, first_body = _split(await _raw_get(server._port, "/app.js"))
            assert first_body == b"v1"
            # Same size, different content and mtime: the stat key must invalidate the cached bytes.
            asset.write_bytes(b"v2")
            stat = os.stat(asset)
            os.utime(asset, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000))
            _head, second_body = _split(await _raw_get(server._port, "/app.js"))
            assert second_body == b"v2"
        assert reads.count == 2

    asyncio.run(run())


def test_changed_size_re_reads_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    static = tmp_path / "static"
    static.mkdir()
    asset = static / "app.js"
    asset.write_bytes(b"v1")
    reads = _ReadBytesRecorder(monkeypatch)

    async def run() -> None:
        async with _serving(static, tmp_path / "runtime") as server:
            assert _split(await _raw_get(server._port, "/app.js"))[1] == b"v1"
            asset.write_bytes(b"v2-but-longer")
            raw = await _raw_get(server._port, "/app.js")
            head, body = _split(raw)
            assert body == b"v2-but-longer"
            assert f"Content-Length: {len(b'v2-but-longer')}".encode() in head
        assert reads.count == 2

    asyncio.run(run())


def test_file_read_runs_off_the_event_loop_thread(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    static = tmp_path / "static"
    static.mkdir()
    (static / "app.js").write_bytes(b"console.log('dashboard');")
    reads = _ReadBytesRecorder(monkeypatch)

    async def run() -> None:
        loop_thread = threading.get_ident()
        async with _serving(static, tmp_path / "runtime") as server:
            head, body = _split(await _raw_get(server._port, "/app.js"))
            assert body == b"console.log('dashboard');"
            assert b"200 OK" in head
        assert reads.count == 1
        assert reads.threads
        assert all(thread != loop_thread for thread in reads.threads)

    asyncio.run(run())


def test_missing_file_still_answers_not_found_without_reading(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    static = tmp_path / "static"
    static.mkdir()  # no index.html: the SPA fallback cannot rescue an unknown path
    reads = _ReadBytesRecorder(monkeypatch)

    async def run() -> None:
        async with _serving(static, tmp_path / "runtime") as server:
            raw = await _raw_get(server._port, "/no-such-file.js")
            head, body = _split(raw)
            assert b"404 Not Found" in head
            assert json.loads(body) == {"error": "not found"}
        assert reads.count == 0

    asyncio.run(run())


def test_static_cache_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    static = tmp_path / "static"
    static.mkdir()
    limit = http_server._STATIC_CACHE_MAX_ENTRIES
    for index in range(limit + 5):
        (static / f"asset-{index}.js").write_bytes(f"payload {index}".encode())

    async def run() -> None:
        async with _serving(static, tmp_path / "runtime") as server:
            for index in range(limit + 5):
                head, body = _split(await _raw_get(server._port, f"/asset-{index}.js"))
                assert b"200 OK" in head
                assert body == f"payload {index}".encode()
            assert len(server._static_cache) <= limit
            # Eviction must not corrupt surviving entries.
            head, body = _split(await _raw_get(server._port, f"/asset-{limit + 4}.js"))
            assert body == f"payload {limit + 4}".encode()

    asyncio.run(run())
