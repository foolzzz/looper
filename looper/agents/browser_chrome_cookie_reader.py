"""Read-only domain-scoped Chrome cookie importer for Looper embedded browser profiles.

Security boundaries:
- Strictly operator-triggered and local-only; NEVER launches, attaches to, kills, or
  interacts with the user's running Chrome windows or processes.
- Copies Chrome's ``Cookies`` SQLite database (plus ``-wal`` / ``-shm`` sidecars when
  present) into a private ``0o700`` temporary directory and opens the copy read-only.
- Filters rows at SQL level using ``WHERE host_key IN (...)`` derived strictly from
  validated non-wildcard ``allowed_domains`` so ciphertexts for other sites are never
  loaded or decrypted in memory.
- Feeds decrypted cookies into ``browser_cookie_import.save_cookie_import`` for ``0o600``
  domain-scoped persistence.
- NEVER includes raw cookie values or Keychain secrets in return values, error messages,
  or logs.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes, padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from .browser_cookie_import import (
    MAX_COOKIES_PER_IMPORT,
    normalize_allowlist,
    save_cookie_import,
)
from .ops import ErrorCode, PublicOpError

logger = logging.getLogger(__name__)

_CHROME_EPOCH_OFFSET_US = 11_644_473_600_000_000  # 1601-01-01 -> 1970-01-01 in microseconds
_MACOS_PBKDF2_SALT = b"saltysalt"
_MACOS_PBKDF2_ITERATIONS = 1003
_MACOS_AES_KEY_LEN = 16
_MACOS_AES_IV = b" " * 16
_PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CHROME_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()-]{0,63}$")

_SAMESITE_MAP = {
    0: "None",
    1: "Lax",
    2: "Strict",
}

PasswordProvider = Callable[[], bytes]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sanitize_profile_id(profile_id: str | None) -> str:
    """Validate and normalize a Looper embedded browser profile identifier."""
    if profile_id is None:
        return "default"
    if not isinstance(profile_id, str):
        raise PublicOpError(ErrorCode.INVALID, "profile_id must be a string", field="profile_id")
    cleaned = profile_id.strip().lower()
    if not cleaned:
        return "default"
    if not _PROFILE_ID_RE.fullmatch(cleaned):
        raise PublicOpError(
            ErrorCode.INVALID,
            "profile_id must match ^[a-z0-9][a-z0-9_-]{0,63}$",
            field="profile_id",
        )
    return cleaned


def _validate_chrome_profile_name(chrome_profile: str) -> str:
    if not isinstance(chrome_profile, str):
        raise PublicOpError(ErrorCode.INVALID, "chrome_profile must be a string", field="chrome_profile")
    cleaned = chrome_profile.strip()
    if not cleaned or cleaned in (".", "..") or "/" in cleaned or "\\" in cleaned:
        raise PublicOpError(ErrorCode.INVALID, "invalid chrome_profile name", field="chrome_profile")
    if not _CHROME_PROFILE_NAME_RE.fullmatch(cleaned):
        raise PublicOpError(ErrorCode.INVALID, "invalid chrome_profile name", field="chrome_profile")
    return cleaned


def default_chrome_cookies_db_path(chrome_profile: str = "Default") -> Path:
    """Return the default macOS Chrome Cookies SQLite database path for a profile."""
    profile_name = _validate_chrome_profile_name(chrome_profile)
    return (
        Path.home()
        / "Library"
        / "Application Support"
        / "Google"
        / "Chrome"
        / profile_name
        / "Cookies"
    )


def _read_macos_keychain_password() -> bytes:
    """Read Chrome Safe Storage password from macOS Keychain via ``security`` CLI."""
    if sys.platform != "darwin":
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            "automatic Chrome cookie decryption is only supported on macOS; use manual domain cookie import instead",
        )
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", "Chrome Safe Storage", "-a", "Chrome"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except FileNotFoundError as exc:
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            "macOS security CLI is unavailable; use manual domain cookie import or interactive login",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            "timed out waiting for macOS Keychain authorization for Chrome Safe Storage",
        ) from exc

    if proc.returncode != 0:
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            "macOS Keychain denied or could not find Chrome Safe Storage; authorize Keychain access or use manual cookie import",
        )
    secret = proc.stdout.strip()
    if not secret:
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            "macOS Keychain returned an empty Chrome Safe Storage secret",
        )
    return secret


def derive_macos_chrome_key(password: bytes) -> bytes:
    """Derive the 16-byte AES-128-CBC key used by macOS Chrome Safe Storage."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA1(),
        length=_MACOS_AES_KEY_LEN,
        salt=_MACOS_PBKDF2_SALT,
        iterations=_MACOS_PBKDF2_ITERATIONS,
    )
    return kdf.derive(password)


