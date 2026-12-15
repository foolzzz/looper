"""Controlled domain-scoped cookie / storage-state validator and 0o600 store for Mode A browser verification.

Security boundaries:
- Every import MUST specify an explicit non-wildcard ``allowed_domains`` list; wildcards
  (``*``, ``*.example.com``), empty domains, URLs, and malformed hostnames are refused.
- Every cookie (and optional Playwright ``origins`` entry) MUST match an explicitly
  allowed domain after normalizing a single optional leading RFC 6265 dot.
- Per-domain cookie sets are stored atomically with ``0o600`` permissions under
  ``<runtime_root>/browser/cookies/<domain>.json`` using ``O_NOFOLLOW`` and strict
  ``Path.resolve()`` confinement.
- Raw cookie values and localStorage values are NEVER returned by ``validate``, ``save``,
  ``list``, or ``clear`` responses or error messages.
"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import stat
import urllib.parse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..paths import home_runtime_root
from .ops import ErrorCode, PublicOpError

STORE_VERSION = 1
COOKIES_SUBDIR = Path("browser") / "cookies"
MAX_ALLOWED_DOMAINS = 64
MAX_COOKIES_PER_IMPORT = 500
MAX_ORIGINS_PER_IMPORT = 64
MAX_STORAGE_ITEMS_PER_ORIGIN = 200
MAX_COOKIE_NAME_LEN = 256
MAX_COOKIE_VALUE_LEN = 16384
MAX_COOKIE_PATH_LEN = 1024

_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_VALID_SAME_SITE = frozenset({"Strict", "Lax", "None"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_store_dir(runtime_root: Path | None) -> Path:
    root = Path(runtime_root) if runtime_root is not None else home_runtime_root()
    return root / COOKIES_SUBDIR


def normalize_allowlist_domain(raw: Any) -> str:
    """Validate and normalize one explicit non-wildcard hostname for ``allowed_domains``."""
    if not isinstance(raw, str):
        raise PublicOpError(ErrorCode.INVALID, "allowed domain must be a string", field="allowed_domains")
    domain = raw.strip().lower()
    if not domain:
        raise PublicOpError(ErrorCode.INVALID, "allowed domain must not be empty", field="allowed_domains")
    if "*" in domain:
        raise PublicOpError(ErrorCode.INVALID, f"wildcard domain {domain!r} is not allowed", field="allowed_domains")
    if any(ch in domain for ch in ("/", "\\", ":", "?", "#", "@", " ", "\t", "\r", "\n", "\x00")):
        raise PublicOpError(ErrorCode.INVALID, f"invalid domain {domain!r}: specify a bare hostname only",
                            field="allowed_domains")
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        raise PublicOpError(ErrorCode.INVALID, f"invalid domain {domain!r}: leading, trailing, or empty labels are not allowed",
                            field="allowed_domains")
    if len(domain) > 253:
        raise PublicOpError(ErrorCode.INVALID, f"domain {domain!r} exceeds 253 characters", field="allowed_domains")
    labels = domain.split(".")
    if len(labels) == 1 and labels[0] != "localhost":
        raise PublicOpError(ErrorCode.INVALID, f"domain {domain!r} must be a fully qualified hostname or localhost",
                            field="allowed_domains")
    for label in labels:
        if not _LABEL_RE.fullmatch(label):
            raise PublicOpError(ErrorCode.INVALID, f"invalid hostname label in domain {domain!r}",
                                field="allowed_domains")
    return domain


def normalize_allowlist(allowed_domains: Sequence[Any]) -> tuple[str, ...]:
    """Validate and deduplicate ``allowed_domains`` (requires at least one explicit domain)."""
    if not isinstance(allowed_domains, Sequence) or isinstance(allowed_domains, (str, bytes)):
        raise PublicOpError(ErrorCode.INVALID, "allowed_domains must be a non-empty list of hostnames",
                            field="allowed_domains")
    if not allowed_domains:
        raise PublicOpError(ErrorCode.INVALID, "allowed_domains must contain at least one explicit domain",
                            field="allowed_domains")
    if len(allowed_domains) > MAX_ALLOWED_DOMAINS:
        raise PublicOpError(ErrorCode.INVALID, f"allowed_domains exceeds maximum of {MAX_ALLOWED_DOMAINS} entries",
                            field="allowed_domains")
    seen: list[str] = []
    seen_set: set[str] = set()
    for raw in allowed_domains:
        norm = normalize_allowlist_domain(raw)
        if norm not in seen_set:
            seen_set.add(norm)
            seen.append(norm)
    return tuple(seen)


def _normalize_cookie_domain(raw: Any) -> tuple[str, bool]:
    """Return ``(normalized_host, had_leading_dot)`` for a cookie's ``domain`` field."""
    if not isinstance(raw, str):
        raise ValueError("cookie domain must be a string")
    cleaned = raw.strip().lower()
    if not cleaned:
        raise ValueError("cookie domain must not be empty")
    if "*" in cleaned:
        raise ValueError(f"wildcard cookie domain {cleaned!r} is not allowed")
    had_leading_dot = cleaned.startswith(".")
    host = cleaned[1:] if had_leading_dot else cleaned
    if not host or host.startswith(".") or host.endswith(".") or ".." in host:
        raise ValueError(f"invalid cookie domain {cleaned!r}")
    if any(ch in host for ch in ("/", "\\", ":", "?", "#", "@", " ", "\t", "\r", "\n", "\x00")):
        raise ValueError(f"invalid cookie domain {cleaned!r}")
    if len(host) > 253:
        raise ValueError(f"cookie domain {cleaned!r} exceeds 253 characters")
    labels = host.split(".")
    if len(labels) == 1 and labels[0] != "localhost":
        raise ValueError(f"cookie domain {cleaned!r} must be a fully qualified hostname or localhost")
    for label in labels:
        if not _LABEL_RE.fullmatch(label):
            raise ValueError(f"invalid hostname label in cookie domain {cleaned!r}")
    return host, had_leading_dot


