"""A real isolated serve stays up degraded against a closed database port and finishes its start-up, with no
restart, once a TCP relay starts forwarding to the disposable PostgreSQL. Disposable PostgreSQL only; no model
calls (the test runner is a fake)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

from looper import ops_config
from looper.agents import operator_auth
from tests.db_support import DSN

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL")
ROOT = Path(__file__).resolve().parents[1]

# A two-phase TCP relay: nothing is bound until SIGUSR1, so the port is genuinely closed (connection refused)
# while the test waits. The signal then binds and starts forwarding to the disposable PostgreSQL, giving the
# serve process a real closed-port outage that ends without changing its DSN — unlike a missing database, which
# is a configuration error.
_RELAY = r'''
import asyncio
import signal
import sys

listen_port, target_host, target_port = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])


async def pump(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except (ConnectionResetError, BrokenPipeError):
            pass


async def handle(client_reader, client_writer):
    try:
        server_reader, server_writer = await asyncio.open_connection(target_host, target_port)
    except OSError:
        client_writer.close()
        return
    try:
        await asyncio.gather(pump(client_reader, server_writer),
                             pump(server_reader, client_writer))
    finally:
        server_writer.close()
        client_writer.close()


async def main():
    # No socket yet: connecting to the port is refused until SIGUSR1 arms the listener.
    ready = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, ready.set)
    print("relay armed", flush=True)
    await ready.wait()
    server = await asyncio.start_server(handle, "127.0.0.1", listen_port)
    print("relay listening", flush=True)
    await server.serve_forever()


asyncio.run(main())
'''


def _admin_connection():
    import asyncpg

    return asyncpg.connect(DSN, timeout=10, command_timeout=30)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _post(port: int, path: str, token: str | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"{}",
                                     headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _wait_until(check, label: str, timeout: float):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        assert time.monotonic() < deadline, f"timed out waiting for {label}"
        time.sleep(0.2)


def test_serve_recovers_from_the_degraded_start_without_a_restart(tmp_path, monkeypatch):
    parts = urlsplit(DSN)
    database = "looper_eval_" + uuid.uuid4().hex[:12]
    target_url = urlunsplit(parts._replace(path=f"/{database}"))
    runtime, home, work_dir, log_path = (tmp_path / name for name in ("runtime", "home", "work", "serve.log"))
    for directory in (runtime, home, work_dir):
        directory.mkdir(mode=0o700, parents=True)

    async def sql(statement: str) -> None:
        conn = await _admin_connection()
        try:
            await conn.execute(statement)
        finally:
            await conn.close()

    # The target database exists from the start; only the TCP path to the server is closed, so the failure is a
    # genuine connectivity outage rather than a missing-database configuration error.
    asyncio.run(sql(f"DROP DATABASE IF EXISTS {_quote(database)} WITH (FORCE)"))
    asyncio.run(sql(f"CREATE DATABASE {_quote(database)}"))
    relay_port = _free_port()
    relay_script = tmp_path / "pg_relay.py"
    relay_script.write_text(_RELAY)
    relay_log = tmp_path / "relay.log"
    with relay_log.open("w", encoding="utf-8") as relay_output:
        relay = subprocess.Popen(
            [sys.executable, "-u", str(relay_script), str(relay_port),
             parts.hostname or "127.0.0.1", str(parts.port or 5432)],
            cwd=tmp_path, stdout=relay_output, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        _wait_until(lambda: "relay armed" in relay_log.read_text(), "the relay to arm", timeout=10)
        try:
            from evals.prompt_regression.runner import free_port

            port = free_port()
            assert port != 8767
            # The serve DSN points at the relay's closed port; it becomes reachable when the relay starts serving.
            relay_url = urlunsplit(parts._replace(netloc=f"{parts.username}:{parts.password}@127.0.0.1:{relay_port}",
                                                  path=f"/{database}"))
            ops = ops_config.OpsConfig(runtime_root=runtime, path=runtime / ops_config.FILE,
                                       database_url=relay_url, host="127.0.0.1", port=port,
                                       operator_notes_root=str(home / "notes"))
            ops_config.write_private(ops.path, ops_config.render(ops))

            guard = ROOT / "tests/runtime_root_guard"
            env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home),
                   "PYTHONPATH": os.pathsep.join((str(guard), str(ROOT))), "PYTHONUNBUFFERED": "1",
                   **{key: value for key, value in os.environ.items() if key.startswith("PYTEST_LOOPER_")}}
            bootstrap = (
                "import sys; from looper.cli import main; "
                "sys.exit(main(sys.argv[1:]))")
            with log_path.open("w", encoding="utf-8") as log:
                process = subprocess.Popen(
                    [sys.executable, "-u", "-c", bootstrap, "serve", "--skip-backup",
                     "--runtime-root", str(runtime), "--config", str(ops.path)],
                    cwd=work_dir, env=env, stdout=log, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, start_new_session=True)
                try:
                    def degraded_answer():
                        if process.poll() is not None:
                            raise AssertionError(f"serve exited {process.returncode} before degrading:\n"
                                                 + log_path.read_text())
                        try:
                            status, body = _post(port, "/api/v1/system/health")
                        except (OSError, ValueError):
                            return None
                        return body if status == 200 and body.get("state") == "degraded" else None

                    body = _wait_until(degraded_answer, "the degraded liveness answer", timeout=45)
                    assert body["reason"] == "database_unreachable"
                    assert set(body) == {"state", "reason", "since", "attempts", "last_error_class"}
                    assert "postgresql" not in json.dumps(body).lower()

                    # Every database-backed API is a typed 503 while the retry loop runs.
                    status, error = _post(port, "/api/v1/system/status")
                    assert status == 503 and error["error"]["details"]["reason"] == "database_unreachable"

                    output = log_path.read_text()
                    assert "degraded: database unreachable since" in output
                    # The original cause is logged once, redacted to the exception class and a fixed phrase with
                    # no password, host, port or URL.
                    cause_line = "degraded: first connection failure: ConnectionRefusedError: connection refused"
                    assert cause_line in output
                    assert parts.password not in output
                    assert "postgresql://" not in output and f"127.0.0.1:{relay_port}" not in output

                    # The database path opens: the same process finishes its start-up on the same listener.
                    relay.send_signal(signal.SIGUSR1)
                    _wait_until(lambda: "relay listening" in relay_log.read_text(),
                                "the relay to start forwarding", timeout=10)

                    def normal_routing():
                        if process.poll() is not None:
                            raise AssertionError(f"serve exited {process.returncode} during recovery:\n"
                                                 + log_path.read_text())
                        try:
                            status, _ = _post(port, "/api/v1/system/health")
                        except (OSError, ValueError):
                            return None
                        # Degraded liveness was open without a credential; normal liveness requires one again.
                        return True if status == 401 else None

                    _wait_until(normal_routing, "normal liveness routing after recovery", timeout=90)
                    token = operator_auth.read_token(runtime)
                    status, healthy = _wait_until(
                        lambda: _post(port, "/api/v1/system/status", token) if _port_answers(port) else None,
                        "the authenticated status projection", timeout=30)
                    assert status == 200 and healthy["result"]["status"] == "running"

                    # The normal shutdown handlers install a few statements after this log line; let them arm so the
                    # signal runs the graceful path instead of the pre-handler default disposition.
                    _wait_until(lambda: "agent system running" in log_path.read_text(),
                                "the full start-up to finish arming shutdown", timeout=30)
                    time.sleep(1.0)
                    process.send_signal(signal.SIGINT)
                    process.wait(timeout=40)
                finally:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=10)

            assert process.returncode == 0, log_path.read_text()
            output = log_path.read_text()
            assert "recovered after" in output
            # One WARNING per state change; the ten-minute summary throttle means no per-retry line in this short
            # episode, and the redacted cause never leaks the DSN password.
            assert "database still unreachable" not in output
            assert parts.password not in output
        finally:
            if relay.poll() is None:
                os.killpg(relay.pid, signal.SIGTERM)
                relay.wait(timeout=10)
    finally:
        try:
            asyncio.run(sql(f"DROP DATABASE IF EXISTS {_quote(database)} WITH (FORCE)"))
        except (asyncpg.PostgresError, OSError):
            pass


def _port_answers(port: int) -> bool:
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/system/status", data=b"{}",
                                   headers={"Content-Type": "application/json"}, method="POST"),
            timeout=5)
    except urllib.error.HTTPError:
        return True  # an HTTP answer (even 401) means the full server is routing again
    except OSError:
        return False
    return True
