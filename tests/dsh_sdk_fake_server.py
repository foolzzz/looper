"""A fake ``dsh --profile sdk`` process for transport tests. It speaks newline JSON-RPC and never calls a network."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

_FIXTURE = (
    Path(__file__).resolve().with_name("fixtures") / "dsh_sdk_0_2_2_rc_5_frames.json"
)
_ORPHAN = (
    "import os, pathlib, sys, time\n"
    "path = pathlib.Path(sys.argv[1])\n"
    "child = os.fork()\n"
    "if child == 0:\n"
    "    os.setsid()\n"
    "    os.execv('/bin/sleep', ['sleep', '311'])\n"
    "temporary = path.with_name(path.name + '.tmp')\n"
    "temporary.write_text(str(child) + '\\n' + str(os.getpid()) + '\\n')\n"
    "os.replace(temporary, path)\n"
    "time.sleep(300)\n"
)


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


def assistant_event() -> dict:
    """The ``assistant/message`` event recorded from dsh against the fake endpoint."""
    frames = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    for frame in frames:
        params = frame.get("params")
        event = params.get("event") if isinstance(params, dict) else None
        if isinstance(event, dict) and event.get("type") == "assistant/message":
            return event
    raise RuntimeError("recorded fixture has no assistant/message")


WORKER_TOOLS = "bash,edit,glob,grep,read,write"


def note(session_id: str, kind: str, data: dict, seq: list) -> None:
    seq[0] += 1
    send({"jsonrpc": "2.0", "method": "session.event", "params": {
        "sessionId": session_id, "event": {"type": kind, "seq": seq[0], "time": 0, "data": data}}})


def worker_turn(session_id: str, mode: str, tools: str, call: str = "bash") -> None:
    """One recorded-shape turn of the Worker composition: a shell call, then the answer. ``worker_hold`` stops after
    the first step and keeps the turn open."""
    seq = [0]
    usage = {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 5, "cacheWriteTokens": 0, "totalTokens": 125}
    header = {"header": {"tools": [{"name": name} for name in tools.split(",") if name]}}
    # ``call`` is the tool the first step calls: the shell, or a plugin's tool.
    arguments = json.dumps({"command": "echo hi"} if call == "bash" else {"query": "x"})
    send({"jsonrpc": "2.0", "method": "session.status", "params": {"sessionId": session_id, "status": "running"}})
    note(session_id, "turn/start", {"turn": 1}, seq)
    note(session_id, "step/start", {"turn": 1, "step": 1}, seq)
    note(session_id, "request/header", header, seq)
    note(session_id, "assistant/message", {"turn": 1, "step": 1, "usage": usage, "message": {
        "role": "assistant", "content": [{"type": "tool-call", "id": "c1", "name": call,
                                          "arguments": arguments}]}}, seq)
    note(session_id, "tool/call", {"turn": 1, "step": 1, "callId": "c1", "name": call,
                                   "arguments": arguments}, seq)
    note(session_id, "tool/result", {"turn": 1, "step": 1, "message": {
        "role": "tool", "toolCallId": "c1", "isError": False,
        "content": [{"type": "text", "text": "hi\n\nexit code 0"}]}}, seq)
    note(session_id, "step/end", {"turn": 1, "step": 1}, seq)
    if mode == "worker_hold":
        hold()
    note(session_id, "step/start", {"turn": 1, "step": 2}, seq)
    note(session_id, "request/header", header, seq)
    note(session_id, "assistant/message", {"turn": 1, "step": 2, "usage": usage, "message": {
        "role": "assistant", "content": [{"type": "text", "text": "WORKER-OUTPUT-OK"}]}}, seq)
    note(session_id, "step/end", {"turn": 1, "step": 2}, seq)
    note(session_id, "turn/end", {"turn": 1, "reason": {"kind": "completed"}}, seq)
    send({"jsonrpc": "2.0", "method": "session.status", "params": {"sessionId": session_id, "status": "idle"}})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True)
    parser.add_argument("--tools", default=WORKER_TOOLS)
    parser.add_argument("--call", default="bash")
    parser.add_argument("--stderr-line", default="")
    parser.add_argument("--prompt-log")
    parser.add_argument("--report")
    parser.add_argument("--log")
    parser.add_argument("--marker")
    parser.add_argument("--reverse-method", default="approval/request")
    args, _rest = parser.parse_known_args()
    if args.mode == "orphan":
        if not args.marker:
            raise SystemExit("orphan mode needs --marker")
        subprocess.Popen([sys.executable, "-c", _ORPHAN, args.marker])
    if args.report:
        token = None
        fd_name = os.environ.get("LOOPER_GATEWAY_FD")
        if fd_name:
            with os.fdopen(int(fd_name), "rb") as channel:  # the token's inherited pipe, read to EOF
                token = channel.read().decode()
        Path(args.report).write_text(
            json.dumps(
                {
                    "env": dict(os.environ),
                    "gateway_token": token,
                    "home": os.environ.get("HOME"),
                    "cwd": os.getcwd(),
                    "has_api_key": "DEEPSEEK_API_KEY" in os.environ,
                    "node_options": os.environ.get("NODE_OPTIONS"),
                    "agent_run": os.environ.get("LOOPER_AGENT_RUN"),
                }
            ),
            encoding="utf-8",
        )
    sys.stderr.write("stderr-marker\n")
    if args.stderr_line:
        sys.stderr.write(args.stderr_line + "\n")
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
                    "method": args.reverse_method,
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
            if args.prompt_log:
                log(args.prompt_log, json.dumps(frame["params"]["contentBlocks"]))
            result(frame, {"messageId": "m1"})
            if args.mode.startswith("worker"):
                worker_turn(session_id, args.mode, args.tools, args.call)
                continue
            if args.mode == "busy":
                hold()
                return
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "session.event",
                    "params": {
                        "sessionId": session_id,
                        "event": assistant_event(),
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
