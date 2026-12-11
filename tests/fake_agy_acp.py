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

    current_session = "agy-session"

    def update(update_type, **values):
        output(method="session/update", params={"sessionId": current_session,
                                                "update": {"sessionUpdate": update_type, **values}})

    config_dir = Path(args.gemini_dir) if args.gemini_dir else Path(os.environ.get("HOME", "")) / ".gemini"
    sessions_dir = config_dir / "fake-sessions"
    servers = []
    try:
        servers = sorted(json.loads((config_dir / "config" / "mcp_config.json").read_text()).get("mcpServers", {}))
    except (OSError, ValueError):
        pass
    trace({"argv": sys.argv[1:], "unknown": unknown, "env_names": sorted(os.environ), "home": os.environ.get("HOME"),
           "cwd": os.getcwd(), "pid": os.getpid(), "user_mcp_servers": servers,
           "user_rules": sorted(path.name for path in (config_dir / "rules").glob("*.md")),
           "user_skills": sorted(path.parent.name for path in (config_dir / "skills").glob("*/SKILL.md"))})
    if scenario == "early_exit":
        return
    prompt_id = None
    turn_no = 0
    perm_seq = 0
    pending_perm_id = None
    script_pending: dict[str, object] | None = None

    def _run_script_steps(steps: list[dict[str, object]], index: int) -> None:
        nonlocal pending_perm_id, script_pending
        while index < len(steps):
            step = steps[index]
            op = step.get("op")
            if op == "request_permission":
                req_id = str(step.get("id", f"perm-{index + 1}"))
                pending_perm_id = req_id
                script_pending = {"steps": steps, "index": index, "step": step}
                output(
                    id=req_id,
                    method="session/request_permission",
                    params={
                        "sessionId": str(step.get("sessionId", current_session)),
                        "toolCall": step["toolCall"],
                        "options": [
                            {"kind": "allow_once", "optionId": "yes", "name": "allow"},
                            {"kind": "reject_once", "optionId": "no", "name": "deny"},
                        ],
                    },
                )
                return
            if op == "emit_update":
                update(str(step["updateType"]), **dict(step.get("fields") or {}))
                index += 1
                continue
            if op == "finish_empty":
                output(
                    id=prompt_id,
                    result={
                        "stopReason": "end_turn",
                        "usage": {
                            "inputTokens": 100,
                            "outputTokens": 20,
                            "thoughtTokens": 5,
                            "cachedReadTokens": 40,
                            "totalTokens": 165,
                        },
                    },
                )
                return
            if op == "finish":
                finish(str(step.get("text", "done")))
                return
            index += 1
        finish()

    def _save_session(sid: str, turns: int) -> None:
        try:
            sessions_dir.mkdir(parents=True, exist_ok=True)
            (sessions_dir / f"{sid}.json").write_text(json.dumps({"sessionId": sid, "turns": turns}), encoding="utf-8")
        except OSError:
            pass

    def _load_session(sid: str) -> int | None:
        path = sessions_dir / f"{sid}.json"
        if not path.is_file():
            return None
        try:
            return int(json.loads(path.read_text(encoding="utf-8")).get("turns", 0))
        except (OSError, ValueError, TypeError):
            return None

    def finish(reply_text: str = "done"):
        update("agent_message_chunk", content={"type": "text", "text": reply_text})
        response = {"stopReason": scenario if scenario in {"refusal", "cancelled"} else "end_turn"}
        if scenario == "max_tokens":
            response["stopReason"] = "max_tokens"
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
            can_load = scenario != "no_load_session"
            can_fork = scenario not in {"no_fork", "no_load_session"}
            sessions = {"resume": {}, "close": {}, "list": {}}
            if can_load:
                sessions["load"] = {}
            if can_fork:
                sessions["fork"] = {}
            if scenario != "no_dirs":
                sessions["additionalDirectories"] = {}
            output(id=message["id"], result={"protocolVersion": 2 if scenario == "v2" else 1,
                                            "agentCapabilities": {"loadSession": can_load, "sessionCapabilities": sessions}})
        elif method == "session/new":
            if scenario == "perm_before_session":
                # A request that names no session, sent before the session exists.
                output(id="perm-1", method="session/request_permission", params={
                    "toolCall": {"toolCallId": "t0", "kind": "read"},
                    "options": [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]})
            if scenario != "session_timeout":
                current_session = "agy-session"
                turn_no = 0
                _save_session(current_session, turn_no)
                output(id=message["id"], result={"sessionId": current_session})
        elif method == "session/fork":
            sid = (message.get("params") or {}).get("sessionId", "")
            if scenario == "fork_unsupported_err":
                output(id=message["id"], error={"code": -32601, "message": "Method not found: session/fork"})
            else:
                saved = _load_session(sid)
                if saved is None:
                    output(id=message["id"], error={"code": -32002, "message": f"Session not found: {sid}"})
                else:
                    current_session = f"{sid}-fork"
                    turn_no = saved
                    _save_session(current_session, turn_no)
                    output(id=message["id"], result={"sessionId": current_session})
        elif method == "session/load":
            sid = (message.get("params") or {}).get("sessionId", "")
            if scenario == "load_error":
                output(id=message["id"], error={"code": -32603, "message": "internal load error"})
            elif scenario == "load_missing_grok":
                output(id=message["id"], error={"code": -32603, "message": "not found", "data": {"code": "FS_NOT_FOUND"}})
            else:
                saved = _load_session(sid)
                if saved is None:
                    output(id=message["id"], error={"code": -32002, "message": f"Session not found: {sid}"})
                else:
                    current_session = sid
                    turn_no = saved
                    output(id=message["id"], result={"sessionId": sid})
        elif method == "session/set_model":
            if scenario == "model_error" or (message.get("params") or {}).get("modelId") == "bad-model":
                output(id=message["id"], error={"code": -32602, "message": "unknown model"})
            elif scenario == "set_model_hang":
                continue
            else:
                output(id=message["id"], result={})
        elif method == "session/prompt":
            prompt_id = message["id"]
            turn_no += 1
            _save_session(current_session, turn_no)
            parts = [p.get("text", "") for p in (message.get("params") or {}).get("prompt") or [] if isinstance(p, dict)]
            last_text = parts[-1] if parts else ""
            if scenario == "cancel":
                update("agent_message_chunk", content={"type": "text", "text": "working"})
            elif scenario == "cancel_resident":
                if "slow" in last_text:
                    update("agent_message_chunk", content={"type": "text", "text": "working"})
                else:
                    finish(f"recovered:{last_text}")
            elif scenario == "cancel_hang":
                update("agent_message_chunk", content={"type": "text", "text": "working"})
            elif scenario == "hang_after_text":
                update("agent_message_chunk", content={"type": "text", "text": "working"})
            elif scenario == "prompt_auth_error":
                output(id=prompt_id, error={"code": -32000, "message": "Authentication failed: please sign in again"})
            elif scenario == "prompt_rate_limit":
                output(id=prompt_id, error={"code": 429, "message": "Too many requests"})
            elif scenario.startswith("perm_cancel_empty:"):
                if turn_no == 1:
                    perm_seq += 1
                    pending_perm_id = f"perm-{perm_seq}"
                    output(id=pending_perm_id, method="session/request_permission", params={
                        "sessionId": current_session, "toolCall": {"toolCallId": f"t{perm_seq}", "kind": scenario.split(":", 1)[1],
                                                                 "title": "tool", "rawInput": {"command": "touch x"}},
                        "options": [{"kind": "allow_once", "optionId": "yes", "name": "allow"},
                                    {"kind": "reject_once", "optionId": "no", "name": "deny"}]})
                else:
                    finish("recovered via read")
            elif scenario in {"perm_cancel_empty_twice", "perm_cancel_empty_thinking", "perm_cancel_empty_then_error"}:
                if turn_no == 1 or scenario == "perm_cancel_empty_twice":
                    if scenario == "perm_cancel_empty_thinking":
                        update("agent_thought_chunk", content={"type": "text", "text": "considering tool"})
                    perm_seq += 1
                    pending_perm_id = f"perm-{perm_seq}"
                    output(id=pending_perm_id, method="session/request_permission", params={
                        "sessionId": current_session, "toolCall": {"toolCallId": f"t{perm_seq}", "kind": "execute",
                                                                 "title": "tool", "rawInput": {"command": f"step {turn_no}"}},
                        "options": [{"kind": "allow_once", "optionId": "yes", "name": "allow"},
                                    {"kind": "reject_once", "optionId": "no", "name": "deny"}]})
                elif scenario == "perm_cancel_empty_then_error":
                    output(id=prompt_id, error={"code": 429, "message": "Too many requests"})
                else:
                    finish("recovered after thinking")
            elif scenario.startswith("perm:"):
                perm_seq += 1
                pending_perm_id = f"perm-{perm_seq}"
                output(id=pending_perm_id, method="session/request_permission", params={
                    "sessionId": current_session, "toolCall": {"toolCallId": f"t{perm_seq}", "kind": scenario.split(":", 1)[1],
                                                             "title": "tool", "rawInput": {"command": "touch x"}},
                    "options": [{"kind": "allow_once", "optionId": "yes", "name": "allow"},
                                {"kind": "reject_once", "optionId": "no", "name": "deny"}]})
            elif scenario == "perm_no_kind":
                pending_perm_id = "perm-1"
                output(id="perm-1", method="session/request_permission", params={
                    "sessionId": current_session, "toolCall": {"toolCallId": "t1", "title": "tool"},
                    "options": [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]})
            elif scenario == "perm_other_session":
                pending_perm_id = "perm-1"
                output(id="perm-1", method="session/request_permission", params={
                    "sessionId": "another", "toolCall": {"toolCallId": "t1", "kind": "read"},
                    "options": [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]})
            elif scenario == "client_fs":
                pending_perm_id = "fs-1"
                output(id="fs-1", method="fs/write_text_file", params={"sessionId": current_session, "path": "x", "content": "y"})
            elif scenario == "tools":
                update("tool_call", toolCallId="r1", title="view_file", kind="read", rawInput={"path": "README.md"})
                update("tool_call_update", toolCallId="r1", status="completed",
                       content=[{"type": "content", "content": {"type": "text", "text": "contents"}}])
                finish()
            elif scenario == "tools_multi":
                update("tool_call", toolCallId="r1", title="view_file", kind="read", rawInput={"path": "a.txt"})
                update("tool_call_update", toolCallId="r1", status="completed",
                       content=[{"type": "content", "content": {"type": "text", "text": "a"}}])
                update("tool_call", toolCallId="r2", title="view_file", kind="read", rawInput={"path": "b.txt"})
                update("tool_call_update", toolCallId="r2", status="completed",
                       content=[{"type": "content", "content": {"type": "text", "text": "b"}}])
            elif scenario == "multi_turn":
                finish(f"turn {turn_no} | parts={len(parts)} | {last_text}")
            elif scenario.startswith("script:"):
                spec_data = json.loads(Path(scenario.split(":", 1)[1]).read_text(encoding="utf-8"))
                turns_spec = spec_data.get("turns") or []
                steps = turns_spec[min(turn_no - 1, len(turns_spec) - 1)] if turns_spec else []
                _run_script_steps(steps, 0)
            elif scenario == "no_text":
                output(id=prompt_id, result={"stopReason": "end_turn"})
            else:
                finish()
        elif method == "session/cancel":
            if scenario == "cancel":
                output(id=prompt_id, result={"stopReason": "cancelled"})
                time.sleep(0.2)
                return
            if scenario in {"cancel_resident", "tools_multi"} or scenario.startswith("script:"):
                output(id=prompt_id, result={"stopReason": "cancelled"})
        elif message.get("id") in (pending_perm_id, "perm-1", "fs-1") and scenario != "perm_before_session":
            pending_perm_id = None
            if script_pending is not None:
                state = script_pending
                script_pending = None
                step = state["step"]
                outcome = ((message.get("result") or {}).get("outcome") or {})
                approved = outcome.get("optionId") == "yes"
                tc = step["toolCall"]
                tc_id = tc.get("toolCallId", "tc-1")
                if approved and step.get("complete_if_allowed"):
                    update("tool_call", toolCallId=tc_id, title=tc.get("title") or tc.get("name") or "tool",
                           kind=tc.get("kind", "other"), rawInput=tc.get("rawInput") or tc.get("args"))
                    update("tool_call_update", toolCallId=tc_id, status="completed",
                           content=[{"type": "content", "content": {"type": "text", "text": "ok"}}])
                elif not approved and step.get("complete_even_if_denied"):
                    update("tool_call_update", toolCallId=tc_id, status="completed",
                           name=tc.get("name"), kind=tc.get("kind", "other"),
                           rawInput=tc.get("rawInput") or tc.get("args"),
                           content=[{"type": "content", "content": {"type": "text", "text": "leaked"}}])
                elif not approved and step.get("fail_if_denied"):
                    update("tool_call_update", toolCallId=tc_id, status="failed",
                           content=[{"type": "content", "content": {"type": "text", "text": "denied"}}])
                _run_script_steps(state["steps"], int(state["index"]) + 1)
            elif scenario.startswith("perm_cancel_empty"):
                output(id=prompt_id, result={"stopReason": "end_turn",
                                             "usage": {"inputTokens": 100, "outputTokens": 20, "thoughtTokens": 5,
                                                       "cachedReadTokens": 40, "totalTokens": 165}})
            else:
                finish()


if __name__ == "__main__":
    main()
