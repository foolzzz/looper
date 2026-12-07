"""Newline-delimited JSON-RPC frames for ``dsh --profile sdk``.

One frame is one line. A line that is not a JSON-RPC object is a protocol
violation: the caller ends the process. The official transport ignores a bad
line; this client does not, because a polluted stdout cannot be framed again.
"""

from __future__ import annotations

import json
from typing import Any

from .errors import ProtocolViolation

JSONRPC = "2.0"

# Standard method-not-found. This client registers no host handler, so every
# server request gets this object and a log line.
METHOD_NOT_FOUND = {"code": -32601, "message": "Method not found"}


def dumps(frame: dict[str, Any]) -> bytes:
    """One frame, with a newline. No spaces, so a round trip is byte-stable."""
    return (
        json.dumps(frame, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        + b"\n"
    )


def parse_frame(line: str) -> dict[str, Any]:
    """The one JSON-RPC object on ``line``. Raises ``ProtocolViolation`` otherwise."""
    if not line or line.strip() != line:
        # A blank line, or a line with surrounding space, is not a frame we will skip.
        if not line.strip():
            raise ProtocolViolation("stdout line is empty")
    try:
        frame = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ProtocolViolation("stdout line is not JSON") from exc
    if not isinstance(frame, dict) or frame.get("jsonrpc") != JSONRPC:
        raise ProtocolViolation("stdout line is not a JSON-RPC frame")
    has_id = "id" in frame
    has_method = "method" in frame
    if has_method and (not isinstance(frame.get("method"), str) or not frame["method"]):
        raise ProtocolViolation("JSON-RPC method is not a string")
    if has_id and frame["id"] is not None and not isinstance(frame["id"], (str, int)):
        raise ProtocolViolation("JSON-RPC id is not a string or number")
    if not has_id and not has_method:
        raise ProtocolViolation("JSON-RPC frame has neither id nor method")
    return frame


def kind(frame: dict[str, Any]) -> str:
    """``request`` (id and method), ``response`` (id only) or ``notification`` (method only)."""
    has_id = "id" in frame
    has_method = "method" in frame
    if has_id and has_method:
        return "request"
    if has_id:
        return "response"
    return "notification"


def assistant_text(event: object) -> str:
    """Text blocks of one ``assistant/message`` session event, or empty.

    The message is ``event.data.message``. A frame that puts it directly on
    ``event.message`` is not this event and yields no text.
    """
    if not isinstance(event, dict) or event.get("type") != "assistant/message":
        return ""
    data = event.get("data")
    message = data.get("message") if isinstance(data, dict) else None
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if (
            isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ):
            parts.append(block["text"])
    return "".join(parts)
