"""Tests for read-only domain-scoped Chrome cookie importer and embedded browser setting."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from looper.agents.browser import browser_settings
from looper.agents.browser_chrome_cookie_reader import (
    _MACOS_AES_IV,
    decrypt_macos_chrome_cookie_value,
    derive_macos_chrome_key,
    import_chrome_cookies,
    import_chrome_cookies_async,
    read_chrome_cookies_for_domains,
    sanitize_profile_id,
)
from looper.agents.browser_cookie_import import load_domain_storage_state
from looper.agents.ops import ErrorCode, PublicOpError

TEST_KEYCHAIN_SECRET = b"synthetic-test-keychain-secret-do-not-leak"


def _encrypt_v10(value: str, secret: bytes, *, host_key: str = "", include_host_digest: bool = False) -> bytes:
    key = derive_macos_chrome_key(secret)
    raw = value.encode("utf-8")
    if include_host_digest and host_key:
        raw = hashlib.sha256(host_key.encode("utf-8")).digest() + raw
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(_MACOS_AES_IV))
    encryptor = cipher.encryptor()
    return b"v10" + encryptor.update(padded) + encryptor.finalize()


def _create_fake_chrome_db(db_path: Path, rows: list[tuple]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE cookies (
                host_key TEXT NOT NULL,
                name TEXT NOT NULL,
                value TEXT NOT NULL DEFAULT '',
                encrypted_value BLOB NOT NULL DEFAULT X'',
                path TEXT NOT NULL DEFAULT '/',
                expires_utc INTEGER NOT NULL DEFAULT 0,
                is_secure INTEGER NOT NULL DEFAULT 1,
                is_httponly INTEGER NOT NULL DEFAULT 1,
                samesite INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.executemany(
            "INSERT INTO cookies (host_key, name, value, encrypted_value, path, expires_utc, is_secure, is_httponly, samesite) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def test_embedded_browser_setting_defaults_off_and_reads_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "_embedded", False)
    assert browser_settings.embedded_enabled() is False

    browser_settings.apply_stored({browser_settings.EMBEDDED_KEY: "false"})
    assert browser_settings.embedded_enabled() is False

    browser_settings.apply_stored({browser_settings.EMBEDDED_KEY: "true"})
    assert browser_settings.embedded_enabled() is True

    browser_settings.apply_stored({})
    assert browser_settings.embedded_enabled() is False


@pytest.mark.parametrize(
    "bad_domains",
    [
        [],
        ["*"],
        ["*.example.test"],
        [""],
        ["https://app.example.test"],
        ["not a domain"],
    ],
)
def test_import_rejects_wildcard_or_invalid_domains(bad_domains: list[str], tmp_path: Path) -> None:
    db_path = tmp_path / "Cookies"
    _create_fake_chrome_db(db_path, [])
    with pytest.raises(PublicOpError) as exc_info:
        import_chrome_cookies(
            bad_domains,
            chrome_db_path=db_path,
            runtime_root=tmp_path / "runtime",
            password_provider=lambda: TEST_KEYCHAIN_SECRET,
        )
    assert exc_info.value.code == ErrorCode.INVALID


def test_domain_scoped_import_filters_cross_site_and_never_leaks_secrets(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "Cookies"
    allowed_secret = "session-secret-value-allowed-12345"
    v24_secret = "v24-host-prefixed-cookie-67890"
    other_site_secret = "other-site-secret-must-never-appear"
    subdomain_secret = "sub-domain-secret-must-never-appear"

    _create_fake_chrome_db(
        db_path,
        [
            (
                "app.example.test",
                "sid",
                "",
                _encrypt_v10(allowed_secret, TEST_KEYCHAIN_SECRET),
                "/",
                13_400_000_000_000_000,
                1,
                1,
                1,
            ),
            (
                ".app.example.test",
                "csrf",
                "",
                _encrypt_v10(v24_secret, TEST_KEYCHAIN_SECRET, host_key=".app.example.test", include_host_digest=True),
                "/api",
                0,
                1,
                0,
                2,
            ),
            (
                "evil.other.test",
                "other_sid",
                "",
                _encrypt_v10(other_site_secret, TEST_KEYCHAIN_SECRET),
                "/",
                0,
                1,
                1,
                1,
            ),
            (
                "sub.app.example.test",
                "sub_sid",
                "",
                _encrypt_v10(subdomain_secret, TEST_KEYCHAIN_SECRET),
                "/",
                0,
                1,
                1,
                1,
            ),
        ],
    )
    original_bytes = db_path.read_bytes()
    runtime_root = tmp_path / "runtime"

    with caplog.at_level(logging.DEBUG, logger="looper.agents.browser_chrome_cookie_reader"):
        result = import_chrome_cookies(
            ["app.example.test"],
            profile_id="staging",
            chrome_db_path=db_path,
            runtime_root=runtime_root,
            password_provider=lambda: TEST_KEYCHAIN_SECRET,
        )

    assert result["profile_id"] == "staging"
    assert result["saved"] is True
    assert result["allowed_domains"] == ["app.example.test"]
    assert result["total_cookies"] == 2
    assert len(result["domains"]) == 1
    assert result["domains"][0]["domain"] == "app.example.test"
    assert result["domains"][0]["cookie_names"] == ["csrf", "sid"]

    # Zero raw cookie values or keychain secret in return payload or logs.
    serialized = json.dumps(result)
    for forbidden in (
        allowed_secret,
        v24_secret,
        other_site_secret,
        subdomain_secret,
        TEST_KEYCHAIN_SECRET.decode(),
    ):
        assert forbidden not in serialized
        assert forbidden not in caplog.text

    # Original Chrome DB is completely untouched.
    assert db_path.read_bytes() == original_bytes

    # Stored file has 0o600 permissions and only contains allowed domain cookies.
    stored_file = runtime_root / "browser" / "cookies" / "app.example.test.json"
    assert stored_file.exists()
    assert stat.S_IMODE(os.stat(stored_file).st_mode) == 0o600
    assert not (runtime_root / "browser" / "cookies" / "evil.other.test.json").exists()
    assert not (runtime_root / "browser" / "cookies" / "sub.app.example.test.json").exists()

    state = load_domain_storage_state("app.example.test", runtime_root=runtime_root)
    assert state is not None
    by_name = {c["name"]: c for c in state["cookies"]}
    assert by_name["sid"]["value"] == allowed_secret
    assert by_name["sid"]["sameSite"] == "Lax"
    assert by_name["csrf"]["value"] == v24_secret
    assert by_name["csrf"]["sameSite"] == "Strict"
    assert by_name["csrf"]["path"] == "/api"


def test_readonly_copy_works_with_wal_mode_db_without_locking_source(tmp_path: Path) -> None:
    db_path = tmp_path / "Cookies"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE cookies (
            host_key TEXT NOT NULL,
            name TEXT NOT NULL,
            value TEXT NOT NULL DEFAULT '',
            encrypted_value BLOB NOT NULL DEFAULT X'',
            path TEXT NOT NULL DEFAULT '/',
            expires_utc INTEGER NOT NULL DEFAULT 0,
            is_secure INTEGER NOT NULL DEFAULT 1,
            is_httponly INTEGER NOT NULL DEFAULT 1,
            samesite INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    conn.execute(
        "INSERT INTO cookies (host_key, name, value) VALUES (?, ?, ?)",
        ("localhost", "dev_token", "plain-dev-token"),
    )
    conn.commit()
    try:
        # Keep the source connection open while importing from a read-only copy.
        cookies = read_chrome_cookies_for_domains(
            ["localhost"],
            chrome_db_path=db_path,
            password_provider=lambda: TEST_KEYCHAIN_SECRET,
        )
        assert len(cookies) == 1
        assert cookies[0]["name"] == "dev_token"
        assert cookies[0]["value"] == "plain-dev-token"
    finally:
        conn.close()


def test_keychain_error_returns_actionable_unavailable_without_leaking_secret(tmp_path: Path) -> None:
    db_path = tmp_path / "Cookies"
    _create_fake_chrome_db(
        db_path,
        [("app.example.test", "sid", "", _encrypt_v10("secret", TEST_KEYCHAIN_SECRET), "/", 0, 1, 1, 1)],
    )

    def denied_provider() -> bytes:
        raise PublicOpError(ErrorCode.UNAVAILABLE, "macOS Keychain denied access")

    with pytest.raises(PublicOpError) as exc_info:
        import_chrome_cookies(
            ["app.example.test"],
            chrome_db_path=db_path,
            runtime_root=tmp_path / "runtime",
            password_provider=denied_provider,
        )
    assert exc_info.value.code == ErrorCode.UNAVAILABLE
    assert "Keychain" in str(exc_info.value)


def test_missing_chrome_db_returns_not_found(tmp_path: Path) -> None:
    with pytest.raises(PublicOpError) as exc_info:
        import_chrome_cookies(
            ["app.example.test"],
            chrome_db_path=tmp_path / "does-not-exist",
            runtime_root=tmp_path / "runtime",
            password_provider=lambda: TEST_KEYCHAIN_SECRET,
        )
    assert exc_info.value.code == ErrorCode.NOT_FOUND


def test_decrypt_rejects_corrupted_ciphertext_and_validates_profile_id() -> None:
    key = derive_macos_chrome_key(TEST_KEYCHAIN_SECRET)
    with pytest.raises(ValueError):
        decrypt_macos_chrome_cookie_value(b"v10short", key)
    assert sanitize_profile_id(None) == "default"
    assert sanitize_profile_id("Local-Dev_1") == "local-dev_1"
    with pytest.raises(PublicOpError):
        sanitize_profile_id("../escape")


def test_async_wrapper_returns_redacted_summary(tmp_path: Path) -> None:
    import asyncio

    db_path = tmp_path / "Cookies"
    _create_fake_chrome_db(
        db_path,
        [("localhost", "dev", "plain-val", b"", "/", 0, 0, 1, 1)],
    )
    res = asyncio.run(
        import_chrome_cookies_async(
            ["localhost"],
            chrome_db_path=db_path,
            runtime_root=tmp_path / "runtime",
            password_provider=lambda: TEST_KEYCHAIN_SECRET,
        )
    )
    assert res["saved"] is True
    assert res["total_cookies"] == 1
    assert "plain-val" not in json.dumps(res)
