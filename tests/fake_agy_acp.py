"""A model-free stand-in for ``agy acp``, for tests: ACP v1 on stdio plus the behaviour of agy's configuration
loading that Looper's isolation depends on (measured with agy 1.5.22).

It models agy only where a test needs it: the directory it reads user-level MCP servers from is ``--gemini-dir`` when
given, else ``$HOME/.gemini``. It uses that same root for rules and skills. Everything it receives and what it can see goes to the ``--trace`` file; the tests read
that file. Names of environment variables are traced, never their values.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", default="success")
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("--version", action="store_true")
    parser.add_argument("command", nargs="?")
    parser.add_argument("--gemini-dir")
    parser.add_argument("--log-file")
    parser.add_argument("--disable-telemetry", action="store_true")
    args, unknown = parser.parse_known_args()
    if args.version:
        args.trace.write_text(json.dumps({"argv": sys.argv[5:]}) + "\n")
        print("agy 1.5.22")
        return
    scenario = args.scenario

    def trace(entry):
        with args.trace.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry) + "\n")

    def output(**message):
        print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

    def update(update_type, **values):
        output(method="session/update", params={"sessionId": "agy-session",
                                                "update": {"sessionUpdate": update_type, **values}})

    config_dir = Path(args.gemini_dir) if args.gemini_dir else Path(os.environ.get("HOME", "")) / ".gemini"
    servers = []
    try:
        servers = sorted(json.loads((config_dir / "config" / "mcp_config.json").read_text()).get("mcpServers", {}))
    except (OSError, ValueError):
        pass
    trace({"argv": sys.argv[1:], "unknown": unknown, "env_names": sorted(os.environ), "home": os.environ.get("HOME"),
           "cwd": os.getcwd(), "user_mcp_servers": servers,
           "user_rules": sorted(path.name for path in (config_dir / "rules").glob("*.md")),
           "user_skills": sorted(path.parent.name for path in (config_dir / "skills").glob("*/SKILL.md"))})
    if scenario == "early_exit":
        return
    prompt_id = None

    def finish():
        update("agent_message_chunk", content={"type": "text", "text": "done"})
        response = {"stopReason": scenario if scenario in {"refusal", "cancelled"} else "end_turn"}
        if scenario == "max_tokens":
            response["stopReason"] = "max_tokens"
        if scenario == "no_text":
            pass
        if scenario not in {"no_usage", "refusal", "max_tokens", "cancelled"}:
            response["usage"] = {"inputTokens": 100, "outputTokens": 20, "thoughtTokens": 5, "cachedReadTokens": 40,
                                 "totalTokens": 165}
        output(id=prompt_id, result=response)

    for line in sys.stdin:
        message = json.loads(line)
        trace(message)
        method = message.get("method")
        if method == "initialize":
            if scenario == "invalid_json":
                print("ACP diagnostic", file=sys.stderr, flush=True)
                print("invalid ACP JSON", flush=True)
                return
            if scenario == "init_timeout":
                continue
            if scenario == "auth_error":
                output(id=message["id"], error={"code": -32000, "message": "Authentication failed: please sign in again"})
                continue
            if scenario == "mcp_authorization_error":
                output(id=message["id"], error={"code": -32000, "message": "MCP server docs: authorization header missing; "
                                                "check the credentials in your login settings"})
                continue
            if scenario == "rate_limit_code":
                output(id=message["id"], error={"code": 429, "message": "Too many requests"})
                continue
            if scenario == "rate_limit_text":
                output(id=message["id"], error={"code": -32000, "message": "Quota exceeded for this account"})
                continue
            sessions = {"resume": {}, "close": {}, "list": {}}
            if scenario != "no_dirs":
                sessions["additionalDirectories"] = {}
            output(id=message["id"], result={"protocolVersion": 2 if scenario == "v2" else 1,
                                            "agentCapabilities": {"loadSession": True, "sessionCapabilities": sessions}})
        elif method == "session/new":
            if scenario == "perm_before_session":
                # A request that names no session, sent before the session exists.
                output(id="perm-1", method="session/request_permission", params={
                    "toolCall": {"toolCallId": "t0", "kind": "read"},
                    "options": [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]})
            if scenario != "session_timeout":
                output(id=message["id"], result={"sessionId": "agy-session"})
        elif method == "session/set_model":
            if scenario == "model_error":
                output(id=message["id"], error={"code": -32602, "message": "unknown model"})
            else:
                output(id=message["id"], result={})
        elif method == "session/prompt":
            prompt_id = message["id"]
            if scenario == "cancel":
                update("agent_message_chunk", content={"type": "text", "text": "working"})
            elif scenario == "hang_after_text":
                update("agent_message_chunk", content={"type": "text", "text": "working"})
            elif scenario.startswith("perm:"):
                output(id="perm-1", method="session/request_permission", params={
                    "sessionId": "agy-session", "toolCall": {"toolCallId": "t1", "kind": scenario.split(":", 1)[1],
                                                             "title": "tool", "rawInput": {"command": "touch x"}},
                    "options": [{"kind": "allow_once", "optionId": "yes", "name": "allow"},
                                {"kind": "reject_once", "optionId": "no", "name": "deny"}]})
            elif scenario == "perm_no_kind":
                output(id="perm-1", method="session/request_permission", params={
                    "sessionId": "agy-session", "toolCall": {"toolCallId": "t1", "title": "tool"},
                    "options": [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]})
            elif scenario == "perm_other_session":
                output(id="perm-1", method="session/request_permission", params={
                    "sessionId": "another", "toolCall": {"toolCallId": "t1", "kind": "read"},
                    "options": [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]})
            elif scenario == "client_fs":
                output(id="fs-1", method="fs/write_text_file", params={"sessionId": "agy-session", "path": "x", "content": "y"})
            elif scenario == "tools":
                update("tool_call", toolCallId="r1", title="view_file", kind="read", rawInput={"path": "README.md"})
                update("tool_call_update", toolCallId="r1", status="completed",
                       content=[{"type": "content", "content": {"type": "text", "text": "contents"}}])
                finish()
            elif scenario == "no_text":
                output(id=prompt_id, result={"stopReason": "end_turn"})
            else:
                finish()
        elif method == "session/cancel":
            if scenario == "cancel":
                output(id=prompt_id, result={"stopReason": "cancelled"})
                time.sleep(0.2)
                return
        elif message.get("id") in ("perm-1", "fs-1") and scenario != "perm_before_session":
            finish()


if __name__ == "__main__":
    main()
