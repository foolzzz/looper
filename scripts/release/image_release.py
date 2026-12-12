#!/usr/bin/env python3
"""Choose and check the GHCR image published with a Looper release.

The release workflow and the one-time bootstrap workflow call this module.
Tests call the functions with fixture data. Standard library only.

The image repository, package name and bootstrap tag prefix are fixed.
Nothing here changes package visibility, creates a GitHub Release, or moves
the mutable image tag. Callers do those steps only after the decisions below
say so.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

REPOSITORY = "foolzzz/looper"
OWNER = "foolzzz"
PACKAGE = "looper"
REGISTRY = "ghcr.io"
IMAGE = f"{REGISTRY}/{REPOSITORY}"
BOOTSTRAP_PREFIX = "bootstrap-"
FIRST_IMAGE_VERSION = (2, 15, 66)
API = "https://api.github.com"
API_VERSION = "2026-03-10"
PACKAGE_SETTINGS_PATH = (
    "Packages → looper → Package settings → Danger Zone → Change visibility → Public"
)
REPOSITORY_LINK_CHECK = (
    "Confirm the repository link (Connect repository → foolzzz/looper) "
    "and Actions access for this repository."
)
RERUN_STEPS = (
    "Rerun the same version from the Actions tab: open the Release workflow, "
    "use Run workflow, and enter the same tag. The rerun reuses the verified "
    "digest and refuses a version tag that would point at another digest."
)
BOOTSTRAP_FIRST = (
    "The package does not exist yet. Dispatch the bootstrap workflow from the "
    "default branch, then ask an administrator to make the package public, "
    "before publishing an image release."
)
MOVABLE_LATEST_SENTENCE = "The latest tag is movable."
PERMANENTLY_PUBLIC_SENTENCE = "The package is permanently public."

_FORMAL_TAG = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_RECORD_NAME = re.compile(r"^looper-(?:image|bootstrap)-digest-[A-Za-z0-9._-]+$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_VERSION_TEXT = re.compile(r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_FULL_REF = re.compile(r"^refs/(?:heads|tags)/[A-Za-z0-9][A-Za-z0-9._/-]*$")
_SHORT_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_DEFAULT_DISPATCH_REF = "refs/heads/main"

OCI_INDEX_MEDIA = "application/vnd.oci.image.index.v1+json"
INDEX_TYPES = {
    OCI_INDEX_MEDIA,
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
REQUIRED_PLATFORMS = ("linux/amd64", "linux/arm64")
_ATTESTATION = "attestation-manifest"


class ReleaseFailure(Exception):
    """A release or bootstrap check failed.

    ``kind`` is auth, permission, query, network, missing, expired, private,
    digest, predecessor or guard.
    """

    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(message)


@dataclass(frozen=True)
class HttpResult:
    status: int
    headers: dict[str, str]
    body: bytes


class Transport:
    """HTTP. Implementations must not add credentials the caller did not pass."""

    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
    ) -> HttpResult:
        raise NotImplementedError


class _RedirectRefused(urllib.request.HTTPRedirectHandler):
    """Return a redirect to the caller. Never request the Location target."""

    def http_error_302(self, req, fp, code, msg, headers):  # noqa: ARG002
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class UrllibTransport(Transport):
    """HTTP that does not follow redirects.

    An authenticated GitHub response must not be replayed, header included,
    against the host named by Location. Callers fetch that URL themselves
    and only when they have removed credentials.
    """

    def __init__(self, timeout: float = 60) -> None:
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_RedirectRefused())

    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
    ) -> HttpResult:
        request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw_headers = {key.lower(): value for key, value in response.headers.items()}
                return HttpResult(response.status, raw_headers, response.read())
        except urllib.error.HTTPError as exc:
            raw_headers = {key.lower(): value for key, value in exc.headers.items()} if exc.headers else {}
            return HttpResult(exc.code, raw_headers, exc.read())
        except urllib.error.URLError as exc:
            raise ReleaseFailure("network", f"network error talking to {url.split('?')[0]}: {exc.reason}") from exc
        except TimeoutError as exc:
            raise ReleaseFailure("network", f"timed out talking to {url.split('?')[0]}") from exc


@dataclass(frozen=True)
class ImageTag:
    name: str
    digest: str


@dataclass(frozen=True)
class PublishedRelease:
    version: tuple[int, int, int]
    draft: bool
    prerelease: bool


@dataclass(frozen=True)
class RegistryState:
    tags: tuple[ImageTag, ...]
    releases: tuple[PublishedRelease, ...]
    visibility: str | None
    repository: str | None
    package_missing: bool
    error_kind: str | None
    error_message: str


@dataclass(frozen=True)
class Baseline:
    first_image_version: tuple[int, int, int]
    wheel_version: tuple[int, int, int]
    url: str
    sha256: str


@dataclass(frozen=True)
class Predecessor:
    source: str
    digest: str = ""
    wheel_url: str = ""
    wheel_sha256: str = ""
    wheel_version: str = ""


@dataclass(frozen=True)
class PublicationPlan:
    """What to do before any image build or registry push.

    ``build`` means the version tag and the recorded digest are both absent.
    ``reuse`` means the tag already points at the recorded digest.
    ``reattach`` means the recorded digest is known and the tag is absent.
    A tag with no verified record is a refusal, not ``reuse``.
    """

    action: str
    digest: str = ""


@dataclass(frozen=True)
class RecordSource:
    """The only workflow run that may supply a publication record.

    ``ref`` and ``revision`` are the release target: a full ref and the
    40-character commit it must name. ``dispatch_ref`` is the full ref of a
    workflow_dispatch from the default branch. That run's execution ref is
    the full ref it wrote into the publication record, not the target ref.
    """

    workflow: str
    events: frozenset[str]
    ref: str
    revision: str
    dispatch_ref: str = _DEFAULT_DISPATCH_REF


@dataclass(frozen=True)
class RecordedPublication:
    """A provenance-checked record, or a typed absence.

    ``found`` carries the index digest. ``missing`` means no artifact of this
    name exists. An expired match and a lookup failure are raised instead,
    so a caller cannot treat them as permission to build.
    """

    outcome: str
    digest: str = ""


_RELEASE_WORKFLOW = ".github/workflows/release.yml"
_BOOTSTRAP_WORKFLOW = ".github/workflows/docker-bootstrap.yml"
_WORKFLOW_EVENTS = {
    _RELEASE_WORKFLOW: frozenset({"push", "workflow_dispatch"}),
    _BOOTSTRAP_WORKFLOW: frozenset({"workflow_dispatch"}),
}
_REDIRECT_STATUS = frozenset({301, 302, 303, 307, 308})


@dataclass(frozen=True)
class VisibilityDecision:
    visibility: str
    push_allowed: bool
    release_allowed: bool


def parse_version(value: str) -> tuple[int, int, int]:
    match = _VERSION_TEXT.fullmatch(value.strip())
    if not match:
        raise ReleaseFailure("query", f"version must look like X.Y.Z, got {value!r}")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def format_version(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def parse_formal_version(tag: str) -> tuple[int, int, int] | None:
    match = _FORMAL_TAG.fullmatch(tag)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def normalize_digest(value: str) -> str | None:
    text = value.strip().lower()
    if _DIGEST.fullmatch(text):
        return text
    if re.fullmatch(r"[0-9a-f]{64}", text):
        return "sha256:" + text
    return None


def excludes_bootstrap(tag: str) -> bool:
    """True when ``tag`` is a bootstrap image tag and cannot be a predecessor."""
    return tag.startswith(BOOTSTRAP_PREFIX)


def expected_sha_matches(expected_sha: str, github_sha: str) -> bool:
    """True only when the dispatch input is the full lowercase SHA of this commit."""
    if not _SHA.fullmatch(expected_sha or ""):
        return False
    return expected_sha == github_sha


def accepted_predecessor_version(tag: str, candidate: tuple[int, int, int]) -> tuple[int, int, int] | None:
    """Version of a GHCR tag that may be the previous formal image.

    Bootstrap tags, ``latest``, the candidate itself, non-version tags and
    versions that are not strictly earlier are excluded. The bootstrap
    exclusion runs before a version is read, including when the text after
    the bootstrap prefix is itself ``vX.Y.Z``.
    """
    if excludes_bootstrap(tag) or tag == "latest":
        return None
    version = parse_formal_version(tag)
    if version is None and tag.startswith(BOOTSTRAP_PREFIX):
        version = parse_formal_version(tag[len(BOOTSTRAP_PREFIX) :])
    if version is None or version >= candidate:
        return None
    return version


def image_release_enabled(version: tuple[int, int, int]) -> bool:
    return version >= FIRST_IMAGE_VERSION


def baseline_source_for(version: tuple[int, int, int]) -> str:
    if version < FIRST_IMAGE_VERSION:
        return "none"
    if version == FIRST_IMAGE_VERSION:
        return "wheel"
    return "ghcr"


def _header(headers: Mapping[str, str], name: str) -> str:
    folded = {key.lower(): value for key, value in headers.items()}
    return folded.get(name.lower(), "")


def _error_kind_for_status(status: int, body: bytes) -> tuple[str, str]:
    text = body.decode("utf-8", errors="replace")[:500]
    if status == 401:
        return "auth", f"GitHub API authentication failed (HTTP {status})"
    if status == 403 and ("rate limit" in text.lower() or "secondary rate" in text.lower()):
        return "query", f"GitHub API rate limit (HTTP {status})"
    if status == 403:
        return "permission", f"GitHub API permission denied (HTTP {status})"
    return "query", f"GitHub API query failed (HTTP {status})"


def _forbidden_url_character(url: str) -> bool:
    """True when the raw URL contains whitespace or an ASCII control character.

    ``urlsplit`` drops those characters, so a check after parsing can accept a
    string that is not the URL the transport will request.
    """
    return any(ord(character) < 32 or ord(character) == 127 or character.isspace() for character in url)


def _ascii_repository_id(value: str) -> bool:
    return bool(value) and value[0] != "0" and all("0" <= character <= "9" for character in value)


def _canonical_path_segments(path: str) -> tuple[str, ...] | None:
    """Decoded path segments, or None when a segment is empty, ``.`` or ``..``."""
    if not path.startswith("/"):
        return None
    segments: list[str] = []
    for raw in path.split("/")[1:]:
        if raw in {"", ".", ".."}:
            return None
        segment = unquote(raw)
        if segment in {"", ".", ".."} or any(
            ord(character) < 32 or ord(character) == 127 or character.isspace() or character in {"/", "%", "\\"}
            for character in segment
        ):
            return None
        segments.append(segment)
    return tuple(segments)


@dataclass(frozen=True)
class _GitHubCollection:
    """Parsed owner/repository or package identity, plus the collection tail."""

    form: str
    owner: str = ""
    repository: str = ""
    repository_id: str = ""
    package_type: str = ""
    package_name: str = ""
    tail: tuple[str, ...] = ()


def _collection_from_segments(segments: tuple[str, ...]) -> _GitHubCollection | None:
    if len(segments) >= 3 and segments[0] == "repos":
        return _GitHubCollection("named", owner=segments[1], repository=segments[2], tail=segments[3:])
    if len(segments) >= 2 and segments[0] == "repositories" and _ascii_repository_id(segments[1]):
        return _GitHubCollection("numeric", repository_id=segments[1], tail=segments[2:])
    if len(segments) >= 5 and segments[0] == "users" and segments[2] == "packages":
        return _GitHubCollection(
            "package",
            owner=segments[1],
            package_type=segments[3],
            package_name=segments[4],
            tail=segments[5:],
        )
    if (
        len(segments) >= 5
        and segments[0] == "user"
        and _ascii_repository_id(segments[1])
        and segments[2] == "packages"
    ):
        return _GitHubCollection(
            "numeric_package",
            repository_id=segments[1],
            package_type=segments[3],
            package_name=segments[4],
            tail=segments[5:],
        )
    return None


def _api_origin_reason(url: str) -> str | None:
    if _forbidden_url_character(url):
        return "the link contains whitespace or a control character"
    parsed = urlsplit(url)
    if parsed.username is not None or parsed.password is not None:
        return "the link carries userinfo credentials"
    if parsed.fragment:
        return "the link carries a fragment"
    if parsed.scheme != "https":
        return "the link is not https"
    if parsed.netloc != urlsplit(API).netloc:
        return "the link host is not the GitHub API host"
    return None


def _parse_github_collection(url: str) -> tuple[_GitHubCollection | None, str | None]:
    origin = _api_origin_reason(url)
    if origin is not None:
        return None, origin
    segments = _canonical_path_segments(urlsplit(url).path)
    if segments is None:
        return None, "the link path is not canonical"
    collection = _collection_from_segments(segments)
    if collection is None:
        return None, "the link is not a repository or package collection"
    return collection, None


def _same_collection_reason(
    candidate: _GitHubCollection,
    collection: _GitHubCollection,
    pinned_repository_id: str | None,
) -> str | None:
    if candidate.tail != collection.tail:
        return "the link addresses a different collection"
    if candidate.form in ("package", "numeric_package") or collection.form in ("package", "numeric_package"):
        if (
            candidate.package_type != collection.package_type
            or candidate.package_name != collection.package_name
        ):
            return "the link addresses a different package"
        if candidate.form == "package" and collection.form == "package":
            if candidate.owner != collection.owner:
                return "the link addresses a different package"
            return None
        if candidate.form == "numeric_package" and collection.form == "numeric_package":
            if candidate.repository_id != collection.repository_id:
                return "the link addresses a different package"
            return None
        # GitHub rewrites /users/<owner>/packages/... to /user/<id>/packages/...
        # on the next page. That numeric user id must match the /users/<owner>
        # endpoint's id and stays pinned across later pages.
        if candidate.form == "numeric_package" and collection.form == "package":
            if pinned_repository_id is None:
                return "the link addresses a different package because its user id was not resolved"
            if candidate.repository_id != pinned_repository_id:
                return (
                    "the link addresses a different package owner "
                    f"{candidate.repository_id}, not the named owner {pinned_repository_id}"
                )
            return None
        return "the link addresses a different package"
    if candidate.form == "named" and collection.form == "named":
        if candidate.owner != collection.owner or candidate.repository != collection.repository:
            return "the link addresses a different repository"
        return None
    if candidate.form == "numeric" and collection.form == "numeric":
        if candidate.repository_id != collection.repository_id:
            return "the link addresses a different repository"
        return None
    # GitHub rewrites a named repository URL to /repositories/<id>/... on the
    # next page. That id must be the one the repository endpoint returned for
    # this owner and name. Later pages keep the pinned id.
    if candidate.form == "numeric" and collection.form == "named":
        if pinned_repository_id is None:
            return "the link addresses a different repository because its id was not resolved"
        if candidate.repository_id != pinned_repository_id:
            return (
                "the link addresses a different repository "
                f"{candidate.repository_id}, not the named repository {pinned_repository_id}"
            )
        return None
    return "the link addresses a different repository"


def _pagination_refusal(url: str, collection_url: str, pinned_repository_id: str | None) -> str | None:
    candidate, candidate_reason = _parse_github_collection(url)
    if candidate is None:
        return candidate_reason
    base, base_reason = _parse_github_collection(collection_url)
    if base is None:
        return base_reason
    return _same_collection_reason(candidate, base, pinned_repository_id)


def _numeric_repository_id(url: str) -> str | None:
    collection, reason = _parse_github_collection(url)
    if reason is not None or collection is None or collection.form not in ("numeric", "numeric_package"):
        return None
    return collection.repository_id


def _repository_endpoint(collection: _GitHubCollection) -> str:
    owner = quote(collection.owner, safe="")
    repository = quote(collection.repository, safe="")
    return f"{API}/repos/{owner}/{repository}"


def _user_endpoint(collection: _GitHubCollection) -> str:
    owner = quote(collection.owner, safe="")
    return f"{API}/users/{owner}"


def _canonical_repository_id(value: object) -> str | None:
    """Digit string for a GitHub repository id. The API field is an integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    text = str(value)
    if not _ascii_repository_id(text):
        return None
    return text


