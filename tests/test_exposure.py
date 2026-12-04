"""Who may start with which bind address and dashboard credential (every cell of the decision table)."""

from __future__ import annotations

import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import exposure, operator_auth
from looper.agents.exposure import BindClass, Kind, PasswordState


def _ops(host: str, public_url: str = "", root: Path = Path("/runtime")) -> SimpleNamespace:
    return SimpleNamespace(host=host, public_url=public_url, runtime_root=root)


@pytest.mark.parametrize(("host", "expected"), [
    ("127.0.0.1", BindClass.LOOPBACK), ("127.8.9.10", BindClass.LOOPBACK), ("::1", BindClass.LOOPBACK),
    ("localhost", BindClass.LOOPBACK),
    ("0.0.0.0", BindClass.EXPOSED), ("::", BindClass.EXPOSED), ("", BindClass.EXPOSED),
    ("192.168.1.20", BindClass.EXPOSED), ("203.0.113.5", BindClass.EXPOSED), ("mac.local", BindClass.EXPOSED),
    ("looper.example.com", BindClass.EXPOSED), ("[::1]", BindClass.EXPOSED),
])
def test_only_loopback_addresses_are_loopback(host: str, expected: BindClass) -> None:
    assert exposure.bind_class(host) is expected


@pytest.mark.parametrize("state", [PasswordState.NONE, PasswordState.UNUSABLE])
@pytest.mark.parametrize("public_url", ["", "https://looper.example.com"])
def test_loopback_without_a_usable_password_starts_with_one_notice(state: PasswordState, public_url: str) -> None:
    verdict = exposure.decide(_ops("127.0.0.1", public_url), state)
    assert verdict.kind is Kind.START_NOTICE_ONCE
    assert verdict.message == exposure.NOTICE
    assert "looper auth set-password --generate" in verdict.message


@pytest.mark.parametrize("public_url", ["", "https://looper.example.com", "http://looper.example.com"])
def test_loopback_with_a_password_just_starts(public_url: str) -> None:
    assert exposure.decide(_ops("localhost", public_url), PasswordState.SET).kind is Kind.START


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "", "192.168.1.20", "mac.local"])
@pytest.mark.parametrize("state", [PasswordState.NONE, PasswordState.UNUSABLE])
@pytest.mark.parametrize("public_url", ["", "https://looper.example.com"])
def test_exposed_without_a_usable_password_is_refused(host: str, state: PasswordState, public_url: str) -> None:
    verdict = exposure.decide(_ops(host, public_url, Path("/the/root")), state, "mode is 0644")
    assert verdict.kind is Kind.REFUSE
    assert f'host = "{host}"' in verdict.message
    assert "/the/root" in verdict.message and "looper auth set-password --generate" in verdict.message
    assert "Nothing was started." in verdict.message


def test_the_refusal_names_what_is_wrong_with_an_unusable_password_file() -> None:
    verdict = exposure.decide(_ops("0.0.0.0"), PasswordState.UNUSABLE, "mode 0644")
    assert "(mode 0644)" in verdict.message


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20"])
def test_exposed_with_a_password_warns_without_https_and_starts_with_it(host: str) -> None:
    plain = exposure.decide(_ops(host), PasswordState.SET)
    assert plain.kind is Kind.START_WARN and "public_url" in plain.message and "unencrypted" in plain.message
    assert exposure.decide(_ops(host, "http://looper.example.com"), PasswordState.SET).kind is Kind.START_WARN
    assert exposure.decide(_ops(host, "https://looper.example.com"), PasswordState.SET).kind is Kind.START


def test_password_state_reads_the_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    assert exposure.password_state(root) == (PasswordState.NONE, "")
    root.mkdir(mode=0o700)
    assert exposure.password_state(root) == (PasswordState.NONE, "")
    operator_auth.set_password(root, "admin", "a long private password")
    assert exposure.password_state(root) == (PasswordState.SET, "")
    path = root / operator_auth.PASSWORD_FILE
    path.chmod(0o644)
    state, detail = exposure.password_state(root)
    assert state is PasswordState.UNUSABLE and "0600" in detail
    path.chmod(0o600)
    path.write_text("not json")
    assert exposure.password_state(root)[0] is PasswordState.UNUSABLE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_preflight_does_not_refuse_a_root_that_has_never_started(tmp_path: Path) -> None:
    """Its first start generates the credentials, so the service commands let it through."""
    ops = _ops("0.0.0.0", root=tmp_path / "new")
    assert exposure.preflight(ops).kind is Kind.START
    (tmp_path / "new").mkdir(mode=0o700)
    operator_auth.ensure_token(tmp_path / "new")
    assert exposure.preflight(ops).kind is Kind.REFUSE  # an existing installation without a password
    operator_auth.set_password(tmp_path / "new", "admin", "a long private password")
    assert exposure.preflight(ops).kind is Kind.START_WARN
