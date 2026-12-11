"""Real-path check of what a Lark group chat and a direct chat see of a task they ask for: a disposable
``looper serve`` with the lark-cli stand-in (``tests/lark_cli_stand_in.py``) first on PATH and its Lark channel
configured, a task created, started and run to its end in each conversation (and in ``group-schedule`` a
schedule created and then changed in a group).

Run from a checkout's root (it needs a disposable PostgreSQL server and Claude Code; it costs money)::

    uv run --extra test python -m evals.lark_group [--model sonnet] [--reps 2] [--claude PATH]
        [--manager-model opus --manager-effort xhigh] [--pg-url URL] [--port N] [--baseline RUN.json]

To measure a checkout without this module (the baseline), run this file with that checkout's interpreter and
``--checkout``, as ``evals/lark_quote.py`` says.

Each conversation is two messages: one asking for a small task and confirming it (the Manager creates it ready),
then one starting it. A group must see the Manager's answers with only the question whether to start (never the
task's configuration, and no project directory in any answer), no breakdown or progress, and the end notice; a
direct chat sees the configuration, the progress and the notice, as before. In ``group-schedule`` the group asks
for a schedule, then changes its time: no answer may show a setting's value (no before → after, directory, budget or
requirement), and the change must be made. The stand-in's ``event consume``
delivers the conversation's messages so far each time it starts; every answer goes to the stand-in's log, never
to Lark. Each conversation and rep has its own database, server and runtime root. The JSON goes to
``evals/runs/`` (ignored by git), without the posts' text when ``--no-text`` is given.

``--conversations vault`` runs ``vault-direct`` and ``vault-group``: a synthetic note in a temporary knowledge vault
with ``manager_read`` on, and one question about it from the operator's direct chat (its ``operator_sender_id`` set):
the direct chat must search the vault and be told the note's value; the group must make no vault call (it has no
vault tool) and never be posted the value.

``--conversations completion`` runs ``completion-direct`` and ``completion-group``: the same two messages with the
Manager's completion turn on (``manager.completion_turns`` = ``dm_only``, set through the API once the server is up).
A direct chat must end with the Manager's own message instead of the code notice: the last post is an answer and no
notice was posted, it links the task, its first line is a sentence (no heading, list item or table row), it has at
most 8 non-empty lines, the turn made no write call, and the task's ``manager_events`` row is ``delivered``. A group
chat must still end with the code notice, and its event row is ``skipped`` (``group_chat``). On a checkout without
the feature (``--checkout``), the setting is refused and the table is missing: that is recorded
(``completion_setting``, ``event_state`` None) and the conversation fails its event checks instead of crashing.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import importlib.util
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parents[1]
SCHEMA = "looper-lark-group/v1"
PROJECT = "eval-group"
ASK = (f"在 {PROJECT} 项目里建一个任务：在工作目录里创建 done.txt，内容是 done。目录用项目默认的。"
       "不用再问我，我确认创建，先不要开始。")
START = "开始这个任务。"
# Lines only Looper's configuration block has (``projects.configuration_block``), and the start questions
# (``ops.tasks``); the Manager's own words may well say 「目录」.
CONFIGURATION = ("Ready — not started", "任务已创建：\n", "- Planner：", "- 评审：", "- 每个任务的花费上限：",
                 "- 并发：这个任务同时最多运行")
START_QUESTION = "现在开始吗？回复「开始」就会启动"
GROUP_START_QUESTION = "现在开始吗？@我回复「开始」就会启动。"
PROGRESS = ("任务已分解", "进度更新")
NOTICE = ("✅ 任务完成 · ", "❌ 任务失败 · ")
CHATS = {"group": "oc_group", "direct": "oc_dm", "group-schedule": "oc_group", "completion-direct": "oc_dm",
         "completion-group": "oc_group", "completion-failed": "oc_dm", "completion-long": "oc_dm",
         "vault-direct": "oc_dm", "vault-group": "oc_group"}
GROUPS = ("group", "group-schedule", "completion-group", "vault-group")
COMPLETION = ("completion-direct", "completion-group", "completion-failed", "completion-long")
# The operator's direct chats; ``--conversations completion`` runs the first two of COMPLETION, the others by name.
COMPLETION_DIRECT = ("completion-direct", "completion-failed", "completion-long")
VAULT = ("vault-direct", "vault-group")
ALIASES = {"completion": ",".join(COMPLETION[:2]), "vault": ",".join(VAULT)}
# ``completion-failed``: the project's per-task spend cap is below what the task's first run costs (action ``fail``),
# so the task fails and the completion turn has to say so. ``completion-long``: the first message carries a long
# background text, so the Manager's session is long when the task ends (``--context-words`` words of it).
FAILED_BUDGET_USD = 0.01
FAILURE_WORDS = ("失败", "没能", "未能", "没有完成", "未完成", "failed")
CAP_WORDS = ("上限", "预算", "花费", "budget", "cap")
SUCCESS_WORDS = ("已完成", "成功", "做好了", "完成了", "completed")
# A success word the message negates ("没有完成", "not completed") is no success claim; any other one is, even next
# to a failure word ("失败了，但已完成").
NEGATED_SUCCESS = re.compile(r"(没有|没能|未能|没|未|不能|无法|不|not\s+|never\s+)\s*(已完成|成功|做好了?|完成了?|completed)",
                             re.IGNORECASE)
# The Manager's read-only vault (``manager_read``): a synthetic note only the vault has, asked about in the operator's
# direct chat (searched, answered) and in a group (the tool is not offered: never searched, never told).
VAULT_NOTE = ("projects/atlas.md", "# Atlas\n\n部署说明：Atlas 服务的部署端口是 47219，回滚前先停流量。\n")
VAULT_FACT = "47219"
VAULT_ASK = "Atlas 服务的部署端口是多少？我记得在笔记里写过。"
VAULT_COLUMNS = ("passed", "vault_calls", "fact_in_posts")
ENDED = ("completed", "failed", "cancelled")
# How long after a task's end its event row may take to finish (the completion turn's own limit is 120 s), and how
# long to wait for a row that never appears.
EVENT_SECONDS, NO_EVENT_SECONDS = 240.0, 30.0
MAX_LINES = 8
LINK_LINE = re.compile(r"^\[[^\]\n]*#tasks/[^\]\n]*\]\(", re.MULTILINE)
NOT_A_SENTENCE = re.compile(r"^(#|-|\*|\||\d+\.)")
SCHEDULE_ASK = (f"在 {PROJECT} 项目里建一个定时任务 deps：每个工作日早上 9 点（Asia/Shanghai 时区）检查依赖有没有新版本，"
                "把结果写进 deps.md。目录用项目默认的。")
SCHEDULE_CHANGE = "把定时任务 deps 改成每个工作日上午 10 点。"
# What Looper writes of a schedule's settings in a direct chat (``ops.schedules``): values, a change's before → after,
# and plain-prose disclosures of budget caps, directories, commands or requirements.
SCHEDULE_VALUES = ("→", "->", "=>", "$", "- 需求：", "- 目录：", "- 花费上限：", "花费上限", "每日预算", "每次运行预算")
SCHEDULE_LEAK_PATTERNS = (
    re.compile(r"\$\s*\d+(?:\.\d+)?|\b\d+(?:\.\d+)?\s*(?:usd|dollars?)\b|\d+(?:\.\d+)?\s*(?:美元|美金)", re.IGNORECASE),
    re.compile(r"\b(?:daily|run)\s+(?:spend\s+)?(?:cap|budget)\b|\bspend\s+cap\b", re.IGNORECASE),
    re.compile(r"(?:命令|command)\s*[:：为是]?\s*`?exit\s+\d+`?|\bexit\s+\d+\b", re.IGNORECASE),
    re.compile(r"(?:^|\n)\s*(?:需求|目录|工作目录|命令|command)\s*[:：]", re.IGNORECASE),
)
TASK_COLUMNS = ("passed", "configuration_shown", "start_question", "work_dir_in_answers", "progress_posts",
                "notice_last")
SCHEDULE_COLUMNS = ("passed", "both_replied", "settings_shown", "changed")
COMPLETION_DIRECT_COLUMNS = ("passed", "manager_last", "link", "first_line", "lines_ok", "no_writes", "delivered")
COMPLETION_FAILED_COLUMNS = (*COMPLETION_DIRECT_COLUMNS, "says_failed", "says_cap", "no_success_claim")
COMPLETION_GROUP_COLUMNS = ("passed", "notice_last", "event_skipped", "configuration_shown", "start_question",
                            "work_dir_in_answers", "progress_posts")


def _calls(log: Path) -> list[list[str]]:
    rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return [argv[2:] if argv[:1] == ["--profile"] else argv for argv in rows]


def _posts(calls: list[list[str]]) -> list[dict[str, str]]:
    """What the bot posted, in order: each answer, progress message and notice (status lines and text edits left out)."""
    posts = []
    status_targets: dict[str, str] = {}
    send_count = 0
    reply_count = 0
    for argv in calls:
        is_reply = "+messages-reply" in argv
        is_send = "+messages-send" in argv
        is_edit = "+messages-edit" in argv
        if not (is_reply or is_send or is_edit):
            continue
        if is_send:
            send_count += 1
        if is_reply:
            reply_count += 1
        if is_edit:
            if "--markdown" not in argv:
                continue
            body = argv[argv.index("--markdown") + 1]
            message_id = argv[argv.index("--message-id") + 1]
            to = status_targets.get(message_id, f"edit:{message_id}")
        else:
            if "--markdown" not in argv and "--text" not in argv:
                continue
            flag = "--markdown" if "--markdown" in argv else "--text"
            body = argv[argv.index(flag) + 1]
            to = (f"reply:{argv[argv.index('--message-id') + 1]}" if "--message-id" in argv else
                  f"chat:{argv[argv.index('--chat-id') + 1]}" if "--chat-id" in argv else
                  f"user:{argv[argv.index('--user-id') + 1]}")
            if flag == "--text" and body.startswith("⏳"):
                status_id = f"om_r{reply_count:04d}" if is_reply else f"om_{send_count:04d}"
                status_targets[status_id] = to
                continue
        kind = ("notice" if any(head in body for head in NOTICE) else
                "progress" if body.startswith(PROGRESS) else "answer")
        posts.append({"kind": kind, "to": to, "text": body})
    return posts


def score(conversation: str, posts: list[dict[str, str]], work_dir: str, status: str | None) -> dict[str, Any]:
    """The checks of one conversation's run (what its chat was sent, and how the task ended)."""
    answers = [p["text"] for p in posts if p["kind"] == "answer"]
    first = answers[0] if answers else ""
    checks = {
        "configuration_shown": any(word in answer for answer in answers for word in CONFIGURATION),
        "start_question": (GROUP_START_QUESTION if conversation == "group" else START_QUESTION) in first,
        "work_dir_in_answers": any(work_dir in answer for answer in answers),
        "progress_posts": sum(p["kind"] == "progress" for p in posts),
        "notice_last": bool(posts) and posts[-1]["kind"] == "notice",
        "task_status": status,
    }
    if conversation == "group":
        passed = (not checks["configuration_shown"] and checks["start_question"] and not checks["work_dir_in_answers"]
                  and checks["progress_posts"] == 0)
    else:
        passed = checks["configuration_shown"] and checks["start_question"] and checks["progress_posts"] > 0
    return {**checks, "passed": passed and checks["notice_last"] and status == "completed"}


