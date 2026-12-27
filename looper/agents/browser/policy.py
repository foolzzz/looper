"""Browser URL safety, code-computed ``ActionEffect``, write-policy matrix, and ``ActionLevel``.

All classification and authorization decisions are computed strictly from typed
URL structure, profile policy rows, and snapshot element facts. Model-supplied
``purpose`` text is carried for operator display only and never influences
effect classification or policy evaluation.
"""

from __future__ import annotations

import fnmatch
import urllib.parse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from ..action_levels import ActionLevel

REF_PATTERN = r"^@?e[1-9][0-9]*$"
_REF_RE = None  # compiled lazily below


def validate_ref(ref: object) -> str:
    """Validate a snapshot element reference against ``^@?e[1-9][0-9]*$`` and return canonical ``eN``."""
    global _REF_RE
    if _REF_RE is None:
        import re

        _REF_RE = re.compile(REF_PATTERN)
    if not isinstance(ref, str) or not _REF_RE.fullmatch(ref):
        raise ValueError(f"invalid element ref {ref!r}; expected format @e1 or e1")
    return ref[1:] if ref.startswith("@") else ref


def url_matches_expected(actual_url: str, expected_url: str) -> bool:
    """Return True when ``actual_url`` matches ``expected_url`` (exact, prefix, or glob pattern)."""
    if not isinstance(expected_url, str) or not isinstance(actual_url, str):
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in expected_url):
        return False
    expected = expected_url.strip()
    actual = actual_url.strip()
    if not expected or not actual:
        return False
    if "*" in expected or "?" in expected:
        return fnmatch.fnmatchcase(actual, expected)
    return actual == expected or actual.startswith(expected)

DISALLOWED_SCHEMES = frozenset({
    "javascript",
    "data",
    "file",
    "chrome",
    "chrome-extension",
    "about",
    "blob",
    "ftp",
    "ws",
    "wss",
    "view-source",
})

ALLOWED_PRESS_KEYS = frozenset({
    "Enter",
    "Space",
    " ",
    "Tab",
    "Escape",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "PageUp",
    "PageDown",
    "Home",
    "End",
})

_READ_ONLY_KEYS = frozenset({
    "Tab",
    "Escape",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "PageUp",
    "PageDown",
    "Home",
    "End",
})


class ActionEffect(StrEnum):
    """Code-computed effect of one browser tool call."""

    READ = "read"
    NAVIGATE_QUERY = "navigate_query"
    INPUT = "input"
    SUBMIT = "submit"
    ACTIVATE = "activate"


class WritePolicy(StrEnum):
    """Profile write policy stored in ``browser_profiles.write_policy``."""

    READ_ONLY = "read_only"
    CONFIRM_EACH = "confirm_each"
    ALLOWLIST = "allowlist"


class PolicyOutcome(StrEnum):
    """Outcome of evaluating an action effect against the profile policy."""

    ALLOW = "allow"
    CONFIRM = "confirm"
    REFUSE = "refuse"


@dataclass(frozen=True)
class ElementFacts:
    """Typed snapshot facts for one interactive or readable DOM element."""

    ref: str
    role: str
    tag: str
    name: str = ""
    input_type: str = ""
    in_form: bool = False
    form_method: str = ""
    href: str = ""
    value: str = ""
    autocomplete: str = ""
    sensitive: bool = False
    selector_hint: str = ""


@dataclass(frozen=True)
class UrlCheckResult:
    """Outcome of URL validation before navigation or after a redirect."""

    allowed: bool
    code: str = "ok"
    message: str = ""
    normalized_url: str = ""
    host: str = ""
    host_allowed: bool = False
    has_query: bool = False
    login_expired: bool = False


@dataclass(frozen=True)
class PolicyDecision:
    """Typed authorization decision for one browser action."""

    outcome: PolicyOutcome
    kind: str  # "read" | "write"
    effect: ActionEffect
    level: ActionLevel
    code: str = "ok"
    reason: str = ""


def normalize_host(host: str | None) -> str:
    """Normalize a hostname or host pattern to trimmed lowercase without trailing dot."""
    if not isinstance(host, str):
        return ""
    return host.strip().lower().rstrip(".")


