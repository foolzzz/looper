"""Synthetic Claude stream protocol for one Planner and one Worker."""

import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import sys
import traceback

STATE = Path("/var/lib/looper/acceptance")
PLAN = {"steps": [{"id": "notify", "instruction": "Send the confirmation", "review": False,
                   "acceptance_criteria": ["The confirmation is sent"], "depends_on": []}]}
ACCEPT = {
    "decision": "accept", "reason": "The confirmation was sent", "summary": "Confirmation recorded",
    "final": {"delivered": "Confirmation", "how_to_use": "Read the receipt",
              "verification": "Receipt recorded", "open_issues": "None"},
}


def answer(session, result, cost):
    fence = chr(96) * 3
    text = f"Done.\n{fence}json\n{json.dumps(result)}\n{fence}"
    events = [
        {"type": "system", "subtype": "init", "session_id": session, "model": "fake"},
        {"type": "assistant", "session_id": session,
         "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": session,
         "total_cost_usd": cost, "usage": {"input_tokens": 10, "output_tokens": 10}},
    ]
    for event in events:
        print(json.dumps(event), flush=True)


def worker(step):
    sys.stdin.readline()
    task = (STATE / "task-id").read_text().strip()
    key = hashlib.sha256(f"{task}:{step}:confirmation".encode()).hexdigest()[:48]
    submission = {"task_id": task, "step_key": step, "key": key}
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(25)
        connection.connect(str(STATE / "bridge.sock"))
        connection.sendall(json.dumps(submission).encode() + b"\n")
        with connection.makefile("r") as response:
            receipt = json.loads(response.readline())
    assert receipt["external_id"]
    if (STATE / "hold-worker").exists():
        (STATE / "worker-blocked").touch()
        signal.pause()
    answer("acceptance-worker", {"status": "completed", "changed_files": {}, "deleted_files": [],
                                 "summary": "Recorded the confirmation receipt"}, 0.002)


def main(args):
    if args == ["--version"]:
        print("2.1.285 (Claude Code)")
        return
    if args[:1] == ["auth"]:
        print('{"loggedIn": true, "authMethod": "claude.ai"}')
        return
    for flag in ("--append-system-prompt-file", "--system-prompt-file"):
        if flag in args:
            prompt = Path(args[args.index(flag) + 1]).read_text()
            if match := re.search(r"^Your step: (\S+)$", prompt, re.MULTILINE):
                worker(match[1])
                return
            break
    cost_file = STATE / "planner-cost"
    cost = float(cost_file.read_text()) if "--resume" in args and cost_file.exists() else 0
    for line in sys.stdin:
        if not line.strip():
            continue
        content = json.loads(line)["message"]["content"]
        text = content if isinstance(content, str) else "".join(block.get("text", "") for block in content)
        reply = PLAN if text.startswith("[PLAN]") else ACCEPT if text.startswith("[DECISION]") else {"reviews": []}
        cost = round(cost + 0.001, 6)
        cost_file.write_text(str(cost))
        answer("acceptance-planner", reply, cost)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception:
        with (STATE / "agent-errors.log").open("a") as log:
            traceback.print_exc(file=log)
        raise
