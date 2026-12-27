"""Native browser console/network telemetry buffers, redaction, and controlled intercept rules."""

from __future__ import annotations

import fnmatch
import re
import secrets
import urllib.parse
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .policy import extract_host, host_matches, is_login_url

MAX_CONSOLE_BUFFER = 500
MAX_NETWORK_BUFFER = 500
MAX_CONSOLE_TEXT_CHARS = 4096
MAX_BODY_PREVIEW_CHARS = 1024
MAX_DELAY_MS = 10_000
MAX_INTERCEPT_RULES_PER_TAB = 50

VALID_CONSOLE_LEVELS = frozenset({"debug", "log", "info", "warn", "error", "pageerror"})
VALID_INTERCEPT_ACTIONS = frozenset({"mock", "block", "delay"})

_SENSITIVE_QUERY_KEYS = frozenset({
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "auth",
    "authorization",
    "key",
    "api_key",
    "apikey",
    "secret",
    "client_secret",
    "sig",
    "signature",
    "password",
    "passwd",
    "pwd",
    "session",
    "session_id",
    "cookie",
    "jwt",
    "code",
})

_SECRET_HEADER_LINE_RE = re.compile(
    r"(?im)\b(authorization|cookie|set-cookie|x-api-key|x-auth-token)\s*:\s*[^\r\n]+",
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}",
)
_TEXT_MIME_PREFIXES = (
    "text/",
    "application/json",
    "application/problem+json",
    "application/xml",
    "application/javascript",
    "application/x-www-form-urlencoded",
)
_SSO_HOST_HINTS = (
    "accounts.google.com",
    "login.microsoftonline.com",
    "login.live.com",
    "auth0.com",
    "okta.com",
    "onelogin.com",
    "sso.",
    "login.",
    "signin.",
    "oauth.",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def redact_secrets_in_text(text: str, *, max_chars: int = MAX_CONSOLE_TEXT_CHARS) -> str:
    """Redact Bearer tokens and auth/cookie header snippets, then truncate to ``max_chars``."""
    if not text:
        return ""
    cleaned = _SECRET_HEADER_LINE_RE.sub(lambda m: f"{m.group(1)}: [redacted]", text)
    cleaned = _BEARER_TOKEN_RE.sub(lambda m: f"{m.group(1)} [redacted]", cleaned)
    if len(cleaned) > max_chars:
        return cleaned[:max_chars]
    return cleaned


def strip_sensitive_query(url: str) -> str:
    """Strip sensitive query parameter values from ``url`` while preserving path and safe params."""
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if not parsed.query:
        return url
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    redacted_pairs: list[tuple[str, str]] = []
    for k, v in pairs:
        low = k.strip().lower()
        if low in _SENSITIVE_QUERY_KEYS or any(
            marker in low for marker in ("token", "secret", "password", "passwd", "apikey", "api_key", "sig")
        ):
            redacted_pairs.append((k, "[redacted]"))
        else:
            redacted_pairs.append((k, v))
    new_query = urllib.parse.urlencode(redacted_pairs, doseq=True, safe="[]")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, ""))