def _resolve_named_repository_id(
    transport: Transport,
    collection: _GitHubCollection,
    request_headers: Mapping[str, str],
    link: str,
) -> str:
    """Read this owner/name's id from the repository endpoint. Never guess it."""
    identity = f"{collection.owner}/{collection.repository}"
    try:
        status, _response_headers, payload = _get_json(transport, _repository_endpoint(collection), request_headers)
    except ReleaseFailure as exc:
        raise ReleaseFailure(
            exc.kind,
            f"refusing a pagination link {link!r}: cannot resolve repository {identity}: {exc}",
        ) from exc
    if status != 200:
        body = json.dumps(payload).encode() if payload is not None else b""
        kind, message = _error_kind_for_status(status, body)
        raise ReleaseFailure(
            kind,
            f"refusing a pagination link {link!r}: cannot resolve repository {identity}: {message}",
        )
    repository_id = _canonical_repository_id(payload.get("id")) if isinstance(payload, dict) else None
    if repository_id is None:
        raise ReleaseFailure(
            "query",
            f"refusing a pagination link {link!r}: cannot resolve repository {identity}: "
            "the repository endpoint returned no id",
        )
    return repository_id


def _resolve_named_user_id(
    transport: Transport,
    collection: _GitHubCollection,
    request_headers: Mapping[str, str],
    link: str,
) -> str:
    """Read this user's numeric id from the users endpoint. Never guess it."""
    identity = collection.owner
    try:
        status, _response_headers, payload = _get_json(transport, _user_endpoint(collection), request_headers)
    except ReleaseFailure as exc:
        raise ReleaseFailure(
            exc.kind,
            f"refusing a pagination link {link!r}: cannot resolve package owner {identity}: {exc}",
        ) from exc
    if status != 200:
        body = json.dumps(payload).encode() if payload is not None else b""
        kind, message = _error_kind_for_status(status, body)
        raise ReleaseFailure(
            kind,
            f"refusing a pagination link {link!r}: cannot resolve package owner {identity}: {message}",
        )
    user_id = _canonical_repository_id(payload.get("id")) if isinstance(payload, dict) else None
    if user_id is None:
        raise ReleaseFailure(
            "query",
            f"refusing a pagination link {link!r}: cannot resolve package owner {identity}: "
            "the user endpoint returned no id",
        )
    return user_id


def _repository_id_for_numeric_page(
    url: str,
    collection_url: str,
    pinned_repository_id: str | None,
    transport: Transport,
    request_headers: Mapping[str, str],
) -> str | None:
    """Resolve the named repository or user before accepting its first numeric page."""
    if pinned_repository_id is not None:
        return pinned_repository_id
    candidate, candidate_reason = _parse_github_collection(url)
    if candidate_reason is not None or candidate is None:
        return None
    base, base_reason = _parse_github_collection(collection_url)
    if base_reason is not None or base is None:
        return None
    if candidate.tail != base.tail:
        return None
    if candidate.form == "numeric" and base.form == "named":
        return _resolve_named_repository_id(transport, base, request_headers, url)
    if (
        candidate.form == "numeric_package"
        and base.form == "package"
        and candidate.package_type == base.package_type
        and candidate.package_name == base.package_name
    ):
        return _resolve_named_user_id(transport, base, request_headers, url)
    return None


def _next_link(
    response_headers: Mapping[str, str],
    collection_url: str,
    pinned_repository_id: str | None,
    transport: Transport,
    request_headers: Mapping[str, str],
) -> str | None:
    for part in _header(response_headers, "link").split(","):
        if 'rel="next"' not in part:
            continue
        url = part.split(";", 1)[0].strip().strip("<>")
        pinned = _repository_id_for_numeric_page(
            url,
            collection_url,
            pinned_repository_id,
            transport,
            request_headers,
        )
        reason = _pagination_refusal(url, collection_url, pinned)
        if reason is not None:
            raise ReleaseFailure("query", f"refusing a pagination link {url!r}: {reason}")
        return url
    return None


