"""The obs-srv backend of the knowledge vault: search, read and write over its REST API.

obs-srv (a headless HTTP service for an Obsidian-compatible vault) owns the files and makes its own git commit
for each write, so Looper keeps only its policies (project switch, writable folders, quotas) and maps the three
calls to ``/v1/search``, ``/v1/read`` and ``/v1/apply``. Writes are never retried.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import httpx

from .ops import ErrorCode, OpError

BACKEND = "obs-srv"
TIMEOUT_SECONDS = 15.0
TOKEN_MAX_BYTES = 4096


def check_url(raw: Any, name: str = "obs_srv_url") -> str:
    """The base URL, without a trailing slash; ``ValueError`` unless it is an http(s) URL with a host."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{name} must be a string")
    parts = urlsplit(raw.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError(f"{name} must be an http(s) URL with a host and no credentials")
    if parts.query or parts.fragment:
        raise ValueError(f"{name} must have no query or fragment")
    return raw.strip().rstrip("/")


def is_loopback_url(url: str | None) -> bool:
    """Whether ``url`` names this machine by itself (``localhost`` or a loopback address), judged by its host text
    alone: no name lookup. Anything else, a LAN name or a container host alias included, is a remote service."""
    try:
        host = urlsplit(url or "").hostname
    except ValueError:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def _token_problem(token: str) -> str | None:
    if not token or len(token) > TOKEN_MAX_BYTES or not token.isprintable() or any(c.isspace() for c in token):
        return "is empty or not a token"
    return None


def read_token(stored: str | None, token_file: Path | None) -> str:
    """The bearer token: the one stored in the setting, else the contents of the token file. Never logged."""
    if stored is not None:
        return stored
    try:
        if token_file is None:
            raise OSError("no token file")
        with token_file.open("rb") as stream:
            token = stream.read(TOKEN_MAX_BYTES + 1).decode("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise OpError(ErrorCode.UNAVAILABLE, "the obs-srv token file cannot be read: check the knowledge vault "
                                             "setting") from None
    if _token_problem(token):
        raise OpError(ErrorCode.UNAVAILABLE, "the obs-srv token file is empty or not a token")
    return token


def check_token(raw: Any) -> str:
    """The stored token; ``ValueError`` (never quoting it) unless it is a non-empty printable string."""
    if not isinstance(raw, str) or _token_problem(raw.strip()):
        raise ValueError("obs_srv_token must be a non-empty token without whitespace")
    return raw.strip()


_VAULT_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


def check_vault_name(raw: Any) -> str | None:
    """The vault to send in ``Obs-Vault``; None for unset (a key bound to one vault needs none)."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not _VAULT_NAME.fullmatch(raw.strip()):
        raise ValueError("obs_srv_vault must be 1 to 32 characters: lowercase letters, digits and -, "
                         "not starting with -")
    return raw.strip()


def check_token_file(raw: Any) -> Path:
    """The token file as a path; ``ValueError`` unless it is an absolute path to a readable, non-empty file."""
    if not isinstance(raw, str) or "\0" in raw or not raw.startswith("/"):
        raise ValueError("obs_srv_token_file must be an absolute path")
    path = Path(raw)
    try:
        read_token(None, path)
    except OpError as exc:
        raise ValueError(f"obs_srv_token_file: {exc}") from None
    return path


def _vault_required(response: httpx.Response) -> OpError | None:
    try:
        error = response.json()["error"]
        if error["code"] != "vault_required":
            return None
        names = [str(item["name"])[:32] for item in (error.get("details") or [])[:20] if isinstance(item, dict)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return OpError(ErrorCode.INVALID, "obs-srv: this key is bound to several vaults"
                   + (f" ({', '.join(names)})" if names else "")
                   + "; set obs_srv_vault in the knowledge vault setting to one of them")


def _refusal(response: httpx.Response, what: str, *, confined: bool = False) -> OpError:
    if (needed := _vault_required(response)) is not None:
        return needed
    try:
        message = str(response.json()["error"]["message"])[:300]
    except (ValueError, KeyError, TypeError):
        message = ""
    if confined:
        # Under a root the server's text can name a note outside it: only the status and error code are passed on.
        try:
            code = str(response.json()["error"]["code"])
        except (ValueError, KeyError, TypeError):
            code = ""
        message = code[:40] if re.fullmatch(r"[a-z0-9_]{1,40}", code) else ""
    detail = f"obs-srv {what}: {message}" if message else f"obs-srv {what} (HTTP {response.status_code})"
    status = response.status_code
    code = {400: ErrorCode.INVALID, 403: ErrorCode.FORBIDDEN, 404: ErrorCode.NOT_FOUND,
            409: ErrorCode.CONFLICT, 429: ErrorCode.RATE_LIMITED}.get(status)
    if status == 401:
        return OpError(ErrorCode.UNAVAILABLE, f"obs-srv rejected the token: {detail}")
    return OpError(code or ErrorCode.UNAVAILABLE, detail)


_client: httpx.AsyncClient | None = None
_client_loop: asyncio.AbstractEventLoop | None = None


def _get_client() -> httpx.AsyncClient:
    """Return a shared HTTP client for the running event loop, with env proxies disabled."""
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is not None and (_client.is_closed or _client_loop is not loop or _client_loop.is_closed()):
        _client = None
        _client_loop = None
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=TIMEOUT_SECONDS,
            follow_redirects=False,
            trust_env=False,
        )
        _client_loop = loop
    return _client


async def aclose() -> None:
    """Close and clear the shared obs-srv HTTP client."""
    global _client, _client_loop
    client = _client
    loop = _client_loop
    _client = None
    _client_loop = None
    if client is not None and not client.is_closed and (loop is None or not loop.is_closed()):
        await client.aclose()


async def call(config: Any, route: str, body: dict[str, Any], what: str) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {read_token(config.token, config.token_file)}"}
    if config.vault_name:
        headers["Obs-Vault"] = config.vault_name
    try:
        client = _get_client()
        response = await client.post(
            f"{config.obs_url}{route}", json=body, headers=headers, timeout=TIMEOUT_SECONDS,
        )
    except httpx.TimeoutException:
        raise OpError(ErrorCode.UNAVAILABLE, f"obs-srv did not answer {what} within {int(TIMEOUT_SECONDS)} s"
                      + ("; the write may or may not have happened: read the note before trying again"
                         if route == "/v1/apply" else "")) from None
    except httpx.HTTPError as exc:
        raise OpError(ErrorCode.UNAVAILABLE, f"obs-srv is unreachable for {what}: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise _refusal(response, what, confined=bool(config.root))
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise OpError(ErrorCode.UNAVAILABLE, f"obs-srv answered {what} with something that is not a JSON object")
    return data


_ENCODED_SEPARATOR = re.compile(r"%(?:2e|2f|5c)", re.IGNORECASE)
NESTED_ROOT_FETCH = 30  # a root below a top-level folder cannot be asked of obs-srv: fetch wide, keep what is inside


def unsafe_problem(raw: str) -> str | None:
    """Why a vault-relative path is refused beyond the plain path rules (it must be checked before it is scoped
    to the root): an encoded dot or separator, a control character, or a Unicode form that folds into a
    separator or ``..``."""
    if _ENCODED_SEPARATOR.search(raw):
        return "must not contain an encoded dot or separator"
    if any(ord(c) < 32 or c == "\x7f" for c in raw):
        return "must not contain control characters"
    folded = unicodedata.normalize("NFKC", raw)
    if folded != raw and ("\\" in folded or folded.count("/") != raw.count("/")
                          or any(part in ("", ".", "..") for part in folded.split("/"))):
        return "must not fold into a separator or .. parts"
    return None


def root_parts(config: Any) -> tuple[str, ...]:
    return PurePosixPath(config.root).parts if config.root else ()


def scoped(config: Any, rel: PurePosixPath) -> PurePosixPath:
    """The path obs-srv sees: the root's prefix plus ``rel``. ``OpError`` unless the result is inside the root."""
    if not config.root:
        return rel
    full = PurePosixPath(config.root) / rel
    parts = root_parts(config)
    if full.parts[:len(parts)] != parts or any(part in ("", ".", "..") for part in rel.parts) or rel.is_absolute():
        raise OpError(ErrorCode.FORBIDDEN, f"{rel} leaves the vault root")
    return full


def unscoped(config: Any, path: Any) -> str | None:
    """A path obs-srv returned, without the root's prefix; None when it is not strictly inside the root."""
    if not config.root:
        return path if isinstance(path, str) else None
    if not isinstance(path, str) or "\0" in path:
        return None
    parts = root_parts(config)
    given = PurePosixPath(path)
    if given.is_absolute() or ".." in given.parts or given.parts[:len(parts)] != parts or len(given.parts) <= len(parts):
        return None
    return PurePosixPath(*given.parts[len(parts):]).as_posix()


async def probe(config: Any) -> None:
    """One check when the setting is saved: obs-srv answers, the token is accepted and the root folder exists.
    ``OpError`` otherwise (no fallback to another backend)."""
    if not config.root:
        await call(config, "/v1/search", {"query": "probe", "limit": 1}, "probe")
        return
    data = await call(config, "/v1/folders", {"prefix": config.root}, "probe")
    folders = data.get("folders")
    if not isinstance(folders, list) or not any(isinstance(f, dict) and f.get("path") == config.root
                                                for f in folders):
        raise OpError(ErrorCode.NOT_FOUND, f"the vault root {config.root} does not exist in obs-srv")


async def search(config: Any, words: list[str], query: str, limit: int, *, snippet_chars: int) -> dict[str, Any]:
    parts = root_parts(config)
    body: dict[str, Any] = {"query": query, "limit": limit}
    if parts:
        # The top-level folder is a space for obs-srv; whatever it still returns is filtered below.
        body["spaces"] = [parts[0]]
        if len(parts) > 1:
            body["limit"] = max(limit, NESTED_ROOT_FETCH)
    data = await call(config, "/v1/search", body, "search")
    hits = data.get("hits") or []
    dropped = 0
    if parts:
        kept = []
        for hit in hits:
            inside = unscoped(config, hit.get("path")) if isinstance(hit, dict) else None
            # A key bound to several vaults can fan a search out: only the named vault's hits stay.
            if inside is not None and config.vault_name and hit.get("vault") not in (None, config.vault_name):
                inside = None
            if inside is not None:
                kept.append({**hit, "path": inside})
        dropped = len(hits) - len(kept)
        hits = kept
    results = []
    for hit in hits[:limit]:
        item = {"path": hit["path"], "words": int(hit.get("matched_terms") or 0), "hits": int(hit.get("matched_terms") or 0),
                "snippet": re.sub(r"\s+", " ", str(hit.get("snippet") or "")).strip()[:snippet_chars]}
        if hit.get("untrusted"):
            item["untrusted"] = True
        results.append(item)
    total = int(data.get("total", len(results)))
    if parts:
        # Only what is inside the root counts. obs-srv's total is trusted only when it filtered by the root's own
        # space and nothing came back from elsewhere; otherwise only the fetched, filtered hits are known.
        total = total if len(parts) == 1 and dropped == 0 else len(hits)
    return {"results": results, "matches": total, "scanned": total, "truncated": total > len(results)}


async def read(config: Any, rel: PurePosixPath, *, max_bytes: int) -> dict[str, Any]:
    asked = scoped(config, rel)
    data = await call(config, "/v1/read", {"paths": [asked.as_posix()]}, "read")
    found = (data.get("results") or [None])[0]
    if not isinstance(found, dict) or not isinstance(found.get("content"), str) or not found.get("sha256"):
        raise OpError(ErrorCode.UNAVAILABLE, "obs-srv answered the read with no note")
    if config.root:
        # obs-srv may resolve a name to a note elsewhere in the vault: nothing outside the root is handed on.
        inside = unscoped(config, found.get("path") or asked.as_posix())
        if inside is None:
            raise OpError(ErrorCode.FORBIDDEN, f"{rel} resolves outside the vault root")
        found = {**found, "path": inside}
    raw = found["content"].encode("utf-8")
    size = int(found.get("size") or len(raw))
    result = {"path": found.get("path") or rel.as_posix(), "sha256": found["sha256"], "bytes": size,
              "content": raw[:max_bytes].decode("utf-8", errors="ignore"),
              "truncated": size > max_bytes or len(raw) > max_bytes or bool(found.get("truncated"))}
    if found.get("untrusted"):
        result["untrusted"] = True
    return result


async def write(config: Any, rel: PurePosixPath, content: str, expected_sha256: str | None, reason: str) -> dict[str, Any]:
    data = await call(config, "/v1/apply", {"ops": [{"op": "write", "path": scoped(config, rel).as_posix(), "content": content,
                                                      "sha256": expected_sha256 or ""}], "reason": reason}, "write")
    done = (data.get("results") or [None])[0]
    if not isinstance(done, dict) or not done.get("sha256"):
        raise OpError(ErrorCode.UNAVAILABLE, "obs-srv answered the write with no result: read the note before "
                                             "trying again")
    return {"sha256": done["sha256"], "commit": data.get("commit") or None}