def redact_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Return a copy of HTTP headers with credential-bearing headers redacted."""
    if not headers:
        return {}
    out: dict[str, str] = {}
    for key, value in headers.items():
        low = str(key).strip().lower()
        if low in ("authorization", "cookie", "set-cookie", "proxy-authorization", "x-api-key", "x-auth-token"):
            out[str(key)] = "[redacted]"
        elif "token" in low or "secret" in low or "cookie" in low or "auth" in low:
            out[str(key)] = "[redacted]"
        else:
            out[str(key)] = str(value)[:512]
    return out


def is_text_mime(content_type: str | None) -> bool:
    if not content_type:
        return False
    low = content_type.split(";", 1)[0].strip().lower()
    return any(low.startswith(prefix) for prefix in _TEXT_MIME_PREFIXES) or low.endswith("+json") or low.endswith("+xml")


def format_error_body_preview(
    body: str | bytes | None,
    *,
    status_code: int | None,
    content_type: str | None,
) -> str:
    """Capture up to 1 KiB of redacted text body ONLY for error responses (status >= 400)."""
    if status_code is None or status_code < 400:
        return ""
    if not is_text_mime(content_type):
        return ""
    if body is None:
        return ""
    if isinstance(body, bytes):
        text = body.decode("utf-8", errors="replace")
    else:
        text = str(body)
    return redact_secrets_in_text(text, max_chars=MAX_BODY_PREVIEW_CHARS)


@dataclass(frozen=True)
class ConsoleEntry:
    """Single captured browser console or uncaught pageerror message."""

    entry_id: str
    tab_id: str
    seq: int
    level: str
    message_text: str
    source_url: str = ""
    line_number: int | None = None
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "tab_id": self.tab_id,
            "seq": self.seq,
            "level": self.level,
            "message_text": self.message_text,
            "source_url": self.source_url,
            "line_number": self.line_number,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class NetworkEntry:
    """Single captured browser network request/response record."""

    entry_id: str
    tab_id: str
    seq: int
    method: str
    url: str
    resource_type: str = "fetch"
    status_code: int | None = None
    duration_ms: int | None = None
    error_text: str = ""
    response_mime: str = ""
    body_preview: str = ""
    request_headers_redacted: dict[str, str] = field(default_factory=dict)
    intercepted_by: str | None = None
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "tab_id": self.tab_id,
            "seq": self.seq,
            "method": self.method,
            "url": self.url,
            "resource_type": self.resource_type,
            "status_code": self.status_code,
            "duration_ms": self.duration_ms,
            "error_text": self.error_text,
            "response_mime": self.response_mime,
            "body_preview": self.body_preview,
            "request_headers_redacted": dict(self.request_headers_redacted),
            "intercepted_by": self.intercepted_by,
            "created_at": self.created_at,
        }


@dataclass
class InterceptRule:
    """Tab-scoped controlled network intercept rule (mock / block / delay)."""

    rule_id: str
    tab_id: str
    url_pattern: str
    action: str
    method_filter: str | None = None
    status_code: int | None = None
    content_type: str = "application/json"
    response_body: str = ""
    delay_ms: int | None = None
    enabled: bool = True
    hit_count: int = 0
    created_at: str = field(default_factory=_now_iso)

    def matches(self, url: str, method: str = "GET") -> bool:
        if not self.enabled:
            return False
        if self.method_filter and method.strip().upper() != self.method_filter.strip().upper():
            return False
        pattern = self.url_pattern.strip()
        if not pattern:
            return False
        if "*" in pattern or "?" in pattern:
            return fnmatch.fnmatchcase(url, pattern)
        return url == pattern or url.startswith(pattern)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "tab_id": self.tab_id,
            "url_pattern": self.url_pattern,
            "method_filter": self.method_filter,
            "action": self.action,
            "status_code": self.status_code,
            "content_type": self.content_type,
            "response_body": self.response_body,
            "delay_ms": self.delay_ms,
            "enabled": self.enabled,
            "hit_count": self.hit_count,
            "created_at": self.created_at,
        }


def _extract_host_from_pattern(url_pattern: str) -> str:
    """Best-effort host extraction from a URL or glob pattern like ``https://api.example.com/v1/*``."""
    text = url_pattern.strip()
    if "://" in text:
        after = text.split("://", 1)[1]
        host_port = after.split("/", 1)[0]
        host = host_port.split(":", 1)[0].strip().lower().rstrip(".")
        return host
    return extract_host(text)


def is_forbidden_intercept_host(
    host: str,
    *,
    login_url: str | None = None,
    login_hosts: Sequence[str] = (),
) -> bool:
    """Return True if ``host`` is an SSO/login host that may never be intercepted."""
    clean = host.strip().lower().rstrip(".")
    if not clean:
        return True
    if is_login_url(f"https://{clean}/", login_url=login_url, login_hosts=login_hosts):
        return True
    for hint in _SSO_HOST_HINTS:
        if hint.endswith("."):
            if clean.startswith(hint) or f".{hint}" in clean:
                return True
        elif clean == hint or clean.endswith(f".{hint}"):
            return True
    return False


