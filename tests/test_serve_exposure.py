"""``looper serve`` decides who may start before it connects to anything or listens (no database needed: the
database in these ops files does not exist, and a start that gets past the decision fails there)."""

from __future__ import annotations

import socket
import subprocess
import sys
from pathlib import Path

import pytest

from looper import ops_config
from looper.agents import exposure, operator_auth, self_check, serve

REPO_ROOT = Path(__file__).resolve().parents[1]
_MAIN = "import sys; from looper.cli import main; sys.exit(main(sys.argv[1:]))"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _serve(tmp_path: Path, host: str, *, public_url: str = "") -> tuple[subprocess.CompletedProcess[str], int]:
    root = tmp_path / "root"
    root.mkdir(mode=0o700, exist_ok=True)
    config = root / ops_config.FILE
    config.parent.mkdir(mode=0o700, exist_ok=True)
    port = _free_port()
    text = f'[database]\nurl = "postgresql://nobody:x@127.0.0.1:1/none"\n[server]\nhost = "{host}"\nport = {port}\n'
    if public_url:
        text += f'public_url = "{public_url}"\n'
    config.write_text(text)
    config.chmod(0o600)
    result = subprocess.run(
        [sys.executable, "-c", _MAIN, "serve", "--runtime-root", str(root), "--config", str(config)],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
    return result, port


def _listening(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _existing_install(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    operator_auth.ensure_token(root)
    return root


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.7"])
def test_an_exposed_bind_without_a_password_refuses_before_anything_else(tmp_path: Path, host: str) -> None:
    root = _existing_install(tmp_path)
    token = (root / operator_auth.TOKEN_FILE).read_bytes()
    result, port = _serve(tmp_path, host)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert f'host = "{host}" accepts connections from other machines' in output
    assert "looper auth set-password --generate" in output and "Nothing was started." in output
    assert not _listening(port)
    # Refused before the database check and before the token step: neither ran.
    assert "PostgreSQL" not in output and "database" not in output.lower().replace("dashboard password", "")
    assert (root / operator_auth.TOKEN_FILE).read_bytes() == token
    assert not (root / operator_auth.PASSWORD_FILE).exists() and not (root / operator_auth.CREDENTIALS_FILE).exists()


def test_a_password_the_server_cannot_use_counts_as_none(tmp_path: Path) -> None:
    root = _existing_install(tmp_path)
    operator_auth.set_password(root, "admin", "a long private password")
    (root / operator_auth.PASSWORD_FILE).chmod(0o644)
    result, _ = _serve(tmp_path, "0.0.0.0")
    assert result.returncode != 0
    assert "no usable dashboard password" in result.stdout + result.stderr and "0600" in result.stdout + result.stderr


def test_loopback_without_a_password_starts_and_says_so_once(tmp_path: Path) -> None:
    root = _existing_install(tmp_path)
    first, _ = _serve(tmp_path, "127.0.0.1")
    second, _ = _serve(tmp_path, "127.0.0.1")
    # Both get past the decision and stop at the missing database.
    for result in (first, second):
        assert "PostgreSQL" in result.stdout + result.stderr or "database" in (result.stdout + result.stderr).lower()
    assert (first.stdout + first.stderr).count(exposure.NOTICE) == 1
    assert exposure.NOTICE not in second.stdout + second.stderr
    assert (root / operator_auth.NOTICE_FILE).exists()
    assert not (root / operator_auth.PASSWORD_FILE).exists()


def test_a_new_root_generates_a_sign_in_that_no_log_or_output_shows(tmp_path: Path) -> None:
    result, _ = _serve(tmp_path, "127.0.0.1")
    root = tmp_path / "root"
    output = result.stdout + result.stderr
    credentials = operator_auth.read_credentials(root)
    assert credentials is not None
    assert credentials.user not in output and credentials.password not in output
    assert "generated a dashboard sign-in in" in output and "looper auth show-password" in output
    assert exposure.NOTICE not in output  # a password exists: nothing to say
    # And a second start reads the same one.
    again, _ = _serve(tmp_path, "127.0.0.1")
    assert operator_auth.read_credentials(root) == credentials
    assert "generated a dashboard sign-in" not in again.stdout + again.stderr


def test_a_new_root_that_listens_beyond_this_machine_gets_a_password_and_a_warning(tmp_path: Path) -> None:
    first, _ = _serve(tmp_path, "0.0.0.0")
    second, _ = _serve(tmp_path, "0.0.0.0")
    root = tmp_path / "root"
    assert operator_auth.read_credentials(root) is not None
    for result in (first, second):  # every start warns, with or without a database
        assert "serves plain http to other machines" in result.stdout + result.stderr


def test_https_in_front_silences_the_warning(tmp_path: Path) -> None:
    result, _ = _serve(tmp_path, "0.0.0.0", public_url="https://looper.example.com")
    assert "serves plain http" not in result.stdout + result.stderr


def test_the_exposure_self_check_exists_only_when_there_is_something_to_say(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = lambda: [check.id for group in serve._pending_advisory_checks() for check in group]  # noqa: E731
    monkeypatch.setattr(serve, "_exposure_check", None)
    assert "exposure" not in ids()
    root = _existing_install(tmp_path)
    ops = ops_config.OpsConfig(runtime_root=root, path=root / ops_config.FILE, host="0.0.0.0")
    # An exposed bind that has a password still warns on every start, as a self-check line.
    operator_auth.set_password(root, "admin", "a long private password")
    serve._exposure_gate(ops)
    assert isinstance(serve._exposure_check, self_check.Check) and serve._exposure_check.id == "exposure"
    assert "exposure" in ids()
    ops = ops_config.OpsConfig(runtime_root=root, path=root / ops_config.FILE)
    serve._exposure_gate(ops)
    assert serve._exposure_check is None and "exposure" not in ids()


def test_the_loopback_notice_is_logged_once_across_starts_and_leaves_no_self_check_line(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """The start that takes the marker logs the notice; no later start logs it, in the log line or through
    ``self_check.log_problems`` (which logs every WARN check, including its detail)."""
    root = _existing_install(tmp_path)
    ops = ops_config.OpsConfig(runtime_root=root, path=root / ops_config.FILE)
    for _ in range(3):
        monkeypatch.setattr(serve, "_exposure_check", None)
        serve._exposure_gate(ops)
        assert serve._exposure_check is None  # the probe that run_checks would hand to log_problems
        assert "exposure" not in [c.id for group in serve._pending_advisory_checks() for c in group]
        self_check.log_problems([serve._exposure_check] if serve._exposure_check else [])
    assert "SELF-CHECK" not in caplog.text
    assert caplog.text.count(exposure.NOTICE) == 1