def _get_json(transport: Transport, url: str, headers: Mapping[str, str]) -> tuple[int, dict[str, str], object]:
    result = transport.send("GET", url, headers)
    if result.status == 204 or not result.body:
        return result.status, result.headers, None
    try:
        payload = json.loads(result.body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseFailure("query", f"GitHub API returned data that is not JSON (HTTP {result.status})") from exc
    return result.status, result.headers, payload


def _collect_pages(transport: Transport, url: str, headers: Mapping[str, str], *, what: str) -> list:
    pages: list = []
    collection_url = url
    pinned_repository_id = _numeric_repository_id(url)
    for _ in range(30):
        status, response_headers, payload = _get_json(transport, url, headers)
        if status != 200:
            kind, message = _error_kind_for_status(status, json.dumps(payload).encode() if payload is not None else b"")
            raise ReleaseFailure(kind, f"{what}: {message}")
        if not isinstance(payload, list):
            raise ReleaseFailure("query", f"{what}: expected a JSON list")
        pages.extend(payload)
        url = _next_link(response_headers, collection_url, pinned_repository_id, transport, headers) or ""
        if not url:
            return pages
        pinned_repository_id = _numeric_repository_id(url) or pinned_repository_id
    raise ReleaseFailure("query", f"{what}: pagination did not finish")


def _tags_from_versions(versions: list) -> tuple[ImageTag, ...]:
    tags: list[ImageTag] = []
    for item in versions:
        if not isinstance(item, dict):
            raise ReleaseFailure("query", "package version is not an object")
        container = item.get("metadata", {})
        if isinstance(container, dict):
            container = container.get("container") or {}
        else:
            container = {}
        names = container.get("tags") if isinstance(container, dict) else None
        if names is None:
            names = []
        if not isinstance(names, list):
            raise ReleaseFailure("query", "package version tags are not a list")
        digest = normalize_digest(str(item.get("name") or "")) or ""
        for name in names:
            if not isinstance(name, str) or not name:
                raise ReleaseFailure("query", "package version has a tag that is not a string")
            tags.append(ImageTag(name=name, digest=digest))
    return tuple(tags)


def _releases_from_payload(payload: list) -> tuple[PublishedRelease, ...]:
    releases: list[PublishedRelease] = []
    for item in payload:
        if not isinstance(item, dict):
            raise ReleaseFailure("query", "release record is not an object")
        version = parse_formal_version(str(item.get("tag_name") or ""))
        if version is None:
            continue
        releases.append(
            PublishedRelease(
                version=version,
                draft=bool(item.get("draft")),
                prerelease=bool(item.get("prerelease")),
            )
        )
    return tuple(releases)


def fetch_state(transport: Transport, token: str) -> RegistryState:
    """Read package visibility, image tags and public releases.

    A transport or HTTP failure becomes ``error_kind`` so a later decision
    cannot mistake it for an empty registry.
    """
    if not token:
        return RegistryState((), (), None, None, False, "auth", "GH_TOKEN is empty")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "looper-release",
        "X-GitHub-Api-Version": API_VERSION,
    }
    package_url = f"{API}/users/{OWNER}/packages/container/{PACKAGE}"
    try:
        status, _response_headers, payload = _get_json(transport, package_url, headers)
    except ReleaseFailure as exc:
        return RegistryState((), (), None, None, False, exc.kind, str(exc))
    if status == 404:
        # The releases list is still required so a missing package is not
        # confused with a missing predecessor on a later version.
        try:
            release_rows = _collect_pages(
                transport, f"{API}/repos/{REPOSITORY}/releases?per_page=100", headers, what="releases"
            )
            releases = _releases_from_payload(release_rows)
        except ReleaseFailure as exc:
            return RegistryState((), (), None, None, True, exc.kind, str(exc))
        return RegistryState((), releases, None, None, True, None, "")
    if status != 200:
        kind, message = _error_kind_for_status(status, json.dumps(payload).encode() if payload is not None else b"")
        return RegistryState((), (), None, None, False, kind, message)
    if not isinstance(payload, dict):
        return RegistryState((), (), None, None, False, "query", "package response is not an object")
    visibility = payload.get("visibility")
    if not isinstance(visibility, str):
        return RegistryState((), (), None, None, False, "query", "package response has no visibility")
    repository = None
    repo = payload.get("repository")
    if isinstance(repo, dict) and isinstance(repo.get("full_name"), str):
        repository = repo["full_name"]
    try:
        versions = _collect_pages(transport, package_url + "/versions?per_page=100", headers, what="package versions")
        release_rows = _collect_pages(
            transport, f"{API}/repos/{REPOSITORY}/releases?per_page=100", headers, what="releases"
        )
        tags = _tags_from_versions(versions)
        releases = _releases_from_payload(release_rows)
    except ReleaseFailure as exc:
        return RegistryState((), (), visibility, repository, False, exc.kind, str(exc))
    return RegistryState(tags, releases, visibility, repository, False, None, "")


def load_baseline(path: Path) -> Baseline:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReleaseFailure("query", f"cannot read the wheel baseline: {exc}") from exc
    if not isinstance(data, dict):
        raise ReleaseFailure("query", "wheel baseline is not an object")
    allowed = {"first_image_version", "wheel_version", "url", "sha256", "note"}
    unexpected = set(data) - allowed
    if unexpected:
        raise ReleaseFailure("query", "wheel baseline has unexpected fields: " + ", ".join(sorted(unexpected)))
    try:
        first = parse_version(str(data["first_image_version"]))
        wheel = parse_version(str(data["wheel_version"]))
    except KeyError as exc:
        raise ReleaseFailure("query", f"wheel baseline is missing {exc.args[0]}") from exc
    if first != FIRST_IMAGE_VERSION:
        raise ReleaseFailure("query", "wheel baseline is locked to the first image release")
    url = str(data.get("url") or "")
    sha256 = str(data.get("sha256") or "").lower()
    expected_url = (
        f"https://github.com/{REPOSITORY}/releases/download/v{format_version(wheel)}/"
        f"looper-{format_version(wheel)}-py3-none-any.whl"
    )
    if url != expected_url:
        raise ReleaseFailure("query", "wheel baseline URL does not match its version")
    if not _SHA256.fullmatch(sha256):
        raise ReleaseFailure("query", "wheel baseline SHA-256 must be 64 hexadecimal characters")
    if wheel >= first:
        raise ReleaseFailure("query", "wheel baseline must be older than the first image release")
    return Baseline(first, wheel, url, sha256)


def _public_versions(state: RegistryState) -> list[tuple[int, int, int]]:
    return [item.version for item in state.releases if not item.draft and not item.prerelease]


def _require_query_ok(state: RegistryState) -> None:
    if state.error_kind:
        raise ReleaseFailure(state.error_kind, state.error_message or "predecessor query failed")


def select_predecessor(
    *,
    candidate: str,
    state: RegistryState,
    baseline_source: str,
    baseline: Baseline,
) -> Predecessor:
    """Choose the upgrade baseline for ``candidate``.

    Query, permission and network failures block, including on the first
    image release: an empty tag list is not inferred from a failed query.
    A bootstrap tag is never a predecessor. ``latest`` and wheel-only
    history are not predecessors either. After the first image release, a
    GHCR tag from the wheel era is not a predecessor either.
    """
    _require_query_ok(state)
    version = parse_version(candidate)
    if version < FIRST_IMAGE_VERSION:
        return Predecessor(source="none")
    formal: list[tuple[tuple[int, int, int], ImageTag]] = []
    for tag in state.tags:
        accepted = accepted_predecessor_version(tag.name, version)
        if accepted is None:
            continue
        # Wheel-era tags still count against the first release's wheel
        # exception. They are not predecessors of a later image release.
        if version > FIRST_IMAGE_VERSION and accepted < FIRST_IMAGE_VERSION:
            continue
        digest = normalize_digest(tag.digest)
        if digest is None:
            raise ReleaseFailure("query", f"formal tag {tag.name} has no index digest")
        formal.append((accepted, ImageTag(tag.name, digest)))
    if baseline_source == "wheel":
        if formal:
            raise ReleaseFailure(
                "predecessor",
                "a formal GHCR predecessor exists but the baseline source is still the wheel",
            )
        if version != FIRST_IMAGE_VERSION:
            raise ReleaseFailure("predecessor", "the wheel baseline is locked to the first image release")
        public_before = [item for item in _public_versions(state) if item < FIRST_IMAGE_VERSION]
        if not public_before:
            raise ReleaseFailure("predecessor", "no public release exists before the first image release")
        expected = max(public_before)
        if baseline.wheel_version != expected:
            raise ReleaseFailure(
                "predecessor",
                "locked wheel baseline is "
                f"{format_version(baseline.wheel_version)} but the previous public release is "
                f"{format_version(expected)}. Re-lock scripts/release/first_image_baseline.json "
                "from that release's public wheel asset: set url to the asset URL and sha256 "
                "to the SHA-256 of the downloaded file before the first image tag.",
            )
        return Predecessor(
            source="wheel",
            wheel_url=baseline.url,
            wheel_sha256=baseline.sha256,
            wheel_version=format_version(baseline.wheel_version),
        )
    if baseline_source != "ghcr":
        raise ReleaseFailure("query", f"unknown baseline source {baseline_source!r}")
    if version == FIRST_IMAGE_VERSION and not formal:
        raise ReleaseFailure("predecessor", "the first image release must use the locked wheel baseline")
    image_era = [item for item in _public_versions(state) if FIRST_IMAGE_VERSION <= item < version]
    formal_versions = {item[0] for item in formal}
    for missing in image_era:
        if missing not in formal_versions:
            raise ReleaseFailure(
                "predecessor",
                f"missing expected GHCR predecessor v{format_version(missing)}",
            )
    if not formal:
        raise ReleaseFailure("predecessor", "missing expected GHCR predecessor")
    chosen_version, chosen = max(formal, key=lambda item: item[0])
    if state.package_missing:
        raise ReleaseFailure("predecessor", "missing expected GHCR predecessor")
    return Predecessor(source="ghcr", digest=chosen.digest, wheel_version=format_version(chosen_version))


def tag_plan(*, existing_digest: str | None, built_digest: str) -> str:
    """Return ``create``, ``reuse``, or raise when the tag points elsewhere."""
    built = normalize_digest(built_digest)
    if built is None:
        raise ReleaseFailure("digest", "built image digest is not a sha256 digest")
    if existing_digest is None or existing_digest == "":
        return "create"
    existing = normalize_digest(existing_digest)
    if existing is None:
        raise ReleaseFailure("query", "existing tag digest is not a sha256 digest")
    if existing == built:
        return "reuse"
    raise ReleaseFailure("digest", "version tag already points at another digest")


def existing_digest(state: RegistryState, tag: str) -> str | None:
    _require_query_ok(state)
    found = [item.digest for item in state.tags if item.name == tag]
    if not found:
        return None
    digests = {normalize_digest(item) for item in found}
    if None in digests or len(digests) != 1:
        raise ReleaseFailure("query", f"tag {tag} does not resolve to one digest")
    return next(iter(digests))


