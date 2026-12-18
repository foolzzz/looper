"""In-process Streamable HTTP MCP handler for ``POST /api/agent/v1/mcp``.

Eliminates per-agent stdio ``looper mcp-server`` child processes by serving JSON-RPC 2.0
MCP requests directly inside ``AgentHTTPServer`` using the exact same bearer-token
authentication and scoping as ``/api/agent/v1/tools`` and ``/api/agent/v1/ops/<name>``.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from looper import __version__

logger = logging.getLogger(__name__)

DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUBAGENT_TOOLS = frozenset(("looper_agent_spawn", "looper_agent_wait", "looper_agent_cancel"))

# JSON-RPC 2.0 error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

HTTP_200 = "200 OK"
HTTP_202 = "202 Accepted"


def _result(message_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "result": result}


def _error(message_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}


def _tool_result(message_id: Any, text: str, *, is_error: bool) -> dict[str, Any]:
    return _result(message_id, {"content": [{"type": "text", "text": text}], "isError": is_error})


def _extract_call_id(headers: Mapping[str, str], meta: Any, tool_name: str) -> str | None:
    raw_header = headers.get("x-looper-call")
    if isinstance(raw_header, str) and raw_header.strip():
        return raw_header.strip()
    if isinstance(meta, Mapping):
        for key in ("claudecode/toolUseId", "toolCallId"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    if tool_name in SUBAGENT_TOOLS:
        return uuid.uuid4().hex
    return None


async def handle_mcp_request(
    body: bytes,
    headers: Mapping[str, str],
    *,
    list_tools: Callable[[], Awaitable[list[Any]]],
    call_tool: Callable[[str, dict[str, Any], str | None, str | None], Awaitable[dict[str, Any]]],
    name: str = "looper",
    instructions: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Handle one MCP Streamable HTTP JSON-RPC 2.0 request in-process.

    Returns ``(http_status_line, payload_or_none)``. Notifications (no ``id``) return
    ``("202 Accepted", None)`` so the HTTP server responds with an empty 202 body.
    Auth headers/tokens are never logged or echoed in error messages.
    """
    try:
        raw_text = body.decode("utf-8")
        message = json.loads(raw_text)
    except (UnicodeDecodeError, ValueError) as exc:
        return HTTP_200, _error(None, PARSE_ERROR, f"parse error: {exc}")

    if not isinstance(message, dict):
        return HTTP_200, _error(None, INVALID_REQUEST, "invalid request: message must be a JSON object")

    # Notifications and responses carry no "id" (or carry result/error without method) -> 202 Accepted.
    if "id" not in message:
        return HTTP_202, None

    message_id = message["id"]
    method = message.get("method")
    if not isinstance(method, str):
        if "result" in message or "error" in message:
            return HTTP_202, None
        return HTTP_200, _error(message_id, INVALID_REQUEST, "invalid request: method must be a string")

    raw_params = message.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return HTTP_200, _error(message_id, INVALID_PARAMS, "invalid params: params must be an object")

    if method == "initialize":
        version = params.get("protocolVersion")
        result: dict[str, Any] = {
            "protocolVersion": version if isinstance(version, str) and version else DEFAULT_PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": name, "version": __version__},
        }
        if instructions is not None:
            result["instructions"] = instructions
        return HTTP_200, _result(message_id, result)

    if method == "ping":
        return HTTP_200, _result(message_id, {})

    if method == "tools/list":
        try:
            tools = await list_tools()
        except Exception as exc:
            logger.warning("http_mcp tools/list failed: %s", type(exc).__name__)
            return HTTP_200, _error(message_id, INTERNAL_ERROR, f"tools/list failed: {exc}")
        return HTTP_200, _result(message_id, {"tools": tools})

    if method == "tools/call":
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return HTTP_200, _error(message_id, INVALID_PARAMS, "tools/call requires a non-empty params.name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return HTTP_200, _error(message_id, INVALID_PARAMS, "tools/call params.arguments must be an object")
        turn_binding = headers.get("x-looper-turn")
        binding = turn_binding.strip() if isinstance(turn_binding, str) and turn_binding.strip() else None
        call_id = _extract_call_id(headers, params.get("_meta"), tool_name)
        try:
            answer = await call_tool(tool_name, arguments, binding, call_id)
        except Exception as exc:
            logger.exception("http_mcp tools/call %s raised unexpected error", tool_name)
            return HTTP_200, _error(message_id, INTERNAL_ERROR, f"internal error running {tool_name}: {type(exc).__name__}")
        is_error = isinstance(answer, Mapping) and answer.get("status") == "error"
        return HTTP_200, _tool_result(message_id, json.dumps(answer, ensure_ascii=False), is_error=is_error)

    return HTTP_200, _error(message_id, METHOD_NOT_FOUND, f"method not found: {method}")