def decrypt_macos_chrome_cookie_value(
    encrypted_value: bytes,
    aes_key: bytes,
    *,
    host_key: str = "",
) -> str:
    """Decrypt a macOS Chrome ``v10``/``v11`` AES-128-CBC cookie value in memory.

    Handles Chrome DB v24+ where the plaintext is prefixed with ``SHA256(host_key)``
    (32 bytes) before the UTF-8 cookie value.
    """
    if not encrypted_value:
        return ""
    if encrypted_value[:3] in (b"v10", b"v11"):
        ciphertext = encrypted_value[3:]
    else:
        try:
            return encrypted_value.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("unsupported Chrome cookie encryption format") from exc

    if not ciphertext or len(ciphertext) % 16 != 0:
        raise ValueError("invalid Chrome encrypted cookie payload length")

    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(_MACOS_AES_IV))
    decryptor = cipher.decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    plaintext = unpadder.update(padded) + unpadder.finalize()

    # Chrome >= 130 (DB schema version >= 24) prepends SHA-256(host_key) to cookie plaintext.
    if host_key and len(plaintext) >= 32:
        host_digest = hashlib.sha256(host_key.encode("utf-8")).digest()
        if plaintext[:32] == host_digest:
            plaintext = plaintext[32:]

    return plaintext.decode("utf-8")


def _chrome_expires_to_unix(expires_utc: Any) -> float:
    if not isinstance(expires_utc, (int, float)) or isinstance(expires_utc, bool):
        return -1.0
    if expires_utc <= 0:
        return -1.0
    unix_ts = (float(expires_utc) - _CHROME_EPOCH_OFFSET_US) / 1_000_000.0
    return unix_ts if unix_ts > 0 else -1.0


def _copy_sqlite_readonly_bundle(src_db: Path, dst_dir: Path) -> Path:
    """Atomically copy the SQLite DB and WAL/SHM sidecars into a private 0o700 temp dir."""
    if not src_db.exists() or not src_db.is_file():
        raise PublicOpError(
            ErrorCode.NOT_FOUND,
            "Chrome Cookies database not found for the requested profile",
        )
    dst_db = dst_dir / "Cookies"
    shutil.copy2(src_db, dst_db)
    os.chmod(dst_db, 0o600)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{src_db}{suffix}")
        if sidecar.exists() and sidecar.is_file():
            dst_sidecar = Path(f"{dst_db}{suffix}")
            shutil.copy2(sidecar, dst_sidecar)
            os.chmod(dst_sidecar, 0o600)
    return dst_db