def _optional_digest(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    digest = normalize_digest(text)
    if digest is None:
        raise ReleaseFailure("digest", f"{label} is not a sha256 digest")
    return digest


def publication_plan(*, existing_digest: str | None, recorded_digest: str | None) -> PublicationPlan:
    """Decide before any build or push whether to build, reuse, or reattach.

    A rerun whose version tag already points at the digest recorded by the
    original run reuses that digest and must not build. A tag that points at
    any other digest is refused. A tag with no verified record is refused
    too: reuse requires that record, and the release must not skip the
    acceptance binding or overwrite the tag. The version tag is not created
    here.
    """
    existing = _optional_digest(existing_digest, "existing tag digest")
    recorded = _optional_digest(recorded_digest, "recorded digest")
    if existing is not None and recorded is None:
        raise ReleaseFailure(
            "missing",
            "version tag exists but there is no verified publication record; refusing to reuse or overwrite it",
        )
    if existing is not None and recorded is not None and existing != recorded:
        raise ReleaseFailure("digest", "version tag already points at another digest")
    if existing is not None and recorded is not None:
        return PublicationPlan("reuse", existing)
    if recorded is not None:
        return PublicationPlan("reattach", recorded)
    return PublicationPlan("build", "")


def confirm_locked_publication(
    *,
    decided: str,
    existing_digest: str | None,
    recorded_digest: str | None,
) -> PublicationPlan:
    """Re-check a decision against the registry after the write lock is held.

    The decision outside the lock is stale. A version tag that appeared
    while this attempt was queued must not be overwritten, including when
    the new tag's digest happens to match a build that has not been accepted
    yet.
    """
    if decided not in {"build", "reuse", "reattach"}:
        raise ReleaseFailure("query", f"unknown publication decision {decided!r}")
    existing = _optional_digest(existing_digest, "existing tag digest")
    if decided == "build" and existing is not None:
        raise ReleaseFailure(
            "digest",
            "version tag appeared while this attempt was queued; refusing to overwrite it",
        )
    plan = publication_plan(existing_digest=existing_digest, recorded_digest=recorded_digest)
    if plan.action != decided:
        raise ReleaseFailure(
            "digest",
            f"publication decision changed from {decided} to {plan.action} inside the lock; refusing to continue",
        )
    return plan


def _descriptor_digest(item: Mapping[str, object], label: str) -> str:
    digest = normalize_digest(str(item.get("digest") or ""))
    if digest is None:
        raise ReleaseFailure("digest", f"{label} has no sha256 digest")
    return digest


def _attestation_subject(item: Mapping[str, object]) -> str | None:
    annotations = item.get("annotations") or {}
    if not isinstance(annotations, dict):
        return None
    if annotations.get("vnd.docker.reference.type") != _ATTESTATION:
        return None
    return normalize_digest(str(annotations.get("vnd.docker.reference.digest") or ""))


def bind_accepted_index(*, index: Mapping[str, object], accepted: Mapping[str, str]) -> dict[str, str]:
    """Refuse to move the version tag unless the index is the accepted build.

    ``accepted`` maps ``linux/amd64`` and ``linux/arm64`` to the platform
    manifest digests that passed acceptance. The index must contain exactly
    those digests, and each one must have a provenance attestation whose
    subject is that digest.
    """
    if index.get("mediaType") not in INDEX_TYPES:
        raise ReleaseFailure("query", "image index is not a multi-arch index")
    manifests = index.get("manifests")
    if not isinstance(manifests, list):
        raise ReleaseFailure("query", "image index has no manifests")
    platforms: dict[str, str] = {}
    attested: set[str] = set()
    for item in manifests:
        if not isinstance(item, dict):
            raise ReleaseFailure("query", "image index manifest is not an object")
        subject = _attestation_subject(item)
        if subject is not None:
            attested.add(subject)
            continue
        if _platform_key(item.get("platform")) is None and isinstance(item.get("annotations"), dict):
            if item["annotations"].get("vnd.docker.reference.type") == _ATTESTATION:
                raise ReleaseFailure("digest", "provenance attestation has no subject digest")
        platform = _platform_key(item.get("platform"))
        if platform is None:
            continue
        digest = _descriptor_digest(item, platform)
        if platform in platforms:
            raise ReleaseFailure("query", f"platform {platform} is listed more than once")
        platforms[platform] = digest
    wanted: dict[str, str] = {}
    for platform in REQUIRED_PLATFORMS:
        if platform not in accepted:
            raise ReleaseFailure("digest", f"accepted artifacts have no {platform} digest")
        digest = normalize_digest(str(accepted[platform]))
        if digest is None:
            raise ReleaseFailure("digest", f"accepted {platform} digest is not a sha256 digest")
        wanted[platform] = digest
    if platforms != wanted:
        raise ReleaseFailure(
            "digest",
            "published platform digest differs from the accepted image; refusing to move the version tag",
        )
    missing = [platform for platform in REQUIRED_PLATFORMS if wanted[platform] not in attested]
    if missing:
        raise ReleaseFailure(
            "digest",
            "provenance attestation is missing for " + ", ".join(missing) + "; refusing to move the version tag",
        )
    return wanted


def render_index(*, platforms: Mapping[str, Mapping[str, object]], attestations: Mapping[str, Mapping[str, object]]) -> bytes:
    """Build the exact index bytes that a later push may assign to the version tag."""
    manifests: list[dict[str, object]] = []
    for platform in REQUIRED_PLATFORMS:
        if platform not in platforms or platform not in attestations:
            raise ReleaseFailure("digest", f"cannot render an index without {platform}")
        descriptor = platforms[platform]
        os_name, architecture = platform.split("/", 1)
        digest = _descriptor_digest(descriptor, platform)
        manifests.append(
            {
                "digest": digest,
                "mediaType": str(descriptor.get("mediaType") or MANIFEST_MEDIA),
                "platform": {"architecture": architecture, "os": os_name},
                "size": int(descriptor["size"]),
            }
        )
    for platform in REQUIRED_PLATFORMS:
        attestation = attestations[platform]
        subject = _descriptor_digest(platforms[platform], platform)
        manifests.append(
            {
                "annotations": {
                    "vnd.docker.reference.digest": subject,
                    "vnd.docker.reference.type": _ATTESTATION,
                },
                "digest": _descriptor_digest(attestation, f"{platform} attestation"),
                "mediaType": str(attestation.get("mediaType") or MANIFEST_MEDIA),
                "platform": {"architecture": "unknown", "os": "unknown"},
                "size": int(attestation["size"]),
            }
        )
    payload = {"manifests": manifests, "mediaType": OCI_INDEX_MEDIA, "schemaVersion": 2}
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


def split_platform_build(index: Mapping[str, object]) -> dict[str, object]:
    """Return the one platform image and its attestation from a single-platform push."""
    if index.get("mediaType") not in INDEX_TYPES:
        raise ReleaseFailure("query", "platform build is not an image index")
    manifests = index.get("manifests")
    if not isinstance(manifests, list):
        raise ReleaseFailure("query", "platform build has no manifests")
    platform_item: dict[str, object] | None = None
    attestation_item: dict[str, object] | None = None
    for item in manifests:
        if not isinstance(item, dict):
            raise ReleaseFailure("query", "platform build manifest is not an object")
        if _attestation_subject(item) is not None:
            if attestation_item is not None:
                raise ReleaseFailure("query", "platform build has more than one attestation")
            attestation_item = item
            continue
        platform = _platform_key(item.get("platform"))
        if platform is None:
            continue
        if platform_item is not None:
            raise ReleaseFailure("query", "platform build has more than one image manifest")
        platform_item = item
    if platform_item is None or attestation_item is None:
        raise ReleaseFailure("digest", "platform build is missing its image or its provenance attestation")
    platform_digest = _descriptor_digest(platform_item, "platform image")
    subject = _attestation_subject(attestation_item)
    if subject != platform_digest:
        raise ReleaseFailure("digest", "provenance attestation does not refer to the platform image")
    return {"platform": platform_item, "attestation": attestation_item}


def publish_verified_index(
    *,
    manifest: bytes,
    tag: str,
    accepted: Mapping[str, str],
    transport: Transport,
    github_username: str,
    github_token: str,
) -> str:
    """Assign ``tag`` to ``manifest`` only after the accepted digests match.

    The registry write is the version-tag move. It is not attempted when the
    index differs from the artifacts that passed acceptance.
    """
    if not _FORMAL_TAG.fullmatch(tag) and not tag.startswith(BOOTSTRAP_PREFIX):
        raise ReleaseFailure("guard", "refusing to publish a tag outside the fixed names")
    try:
        index = json.loads(manifest.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseFailure("query", "image index is not JSON") from exc
    if not isinstance(index, dict):
        raise ReleaseFailure("query", "image index is not an object")
    bind_accepted_index(index=index, accepted=accepted)
    if not github_username.strip():
        raise ReleaseFailure("auth", "GITHUB_ACTOR is empty")
    if not github_token:
        raise ReleaseFailure("auth", "GH_TOKEN is empty")
    credentials = base64.b64encode(f"{github_username}:{github_token}".encode()).decode("ascii")
    token_url = f"https://{REGISTRY}/token?service={REGISTRY}&scope=repository:{REPOSITORY}:pull,push"
    token_result = transport.send(
        "GET",
        token_url,
        {"Accept": "application/json", "Authorization": f"Basic {credentials}"},
    )
    if token_result.status != 200:
        if token_result.status in {401, 403}:
            raise ReleaseFailure(
                "auth", f"registry refused the token request for the push scope (HTTP {token_result.status})"
            )
        raise ReleaseFailure("query", f"registry token request failed (HTTP {token_result.status})")
    try:
        token_payload = json.loads(token_result.body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseFailure("query", "registry token response is not JSON") from exc
    registry_token = ""
    if isinstance(token_payload, dict):
        raw = token_payload.get("token") or token_payload.get("access_token") or ""
        registry_token = raw if isinstance(raw, str) else ""
    if not registry_token:
        raise ReleaseFailure("auth", "registry token response did not include a token")
    put = transport.send(
        "PUT",
        f"https://{REGISTRY}/v2/{REPOSITORY}/manifests/{tag}",
        {
            "Authorization": f"Bearer {registry_token}",
            "Content-Type": OCI_INDEX_MEDIA,
        },
        manifest,
    )
    if put.status not in {201, 202}:
        kind = "permission" if put.status in {401, 403} else "query"
        raise ReleaseFailure(kind, f"version tag was not assigned (HTTP {put.status})")
    published = normalize_digest(_header(put.headers, "docker-content-digest"))
    expected = "sha256:" + hashlib.sha256(manifest).hexdigest()
    if published is not None and published != expected:
        raise ReleaseFailure("digest", "registry digest does not match the verified index")
    return expected


def push_failure_text(kind: str | None = None) -> str:
    """Print only the guidance supported by the failure kind."""
    lines = ["The image push failed before the version tag could be verified.", ""]
    if kind == "permission":
        lines.extend([
            PACKAGE_SETTINGS_PATH,
            "",
            REPOSITORY_LINK_CHECK,
            "",
            "Check that Actions access for this repository is allowed to publish the package.",
            "",
        ])
    elif kind == "auth":
        lines.extend(["This is an authentication-style failure during the registry token exchange.", ""])
    if kind is None:
        lines.extend([RERUN_STEPS, ""])
    return "\n".join(lines)


def accepted_digests(payload: Mapping[str, object]) -> dict[str, str]:
    """Normalize a platform map of digests or descriptors to digest strings."""
    raw = payload.get("platforms", payload)
    if not isinstance(raw, dict):
        raise ReleaseFailure("query", "accepted platforms are not an object")
    digests: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(value, dict):
            digests[str(key)] = str(value.get("digest") or "")
        else:
            digests[str(key)] = str(value)
    return digests


def _require_full_ref(ref: str, *, branch: bool = False) -> str:
    text = ref.strip()
    if _FULL_REF.fullmatch(text) is None or any(part in {"", ".", ".."} for part in text.split("/")):
        raise ReleaseFailure("guard", "publication record ref must be a full git ref")
    if branch and not text.startswith("refs/heads/"):
        raise ReleaseFailure("guard", "dispatch ref must be a full branch ref")
    return text


def record_source(
    *,
    workflow: str,
    events: list[str],
    ref: str,
    revision: str,
    dispatch_ref: str = _DEFAULT_DISPATCH_REF,
) -> RecordSource:
    """Refuse a lookup that is not pinned to the release or bootstrap workflow."""
    allowed = _WORKFLOW_EVENTS.get(workflow)
    if allowed is None:
        raise ReleaseFailure(
            "guard",
            "publication records are accepted only from the release or bootstrap workflow",
        )
    chosen = frozenset(events)
    if not chosen or not chosen <= allowed:
        raise ReleaseFailure("guard", "publication record event is not one this workflow runs")
    full_ref = _require_full_ref(ref)
    dispatch = _require_full_ref(dispatch_ref, branch=True)
    if not _SHA.fullmatch(revision or ""):
        raise ReleaseFailure("guard", "publication record revision must be the full commit SHA")
    return RecordSource(workflow, chosen, full_ref, revision, dispatch)


def _ref_short_name(full_ref: str) -> str:
    if full_ref.startswith("refs/heads/"):
        return full_ref[len("refs/heads/") :]
    if full_ref.startswith("refs/tags/"):
        return full_ref[len("refs/tags/") :]
    raise ReleaseFailure("guard", "publication record ref must be a full git ref")


def _ambiguous_branch_and_tag(candidates: list[str]) -> bool:
    """True when one short name is currently both a branch and a tag at this commit.

    That pair is not evidence of the ref the run executed. The publication
    record is. This only refuses the ambiguous case.
    """
    kinds = set()
    for item in candidates:
        if item.startswith("refs/heads/"):
            kinds.add("heads")
        elif item.startswith("refs/tags/"):
            kinds.add("tags")
    return kinds == {"heads", "tags"}


def _candidate_refs(name: str) -> list[str]:
    text = name.strip()
    if _SHORT_REF.fullmatch(text) is None or any(part in {"", ".", ".."} for part in text.split("/")):
        return []
    return [f"refs/heads/{text}", f"refs/tags/{text}"]


def _commit_at_ref(
    transport: Transport,
    headers: Mapping[str, str],
    full_ref: str,
    cache: dict[str, str | None],
) -> str | None:
    """Commit at ``full_ref``, or None when GitHub reports that the ref is absent."""
    if full_ref in cache:
        return cache[full_ref]
    checked = _require_full_ref(full_ref)
    url = f"{API}/repos/{REPOSITORY}/commits/{quote(checked, safe='/')}"
    if urlsplit(url).hostname != urlsplit(API).hostname:
        raise ReleaseFailure("guard", "refusing to look up a ref off the GitHub API")
    status, _response_headers, payload = _get_json(transport, url, headers)
    if status == 404:
        cache[full_ref] = None
        return None
    if status != 200:
        body = json.dumps(payload).encode() if payload is not None else b""
        kind, message = _error_kind_for_status(status, body)
        raise ReleaseFailure(kind, message or "ref lookup failed")
    sha = str(payload.get("sha") or "") if isinstance(payload, dict) else ""
    if not _SHA.fullmatch(sha):
        raise ReleaseFailure("query", "ref lookup did not return a commit")
    cache[full_ref] = sha
    return sha


def _refs_at_commit(
    transport: Transport,
    headers: Mapping[str, str],
    name: str,
    sha: str,
    cache: dict[str, str | None],
) -> list[str]:
    if not _SHA.fullmatch(sha or ""):
        return []
    return [
        full
        for full in _candidate_refs(name)
        if _commit_at_ref(transport, headers, full, cache) == sha
    ]


def _refuse_moved_target(
    transport: Transport,
    headers: Mapping[str, str],
    source: RecordSource,
    cache: dict[str, str | None],
) -> None:
    """Bind the target ref to its commit, independent of the run that executed.

    An absent target ref is a guard. It must not fall through into accepting
    a record. A first release still has a target ref and no archive, so that
    path returns missing and does not return found.
    """
    current = _commit_at_ref(transport, headers, source.ref, cache)
    if current is None:
        raise ReleaseFailure("guard", "release target ref is absent")
    if current != source.revision:
        raise ReleaseFailure("guard", "release target ref points at another commit")


def _run_could_match(run: Mapping[str, object], source: RecordSource) -> bool:
    """Coarse identity from the stored run. It does not choose the execution ref.

    A release dispatch runs on the default branch while its target is the tag,
    so that run's commit may differ from the tag. The archive proves which
    full ref executed.
    """
    if str(run.get("path") or "") != source.workflow:
        return False
    event = str(run.get("event") or "")
    if event not in source.events:
        return False
    head_sha = str(run.get("head_sha") or "")
    head_branch = str(run.get("head_branch") or "")
    if not _SHA.fullmatch(head_sha) or not head_branch:
        return False
    if event == "workflow_dispatch" and source.ref.startswith("refs/tags/"):
        return head_branch == _ref_short_name(source.dispatch_ref)
    return head_branch == _ref_short_name(source.ref) and head_sha == source.revision


def _required_text(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if key not in data or not isinstance(value, str) or not value.strip():
        raise ReleaseFailure("guard", f"recorded publication {key} is missing")
    return value


def _required_sha_field(data: Mapping[str, object], key: str) -> str:
    value = _required_text(data, key)
    if not _SHA.fullmatch(value):
        raise ReleaseFailure("guard", f"recorded publication {key} must be the full commit SHA")
    return value


def _required_ref_field(data: Mapping[str, object], key: str) -> str:
    return _require_full_ref(_required_text(data, key))


def _expected_execution_ref(run: Mapping[str, object], source: RecordSource) -> str:
    if str(run.get("event") or "") == "workflow_dispatch" and source.ref.startswith("refs/tags/"):
        return source.dispatch_ref
    return source.ref


def _accept_recorded_execution_ref(
    data: Mapping[str, object],
    run: Mapping[str, object],
    source: RecordSource,
) -> None:
    """Require the full execution ref the publishing run wrote into the archive.

    The commits the branch and tag names point at today are not that evidence.
    A later push on the default branch must not drop a dispatch that recorded
    its own ref and SHA.
    """
    value = data.get("execution_ref")
    if "execution_ref" not in data or not isinstance(value, str) or not value.strip():
        raise ReleaseFailure("guard", "recorded publication execution ref is missing")
    recorded = _require_full_ref(value)
    if _ref_short_name(recorded) != str(run.get("head_branch") or ""):
        raise ReleaseFailure(
            "guard",
            "recorded publication execution ref does not match the workflow run",
        )
    if recorded != _expected_execution_ref(run, source):
        raise ReleaseFailure(
            "guard",
            "recorded publication execution ref does not match the workflow run",
        )


def _anonymous_archive_headers() -> dict[str, str]:
    """Headers for a signed archive URL. No token, cookie, or GitHub credential."""
    return {"Accept": "application/octet-stream", "User-Agent": "looper-release"}


def _follow_without_credentials(
    transport: Transport,
    result: HttpResult,
    source_url: str,
    _authenticated_headers: Mapping[str, str],
) -> bytes:
    """Fetch redirect targets over HTTPS without the caller's credentials.

    ``_authenticated_headers`` is the GitHub API request. It stays on that
    request: the archive host receives ``_anonymous_archive_headers()`` only.
    """
    current = source_url
    for _ in range(3):
        location = _header(result.headers, "location")
        if not location:
            raise ReleaseFailure("query", "artifact redirect has no location")
        target = urljoin(current, location)
        parts = urlsplit(target)
        if parts.scheme != "https" or not parts.hostname:
            raise ReleaseFailure("query", "artifact redirect target is not HTTPS")
        result = transport.send("GET", target, _anonymous_archive_headers())
        if result.status == 200:
            return result.body
        if result.status not in _REDIRECT_STATUS:
            kind, message = _error_kind_for_status(result.status, result.body)
            raise ReleaseFailure(kind, message or "artifact download failed")
        current = target
    raise ReleaseFailure("query", "artifact redirect did not finish")


def _download_artifact_zip(
    transport: Transport,
    artifact_id: int,
    headers: Mapping[str, str],
) -> bytes:
    """Download one artifact. The token is sent only to the GitHub API URL."""
    api_url = f"{API}/repos/{REPOSITORY}/actions/artifacts/{artifact_id}/zip"
    if urlsplit(api_url).hostname != urlsplit(API).hostname:
        raise ReleaseFailure("guard", "refusing to send the artifact token off the GitHub API")
    downloaded = transport.send("GET", api_url, headers)
    if downloaded.status in _REDIRECT_STATUS:
        return _follow_without_credentials(transport, downloaded, api_url, headers)
    if downloaded.status != 200:
        kind, message = _error_kind_for_status(downloaded.status, downloaded.body)
        raise ReleaseFailure(kind, message or "artifact download failed")
    return downloaded.body


def _artifact_pages(transport: Transport, url: str, headers: Mapping[str, str]) -> list:
    found: list = []
    collection_url = url
    pinned_repository_id = _numeric_repository_id(url)
    for _ in range(30):
        status, response_headers, payload = _get_json(transport, url, headers)
        if status != 200:
            body = json.dumps(payload).encode() if payload is not None else b""
            kind, message = _error_kind_for_status(status, body)
            raise ReleaseFailure(kind, message or "artifact list failed")
        if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
            raise ReleaseFailure("query", "artifact list is not an object")
        found.extend(payload["artifacts"])
        url = _next_link(response_headers, collection_url, pinned_repository_id, transport, headers) or ""
        if not url:
            return found
        pinned_repository_id = _numeric_repository_id(url) or pinned_repository_id
    raise ReleaseFailure("query", "artifact list pagination did not finish")


def _workflow_run(transport: Transport, headers: Mapping[str, str], run_id: int) -> dict:
    status, _response_headers, payload = _get_json(
        transport,
        f"{API}/repos/{REPOSITORY}/actions/runs/{run_id}",
        headers,
    )
    if status != 200:
        body = json.dumps(payload).encode() if payload is not None else b""
        kind, message = _error_kind_for_status(status, body)
        raise ReleaseFailure(kind, message or "workflow run lookup failed")
    if not isinstance(payload, dict):
        raise ReleaseFailure("query", "workflow run is not an object")
    return payload


def _publication_bytes(
    archive_bytes: bytes,
    source: RecordSource,
    run: Mapping[str, object],
) -> tuple[bytes, str]:
    try:
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
            names = [
                item
                for item in archive.namelist()
                if item.endswith("publication.json") and not item.endswith("/")
            ]
            if len(names) != 1:
                raise ReleaseFailure("query", "recorded artifact has no publication.json")
            publication = archive.read(names[0])
    except zipfile.BadZipFile as exc:
        raise ReleaseFailure("query", "recorded artifact is not a zip archive") from exc
    try:
        data = json.loads(publication.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseFailure("query", "recorded publication is not JSON") from exc
    if not isinstance(data, dict):
        raise ReleaseFailure("query", "recorded publication is not an object")
    ref = _required_ref_field(data, "ref")
    revision = _required_sha_field(data, "revision")
    execution_sha = _required_sha_field(data, "execution_sha")
    event = _required_text(data, "event")
    workflow = _required_text(data, "workflow")
    if ref != source.ref:
        raise ReleaseFailure("guard", "recorded publication ref does not match the target ref")
    if revision != source.revision:
        raise ReleaseFailure("guard", "recorded publication revision does not match the target revision")
    if execution_sha != str(run.get("head_sha") or ""):
        raise ReleaseFailure("guard", "recorded publication execution sha does not match the workflow run")
    if workflow != source.workflow or workflow != str(run.get("path") or ""):
        raise ReleaseFailure("guard", "recorded publication names another workflow")
    if event != str(run.get("event") or "") or event not in source.events:
        raise ReleaseFailure("guard", "recorded publication event does not match the workflow run")
    _accept_recorded_execution_ref(data, run, source)
    digest = str(data.get("index") or data.get("digest") or "").strip()
    stored = publication if publication.endswith(b"\n") else publication + b"\n"
    return stored, digest


def fetch_recorded_publication(
    transport: Transport,
    token: str,
    name: str,
    output: Path,
    source: RecordSource,
) -> RecordedPublication:
    """Copy the newest accepted publication artifact into ``output``.

    A record counts only when its workflow run used ``source.workflow`` and
    one of ``source.events``, and the archive that run wrote carries the
    target ref, the target commit, and the full execution ref and SHA.
    Those fields are required. The current branch tip is not a substitute.
    Missing, expired and lookup failure stay distinct: missing returns an
    empty outcome, and the other two raise. A same-name artifact from
    another workflow is refused.
    """
    if not token:
        raise ReleaseFailure("auth", "GH_TOKEN is empty")
    if _RECORD_NAME.fullmatch(name) is None:
        raise ReleaseFailure("guard", "refusing an artifact name outside the fixed prefix")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "looper-release",
        "X-GitHub-Api-Version": API_VERSION,
    }
    url = f"{API}/repos/{REPOSITORY}/actions/artifacts?name={quote(name)}&per_page=100"
    ref_cache: dict[str, str | None] = {}
    _refuse_moved_target(transport, headers, source, ref_cache)
    artifacts = _artifact_pages(transport, url, headers)
    fresh_matches: list[tuple[dict, dict]] = []
    fresh_foreign: list[tuple[dict, dict]] = []
    expired_matches: list[dict] = []
    expired_foreign: list[dict] = []
    for item in artifacts:
        if not isinstance(item, dict) or item.get("name") != name:
            continue
        workflow_run = item.get("workflow_run")
        run_id = workflow_run.get("id") if isinstance(workflow_run, dict) else None
        if not isinstance(run_id, int):
            raise ReleaseFailure("query", "recorded artifact has no workflow run")
        run = _workflow_run(transport, headers, run_id)
        # Current tips only refuse a short name that is both a branch and a
        # tag. They never supply the execution ref.
        candidates = _refs_at_commit(
            transport,
            headers,
            str(run.get("head_branch") or ""),
            str(run.get("head_sha") or ""),
            ref_cache,
        )
        accepted = _run_could_match(run, source) and not _ambiguous_branch_and_tag(candidates)
        expired = item.get("expired") is True
        if accepted and expired:
            expired_matches.append(item)
        elif accepted:
            fresh_matches.append((item, run))
        elif expired:
            expired_foreign.append(item)
        else:
            fresh_foreign.append((item, run))
    if fresh_matches:
        fresh_matches.sort(key=lambda item: str(item[0].get("created_at") or ""))
        chosen, chosen_run = fresh_matches[-1]
    elif fresh_foreign:
        _run = fresh_foreign[0][1]
        if str(_run.get("path") or "") != source.workflow:
            raise ReleaseFailure("guard", "refusing a publication record uploaded by another workflow")
        raise ReleaseFailure(
            "guard",
            "refusing a publication record from a different event, ref or revision",
        )
    elif expired_matches:
        raise ReleaseFailure("expired", "the publication record for this revision has expired")
    elif expired_foreign:
        raise ReleaseFailure("guard", "refusing a publication record uploaded by another workflow")
    else:
        return RecordedPublication("missing", "")
    artifact_id = chosen.get("id")
    if not isinstance(artifact_id, int):
        raise ReleaseFailure("query", "recorded artifact has no id")
    publication, digest = _publication_bytes(
        _download_artifact_zip(transport, artifact_id, headers),
        source,
        chosen_run,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(publication)
    return RecordedPublication("found", digest)


def load_recorded_digest(path: Path | None) -> str:
    """Return the index digest stored for a later rerun, or an empty string."""
    if path is None or not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReleaseFailure("query", f"cannot read the recorded image digest: {exc}") from exc
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        return str(data.get("index") or data.get("digest") or "").strip()
    raise ReleaseFailure("query", "recorded image digest is not an object")


def promotion_for(candidate: tuple[int, int, int], tags: tuple[ImageTag, ...]) -> str:
    """Whether the mutable image tag may move to ``candidate``.

    An older candidate never moves it. A candidate that is already the newest
    image the tag points at is ``keep``: the pointer is not rewritten.
    When the tag exists but its version cannot be identified, it is left
    where it is.
    """
    latest = [item for item in tags if item.name == "latest"]
    if not latest:
        return "move"
    digests = {normalize_digest(item.digest) for item in latest}
    if None in digests or len(digests) != 1:
        raise ReleaseFailure("query", "the mutable image tag does not resolve to one digest")
    digest = next(iter(digests))
    holders: list[tuple[int, int, int]] = []
    for item in tags:
        version = parse_formal_version(item.name)
        if version is not None and normalize_digest(item.digest) == digest:
            holders.append(version)
    if not holders:
        return "keep"
    if candidate > max(holders):
        return "move"
    return "keep"


def _gate_text(*parts: str) -> str:
    return " ".join(part for part in parts if part)


def visibility_decision(*, phase: str, state: RegistryState) -> VisibilityDecision:
    """Decide whether a push or a release may continue.

    The package must already exist before a version push. A private package
    may receive the version tag, and the job then fails until an
    administrator makes it public and the same version is rerun. This never
    waits.
    """
    if phase not in {"before", "after"}:
        raise ReleaseFailure("query", f"unknown visibility phase {phase!r}")
    if state.error_kind:
        raise ReleaseFailure(state.error_kind, state.error_message or "package query failed")
    if state.package_missing or state.visibility in {None, "missing"}:
        extra = BOOTSTRAP_FIRST if phase == "before" else RERUN_STEPS
        raise ReleaseFailure(
            "missing",
            _gate_text("The package is missing.", PACKAGE_SETTINGS_PATH, REPOSITORY_LINK_CHECK, extra),
        )
    if state.repository not in {None, REPOSITORY}:
        raise ReleaseFailure(
            "query",
            _gate_text(
                f"Package repository link is {state.repository}.",
                REPOSITORY_LINK_CHECK,
            ),
        )
    if state.visibility != "public":
        if phase == "before":
            return VisibilityDecision(state.visibility, push_allowed=True, release_allowed=False)
        raise ReleaseFailure(
            "private",
            _gate_text(
                f"The package is {state.visibility}, not public.",
                PACKAGE_SETTINGS_PATH,
                REPOSITORY_LINK_CHECK,
                RERUN_STEPS,
            ),
        )
    if phase == "before":
        return VisibilityDecision("public", push_allowed=True, release_allowed=False)
    return VisibilityDecision("public", push_allowed=True, release_allowed=True)


def _platform_key(platform: object) -> str | None:
    if not isinstance(platform, dict):
        return None
    os_name = platform.get("os")
    architecture = platform.get("architecture")
    if not isinstance(os_name, str) or not isinstance(architecture, str):
        return None
    if os_name == "unknown" or architecture == "unknown":
        return None
    return f"{os_name}/{architecture}"


def anonymous_pull(
    *,
    reference: str,
    expected_index_digest: str,
    transport: Transport,
    expected_platforms: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Pull the index and both platform manifests without a logged-in token.

    The token request carries no Authorization header. The manifest requests
    use only the bearer token returned for an anonymous pull.
    """
    if not re.fullmatch(r"[A-Za-z0-9._-]+", reference):
        raise ReleaseFailure("query", "image reference must be a tag name")
    expected = normalize_digest(expected_index_digest)
    if expected is None:
        raise ReleaseFailure("digest", "expected index digest is not a sha256 digest")
    token_url = f"https://{REGISTRY}/token?service={REGISTRY}&scope=repository:{REPOSITORY}:pull"
    token_headers = {"Accept": "application/json"}
    try:
        token_result = transport.send("GET", token_url, token_headers)
    except ReleaseFailure:
        raise
    except Exception as exc:
        raise ReleaseFailure("network", f"anonymous token request failed: {exc}") from exc
    if "authorization" in {key.lower() for key in token_headers}:
        raise ReleaseFailure("guard", "anonymous token request must not send Authorization")
    if token_result.status != 200:
        kind = "auth" if token_result.status in {401, 403} else "query"
        if token_result.status in {0, 408, 429, 500, 502, 503, 504}:
            kind = "network" if token_result.status in {0, 408, 500, 502, 503, 504} else "query"
        raise ReleaseFailure(kind, f"anonymous token request failed (HTTP {token_result.status})")
    try:
        token_payload = json.loads(token_result.body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseFailure("query", "anonymous token response is not JSON") from exc
    token = ""
    if isinstance(token_payload, dict):
        raw = token_payload.get("token") or token_payload.get("access_token") or ""
        token = raw if isinstance(raw, str) else ""
    if not token:
        raise ReleaseFailure("auth", "anonymous token response did not include a token")
    index_bytes, index_headers = _anonymous_manifest(transport, reference, token)
    index_digest = "sha256:" + hashlib.sha256(index_bytes).hexdigest()
    header_digest = normalize_digest(_header(index_headers, "docker-content-digest"))
    if index_digest != expected or (header_digest is not None and header_digest != index_digest):
        raise ReleaseFailure("digest", "anonymous index digest does not match the built image")
    try:
        index = json.loads(index_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseFailure("query", "anonymous index is not JSON") from exc
    if not isinstance(index, dict) or index.get("mediaType") not in INDEX_TYPES:
        raise ReleaseFailure("query", "anonymous manifest is not a multi-arch index")
    manifests = index.get("manifests")
    if not isinstance(manifests, list):
        raise ReleaseFailure("query", "anonymous index has no manifests")
    platforms: dict[str, str] = {}
    for item in manifests:
        if not isinstance(item, dict):
            raise ReleaseFailure("query", "anonymous index manifest is not an object")
        annotations = item.get("annotations") or {}
        if isinstance(annotations, dict) and annotations.get("vnd.docker.reference.type") == _ATTESTATION:
            continue
        platform = _platform_key(item.get("platform"))
        if platform is None:
            continue
        digest = normalize_digest(str(item.get("digest") or ""))
        if digest is None:
            raise ReleaseFailure("query", f"platform {platform} has no digest")
        if platform in platforms:
            raise ReleaseFailure("query", f"platform {platform} is listed more than once")
        platforms[platform] = digest
    missing = [name for name in REQUIRED_PLATFORMS if name not in platforms]
    if missing:
        raise ReleaseFailure("query", "anonymous index is missing " + ", ".join(missing))
    extra = [name for name in platforms if name not in REQUIRED_PLATFORMS]
    if extra:
        raise ReleaseFailure("query", "anonymous index has unexpected platforms " + ", ".join(sorted(extra)))
    if expected_platforms is not None:
        wanted = {key: normalize_digest(value) for key, value in expected_platforms.items()}
        if any(value is None for value in wanted.values()) or wanted != platforms:
            raise ReleaseFailure("digest", "anonymous platform digests do not match the built image")
    for platform in REQUIRED_PLATFORMS:
        manifest_bytes, manifest_headers = _anonymous_manifest(transport, platforms[platform], token)
        got = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
        header = normalize_digest(_header(manifest_headers, "docker-content-digest"))
        if got != platforms[platform] or (header is not None and header != got):
            raise ReleaseFailure("digest", f"anonymous {platform} digest does not match the index")
    return {"index": index_digest, **platforms}


def _anonymous_manifest(transport: Transport, reference: str, token: str) -> tuple[bytes, dict[str, str]]:
    url = f"https://{REGISTRY}/v2/{REPOSITORY}/manifests/{reference}"
    headers = {"Accept": MANIFEST_ACCEPT, "Authorization": f"Bearer {token}"}
    try:
        result = transport.send("GET", url, headers)
    except ReleaseFailure:
        raise
    except Exception as exc:
        raise ReleaseFailure("network", f"anonymous manifest request failed: {exc}") from exc
    if result.status != 200:
        kind = "network" if result.status in {408, 500, 502, 503, 504} else "query"
        if result.status in {401, 403}:
            kind = "auth"
        raise ReleaseFailure(kind, f"anonymous manifest request failed (HTTP {result.status})")
    return result.body, result.headers


def evaluate_bootstrap(
    *,
    event_name: str,
    ref: str,
    repository: str,
    expected_sha: str,
    github_sha: str,
    confirm: str,
    default_branch: str,
    fork: str,
) -> None:
    """Refuse anything except a confirmed dispatch of the default branch at one commit."""
    if event_name != "workflow_dispatch":
        raise ReleaseFailure("guard", "bootstrap accepts only workflow_dispatch")
    if repository != REPOSITORY:
        raise ReleaseFailure("guard", "bootstrap repository is fixed to foolzzz/looper")
    if str(fork).strip().lower() == "true":
        raise ReleaseFailure("guard", "refusing a fork")
    if not default_branch or ref != f"refs/heads/{default_branch}":
        raise ReleaseFailure("guard", "refusing a non-default branch")
    if str(confirm).strip().lower() != "true":
        raise ReleaseFailure("guard", "confirm_bootstrap must be true")
    if not expected_sha_matches(expected_sha, github_sha):
        raise ReleaseFailure("guard", "expected_sha must equal the full commit SHA")


# Characters that extend an image reference. A match needs a boundary on both sides,
# so v2.15.660 and v2.15.66-rc1 do not satisfy the check for v2.15.66.
_REFERENCE_EDGE = "A-Za-z0-9._/+@-"


def _contains_bounded(body: str, token: str) -> bool:
    """True when ``token`` occurs with a non-reference character on both sides."""
    return (
        re.search(
            rf"(?<![{_REFERENCE_EDGE}]){re.escape(token)}(?![{_REFERENCE_EDGE}])",
            body,
        )
        is not None
    )


def release_note_errors(body: str, version: str) -> list[str]:
    """Sentences an image release's body must contain. Wheel-only releases skip this."""
    parsed = parse_version(version)
    if parsed < FIRST_IMAGE_VERSION:
        return []
    errors: list[str] = []
    reference = f"{IMAGE}:v{format_version(parsed)}"
    pull = f"docker pull {reference}"
    if not (_contains_bounded(body, pull) or _contains_bounded(body, reference)):
        errors.append(f"release notes must contain `{pull}`")
    if MOVABLE_LATEST_SENTENCE not in body:
        errors.append(f"release notes must contain `{MOVABLE_LATEST_SENTENCE}`")
    if parsed == FIRST_IMAGE_VERSION and PERMANENTLY_PUBLIC_SENTENCE not in body:
        errors.append(f"first image release notes must contain `{PERMANENTLY_PUBLIC_SENTENCE}`")
    return errors


def verify_wheel_bytes(path: Path, expected_sha256: str) -> None:
    expected = expected_sha256.strip().lower()
    if not _SHA256.fullmatch(expected):
        raise ReleaseFailure("digest", "expected wheel SHA-256 must be 64 hexadecimal characters")
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise ReleaseFailure("query", f"cannot read the wheel: {exc}") from exc
    if digest.hexdigest() != expected:
        raise ReleaseFailure("digest", "wheel bytes do not match the locked SHA-256")


def admin_instructions(*, digest: str, tag: str, subject: str) -> str:
    lines = [
        f"## {subject}",
        "",
        f"Image: `{IMAGE}:{tag}`" if tag else f"Image: `{IMAGE}`",
        "",
        f"Digest: `{digest}`" if digest else "Digest: not produced",
        "",
        "Make the package public once. A public package cannot be made private again.",
        "",
        PACKAGE_SETTINGS_PATH,
        "",
        REPOSITORY_LINK_CHECK,
        "",
        "Then verify the digest from a clean client that has not logged in to the registry.",
        "Anonymous bearer negotiation is part of that check.",
        "",
        RERUN_STEPS,
        "",
    ]
    return "\n".join(lines)


def _state_from_json(data: object) -> RegistryState:
    if not isinstance(data, dict):
        raise ReleaseFailure("query", "registry state is not an object")
    tags = tuple(
        ImageTag(str(item["name"]), str(item.get("digest") or ""))
        for item in data.get("tags") or []
        if isinstance(item, dict)
    )
    releases = []
    for item in data.get("releases") or []:
        if not isinstance(item, dict):
            continue
        releases.append(
            PublishedRelease(
                version=parse_version(str(item["version"])),
                draft=bool(item.get("draft")),
                prerelease=bool(item.get("prerelease")),
            )
        )
    return RegistryState(
        tags=tags,
        releases=tuple(releases),
        visibility=data.get("visibility"),
        repository=data.get("repository"),
        package_missing=bool(data.get("package_missing")),
        error_kind=data.get("error_kind"),
        error_message=str(data.get("error_message") or ""),
    )


def _state_to_json(state: RegistryState) -> dict:
    return {
        "tags": [{"name": tag.name, "digest": tag.digest} for tag in state.tags],
        "releases": [
            {"version": format_version(item.version), "draft": item.draft, "prerelease": item.prerelease}
            for item in state.releases
        ],
        "visibility": state.visibility,
        "repository": state.repository,
        "package_missing": state.package_missing,
        "error_kind": state.error_kind,
        "error_message": state.error_message,
    }


def _write_output(path: str | None, values: Mapping[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", key):
                raise ReleaseFailure("query", f"refusing output name {key!r}")
            if "\n" in value or "\r" in value:
                raise ReleaseFailure("query", f"refusing a multiline output {key}")
            handle.write(f"{key}={value}\n")


def _load_state_file(path: Path) -> RegistryState:
    try:
        return _state_from_json(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReleaseFailure("query", f"cannot read registry state: {exc}") from exc


def _fail(exc: ReleaseFailure) -> int:
    print(f"::error::{exc}", file=sys.stderr)
    print(f"{exc.kind}: {exc}", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("bootstrap-guard")

    classify = sub.add_parser("classify-version")
    classify.add_argument("--tag", required=True)
    classify.add_argument("--github-output")

    fetch = sub.add_parser("fetch-state")
    fetch.add_argument("--output", required=True, type=Path)

    predecessor = sub.add_parser("decide-predecessor")
    predecessor.add_argument("--state", required=True, type=Path)
    predecessor.add_argument("--candidate", required=True)
    predecessor.add_argument("--baseline", required=True, type=Path)
    predecessor.add_argument("--baseline-source")
    predecessor.add_argument("--github-output")

    tag = sub.add_parser("decide-tag")
    tag.add_argument("--state", required=True, type=Path)
    tag.add_argument("--tag", required=True)
    tag.add_argument("--built-digest", required=True)
    tag.add_argument("--github-output")

    publication = sub.add_parser("decide-publication")
    publication.add_argument("--state", required=True, type=Path)
    publication.add_argument("--tag", required=True)
    publication.add_argument("--recorded", type=Path)
    publication.add_argument("--github-output")

    recorded = sub.add_parser("fetch-record")
    recorded.add_argument("--name", required=True)
    recorded.add_argument("--output", required=True, type=Path)
    recorded.add_argument("--workflow", required=True)
    recorded.add_argument("--event", action="append", required=True)
    recorded.add_argument("--ref", required=True)
    recorded.add_argument("--revision", required=True)
    recorded.add_argument("--dispatch-ref", default=_DEFAULT_DISPATCH_REF)

    confirm = sub.add_parser("confirm-publication")
    confirm.add_argument("--state", required=True, type=Path)
    confirm.add_argument("--tag", required=True)
    confirm.add_argument("--recorded", type=Path)
    confirm.add_argument("--decided", required=True)
    confirm.add_argument("--github-output")

    bind = sub.add_parser("bind-accepted")
    bind.add_argument("--index", required=True, type=Path)
    bind.add_argument("--accepted", required=True, type=Path)

    render = sub.add_parser("render-index")
    render.add_argument("--platforms", required=True, type=Path)
    render.add_argument("--output", required=True, type=Path)

    split = sub.add_parser("split-platform-build")
    split.add_argument("--index", required=True, type=Path)
    split.add_argument("--github-output")

    publish = sub.add_parser("publish-index")
    publish.add_argument("--manifest", required=True, type=Path)
    publish.add_argument("--tag", required=True)
    publish.add_argument("--accepted", required=True, type=Path)

    sub.add_parser("push-failure")

    latest = sub.add_parser("decide-latest")
    latest.add_argument("--state", required=True, type=Path)
    latest.add_argument("--candidate", required=True)
    latest.add_argument("--github-output")

    visibility = sub.add_parser("decide-visibility")
    visibility.add_argument("--state", required=True, type=Path)
    visibility.add_argument("--phase", required=True, choices=("before", "after"))
    visibility.add_argument("--github-output")

    pull = sub.add_parser("anonymous-pull")
    pull.add_argument("--reference", required=True)
    pull.add_argument("--expected-digest", required=True)

    notes = sub.add_parser("check-release-notes")
    notes.add_argument("--notes", required=True, type=Path)
    notes.add_argument("--version", required=True)

    wheel = sub.add_parser("verify-wheel")
    wheel.add_argument("--path", required=True, type=Path)
    wheel.add_argument("--sha256", required=True)

    instructions = sub.add_parser("admin-instructions")
    instructions.add_argument("--digest", default="")
    instructions.add_argument("--tag", default="")
    instructions.add_argument("--subject", default="GHCR image")

    args = parser.parse_args(argv)
    try:
        return _run(args)
    except ReleaseFailure as exc:
        if args.command == "publish-index" and exc.kind in {"auth", "permission"}:
            print(push_failure_text(exc.kind), file=sys.stderr, end="")
        return _fail(exc)


def _run(args: argparse.Namespace) -> int:
    if args.command == "bootstrap-guard":
        evaluate_bootstrap(
            event_name=os.environ.get("BOOTSTRAP_EVENT", ""),
            ref=os.environ.get("BOOTSTRAP_REF", ""),
            repository=os.environ.get("BOOTSTRAP_REPOSITORY", ""),
            expected_sha=os.environ.get("BOOTSTRAP_EXPECTED_SHA", ""),
            github_sha=os.environ.get("BOOTSTRAP_GITHUB_SHA", ""),
            confirm=os.environ.get("BOOTSTRAP_CONFIRM", ""),
            default_branch=os.environ.get("BOOTSTRAP_DEFAULT_BRANCH", ""),
            fork=os.environ.get("BOOTSTRAP_FORK", ""),
        )
        print("bootstrap dispatch accepted")
        return 0
    if args.command == "classify-version":
        version = parse_version(args.tag)
        enabled = image_release_enabled(version)
        _write_output(
            args.github_output,
            {"version": format_version(version), "image_release": "true" if enabled else "false"},
        )
        print(f"version {format_version(version)} image_release={str(enabled).lower()}")
        return 0
    if args.command == "fetch-state":
        state = fetch_state(UrllibTransport(), os.environ.get("GH_TOKEN", ""))
        args.output.write_text(json.dumps(_state_to_json(state), indent=2) + "\n", encoding="utf-8")
        if state.error_kind:
            raise ReleaseFailure(state.error_kind, state.error_message or "fetch failed")
        print(
            f"fetched package visibility={state.visibility or 'missing'} "
            f"tags={len(state.tags)} releases={len(state.releases)}"
        )
        return 0
    if args.command == "decide-predecessor":
        state = _load_state_file(args.state)
        baseline = load_baseline(args.baseline)
        version = parse_version(args.candidate)
        source = args.baseline_source or baseline_source_for(version)
        chosen = select_predecessor(
            candidate=args.candidate, state=state, baseline_source=source, baseline=baseline
        )
        _write_output(
            args.github_output,
            {
                "source": chosen.source,
                "previous_digest": chosen.digest,
                "wheel_url": chosen.wheel_url,
                "wheel_sha256": chosen.wheel_sha256,
                "wheel_version": chosen.wheel_version,
            },
        )
        print(f"predecessor source={chosen.source}")
        return 0
    if args.command == "decide-tag":
        state = _load_state_file(args.state)
        action = tag_plan(existing_digest=existing_digest(state, args.tag), built_digest=args.built_digest)
        _write_output(args.github_output, {"tag_action": action})
        print(f"tag_action={action}")
        return 0
    if args.command == "decide-publication":
        state = _load_state_file(args.state)
        plan = publication_plan(
            existing_digest=existing_digest(state, args.tag),
            recorded_digest=load_recorded_digest(args.recorded),
        )
        _write_output(
            args.github_output,
            {"action": plan.action, "digest": plan.digest},
        )
        print(f"publication action={plan.action}")
        return 0
    if args.command == "fetch-record":
        found = fetch_recorded_publication(
            UrllibTransport(),
            os.environ.get("GH_TOKEN", ""),
            args.name,
            args.output,
            record_source(
                workflow=args.workflow,
                events=list(args.event),
                ref=args.ref,
                revision=args.revision,
                dispatch_ref=args.dispatch_ref,
            ),
        )
        print("recorded digest" if found.outcome == "found" else "no recorded digest")
        return 0
    if args.command == "confirm-publication":
        state = _load_state_file(args.state)
        plan = confirm_locked_publication(
            decided=args.decided,
            existing_digest=existing_digest(state, args.tag),
            recorded_digest=load_recorded_digest(args.recorded),
        )
        _write_output(args.github_output, {"action": plan.action, "digest": plan.digest})
        print(f"publication action={plan.action}")
        return 0
    if args.command == "bind-accepted":
        index = json.loads(args.index.read_text(encoding="utf-8"))
        accepted_payload = json.loads(args.accepted.read_text(encoding="utf-8"))
        if not isinstance(index, dict) or not isinstance(accepted_payload, dict):
            raise ReleaseFailure("query", "bind input is not an object")
        bind_accepted_index(index=index, accepted=accepted_digests(accepted_payload))
        print("accepted platform digests match the index")
        return 0
    if args.command == "render-index":
        payload = json.loads(args.platforms.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ReleaseFailure("query", "platform record is not an object")
        rendered = render_index(platforms=payload["platforms"], attestations=payload["attestations"])
        args.output.write_bytes(rendered)
        print("sha256:" + hashlib.sha256(rendered).hexdigest())
        return 0
    if args.command == "split-platform-build":
        payload = json.loads(args.index.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ReleaseFailure("query", "platform build is not an object")
        parts = split_platform_build(payload)
        platform = parts["platform"]
        attestation = parts["attestation"]
        _write_output(
            args.github_output,
            {
                "platform_digest": str(platform["digest"]),
                "platform_size": str(platform["size"]),
                "platform_media_type": str(platform.get("mediaType") or ""),
                "attestation_digest": str(attestation["digest"]),
                "attestation_size": str(attestation["size"]),
                "attestation_media_type": str(attestation.get("mediaType") or ""),
            },
        )
        print(f"platform {platform['digest']}")
        return 0
    if args.command == "publish-index":
        accepted_payload = json.loads(args.accepted.read_text(encoding="utf-8"))
        if not isinstance(accepted_payload, dict):
            raise ReleaseFailure("query", "accepted platforms are not an object")
        digest = publish_verified_index(
            manifest=args.manifest.read_bytes(),
            tag=args.tag,
            accepted=accepted_digests(accepted_payload),
            transport=UrllibTransport(),
            github_username=os.environ.get("GITHUB_ACTOR", ""),
            github_token=os.environ.get("GH_TOKEN", ""),
        )
        print(digest)
        return 0
    if args.command == "push-failure":
        # This command explains a failed image push, so it uses the permission kind.
        print(push_failure_text("permission"), end="")
        return 0
    if args.command == "decide-latest":
        state = _load_state_file(args.state)
        _require_query_ok(state)
        promote = promotion_for(parse_version(args.candidate), state.tags)
        _write_output(args.github_output, {"promote": promote})
        print(f"promote={promote}")
        return 0
    if args.command == "decide-visibility":
        state = _load_state_file(args.state)
        decision = visibility_decision(phase=args.phase, state=state)
        _write_output(
            args.github_output,
            {
                "visibility": decision.visibility,
                "push_allowed": "true" if decision.push_allowed else "false",
                "release_allowed": "true" if decision.release_allowed else "false",
            },
        )
        print(
            f"visibility={decision.visibility} push_allowed={str(decision.push_allowed).lower()} "
            f"release_allowed={str(decision.release_allowed).lower()}"
        )
        return 0
    if args.command == "anonymous-pull":
        found = anonymous_pull(
            reference=args.reference,
            expected_index_digest=args.expected_digest,
            transport=UrllibTransport(),
        )
        print(f"anonymous index {found['index']}")
        for platform in REQUIRED_PLATFORMS:
            print(f"anonymous {platform} {found[platform]}")
        return 0
    if args.command == "check-release-notes":
        body = args.notes.read_text(encoding="utf-8")
        errors = release_note_errors(body, args.version)
        if errors:
            raise ReleaseFailure("guard", "; ".join(errors))
        print("release notes include the image lines")
        return 0
    if args.command == "verify-wheel":
        verify_wheel_bytes(args.path, args.sha256)
        print("wheel bytes match")
        return 0
    if args.command == "admin-instructions":
        print(admin_instructions(digest=args.digest, tag=args.tag, subject=args.subject), end="")
        return 0
    raise ReleaseFailure("query", f"unknown command {args.command}")


if __name__ == "__main__":
    sys.exit(main())