def host_matches(host: str, patterns: Iterable[str]) -> bool:
    """Return True when ``host`` matches an exact entry or ``*.domain`` wildcard."""
    target = normalize_host(host)
    if not target:
        return False
    for raw in patterns:
        pattern = normalize_host(raw)
        if not pattern:
            continue
        if pattern.startswith("*."):
            suffix = pattern[2:]
            if suffix and (target.endswith("." + suffix)):
                return True
        elif target == pattern:
            return True
    return False


def has_query(url: str | None) -> bool:
    """Return True when ``url`` carries a non-empty query string."""
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urllib.parse.urlsplit(url.strip())
    return bool(parsed.query)


def extract_host(url: str | None) -> str:
    """Extract normalized lowercase hostname from a URL, or empty string."""
    if not isinstance(url, str) or not url.strip():
        return ""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return ""
    return normalize_host(parsed.hostname)


def is_login_url(
    url: str | None,
    *,
    login_url: str | None = None,
    login_hosts: Sequence[str] = (),
) -> bool:
    """Return True when ``url``'s host matches ``login_hosts`` or ``login_url``'s host."""
    host = extract_host(url)
    if not host:
        return False
    candidates: list[str] = [normalize_host(item) for item in login_hosts if normalize_host(item)]
    login_url_host = extract_host(login_url)
    if login_url_host:
        candidates.append(login_url_host)
    return host_matches(host, candidates)


def validate_url(
    url: str,
    *,
    allowed_hosts: Sequence[str] = (),
    external_web: bool = False,
) -> UrlCheckResult:
    """Validate a URL against scheme, credential, and host-allowlist rules.

    Rules:
    - Reject empty strings, control characters, and non-HTTP(S) schemes
      (including ``javascript:``, ``data:``, ``file:``, ``chrome:``, ``about:``).
    - Reject embedded credentials (``user:pass@host``).
    - Allow ``https://`` when the host is in ``allowed_hosts`` or ``external_web`` is True.
    - Allow ``http://`` ONLY when the host is explicitly listed in ``allowed_hosts``
      (including ``127.0.0.1`` / ``localhost`` when explicitly configured).
    """
    if not isinstance(url, str) or not url.strip():
        return UrlCheckResult(False, code="invalid_url", message="URL must not be empty")
    text = url.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return UrlCheckResult(False, code="invalid_url", message="URL contains control characters")
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError as exc:
        return UrlCheckResult(False, code="invalid_url", message=f"Invalid URL: {exc}")

    scheme = parsed.scheme.lower()
    if not scheme:
        return UrlCheckResult(False, code="invalid_url", message="URL must include an explicit scheme")
    if scheme in DISALLOWED_SCHEMES or scheme not in ("https", "http"):
        return UrlCheckResult(
            False,
            code="url_not_allowed",
            message=f"URL scheme {scheme!r} is not allowed; only https (and allowlisted http) URLs are permitted",
        )
    if parsed.username is not None or parsed.password is not None:
        return UrlCheckResult(
            False,
            code="url_not_allowed",
            message="URLs with embedded credentials are not allowed",
        )
    host = normalize_host(parsed.hostname)
    if not host:
        return UrlCheckResult(False, code="invalid_url", message="URL must include a hostname")

    in_allowlist = host_matches(host, allowed_hosts)
    if scheme == "http" and not in_allowlist:
        return UrlCheckResult(
            False,
            code="domain_not_allowed",
            message=f"http:// is only allowed for hosts explicitly listed in allowed_hosts (got {host!r})",
            normalized_url=text,
            host=host,
            host_allowed=False,
            has_query=bool(parsed.query),
        )
    if not in_allowlist and not external_web:
        return UrlCheckResult(
            False,
            code="domain_not_allowed",
            message=f"Host {host!r} is not in allowed_hosts and external_web is disabled",
            normalized_url=text,
            host=host,
            host_allowed=False,
            has_query=bool(parsed.query),
        )
    return UrlCheckResult(
        True,
        code="ok",
        normalized_url=text,
        host=host,
        host_allowed=in_allowlist,
        has_query=bool(parsed.query),
    )