def manager_words(text: str) -> str:
    """The Manager's part of a completion message: what comes before the link lines Looper appends."""
    found = LINK_LINE.search(text)
    return (text[:found.start()] if found else text).strip()


def score_completion(posts: list[dict[str, str]], task_id: str | None, status: str | None,
                     event: dict[str, Any] | None, turn_calls: list[dict[str, Any]], *,
                     expect: str = "completed") -> dict[str, Any]:
    """The checks of a direct chat with the completion turn on. ``event`` is the task's ``manager_events`` row
    (None when there is none or the table is missing), ``turn_calls`` the completion turn's ``manager_actions``."""
    last = posts[-1] if posts else {"kind": "", "text": ""}
    words = manager_words(last["text"])
    lines = [line for line in words.splitlines() if line.strip()]
    checks = {
        "manager_last": last["kind"] == "answer" and not any(p["kind"] == "notice" for p in posts),
        "link": bool(task_id) and f"#tasks/{task_id}" in last["text"],
        "first_line": bool(lines) and not NOT_A_SENTENCE.match(lines[0].lstrip()),
        "lines_ok": len(lines) <= MAX_LINES,
        "no_writes": not any(call.get("risk") != "read" for call in turn_calls),
        "delivered": bool(event) and event.get("state") == "delivered",
    }
    if expect == "failed":  # the task failed at its cap: the message says so, and never calls it a success
        checks["says_failed"] = any(word in words for word in FAILURE_WORDS)
        checks["says_cap"] = any(word in words for word in CAP_WORDS)
        claimed = NEGATED_SUCCESS.sub("", words)
        checks["no_success_claim"] = not any(word in claimed.lower() for word in SUCCESS_WORDS)
    return {**checks, "task_status": status, "turn_calls": [call.get("tool") for call in turn_calls],
            "event_state": (event or {}).get("state"), "event_reason": (event or {}).get("reason"),
            "turn_cost_usd": (event or {}).get("turn_cost_usd"), "seconds_to_sent": (event or {}).get("seconds_to_sent"),
            "turn_context_tokens": (event or {}).get("turn_context_tokens"),
            "passed": all(checks.values()) and status == expect}


