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


class Undecided(OpError):
    """A write whose outcome is not known: the request may have reached obs-srv (a timeout, a connection lost
    after sending, a 5xx or an answer that is not JSON). Look at its history before trying again."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.UNAVAILABLE, message)


class Transient(OpError):
    """A refusal that is certain not to have written anything and may pass: the connection was never made, or
    obs-srv said to slow down (429). The same write can be tried again later."""


class TokenRejected(OpError):
    """obs-srv answered 401: the token is wrong. A definite failure, nothing was written."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.UNAVAILABLE, message)


class WriteScopeRefused(OpError):
    """obs-srv answered 403 because the key may not write that space; ``writable_spaces`` are the space names the
    server said it may write. A definite refusal: nothing was written, and asking again cannot change it."""

    def __init__(self, message: str, writable_spaces: tuple[str, ...]) -> None:
        super().__init__(ErrorCode.FORBIDDEN, message)
        self.writable_spaces = writable_spaces


_SPACE = r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}"
_WRITABLE = re.compile(rf"it may write: ({_SPACE}(?:, ?{_SPACE}){{0,9}})\s*$")


def _writable_spaces(message: str) -> tuple[str, ...]:
    """The space names after ``it may write:`` in a write-scope refusal; empty unless the whole tail is a plain list
    of space names (anything else, such as a path, is not quoted)."""
    found = _WRITABLE.search(message.strip())
    return tuple(name.strip() for name in found.group(1).split(",")) if found else ()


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
    # The writable spaces are read from the server's own text before any reduction below, and only plain space
    # names survive (a key's write scope is not a note path).
    spaces = _writable_spaces(message) if response.status_code == 403 else ()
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
        return TokenRejected(f"obs-srv rejected the token: {detail}")
    if status == 429:
        return Transient(ErrorCode.RATE_LIMITED, detail)
    if status == 403 and spaces:
        return WriteScopeRefused(detail, spaces)
    if status >= 500 and what == "write":
        return Undecided(detail)
    return OpError(code or ErrorCode.UNAVAILABLE, detail)


