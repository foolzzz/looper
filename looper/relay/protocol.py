"""Language-agnostic ``looper-relay/v1`` tunnel multiplexing wire protocol and security helpers.

Frame layout:
- Text frames carry UTF-8 JSON control objects:
  ``hello``, ``req_head``, ``req_end``, ``res_head``, ``res_end``, ``stream_cancel``, ``stream_window``.
- Binary frames carry streamed HTTP request/response bodies with a 6-byte big-endian header:
  ``!BBI`` -> ``uint8 kind`` (0x01=req_body, 0x02=res_body), ``uint8 flags`` (0x01=eos),
  ``uint32 stream_id``, followed by ``payload`` (at most 64 KiB).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import struct
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION = "looper-relay/v1"

# Wire limits & defaults
MAX_DATA_CHUNK_BYTES = 64 * 1024
DEFAULT_MAX_STREAMS_PER_TUNNEL = 64
DEFAULT_MAX_BODY_BYTES = 32 * 1024 * 1024
DEFAULT_STREAM_WINDOW_BYTES = 512 * 1024

# Binary data frame constants
DATA_FRAME_HEADER_FORMAT = "!BBI"
DATA_FRAME_HEADER_SIZE = struct.calcsize(DATA_FRAME_HEADER_FORMAT)
DATA_KIND_REQ_BODY = 0x01
DATA_KIND_RES_BODY = 0x02
DATA_FLAG_EOS = 0x01
_VALID_DATA_KINDS = frozenset({DATA_KIND_REQ_BODY, DATA_KIND_RES_BODY})

# WebSocket application close codes
WS_CLOSE_SUPERSEDED = 4001
WS_CLOSE_REVOKED = 4002
WS_CLOSE_PROTOCOL_ERROR = 4003

# Control frame types
CONTROL_FRAME_TYPES = frozenset({
    "hello",
    "req_head",
    "req_end",
    "res_head",
    "res_end",
    "stream_cancel",
    "stream_window",
})

_STREAM_CONTROL_TYPES = frozenset({
    "req_head",
    "req_end",
    "res_head",
    "res_end",
    "stream_cancel",
    "stream_window",
})

# Slug validation (DNS label subset, lowercase ASCII only)
SLUG_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
RESERVED_SLUGS = frozenset({"relay", "www", "api", "admin", "status", "health"})

# Token & secret formats
RELAY_TOKEN_PREFIX = "looper_rly_"
JOIN_SECRET_PREFIX = "looper_join_"
_SHA256_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

# Gateway-safe Looper Relay & Mobile custom headers (lowercased)
HEADER_RELAY_TOKEN = "x-looper-relay-token"
HEADER_RELAY_GENERATION = "x-looper-relay-generation"
HEADER_DEVICE_TOKEN = "x-looper-device-token"
RELAY_INTERNAL_HEADERS = frozenset({
    HEADER_RELAY_TOKEN,
    HEADER_RELAY_GENERATION,
})

# RFC 9110 §7.6.1 hop-by-hop headers (lowercased)
HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
})

# Untrusted forwarding headers stripped before trusted X-Forwarded-* injection
UNTRUSTED_FORWARDING_HEADERS = frozenset({
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "cf-connecting-ip",
    "via",
})


class ProtocolError(ValueError):
    """Raised when a ``looper-relay/v1`` control or binary frame is malformed."""


@dataclass(frozen=True)
class DataFrame:
    """Decoded binary data frame."""

    kind: int
    flags: int
    stream_id: int
    payload: bytes

    @property
    def eos(self) -> bool:
        return bool(self.flags & DATA_FLAG_EOS)


def _validate_stream_id(stream_id: Any) -> int:
    if isinstance(stream_id, bool) or not isinstance(stream_id, int) or not (1 <= stream_id <= 0xFFFFFFFF):
        raise ProtocolError(f"stream_id must be an integer in [1, 2^32-1], got {stream_id!r}")
    return stream_id


def encode_control(frame: Mapping[str, Any]) -> str:
    """Validate and encode a JSON control frame as compact UTF-8 text."""
    if not isinstance(frame, Mapping):
        raise ProtocolError("control frame must be a mapping")
    frame_type = frame.get("type")
    if frame_type not in CONTROL_FRAME_TYPES:
        raise ProtocolError(f"unknown control frame type: {frame_type!r}")
    if frame_type in _STREAM_CONTROL_TYPES:
        _validate_stream_id(frame.get("stream_id"))
    if frame_type == "stream_window":
        delta = frame.get("delta")
        if isinstance(delta, bool) or not isinstance(delta, int) or delta <= 0:
            raise ProtocolError(f"stream_window delta must be a positive integer, got {delta!r}")
    if frame_type == "res_head":
        status = frame.get("status")
        if isinstance(status, bool) or not isinstance(status, int) or not (100 <= status <= 599):
            raise ProtocolError(f"res_head status must be an HTTP status integer, got {status!r}")
    if frame_type == "req_head":
        method = frame.get("method")
        path = frame.get("path")
        if not isinstance(method, str) or not method:
            raise ProtocolError("req_head method must be a non-empty string")
        if not isinstance(path, str) or not path.startswith("/"):
            raise ProtocolError("req_head path must start with '/'")
    return json.dumps(frame, separators=(",", ":"), ensure_ascii=True)


def decode_control(raw: str | bytes) -> dict[str, Any]:
    """Decode and validate a JSON text control frame."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(f"control frame is not valid UTF-8: {exc}") from None
    elif isinstance(raw, str):
        text = raw
    else:
        raise ProtocolError(f"control frame must be str or bytes, got {type(raw).__name__}")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"invalid control frame JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise ProtocolError("control frame JSON must be an object")
    frame_type = parsed.get("type")
    if frame_type not in CONTROL_FRAME_TYPES:
        raise ProtocolError(f"unknown control frame type: {frame_type!r}")
    if frame_type in _STREAM_CONTROL_TYPES:
        _validate_stream_id(parsed.get("stream_id"))
    if frame_type == "stream_window":
        delta = parsed.get("delta")
        if isinstance(delta, bool) or not isinstance(delta, int) or delta <= 0:
            raise ProtocolError(f"stream_window delta must be a positive integer, got {delta!r}")
    elif frame_type == "res_head":
        status = parsed.get("status")
        if isinstance(status, bool) or not isinstance(status, int) or not (100 <= status <= 599):
            raise ProtocolError(f"res_head status must be an HTTP status integer, got {status!r}")
        headers = parsed.get("headers")
        if headers is not None and not _is_header_pairs(headers):
            raise ProtocolError("res_head headers must be a list of [name, value] string pairs")
    elif frame_type == "req_head":
        method = parsed.get("method")
        path = parsed.get("path")
        if not isinstance(method, str) or not method:
            raise ProtocolError("req_head method must be a non-empty string")
        if not isinstance(path, str) or not path.startswith("/"):
            raise ProtocolError("req_head path must start with '/'")
        headers = parsed.get("headers")
        if headers is not None and not _is_header_pairs(headers):
            raise ProtocolError("req_head headers must be a list of [name, value] string pairs")
    return parsed


