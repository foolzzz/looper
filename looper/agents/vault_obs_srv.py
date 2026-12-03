"""The obs-srv backend of the knowledge vault: search, read and write over its REST API.

obs-srv (a headless HTTP service for an Obsidian-compatible vault) owns the files and makes its own git commit
for each write, so Looper keeps only its policies (project switch, writable folders, quotas) and maps the three
calls to ``/v1/search``, ``/v1/read`` and ``/v1/apply``. Writes are never retried.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import httpx

from .ops import ErrorCode, OpError

BACKEND = "obs-srv"
TIMEOUT_SECONDS = 15.0
TOKEN_MAX_BYTES = 4096


def check_url(raw: Any) -> str:
    """The base URL, without a trailing slash; ``ValueError`` unless it is an http(s) URL with a host."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("obs_srv_url must be a string")
    parts = urlsplit(raw.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError("obs_srv_url must be an http(s) URL with a host and no credentials")
    if parts.query or parts.fragment:
        raise ValueError("obs_srv_url must have no query or fragment")
    return raw.strip().rstrip("/")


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


def _refusal(response: httpx.Response, what: str) -> OpError:
    if (needed := _vault_required(response)) is not None:
        return needed
    try:
        message = str(response.json()["error"]["message"])[:300]
    except (ValueError, KeyError, TypeError):
        message = ""
    detail = f"obs-srv {what}: {message}" if message else f"obs-srv {what} (HTTP {response.status_code})"
    status = response.status_code
    code = {400: ErrorCode.INVALID, 403: ErrorCode.FORBIDDEN, 404: ErrorCode.NOT_FOUND,
            409: ErrorCode.CONFLICT, 429: ErrorCode.RATE_LIMITED}.get(status)
    if status == 401:
        return TokenRejected(f"obs-srv rejected the token: {detail}")
    if status == 429:
        return Transient(ErrorCode.RATE_LIMITED, detail)
    if status == 403 and (spaces := _writable_spaces(message)):
        return WriteScopeRefused(detail, spaces)
    if status >= 500 and what == "write":
        return Undecided(detail)
    return OpError(code or ErrorCode.UNAVAILABLE, detail)


async def call(config: Any, route: str, body: dict[str, Any] | None, what: str) -> dict[str, Any]:
    """One request: a POST with ``body``, or a GET when ``body`` is None (obs-srv's status route)."""
    headers = {"Authorization": f"Bearer {read_token(config.token, config.token_file)}"}
    if config.vault_name:
        headers["Obs-Vault"] = config.vault_name
    writing = route == "/v1/apply"
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False) as client:
            if body is None:
                response = await client.get(f"{config.obs_url}{route}", headers=headers)
            else:
                response = await client.post(f"{config.obs_url}{route}", json=body, headers=headers)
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
        raise _refusal(response, what)
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        message = f"obs-srv answered {what} with something that is not a JSON object"
        raise (Undecided(message) if writing else OpError(ErrorCode.UNAVAILABLE, message))
    return data


SEARCH_MAX_HITS = 200  # obs-srv's own maximum number of hits per search


async def search(config: Any, words: list[str], query: str, limit: int, *, snippet_chars: int,
                 under: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Search the vault. ``under`` names folders: obs-srv narrows the search to their top-level spaces, and the
    deeper folder filter is applied here to every hit it returns (it has no folder filter below a space), so the
    hits are asked for up to its maximum and ``truncated`` says when more existed than were returned."""
    body: dict[str, Any] = {"query": query, "limit": SEARCH_MAX_HITS if under else limit}
    if under:
        body["spaces"] = sorted({PurePosixPath(folder).parts[0] for folder in under})
    try:
        data = await call(config, "/v1/search", body, "search")
    except OpError as error:
        if under and error.code is ErrorCode.INVALID and "unknown space" in str(error):
            return {"results": [], "matches": 0, "scanned": 0, "truncated": False}  # no such space: no notes there
        raise
    hits = data.get("hits") or []
    sent = len(hits)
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
    return {"results": results, "matches": total, "scanned": total, "truncated": total > len(results)}


async def read(config: Any, rel: PurePosixPath, *, max_bytes: int) -> dict[str, Any]:
    data = await call(config, "/v1/read", {"paths": [rel.as_posix()]}, "read")
    found = (data.get("results") or [None])[0]
    if not isinstance(found, dict) or not isinstance(found.get("content"), str) or not found.get("sha256"):
        raise OpError(ErrorCode.UNAVAILABLE, "obs-srv answered the read with no note")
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
    obs-srv cut the content short."""
    try:
        data = await call(config, "/v1/read", {"paths": [path]}, "read")
    except OpError as exc:
        if exc.code is ErrorCode.NOT_FOUND:
            return Note(None, None)
        raise
    found = (data.get("results") or [None])[0]
    if not isinstance(found, dict) or not isinstance(found.get("content"), str) or not found.get("sha256"):
        raise OpError(ErrorCode.UNAVAILABLE, "obs-srv answered the read with no note")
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
    """The commits that touched ``path``, newest first: ``hash``, ``subject`` and ``change`` (A, M, D, R)."""
    data = await call(config, "/v1/history", {"path": path, "limit": limit}, "history")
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
