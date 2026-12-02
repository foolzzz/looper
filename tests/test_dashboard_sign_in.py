"""``looper dashboard``: signs this machine's browser in with a one-time link from the running server."""

from __future__ import annotations

import asyncio
import stat
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper import child_env, cli
from looper.agents import dashboard_commands, operator_auth
from looper.agents.http_server import AgentHTTPServer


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


def _get(url: str, cookie: str = "") -> tuple[int, str, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"Cookie": cookie} if cookie else {})
    try:
        with opener.open(request, timeout=5) as response:
            return response.status, response.headers.get("Set-Cookie", ""), response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("Set-Cookie", ""), error.read().decode()


def test_print_gives_a_link_that_signs_in(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def run() -> None:
        async with _serving(tmp_path) as server:
            def never(url: str) -> bool:
                raise AssertionError("--print opens no browser")

            code = await asyncio.to_thread(dashboard_commands.run, tmp_path, show=True, open_browser=never)
            out = capsys.readouterr().out.strip()
            assert code == 0 and out.startswith(f"http://127.0.0.1:{server._port}/login?code=")
            token = operator_auth.read_token(tmp_path)
            assert token not in out
            status, cookie, _ = await asyncio.to_thread(_get, out)
            assert status == 200 and cookie.startswith(f"looper_session_{server._port}=") and token not in cookie
            status, _, body = await asyncio.to_thread(
                _get, f"http://127.0.0.1:{server._port}/", cookie.split(";", 1)[0])
            assert status == 200 and "<html>dashboard</html>" in body

    asyncio.run(run())


def test_the_browser_gets_a_private_file_and_no_code_on_its_command_line(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def run() -> None:
        async with _serving(tmp_path) as server:
            opened: list[str] = []
            code = await asyncio.to_thread(dashboard_commands.run, tmp_path, show=False,
                                           open_browser=lambda url: opened.append(url) or True)
            output = "".join(capsys.readouterr())
            page = tmp_path / dashboard_commands.PAGE_FILE
            assert code == 0 and opened == [page.as_uri()]
            assert stat.S_IMODE(page.stat().st_mode) == 0o600
            body = page.read_text()
            assert f"http://127.0.0.1:{server._port}/login?code=" in body
            assert operator_auth.read_token(tmp_path) not in body
            assert "code=" not in output and "code=" not in opened[0]

    asyncio.run(run())


def test_no_browser_says_how_to_get_the_link(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def run() -> None:
        async with _serving(tmp_path):
            code = await asyncio.to_thread(dashboard_commands.run, tmp_path, show=False,
                                           open_browser=lambda url: False)
            assert code == 1 and "looper dashboard --print" in capsys.readouterr().err

    asyncio.run(run())


def test_a_server_that_is_not_running_gets_no_request(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with _serving(tmp_path):
            pass

    asyncio.run(run())  # It leaves its address record behind.
    monkeypatch.setattr(dashboard_commands, "_request_link", lambda *args: pytest.fail("the token left the CLI"))
    assert dashboard_commands.run(tmp_path, show=True) == 1
    assert "stale" in capsys.readouterr().err


def test_a_refused_token_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def run() -> None:
        async with _serving(tmp_path) as server:
            server._operator_token = "operator_" + "z" * 32
            assert await asyncio.to_thread(dashboard_commands.run, tmp_path, show=True) == 1
            captured = capsys.readouterr()
            assert "401" in captured.err and captured.out == ""

    asyncio.run(run())


def test_the_token_file_must_be_private(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        async with _serving(tmp_path):
            operator_auth.token_path(tmp_path).chmod(0o644)
            monkeypatch.setattr(dashboard_commands, "_request_link", lambda *args: pytest.fail("sent"))
            assert await asyncio.to_thread(dashboard_commands.run, tmp_path, show=True) == 1
            assert "0600" in capsys.readouterr().err

    asyncio.run(run())


def test_the_command_is_dispatched_with_the_runtime_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(child_env.TASK_MANAGER_ENV, raising=False)
    monkeypatch.delenv(child_env.AGENT_RUN_ENV, raising=False)
    calls: list[tuple] = []
    monkeypatch.setattr(dashboard_commands, "run", lambda root, *, show: calls.append((root, show)) or 0)
    assert cli.main(["dashboard", "--runtime-root", str(tmp_path)]) == 0
    assert cli.main(["dashboard", "--print", "--runtime-root", str(tmp_path)]) == 0
    assert calls == [(tmp_path, False), (tmp_path, True)]


def test_an_agent_run_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                 capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv(child_env.TASK_MANAGER_ENV, raising=False)
    monkeypatch.setenv(child_env.AGENT_RUN_ENV, "1")
    monkeypatch.setattr(dashboard_commands, "run", lambda *args, **kwargs: pytest.fail("dispatched"))
    assert cli.main(["dashboard", "--runtime-root", str(tmp_path)]) != 0
    assert "your own terminal" in capsys.readouterr().err
