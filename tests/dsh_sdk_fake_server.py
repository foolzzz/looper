"""A fake ``dsh --profile sdk`` process for transport tests. It speaks newline JSON-RPC and never calls a network."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path


def log(path: str | None, word: str) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(word + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def send(frame: dict) -> None:
    sys.stdout.buffer.write((json.dumps(frame, separators=(",", ":")) + "\n").encode())
    sys.stdout.buffer.flush()


def read_frame() -> dict | None:
    while True:
        try:
            raw = sys.stdin.buffer.readline()
        except InterruptedError:
            continue
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))


def result(frame: dict, value: dict) -> None:
    send({"jsonrpc": "2.0", "id": frame["id"], "result": value})


def hold() -> None:
    while True:
        time.sleep(0.05)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True)
    parser.add_argument("--report")
    parser.add_argument("--log")
    args, _rest = parser.parse_known_args()
    if args.report:
        Path(args.report).write_text(
            json.dumps(
                {
                    "home": os.environ.get("HOME"),
                    "cwd": os.getcwd(),
                    "has_api_key": "DEEPSEEK_API_KEY" in os.environ,
                    "node_options": os.environ.get("NODE_OPTIONS"),
                }
            ),
            encoding="utf-8",
        )
    sys.stderr.write("stderr-marker\n")
    sys.stderr.flush()
    if args.mode == "hang":
        signal.signal(signal.SIGTERM, lambda *_: log(args.log, "term"))
    if args.mode == "junk":
        sys.stdout.buffer.write(b"not-json\n")
        sys.stdout.buffer.flush()
        hold()
        return
    while True:
        frame = read_frame()
        if frame is None:
            log(args.log, "eof")
            if args.mode == "hang":
                hold()
            return
        method = frame.get("method")
        if method == "initialize" and args.mode == "reverse":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": "host-1",
                    "method": "approval/request",
                    "params": {"sessionId": "s", "toolName": "bash"},
                }
            )
            reply = read_frame()
            log(args.log, json.dumps(reply))
        if method == "initialize":
            result(
                frame,
                {
                    "serverInfo": {
                        "name": "deepseek-harness-sdk-runtime",
                        "version": "0.0.1",
                    }
                },
            )
            continue
        if method == "session/prompt":
            if args.mode == "crash":
                os._exit(1)
            session_id = frame.get("params", {}).get("sessionId")
            result(frame, {"messageId": "m1"})
            if args.mode == "busy":
                hold()
                return
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "session.event",
                    "params": {
                        "sessionId": session_id,
                        "event": {
                            "type": "assistant/message",
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": "pong"}],
                            },
                        },
                    },
                }
            )
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "session.status",
                    "params": {"sessionId": session_id, "status": "idle"},
                }
            )
            continue
        if method == "shutdown":
            log(args.log, "shutdown")
            result(frame, {})
            continue
        if "id" in frame:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": frame["id"],
                    "error": {"code": -32601, "message": "method not found"},
                }
            )


if __name__ == "__main__":
    main()
