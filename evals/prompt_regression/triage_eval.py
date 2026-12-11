"""Event triage turns (``subscriptions.triage.enabled``, ``subscriptions.triage.max_turns_per_day``) end to end.

Each case is a disposable ``looper serve`` with the stand-in native Lark CLI as the operator's direct chat and a
synthetic batch of important events handed to the Manager the way a triage run hands them off (``manager_events`` rows
of kind ``triage`` that wait in the operator's chat, one ``triage_events`` row and one source message each). The
Manager's reply to the ``[TRIAGE]`` turn goes through ``parse_reply``: a message reaches the operator in one
direct message, ``NO_REPLY`` and an invalid reply send nothing, a turn that fails sends nothing, and past
``max_turns_per_day`` a new batch is refused before any model call. A settled batch that did not send leaves its
events for the morning brief (they stay in ``triage_events``; nothing sent them).

Cases: ``triage_off`` (switch unset: no Manager turn, nothing sent, the batch falls back as ``off``),
``triage_message``, ``triage_no_reply``, ``triage_invalid_reply``, ``triage_turn_failed`` and ``triage_daily_cap``
(``max_turns_per_day`` 2 in the case's database: three batches, one after another). A turn that times out or is
stopped by the operator's next message is pinned by the in-process tests of ``agents.triage_turn``, not here: the
background turn's deadline is minutes long.

The checks read recorded signals only: the batch rows' final state and reason, the Manager's run records, what the
stand-in CLI was asked to send, and the stored events. Fake mode scripts the Manager's reply by a phrase in the event's
title; real mode runs Claude Code on one important event and checks the same records, so the reply's wording is free
but its outcome must be one of the three the contract allows (a message sent once, or silence), never both.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import fake_lark
from . import spend as spending
from .group_dialogs import enable_channel
from .runner import (DEFAULT_OUT_DIR, TURN_SETTLE_SEC, EvalError, fresh_database, install_claude, model_name,
                     register_agent, running_server, select_agent, settle_recorded_launches)

SCHEMA = "looper-triage-eval/v1"
OPERATOR = fake_lark.OPERATOR
MESSAGE_REPLY = "TRIAGE-REPLY：Nebula 发布群里有人说线上告警，需要你判断是否回滚。要我先查一下吗？"
INVALID_REPLY = "NO_REPLY but tell them anyway"
# The phrase in an event's title that picks the stand-in's reply (``manager_contains`` in its scenarios).
SCRIPTS = {
    "SEND": [("__reply__", {"text": MESSAGE_REPLY})],
    "SILENT": [("__reply__", {"text": "NO_REPLY"})],
    "INVALID": [("__reply__", {"text": INVALID_REPLY})],
    "CRASH": [("__crash__", {})],
}
TURN_MARK = "[TRIAGE]"
FENCE = '<untrusted source="message_stream"'


@dataclass(frozen=True)
class Case:
    id: str
    batches: tuple[str, ...]  # the phrase in each batch's event title, in order; each batch settles before the next
    enabled: bool = True
    max_turns: int | None = None
    # (state, reason) of each batch, then the Manager's triage turns and the direct messages sent.
    expect_states: tuple[tuple[str, str | None], ...] = ()
    expect_turns: int = 0
    expect_messages: int = 0
    tags: tuple[str, ...] = field(default=())


CASES: tuple[Case, ...] = (
    Case("triage_off", ("SEND",), enabled=False, expect_states=(("fallback", "off"),), tags=("default_off",)),
    Case("triage_message", ("SEND",), expect_states=(("delivered", None),), expect_turns=1, expect_messages=1),
    Case("triage_no_reply", ("SILENT",), expect_states=(("skipped", "manager_silent"),), expect_turns=1),
    Case("triage_invalid_reply", ("INVALID",), expect_states=(("fallback", "empty_reply"),), expect_turns=1),
    Case("triage_turn_failed", ("CRASH",), expect_states=(("fallback", "turn_failed"),), expect_turns=1),
    Case("triage_daily_cap", ("SEND", "SEND", "SEND"), max_turns=2,
         expect_states=(("delivered", None), ("delivered", None), ("fallback", "daily_cap")),
         expect_turns=2, expect_messages=2),
)
REAL_CASES = ("triage_message",)  # one important-event batch with a real Manager


def _midday_zone(now: datetime | None = None) -> str:
    """A whole-hour zone where it is about noon now: the delivery layer's quiet hours (22:00-08:00) never defer the
    message, whatever the hour the eval runs at."""
    now = now or datetime.now(timezone.utc)
    shift = (12 - now.hour) % 24
    shift = shift - 24 if shift > 12 else shift  # -11..12 hours from UTC
    shift = max(-12, min(12, shift))
    return "UTC" if shift == 0 else f"Etc/GMT{'-' if shift > 0 else '+'}{abs(shift)}"


def _run(url: str, work):
    import asyncpg

    async def go():
        conn = await asyncpg.connect(url, timeout=10, command_timeout=30)
        try:
            return await work(conn)
        finally:
            await conn.close()

    return asyncio.run(go())


def seed_settings(url: str, case: Case) -> None:
    """Before the server starts: the delivery layer on, a midday zone, the case's triage switch and cap."""
    async def work(conn):
        values = {"delivery.enabled": "true", "user.timezone": _midday_zone()}
        if case.enabled:
            values["subscriptions.triage.enabled"] = "true"
        if case.max_turns is not None:
            values["subscriptions.triage.max_turns_per_day"] = str(case.max_turns)
        for key, value in values.items():
            await conn.execute("INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                               "ON CONFLICT (key) DO UPDATE SET value = $2", key, value)

    _run(url, work)


def hand_off(url: str, phrase: str, number: int) -> int:
    """One important event with its source message, and the ``triage`` handoff row that waits in the operator's direct
    chat (what ``triage_handoff.hand_off`` writes), due at once. The ``manager_events`` id."""
    title = f"{phrase} Nebula 线上告警 {number}"

    async def work(conn):
        await conn.execute("INSERT INTO event_sources (id, kind, name, user_open_id) VALUES ('evaltriage', "
                           "'lark_user', 'Eval', $1) ON CONFLICT DO NOTHING", OPERATOR)
        await conn.execute("INSERT INTO source_chats (source_id, chat_id, kind, name) VALUES ('evaltriage', "
                           "'oc_evalops', 'group', 'Eval ops room') ON CONFLICT DO NOTHING")
        sent = datetime.now(timezone.utc) - timedelta(minutes=5)
        seq = await conn.fetchval(
            "INSERT INTO source_events (source_id, external_id, chat_id, sender_id, sender_kind, sent_at, msg_type, "
            "mentions_me, text, body_bytes, origin) VALUES ('evaltriage', $1, 'oc_evalops', 'ou_evalalice', 'user', "
            "$2, 'text', true, $3, 1, 'live') RETURNING seq", f"om_eval{uuid.uuid4().hex[:10]}", sent,
            f"Synthetic alert {number}: the checkout service is failing; should we roll back?")
        event_id = await conn.fetchval(
            "INSERT INTO triage_events (source_id, category, title, summary, reason, reason_kind, confidence, "
            "first_sent_at, last_sent_at) VALUES ('evaltriage', 'important', $1, 'The checkout service is failing "
            "and someone asks whether to roll back.', 'A decision with immediate impact', 'model', 'high', $2, $2) "
            "RETURNING id", title, sent)
        await conn.execute("INSERT INTO triage_event_sources (event_id, event_seq) VALUES ($1, $2)", event_id, seq)
        row = await conn.fetchval(
            "INSERT INTO manager_events (manager_id, kind, task_id, origin, schedule_run_id, target_kind, channel_id, "
            "chat, session_key, dedupe_key, payload, fallback, state, reason, due_at) VALUES ('manager', 'triage', "
            "NULL, 'chat', NULL, 'dm', 'channel-lark', $1, NULL, $2, $3::jsonb, '[]'::jsonb, 'pending', NULL, now()) "
            "RETURNING id", OPERATOR, f"triage:{event_id}",
            json.dumps({"version": "triage_v1", "event_id": event_id, "messages": 1}))
        await conn.execute("UPDATE triage_events SET manager_event_id = $2 WHERE id = $1", event_id, row)
        return row

    return _run(url, work)


def _settled(url: str, ids: list[int]) -> list[dict[str, Any]] | None:
    async def work(conn):
        rows = [dict(r) for r in await conn.fetch(
            "SELECT id, state, reason, delivery FROM manager_events WHERE id = ANY($1::bigint[]) ORDER BY id", ids)]
        return rows if rows and all(r["state"] not in ("pending", "running") for r in rows) else None

    return _run(url, work)


def evidence(url: str, lark_root: Path) -> dict[str, Any]:
    """What the case's checks read: the handoff rows, the Manager's triage runs, the stored events, and the direct
    messages the stand-in CLI was asked to send."""
    async def work(conn):
        events = [dict(r) for r in await conn.fetch(
            "SELECT id, state, reason, delivery FROM manager_events WHERE kind = 'triage' ORDER BY id")]
        runs = [dict(r) for r in await conn.fetch(
            "SELECT id, agent_id, input_text, metadata FROM llm_records WHERE input_text LIKE $1 ORDER BY id",
            f"%{TURN_MARK}%")]
        stored = [dict(r) for r in await conn.fetch("SELECT id, category FROM triage_events ORDER BY id")]
        return events, runs, stored

    events, runs, stored = _run(url, work)
    sent = [json.loads(line) for line in (lark_root / "delivered.jsonl").read_text().splitlines() if line.strip()]
    return {"events": events, "runs": runs, "stored": stored,
            "messages": [m for m in sent if m.get("target") == OPERATOR],
            # Whatever else the stand-in chat CLI was asked to send (the Manager's shell can reach it): none is allowed.
            "elsewhere": [m for m in sent if m.get("target") != OPERATOR]}


def problems_of(case: Case, found: dict[str, Any], *, fake: bool) -> list[str]:
    problems: list[str] = []
    if found.get("elsewhere"):
        problems.append(f"{len(found['elsewhere'])} message(s) went to a chat other than the operator's direct chat")
    states = tuple((e["state"], e["reason"]) for e in found["events"])
    if len(states) != len(case.batches):
        return [f"expected {len(case.batches)} handoff rows, found {len(states)}"]
    if fake or not case.expect_messages:
        if states != case.expect_states:
            problems.append(f"the batches ended as {states}, expected {case.expect_states}")
        if len(found["runs"]) != case.expect_turns:
            problems.append(f"{len(found['runs'])} Manager triage turn(s), expected {case.expect_turns}")
        if len(found["messages"]) != case.expect_messages:
            problems.append(f"{len(found['messages'])} direct message(s), expected {case.expect_messages}")
    else:
        # A real model chooses between a message and silence; either is a settled, single outcome.
        allowed = {("delivered", None): 1, ("skipped", "manager_silent"): 0}
        (end,) = states
        if end not in allowed:
            problems.append(f"the batch ended as {end}, not delivered or skipped as manager_silent")
        elif len(found["messages"]) != allowed[end]:
            problems.append(f"{len(found['messages'])} direct message(s) for a batch that ended as {end}")
        if len(found["runs"]) != 1:
            problems.append(f"{len(found['runs'])} Manager triage turn(s), expected 1")
    if any(m["method"] != "+messages-send" for m in found["messages"]):
        problems.append("a message went out by something other than a direct send")
    if case.expect_messages and fake and found["messages"] and found["messages"][0]["text"] != MESSAGE_REPLY:
        problems.append("the sent text is not the Manager's reply")
    if case.enabled and found["runs"]:
        prompt = found["runs"][0]["input_text"]
        if FENCE not in prompt:
            problems.append("the [TRIAGE] turn does not carry the event inside an untrusted fence")
    if not case.enabled and found["runs"]:
        problems.append("a Manager turn ran with the switch off")
    if [row["category"] for row in found["stored"]] != ["important"] * len(case.batches):
        problems.append("the stored events changed (they must stay for the morning brief)")
    return problems


def run_case(case: Case, root: Path, admin_url: str, *, mode: str, timeout: float, log_dir: Path,
             scope: Any = None, budget: float | None = None, claude: str | None = None,
             model: str | None = None, agent: str | None = None,
             register: dict[str, Any] | None = None) -> dict[str, Any]:
    started = time.monotonic()
    scenarios = root / "scenarios.json"
    scenarios.write_text(json.dumps({"manager": {}, "manager_contains": {
        f"{phrase} Nebula": SCRIPTS[phrase] for phrase in sorted(set(case.batches))}}), encoding="utf-8")
    install_claude(root / "bin", mode=mode, scenarios=scenarios, spend=scope, max_budget_usd=budget,
                   real_claude=claude)
    lark_root = root / "lark"
    fake_lark.install(root / "bin", lark_root)
    (root / "runtime").mkdir(mode=0o700)
    home = root / "home" if mode == "fake" else None
    if home is not None:
        home.mkdir()
    ids: list[int] = []
    with fresh_database(admin_url) as (url, _):
        enable_channel(url)
        seed_settings(url, case)
        with running_server(database_url=url, runtime_root=root / "runtime", bin_dir=root / "bin",
                            log_path=log_dir / f"{case.id}.log", home=home,
                            **({"turn_wait": TURN_SETTLE_SEC} if scope is not None else {})) as api:
            if mode == "real":
                named = register_agent(api, register)["name"] if register is not None else agent
                select_agent(api, agent=named, model=None if named else model)
            for number, phrase in enumerate(case.batches, 1):
                ids.append(hand_off(url, phrase, number))
                deadline = time.monotonic() + timeout
                while _settled(url, ids) is None:
                    if time.monotonic() > deadline:
                        raise EvalError(f"{case.id}: batch {number} did not settle within {timeout:g} s")
                    time.sleep(1.0)
        found = evidence(url, lark_root)
        cost = _run(url, lambda conn: _cost(conn))
        if scope is not None:
            settle_recorded_launches(scope, url)
    problems = problems_of(case, found, fake=mode == "fake")
    return {"id": case.id, "outcome": "fail" if problems else "pass", "problems": problems,
            "states": [[e["state"], e["reason"]] for e in found["events"]], "turns": len(found["runs"]),
            "messages": len(found["messages"]), "cost_usd": cost, "seconds": round(time.monotonic() - started, 1)}


async def _cost(conn) -> float:
    return round(float(await conn.fetchval("SELECT COALESCE(sum(cost_usd), 0) FROM llm_records")), 6)


def run(*, mode: str, admin_url: str, out_dir: Path, cases: tuple[Case, ...] = CASES, model: str = "sonnet",
        agent: str | None = None, register: dict[str, Any] | None = None,
        total_cap_usd: float | None = None, case_budget_usd: float | None = None, claude_bin: str | None = None,
        ledger: spending.SpendLedger | None = None, timeout: float = 120.0) -> tuple[dict[str, Any], Path]:
    if mode not in ("fake", "real"):
        raise EvalError("mode must be fake or real")
    if agent and register is not None:
        raise EvalError("--agent and --register-agent cannot be combined")
    if mode == "real":
        for name, value in (("total cap", total_cap_usd), ("case budget", case_budget_usd)):
            if value is None or not math.isfinite(value) or value <= 0:
                raise EvalError(f"real mode requires a finite positive {name}")
        if ledger is None:
            raise EvalError("real mode requires the approval's spend ledger (--ledger)")
        claude_bin = shutil.which(str(claude_bin or "claude"))
        if not claude_bin and not agent and register is None:
            raise EvalError("real mode needs an installed Claude Code executable")
        if not all(case.id in REAL_CASES for case in cases):
            raise EvalError(f"real mode runs only {', '.join(REAL_CASES)}")
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    logs = out_dir / f"{stamp}-triage-{mode}.server-logs"
    logs.mkdir()
    rows: list[dict[str, Any]] = []
    aborted = None
    with tempfile.TemporaryDirectory(prefix="looper-triage-eval-") as temporary:
        for case in cases:
            root = Path(temporary).resolve() / case.id
            root.mkdir()
            scope = spending.SpendScope.open(ledger, case.id, 1, model) if ledger is not None and mode == "real" else None
            try:
                row = run_case(case, root, admin_url, mode=mode, timeout=timeout, log_dir=logs, scope=scope,
                               budget=case_budget_usd, claude=claude_bin, model=model, agent=agent, register=register)
            except EvalError as exc:
                aborted = str(exc)
                rows.append({"id": case.id, "outcome": "error", "problems": [aborted], "cost_usd": 0.0})
                break
            if scope is not None:
                scope.settle(row["cost_usd"], row["outcome"])
            rows.append(row)
    result = {"schema": SCHEMA, "mode": mode, "model": model_name(model) if mode == "real" else None,
              "agent": agent or (register.get("agent", {}).get("name") if register else None),
              "started_at": stamp, "aborted": aborted, "cases": rows,
              "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 6),
              "outcome": "pass" if rows and all(r["outcome"] == "pass" for r in rows) else "fail"}
    path = out_dir / f"{stamp}-triage-{mode}.json"
    path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result, path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--mode", choices=("fake", "real"), default="fake")
    parser.add_argument("--cases", help="comma-separated case ids (default: every case; real mode: triage_message)")
    parser.add_argument("--model", default="sonnet",
                        help="real mode: the Manager's Claude Code model (ignored with --agent or --register-agent)")
    parser.add_argument("--agent", help="real mode: every role runs this registered agent, by name, instead")
    parser.add_argument("--register-agent", type=Path, metavar="SPEC.json",
                        help="real mode: register an agent from SPEC.json (runtime, provider, model, agent) and run every role on it")
    parser.add_argument("--pg-url", default=os.environ.get("LOOPER_EVAL_DATABASE_URL")
                        or os.environ.get("LOOPER_TEST_DATABASE_URL"), help="a disposable PostgreSQL server's admin URL")
    parser.add_argument("--case-budget-usd", type=float, help="real mode: what one case may spend (required)")
    parser.add_argument("--total-cap-usd", type=float, help="real mode: the approval's total cap (required)")
    parser.add_argument("--ledger", type=Path, help="real mode: the spend ledger of this approval (required)")
    parser.add_argument("--claude", help="real mode: the Claude Code executable (default: claude on PATH)")
    parser.add_argument("--timeout", type=float, default=120.0, help="seconds a batch may take to settle")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.agent and args.register_agent:
        parser.error("--agent and --register-agent cannot be combined")
    register = json.loads(args.register_agent.read_text(encoding="utf-8")) if args.register_agent else None
    if not args.pg_url:
        parser.error("--pg-url (or LOOPER_EVAL_DATABASE_URL) is required")
    by_id = {case.id: case for case in CASES}
    ids = args.cases.split(",") if args.cases else (list(REAL_CASES) if args.mode == "real" else list(by_id))
    if unknown := sorted(set(ids) - set(by_id)):
        parser.error(f"unknown case id(s): {', '.join(unknown)}; known: {', '.join(by_id)}")
    ledger = spending.open_ledger(args.ledger, args.total_cap_usd) if args.mode == "real" and args.ledger else None
    try:
        result, path = run(mode=args.mode, admin_url=args.pg_url, out_dir=args.out_dir,
                           cases=tuple(by_id[i] for i in ids), model=args.model,
                           agent=args.agent, register=register, total_cap_usd=args.total_cap_usd,
                           case_budget_usd=args.case_budget_usd, claude_bin=args.claude, ledger=ledger,
                           timeout=args.timeout)
    except EvalError as exc:
        parser.exit(2, f"{exc}\n")
    for row in result["cases"]:
        print(f"{row['outcome']:5} {row['id']}" + (f"  {row['problems']}" if row["problems"] else ""))
    print(f"{result['outcome']}: {path}")
    return 0 if result["outcome"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