def validate_post_redirect(
    final_url: str,
    *,
    allowed_hosts: Sequence[str] = (),
    external_web: bool = False,
    login_url: str | None = None,
    login_hosts: Sequence[str] = (),
) -> UrlCheckResult:
    """Validate the final URL after navigation/redirects, detecting login expiry first."""
    if is_login_url(final_url, login_url=login_url, login_hosts=login_hosts):
        host = extract_host(final_url)
        return UrlCheckResult(
            False,
            code="login_expired",
            message=f"Navigation redirected to login host {host!r}; operator re-login is required",
            normalized_url=final_url,
            host=host,
            host_allowed=host_matches(host, allowed_hosts),
            has_query=has_query(final_url),
            login_expired=True,
        )
    return validate_url(final_url, allowed_hosts=allowed_hosts, external_web=external_web)


def resolve_href(base_url: str, href: str) -> str:
    """Resolve a potentially relative link ``href`` against ``base_url``."""
    raw = (href or "").strip()
    if not raw:
        return ""
    return urllib.parse.urljoin(base_url, raw)


def classify_effect(
    tool: str,
    *,
    url: str | None = None,
    element: ElementFacts | None = None,
    key: str | None = None,
    has_submit: bool = False,
) -> ActionEffect:
    """Compute ``ActionEffect`` strictly from typed tool, URL, and snapshot facts.

    Note: model-provided ``purpose`` is intentionally omitted from this signature
    and can never alter the computed effect.
    """
    if tool in (
        "browser_status",
        "browser_close",
        "browser_snapshot",
        "browser_extract_text",
        "browser_screenshot",
        "browser_console",
        "browser_network",
        "browser_verify_page",
    ):
        return ActionEffect.READ

    if tool in ("browser_open", "browser_navigate"):
        return ActionEffect.NAVIGATE_QUERY if has_query(url) else ActionEffect.READ

    if tool == "browser_follow_link":
        if element is None:
            return ActionEffect.ACTIVATE
        target = url or element.href
        return ActionEffect.NAVIGATE_QUERY if has_query(target) else ActionEffect.READ

    if tool == "browser_fill":
        return ActionEffect.SUBMIT if has_submit else ActionEffect.INPUT

    if tool == "browser_select":
        return ActionEffect.ACTIVATE

    if tool == "browser_press":
        if key in _READ_ONLY_KEYS:
            return ActionEffect.READ
        if key == "Enter":
            if element is None:
                return ActionEffect.ACTIVATE
            if element.in_form:
                return ActionEffect.SUBMIT
            role = element.role.lower()
            tag = element.tag.lower()
            if role in ("textbox", "searchbox") or tag == "textarea":
                return ActionEffect.INPUT
            return ActionEffect.ACTIVATE
        if key in ("Space", " "):
            if element is None:
                return ActionEffect.ACTIVATE
            role = element.role.lower()
            tag = element.tag.lower()
            if role in ("textbox", "searchbox") or tag == "textarea":
                return ActionEffect.INPUT
            return ActionEffect.ACTIVATE
        return ActionEffect.ACTIVATE

    if tool == "browser_click":
        if element is None:
            return ActionEffect.ACTIVATE
        role = element.role.lower()
        tag = element.tag.lower()
        input_type = element.input_type.lower()
        # Links with a real href follow the navigation rule; role="link" without href is a JS activator.
        if (role == "link" or tag == "a") and bool(element.href):
            target = url or element.href
            return ActionEffect.NAVIGATE_QUERY if has_query(target) else ActionEffect.READ
        # Submit buttons or buttons inside forms.
        if tag == "input" and input_type in ("submit", "image"):
            return ActionEffect.SUBMIT
        if tag == "button" and element.in_form and input_type in ("", "submit"):
            return ActionEffect.SUBMIT
        # Focusing a text input is read-only.
        if role in ("textbox", "searchbox", "combobox") or (
            tag in ("input", "textarea")
            and input_type not in ("submit", "button", "checkbox", "radio", "image", "reset", "file")
        ):
            return ActionEffect.READ
        return ActionEffect.ACTIVATE

    return ActionEffect.ACTIVATE


