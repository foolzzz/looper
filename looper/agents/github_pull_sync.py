"""NAT-Friendly Read-Only GitHub Pull Sync (Wave 9-D).

Provides incremental cursor-based synchronization of GitHub Issues and Pull
Requests without requiring a publicly reachable webhook endpoint:

- Strict ``owner/name`` repository validation (``validate_github_repo``);
- Deterministic cursor key storage in ``system_settings``
  (``github_pull_sync.cursor.<owner>/<name>``);
- Read-only ``gh api --method GET`` fetcher with ``stdin=subprocess.DEVNULL``
  and explicit timeouts (never mutating remote GitHub state);
- Canonical ``InboundEvent`` normalization distinguishing ``pull_request`` vs
  ``issue``, preserving ``(system, entity_id, revision)`` idempotent
  deduplication and bot detection through ``inbound_bus.process_inbound_event``;
- Monotonic watermark advancement that persists the newest observed
  ``updated_at`` only after a clean fetch and dispatch pass.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import subprocess
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from ..db import system_settings
from . import github_connector, inbound_bus

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CURSOR_KEY_PREFIX = "github_pull_sync.cursor."
_GH_SUBPROCESS_TIMEOUT_SECONDS = 15.0
_FETCH_ASYNC_TIMEOUT_SECONDS = 20.0
DEFAULT_PER_PAGE = 30
MAX_PER_PAGE = 100


def validate_github_repo(repo: str) -> str:
    """Validate and normalize a GitHub repository identifier in ``owner/name`` form."""
    if not isinstance(repo, str):
        raise ValueError("GitHub repo must be a string in 'owner/name' format")
    cleaned = repo.strip()
    if not _REPO_RE.fullmatch(cleaned):
        raise ValueError(
            f"invalid GitHub repo {repo!r}; expected strict 'owner/name' matching "
            "'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'"
        )
    owner, name = cleaned.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        raise ValueError(f"invalid GitHub repo {repo!r}; path traversal segments are forbidden")
    return cleaned


def cursor_setting_key(repo: str) -> str:
    """Return the ``system_settings`` key holding the incremental ``since`` watermark."""
    return f"{_CURSOR_KEY_PREFIX}{validate_github_repo(repo)}"


def _parse_iso_timestamp(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _is_newer_timestamp(candidate: str, current: str | None) -> bool:
    cand_dt = _parse_iso_timestamp(candidate)
    if current is None:
        return bool(candidate.strip())
    curr_dt = _parse_iso_timestamp(current)
    if cand_dt is not None and curr_dt is not None:
        return cand_dt > curr_dt
    return candidate > current


def _fetch_github_issues_via_gh(
    repo: str,
    *,
    since: str | None = None,
    per_page: int = DEFAULT_PER_PAGE,
) -> list[dict[str, Any]]:
    """Read-only fetch of updated GitHub issues/PRs via ``gh api --method GET``."""
    clean_repo = validate_github_repo(repo)
    bounded_per_page = max(1, min(int(per_page), MAX_PER_PAGE))
    clean_since = (since or "").strip() or None

    params: dict[str, str] = {
        "state": "all",
        "sort": "updated",
        "direction": "asc" if clean_since else "desc",
        "per_page": str(bounded_per_page),
    }
    if clean_since is not None:
        params["since"] = clean_since

    endpoint = f"repos/{clean_repo}/issues?{urlencode(params)}"
    cmd = ["gh", "api", "--method", "GET", endpoint]
    completed = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=_GH_SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(f"gh api read failed for {clean_repo} (exit {completed.returncode}): {detail}")

    try:
        parsed = json.loads(completed.stdout or "[]")
    except ValueError as exc:
        raise RuntimeError(f"gh api returned invalid JSON for {clean_repo}") from exc
    if not isinstance(parsed, list):
        raise RuntimeError(f"gh api returned unexpected payload type {type(parsed).__name__} for {clean_repo}")
    return [dict(entry) for entry in parsed if isinstance(entry, Mapping)]


def _extract_item_actor(item: Mapping[str, Any]) -> tuple[str, bool]:
    user = item.get("user")
    if not isinstance(user, Mapping):
        return "", False
    login = str(user.get("login") or "").strip()
    user_type = str(user.get("type") or "").strip().lower()
    is_bot = user_type == "bot" or login.lower().endswith("[bot]")
    return login, is_bot


def issue_item_to_inbound_event(
    repo: str,
    item: Mapping[str, Any],
    *,
    manager_id: str = "manager",
) -> inbound_bus.InboundEvent:
    """Convert a GitHub REST ``/issues`` item (issue or PR) into a canonical ``InboundEvent``."""
    clean_repo = validate_github_repo(repo)
    if not isinstance(item, Mapping):
        raise ValueError("GitHub issue item must be a mapping")

    raw_number = item.get("number")
    if isinstance(raw_number, bool) or raw_number is None:
        raise ValueError("GitHub issue item missing integer 'number'")
    try:
        number = int(raw_number)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"GitHub issue item has invalid 'number': {raw_number!r}") from exc
    if number < 1:
        raise ValueError(f"GitHub issue item 'number' must be >= 1, got {number}")

    is_pr = "pull_request" in item and item.get("pull_request") is not None
    entity_kind = "pull_request" if is_pr else "issue"
    entity_ref = f"{clean_repo}#{number}"
    subject_key = f"github:{entity_ref}"

    updated_at = str(item.get("updated_at") or "").strip()
    created_at = str(item.get("created_at") or "").strip()
    revision = updated_at or created_at or str(item.get("id") or number)
    dedupe_key = f"github:{entity_ref}:{revision}"

    author_id, is_bot = _extract_item_actor(item)
    title = str(item.get("title") or "").strip()
    body = str(item.get("body") or "")
    state = str(item.get("state") or "").strip()
    html_url = str(item.get("html_url") or "").strip()
    summary = f"[{entity_kind}] {entity_ref}: {title}" if title else f"[{entity_kind}] {entity_ref}"

    head = item.get("head")
    head_sha = str(head.get("sha") or "").strip() if isinstance(head, Mapping) else ""
    fingerprint = github_connector.compute_pr_fingerprint(head_sha, scope="pr") if head_sha else ""

    cleaned_manager = (manager_id or "").strip() or None
    payload_summary: dict[str, Any] = {
        "source_system": "github",
        "repository": clean_repo,
        "number": number,
        "entity_kind": entity_kind,
        "entity_ref": entity_ref,
        "revision": revision,
        "updated_at": updated_at,
        "state": state,
        "html_url": html_url,
        "summary": summary,
        "is_pull_request": is_pr,
        "sync_mode": "pull",
        "payload": {
            "id": item.get("id"),
            "number": number,
            "state": state,
            "updated_at": updated_at,
            "created_at": created_at,
            "html_url": html_url,
        },
    }

    return inbound_bus.InboundEvent(
        source_kind=inbound_bus.SourceKind.GITHUB,
        dedupe_key=dedupe_key,
        source_ref=f"github:{clean_repo}",
        subject_key=subject_key,
        author_id=author_id,
        is_bot=is_bot,
        routed_manager_id=cleaned_manager,
        entity_kind=entity_kind,
        entity_ref=entity_ref,
        fingerprint=fingerprint,
        title=title,
        body=body,
        payload_summary=payload_summary,
    )


async def _invoke_fetcher(
    fetcher: Callable[..., Any] | None,
    repo: str,
    *,
    since: str | None,
    per_page: int,
) -> Sequence[Mapping[str, Any]]:
    async with asyncio.timeout(_FETCH_ASYNC_TIMEOUT_SECONDS):
        if fetcher is None:
            result = await asyncio.to_thread(
                _fetch_github_issues_via_gh,
                repo,
                since=since,
                per_page=per_page,
            )
        else:
            sig = inspect.signature(fetcher)
            accepts_kwargs = any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            call_kwargs: dict[str, Any] = {}
            if accepts_kwargs or "since" in sig.parameters:
                call_kwargs["since"] = since
            if accepts_kwargs or "per_page" in sig.parameters:
                call_kwargs["per_page"] = per_page
            called = fetcher(repo, **call_kwargs)
            result = await called if inspect.isawaitable(called) else called

    if not isinstance(result, Sequence) or isinstance(result, (str, bytes)):
        raise RuntimeError(f"GitHub pull fetcher returned non-sequence result: {type(result).__name__}")
    return result


async def sync_github_repo_events(
    repo: str,
    *,
    manager_id: str = "manager",
    fetcher: Callable[..., Any] | None = None,
    now: datetime | None = None,
    per_page: int = DEFAULT_PER_PAGE,
    manager_capabilities: Iterable[str] | None = None,
    bot_identities: Collection[str] | None = None,
    pool=None,
) -> dict[str, Any]:
    """Incrementally pull updated GitHub issues/PRs and route them through ``inbound_bus``.

    Loads the repo's ``since`` cursor from ``system_settings``, fetches updated
    items via ``fetcher`` (or read-only ``gh api``), dispatches each normalized
    event through ``inbound_bus.process_inbound_event``, and advances the stored
    cursor to the newest observed ``updated_at`` only when the entire pass
    completes cleanly.
    """
    clean_repo = validate_github_repo(repo)
    setting_key = cursor_setting_key(clean_repo)

    stored = await system_settings.get_settings([setting_key], pool=pool)
    since = (stored.get(setting_key) or "").strip() or None

    items = await _invoke_fetcher(fetcher, clean_repo, since=since, per_page=per_page)

    dispatched = 0
    deduped = 0
    filtered = 0
    newest_cursor = since

    for item in items:
        event = issue_item_to_inbound_event(clean_repo, item, manager_id=manager_id)
        result = await inbound_bus.process_inbound_event(
            event,
            manager_capabilities=manager_capabilities,
            bot_identities=bot_identities,
            pool=pool,
        )
        if result.decision is inbound_bus.EventDecision.DISPATCHED:
            dispatched += 1
        elif result.decision is inbound_bus.EventDecision.DEDUPED or result.deduped:
            deduped += 1
        else:
            filtered += 1

        item_updated_at = str(item.get("updated_at") or "").strip()
        if item_updated_at and _is_newer_timestamp(item_updated_at, newest_cursor):
            newest_cursor = item_updated_at

    if items and newest_cursor is not None and newest_cursor != since:
        await system_settings.put_settings({setting_key: newest_cursor}, pool=pool)

    _ = now  # Accepted for caller-supplied clock symmetry; cursor stays anchored to GitHub updated_at.
    return {
        "repo": clean_repo,
        "fetched": len(items),
        "dispatched": dispatched,
        "deduped": deduped,
        "filtered": filtered,
        "cursor": newest_cursor,
    }