def validate_intercept_rule(
    *,
    tab_id: str,
    url_pattern: str,
    action: str,
    method_filter: str | None = None,
    status_code: int | None = None,
    content_type: str = "application/json",
    response_body: str = "",
    delay_ms: int | None = None,
    enabled: bool = True,
    rule_id: str | None = None,
    allowed_hosts: Sequence[str] = (),
    login_url: str | None = None,
    login_hosts: Sequence[str] = (),
    enforce_allowlist: bool = True,
) -> InterceptRule:
    """Validate and construct a typed ``InterceptRule`` (forbids SSO/login hosts and invalid payloads)."""
    pattern = (url_pattern or "").strip()
    if not pattern or len(pattern) > 512:
        raise ValueError("url_pattern must be 1..512 non-empty characters")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in pattern):
        raise ValueError("url_pattern contains control characters")
    if not (pattern.startswith("https://") or pattern.startswith("http://")):
        raise ValueError("url_pattern must start with http:// or https://")

    host = _extract_host_from_pattern(pattern)
    if not host or "*" in host or "?" in host:
        raise ValueError("url_pattern must specify an explicit non-wildcard hostname")
    if is_forbidden_intercept_host(host, login_url=login_url, login_hosts=login_hosts):
        raise ValueError(f"Intercepting authentication/SSO host {host!r} is forbidden")
    if enforce_allowlist and not host_matches(host, allowed_hosts):
        raise ValueError(f"Intercept host {host!r} is not in allowed_hosts")

    clean_action = (action or "").strip().lower()
    if clean_action not in VALID_INTERCEPT_ACTIONS:
        raise ValueError(f"action must be one of {sorted(VALID_INTERCEPT_ACTIONS)}")

    clean_status: int | None = None
    clean_delay: int | None = None
    if clean_action == "mock":
        if status_code is None or not (100 <= int(status_code) <= 599):
            raise ValueError("mock intercept requires status_code between 100 and 599")
        clean_status = int(status_code)
    elif clean_action == "delay":
        if delay_ms is None or not (1 <= int(delay_ms) <= MAX_DELAY_MS):
            raise ValueError(f"delay intercept requires delay_ms between 1 and {MAX_DELAY_MS}")
        clean_delay = int(delay_ms)

    clean_method = method_filter.strip().upper()[:16] if method_filter and method_filter.strip() else None
    return InterceptRule(
        rule_id=rule_id or f"bir_{secrets.token_hex(6)}",
        tab_id=tab_id,
        url_pattern=pattern,
        action=clean_action,
        method_filter=clean_method,
        status_code=clean_status,
        content_type=(content_type or "application/json").strip() or "application/json",
        response_body=str(response_body or ""),
        delay_ms=clean_delay,
        enabled=bool(enabled),
    )


