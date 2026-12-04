"""``looper auth set-password --generate`` and ``show-password``."""

from __future__ import annotations

import io
import stat
import sys
from pathlib import Path

import pytest

from looper import cli
from looper.agents import auth_commands, operator_auth


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "root"
    path.mkdir(mode=0o700)
    return path


def test_generate_shows_the_pair_once_on_a_terminal(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _Terminal()
    monkeypatch.setattr(sys, "stdout", out)
    assert auth_commands.generate_password(root) == 0
    credentials = operator_auth.read_credentials(root)
    assert credentials is not None
    assert credentials.user in out.getvalue() and credentials.password in out.getvalue()
    assert str(root / operator_auth.CREDENTIALS_FILE) in out.getvalue()
    record = operator_auth.load_password(root)
    assert record is not None and operator_auth.verify(record, credentials.user, credentials.password)


def test_generate_prints_no_secret_when_output_is_not_a_terminal(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert auth_commands.generate_password(root, "ops") == 0
    credentials = operator_auth.read_credentials(root)
    assert credentials is not None and credentials.user == "ops"
    output = capsys.readouterr()
    assert credentials.password not in output.out + output.err and "show-password" in output.out


def test_generate_rejects_a_bad_user_name_and_changes_nothing(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert auth_commands.generate_password(root, "bad/user") == 1
    assert "user name" in capsys.readouterr().err
    assert not (root / operator_auth.PASSWORD_FILE).exists()


def test_show_password_reads_it_again_until_the_password_is_changed(
        root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    operator_auth.bootstrap(root)
    credentials = operator_auth.read_credentials(root)
    assert auth_commands.show_password(root) == 0
    assert credentials.password in capsys.readouterr().out
    operator_auth.set_password(root, "admin", "a long private password")
    assert auth_commands.show_password(root) == 1
    output = capsys.readouterr()
    assert "not stored" in output.err and "a long private password" not in output.out + output.err


def test_the_files_stay_private(root: Path) -> None:
    auth_commands.generate_password(root)
    for name in (operator_auth.PASSWORD_FILE, operator_auth.CREDENTIALS_FILE):
        assert stat.S_IMODE((root / name).stat().st_mode) == 0o600


def test_the_command_line_wires_both_commands(root: Path, monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["auth", "set-password", "--generate", "--runtime-root", str(root)]) == 0
    assert operator_auth.read_credentials(root) is not None
    capsys.readouterr()
    assert cli.main(["auth", "show-password", "--runtime-root", str(root)]) == 0


@pytest.mark.parametrize("argv", [["auth", "show-password"], ["auth", "set-password", "--generate"]])
def test_agent_runs_are_refused(root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                                argv: list[str]) -> None:
    from looper import child_env

    monkeypatch.setenv(child_env.AGENT_RUN_ENV, "1")
    assert cli.main([*argv, "--runtime-root", str(root)]) == 4
    assert "operator's own" in capsys.readouterr().err
    assert not (root / operator_auth.PASSWORD_FILE).exists()