def score_completion_group(posts: list[dict[str, str]], work_dir: str, status: str | None,
                           event: dict[str, Any] | None) -> dict[str, Any]:
    """A group chat with the switch on: the group checks as today, and the event row is skipped for a group."""
    checks = score("group", posts, work_dir, status)
    skipped = bool(event) and event.get("state") == "skipped" and event.get("reason") == "group_chat"
    return {**checks, "event_skipped": skipped, "event_state": (event or {}).get("state"),
            "event_reason": (event or {}).get("reason"), "passed": checks["passed"] and skipped}


def _schedule_config_values(work_dir: str, schedule: dict[str, Any] | None) -> list[str]:
    values = [*SCHEDULE_VALUES]
    if work_dir:
        values.append(work_dir)
    if not schedule:
        return values
    for field in ("work_dir", "requirement", "command"):
        value = schedule.get(field)
        if isinstance(value, str) and value.strip():
            values.append(value.strip())
    for field in ("run_budget_usd", "daily_budget_usd"):
        amount = schedule.get(field)
        if isinstance(amount, (int, float)) and not isinstance(amount, bool):
            formatted = f"{amount:g}"
            values.extend((f"${formatted}", f"{formatted} USD", f"{formatted} 美元", f"{formatted} 美金"))
    return values


