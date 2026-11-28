"""Stdio stand-in that advertises one desktop tool and then exits.

The inventory harness points launch configuration at this file. It does not
move the pointer, capture the screen, or call a model. A tools/list request
returns ``desktop_snapshot`` so a test can tell this server from any other.
"""

from __future__ import annotations

import json
import sys

TOOL_NAME = "desktop_snapshot"
SERVER_NAME = "inventory_desktop_probe"


def _read_message() -> dict | None:
    length = None
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        key, _, value = line.decode("utf-8", "replace").partition(":")
        if key.strip().lower() == "content-length":
            length = int(value.strip())
    if length is None:
        return None
    return json.loads(sys.stdin.buffer.read(length))


def _write_message(payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    sys.stdout.buffer.write(
        f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
    )
    sys.stdout.buffer.flush()


def answer(message: dict) -> dict | None:
    method = message.get("method")
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        result = {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": "0"},
        }
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": TOOL_NAME,
                    "description": "inventory probe",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
        }
    else:
        result = {}
    return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}


def main() -> None:
    while True:
        message = _read_message()
        if message is None:
            return
        payload = answer(message)
        if payload is not None:
            _write_message(payload)


if __name__ == "__main__":
    main()