def read_chrome_cookies_for_domains(
    allowed_domains: Sequence[Any],
    *,
    chrome_profile: str = "Default",
    chrome_db_path: Path | None = None,
    password_provider: PasswordProvider | None = None,
) -> list[dict[str, Any]]:
    """Read and decrypt Chrome cookies strictly matching ``allowed_domains``.

    Rows outside ``allowed_domains`` are excluded in SQL (``WHERE host_key IN (...)``)
    and never decrypted in memory.
    """
    allowlist = normalize_allowlist(allowed_domains)
    db_path = Path(chrome_db_path) if chrome_db_path is not None else default_chrome_cookies_db_path(chrome_profile)

    host_keys: list[str] = []
    for domain in allowlist:
        host_keys.append(domain)
        host_keys.append(f".{domain}")

    aes_key: bytes | None = None
    provider = password_provider or _read_macos_keychain_password

    with tempfile.TemporaryDirectory(prefix="looper-chrome-ro-") as tmp_str:
        tmp_dir = Path(tmp_str)
        os.chmod(tmp_dir, 0o700)
        copied_db = _copy_sqlite_readonly_bundle(db_path, tmp_dir)

        placeholders = ", ".join("?" for _ in host_keys)
        query = (
            "SELECT host_key, name, value, encrypted_value, path, expires_utc, "
            "is_secure, is_httponly, samesite "
            f"FROM cookies WHERE host_key IN ({placeholders}) "
            "ORDER BY host_key, name, path "
            f"LIMIT {MAX_COOKIES_PER_IMPORT + 1}"
        )

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{copied_db}?mode=ro", uri=True, timeout=5.0)
            rows = conn.execute(query, host_keys).fetchall()
        except sqlite3.Error as exc:
            logger.warning("Failed reading copied Chrome cookies database: %s", type(exc).__name__)
            raise PublicOpError(
                ErrorCode.UNAVAILABLE,
                "failed to read Chrome Cookies database copy; Chrome schema may be incompatible or unreadable",
            ) from exc
        finally:
            if conn is not None:
                conn.close()

    if len(rows) > MAX_COOKIES_PER_IMPORT:
        raise PublicOpError(
            ErrorCode.INVALID,
            f"matched cookies exceed maximum of {MAX_COOKIES_PER_IMPORT} items per import; narrow allowed_domains",
        )

    cookies: list[dict[str, Any]] = []
    decrypt_failures = 0
    for row in rows:
        host_key, name, plain_value, encrypted_value, cookie_path, expires_utc, is_secure, is_httponly, samesite = row
        if not isinstance(host_key, str) or not isinstance(name, str) or not name:
            continue

        cookie_val = ""
        if isinstance(plain_value, str) and plain_value:
            cookie_val = plain_value
        elif isinstance(encrypted_value, (bytes, bytearray, memoryview)) and len(encrypted_value) > 0:
            if aes_key is None:
                aes_key = derive_macos_chrome_key(provider())
            try:
                cookie_val = decrypt_macos_chrome_cookie_value(
                    bytes(encrypted_value),
                    aes_key,
                    host_key=host_key,
                )
            except ValueError:
                decrypt_failures += 1
                continue

        cookies.append({
            "name": name,
            "value": cookie_val,
            "domain": host_key,
            "path": cookie_path if isinstance(cookie_path, str) and cookie_path.startswith("/") else "/",
            "expires": _chrome_expires_to_unix(expires_utc),
            "httpOnly": bool(is_httponly),
            "secure": bool(is_secure),
            "sameSite": _SAMESITE_MAP.get(int(samesite) if isinstance(samesite, int) else 1, "Lax"),
        })

    if decrypt_failures and not cookies:
        raise PublicOpError(
            ErrorCode.UNAVAILABLE,
            "could not decrypt matched Chrome cookies; verify Keychain authorization or use interactive login",
        )
    if decrypt_failures:
        logger.warning(
            "Skipped %d undecryptable Chrome cookie row(s) during domain-scoped import",
            decrypt_failures,
        )
    return cookies


def import_chrome_cookies(
    allowed_domains: Sequence[Any],
    *,
    profile_id: str = "default",
    chrome_profile: str = "Default",
    chrome_db_path: Path | None = None,
    runtime_root: Path | None = None,
    password_provider: PasswordProvider | None = None,
) -> dict[str, Any]:
    """Read Chrome cookies for ``allowed_domains`` and persist via ``browser_cookie_import``.

    Returns redacted metadata only (NEVER raw cookie values or Keychain secrets).
    """
    norm_profile = sanitize_profile_id(profile_id)
    allowlist = normalize_allowlist(allowed_domains)
    cookies = read_chrome_cookies_for_domains(
        allowlist,
        chrome_profile=chrome_profile,
        chrome_db_path=chrome_db_path,
        password_provider=password_provider,
    )
    if not cookies:
        return {
            "profile_id": norm_profile,
            "saved": False,
            "allowed_domains": list(allowlist),
            "domains": [],
            "total_cookies": 0,
            "refreshed_at": _now_iso(),
        }

    saved = save_cookie_import(
        allowlist,
        cookies,
        runtime_root=runtime_root,
    )
    return {
        "profile_id": norm_profile,
        "saved": bool(saved.get("saved", True)),
        "allowed_domains": saved["allowed_domains"],
        "domains": saved["domains"],
        "total_cookies": saved["total_cookies"],
        "refreshed_at": _now_iso(),
    }


async def import_chrome_cookies_async(
    allowed_domains: Sequence[Any],
    *,
    profile_id: str = "default",
    chrome_profile: str = "Default",
    chrome_db_path: Path | None = None,
    runtime_root: Path | None = None,
    password_provider: PasswordProvider | None = None,
) -> dict[str, Any]:
    """Non-blocking wrapper for calling ``import_chrome_cookies`` from async handlers."""
    return await asyncio.to_thread(
        import_chrome_cookies,
        allowed_domains,
        profile_id=profile_id,
        chrome_profile=chrome_profile,
        chrome_db_path=chrome_db_path,
        runtime_root=runtime_root,
        password_provider=password_provider,
    )
