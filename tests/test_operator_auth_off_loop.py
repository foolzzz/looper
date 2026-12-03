"""The operator sign-in checks read files on every request; none of those reads may run on the event-loop thread."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import operator_auth
from looper.agents.http_server import AgentHTTPServer
from looper.agents.loop_watch import LoopWatch


@asynccontextmanager
async def _serving(root: Path) -> AsyncIterator[AgentHTTPServer]:
    token = operator_auth.ensure_token(root)
    (root / "index.html").write_text("<html>dashboard</html>")
    server = AgentHTTPServer(port=0, operator_token=token, static_dir=root, runtime_root=root,
                             web_adapter=SimpleNamespace(), task_router=SimpleNamespace(),
                             supervisor=SimpleNamespace())
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


def _get(url: str, headers: dict[str, str] | None = None) -> tuple[int, str, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, headers=headers or {}), timeout=10) as response:
            return response.status, response.headers.get("Set-Cookie", ""), response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("Set-Cookie", ""), error.read().decode()


class _Reads:
    """Records the thread of every credential-file touch the request path makes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, delay: float = 0.0) -> None:
        self.loop_thread: int | None = None
        self.on_loop: list[str] = []
        self.seen: set[str] = set()
        self._delay = delay
        real_open_root, real_read_private = operator_auth._open_root, operator_auth._read_private
        real_stat, real_read_token = os.stat, operator_auth.read_token

        def note(what: str) -> None:
            self.seen.add(what)
            if threading.get_ident() == self.loop_thread:
                self.on_loop.append(what)
            elif delay:
                time.sleep(delay)

        def open_root(*args, **kwargs):
            note("_open_root")
            return real_open_root(*args, **kwargs)

        def read_private(*args, **kwargs):
            note("_read_private")
            return real_read_private(*args, **kwargs)

        def stat(path, *args, **kwargs):
            if os.path.basename(os.fspath(path)) == operator_auth.PASSWORD_FILE:
                note("password stat")
            return real_stat(path, *args, **kwargs)

        def read_token(*args, **kwargs):
            note("read_token")
            return real_read_token(*args, **kwargs)

        monkeypatch.setattr(operator_auth, "_open_root", open_root)
        monkeypatch.setattr(operator_auth, "_read_private", read_private)
        monkeypatch.setattr(operator_auth, "read_token", read_token)
        monkeypatch.setattr("looper.agents.http_server.os.stat", stat)


def test_sign_in_checks_never_read_files_on_the_loop_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with _serving(tmp_path) as server:
            reads = _Reads(monkeypatch)
            reads.loop_thread = threading.get_ident()
            base = f"http://127.0.0.1:{server._port}"
            cookie_name = f"looper_session_{server._port}"
            await asyncio.to_thread(operator_auth.set_password, tmp_path, "admin", "correct horse battery")
            server._password_key = None

            # A sign-in link check creates a session, which the next requests carry.
            code = server._sign_in_codes.create()
            status, set_cookie, _ = await asyncio.to_thread(_get, f"{base}/login?code={code}")
            assert status == 200 and set_cookie.startswith(f"{cookie_name}=")
            cookie = {"Cookie": set_cookie.split(";", 1)[0]}
            assert (await asyncio.to_thread(_get, f"{base}/", cookie))[0] == 200
            # A signed-in browser is sent on to the dashboard (the client follows the 303).
            assert "dashboard" in (await asyncio.to_thread(_get, f"{base}/login", cookie))[2]
            # The v1 gate, the status flag and the evidence route ask the same two questions.
            headers = {"cookie": cookie["Cookie"], "host": f"127.0.0.1:{server._port}"}
            assert await server._is_operator(headers) and await server._has_session(headers)
            assert await server._client_principal(headers, "127.0.0.1") is not None

            # A cookie nobody issued falls through to the password record; the login page reads it as well.
            stale = {"Cookie": f"{cookie_name}=not-a-session"}
            assert "<html>dashboard</html>" not in (await asyncio.to_thread(_get, f"{base}/", stale))[2]
            assert (await asyncio.to_thread(_get, f"{base}/login"))[0] == 200
            # A memory credential is checked against the token file.
            token = {"Authorization": "Bearer lmr_unrelated"}
            assert (await asyncio.to_thread(_get, f"{base}/api/v1/manager_retrieval/search", token))[0] in (401, 403)

            assert reads.seen >= {"_open_root", "_read_private", "password stat", "read_token"}
            assert reads.on_loop == []

    asyncio.run(run())


def test_a_slow_filesystem_does_not_block_the_loop_and_the_request_completes(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)

    async def run() -> None:
        async with _serving(tmp_path) as server:
            reads = _Reads(monkeypatch, delay=1.5)
            reads.loop_thread = threading.get_ident()
            watch = LoopWatch()
            watch.start()
            try:
                code = server._sign_in_codes.create()
                status, set_cookie, _ = await asyncio.to_thread(
                    _get, f"http://127.0.0.1:{server._port}/login?code={code}")
                assert status == 200
                status, _, body = await asyncio.to_thread(
                    _get, f"http://127.0.0.1:{server._port}/", {"Cookie": set_cookie.split(";", 1)[0]})
                assert status == 200 and "dashboard" in body
                assert watch.take_summary().loop_stalls == 0
            finally:
                await watch.stop()
            assert "_read_private" in reads.seen and reads.on_loop == []

    asyncio.run(run())
    assert not [r for r in caplog.records if "event loop was blocked" in r.message]