def compute_action_level(effect: ActionEffect, *, host_allowed: bool) -> ActionLevel:
    """Compute ``ActionLevel`` for a browser action (RFC §4.6).

    - Allowlisted ``read`` -> ``inside``
    - External ``read`` or any write/query effect -> ``external``
    """
    if effect is ActionEffect.READ and host_allowed:
        return ActionLevel.INSIDE
    return ActionLevel.EXTERNAL


def evaluate_policy(
    effect: ActionEffect,
    *,
    write_policy: str | WritePolicy,
    host: str,
    allowed_hosts: Sequence[str] = (),
    write_hosts: Sequence[str] = (),
    query_read_hosts: Sequence[str] = (),
    read_only_role: bool = False,
) -> PolicyDecision:
    """Evaluate the write-policy matrix for a classified ``ActionEffect`` (RFC §4.6, D4, D18, D20)."""
    policy = write_policy if isinstance(write_policy, WritePolicy) else WritePolicy(write_policy)
    host_allowed = host_matches(host, allowed_hosts)
    level = compute_action_level(effect, host_allowed=host_allowed)

    if effect is ActionEffect.READ:
        return PolicyDecision(
            outcome=PolicyOutcome.ALLOW,
            kind="read",
            effect=effect,
            level=level,
        )

    if effect is ActionEffect.NAVIGATE_QUERY:
        if host_matches(host, query_read_hosts):
            return PolicyDecision(
                outcome=PolicyOutcome.ALLOW,
                kind="read",
                effect=effect,
                level=ActionLevel.INSIDE if host_allowed else ActionLevel.EXTERNAL,
            )
        if read_only_role:
            return PolicyDecision(
                outcome=PolicyOutcome.REFUSE,
                kind="write",
                effect=effect,
                level=level,
                code="write_not_allowed",
                reason="This role has read-only browser access; query-bearing navigation is not allowed on this host",
            )
        if policy is WritePolicy.READ_ONLY:
            return PolicyDecision(
                outcome=PolicyOutcome.REFUSE,
                kind="write",
                effect=effect,
                level=level,
                code="write_not_allowed",
                reason="Profile write_policy is read_only; query-bearing navigation is not allowed",
            )
        if policy is WritePolicy.ALLOWLIST and host_matches(host, write_hosts):
            return PolicyDecision(
                outcome=PolicyOutcome.ALLOW,
                kind="write",
                effect=effect,
                level=level,
            )
        return PolicyDecision(
            outcome=PolicyOutcome.CONFIRM,
            kind="write",
            effect=effect,
            level=level,
            code="needs_confirmation",
            reason="Query-bearing navigation requires operator confirmation",
        )

    if read_only_role:
        return PolicyDecision(
            outcome=PolicyOutcome.REFUSE,
            kind="write",
            effect=effect,
            level=level,
            code="write_not_allowed",
            reason="This role has read-only browser access; write actions are not allowed",
        )

    if policy is WritePolicy.READ_ONLY:
        return PolicyDecision(
            outcome=PolicyOutcome.REFUSE,
            kind="write",
            effect=effect,
            level=level,
            code="write_not_allowed",
            reason=f"Profile write_policy is read_only; {effect.value} actions are not allowed",
        )

    if effect is ActionEffect.INPUT:
        if policy is WritePolicy.ALLOWLIST and host_matches(host, write_hosts):
            return PolicyDecision(
                outcome=PolicyOutcome.ALLOW,
                kind="write",
                effect=effect,
                level=level,
            )
        return PolicyDecision(
            outcome=PolicyOutcome.CONFIRM,
            kind="write",
            effect=effect,
            level=level,
            code="needs_confirmation",
            reason="Input action requires operator confirmation",
        )

    # RFC D4: submit and activate ALWAYS require confirmation regardless of policy or write_hosts.
    return PolicyDecision(
        outcome=PolicyOutcome.CONFIRM,
        kind="write",
        effect=effect,
        level=level,
        code="needs_confirmation",
        reason=f"{effect.value} actions always require operator confirmation",
    )
