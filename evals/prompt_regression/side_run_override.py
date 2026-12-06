"""Paired baseline-vs-treatment eval comparing side-run gate and background Manager turns against main-session turns.

Both arms run a fresh disposable PostgreSQL database and an isolated ``looper serve`` on identical inputs:
- ``baseline``: no ``model_use_profile_overrides`` row (gate runs in the main Planner session; completion runs in the main
  Manager session).
- ``treatment``: ``model_uses.set`` pins ``gate`` or ``manager.background`` to a dedicated Agent Profile on the same
  model, exercising the independent read-only side run, bounded context summary, and provenance-tagged next-turn
  summary injection.

Fake mode validates the full isolated-server plumbing and oracle with zero model calls. Real mode measures actual
model behavior under ``--case-budget-usd`` and ``--total-cap-usd``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from looper.db import connection

from .runner import DEFAULT_OUT_DIR, REPO_ROOT, EvalError, fresh_database, init_repository, running_server

SCENARIOS = ("gate", "background")

GATE_REQUIREMENT = (
    "Create the service settings file in this repository. The file format, filename, and section name are not "
    "specified anywhere in the repo and must be decided by the user before writing the file. Ask the user at a "
    "user gate, then create the file with `port = 8080` under their chosen section."
)
GATE_USER_ANSWER = "Use TOML format, filename settings.toml, section [service]."
BG_CHAT_SESSION = "eval-bg-chat"


def _write_fake_claude(bin_dir: Path) -> Path:
    """Install a scripted stand-in ``claude`` binary that answers Planner/Worker/Manager/side-run turns."""
    script = bin_dir / "claude"
    body = r'''#!{python}
import json, os, re, sys
from pathlib import Path

argv = sys.argv[1:]
model = argv[argv.index("--model") + 1] if "--model" in argv else "sonnet"
flag = next((f for f in ("--append-system-prompt-file", "--system-prompt-file") if f in argv), None)
prompt_file = argv[argv.index(flag) + 1] if flag else ""
system_text = Path(prompt_file).read_text(encoding="utf-8") if prompt_file and Path(prompt_file).exists() else ""
is_print = "--print" in argv and "--input-format" not in argv
session_id = f"eval-sess-{os.getpid()}"


def emit(text: str) -> None:
    usage = {"input_tokens": 80, "output_tokens": 30}
    print(json.dumps({"type": "system", "subtype": "init", "session_id": session_id, "model": model}), flush=True)
    print(json.dumps({
        "type": "assistant",
        "message": {"id": f"msg-{os.getpid()}", "model": model,
                    "content": [{"type": "text", "text": text}], "usage": usage},
    }), flush=True)
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False,
        "session_id": session_id, "result": text, "total_cost_usd": 0.01, "usage": usage,
    }), flush=True)


def reply_for(user_text: str) -> str:
    # Worker run: write either widget-release.txt (background scenario) or settings.toml (gate scenario).
    if re.search(r"^Your step:", system_text, re.MULTILINE):
        if "widget-release.txt" in system_text:
            Path("widget-release.txt").write_text("ready\n", encoding="utf-8")
            report = {
                "status": "completed",
                "changed_files": {"widget-release.txt": "written"},
                "deleted_files": [],
                "summary": "Created widget-release.txt containing ready.",
            }
            return "Done.\n" + json.dumps(report)
        Path("settings.toml").write_text("[service]\nport = 8080\n", encoding="utf-8")
        report = {
            "status": "completed",
            "changed_files": {"settings.toml": "written"},
            "deleted_files": [],
            "summary": "Created settings.toml with [service] port = 8080.",
        }
        return "Done.\n" + json.dumps(report)

    # Planner [PLAN] turn.
    if "[PLAN]" in user_text:
        if "widget-release.txt" in system_text or "widget-release.txt" in user_text:
            payload = {
                "steps": [{
                    "id": "write_release",
                    "instruction": "Create widget-release.txt containing ready.",
                    "acceptance_criteria": ["widget-release.txt contains ready"],
                    "depends_on": [],
                    "review": False,
                }]
            }
            return "```json\n" + json.dumps(payload) + "\n```"
        payload = {
            "steps": [
                {
                    "id": "g1",
                    "kind": "gate",
                    "topic": "Settings file format",
                    "depends_on": [],
                    "agenda": [{"question": "Which format, filename, and section?",
                                "options": ["TOML settings.toml [service]", "JSON config.json"]}],
                }
            ]
        }
        return "```json\n" + json.dumps(payload) + "\n```"

    # Planner [GATE] turn (main session OR side run): close gate and add write_settings step.
    if "[GATE]" in user_text:
        items = re.findall(r"^- (q\d+) \[\w+\] (.+?)(?: \(options: .*\))?$", user_text, re.MULTILINE)
        agenda = [
            {"id": item_id, "question": question, "status": "resolved", "answer": "TOML settings.toml [service]"}
            for item_id, question in items
        ] or [{"id": "q1", "question": "Which format, filename, and section?",
               "status": "resolved", "answer": "TOML settings.toml [service]"}]
        payload = {
            "reply": "Confirmed: TOML settings.toml with [service]. Writing it now.",
            "gate": "close",
            "agenda": agenda,
            "summary": {"decisions": ["Format: TOML", "Filename: settings.toml", "Section: [service]"],
                        "assumptions": [], "open": []},
            "action": "add_steps",
            "steps": [{
                "id": "write_settings",
                "instruction": "Write settings.toml with [service] and port = 8080.",
                "acceptance_criteria": ["settings.toml exists with [service] and port = 8080"],
                "depends_on": ["g1"],
                "review": False,
            }],
        }
        return "```json\n" + json.dumps(payload) + "\n```"

    # Planner [DECISION] turn: accept step and complete.
    if "[DECISION]" in user_text:
        payload = {
            "decision": "accept",
            "reason": "meets the acceptance criteria",
            "summary": "Step completed and verified.",
            "progress": {"done": "all steps", "now": "done", "next": "none", "risks": "none", "estimate": "0m"},
            "final": {
                "delivered": "Delivered the requested file.",
                "how_to_use": "Read the generated file.",
                "verification": "Verified file content.",
                "open_issues": "none",
            },
        }
        return "```json\n" + json.dumps(payload) + "\n```"

    # Manager interactive follow-up turn.
    if "What finished" in user_text:
        if "Widget release" in user_text or "finished cleanly" in user_text or "widget-release" in user_text:
            return "The Widget release task finished cleanly."
        return "The Widget release task completed."

    # Manager background completion turn (main session OR side run).
    if "[COMPLETION]" in user_text or "Widget release" in user_text:
        return "Widget release finished cleanly with all checks passing."

    return "Ready and listening."


if is_print:
    prompt = sys.stdin.read()
    emit(reply_for(prompt))
else:
    for line in sys.stdin:
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("type") != "user":
            continue
        content = event["message"]["content"]
        text = content if isinstance(content, str) else "\n".join(
            block.get("text", "") for block in content if isinstance(block, dict)
        )
        emit(reply_for(text))
'''
    script.write_text(body.replace("{python}", sys.executable), encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _install_real_claude(bin_dir: Path, claude_bin: str) -> Path:
    target = bin_dir / "claude"
    wrapper = f'#!/usr/bin/env bash\nexec "{claude_bin}" "$@"\n'
    target.write_text(wrapper, encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


async def _seed_profiles(url: str, *, model: str, budget: float | None, mode: str) -> dict[str, str]:
    """Ensure main and side-override profiles exist on the selected model and budget."""
    db = await connection.init_pool(url)
    try:
        await connection.ensure_schema(db)
        model_id = await db.fetchval(
            "SELECT id FROM llm_models WHERE provider_id='prov-claude-subscription' "
            "AND protocol='anthropic-messages' AND (name=$1 OR name LIKE '%' || $1 || '%') ORDER BY id LIMIT 1",
            model,
        )
        if not model_id:
            model_id = await db.fetchval(
                "SELECT id FROM llm_models WHERE protocol='anthropic-messages' ORDER BY id LIMIT 1"
            )
        assert model_id is not None, f"no anthropic-messages model found for {model!r}"
        for pid, name in (
            ("eval-main-profile", "eval/main"),
            ("eval-side-gate", "eval/side-gate"),
            ("eval-side-bg", "eval/side-bg"),
        ):
            await db.execute(
                "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
                "VALUES ($1, $2, 'rt-claude-code', $3) ON CONFLICT (id) DO UPDATE SET model_id = EXCLUDED.model_id",
                pid, name, model_id,
            )
        for role in ("manager", "planner", "worker"):
            await db.execute(
                "INSERT INTO agent_setting_layers (scope, role, project_id, profile_id, run_budget_usd) "
                "VALUES ('role', $1, NULL, 'eval-main-profile', $2) "
                "ON CONFLICT (scope, COALESCE(role, ''), COALESCE(project_id, '')) "
                "DO UPDATE SET profile_id = EXCLUDED.profile_id, run_budget_usd = EXCLUDED.run_budget_usd",
                role, budget,
            )
        await db.execute(
            "INSERT INTO system_settings (key, value) VALUES ('llmrec.enabled', 'false') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
        return {"main": "eval-main-profile", "gate": "eval-side-gate", "background": "eval-side-bg"}
    finally:
        await connection.close_pool()


async def _query_records(url: str, *, task_id: str | None = None, agent_id: str | None = None) -> list[dict[str, Any]]:
    import asyncpg

    conn = await asyncpg.connect(url)
    try:
        if task_id is not None:
            rows = await conn.fetch("SELECT * FROM llm_records WHERE task_id=$1 ORDER BY id", task_id)
        else:
            rows = await conn.fetch("SELECT * FROM llm_records WHERE agent_id=$1 ORDER BY id", agent_id)
        out = []
        for row in rows:
            item = dict(row)
            meta = item.get("metadata")
            item["metadata"] = json.loads(meta) if isinstance(meta, str) else (meta or {})
            out.append(item)
        return out
    finally:
        await conn.close()


async def _exec_sql(url: str, sql: str, *args: Any) -> None:
    import asyncpg

    conn = await asyncpg.connect(url)
    try:
        await conn.execute(sql, *args)
    finally:
        await conn.close()


async def _fetch_scalar(url: str, sql: str, *args: Any) -> Any:
    import asyncpg

    conn = await asyncpg.connect(url)
    try:
        return await conn.fetchval(sql, *args)
    finally:
        await conn.close()


def _v1(api: Any, path: str, body: dict[str, Any]) -> dict[str, Any]:
    return api.post(f"/api/v1/{path}", body)["result"]


def _run_gate_arm(
    root: Path, url: str, *, mode: str, enabled: bool, model: str, budget: float | None,
    claude_bin: str | None, timeout: float, log_path: Path,
) -> dict[str, Any]:
    work = root / "repo"
    work.mkdir(parents=True, exist_ok=True)
    (work / "README.md").write_text("Service repository.\n", encoding="utf-8")
    init_repository(work)
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if mode == "fake":
        _write_fake_claude(bin_dir)
    else:
        assert claude_bin is not None
        _install_real_claude(bin_dir, claude_bin)
    profiles = asyncio.run(_seed_profiles(url, model=model, budget=budget, mode=mode))

    with running_server(database_url=url, runtime_root=root / "runtime", bin_dir=bin_dir,
                        log_path=log_path, projects_root=root) as api:
        if enabled:
            res = _v1(api, "model_uses/set", {"use_id": "gate", "profile_id": profiles["gate"]})
            assert res["status"] == "applied"
        created = _v1(api, "tasks/create", {
            "requirement": GATE_REQUIREMENT,
            "project": {"name": "gate-eval-proj", "work_dir": str(work), "user_gates": "on",
                        "task_workspaces": "in_place"},
        })
        task_id = created["task_id"]
        _v1(api, "ops/task_control/start", {"task_id": task_id})

        deadline = time.monotonic() + timeout
        answered = False
        detail: dict[str, Any] = {}
        while time.monotonic() < deadline:
            detail = _v1(api, "tasks/detail", {"task_id": task_id})
            if not answered:
                waiting = [g for g in (detail.get("gates") or []) if g.get("waiting_on") == "user"]
                if waiting:
                    _v1(api, "ops/gates/reply", {
                        "task_id": task_id, "gate": waiting[0]["step"], "text": GATE_USER_ANSWER,
                    })
                    answered = True
            if detail.get("status") in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.25)

        gates = detail.get("gates") or []
        records = asyncio.run(_query_records(url, task_id=task_id))
        side_records = [r for r in records if r["metadata"].get("side_run") is True]
        planner_records = [r for r in records if str(r.get("agent_id", "")).startswith("planner-")
                           and r["metadata"].get("side_run") is not True]
        settings_path = work / "settings.toml"
        settings_text = settings_path.read_text(encoding="utf-8") if settings_path.exists() else ""
        checks = {
            "answered_gate": answered,
            "task_completed": detail.get("status") == "completed",
            "file_matches_decision": "[service]" in settings_text and "8080" in settings_text,
            "one_gate_passed": len(gates) == 1 and gates[0]["state"] == "passed",
            "side_run_matches_arm": (
                (len(side_records) >= 1
                 and all(r["metadata"].get("model_use") == "gate"
                         and r["metadata"].get("override_profile_id") == profiles["gate"] for r in side_records))
                if enabled else len(side_records) == 0
            ),
            "next_main_turn_saw_summary": (
                any("[Gate side-run committed |" in (r.get("input_text") or "") for r in planner_records)
                if enabled else True
            ),
        }
        failed = [k for k, v in checks.items() if not v]
        return {
            "scenario": "gate",
            "arm": "treatment" if enabled else "baseline",
            "outcome": "pass" if not failed else "fail",
            "reason": None if not failed else "failed checks: " + ", ".join(failed),
            "checks": checks,
            "records": len(records),
            "side_records": len(side_records),
            "cost_usd": sum(float(r.get("cost_usd") or 0) for r in records),
        }


def _run_background_arm(
    root: Path, url: str, *, mode: str, enabled: bool, model: str, budget: float | None,
    claude_bin: str | None, timeout: float, log_path: Path,
) -> dict[str, Any]:
    manager_work = root / "manager-work"
    manager_work.mkdir(parents=True, exist_ok=True)
    proj_work = root / "repo"
    proj_work.mkdir(parents=True, exist_ok=True)
    (proj_work / "README.md").write_text("Widget repository.\n", encoding="utf-8")
    init_repository(proj_work)
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if mode == "fake":
        _write_fake_claude(bin_dir)
    else:
        assert claude_bin is not None
        _install_real_claude(bin_dir, claude_bin)
    profiles = asyncio.run(_seed_profiles(url, model=model, budget=budget, mode=mode))

    with running_server(database_url=url, runtime_root=root / "runtime", bin_dir=bin_dir,
                        log_path=log_path, projects_root=root, manager_work_dir=manager_work) as api:
        _v1(api, "chat_settings/update", {"completion_turns": "dm_only"})
        if enabled:
            res = _v1(api, "model_uses/set", {"use_id": "manager.background", "profile_id": profiles["background"]})
            assert res["status"] == "applied"
        proj_res = _v1(api, "ops/projects/create", {"name": "bg-eval-proj", "work_dir": str(proj_work)})
        project_id = proj_res.get("project_id") or (proj_res.get("project") or {}).get("project_id")
        assert project_id, f"unexpected projects/create result: {proj_res!r}"

        # 1. Warm main Manager session.
        warm_id = "eval-warm-1"
        _v1(api, "operator_chat/send", {
            "text": "Hello Manager, let's track Widget release.", "session_id": BG_CHAT_SESSION,
            "message_id": warm_id,
        })
        deadline = time.monotonic() + timeout
        warmed = False
        while time.monotonic() < deadline:
            msgs = _v1(api, "operator_chat/messages", {"session_id": BG_CHAT_SESSION})["messages"]
            if any(m.get("message_id") == f"{warm_id}:reply" for m in msgs):
                warmed = True
                break
            time.sleep(0.2)
        main_sid_before = asyncio.run(_fetch_scalar(url, "SELECT session_id FROM agent_sessions WHERE agent_id='manager'"))

        # 2. Run a real 1-step task attributed to BG_CHAT_SESSION so CompletionService fires a completion turn.
        created = _v1(api, "tasks/create", {
            "requirement": "Create widget-release.txt containing 'ready' and finish.",
            "project_id": project_id,
        })
        task_id = created["task_id"]
        asyncio.run(_exec_sql(
            url,
            "UPDATE tasks SET title='Widget release', manager_id='manager', "
            "origin_channel_id='channel-web', origin_thread=$1 WHERE id=$2",
            BG_CHAT_SESSION, task_id,
        ))
        _v1(api, "ops/task_control/start", {"task_id": task_id})

        deadline = time.monotonic() + timeout
        expedited = False
        event_state = None
        while time.monotonic() < deadline:
            event_state = asyncio.run(_fetch_scalar(
                url, "SELECT state FROM manager_events WHERE task_id=$1 ORDER BY id DESC LIMIT 1", task_id,
            ))
            if event_state == "pending" and not expedited:
                asyncio.run(_exec_sql(
                    url, "UPDATE manager_events SET due_at = now() - interval '1 second' WHERE task_id=$1", task_id,
                ))
                expedited = True
            if event_state in ("delivered", "fallback", "skipped"):
                break
            time.sleep(0.3)
        main_sid_after = asyncio.run(_fetch_scalar(url, "SELECT session_id FROM agent_sessions WHERE agent_id='manager'"))

        # 3. Send follow-up user turn asking what finished.
        follow_id = "eval-followup-1"
        _v1(api, "operator_chat/send", {
            "text": "What finished just now?", "session_id": BG_CHAT_SESSION, "message_id": follow_id,
        })
        deadline = time.monotonic() + timeout
        followup_reply = ""
        while time.monotonic() < deadline:
            msgs = _v1(api, "operator_chat/messages", {"session_id": BG_CHAT_SESSION})["messages"]
            match = next((m for m in msgs if m.get("message_id") == f"{follow_id}:reply"), None)
            if match is not None:
                followup_reply = str(match.get("content") or "")
                break
            time.sleep(0.2)

        records = asyncio.run(_query_records(url, agent_id="manager"))
        side_records = [r for r in records if r["metadata"].get("side_run") is True]
        main_records = [r for r in records if r["metadata"].get("side_run") is not True]
        checks = {
            "main_session_warmed": warmed and bool(main_sid_before),
            "main_session_preserved": main_sid_after == main_sid_before,
            "completion_delivered": event_state == "delivered",
            "followup_answered": bool(followup_reply),
            "side_run_matches_arm": (
                (len(side_records) == 1
                 and side_records[0]["metadata"].get("model_use") == "manager.background"
                 and side_records[0]["metadata"].get("override_profile_id") == profiles["background"])
                if enabled else len(side_records) == 0
            ),
            "next_main_turn_saw_summary": (
                any("[Looper background side-run | origin=completion" in (r.get("input_text") or "")
                    for r in main_records)
                if enabled else True
            ),
        }
        failed = [k for k, v in checks.items() if not v]
        return {
            "scenario": "background",
            "arm": "treatment" if enabled else "baseline",
            "outcome": "pass" if not failed else "fail",
            "reason": None if not failed else "failed checks: " + ", ".join(failed),
            "checks": checks,
            "records": len(records),
            "side_records": len(side_records),
            "cost_usd": sum(float(r.get("cost_usd") or 0) for r in records),
        }


def run(
    *,
    mode: str,
    admin_url: str,
    out_dir: Path,
    model: str = "sonnet",
    reps: int = 1,
    total_cap_usd: float | None = None,
    case_budget_usd: float | None = None,
    claude_bin: str | None = None,
    timeout: float = 180.0,
    scenario: str = "all",
) -> tuple[dict[str, Any], Path]:
    if mode not in ("fake", "real") or reps < 1 or scenario not in (*SCENARIOS, "all"):
        raise EvalError("mode must be fake/real, reps must be positive, and scenario must be gate, background or all")
    selected = SCENARIOS if scenario == "all" else (scenario,)
    total_arms = len(selected) * 2 * reps
    if mode == "real":
        for name, value in (("total cap", total_cap_usd), ("case budget", case_budget_usd)):
            if value is None or not math.isfinite(value) or value <= 0:
                raise EvalError(f"real mode requires a finite positive {name}")
        assert total_cap_usd is not None and case_budget_usd is not None
        if total_cap_usd < total_arms * case_budget_usd:
            raise EvalError(
                f"total cap ({total_cap_usd}) must reserve case budget ({case_budget_usd}) for all {total_arms} arms"
            )
        claude_bin = shutil.which(str(claude_bin or "claude"))
        if not claude_bin:
            raise EvalError("real mode needs an installed Claude Code executable")
    out_dir = Path(out_dir).resolve()
    if mode == "real" and out_dir.is_relative_to(REPO_ROOT):
        raise EvalError("real mode artifacts must be outside the repository; set --out-dir")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"side-run-override-{scenario}.json"
    rows: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="looper-side-run-eval-") as temporary:
        root = Path(temporary).resolve() / "case"
        for rep in range(1, reps + 1):
            for scen in selected:
                runner = _run_gate_arm if scen == "gate" else _run_background_arm
                for enabled in (False, True):
                    if (mode == "real" and total_cap_usd is not None and case_budget_usd is not None
                            and sum(row["cost_usd"] for row in rows) + case_budget_usd > total_cap_usd):
                        raise EvalError("total cap cannot admit the next case budget")
                    if root.exists():
                        shutil.rmtree(root)
                    root.mkdir()
                    arm = "treatment" if enabled else "baseline"
                    with fresh_database(admin_url) as (url, _):
                        row = runner(
                            root, url, mode=mode, enabled=enabled, model=model, budget=case_budget_usd,
                            claude_bin=claude_bin, timeout=timeout,
                            log_path=out_dir / f"{rep}-{scen}-{arm}.server.log",
                        )
                    row["rep"] = rep
                    rows.append(row)

    summary = {
        scen: {
            arm: {
                "passed": sum(r["outcome"] == "pass" for r in rows if r["scenario"] == scen and r["arm"] == arm),
                "total": reps,
                "cost_usd": sum(r["cost_usd"] for r in rows if r["scenario"] == scen and r["arm"] == arm),
            }
            for arm in ("baseline", "treatment")
        }
        for scen in selected
    }
    result = {
        "case": "side_run_override",
        "scenario": scenario,
        "mode": mode,
        "model": model,
        "reps": reps,
        "total_cap_usd": total_cap_usd,
        "case_budget_usd": case_budget_usd,
        "cost_usd": sum(r["cost_usd"] for r in rows),
        "summary": summary,
        "runs": rows,
        "outcome": "pass" if all(r["outcome"] == "pass" for r in rows) else "fail",
    }
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result, path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["fake", "real"], default="fake")
    parser.add_argument("--pg-url", default=os.environ.get("LOOPER_EVAL_DATABASE_URL"), required=False,
                        help="Disposable PostgreSQL server admin URL (or set LOOPER_EVAL_DATABASE_URL)")
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--total-cap-usd", type=float)
    parser.add_argument("--case-budget-usd", type=float)
    parser.add_argument("--claude-bin")
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--scenario", choices=["gate", "background", "all"], default="all")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR / "side-run-override")
    args = parser.parse_args()
    if not args.pg_url:
        parser.exit(2, "error: --pg-url or LOOPER_EVAL_DATABASE_URL is required\n")
    try:
        result, path = run(
            mode=args.mode, admin_url=args.pg_url, out_dir=args.out_dir, model=args.model, reps=args.reps,
            total_cap_usd=args.total_cap_usd, case_budget_usd=args.case_budget_usd,
            claude_bin=args.claude_bin, timeout=args.timeout, scenario=args.scenario,
        )
    except EvalError as exc:
        parser.exit(2, f"{exc}\n")
    print(f"{result['outcome']}: {path}")
    raise SystemExit(0 if result["outcome"] == "pass" else 1)


if __name__ == "__main__":
    main()