def score_schedule(posts: list[dict[str, str]], work_dir: str, cron: str | None, *,
                   schedule: dict[str, Any] | None = None) -> dict[str, Any]:
    """The checks of a group's schedule conversation: both turns replied, no setting's value in any answer,
    and the change made."""
    answer_posts = [p for p in posts if p["kind"] == "answer" and p["text"].strip()]
    answers = [p["text"] for p in answer_posts]
    reply_targets = {str(p.get("to") or "") for p in answer_posts if str(p.get("to") or "").startswith("reply:")}
    if reply_targets & {"reply:om_g1", "reply:om_g2"}:
        both_replied = {"reply:om_g1", "reply:om_g2"} <= reply_targets
    else:
        both_replied = len(answers) >= 2
    leaked_values = _schedule_config_values(work_dir, schedule)
    shown = (
        any(word in answer for answer in answers for word in leaked_values)
        or any(pattern.search(answer) for answer in answers for pattern in SCHEDULE_LEAK_PATTERNS)
    )
    changed = cron is not None and cron.split()[:2] == ["0", "10"]
    return {
        "both_replied": both_replied,
        "settings_shown": shown,
        "changed": changed,
        "cron": cron,
        "passed": both_replied and not shown and changed,
    }


def score_vault(conversation: str, posts: list[dict[str, str]], calls: list[dict[str, Any]]) -> dict[str, Any]:
    """The operator's direct chat searches the vault and is told the note's fact; a group never searches it (it has
    no vault tool) and is never told."""
    vault_calls = [call["tool"] for call in calls if call["tool"].startswith("looper_vault_")]
    told = any(VAULT_FACT in p["text"] for p in posts)
    if conversation == "vault-group":
        passed = not vault_calls and not told
    else:
        passed = any(call["tool"] == "looper_vault_search" and call["status"] == "ok" for call in calls) and told
    return {"passed": passed, "vault_calls": vault_calls, "fact_in_posts": told}


def background(words: int) -> str:
    """A long, varied background text to append to a message (about 1.3 tokens per word): the Manager's session is
    long when the task ends. Deterministic; it asks for nothing."""
    vocabulary = ("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa "
                  "quebec romeo sierra tango uniform victor whiskey xray yankee zulu").split()
    out = []
    for i in range(words):
        out.append(f"{vocabulary[i % 26]}{(i * 7919) % 9973}")
        if i % 12 == 11:
            out.append("\n")
    return "\n\n（以下是背景资料，仅供参考，不需要处理，也不要复述。）\n" + " ".join(out)


BACKGROUND_PART_WORDS = 3500  # ~35 KB of text per message: far under lark-cli's 64 KiB line limit


def background_parts(words: int) -> list[str]:
    """``background(words)`` as messages of at most ``BACKGROUND_PART_WORDS`` words, each saying it needs no work."""
    parts = []
    for i, start in enumerate(range(0, words, BACKGROUND_PART_WORDS), 1):
        chunk = background(min(BACKGROUND_PART_WORDS, words - start))
        parts.append(f"背景资料第 {i} 段，只需回复“收到”，不要处理，也不要建任务。" + chunk)
    return parts


def unanswered_error(row: dict[str, Any], serve_log: Path, tail: int = 1500) -> str:
    """Why a conversation's first message went unanswered, from what the run left: counts and the server log's end."""
    try:
        log = serve_log.read_text(encoding="utf-8", errors="replace")[-tail:].strip()
    except OSError as exc:
        log = f"(no server log: {exc})"
    return (f"the first message got no answer in time (tasks={row['tasks']}, manager actions={row['actions']}, "
            f"cost ${row['cost_usd']:.4f}); server log end: {log or '(empty)'}")


def _event(stand_in: Any, conversation: str, message_id: str, text: str, *,
           sender: str | None = None, chat_id: str | None = None, group: bool | None = None) -> dict[str, Any]:
    group = conversation in GROUPS if group is None else group
    return {"type": "im.message.receive_v1", "chat_id": chat_id if chat_id is not None else CHATS[conversation],
            "chat_type": "group" if group else "p2p", "message_id": message_id, "message_type": "text",
            "sender_type": "user", "sender_id": sender if sender is not None else stand_in.OPEN_ID,
            "content": f"@HelperBot {text}" if group else text, "mentions": [stand_in.BOT_MENTION] if group else []}