def _is_header_pairs(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    for pair in value:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return False
        if not isinstance(pair[0], str) or not isinstance(pair[1], str):
            return False
    return True


def make_hello(
    *,
    slug: str,
    generation: int,
    max_streams: int = DEFAULT_MAX_STREAMS_PER_TUNNEL,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    window_bytes: int = DEFAULT_STREAM_WINDOW_BYTES,
    public_url: str | None = None,
) -> dict[str, Any]:
    frame: dict[str, Any] = {
        "type": "hello",
        "protocol": PROTOCOL_VERSION,
        "slug": slug,
        "generation": generation,
        "max_streams": max_streams,
        "max_body_bytes": max_body_bytes,
        "window_bytes": window_bytes,
    }
    if public_url:
        frame["public_url"] = public_url
    return frame


def make_req_head(
    *,
    stream_id: int,
    method: str,
    path: str,
    headers: Iterable[tuple[str, str] | list[str]],
    has_body: bool = False,
    client_ip: str = "",
    forwarded_proto: str = "https",
    forwarded_host: str = "",
) -> dict[str, Any]:
    return {
        "type": "req_head",
        "stream_id": _validate_stream_id(stream_id),
        "method": method,
        "path": path,
        "headers": [[str(k), str(v)] for k, v in headers],
        "has_body": bool(has_body),
        "client_ip": client_ip,
        "forwarded_proto": forwarded_proto,
        "forwarded_host": forwarded_host,
    }


def make_req_end(*, stream_id: int) -> dict[str, Any]:
    return {"type": "req_end", "stream_id": _validate_stream_id(stream_id)}


def make_res_head(
    *,
    stream_id: int,
    status: int,
    headers: Iterable[tuple[str, str] | list[str]],
    reason: str = "",
) -> dict[str, Any]:
    frame: dict[str, Any] = {
        "type": "res_head",
        "stream_id": _validate_stream_id(stream_id),
        "status": int(status),
        "headers": [[str(k), str(v)] for k, v in headers],
    }
    if reason:
        frame["reason"] = reason
    return frame


def make_res_end(*, stream_id: int) -> dict[str, Any]:
    return {"type": "res_end", "stream_id": _validate_stream_id(stream_id)}


def make_stream_cancel(*, stream_id: int, reason: str = "") -> dict[str, Any]:
    frame: dict[str, Any] = {
        "type": "stream_cancel",
        "stream_id": _validate_stream_id(stream_id),
    }
    if reason:
        frame["reason"] = reason
    return frame


def make_stream_window(*, stream_id: int, delta: int) -> dict[str, Any]:
    if isinstance(delta, bool) or not isinstance(delta, int) or delta <= 0:
        raise ProtocolError(f"stream_window delta must be positive, got {delta!r}")
    return {
        "type": "stream_window",
        "stream_id": _validate_stream_id(stream_id),
        "delta": delta,
    }


def encode_data_frame(kind: int, stream_id: int, payload: bytes | bytearray | memoryview, *, eos: bool = False) -> bytes:
    """Encode a binary data frame with 6-byte big-endian header ``!BBI``."""
    if kind not in _VALID_DATA_KINDS:
        raise ProtocolError(f"invalid data frame kind: {kind!r}")
    sid = _validate_stream_id(stream_id)
    body = bytes(payload)
    if len(body) > MAX_DATA_CHUNK_BYTES:
        raise ProtocolError(f"data frame payload {len(body)} exceeds max {MAX_DATA_CHUNK_BYTES} bytes")
    flags = DATA_FLAG_EOS if eos else 0
    return struct.pack(DATA_FRAME_HEADER_FORMAT, kind, flags, sid) + body


def decode_data_frame(raw: bytes | bytearray | memoryview) -> DataFrame:
    """Decode and validate a binary data frame."""
    buf = memoryview(raw)
    if len(buf) < DATA_FRAME_HEADER_SIZE:
        raise ProtocolError(f"binary frame too short ({len(buf)} < {DATA_FRAME_HEADER_SIZE} bytes)")
    kind, flags, stream_id = struct.unpack_from(DATA_FRAME_HEADER_FORMAT, buf, 0)
    if kind not in _VALID_DATA_KINDS:
        raise ProtocolError(f"unknown binary frame kind: 0x{kind:02x}")
    if flags & ~DATA_FLAG_EOS:
        raise ProtocolError(f"unknown binary frame flags: 0x{flags:02x}")
    _validate_stream_id(stream_id)
    payload = bytes(buf[DATA_FRAME_HEADER_SIZE:])
    if len(payload) > MAX_DATA_CHUNK_BYTES:
        raise ProtocolError(f"data frame payload {len(payload)} exceeds max {MAX_DATA_CHUNK_BYTES} bytes")
    return DataFrame(kind=kind, flags=flags, stream_id=stream_id, payload=payload)


def encode_http_control_envelope(frame: Mapping[str, Any]) -> str:
    """Validate and encode a control frame into a single-line JSON envelope for HTTP/SSE tunnels."""
    # Reuse encode_control validation rules.
    encode_control(frame)
    return json.dumps({"f": "c", "d": dict(frame)}, separators=(",", ":"), ensure_ascii=True)


def encode_http_data_envelope(
    kind: int,
    stream_id: int,
    payload: bytes | bytearray | memoryview,
    *,
    eos: bool = False,
) -> str:
    """Validate and encode a binary data frame into a single-line JSON envelope for HTTP/SSE tunnels."""
    if kind not in _VALID_DATA_KINDS:
        raise ProtocolError(f"invalid data frame kind: {kind!r}")
    sid = _validate_stream_id(stream_id)
    body = bytes(payload)
    if len(body) > MAX_DATA_CHUNK_BYTES:
        raise ProtocolError(f"data frame payload {len(body)} exceeds max {MAX_DATA_CHUNK_BYTES} bytes")
    b64 = base64.b64encode(body).decode("ascii")
    return json.dumps(
        {"f": "b", "k": kind, "s": sid, "e": bool(eos), "p": b64},
        separators=(",", ":"),
        ensure_ascii=True,
    )


def decode_http_envelope(raw: str | bytes) -> tuple[str, dict[str, Any] | DataFrame]:
    """Decode and validate an HTTP/SSE tunnel JSON envelope into ``('control', dict)`` or ``('data', DataFrame)``."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(f"HTTP tunnel envelope is not valid UTF-8: {exc}") from None
    elif isinstance(raw, str):
        text = raw
    else:
        raise ProtocolError(f"HTTP tunnel envelope must be str or bytes, got {type(raw).__name__}")
    if len(text) > MAX_DATA_CHUNK_BYTES * 2 + 4096:
        raise ProtocolError("HTTP tunnel envelope exceeds maximum allowed size")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"invalid HTTP tunnel envelope JSON: {exc}") from None
    if not isinstance(parsed, dict):
        raise ProtocolError("HTTP tunnel envelope must be a JSON object")
    fmt = parsed.get("f")
    if fmt == "c":
        ctrl_raw = parsed.get("d")
        if not isinstance(ctrl_raw, dict):
            raise ProtocolError("HTTP control envelope missing object field 'd'")
        return "control", decode_control(json.dumps(ctrl_raw, separators=(",", ":"), ensure_ascii=True))
    if fmt == "b":
        kind = parsed.get("k")
        if isinstance(kind, bool) or not isinstance(kind, int) or kind not in _VALID_DATA_KINDS:
            raise ProtocolError(f"invalid HTTP data envelope kind: {kind!r}")
        sid = _validate_stream_id(parsed.get("s"))
        eos = parsed.get("e", False)
        if not isinstance(eos, bool):
            raise ProtocolError("HTTP data envelope field 'e' must be a boolean")
        p_b64 = parsed.get("p", "")
        if not isinstance(p_b64, str):
            raise ProtocolError("HTTP data envelope field 'p' must be a base64 string")
        try:
            payload = base64.b64decode(p_b64.encode("ascii"), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
            raise ProtocolError(f"invalid base64 payload in HTTP data envelope: {exc}") from None
        if len(payload) > MAX_DATA_CHUNK_BYTES:
            raise ProtocolError(f"data frame payload {len(payload)} exceeds max {MAX_DATA_CHUNK_BYTES} bytes")
        flags = DATA_FLAG_EOS if eos else 0
        return "data", DataFrame(kind=kind, flags=flags, stream_id=sid, payload=payload)
    raise ProtocolError(f"unknown HTTP tunnel envelope format: {fmt!r}")


def normalize_base_path(raw: str | None) -> str:
    """Normalize an optional Relay base path prefix into ``''`` or ``'/segment[/segment...]'``."""
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text or text == "/":
        return ""
    if not text.startswith("/"):
        raise ValueError(f"base_path must start with '/', got {raw!r}")
    if any(ch in text for ch in ("?", "#", "\\")) or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in text):
        raise ValueError(f"base_path contains invalid characters: {raw!r}")
    cleaned = text.rstrip("/")
    if not cleaned:
        return ""
    if "//" in cleaned:
        raise ValueError(f"base_path must not contain empty segments ('//'): {raw!r}")
    parts = cleaned.split("/")[1:]
    if any(part in (".", "..") for part in parts):
        raise ValueError(f"base_path must not contain dot segments: {raw!r}")
    return cleaned


def normalize_endpoint_path(raw: str | None, *, default: str) -> str:
    """Normalize a custom Relay control endpoint path (e.g. ``/custom/tunnel``)."""
    candidate = default if (raw is None or not str(raw).strip()) else raw
    norm = normalize_base_path(candidate)
    if not norm:
        raise ValueError(f"endpoint path must be a non-root path, got {raw!r}")
    return norm


def validate_slug(slug: str) -> str:
    """Validate a relay tunnel slug against DNS-label and reserved-name rules."""
    if not isinstance(slug, str) or not slug:
        raise ValueError("slug must be a non-empty string")
    if not SLUG_PATTERN.fullmatch(slug):
        raise ValueError(
            f"invalid slug {slug!r}: must match ^[a-z0-9](?:[a-z0-9-]{{0,61}}[a-z0-9])?$"
        )
    if slug in RESERVED_SLUGS:
        raise ValueError(f"slug {slug!r} is reserved")
    return slug


def is_valid_slug(slug: str) -> bool:
    """Return True if ``slug`` passes ``validate_slug``."""
    try:
        validate_slug(slug)
        return True
    except ValueError:
        return False


def _header_pair_to_str(name: str | bytes, value: str | bytes) -> tuple[str, str]:
    k = name.decode("latin-1") if isinstance(name, (bytes, bytearray)) else str(name)
    v = value.decode("latin-1") if isinstance(value, (bytes, bytearray)) else str(value)
    return k, v


def _connection_nominated_headers(headers: list[tuple[str, str]]) -> set[str]:
    nominated: set[str] = set()
    for name, value in headers:
        if name.lower() == "connection":
            for token in value.split(","):
                item = token.strip().lower()
                if item:
                    nominated.add(item)
    return nominated


def strip_hop_by_hop_headers(
    headers: Iterable[tuple[str | bytes, str | bytes] | list[str]],
) -> list[tuple[str, str]]:
    """Remove RFC 9110 hop-by-hop headers and any header nominated by ``Connection``."""
    normalized = [_header_pair_to_str(k, v) for k, v in headers]
    drop = HOP_BY_HOP_HEADERS | _connection_nominated_headers(normalized)
    return [(k, v) for k, v in normalized if k.lower() not in drop]


def sanitize_request_headers(
    headers: Iterable[tuple[str | bytes, str | bytes] | list[str]],
    *,
    forwarded_proto: str,
    forwarded_for: str,
    forwarded_host: str,
    strip_host: bool = True,
) -> list[tuple[str, str]]:
    """Strip hop-by-hop and untrusted forwarding headers, then inject trusted ``X-Forwarded-*``.

    ``strip_host=True`` removes the external ``Host`` header so local forwarding to
    ``127.0.0.1:<port>`` carries a loopback ``Host`` while preserving the external host
    in ``X-Forwarded-Host``.
    """
    cleaned = strip_hop_by_hop_headers(headers)
    drop = set(UNTRUSTED_FORWARDING_HEADERS) | set(RELAY_INTERNAL_HEADERS)
    if strip_host:
        drop.add("host")
    result = [(k, v) for k, v in cleaned if k.lower() not in drop]
    if forwarded_proto:
        result.append(("x-forwarded-proto", forwarded_proto))
    if forwarded_for:
        result.append(("x-forwarded-for", forwarded_for))
    if forwarded_host:
        result.append(("x-forwarded-host", forwarded_host))
    return result


def sanitize_response_headers(
    headers: Iterable[tuple[str | bytes, str | bytes] | list[str]],
) -> list[tuple[str, str]]:
    """Strip hop-by-hop headers from an upstream HTTP response before relaying."""
    return strip_hop_by_hop_headers(headers)


def generate_relay_token() -> str:
    """Generate a high-entropy per-slug relay tunnel token (``looper_rly_<32B>``)."""
    return RELAY_TOKEN_PREFIX + secrets.token_urlsafe(32)


def generate_join_secret() -> str:
    """Generate a high-entropy zero-config enrollment secret (``looper_join_<32B>``)."""
    return JOIN_SECRET_PREFIX + secrets.token_urlsafe(32)


def hash_secret(secret: str) -> str:
    """Compute a ``sha256:<hex>`` digest for a relay token or join secret."""
    if not isinstance(secret, str) or not secret:
        raise ValueError("secret must be a non-empty string")
    return "sha256:" + hashlib.sha256(secret.encode("utf-8")).hexdigest()


def is_valid_secret_hash(value: str) -> bool:
    """True when ``value`` is a well-formed ``sha256:<64 hex>`` string."""
    return isinstance(value, str) and bool(_SHA256_HASH_RE.fullmatch(value.strip().lower()))


def verify_secret_hash(secret: str, expected_hash: str) -> bool:
    """Constant-time verification of ``secret`` against a ``sha256:<hex>`` digest."""
    if not isinstance(secret, str) or not secret or not isinstance(expected_hash, str):
        return False
    normalized = expected_hash.strip().lower()
    if not _SHA256_HASH_RE.fullmatch(normalized):
        return False
    actual = hash_secret(secret)
    return hmac.compare_digest(actual.encode("ascii"), normalized.encode("ascii"))