class TabTelemetryStore:
    """Bounded per-tab ring buffers for console, network, and active intercept rules."""

    def __init__(
        self,
        *,
        max_console: int = MAX_CONSOLE_BUFFER,
        max_network: int = MAX_NETWORK_BUFFER,
    ) -> None:
        self._max_console = max(1, int(max_console))
        self._max_network = max(1, int(max_network))
        self._console: dict[str, deque[ConsoleEntry]] = {}
        self._network: dict[str, deque[NetworkEntry]] = {}
        self._console_seq: dict[str, int] = {}
        self._network_seq: dict[str, int] = {}
        self._rules: dict[str, dict[str, InterceptRule]] = {}

    def record_console(
        self,
        tab_id: str,
        *,
        level: str,
        message_text: str,
        source_url: str = "",
        line_number: int | None = None,
    ) -> ConsoleEntry:
        norm_level = (level or "log").strip().lower()
        if norm_level == "warning":
            norm_level = "warn"
        if norm_level not in VALID_CONSOLE_LEVELS:
            norm_level = "log"
        seq = self._console_seq.get(tab_id, 0) + 1
        self._console_seq[tab_id] = seq
        entry = ConsoleEntry(
            entry_id=f"bce_{secrets.token_hex(8)}",
            tab_id=tab_id,
            seq=seq,
            level=norm_level,
            message_text=redact_secrets_in_text(str(message_text or ""), max_chars=MAX_CONSOLE_TEXT_CHARS),
            source_url=strip_sensitive_query(str(source_url or "")),
            line_number=int(line_number) if line_number is not None else None,
        )
        buf = self._console.get(tab_id)
        if buf is None:
            buf = deque(maxlen=self._max_console)
            self._console[tab_id] = buf
        buf.append(entry)
        return entry

    def get_console(
        self,
        tab_id: str,
        *,
        level: str | None = None,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[ConsoleEntry]:
        buf = self._console.get(tab_id)
        if not buf:
            return []
        min_seq = max(0, int(since_seq))
        out: list[ConsoleEntry] = []
        for entry in buf:
            if entry.seq <= min_seq:
                continue
            if level and level != "all":
                if level == "error" and entry.level not in ("error", "pageerror"):
                    continue
                elif level == "warn" and entry.level not in ("warn", "error", "pageerror"):
                    continue
                elif level not in ("error", "warn") and entry.level != level:
                    continue
            out.append(entry)
        capped = max(1, min(int(limit), self._max_console))
        return out[-capped:]

    def record_network(
        self,
        tab_id: str,
        *,
        method: str,
        url: str,
        resource_type: str = "fetch",
        status_code: int | None = None,
        duration_ms: int | None = None,
        error_text: str = "",
        response_mime: str = "",
        body_preview: str | bytes | None = None,
        request_headers: Mapping[str, str] | None = None,
        intercepted_by: str | None = None,
    ) -> NetworkEntry:
        seq = self._network_seq.get(tab_id, 0) + 1
        self._network_seq[tab_id] = seq
        preview = format_error_body_preview(
            body_preview,
            status_code=status_code,
            content_type=response_mime,
        )
        entry = NetworkEntry(
            entry_id=f"bne_{secrets.token_hex(8)}",
            tab_id=tab_id,
            seq=seq,
            method=(method or "GET").strip().upper()[:16] or "GET",
            url=strip_sensitive_query(str(url or "")),
            resource_type=(resource_type or "fetch").strip() or "fetch",
            status_code=int(status_code) if status_code is not None else None,
            duration_ms=max(0, int(duration_ms)) if duration_ms is not None else None,
            error_text=redact_secrets_in_text(str(error_text or ""), max_chars=512),
            response_mime=str(response_mime or "")[:128],
            body_preview=preview,
            request_headers_redacted=redact_headers(request_headers),
            intercepted_by=intercepted_by,
        )
        buf = self._network.get(tab_id)
        if buf is None:
            buf = deque(maxlen=self._max_network)
            self._network[tab_id] = buf
        buf.append(entry)
        return entry

    def get_network(
        self,
        tab_id: str,
        *,
        status_gte: int | None = None,
        url_contains: str | None = None,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[NetworkEntry]:
        buf = self._network.get(tab_id)
        if not buf:
            return []
        min_seq = max(0, int(since_seq))
        needle = (url_contains or "").strip().lower()
        out: list[NetworkEntry] = []
        for entry in buf:
            if entry.seq <= min_seq:
                continue
            if status_gte is not None:
                has_err = bool(entry.error_text)
                if not has_err and (entry.status_code is None or entry.status_code < int(status_gte)):
                    continue
            if needle and needle not in entry.url.lower():
                continue
            out.append(entry)
        capped = max(1, min(int(limit), self._max_network))
        return out[-capped:]

    def set_rule(self, tab_id: str, rule: InterceptRule) -> InterceptRule:
        rules = self._rules.setdefault(tab_id, {})
        if rule.rule_id not in rules and len(rules) >= MAX_INTERCEPT_RULES_PER_TAB:
            raise ValueError(f"Tab {tab_id!r} reached the maximum of {MAX_INTERCEPT_RULES_PER_TAB} intercept rules")
        rules[rule.rule_id] = rule
        return rule

    def list_rules(self, tab_id: str) -> list[InterceptRule]:
        return list(self._rules.get(tab_id, {}).values())

    def remove_rule(self, tab_id: str, rule_id: str | None = None) -> int:
        rules = self._rules.get(tab_id)
        if not rules:
            return 0
        if rule_id is None:
            count = len(rules)
            self._rules.pop(tab_id, None)
            return count
        removed = rules.pop(rule_id, None)
        if not rules:
            self._rules.pop(tab_id, None)
        return 1 if removed is not None else 0

    def match_rule(self, tab_id: str, url: str, method: str = "GET") -> InterceptRule | None:
        for rule in self._rules.get(tab_id, {}).values():
            if rule.matches(url, method):
                rule.hit_count += 1
                return rule
        return None

    def clear_tab(self, tab_id: str) -> None:
        self._console.pop(tab_id, None)
        self._network.pop(tab_id, None)
        self._console_seq.pop(tab_id, None)
        self._network_seq.pop(tab_id, None)
        self._rules.pop(tab_id, None)


def filter_console_entries(
    entries: Iterable[ConsoleEntry],
    *,
    level: str | None = None,
    since_seq: int = 0,
) -> list[ConsoleEntry]:
    min_seq = max(0, int(since_seq))
    out: list[ConsoleEntry] = []
    for entry in entries:
        if entry.seq <= min_seq:
            continue
        if level and level != "all":
            if level == "error" and entry.level not in ("error", "pageerror"):
                continue
            elif level == "warn" and entry.level not in ("warn", "error", "pageerror"):
                continue
            elif level not in ("error", "warn") and entry.level != level:
                continue
        out.append(entry)
    return out