def _validate_and_normalize_payload(
    allowed_domains: Sequence[Any],
    cookies: Sequence[Any],
    *,
    origins: Sequence[Any] = (),
) -> tuple[tuple[str, ...], dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]], list[str]]:
    """Validate allowlist, cookies, and optional Playwright origins.

    Returns ``(allowlist, cookies_by_domain, origins_by_domain, errors)``.
    Errors NEVER include raw cookie or localStorage values.
    """
    errors: list[str] = []
    try:
        allowlist = normalize_allowlist(allowed_domains)
    except PublicOpError as exc:
        return (), {}, {}, [str(exc)]

    allowed_set = set(allowlist)
    if not isinstance(cookies, Sequence) or isinstance(cookies, (str, bytes)):
        return allowlist, {}, {}, ["cookies must be a list of cookie objects"]
    if len(cookies) > MAX_COOKIES_PER_IMPORT:
        return allowlist, {}, {}, [f"cookies exceeds maximum of {MAX_COOKIES_PER_IMPORT} items per import"]
    if not isinstance(origins, Sequence) or isinstance(origins, (str, bytes)):
        return allowlist, {}, {}, ["origins must be a list of origin storage objects"]
    if len(origins) > MAX_ORIGINS_PER_IMPORT:
        return allowlist, {}, {}, [f"origins exceeds maximum of {MAX_ORIGINS_PER_IMPORT} entries per import"]

    cookies_by_domain: dict[str, list[dict[str, Any]]] = {}
    for idx, item in enumerate(cookies):
        if not isinstance(item, Mapping):
            errors.append(f"cookies[{idx}]: entry must be an object")
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name or len(name) > MAX_COOKIE_NAME_LEN or not _COOKIE_NAME_RE.fullmatch(name):
            errors.append(f"cookies[{idx}]: invalid cookie name")
            continue
        value = item.get("value")
        if not isinstance(value, str):
            errors.append(f"cookies[{idx}] ({name}): value must be a string")
            continue
        if len(value) > MAX_COOKIE_VALUE_LEN:
            errors.append(f"cookies[{idx}] ({name}): value exceeds maximum length of {MAX_COOKIE_VALUE_LEN}")
            continue
        try:
            host, had_dot = _normalize_cookie_domain(item.get("domain"))
        except ValueError as exc:
            errors.append(f"cookies[{idx}] ({name}): {exc}")
            continue
        if host not in allowed_set:
            errors.append(f"cookies[{idx}] ({name}): domain {host!r} is not in allowed_domains")
            continue

        path = item.get("path", "/")
        if not isinstance(path, str) or not path.startswith("/") or len(path) > MAX_COOKIE_PATH_LEN or "\x00" in path:
            errors.append(f"cookies[{idx}] ({name}): path must start with '/'")
            continue

        expires = item.get("expires", -1)
        if isinstance(expires, bool) or not isinstance(expires, (int, float)):
            errors.append(f"cookies[{idx}] ({name}): expires must be a number")
            continue

        http_only = item.get("httpOnly", False)
        secure = item.get("secure", False)
        if not isinstance(http_only, bool) or not isinstance(secure, bool):
            errors.append(f"cookies[{idx}] ({name}): httpOnly and secure must be booleans")
            continue

        same_site = item.get("sameSite", "Lax")
        if same_site is not None and same_site not in _VALID_SAME_SITE:
            errors.append(f"cookies[{idx}] ({name}): sameSite must be one of Strict, Lax, None")
            continue

        normalized_cookie: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": f".{host}" if had_dot else host,
            "path": path,
            "expires": float(expires),
            "httpOnly": http_only,
            "secure": secure,
            "sameSite": same_site or "Lax",
        }
        cookies_by_domain.setdefault(host, []).append(normalized_cookie)

    origins_by_domain: dict[str, list[dict[str, Any]]] = {}
    for idx, origin_entry in enumerate(origins):
        if not isinstance(origin_entry, Mapping):
            errors.append(f"origins[{idx}]: entry must be an object")
            continue
        origin_url = origin_entry.get("origin")
        if not isinstance(origin_url, str) or not origin_url.strip():
            errors.append(f"origins[{idx}]: origin must be a non-empty http(s) URL")
            continue
        parsed = urllib.parse.urlsplit(origin_url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            errors.append(f"origins[{idx}]: origin must be a valid http(s) URL")
            continue
        origin_host = parsed.hostname.lower()
        if origin_host not in allowed_set:
            errors.append(f"origins[{idx}]: origin host {origin_host!r} is not in allowed_domains")
            continue
        local_storage = origin_entry.get("localStorage", [])
        if not isinstance(local_storage, list) or len(local_storage) > MAX_STORAGE_ITEMS_PER_ORIGIN:
            errors.append(f"origins[{idx}]: localStorage must be a list of at most {MAX_STORAGE_ITEMS_PER_ORIGIN} entries")
            continue
        clean_items: list[dict[str, str]] = []
        valid_origin = True
        for item_idx, kv in enumerate(local_storage):
            if not isinstance(kv, Mapping) or not isinstance(kv.get("name"), str) or not isinstance(kv.get("value"), str):
                errors.append(f"origins[{idx}].localStorage[{item_idx}]: name and value must be strings")
                valid_origin = False
                continue
            clean_items.append({"name": kv["name"], "value": kv["value"]})
        if valid_origin:
            origins_by_domain.setdefault(origin_host, []).append({
                "origin": f"{parsed.scheme}://{parsed.netloc}",
                "localStorage": clean_items,
            })

    if not errors and not cookies_by_domain and not origins_by_domain:
        errors.append("import must contain at least one cookie or origin storage item")

    return allowlist, cookies_by_domain, origins_by_domain, errors


def _summarize_domains(
    cookies_by_domain: Mapping[str, list[dict[str, Any]]],
    origins_by_domain: Mapping[str, list[dict[str, Any]]],
    *,
    updated_at: str | None = None,
) -> list[dict[str, Any]]:
    domains = sorted(set(cookies_by_domain) | set(origins_by_domain))
    summaries: list[dict[str, Any]] = []
    for domain in domains:
        domain_cookies = cookies_by_domain.get(domain, [])
        domain_origins = origins_by_domain.get(domain, [])
        names = sorted({str(c["name"]) for c in domain_cookies})
        entry: dict[str, Any] = {
            "domain": domain,
            "count": len(domain_cookies),
            "cookie_names": names,
            "origin_count": len(domain_origins),
        }
        if updated_at is not None:
            entry["updated_at"] = updated_at
        summaries.append(entry)
    return summaries


def validate_cookie_import(
    allowed_domains: Sequence[Any],
    cookies: Sequence[Any],
    *,
    origins: Sequence[Any] = (),
) -> dict[str, Any]:
    """Validate a domain-scoped cookie import payload without persisting or echoing values."""
    allowlist, cookies_by_domain, origins_by_domain, errors = _validate_and_normalize_payload(
        allowed_domains,
        cookies,
        origins=origins,
    )
    summaries = _summarize_domains(cookies_by_domain, origins_by_domain)
    return {
        "valid": len(errors) == 0,
        "allowed_domains": list(allowlist),
        "domains": summaries,
        "total_cookies": sum(item["count"] for item in summaries),
        "errors": errors,
    }


def _ensure_store_dir(store_dir: Path, *, create: bool) -> Path | None:
    if store_dir.is_symlink():
        raise PublicOpError(ErrorCode.INVALID, "cookie store directory must not be a symlink")
    if not store_dir.exists():
        if not create:
            return None
        store_dir.parent.mkdir(parents=True, exist_ok=True)
        store_dir.mkdir(mode=0o700, exist_ok=True)
    if not store_dir.is_dir() or store_dir.is_symlink():
        raise PublicOpError(ErrorCode.INVALID, "cookie store path is not a directory")
    if create:
        os.chmod(store_dir, 0o700)
    return store_dir.resolve(strict=True)


def _domain_filename(domain: str) -> str:
    norm = normalize_allowlist_domain(domain)
    return f"{norm}.json"


def _write_json_0600(store_dir: Path, filename: str, payload: Mapping[str, Any]) -> None:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    target = (store_dir / filename).resolve(strict=False)
    if not target.is_relative_to(store_dir) or target.parent != store_dir:
        raise PublicOpError(ErrorCode.INVALID, "cookie file path escapes store directory")

    raw = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    dir_fd = os.open(store_dir, os.O_RDONLY | o_directory | o_nofollow)
    tmp_name = f".{filename}.{secrets.token_hex(6)}.tmp"
    try:
        try:
            existing = os.lstat(filename, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISLNK(existing.st_mode):
                raise PublicOpError(ErrorCode.INVALID, "cookie file must not be a symlink")

        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_nofollow, 0o600, dir_fd=dir_fd)
        try:
            view = memoryview(raw)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
            os.fchmod(fd, 0o600)
        except Exception:
            os.close(fd)
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
            raise
        else:
            os.close(fd)

        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.chmod(store_dir / filename, 0o600)
    finally:
        os.close(dir_fd)


def _read_domain_file(store_dir: Path, filename: str) -> dict[str, Any] | None:
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    dir_fd = os.open(store_dir, os.O_RDONLY | o_directory | o_nofollow)
    try:
        try:
            fd = os.open(filename, os.O_RDONLY | o_nofollow, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                return None
            raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return None
            raw = os.read(fd, 4 * 1024 * 1024)
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def save_cookie_import(
    allowed_domains: Sequence[Any],
    cookies: Sequence[Any],
    *,
    origins: Sequence[Any] = (),
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    """Validate and persist per-domain cookie sets with ``0o600`` permissions (returns redacted metadata only)."""
    allowlist, cookies_by_domain, origins_by_domain, errors = _validate_and_normalize_payload(
        allowed_domains,
        cookies,
        origins=origins,
    )
    if errors:
        raise PublicOpError(ErrorCode.INVALID, "; ".join(errors))

    store_dir = _ensure_store_dir(_resolve_store_dir(runtime_root), create=True)
    assert store_dir is not None
    now = _now_iso()
    domains = sorted(set(cookies_by_domain) | set(origins_by_domain))
    for domain in domains:
        record = {
            "version": STORE_VERSION,
            "domain": domain,
            "updated_at": now,
            "cookies": cookies_by_domain.get(domain, []),
            "origins": origins_by_domain.get(domain, []),
        }
        _write_json_0600(store_dir, _domain_filename(domain), record)

    summaries = _summarize_domains(cookies_by_domain, origins_by_domain, updated_at=now)
    return {
        "saved": True,
        "allowed_domains": list(allowlist),
        "domains": summaries,
        "total_cookies": sum(item["count"] for item in summaries),
    }


def list_imported_cookies(*, runtime_root: Path | None = None) -> dict[str, Any]:
    """List stored per-domain cookie metadata without ever returning raw cookie values."""
    store_dir = _ensure_store_dir(_resolve_store_dir(runtime_root), create=False)
    if store_dir is None:
        return {"domains": []}

    summaries: list[dict[str, Any]] = []
    for entry in sorted(os.listdir(store_dir)):
        if not entry.endswith(".json") or entry.startswith("."):
            continue
        data = _read_domain_file(store_dir, entry)
        if data is None:
            continue
        raw_domain = data.get("domain")
        try:
            domain = normalize_allowlist_domain(raw_domain)
        except PublicOpError:
            continue
        cookies = data.get("cookies") if isinstance(data.get("cookies"), list) else []
        origins = data.get("origins") if isinstance(data.get("origins"), list) else []
        names = sorted({
            str(c["name"])
            for c in cookies
            if isinstance(c, Mapping) and isinstance(c.get("name"), str)
        })
        summaries.append({
            "domain": domain,
            "count": len(cookies),
            "cookie_names": names,
            "origin_count": len(origins),
            "updated_at": str(data.get("updated_at") or ""),
        })
    summaries.sort(key=lambda item: item["domain"])
    return {"domains": summaries}


def clear_imported_cookies(
    *,
    domain: str | None = None,
    runtime_root: Path | None = None,
) -> dict[str, Any]:
    """Delete one domain's stored cookie set or all stored cookie sets."""
    target_domain: str | None = None
    if domain is not None:
        target_domain = normalize_allowlist_domain(domain)

    store_dir = _ensure_store_dir(_resolve_store_dir(runtime_root), create=False)
    if store_dir is None:
        return {"cleared_domains": []}

    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    dir_fd = os.open(store_dir, os.O_RDONLY | o_directory | o_nofollow)
    cleared: list[str] = []
    try:
        candidates = [_domain_filename(target_domain)] if target_domain is not None else sorted(
            name for name in os.listdir(store_dir) if name.endswith(".json") and not name.startswith(".")
        )
        for filename in candidates:
            try:
                st = os.lstat(filename, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            resolved = (store_dir / filename).resolve(strict=True)
            if not resolved.is_relative_to(store_dir) or resolved.parent != store_dir:
                continue
            os.unlink(filename, dir_fd=dir_fd)
            cleared.append(filename.removesuffix(".json"))
    finally:
        os.close(dir_fd)

    cleared.sort()
    return {"cleared_domains": cleared}


def load_domain_storage_state(domain: str, *, runtime_root: Path | None = None) -> dict[str, Any] | None:
    """Internal Mode A runtime helper to load one domain's Playwright storage state.

    Never exposed directly to HTTP API responses.
    """
    norm = normalize_allowlist_domain(domain)
    store_dir = _ensure_store_dir(_resolve_store_dir(runtime_root), create=False)
    if store_dir is None:
        return None
    data = _read_domain_file(store_dir, _domain_filename(norm))
    if data is None:
        return None
    cookies = data.get("cookies") if isinstance(data.get("cookies"), list) else []
    origins = data.get("origins") if isinstance(data.get("origins"), list) else []
    return {
        "cookies": cookies,
        "origins": origins,
    }