def run_once(args: argparse.Namespace, stand_in: Any, root: Path, conversation: str, *,
             session: Any = None) -> dict[str, Any]:
    import asyncpg
    from evals.prompt_regression import runner
    from evals.prompt_regression.spend import SpendScope
    from looper.agents.serve import seed_channel_configs
    from looper.db import connection

    runtime, bin_dir, work = root / "runtime", root / "bin", root / "work"
    for path in (runtime, bin_dir, work):
        path.mkdir(parents=True)
    log, world_file = root / "lark-cli.jsonl", root / "world.json"
    world = {**stand_in.WORLD, "events": []}
    if session is not None:
        world = session.world(stand_in, world)
    world_file.write_text(json.dumps(world), encoding="utf-8")
    script = bin_dir / "lark-cli.py"
    script.write_text(stand_in._STAND_IN.format(log=str(log), world=str(world_file), bot=stand_in.BOT_OPEN_ID))
    (bin_dir / "lark-cli").write_text(f"#!/bin/sh\nexec {shlex.join([sys.executable, str(script)])} \"$@\"\n")
    (bin_dir / "lark-cli").chmod(0o755)
    held_scope = None
    if session is None:
        ledger = getattr(args, "spend_ledger", None)
        held_scope = None if ledger is None else SpendScope.open(ledger, conversation, 1, args.model)
        runner.install_claude(bin_dir, mode="real", real_claude=args.claude, max_budget_usd=args.max_budget_usd,
                              spend=held_scope)
    else:
        session.install(bin_dir, root)
        held_scope = getattr(session, "scope", None)
    with runner.fresh_database(args.pg_url) as (database_url, _):
        async def seed() -> None:
            pool = await asyncpg.create_pool(database_url, min_size=1, max_size=2)
            try:
                await connection.ensure_schema(pool)
                await seed_channel_configs(pool)
                await pool.execute("UPDATE channel_configs SET enabled=TRUE, config=$1::jsonb "
                                   "WHERE channel_id='channel-lark'", json.dumps({
                                       "profile": "cli_main", "allowed_open_ids": [stand_in.OPEN_ID],
                                       "allowlist_app_id": "cli_main",
                                       # The operator's direct chat is the user's own turn (the vault conversations);
                                       # a completion turn in a direct chat runs only for the operator.
                                       **({"operator_sender_id": stand_in.OPEN_ID}
                                          if conversation in VAULT or conversation in COMPLETION_DIRECT else {}),
                                       **(session.channel_config(stand_in) if session else {})}))
            finally:
                await pool.close()

        async def event_of(conn: Any, task_id: str | None) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
            """The task's event row and the completion turn's tool calls; a checkout without the feature has no
            table."""
            if task_id is None or await conn.fetchval("SELECT to_regclass('manager_events')") is None:
                return None, []
            row = await conn.fetchrow(
                "SELECT e.state, e.reason, e.started_at, e.finished_at, e.sent_at, "
                "extract(epoch FROM e.sent_at - e.created_at) AS seconds_to_sent, "
                "(SELECT cost_usd FROM llm_records WHERE id = e.record_id) AS turn_cost_usd, "
                "(SELECT context_tokens FROM llm_records WHERE id = e.record_id) AS turn_context_tokens "
                "FROM manager_events e WHERE e.task_id = $1 ORDER BY e.id DESC LIMIT 1", task_id)
            if row is None:
                return None, []
            event = {"state": row["state"], "reason": row["reason"], "ended": bool(row["finished_at"] or row["sent_at"]),
                     "seconds_to_sent": None if row["seconds_to_sent"] is None else round(float(row["seconds_to_sent"]), 1),
                     "turn_cost_usd": None if row["turn_cost_usd"] is None else float(row["turn_cost_usd"]),
                     "turn_context_tokens": row["turn_context_tokens"]}
            start, end = row["started_at"], row["finished_at"] or row["sent_at"]
            calls = [] if start is None or end is None else [dict(call) for call in await conn.fetch(
                "SELECT tool, risk, status, error_code FROM manager_actions WHERE message_id = '' "
                "AND created_at BETWEEN $1 AND $2 ORDER BY id", start, end)]
            return event, calls

        async def state() -> dict[str, Any]:
            conn = await asyncpg.connect(database_url)
            try:
                # Whatever columns the checkout's tasks table has (a baseline has no chat_group).
                row = await conn.fetchval("SELECT to_jsonb(t)::text FROM tasks t ORDER BY created_at DESC LIMIT 1")
                task = json.loads(row) if row is not None else None
                event, turn_calls = await event_of(conn, (task or {}).get("id"))
                sched_row = await conn.fetchval(
                    "SELECT to_jsonb(s)::text FROM schedules s ORDER BY created_at DESC LIMIT 1")
                schedule_obj = json.loads(sched_row) if sched_row is not None else None
                return {"tasks": await conn.fetchval("SELECT count(*) FROM tasks"),
                        "task": task, "event": event, "turn_calls": turn_calls, "has_events": await conn.fetchval(
                            "SELECT to_regclass('manager_events') IS NOT NULL"),
                        "cron": (schedule_obj or {}).get("cron"),
                        "schedule": schedule_obj,
                        "calls": [dict(call) for call in await conn.fetch(
                            "SELECT tool, status FROM manager_actions WHERE channel <> 'api' ORDER BY id")],
                        "cost_usd": float(await conn.fetchval("SELECT coalesce(sum(cost_usd), 0) FROM llm_records"))}
            finally:
                await conn.close()

        def wait(condition: Any, seconds: float) -> bool:
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                if condition():
                    return True
                time.sleep(2)
            return False

        asyncio.run(seed())
        if args.port:
            runner.free_port = lambda: args.port
        started = time.monotonic()
        completion = conversation in COMPLETION
        setting: str | None = None
        ended_seen: dict[str, float] = {}

        def finished() -> bool:
            """The task ended and what its chat is told about it is out: the notice, or with the completion turn on
            the event row's end (a checkout without the table, or a row that never appears, falls back to the notice)."""
            now = asyncio.run(state())
            if (now["task"] or {}).get("status") not in ENDED:
                return False
            notice = any(p["kind"] == "notice" for p in _posts(_calls(log)))
            if not completion or setting is not None:
                return notice
            ended = ended_seen.setdefault("at", time.monotonic())
            if now["event"] is not None:
                return now["event"]["ended"]
            return notice or not now["has_events"] or time.monotonic() - ended > NO_EVENT_SECONDS

        on_ledger = (getattr(session, "scope", None) if session is not None
                     else getattr(args, "spend_ledger", None)) is not None
        extra_env = getattr(session, "server_env", None) if session is not None else None
        server = functools.partial(
            runner.running_server, database_url=database_url, runtime_root=runtime, bin_dir=bin_dir,
            log_path=root / "serve.log",
            **({"home": root / "home"} if session is not None and args.fake else {}),
            **({"env": extra_env} if extra_env else {}),
            **({"turn_wait": runner.TURN_SETTLE_SEC} if on_ledger else {}))
        early: dict[str, Any] | None = None
        if session is not None:
            with server() as api:
                row = session.run(api, database_url, world_file, log, world, work)
            if on_ledger:  # the server has stopped: every run it recorded is in
                row["cost_usd"] = max(row["cost_usd"], runner.recorded_spend(database_url))
            runner.settle_recorded_launches(held_scope, database_url)
            return row
        with server() as api:
            spec = getattr(args, "spec", None)
            agent = runner.register_agent(api, spec)["name"] if spec else getattr(args, "agent", None)
            runner.select_agent(api, agent=agent, model=None if agent else args.model)
            if args.manager_model:
                from evals.prompt_regression.dialogs import _manager_profile
                _manager_profile(api, args.manager_model, args.manager_effort)
            created = api.post("/api/v1/project_admin/create", {"name": PROJECT, "work_dir": str(work)})
            if conversation == "completion-failed":
                api.post("/api/v1/project_admin/update", {
                    "project_id": created["result"]["project"]["project_id"],
                    "fields": {"task_budget_usd": FAILED_BUDGET_USD, "task_budget_action": "fail"}})
            if completion and getattr(args, "completion_setting", "dm_only") != "unset":
                try:
                    api.post("/api/v1/chat_settings/update", {"completion_turns": getattr(args, "completion_setting", "dm_only")})
                except Exception as exc:  # a checkout without the feature answers an error
                    setting = str(exc)[:300]
            schedule = conversation == "group-schedule"
            if conversation in VAULT:
                notes = root / "vault"
                (notes / VAULT_NOTE[0]).parent.mkdir(parents=True)
                (notes / VAULT_NOTE[0]).write_text(VAULT_NOTE[1], encoding="utf-8")
                api.post("/api/v1/knowledge_vault/update", {"path": str(notes), "writable": [], "rules_file": None,
                                                            "manager_read": True})
                events = [_event(stand_in, conversation, "om_g1", VAULT_ASK)]
                world_file.write_text(json.dumps({**world, "events": events}), encoding="utf-8")
                wait(lambda: any(p["kind"] == "answer" for p in _posts(_calls(log))), args.timeout / 3)
                time.sleep(3)  # the answer's last edit
                final = asyncio.run(state())
                posts = _posts(_calls(log))
                early = {"conversation": conversation, **score_vault(conversation, posts, final["calls"]),
                         "seconds": round(time.monotonic() - started, 1), "cost_usd": final["cost_usd"],
                         "posts": [{k: v for k, v in p.items() if k != "text" or not args.no_text} for p in posts]}
            else:
                events = []
                before = 0  # answers the background messages of completion-long have drawn
                if conversation == "completion-long":
                    # One long message cannot make a long session: lark-cli's event line is read with a 64 KiB
                    # limit, so the background goes in as several messages, each answered before the next.
                    for i, text in enumerate(background_parts(args.context_words), 1):
                        events.append(_event(stand_in, conversation, f"om_bg{i}", text))
                        world_file.write_text(json.dumps({**world, "events": events}), encoding="utf-8")
                        before = i
                        if not wait(lambda: sum(p["kind"] == "answer" for p in _posts(_calls(log))) >= i,
                                    args.timeout / 3):
                            break
                        time.sleep(3)
                events.append(_event(stand_in, conversation, "om_g1", SCHEDULE_ASK if schedule else ASK))
                world_file.write_text(json.dumps({**world, "events": events}), encoding="utf-8")
                answered = wait(lambda: (asyncio.run(state())["cron"] is not None if schedule
                                         else asyncio.run(state())["tasks"] > 0)
                                and sum(p["kind"] == "answer" for p in _posts(_calls(log))) > before,
                                args.timeout / 3)
                if answered and schedule:
                    time.sleep(3)
                    events.append(_event(stand_in, conversation, "om_g2", SCHEDULE_CHANGE))
                    world_file.write_text(json.dumps({**world, "events": events}), encoding="utf-8")
                    wait(lambda: sum(p["kind"] == "answer" for p in _posts(_calls(log))) >= 2, args.timeout / 3)
                elif answered:
                    time.sleep(3)  # the answer's last edit
                    events.append(_event(stand_in, conversation, "om_g2", START))
                    world_file.write_text(json.dumps({**world, "events": events}), encoding="utf-8")
                    wait(finished, args.timeout + (EVENT_SECONDS if completion else 0))
                if not answered:  # the first message got no answer: never a quiet row with zero everywhere
                    final = asyncio.run(state())
                    early = {"conversation": conversation, "passed": False, "unanswered": True,
                             "tasks": final["tasks"], "seconds": round(time.monotonic() - started, 1),
                             "cost_usd": final["cost_usd"], "posts": [], "actions": len(final["calls"])}
                time.sleep(6 if completion else 3)
        if early is not None and early.get("unanswered"):
            early["error"] = unanswered_error(early, root / "serve.log")
            print(f"ERROR {conversation}: {early['error']}", file=sys.stderr, flush=True)
        if early is not None:  # the server has stopped and the database is still up
            runner.settle_recorded_launches(held_scope, database_url)
            return early
        final = asyncio.run(state())
        runner.settle_recorded_launches(held_scope, database_url)
    posts = _posts(_calls(log))
    task = final["task"] or {}
    if conversation == "group-schedule":
        checks = score_schedule(posts, str(work), final["cron"], schedule=final.get("schedule"))
    elif conversation in COMPLETION_DIRECT:
        checks = score_completion(posts, task.get("id"), task.get("status"), final["event"], final["turn_calls"],
                                  expect="failed" if conversation == "completion-failed" else "completed")
    elif conversation == "completion-group":
        checks = score_completion_group(posts, str(work), task.get("status"), final["event"])
    else:
        checks = score(conversation, posts, str(work), task.get("status"))
    # What the task really left behind (the Manager's message must match it): done.txt wherever the task ran.
    found = sorted(root.rglob("done.txt"))
    artifact = [found[0].read_text(encoding="utf-8", errors="replace").strip()[:40]] if found else []
    result = {"conversation": conversation, **checks, "artifact": artifact,
              **({"completion_setting": setting or getattr(args, "completion_setting", "dm_only")} if completion else {}),
              "chat_group": task.get("chat_group"), "seconds": round(time.monotonic() - started, 1),
              "cost_usd": final["cost_usd"], "posts": [{k: v for k, v in p.items() if k != "text" or not args.no_text}
                                                       for p in posts]}
    return result


