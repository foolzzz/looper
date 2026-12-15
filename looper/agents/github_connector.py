"""Native GitHub Issues & Pull Request Bidirectional Connector.

Provides:
- Constant-time HMAC-SHA256 verification of ``X-Hub-Signature-256`` headers
  (``verify_github_signature``);
- Deterministic action fingerprint generation (``compute_pr_fingerprint``) for
  ``EntityWatch`` Fingerprint-Guarded Action Gates (409 ``fingerprint_drifted``);
- Typed webhook parser (``parse_github_event``) normalizing ``pull_request``,
  ``pull_request_review``, ``issue_comment``, ``check_suite``, ``workflow_run``,
  and ``issues`` payloads into unified ``InboundEvent`` records with
  ``github:<repo>#<number>`` subject keys and automatic human-takeover flags;
- Structured outbound comment/reply payload builders for bidirectional PR/issue
  responses guarded by fingerprint verification.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Mapping
from typing import Any

from .inbound_bus import InboundEvent, SourceKind

SUPPORTED_GITHUB_EVENTS: frozenset[str] = frozenset({
    "pull_request",
    "pull_request_review",
    "issue_comment",
    "check_suite",
    "workflow_run",
    "issues",
})

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HUMAN_PR_TAKEOVER_ACTIONS = frozenset({
    "synchronize",
    "edited",
    "ready_for_review",
    "reopened",
    "closed",
})
_HUMAN_REVIEW_TAKEOVER_ACTIONS = frozenset({
    "submitted",
    "edited",
})
_TAKEOVER_COMMENT_RE = re.compile(r"(?im)^\s*/(?:takeover|pause)\b")


class GitHubEventError(ValueError):
    """Typed validation error for GitHub webhook parsing or signature inputs."""


def _to_bytes(value: bytes | str) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    raise GitHubEventError("payload/secret must be bytes or str")


def sign_github_payload(secret: str | bytes, raw_body: bytes | str) -> str:
    """Compute a GitHub ``X-Hub-Signature-256`` header value (``sha256=<hex>``)."""
    secret_bytes = _to_bytes(secret)
    if not secret_bytes:
        raise GitHubEventError("GitHub webhook secret must be non-empty")
    digest = hmac.new(secret_bytes, _to_bytes(raw_body), hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_github_signature(
    secret: str | bytes,
    raw_body: bytes | str,
    signature_header: str | None,
) -> bool:
    """Constant-time HMAC-SHA256 verification for GitHub ``X-Hub-Signature-256``.

    Strictly requires the ``sha256=<64 hex chars>`` prefix format and compares
    digests with ``hmac.compare_digest``.
    """
    if not secret or not signature_header:
        return False
    cleaned = signature_header.strip()
    if not cleaned.lower().startswith("sha256="):
        return False
    provided_hex = cleaned[7:]
    if not _HEX64_RE.fullmatch(provided_hex):
        return False
    expected = sign_github_payload(secret, raw_body)
    return hmac.compare_digest(expected, f"sha256={provided_hex.lower()}")


def compute_pr_fingerprint(head_sha: str, scope: str = "pr") -> str:
    """Compute a deterministic fingerprint for ``EntityWatch`` action gating.

    Changes whenever either ``head_sha`` or ``scope`` changes so stale approved
    actions fail fast with HTTP 409 ``fingerprint_drifted``.
    """
    norm_sha = (head_sha or "").strip().lower()
    if not norm_sha:
        raise GitHubEventError("head_sha must be a non-empty string")
    norm_scope = (scope or "pr").strip().lower() or "pr"
    digest = hashlib.sha256(f"{norm_scope}:{norm_sha}".encode("utf-8")).hexdigest()[:24]
    return f"{norm_scope}:{digest}"


def _extract_actor(payload: Mapping[str, Any], *fallbacks: Mapping[str, Any] | None) -> tuple[str, bool]:
    candidates: list[Mapping[str, Any]] = []
    sender = payload.get("sender")
    if isinstance(sender, Mapping):
        candidates.append(sender)
    for item in fallbacks:
        if isinstance(item, Mapping):
            user = item.get("user")
            if isinstance(user, Mapping):
                candidates.append(user)
    for user in candidates:
        login = str(user.get("login") or "").strip()
        if login:
            user_type = str(user.get("type") or "").strip().lower()
            is_bot = user_type == "bot" or login.lower().endswith("[bot]")
            return login, is_bot
    return "", False


def _extract_pr_number(items: Any) -> int | None:
    if isinstance(items, list):
        for entry in items:
            if isinstance(entry, Mapping) and entry.get("number") is not None:
                try:
                    return int(entry["number"])
                except (TypeError, ValueError):
                    continue
    return None


def _auto_dedupe_key(*parts: Any) -> str:
    joined = "|".join(str(p or "").strip() for p in parts)
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:24]
    return f"github:auto:{digest}"


def parse_github_event(
    event_type: str,
    payload: Mapping[str, Any],
    *,
    delivery_id: str = "",
    fingerprint_scope: str = "pr",
    routed_manager_id: str | None = None,
) -> InboundEvent:
    """Parse a supported GitHub webhook payload into a unified ``InboundEvent``."""
    norm_type = (event_type or "").strip().lower()
    if norm_type not in SUPPORTED_GITHUB_EVENTS:
        allowed = ", ".join(sorted(SUPPORTED_GITHUB_EVENTS))
        raise GitHubEventError(
            f"unsupported GitHub event_type {event_type!r}; expected one of: {allowed}"
        )
    if not isinstance(payload, Mapping):
        raise GitHubEventError("GitHub event payload must be a JSON object")

    repo_obj = payload.get("repository")
    repo = str(repo_obj.get("full_name") or "").strip() if isinstance(repo_obj, Mapping) else ""
    if not repo or "/" not in repo:
        raise GitHubEventError("GitHub payload missing valid repository.full_name (owner/repo)")

    action = str(payload.get("action") or "").strip().lower()
    number: int | None = None
    head_sha = ""
    entity_kind = "pull_request"
    title = ""
    body = ""
    is_human_takeover_signal = False
    unique_item_id = ""
    extra_summary: dict[str, Any] = {
        "github_event": norm_type,
        "action": action,
        "repository": repo,
    }

    if norm_type == "pull_request":
        pr = payload.get("pull_request")
        if not isinstance(pr, Mapping):
            raise GitHubEventError("pull_request event missing pull_request object")
        number = int(pr["number"]) if pr.get("number") is not None else None
        if number is None:
            raise GitHubEventError("pull_request event missing pull_request.number")
        head = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
        head_sha = str(head.get("sha") or "").strip()
        title = str(pr.get("title") or "").strip()
        body = str(pr.get("body") or "")
        author_id, is_bot = _extract_actor(payload, pr)
        is_human_takeover_signal = (not is_bot) and (action in _HUMAN_PR_TAKEOVER_ACTIONS)
        unique_item_id = str(pr.get("id") or number)
        extra_summary.update({
            "number": number,
            "head_sha": head_sha,
            "state": str(pr.get("state") or ""),
            "merged": bool(pr.get("merged", False)),
        })

    elif norm_type == "pull_request_review":
        pr = payload.get("pull_request")
        review = payload.get("review")
        if not isinstance(pr, Mapping) or not isinstance(review, Mapping):
            raise GitHubEventError("pull_request_review event missing pull_request or review object")
        number = int(pr["number"]) if pr.get("number") is not None else None
        if number is None:
            raise GitHubEventError("pull_request_review event missing pull_request.number")
        head = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
        head_sha = str(review.get("commit_id") or head.get("sha") or "").strip()
        title = str(pr.get("title") or "").strip()
        body = str(review.get("body") or "")
        author_id, is_bot = _extract_actor(payload, review, pr)
        is_human_takeover_signal = (not is_bot) and (action in _HUMAN_REVIEW_TAKEOVER_ACTIONS)
        unique_item_id = str(review.get("id") or "")
        extra_summary.update({
            "number": number,
            "head_sha": head_sha,
            "review_state": str(review.get("state") or "").lower(),
            "review_id": unique_item_id,
        })

    elif norm_type == "issue_comment":
        issue = payload.get("issue")
        comment = payload.get("comment")
        if not isinstance(issue, Mapping) or not isinstance(comment, Mapping):
            raise GitHubEventError("issue_comment event missing issue or comment object")
        number = int(issue["number"]) if issue.get("number") is not None else None
        if number is None:
            raise GitHubEventError("issue_comment event missing issue.number")
        is_pr_comment = isinstance(issue.get("pull_request"), Mapping)
        entity_kind = "pull_request" if is_pr_comment else "issue"
        title = str(issue.get("title") or "").strip()
        body = str(comment.get("body") or "")
        author_id, is_bot = _extract_actor(payload, comment, issue)
        is_human_takeover_signal = (not is_bot) and bool(_TAKEOVER_COMMENT_RE.search(body))
        unique_item_id = str(comment.get("id") or "")
        extra_summary.update({
            "number": number,
            "is_pull_request": is_pr_comment,
            "comment_id": unique_item_id,
        })

    elif norm_type == "check_suite":
        suite = payload.get("check_suite")
        if not isinstance(suite, Mapping):
            raise GitHubEventError("check_suite event missing check_suite object")
        number = _extract_pr_number(suite.get("pull_requests"))
        entity_kind = "pull_request" if number is not None else "check_suite"
        head_sha = str(suite.get("head_sha") or "").strip()
        conclusion = str(suite.get("conclusion") or "").strip().lower()
        status = str(suite.get("status") or "").strip().lower()
        title = f"check_suite {status or action} ({conclusion or 'pending'})"
        author_id, is_bot = _extract_actor(payload)
        unique_item_id = str(suite.get("id") or "")
        extra_summary.update({
            "number": number,
            "head_sha": head_sha,
            "status": status,
            "conclusion": conclusion,
            "check_suite_id": unique_item_id,
        })

    elif norm_type == "workflow_run":
        run = payload.get("workflow_run")
        if not isinstance(run, Mapping):
            raise GitHubEventError("workflow_run event missing workflow_run object")
        number = _extract_pr_number(run.get("pull_requests"))
        entity_kind = "pull_request" if number is not None else "workflow_run"
        head_sha = str(run.get("head_sha") or "").strip()
        conclusion = str(run.get("conclusion") or "").strip().lower()
        status = str(run.get("status") or "").strip().lower()
        workflow_name = str(run.get("name") or "workflow").strip()
        title = f"{workflow_name}: {conclusion or status or action}"
        author_id, is_bot = _extract_actor(payload)
        unique_item_id = str(run.get("id") or "")
        extra_summary.update({
            "number": number,
            "head_sha": head_sha,
            "workflow_name": workflow_name,
            "status": status,
            "conclusion": conclusion,
            "workflow_run_id": unique_item_id,
        })

    else:  # issues
        issue = payload.get("issue")
        if not isinstance(issue, Mapping):
            raise GitHubEventError("issues event missing issue object")
        number = int(issue["number"]) if issue.get("number") is not None else None
        if number is None:
            raise GitHubEventError("issues event missing issue.number")
        entity_kind = "issue"
        title = str(issue.get("title") or "").strip()
        body = str(issue.get("body") or "")
        author_id, is_bot = _extract_actor(payload, issue)
        is_human_takeover_signal = (not is_bot) and (action in {"closed", "edited"})
        unique_item_id = str(issue.get("id") or number)
        extra_summary.update({
            "number": number,
            "state": str(issue.get("state") or ""),
        })

    if number is not None:
        subject_key = f"github:{repo}#{number}"
    else:
        suffix = head_sha[:12] if head_sha else (unique_item_id or "event")
        subject_key = f"github:{repo}@{suffix}"

    fingerprint = compute_pr_fingerprint(head_sha, scope=fingerprint_scope) if head_sha else ""
    cleaned_delivery = (delivery_id or "").strip()
    dedupe_key = (
        f"github:{cleaned_delivery}"
        if cleaned_delivery
        else _auto_dedupe_key(norm_type, repo, subject_key, action, head_sha, unique_item_id)
    )
    if cleaned_delivery:
        extra_summary["delivery_id"] = cleaned_delivery

    return InboundEvent(
        source_kind=SourceKind.GITHUB,
        dedupe_key=dedupe_key,
        source_ref=f"github:{repo}",
        subject_key=subject_key,
        author_id=author_id,
        is_bot=is_bot,
        is_human_takeover_signal=is_human_takeover_signal,
        routed_manager_id=routed_manager_id,
        entity_kind=entity_kind,
        entity_ref=subject_key,
        fingerprint=fingerprint,
        title=title,
        body=body,
        payload_summary=extra_summary,
    )


def build_github_comment_payload(
    repo: str,
    number: int,
    body: str,
    *,
    expected_fingerprint: str = "",
) -> dict[str, Any]:
    """Construct a structured outbound GitHub issue/PR comment request descriptor."""
    cleaned_repo = (repo or "").strip()
    if "/" not in cleaned_repo:
        raise GitHubEventError("repo must be in 'owner/repo' format")
    if int(number) < 1:
        raise GitHubEventError("issue/PR number must be >= 1")
    cleaned_body = (body or "").strip()
    if not cleaned_body:
        raise GitHubEventError("comment body must be non-empty")
    return {
        "method": "POST",
        "path": f"/repos/{cleaned_repo}/issues/{int(number)}/comments",
        "subject_key": f"github:{cleaned_repo}#{int(number)}",
        "expected_fingerprint": expected_fingerprint.strip(),
        "body": {"body": cleaned_body},
    }


def build_github_review_reply_payload(
    repo: str,
    pull_number: int,
    comment_id: int,
    body: str,
    *,
    expected_fingerprint: str = "",
) -> dict[str, Any]:
    """Construct a structured outbound GitHub PR review-comment reply descriptor."""
    cleaned_repo = (repo or "").strip()
    if "/" not in cleaned_repo:
        raise GitHubEventError("repo must be in 'owner/repo' format")
    if int(pull_number) < 1 or int(comment_id) < 1:
        raise GitHubEventError("pull_number and comment_id must be >= 1")
    cleaned_body = (body or "").strip()
    if not cleaned_body:
        raise GitHubEventError("reply body must be non-empty")
    return {
        "method": "POST",
        "path": f"/repos/{cleaned_repo}/pulls/{int(pull_number)}/comments/{int(comment_id)}/replies",
        "subject_key": f"github:{cleaned_repo}#{int(pull_number)}",
        "expected_fingerprint": expected_fingerprint.strip(),
        "body": {"body": cleaned_body},
    }
