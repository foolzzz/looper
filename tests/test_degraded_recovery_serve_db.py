"""A real isolated serve stays up degraded against a missing database and finishes its start-up, with no restart,
once the database is created. Disposable PostgreSQL only; no model calls (the test runner is a fake)."""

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


def _admin_connection():
    import asyncpg

    return asyncpg.connect(DSN, timeout=10, command_timeout=30)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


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
    import asyncpg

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

    # The named database does not exist yet: the start-up database check cannot connect.
    asyncio.run(sql(f"DROP DATABASE IF EXISTS {_quote(database)} WITH (FORCE)"))
    try:
        from evals.prompt_regression.runner import free_port

        port = free_port()
        assert port != 8767
        ops = ops_config.OpsConfig(runtime_root=runtime, path=runtime / ops_config.FILE,
                                   database_url=target_url, host="127.0.0.1", port=port,
                                   operator_notes_root=str(home / "notes"))
        ops_config.write_private(ops.path, ops_config.render(ops))

        # The serve subprocess may only talk to the disposable PostgreSQL; its custom password travels by env.
        if parts.password and parts.password != "postgres":
            monkeypatch.setenv("PYTEST_LOOPER_DISPOSABLE_PG_PASSWORD", parts.password)
        guard = ROOT / "tests/runtime_root_guard"
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home),
               "PYTHONPATH": os.pathsep.join((str(guard), str(ROOT))), "PYTHONUNBUFFERED": "1",
               **{key: value for key, value in os.environ.items() if key.startswith("PYTEST_LOOPER_")}}
        with log_path.open("w", encoding="utf-8") as log:
            process = subprocess.Popen(
                [sys.executable, "-u", str(ROOT / "tests/runner_support.py"), str(port), str(runtime), str(work_dir)],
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

                # The database comes back: the same process finishes its start-up on the same listener.
                asyncio.run(sql(f"CREATE DATABASE {_quote(database)}"))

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
        assert "degraded: database unreachable since" in output
        assert "recovered after" in output
        # One WARNING per state change; the ten-minute summary throttle means no per-retry line in this short episode.
        assert "database still unreachable" not in output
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