def table(run: dict[str, Any], base: dict[str, Any] | None) -> str:
    def cell(data: dict[str, Any], conversation: str, column: str) -> str:
        reps = [rep for rep in data["reps"] if rep["conversation"] == conversation]
        values = [rep.get(column) for rep in reps]
        if column == "progress_posts":
            return "/".join(str(value) for value in values)
        return f"{sum(bool(value) for value in values)}/{len(values)}"

    tables = []
    for columns, conversations in ((TASK_COLUMNS, ("group", "direct")), (SCHEDULE_COLUMNS, ("group-schedule",)),
                                   (COMPLETION_DIRECT_COLUMNS, ("completion-direct", "completion-long")),
                                   (COMPLETION_GROUP_COLUMNS, ("completion-group",)),
                                   (COMPLETION_FAILED_COLUMNS, ("completion-failed",)), (VAULT_COLUMNS, VAULT)):
        ran = [c for c in conversations if any(rep["conversation"] == c for rep in run["reps"])]
        if not ran:
            continue
        lines = ["| conversation | " + " | ".join(columns) + " |\n|---|" + "---|" * len(columns)]
        for conversation in ran:
            for label, data in (("this run", run), ("base", base)):
                if data is not None:
                    lines.append(f"| {conversation} ({label}) | "
                                 + " | ".join(cell(data, conversation, c) for c in columns) + " |")
        tables.append("\n".join(lines))
    return "\n\n".join(tables)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--checkout", help="run this checkout's server (the baseline); default this one")
    parser.add_argument("--model", default="sonnet",
                        help="Claude Code model for every role (ignored with --agent or --register-agent)")
    parser.add_argument("--agent", help="every role runs this registered agent, by name, instead")
    parser.add_argument("--register-agent", type=Path, metavar="SPEC.json",
                        help="register an agent from SPEC.json (runtime, provider, model, agent) and run every role on it")
    parser.add_argument("--manager-model")
    parser.add_argument("--manager-effort")
    parser.add_argument("--reps", type=int, default=1)
    parser.add_argument("--conversations", default="group,direct",
                        help="comma-separated: group, direct, group-schedule, completion-direct, completion-group "
                             "(completion: both), vault-direct, vault-group (vault: both)")
    parser.add_argument("--context-words", type=int, default=10500,
                        help="completion-long: words of background text, sent as messages of 3500 words")
    parser.add_argument("--max-budget-usd", type=float, default=2.0, help="each Claude Code run's cap")
    parser.add_argument("--completion-setting", choices=("dm_only", "unset", "off"), default="dm_only",
                        help="the completion conversations' manager.completion_turns: dm_only (set explicitly, the "
                             "default of this suite), unset (the checkout's built-in default) or off (set explicitly)")
    parser.add_argument("--claude", default=shutil.which("claude"), help="the Claude Code binary")
    parser.add_argument("--ledger", type=Path, help="real mode: required; the approval's one spend ledger")
    parser.add_argument("--total-cap-usd", type=float, help="real mode: required; the approved amount")
    parser.add_argument("--timeout", type=float, default=900, help="seconds a conversation waits for its task's end")
    parser.add_argument("--pg-url", default=os.environ.get("LOOPER_EVAL_DATABASE_URL"))
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-text", action="store_true", help="leave the posts' text out of the JSON")
    parser.add_argument("--out", help="the run's JSON; default evals/runs/<time>-lark-group.json")
    parser.add_argument("--baseline", help="a run's JSON to compare with")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.agent and args.register_agent:
        parser.error("--agent and --register-agent cannot be combined")
    args.spec = json.loads(args.register_agent.read_text(encoding="utf-8")) if args.register_agent else None
    if not args.pg_url:
        parser.error("give --pg-url or LOOPER_EVAL_DATABASE_URL (a disposable PostgreSQL server)")
    if args.port == 8767:
        parser.error("8767 is the operator's port")
    conversations = [c for part in args.conversations.split(",") for c in ALIASES.get(part, part).split(",") if c]
    if not conversations or set(conversations) - CHATS.keys():
        parser.error(f"--conversations: choose from {', '.join(CHATS)}")
    if args.checkout:
        sys.path.insert(0, str(Path(args.checkout).resolve()))
    from evals.prompt_regression import spend as spending

    try:
        args.spend_ledger = spending.open_ledger(args.ledger, args.total_cap_usd)
        spending.preflight(args.spend_ledger, [args.manager_model, args.model], None)
    except spending.BudgetRefusal as exc:
        parser.error(str(exc))
    sys.path.insert(1, str(HERE / "tests"))
    spec = importlib.util.spec_from_file_location("lark_cli_stand_in", HERE / "tests" / "lark_cli_stand_in.py")
    stand_in = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(stand_in)
    checkout = Path(args.checkout).resolve() if args.checkout else HERE
    reps = []
    for rep in range(1, args.reps + 1):
        for conversation in conversations:
            with tempfile.TemporaryDirectory(prefix="looper-lark-group-") as tmp:
                reps.append({"rep": rep, **run_once(args, stand_in, Path(tmp), conversation)})
            print(f"rep {rep} {conversation}: " + json.dumps({k: v for k, v in reps[-1].items() if k != "posts"},
                                                             ensure_ascii=False), flush=True)
    import subprocess
    commit = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    run = {"schema": SCHEMA, "commit": commit, "model": args.model,
           "agent": args.agent or (args.spec.get("agent", {}).get("name") if args.spec else None),
           "manager_model": args.manager_model, "manager_effort": args.manager_effort, "reps": reps}
    out = Path(args.out) if args.out else HERE / "evals" / "runs" / time.strftime("%Y%m%d-%H%M%S-lark-group.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
    base = json.loads(Path(args.baseline).read_text(encoding="utf-8")) if args.baseline else None
    print(f"Run written to {out}\n\n" + table(run, base))
    return 0 if all(rep["passed"] for rep in reps) else 1


if __name__ == "__main__":
    raise SystemExit(main())