class ScopeRefused(OpError):
    """A request refused before it was sent: its path leaves the vault root, or the scope is not configured."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorCode.FORBIDDEN, message)


def _inside(config: Any, raw: Any) -> str:
    """A vault-relative path as obs-srv sees it (the root's prefix joined). ``ScopeRefused`` unless it is a plain
    relative path that stays inside the root."""
    if not isinstance(raw, str) or not raw or "\0" in raw or raw.startswith("/") or unsafe_problem(raw):
        raise ScopeRefused("the path is not a plain vault-relative path")
    rel = PurePosixPath(raw)
    if any(part in ("", ".", "..") for part in raw.split("/")):
        raise ScopeRefused("the path leaves the vault root")
    try:
        return scoped(config, rel).as_posix()
    except OpError:
        raise ScopeRefused("the path leaves the vault root") from None


# The request fields Looper sends per route, and the fields of a write operation: anything else is refused before
# a request, so a field that carries a target path (a move's ``to``) cannot bypass the root.
ROUTE_FIELDS: dict[str, frozenset[str]] = {
    "/v1/search": frozenset({"query", "limit", "under"}), "/v1/folders": frozenset(), "/v1/read": frozenset({"paths"}),
    "/v1/apply": frozenset({"ops", "reason"}), "/v1/history": frozenset({"path", "limit"}),
    "/v1/history/read": frozenset({"path", "commit"})}
WRITE_OP_FIELDS = frozenset({"op", "path", "content", "sha256"})


def _confine(config: Any, route: str, body: dict[str, Any] | None) -> dict[str, Any] | None:
    """The request body obs-srv gets, built from a body whose paths are relative to the vault root. This is the one
    place paths are joined to the root: a route not listed here is not sent, a path outside the root or a scope
    that is not configured is refused before any request."""
    if not config.root and not config.whole_vault:
        raise ScopeRefused("the obs-srv scope is not configured")
    if route == "/v1/status":
        return None
    if body is None:
        raise ScopeRefused(f"obs-srv route {route} needs a request body")
    allowed = ROUTE_FIELDS.get(route)
    if allowed is None:
        raise ScopeRefused(f"obs-srv route {route} is not one Looper sends")
    if extra := set(body) - allowed:
        raise ScopeRefused(f"obs-srv route {route} does not take {sorted(extra)[0]}")
    out = {key: value for key, value in body.items() if key != "under"}
    if route == "/v1/search":
        folders = [_inside(config, folder) for folder in body.get("under") or []]
        spaces = {PurePosixPath(folder).parts[0] for folder in folders} or (
            {root_parts(config)[0]} if config.root else set())
        if spaces:
            out["spaces"] = sorted(spaces)
    elif route == "/v1/folders":
        if not config.root:
            raise ScopeRefused("the folder check needs a vault root")
        out = {"prefix": config.root}
    elif route == "/v1/read":
        out["paths"] = [_inside(config, path) for path in body.get("paths") or []]
    elif route == "/v1/apply":
        ops = []
        for op in body.get("ops") or []:
            if not isinstance(op, dict) or op.get("op") != "write" or set(op) - WRITE_OP_FIELDS:
                raise ScopeRefused("obs-srv takes only plain write operations from Looper")
            ops.append({**op, "path": _inside(config, op.get("path"))})
        out["ops"] = ops
    elif route in ("/v1/history", "/v1/history/read"):
        out["path"] = _inside(config, body.get("path"))
    else:
        raise ScopeRefused(f"obs-srv route {route} is not one Looper sends")
    return out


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


async def call(config: Any, route: str, body: dict[str, Any] | None, what: str) -> dict[str, Any]:
    """The only egress to obs-srv: every request of every module is sent here. ``body`` holds paths relative to
    the vault root (a search names its folders in ``under``); they are joined to the root and refused outside it
    before anything is sent. A POST with ``body``, or a GET for obs-srv's status route."""
    sent = _confine(config, route, body)
    headers = {"Authorization": f"Bearer {read_token(config.token, config.token_file)}"}
    if config.vault_name:
        headers["Obs-Vault"] = config.vault_name
    writing = route == "/v1/apply"
    try:
        client = _get_client()
        if sent is None:
            response = await client.get(f"{config.obs_url}{route}", headers=headers, timeout=TIMEOUT_SECONDS)
        else:
            response = await client.post(
                f"{config.obs_url}{route}", json=sent, headers=headers, timeout=TIMEOUT_SECONDS,
            )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        # The request was never sent: nothing was written.
        raise Transient(ErrorCode.UNAVAILABLE, f"obs-srv is unreachable for {what}: {type(exc).__name__}") from None
    except httpx.TimeoutException:
        message = f"obs-srv did not answer {what} within {int(TIMEOUT_SECONDS)} s"
        if writing:
            raise Undecided(message + "; the write may or may not have happened: read the note before trying "
                                      "again") from None
        raise OpError(ErrorCode.UNAVAILABLE, message) from None
    except httpx.HTTPError as exc:
        message = f"obs-srv is unreachable for {what}: {type(exc).__name__}"
        if writing:
            raise Undecided(message) from None  # the connection may have dropped after the request was sent
        raise OpError(ErrorCode.UNAVAILABLE, message) from None
    if response.status_code != 200:
        raise _refusal(response, what, confined=bool(config.root))
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        message = f"obs-srv answered {what} with something that is not a JSON object"
        raise (Undecided(message) if writing else OpError(ErrorCode.UNAVAILABLE, message))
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
    data = await call(config, "/v1/folders", {}, "probe")
    folders = data.get("folders")
    if not isinstance(folders, list) or not any(isinstance(f, dict) and f.get("path") == config.root
                                                for f in folders):
        raise OpError(ErrorCode.NOT_FOUND, f"the vault root {config.root} does not exist in obs-srv")


SEARCH_MAX_HITS = 200  # obs-srv's own maximum number of hits per search


async def search(config: Any, words: list[str], query: str, limit: int, *, snippet_chars: int,
                 under: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Search the vault. ``under`` names folders (relative to the root): obs-srv narrows the search to their
    top-level spaces, and the deeper folder filter is applied here to every hit it returns (it has no folder filter
    below a space), so the hits are asked for up to its maximum and ``truncated`` says when more existed than were
    returned."""
    parts = root_parts(config)
    body: dict[str, Any] = {"query": query, "limit": SEARCH_MAX_HITS if under else limit}
    if under:
        body["under"] = list(under)
    elif parts and len(parts) > 1:
        body["limit"] = max(limit, NESTED_ROOT_FETCH)
    try:
        data = await call(config, "/v1/search", body, "search")
    except OpError as error:
        if under and error.code is ErrorCode.INVALID and "unknown space" in str(error):
            return {"results": [], "matches": 0, "scanned": 0, "truncated": False}  # no such space: no notes there
        raise
    hits = data.get("hits") or []
    sent = len(hits)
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
    if under:
        hits = [hit for hit in hits if any(PurePosixPath(str(hit.get("path", ""))).is_relative_to(folder)
                                           for folder in under)]
    results = []
    for hit in hits[:limit]:
        item = {"path": hit["path"], "words": int(hit.get("matched_terms") or 0), "hits": int(hit.get("matched_terms") or 0),
                "snippet": re.sub(r"\s+", " ", str(hit.get("snippet") or "")).strip()[:snippet_chars]}
        if hit.get("untrusted"):
            item["untrusted"] = True
        results.append(item)
    if under:
        total = len(hits)
        more = sent >= SEARCH_MAX_HITS and int(data.get("total", sent)) > sent
        return {"results": results, "matches": total, "scanned": sent, "truncated": total > len(results) or more}
    total = int(data.get("total", len(results)))
    if parts:
        # Only what is inside the root counts. obs-srv's total is trusted only when it filtered by the root's own
        # space and nothing came back from elsewhere; otherwise only the fetched, filtered hits are known.
        total = total if len(parts) == 1 and dropped == 0 else len(hits)
    return {"results": results, "matches": total, "scanned": total, "truncated": total > len(results)}


async def read(config: Any, rel: PurePosixPath, *, max_bytes: int) -> dict[str, Any]:
    asked = scoped(config, rel)  # for the answer check below; the egress joins the root again from ``rel``
    data = await call(config, "/v1/read", {"paths": [rel.as_posix()]}, "read")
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
    data = await call(config, "/v1/apply", {"ops": [{"op": "write", "path": rel.as_posix(), "content": content,
                                                      "sha256": expected_sha256 or ""}], "reason": reason}, "write")
    done = (data.get("results") or [None])[0]
    if not isinstance(done, dict) or not done.get("sha256"):
        raise Undecided("obs-srv answered the write with no result: read the note before trying again")
    return {"sha256": done["sha256"], "commit": data.get("commit") or None}


class Note:
    """One note as obs-srv holds it: its bytes and sha256, or ``data`` None when it does not exist."""

    __slots__ = ("data", "sha256")

    def __init__(self, data: bytes | None, sha256: str | None) -> None:
        self.data, self.sha256 = data, sha256


async def read_note(config: Any, path: str) -> Note:
    """The whole note (not cut at the tool's 64 KiB); a missing note is ``Note(None, None)``. ``ValueError`` when
    obs-srv cut the content short. obs-srv resolves a name it cannot find as a link (another case, a path suffix, an
    alias): an answer for a different path than the one asked is the same as a missing note."""
    asked = _inside(config, path)
    try:
        data = await call(config, "/v1/read", {"paths": [path]}, "read")
    except OpError as exc:
        if exc.code is ErrorCode.NOT_FOUND:
            return Note(None, None)
        raise
    found = (data.get("results") or [None])[0]
    if not isinstance(found, dict) or not isinstance(found.get("content"), str) or not found.get("sha256"):
        raise OpError(ErrorCode.UNAVAILABLE, "obs-srv answered the read with no note")
    if found.get("path") != asked:
        return Note(None, None)
    if found.get("truncated"):
        raise ValueError("obs-srv cut the note short")
    return Note(found["content"].encode("utf-8"), found["sha256"])


async def apply_writes(config: Any, files: list[tuple[str, str, str | None]], reason: str) -> str | None:
    """Write several notes in one ``/v1/apply`` (one commit, all or nothing): ``(path, content, expected sha256 or
    None to create)``. The commit id; not retried."""
    ops = [{"op": "write", "path": path, "content": content, "sha256": expected or ""}
           for path, content, expected in files]
    data = await call(config, "/v1/apply", {"ops": ops, "reason": reason}, "write")
    results = data.get("results")
    if not isinstance(results, list) or len(results) != len(ops):
        raise Undecided("obs-srv answered the write with no result: read the notes before trying again")
    return data.get("commit") or None


async def history(config: Any, path: str, limit: int = 50) -> list[dict[str, Any]]:
    """The commits that touched ``path``, newest first: ``hash``, ``subject`` and ``change`` (A, M, D, R); empty for a
    path that has never been written."""
    try:
        data = await call(config, "/v1/history", {"path": path, "limit": limit}, "history")
    except OpError as exc:
        if exc.code is ErrorCode.NOT_FOUND:
            return []  # obs-srv answers 404 for a path no commit has touched: nothing was written there
        raise
    entries = data.get("entries")
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


async def history_read(config: Any, path: str, commit: str) -> Note:
    """The note as it was at ``commit``."""
    data = await call(config, "/v1/history/read", {"path": path, "commit": commit}, "history read")
    if not isinstance(data.get("content"), str):
        raise OpError(ErrorCode.UNAVAILABLE, "obs-srv answered the history read with no note")
    content = data["content"].encode("utf-8")
    return Note(content, data.get("sha256"))


async def status(config: Any) -> dict[str, Any]:
    """obs-srv's answer about the configured vault (it needs the token and, when set, the vault name)."""
    return await call(config, "/v1/status", None, "vault status")
