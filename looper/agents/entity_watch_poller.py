"""Autonomous exponential-backoff poller for GitHub PR ``EntityWatch`` rows.

Monitors active pull request watches without requiring an external webhook tunnel:
- Zero overhead when ``entity_watches`` has no active rows (sweep is a no-op);
- Bounded exponential backoff per watch: starts at 3 minutes (``180s``), doubles
  on unchanged polls up to a 1-hour cap (``3600s``), and resets immediately to
  ``180s`` when an actionable change is observed;
- Auto-resolves watches to ``WatchState.RESOLVED`` when the PR is ``MERGED`` or
  ``CLOSED`` and clears the polling schedule;
- Auto-pauses watches to ``WatchState.HUMAN_TAKEOVER_PAUSED`` via
  ``entity_watch.record_human_activity`` when ``detect_human_commits`` is enabled
  and a non-bot, non-agent author pushes a new head commit;
- Dispatches unified ``InboundEvent`` records via ``inbound_bus.process_inbound_event``
  for newly failing CI checks and new human or allowlisted-bot review comments
  (filtering non-allowlisted bot noise via ``entity_watch.is_bot_comment_allowed``).

Never uses ``asyncio.wait_for`` (uses ``asyncio.timeout`` everywhere).
Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import math
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import digital_employee_autonomy as db_autonomy
from . import entity_watch, inbound_bus

logger = logging.getLogger(__name__)

INITIAL_INTERVAL_SECONDS = 180.0
MAX_INTERVAL_SECONDS = 3600.0
SWEEP_INTERVAL_SECONDS = 30.0
FETCH_TIMEOUT_SECONDS = 15.0

SUPPORTED_GITHUB_PR_KINDS: frozenset[str] = frozenset({"pull_request", "github_pr"})
ACTIVE_POLL_STATES: frozenset[str] = frozenset({
    entity_watch.WatchState.WATCHING.value,
    entity_watch.WatchState.TRIAGING.value,
    entity_watch.WatchState.WAITING_GATE.value,
    entity_watch.WatchState.ACTING.value,
})

_GH_PR_JSON_FIELDS = "state,headRefOid,mergeStateStatus,statusCheckRollup,latestReviews,comments,commits"
_FAILING_CHECK_STATES: frozenset[str] = frozenset({
    "FAILURE",
    "ERROR",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
})
_MAX_SEEN_COMMENT_IDS = 200
_MAX_BODY_PREVIEW = 2000

_GH_ENV_PASSTHROUGH: frozenset[str] = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "LANG",
    "LANGUAGE",
    "XDG_CONFIG_HOME",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_HOST",
    "GH_CONFIG_DIR",
    "GH_ENTERPRISE_TOKEN",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "SSH_AUTH_SOCK",
})

_REPO_SEGMENT = r"[A-Za-z0-9_.-]+"
_SHORTHAND_PR_RE = re.compile(rf"^({_REPO_SEGMENT})/({_REPO_SEGMENT})#([1-9][0-9]*)$")
_GITHUB_URL_PR_RE = re.compile(
    rf"^https://github\.com/({_REPO_SEGMENT})/({_REPO_SEGMENT})/pull/([1-9][0-9]*)(?:[/?#].*)?$"
)


def _valid_repo_part(segment: str) -> bool:
    return bool(segment) and segment not in (".", "..") and ".." not in segment


def parse_github_pr_ref(entity_ref: str) -> tuple[str, int] | None:
    """Parse ``owner/repo#123`` or ``https://github.com/owner/repo/pull/123``.

    Returns ``("owner/repo", 123)`` or ``None`` for malformed or non-GitHub refs.
    """
    if not isinstance(entity_ref, str):
        return None
    cleaned = entity_ref.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None
    match = _SHORTHAND_PR_RE.match(cleaned) or _GITHUB_URL_PR_RE.match(cleaned)
    if not match:
        return None
    owner, repo, num_text = match.groups()
    if not (_valid_repo_part(owner) and _valid_repo_part(repo)):
        return None
    number = int(num_text)
    if number <= 0:
        return None
    return f"{owner}/{repo}", number


def next_backoff_interval(current_interval: float, *, changed: bool) -> float:
    """Compute the next poll interval using bounded exponential backoff.

    Resets to ``INITIAL_INTERVAL_SECONDS`` (180s) when ``changed=True``;
    otherwise doubles up to ``MAX_INTERVAL_SECONDS`` (3600s).
    """
    if changed:
        return INITIAL_INTERVAL_SECONDS
    if isinstance(current_interval, bool) or not isinstance(current_interval, (int, float)):
        return INITIAL_INTERVAL_SECONDS
    value = float(current_interval)
    if not math.isfinite(value) or value <= 0.0:
        return INITIAL_INTERVAL_SECONDS
    return min(MAX_INTERVAL_SECONDS, max(INITIAL_INTERVAL_SECONDS, value * 2.0))


def _gh_env(token: str | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in _GH_ENV_PASSTHROUGH or key.startswith("LC_")
    }
    env["GH_PROMPT_DISABLED"] = "1"
    env["NO_COLOR"] = "1"
    if token:
        env["GH_TOKEN"] = token
    return env


def _fetch_github_pr_snapshot(
    repo: str,
    number: int,
    *,
    token: str | None = None,
) -> dict[str, Any] | None:
    """Read-only GitHub PR snapshot via ``gh pr view --json ...`` (never mutates remote state)."""
    if not isinstance(repo, str) or not parse_github_pr_ref(f"{repo}#{number}"):
        return None
    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                str(int(number)),
                "--repo",
                repo,
                "--json",
                _GH_PR_JSON_FIELDS,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=FETCH_TIMEOUT_SECONDS,
            check=False,
            env=_gh_env(token),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        logger.debug("entity_watch_poller: gh pr view failed for %s#%s", repo, number, exc_info=True)
        return None
    if proc.returncode != 0 or not proc.stdout:
        logger.debug(
            "entity_watch_poller: gh pr view exited %d for %s#%s",
            proc.returncode,
            repo,
            number,
        )
        return None
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _normalize_actor(name: str) -> str:
    return (name or "").strip().lower().lstrip("@")


def _extract_author_and_bot(raw_author: Any) -> tuple[str, bool]:
    if isinstance(raw_author, Mapping):
        login = str(raw_author.get("login") or raw_author.get("name") or "").strip()
        typename = str(raw_author.get("type") or raw_author.get("__typename") or "").strip().lower()
        is_bot = bool(
            raw_author.get("is_bot")
            or typename == "bot"
            or login.lower().endswith("[bot]")
        )
        return login, is_bot
    if isinstance(raw_author, str):
        login = raw_author.strip()
        return login, login.lower().endswith("[bot]")
    return "", False


def _extract_failing_checks(snapshot: Mapping[str, Any]) -> list[str]:
    rollup = snapshot.get("statusCheckRollup")
    if not isinstance(rollup, Sequence) or isinstance(rollup, (str, bytes)):
        return []
    failing: set[str] = set()
    for idx, entry in enumerate(rollup):
        if not isinstance(entry, Mapping):
            continue
        conclusion = str(entry.get("conclusion") or "").strip().upper()
        state = str(entry.get("state") or entry.get("status") or "").strip().upper()
        bucket = str(entry.get("bucket") or "").strip().lower()
        if bucket == "fail" or conclusion in _FAILING_CHECK_STATES or state in _FAILING_CHECK_STATES:
            name = str(entry.get("name") or entry.get("context") or f"check-{idx}").strip()
            if name:
                failing.add(name)
    return sorted(failing)


def _extract_comment_entries(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _append(entry: dict[str, Any]) -> None:
        item_id = entry["id"]
        if item_id in seen:
            return
        seen.add(item_id)
        entries.append(entry)

    reviews = snapshot.get("latestReviews")
    if isinstance(reviews, Sequence) and not isinstance(reviews, (str, bytes)):
        for idx, rev in enumerate(reviews):
            if not isinstance(rev, Mapping):
                continue
            review_state = str(rev.get("state") or "").strip().upper()
            if review_state == "DISMISSED":
                continue
            body = str(rev.get("body") or "").strip()
            if not body and review_state not in ("CHANGES_REQUESTED", "APPROVED"):
                continue
            author, is_bot = _extract_author_and_bot(rev.get("author"))
            if not is_bot and bool(rev.get("is_bot")):
                is_bot = True
            rev_id = str(rev.get("id") or f"review:{idx}:{author}:{review_state}")
            _append({
                "id": rev_id,
                "kind": "pull_request_review",
                "author": author,
                "is_bot": is_bot,
                "body": body[:_MAX_BODY_PREVIEW],
                "state": review_state or "COMMENTED",
                "created_at": str(rev.get("submittedAt") or rev.get("createdAt") or ""),
            })

    comments = snapshot.get("comments")
    if isinstance(comments, Sequence) and not isinstance(comments, (str, bytes)):
        for idx, comment in enumerate(comments):
            if not isinstance(comment, Mapping):
                continue
            body = str(comment.get("body") or "").strip()
            if not body:
                continue
            author, is_bot = _extract_author_and_bot(comment.get("author"))
            if not is_bot and bool(comment.get("is_bot")):
                is_bot = True
            comment_id = str(comment.get("id") or f"comment:{idx}:{author}")
            _append({
                "id": comment_id,
                "kind": "pr_comment",
                "author": author,
                "is_bot": is_bot,
                "body": body[:_MAX_BODY_PREVIEW],
                "state": "COMMENTED",
                "created_at": str(comment.get("createdAt") or ""),
            })

    return entries


def _extract_latest_commit_author(snapshot: Mapping[str, Any]) -> tuple[str, bool]:
    commits = snapshot.get("commits")
    if not isinstance(commits, Sequence) or isinstance(commits, (str, bytes)) or not commits:
        return "", False
    latest = commits[-1]
    if not isinstance(latest, Mapping):
        return "", False
    authors = latest.get("authors")
    if isinstance(authors, Sequence) and not isinstance(authors, (str, bytes)) and authors:
        login, is_bot = _extract_author_and_bot(authors[0])
        if login:
            return login, is_bot
    for key in ("author", "committer"):
        if key in latest:
            login, is_bot = _extract_author_and_bot(latest.get(key))
            if login:
                return login, is_bot
    return "", False


def compute_snapshot_signature(snapshot: Mapping[str, Any]) -> str:
    """Compute a deterministic digest of PR head SHA, failing checks, and comment/review state."""
    pr_state = str(snapshot.get("state") or "").strip().upper()
    head_sha = str(snapshot.get("headRefOid") or "").strip()
    failing_checks = _extract_failing_checks(snapshot)
    comments = _extract_comment_entries(snapshot)
    latest_id = comments[-1]["id"] if comments else ""
    canonical = json.dumps(
        {
            "state": pr_state,
            "head_sha": head_sha,
            "failing_checks": failing_checks,
            "comment_count": len(comments),
            "latest_id": latest_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _current_interval(meta: Mapping[str, Any]) -> float:
    raw = meta.get("poll_interval_seconds")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return INITIAL_INTERVAL_SECONDS
    val = float(raw)
    if not math.isfinite(val) or val <= 0.0:
        return INITIAL_INTERVAL_SECONDS
    return min(MAX_INTERVAL_SECONDS, max(INITIAL_INTERVAL_SECONDS, val))


async def _invoke_fetcher(
    fetcher: Callable[..., Any] | None,
    repo: str,
    number: int,
    *,
    token: str | None = None,
) -> dict[str, Any] | None:
    try:
        async with asyncio.timeout(FETCH_TIMEOUT_SECONDS + 2.0):
            if fetcher is None:
                res = await asyncio.to_thread(_fetch_github_pr_snapshot, repo, number, token=token)
            elif inspect.iscoroutinefunction(fetcher):
                res = await fetcher(repo, number)
            else:
                res = fetcher(repo, number)
                if inspect.isawaitable(res):
                    res = await res
    except TimeoutError:
        logger.debug("entity_watch_poller: snapshot fetch timed out for %s#%d", repo, number)
        return None
    except Exception:
        logger.debug("entity_watch_poller: snapshot fetch raised for %s#%d", repo, number, exc_info=True)
        return None
    return dict(res) if isinstance(res, Mapping) else None


async def _persist_watch(watch: entity_watch.EntityWatch, *, pool=None) -> dict[str, Any]:
    return await db_autonomy.upsert_watch(
        watch_id=watch.watch_id or None,
        manager_id=watch.manager_id,
        entity_kind=watch.entity_kind,
        entity_ref=watch.entity_ref,
        state=watch.state.value,
        last_fingerprint=watch.last_fingerprint,
        attempt_count=watch.attempt_count,
        max_attempts=watch.max_attempts,
        human_takeover=watch.human_takeover,
        bot_allowlist=watch.bot_allowlist,
        metadata=watch.metadata,
        pool=pool,
    )


async def poll_watch_once(
    watch_row: entity_watch.EntityWatch | Mapping[str, Any],
    *,
    fetcher: Callable[..., Any] | None = None,
    now: datetime | None = None,
    token: str | None = None,
    pool=None,
) -> dict[str, Any]:
    """Poll one ``EntityWatch`` record once and apply state/backoff/event transitions."""
    watch = (
        watch_row
        if isinstance(watch_row, entity_watch.EntityWatch)
        else entity_watch.EntityWatch.from_mapping(watch_row)
    )
    now_dt = _utc_now(now)
    now_iso = now_dt.isoformat()

    if watch.entity_kind not in SUPPORTED_GITHUB_PR_KINDS:
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "skipped",
            "changed": False,
            "state": watch.state.value,
            "dispatched_events": 0,
            "next_interval_seconds": None,
            "next_poll_at": None,
            "reason": "unsupported_entity_kind",
        }

    if watch.state.value not in ACTIVE_POLL_STATES:
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "skipped",
            "changed": False,
            "state": watch.state.value,
            "dispatched_events": 0,
            "next_interval_seconds": None,
            "next_poll_at": None,
            "reason": f"inactive_state:{watch.state.value}",
        }

    parsed = parse_github_pr_ref(watch.entity_ref)
    if parsed is None:
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "skipped",
            "changed": False,
            "state": watch.state.value,
            "dispatched_events": 0,
            "next_interval_seconds": None,
            "next_poll_at": None,
            "reason": "invalid_github_pr_ref",
        }

    repo, number = parsed
    meta = dict(watch.metadata)
    cur_interval = _current_interval(meta)

    snapshot = await _invoke_fetcher(fetcher, repo, number, token=token)
    if snapshot is None:
        next_interval = next_backoff_interval(cur_interval, changed=False)
        next_poll_at = (now_dt + timedelta(seconds=next_interval)).isoformat()
        meta["last_polled_at"] = now_iso
        meta["last_poll_error"] = "snapshot_unavailable"
        meta["poll_interval_seconds"] = next_interval
        meta["next_poll_at"] = next_poll_at
        updated_err = entity_watch.EntityWatch.from_mapping({**watch.to_dict(), "metadata": meta})
        persisted = await _persist_watch(updated_err, pool=pool)
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "error",
            "changed": False,
            "state": watch.state.value,
            "dispatched_events": 0,
            "next_interval_seconds": next_interval,
            "next_poll_at": next_poll_at,
            "reason": "snapshot_unavailable",
            "watch": persisted,
        }

    sig = compute_snapshot_signature(snapshot)
    pr_state = str(snapshot.get("state") or "").strip().upper()
    head_sha = str(snapshot.get("headRefOid") or "").strip()
    failing_checks = _extract_failing_checks(snapshot)
    comment_entries = _extract_comment_entries(snapshot)

    # Case 1: MERGED or CLOSED -> transition cleanly to RESOLVED and clear backoff schedule.
    if pr_state in ("MERGED", "CLOSED"):
        resolved_model, _ = entity_watch.transition_watch(
            watch,
            entity_watch.WatchState.RESOLVED,
            fingerprint=head_sha or None,
            reason=f"pr_{pr_state.lower()}",
        )
        resolved_meta = dict(resolved_model.metadata)
        resolved_meta.pop("poll_interval_seconds", None)
        resolved_meta.pop("next_poll_at", None)
        resolved_meta.pop("last_poll_error", None)
        resolved_meta["last_polled_at"] = now_iso
        resolved_meta["last_polled_sig"] = sig
        resolved_meta["resolved_pr_state"] = pr_state
        final_resolved = entity_watch.EntityWatch.from_mapping(
            {**resolved_model.to_dict(), "metadata": resolved_meta}
        )
        persisted = await _persist_watch(final_resolved, pool=pool)
        logger.info(
            "entity_watch_poller: auto-resolved watch %s (%s#%d state=%s)",
            watch.watch_id,
            repo,
            number,
            pr_state,
        )
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "resolved",
            "changed": True,
            "state": entity_watch.WatchState.RESOLVED.value,
            "dispatched_events": 0,
            "next_interval_seconds": None,
            "next_poll_at": None,
            "reason": f"pr_{pr_state.lower()}",
            "watch": persisted,
        }

    head_changed = bool(head_sha and watch.last_fingerprint and head_sha != watch.last_fingerprint)

    # Case 2: Human commit takeover detection.
    if head_changed and bool(meta.get("detect_human_commits")):
        commit_author, commit_is_bot = _extract_latest_commit_author(snapshot)
        raw_agent_authors = meta.get("agent_authors")
        agent_authors = (
            {_normalize_actor(str(a)) for a in raw_agent_authors if _normalize_actor(str(a))}
            if isinstance(raw_agent_authors, Sequence) and not isinstance(raw_agent_authors, (str, bytes))
            else set()
        )
        norm_author = _normalize_actor(commit_author)
        if (
            norm_author
            and not commit_is_bot
            and norm_author not in agent_authors
            and not inbound_bus.is_self_bot_author(commit_author)
        ):
            paused_model = entity_watch.record_human_activity(
                watch,
                actor=commit_author,
                summary=f"human commit {head_sha[:12]} on {repo}#{number}",
            )
            paused_meta = dict(paused_model.metadata)
            paused_meta.pop("poll_interval_seconds", None)
            paused_meta.pop("next_poll_at", None)
            paused_meta.pop("last_poll_error", None)
            paused_meta["last_polled_at"] = now_iso
            paused_meta["last_polled_sig"] = sig
            final_paused = entity_watch.EntityWatch.from_mapping(
                {
                    **paused_model.to_dict(),
                    "last_fingerprint": head_sha,
                    "metadata": paused_meta,
                }
            )
            persisted = await _persist_watch(final_paused, pool=pool)
            logger.info(
                "entity_watch_poller: paused watch %s due to human commit by %s on %s#%d",
                watch.watch_id,
                commit_author,
                repo,
                number,
            )
            return {
                "watch_id": watch.watch_id,
                "entity_ref": watch.entity_ref,
                "status": "human_takeover_paused",
                "changed": True,
                "state": entity_watch.WatchState.HUMAN_TAKEOVER_PAUSED.value,
                "dispatched_events": 0,
                "next_interval_seconds": None,
                "next_poll_at": None,
                "reason": f"human_commit:{commit_author}",
                "watch": persisted,
            }

    # Evaluate newly failing checks and newly arrived comments/reviews.
    raw_seen_failing = meta.get("seen_failing_checks")
    prev_failing = (
        set()
        if head_changed
        else (
            {str(item) for item in raw_seen_failing}
            if isinstance(raw_seen_failing, Sequence) and not isinstance(raw_seen_failing, (str, bytes))
            else set()
        )
    )
    new_failing = [name for name in failing_checks if name not in prev_failing]

    raw_seen_comments = meta.get("seen_comment_ids")
    seen_comment_list = (
        [str(item) for item in raw_seen_comments]
        if isinstance(raw_seen_comments, Sequence) and not isinstance(raw_seen_comments, (str, bytes))
        else []
    )
    seen_comment_set = set(seen_comment_list)

    actionable_comments: list[dict[str, Any]] = []
    for entry in comment_entries:
        cid = entry["id"]
        if cid in seen_comment_set:
            continue
        seen_comment_set.add(cid)
        seen_comment_list.append(cid)
        author = entry["author"]
        is_bot = bool(entry["is_bot"])
        if inbound_bus.is_self_bot_author(author):
            continue
        if not entity_watch.is_bot_comment_allowed(watch, author=author, is_bot=is_bot):
            continue
        actionable_comments.append(entry)

    bounded_seen_comments = seen_comment_list[-_MAX_SEEN_COMMENT_IDS:]
    next_fingerprint = head_sha or watch.last_fingerprint

    # Case 3: Actionable new failing checks, new allowlisted/human review comments, or head SHA advance.
    if new_failing or actionable_comments or head_changed:
        events_to_dispatch: list[inbound_bus.InboundEvent] = []
        if new_failing:
            checks_key = ",".join(new_failing)
            events_to_dispatch.append(
                inbound_bus.InboundEvent(
                    source_kind=inbound_bus.SourceKind.GITHUB,
                    dedupe_key=f"ewpoll:{watch.watch_id}:checks:{head_sha or 'nohead'}:{checks_key}",
                    source_ref=f"github:{repo}#{number}",
                    subject_key=f"github:{repo}#{number}",
                    author_id="github-ci",
                    is_bot=False,
                    is_human_takeover_signal=False,
                    routed_manager_id=watch.manager_id,
                    entity_kind=watch.entity_kind,
                    entity_ref=watch.entity_ref,
                    fingerprint=next_fingerprint,
                    title=f"PR {repo}#{number} failing checks: {', '.join(new_failing)}",
                    body=f"Failing checks detected on {repo}#{number}: {', '.join(new_failing)}",
                    payload_summary={
                        "event": "failing_checks",
                        "repo": repo,
                        "pr_number": number,
                        "head_sha": head_sha,
                        "failing_checks": new_failing,
                        "merge_state_status": snapshot.get("mergeStateStatus"),
                    },
                )
            )
        for item in actionable_comments:
            events_to_dispatch.append(
                inbound_bus.InboundEvent(
                    source_kind=inbound_bus.SourceKind.GITHUB,
                    dedupe_key=f"ewpoll:{watch.watch_id}:comment:{item['id']}",
                    source_ref=f"github:{repo}#{number}",
                    subject_key=f"github:{repo}#{number}",
                    author_id=item["author"],
                    is_bot=bool(item["is_bot"]),
                    is_human_takeover_signal=False,
                    routed_manager_id=watch.manager_id,
                    entity_kind=watch.entity_kind,
                    entity_ref=watch.entity_ref,
                    fingerprint=next_fingerprint,
                    title=f"PR {repo}#{number} {item['kind']} by {item['author'] or 'reviewer'}",
                    body=item["body"],
                    payload_summary={
                        "event": item["kind"],
                        "repo": repo,
                        "pr_number": number,
                        "comment_id": item["id"],
                        "review_state": item.get("state"),
                        "head_sha": head_sha,
                    },
                )
            )

        dispatched = 0
        for ev in events_to_dispatch:
            res = await inbound_bus.process_inbound_event(ev, pool=pool)
            if res.decision is inbound_bus.EventDecision.DISPATCHED:
                dispatched += 1

        next_interval = next_backoff_interval(cur_interval, changed=True)
        next_poll_at = (now_dt + timedelta(seconds=next_interval)).isoformat()
        meta["last_polled_at"] = now_iso
        meta["last_polled_sig"] = sig
        meta["poll_interval_seconds"] = next_interval
        meta["next_poll_at"] = next_poll_at
        meta["seen_failing_checks"] = failing_checks
        meta["seen_comment_ids"] = bounded_seen_comments
        meta.pop("last_poll_error", None)
        updated_watch = entity_watch.EntityWatch.from_mapping(
            {
                **watch.to_dict(),
                "last_fingerprint": next_fingerprint,
                "metadata": meta,
            }
        )
        persisted = await _persist_watch(updated_watch, pool=pool)
        reasons: list[str] = []
        if new_failing:
            reasons.append("failing_checks")
        if actionable_comments:
            reasons.append("review_comments")
        if head_changed:
            reasons.append("head_sha_changed")
        return {
            "watch_id": watch.watch_id,
            "entity_ref": watch.entity_ref,
            "status": "changed",
            "changed": True,
            "state": watch.state.value,
            "dispatched_events": dispatched,
            "next_interval_seconds": next_interval,
            "next_poll_at": next_poll_at,
            "reason": ",".join(reasons),
            "watch": persisted,
        }

    # Case 4: No actionable change -> double backoff interval up to MAX_INTERVAL_SECONDS.
    next_interval = next_backoff_interval(cur_interval, changed=False)
    next_poll_at = (now_dt + timedelta(seconds=next_interval)).isoformat()
    meta["last_polled_at"] = now_iso
    meta["last_polled_sig"] = sig
    meta["poll_interval_seconds"] = next_interval
    meta["next_poll_at"] = next_poll_at
    meta["seen_failing_checks"] = failing_checks
    meta["seen_comment_ids"] = bounded_seen_comments
    meta.pop("last_poll_error", None)
    unchanged_watch = entity_watch.EntityWatch.from_mapping(
        {
            **watch.to_dict(),
            "last_fingerprint": next_fingerprint,
            "metadata": meta,
        }
    )
    persisted = await _persist_watch(unchanged_watch, pool=pool)
    return {
        "watch_id": watch.watch_id,
        "entity_ref": watch.entity_ref,
        "status": "unchanged",
        "changed": False,
        "state": watch.state.value,
        "dispatched_events": 0,
        "next_interval_seconds": next_interval,
        "next_poll_at": next_poll_at,
        "reason": "no_change",
        "watch": persisted,
    }


class EntityWatchPoller:
    """Background exponential-backoff poller for active ``EntityWatch`` rows (no-op when empty)."""

    def __init__(
        self,
        *,
        sweep_interval_seconds: float = SWEEP_INTERVAL_SECONDS,
        fetcher: Callable[..., Any] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._sweep_interval = max(1.0, float(sweep_interval_seconds))
        self._fetcher = fetcher
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="looper-entity-watch-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                async with asyncio.timeout(5.0):
                    await asyncio.gather(task, return_exceptions=True)
            except TimeoutError:
                pass

    async def poll_now(
        self,
        *,
        watch_id: str | None = None,
        manager_id: str | None = None,
        force: bool = False,
        pool=None,
    ) -> dict[str, Any]:
        """Run one polling sweep across due active watches (or a specific ``watch_id``)."""
        now_dt = _utc_now(self._clock())
        if watch_id is not None:
            row = await db_autonomy.get_watch(watch_id, pool=pool)
            if row is None:
                raise LookupError(f"entity watch {watch_id!r} not found")
            rows = [row]
        else:
            rows = await db_autonomy.list_watches(manager_id, pool=pool)

        active_rows = [r for r in rows if str(r.get("state") or "") in ACTIVE_POLL_STATES]
        if not active_rows and watch_id is None:
            return {
                "polled": 0,
                "changed": 0,
                "resolved": 0,
                "paused": 0,
                "skipped": len(rows),
                "errors": 0,
                "results": [],
            }

        polled = changed = resolved = paused = skipped = errors = 0
        results: list[dict[str, Any]] = []

        candidates = rows if watch_id is not None else active_rows
        if watch_id is None:
            skipped += len(rows) - len(active_rows)

        for row in candidates:
            if not force:
                meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
                next_due = _parse_iso_utc(meta.get("next_poll_at"))
                if next_due is not None and next_due > now_dt:
                    skipped += 1
                    results.append({
                        "watch_id": str(row.get("watch_id") or ""),
                        "entity_ref": str(row.get("entity_ref") or ""),
                        "status": "skipped",
                        "changed": False,
                        "state": str(row.get("state") or ""),
                        "dispatched_events": 0,
                        "next_interval_seconds": _current_interval(meta),
                        "next_poll_at": next_due.isoformat(),
                        "reason": "not_due",
                    })
                    continue

            try:
                async with asyncio.timeout(FETCH_TIMEOUT_SECONDS + 5.0):
                    outcome = await poll_watch_once(
                        row,
                        fetcher=self._fetcher,
                        now=now_dt,
                        pool=pool,
                    )
            except TimeoutError:
                errors += 1
                results.append({
                    "watch_id": str(row.get("watch_id") or ""),
                    "entity_ref": str(row.get("entity_ref") or ""),
                    "status": "error",
                    "changed": False,
                    "state": str(row.get("state") or ""),
                    "dispatched_events": 0,
                    "next_interval_seconds": None,
                    "next_poll_at": None,
                    "reason": "poll_timeout",
                })
                continue

            status = outcome["status"]
            if status == "skipped":
                skipped += 1
            elif status == "error":
                errors += 1
            else:
                polled += 1
                if status == "resolved":
                    resolved += 1
                    changed += 1
                elif status == "human_takeover_paused":
                    paused += 1
                    changed += 1
                elif status == "changed":
                    changed += 1
            results.append(outcome)

        return {
            "polled": polled,
            "changed": changed,
            "resolved": resolved,
            "paused": paused,
            "skipped": skipped,
            "errors": errors,
            "results": results,
        }

    async def _loop(self) -> None:
        # Initial brief delay so server startup stays snappy.
        try:
            async with asyncio.timeout(10.0):
                await self._stop_event.wait()
                return
        except TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                await self.poll_now(force=False)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("entity_watch_poller: periodic sweep failed", exc_info=True)
            try:
                async with asyncio.timeout(self._sweep_interval):
                    await self._stop_event.wait()
                    return
            except TimeoutError:
                pass
