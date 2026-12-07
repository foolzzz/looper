"""Real ``looper serve`` subprocesses classify the start-up database failure: a closed port stays up degraded,
while wrong credentials, a missing database and a malformed DSN exit with the same message as a cold failed
start. The database-backed cases need the disposable PostgreSQL; the closed-port and DSN cases need no server."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

from looper import ops_config
from tests.db_support import DSN

REPO_ROOT = Path(__file__).resolve().parents[1]
_MAIN = "import sys; from looper.cli import main; sys.exit(main(sys.argv[1:]))"
needs_db = pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _serve_to_completion(tmp_path: Path, database_url: str) -> subprocess.CompletedProcess[str]:
    root = tmp_path / "root"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = root / ops_config.FILE
    config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    port = _free_port()
    config.write_text(
        f'[database]\nurl = "{database_url}"\n[server]\nhost = "127.0.0.1"\nport = {port}\n')
    config.chmod(0o600)
    return subprocess.run(
        [sys.executable, "-c", _MAIN, "serve", "--runtime-root", str(root), "--config", str(config)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)


def _post(port: int, path: str) -> tuple[int, dict]:
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"{}",
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _listening(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


@needs_db
def test_a_wrong_password_exits_instead_of_degrading(tmp_path: Path) -> None:
    from urllib.parse import urlsplit

    parts = urlsplit(DSN)
    url = f"postgresql://postgres:definitely-wrong@{parts.hostname}:{parts.port}/postgres"
    result = _serve_to_completion(tmp_path, url)
    output = result.stdout + result.stderr

    assert result.returncode == 1
    expected = ("fail  PostgreSQL  cannot connect to "
                f"postgresql://postgres:***@{parts.hostname}:{parts.port}/postgres "
                '(InvalidPasswordError: password authentication failed for user "postgres")')
    assert expected in output
    assert "Traceback" not in output and "degraded: database unreachable" not in output
    assert "definitely-wrong" not in output


@needs_db
def test_a_missing_database_exits_instead_of_degrading(tmp_path: Path) -> None:
    from urllib.parse import urlsplit, urlunsplit

    database = "no_such_db_" + uuid.uuid4().hex[:12]
    parts = urlsplit(DSN)
    url = urlunsplit(parts._replace(path=f"/{database}"))
    result = _serve_to_completion(tmp_path, url)
    output = result.stdout + result.stderr

    assert result.returncode == 1
    expected = ("fail  PostgreSQL  cannot connect to "
                f"postgresql://postgres:***@{parts.hostname}:{parts.port}/{database} "
                f'(InvalidCatalogNameError: database "{database}" does not exist)')
    assert expected in output
    assert "Traceback" not in output and "degraded: database unreachable" not in output
    # The old fix text is still printed: the operator gets the same cold-start guidance.
    assert "docker run" in output


def test_a_closed_port_stays_up_degraded_and_logs_the_redacted_cause(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = root / ops_config.FILE
    config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    http_port, db_port = _free_port(), _closed_port()
    config.write_text(
        f'[database]\nurl = "postgresql://looper:s3cret-pw@127.0.0.1:{db_port}/loopx"\n'
        f'[server]\nhost = "127.0.0.1"\nport = {http_port}\n')
    config.chmod(0o600)
    log_path = tmp_path / "serve.log"
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-c", _MAIN, "serve", "--runtime-root", str(root), "--config", str(config)],
            cwd=REPO_ROOT, stdout=log, stderr=subprocess.STDOUT, text=True)
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise AssertionError("serve exited instead of degrading:\n" + log_path.read_text())
                if _listening(http_port):
                    break
                time.sleep(0.1)
            else:
                proc.terminate()
                raise AssertionError("the degraded listener never came up")

            status, body = _post(http_port, "/api/v1/system/health")
            assert status == 200 and body["state"] == "degraded" and body["reason"] == "database_unreachable"
            output = log_path.read_text()
            assert "degraded: database unreachable since" in output
            assert ("degraded: first connection failure: ConnectionRefusedError: connection refused"
                    in output)
            assert "s3cret-pw" not in output and f"127.0.0.1:{db_port}" not in output
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate(timeout=10)
    assert proc.returncode == 0, log_path.read_text()
