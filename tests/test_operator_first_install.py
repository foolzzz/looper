"""The first start of a runtime root generates the dashboard sign-in once; existing roots keep what they have."""

from __future__ import annotations

import json
import re
import stat
import threading
from pathlib import Path

import pytest

from looper.agents import operator_auth


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "root"
    path.mkdir(mode=0o700)
    return path


def test_a_new_root_gets_a_random_user_and_password_and_a_token(root: Path) -> None:
    assert operator_auth.bootstrap(root) is True
    credentials = operator_auth.read_credentials(root)
    assert credentials is not None
    assert re.fullmatch(r"looper-[0-9a-f]{8}", credentials.user)
    assert len(credentials.password) == 24 and re.fullmatch(r"[A-Za-z0-9_-]+", credentials.password)
    record = operator_auth.load_password(root)
    assert record is not None and operator_auth.verify(record, credentials.user, credentials.password)
    assert (root / operator_auth.TOKEN_FILE).exists()
    for name in (operator_auth.PASSWORD_FILE, operator_auth.CREDENTIALS_FILE, operator_auth.TOKEN_FILE):
        assert _mode(root / name) == 0o600
    # The clear text is stored once, in its own file; the hash file never holds it.
    assert credentials.password not in (root / operator_auth.PASSWORD_FILE).read_text()
    assert json.loads((root / operator_auth.CREDENTIALS_FILE).read_text()) == {
        "user": credentials.user, "password": credentials.password}


def test_two_new_roots_do_not_share_a_sign_in(tmp_path: Path) -> None:
    pairs = []
    for name in ("a", "b"):
        path = tmp_path / name
        path.mkdir(mode=0o700)
        operator_auth.bootstrap(path)
        pairs.append(operator_auth.read_credentials(path))
    assert pairs[0] != pairs[1]


def test_a_second_start_does_not_generate_again(root: Path) -> None:
    operator_auth.bootstrap(root)
    before = (root / operator_auth.PASSWORD_FILE).read_bytes(), (root / operator_auth.CREDENTIALS_FILE).read_bytes()
    assert operator_auth.bootstrap(root) is False
    assert before == ((root / operator_auth.PASSWORD_FILE).read_bytes(),
                      (root / operator_auth.CREDENTIALS_FILE).read_bytes())


def test_concurrent_first_starts_generate_exactly_once(root: Path) -> None:
    results: list[bool] = []
    barrier = threading.Barrier(6)

    def start() -> None:
        barrier.wait()
        results.append(operator_auth.bootstrap(root))

    threads = [threading.Thread(target=start) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [False] * 5 + [True]
    credentials = operator_auth.read_credentials(root)
    record = operator_auth.load_password(root)
    assert credentials is not None and record is not None
    assert operator_auth.verify(record, credentials.user, credentials.password)


def test_an_existing_installation_is_never_given_a_password(root: Path) -> None:
    """A root with a token has started before: it keeps working without a password and gets none."""
    operator_auth.ensure_token(root)
    assert operator_auth.bootstrap(root) is False
    assert not (root / operator_auth.PASSWORD_FILE).exists()
    assert not (root / operator_auth.CREDENTIALS_FILE).exists()


def test_a_password_set_before_the_first_start_is_kept(root: Path) -> None:
    operator_auth.set_password(root, "admin", "a long private password")
    before = (root / operator_auth.PASSWORD_FILE).read_bytes()
    assert operator_auth.bootstrap(root) is False
    assert (root / operator_auth.PASSWORD_FILE).read_bytes() == before
    assert not (root / operator_auth.CREDENTIALS_FILE).exists()
    assert (root / operator_auth.TOKEN_FILE).exists()


@pytest.mark.parametrize("change", ["set", "clear"])
def test_changing_the_password_deletes_the_stored_clear_text(root: Path, change: str) -> None:
    operator_auth.bootstrap(root)
    assert (root / operator_auth.CREDENTIALS_FILE).exists()
    if change == "clear":
        operator_auth.clear_password(root)
    else:
        operator_auth.set_password(root, "admin", "a long private password")
    assert not (root / operator_auth.CREDENTIALS_FILE).exists()
    assert operator_auth.read_credentials(root) is None


def test_a_rejected_change_keeps_the_stored_clear_text(root: Path) -> None:
    operator_auth.bootstrap(root)
    with pytest.raises(ValueError):
        operator_auth.set_password(root, "admin", "short")
    assert operator_auth.read_credentials(root) is not None


def test_generate_replaces_the_password_and_the_stored_copy(root: Path) -> None:
    operator_auth.set_password(root, "admin", "a long private password")
    credentials = operator_auth.generate_password(root, "ops")
    assert credentials.user == "ops"
    record = operator_auth.load_password(root)
    assert record is not None and operator_auth.verify(record, "ops", credentials.password)
    assert not operator_auth.verify(record, "admin", "a long private password")
    assert operator_auth.read_credentials(root) == credentials
    with pytest.raises(ValueError):
        operator_auth.generate_password(root, "bad/user")


def test_the_stored_copy_is_read_only_through_the_private_file_checks(root: Path) -> None:
    operator_auth.bootstrap(root)
    path = root / operator_auth.CREDENTIALS_FILE
    path.chmod(0o644)
    with pytest.raises(operator_auth.OperatorTokenError, match="0600"):
        operator_auth.read_credentials(root)
    path.chmod(0o600)
    path.write_text("{}")
    with pytest.raises(operator_auth.OperatorTokenError, match="not a sign-in record"):
        operator_auth.read_credentials(root)


def test_the_notice_is_taken_once_per_root(root: Path, tmp_path: Path) -> None:
    assert operator_auth.take_notice(root) is True
    assert operator_auth.take_notice(root) is False
    assert _mode(root / operator_auth.NOTICE_FILE) == 0o600
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    assert operator_auth.take_notice(other) is True


def test_a_crash_between_the_two_writes_leaves_a_root_that_still_counts_as_new(
        root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The clear-text sign-in is written before the hash: a crash must not leave a password nobody was shown."""
    real = operator_auth._write_private
    calls: list[str] = []

    def crash_on_the_second_write(dir_fd: int, name: str, data: bytes) -> None:
        calls.append(name)
        if len(calls) == 2:
            raise KeyboardInterrupt
        real(dir_fd, name, data)

    monkeypatch.setattr(operator_auth, "_write_private", crash_on_the_second_write)
    with pytest.raises(KeyboardInterrupt):
        operator_auth.bootstrap(root)
    assert not (root / operator_auth.PASSWORD_FILE).exists() and not (root / operator_auth.TOKEN_FILE).exists()
    monkeypatch.undo()
    assert operator_auth.bootstrap(root) is True  # the next start generates a whole new pair and shows it
    credentials = operator_auth.read_credentials(root)
    assert credentials is not None
    record = operator_auth.load_password(root)
    assert record is not None and record.user == credentials.user
