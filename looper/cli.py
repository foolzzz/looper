"""The ``looper`` command: ``serve`` starts the agent system, ``service`` runs it in the background, ``doctor``
checks what it needs, ``mcp-server`` serves the Manager's platform tools, ``version`` prints the version.

The task Manager's command guard is a speed bump, not isolation: it runs as the operator's account, so it can
read the operator's token file and call the HTTP API directly.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__, child_env

if TYPE_CHECKING:
    from .ops_config import OpsConfig


class CommandScope(str, Enum):
    ALLOW = "allow"
    OWN_TASK = "own_task"
    REFUSE = "refuse"


TASK_MANAGER_SCOPE: Mapping[tuple[str, str | None], CommandScope] = {
    ("version", None): CommandScope.ALLOW,
    ("profile", "show"): CommandScope.REFUSE,
    ("claude-code", "profile"): CommandScope.REFUSE,
    ("claude-code", "mcp"): CommandScope.REFUSE,
    ("claude-code", "status"): CommandScope.REFUSE,
    ("ledger", "list"): CommandScope.REFUSE,
    ("ledger", "show"): CommandScope.REFUSE,
    ("leads", "search"): CommandScope.REFUSE,
    ("memory", "list"): CommandScope.REFUSE,
    ("memory", "show"): CommandScope.REFUSE,
    ("memory", "lessons"): CommandScope.REFUSE,
    ("mcp-server", None): CommandScope.OWN_TASK,
    ("serve", None): CommandScope.REFUSE,
    ("doctor", None): CommandScope.REFUSE,
    ("auth", "set-password"): CommandScope.REFUSE,
    ("auth", "show-password"): CommandScope.REFUSE,
    ("auth", "clear-password"): CommandScope.REFUSE,
    ("auth", "sign-out-everywhere"): CommandScope.REFUSE,
    ("dashboard", None): CommandScope.REFUSE,
    ("config", "init-ops"): CommandScope.REFUSE,
    ("service", "install"): CommandScope.REFUSE,
    ("service", "probe"): CommandScope.REFUSE,
    ("service", "restart"): CommandScope.REFUSE,
    ("service", "upgrade"): CommandScope.REFUSE,
    ("service", "status"): CommandScope.REFUSE,
    ("service", "uninstall"): CommandScope.REFUSE,
    ("claude-code", "install"): CommandScope.REFUSE,
    ("claude-code", "uninstall"): CommandScope.REFUSE,
    ("ledger", "add"): CommandScope.REFUSE,
    ("ledger", "close"): CommandScope.REFUSE,
    ("ledger", "confirm"): CommandScope.REFUSE,
    ("leads", "mark"): CommandScope.REFUSE,
    ("leads", "delete"): CommandScope.REFUSE,
    ("leads", "eval-export"): CommandScope.REFUSE,
    ("memory", "check"): CommandScope.REFUSE,
    ("memory", "reject"): CommandScope.REFUSE,
    ("memory", "retry"): CommandScope.REFUSE,
    ("memory", "revoke"): CommandScope.REFUSE,
    ("memory", "renew"): CommandScope.REFUSE,
    ("memory", "delete"): CommandScope.REFUSE,
    ("knowledge", "migrate"): CommandScope.REFUSE,
    ("msgflow", "import"): CommandScope.REFUSE,
    ("msgflow", "parity"): CommandScope.REFUSE,
    ("msgflow", "delete"): CommandScope.REFUSE,
    ("msgflow", "leads-backfill"): CommandScope.REFUSE,
    ("msgflow", "why"): CommandScope.REFUSE,
    ("decisions", "replay"): CommandScope.REFUSE,
    ("browser", "open"): CommandScope.REFUSE,
    ("browser", "tabs"): CommandScope.REFUSE,
    ("browser", "snapshot"): CommandScope.REFUSE,
    ("browser", "click"): CommandScope.REFUSE,
    ("browser", "fill"): CommandScope.REFUSE,
    ("browser", "screenshot"): CommandScope.REFUSE,
    ("browser", "console"): CommandScope.REFUSE,
    ("browser", "network"): CommandScope.REFUSE,
    ("browser", "intercept"): CommandScope.REFUSE,
    ("browser", "verify"): CommandScope.REFUSE,
    ("browser", "cookies"): CommandScope.REFUSE,
    ("desktop-service", "serve"): CommandScope.REFUSE,
    ("desktop-service", "status"): CommandScope.REFUSE,
    ("desktop-service", "stop"): CommandScope.REFUSE,
    ("desktop-service", "print-launchd-plist"): CommandScope.REFUSE,
    ("desktop-service", "doctor"): CommandScope.REFUSE,
    ("desktop-service", "install-agent"): CommandScope.REFUSE,
    ("desktop-service", "uninstall-agent"): CommandScope.REFUSE,
    ("desktop-service", "restart"): CommandScope.REFUSE,
    ("desktop-service", "request-permissions"): CommandScope.REFUSE,
    ("desktop-service", "smoke"): CommandScope.REFUSE,
    ("desktop", "serve"): CommandScope.REFUSE,
    ("desktop", "status"): CommandScope.REFUSE,
    ("desktop", "stop"): CommandScope.REFUSE,
    ("desktop", "print-launchd-plist"): CommandScope.REFUSE,
    ("desktop", "doctor"): CommandScope.REFUSE,
    ("desktop", "install-agent"): CommandScope.REFUSE,
    ("desktop", "uninstall-agent"): CommandScope.REFUSE,
    ("desktop", "restart"): CommandScope.REFUSE,
    ("desktop", "request-permissions"): CommandScope.REFUSE,
    ("desktop", "smoke"): CommandScope.REFUSE,
    ("relay", "serve"): CommandScope.REFUSE,
    ("relay", "token-create"): CommandScope.REFUSE,
    ("relay", "list"): CommandScope.REFUSE,
    ("relay", "revoke"): CommandScope.REFUSE,
    ("relay", "rotate-join-secret"): CommandScope.REFUSE,
    ("relay", "join-command"): CommandScope.REFUSE,
    ("provider-pool", "list"): CommandScope.REFUSE,
    ("provider-pool", "import-host"): CommandScope.REFUSE,
    ("provider-pool", "login"): CommandScope.REFUSE,
    ("provider-pool", "poll"): CommandScope.REFUSE,
    ("provider-pool", "update"): CommandScope.REFUSE,
    ("provider-pool", "clear-cooldown"): CommandScope.REFUSE,
    ("provider-pool", "remove"): CommandScope.REFUSE,
    ("env", "host"): CommandScope.REFUSE,
    ("env", "doctor"): CommandScope.REFUSE,
    ("env", "reap"): CommandScope.REFUSE,
}


def task_manager_denial(command: str, subcommand: str | None = None, *, hook: bool = False,
                        task: str | None = None, environ: Mapping[str, str] | None = None) -> tuple[int, str] | None:
    """The CLI and callable entries share the RFC's policy; None means continue dispatch."""
    environ = os.environ if environ is None else environ
    task_id = environ.get(child_env.TASK_MANAGER_ENV)
    if not task_id:
        return None
    # Let the existing entry guards apply their original output and exit codes first.
    if environ.get(child_env.AGENT_RUN_ENV) and (
        command in {"profile", "leads", "memory", "knowledge"}
        or command == "ledger" and subcommand in {"add", "close", "confirm"}
        or command == "claude-code" and subcommand in {"profile", "mcp", "install", "uninstall"}
    ):
        return None
    scope = TASK_MANAGER_SCOPE.get((command, subcommand), CommandScope.REFUSE)
    if scope is CommandScope.ALLOW:
        return None
    if scope is CommandScope.OWN_TASK:
        if command == "mcp-server":
            from .agents.ops.task_manager import TOKEN_PREFIX

            token = environ.get("LOOPER_AGENT_TOKEN", "").strip()
            if token.startswith(TOKEN_PREFIX) and len(token) > len(TOKEN_PREFIX):
                return None  # The server authenticates the token and checks its task on every call.
            return 4, "error: looper mcp-server needs a task Manager credential; operator tokens are refused."
        if task == task_id:
            return None
    if (command, subcommand) == ("profile", "show") or (
        (command, subcommand) == ("claude-code", "profile") and hook
    ):
        return 0, ""
    name = " ".join(filter(None, (command, subcommand)))
    ownership = "only this task's" if scope is CommandScope.OWN_TASK else "the operator's own"
    return 4, (f"error: looper {name} is {ownership}; inside a task Manager it is refused. "
               "Run it in your own terminal.")


def task_manager_guard(command: str, subcommand: str | None = None, *, hook: bool = False,
                       task: str | None = None, environ: Mapping[str, str] | None = None) -> int | None:
    if denial := task_manager_denial(command, subcommand, hook=hook, task=task, environ=environ):
        code, message = denial
        if message:
            print(message, file=sys.stderr)
        return code
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="looper", description="Looper agent system.", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"looper {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser(
        "serve",
        allow_abbrev=False,
        help="Start the Looper agent system.",
        description=(
            "Start the Looper agent system. Telegram and Lark need no flags: enable and configure "
            "them on the dashboard Settings page, then restart the server."
        ),
    )
    serve.add_argument("--host", help="Bind host (default: the ops file's server.host, else 127.0.0.1).")
    serve.add_argument("--port", type=int, help="Port (default: the ops file's server.port, else 8767).")
    serve.add_argument("--verbose", action="store_true", help="Enable debug logging (server.log_level = \"debug\").")
    _add_location_flags(serve)
    serve.add_argument(
        "--skip-backup", action="store_true",
        help="Change the database schema without the pg_dump backup otherwise taken first into "
             "<runtime root>/backups (logged as a warning).",
    )
    serve.add_argument(
        "--tls-cert",
        help="Path to a PEM certificate chain for native HTTPS on the HTTP listener.",
    )
    serve.add_argument(
        "--tls-key",
        help="Path to the PEM private key matching --tls-cert.",
    )
    serve.add_argument(
        "--tls-self-signed", action="store_true",
        help="Generate and use a local ECDSA P-256 self-signed TLS certificate under <runtime root>/tls/ "
             "for direct LAN/private-network HTTPS (paired via QR SHA-256 fingerprint pin).",
    )
    auth = commands.add_parser("auth", allow_abbrev=False, help="Manage the browser sign-in password and sessions.")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    set_password = auth_commands.add_parser("set-password", allow_abbrev=False,
                                           help="Set the browser sign-in password (prompted without echo).")
    set_password.add_argument("--user", default=None, help="User name (default admin; with --generate, random).")
    set_password.add_argument("--generate", action="store_true",
                              help="Make a random password (and user name) and show it once, instead of prompting.")
    show_password = auth_commands.add_parser(
        "show-password", allow_abbrev=False,
        help="Show the generated sign-in again, until the password is changed.")
    clear_password = auth_commands.add_parser("clear-password", allow_abbrev=False,
                                             help="Remove the browser sign-in password.")
    sign_out = auth_commands.add_parser("sign-out-everywhere", allow_abbrev=False,
                                        help="Sign every browser out.")
    for command in (set_password, show_password, clear_password, sign_out):
        command.add_argument("--runtime-root", help="Override the default ~/.looper state directory.")
    dashboard = commands.add_parser(
        "dashboard", allow_abbrev=False, help="Open the dashboard in this machine's browser, signed in.",
        description="Ask the running server for a one-time sign-in link and open it in the browser. The link works "
                    "once and expires after a minute; the session it makes lasts 7 days, across server restarts, "
                    "until you sign out.")
    dashboard.add_argument("--print", action="store_true", dest="print_link",
                           help="Print the link instead of opening a browser.")
    dashboard.add_argument("--runtime-root", help="Override the default ~/.looper state directory.")
    doctor = commands.add_parser(
        "doctor",
        allow_abbrev=False,
        help="Check what Looper needs: PostgreSQL, the Claude Code CLI and its login, the enabled channels "
             "and pg_dump.",
        description=(
            "Check PostgreSQL (the ops file's database.url), the Claude Code CLI and its login, the enabled channels, "
            "and the pg_dump that backs the database up before a schema change; print each result with its fix. "
            "Exits 1 when a check failed. Makes no model call."
        ),
    )
    _add_location_flags(doctor)
    config = commands.add_parser(
        "config",
        allow_abbrev=False,
        help="Create the service's local ops file.",
        description="init-ops writes the local ops file used to start Looper.",
    )
    config_commands = config.add_subparsers(dest="config_command", required=True)
    init_ops = config_commands.add_parser(
        "init-ops", allow_abbrev=False, help="Write the ops file from the settings in effect now (mode 0600).",
        description=(
            "Write the ops file, <runtime root>/ops/server.toml (or --config), from the settings in effect, "
            "including deployment settings from the environment or the checkout's .env. Without a database URL, "
            "it writes the sample postgresql://localhost:5432/loopx. It refuses to replace an existing file."
        ),
    )
    _add_location_flags(init_ops)
    _add_service_parser(commands)
    _add_browser_parser(commands)
    _add_desktop_service_parser(commands)
    _add_relay_parser(commands)
    _add_provider_pool_parser(commands)
    _add_env_parser(commands)
    _add_msgflow_parser(commands)
    _add_ledger_parser(commands)
    _add_leads_parser(commands)
    _add_memory_parser(commands)
    _add_knowledge_parser(commands)
    _add_decisions_parser(commands)
    _add_claude_code_parser(commands)
    profile = commands.add_parser("profile", allow_abbrev=False, help="Read the operator profile locally.")
    profile_sub = profile.add_subparsers(dest="profile_command", required=True)
    show = profile_sub.add_parser(
        "show", allow_abbrev=False,
        help="Print the profile entries marked [share:: hook]; silently exit 0 when unavailable (4.5 s at most).")
    _add_location_flags(show)
    commands.add_parser(
        "mcp-server",
        allow_abbrev=False,
        help="Serve Looper's platform tools to the Manager over MCP on stdin/stdout; the Manager's runtime starts "
             "it, with LOOPER_AGENT_URL and LOOPER_AGENT_TOKEN.",
    )
    version = commands.add_parser("version", allow_abbrev=False, help="Print the installed Looper version.")
    version.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format.")
    return parser


def _add_claude_code_parser(commands: argparse._SubParsersAction) -> None:
    cc = commands.add_parser(
        "claude-code", allow_abbrev=False,
        help="Give your own Claude Code the profile entries marked [share:: hook] and read-only retrieval (opt-in).",
        description="Reuse looper profile show for your own Claude Code. Nothing is installed until install "
                    "shows the change and you confirm it.")
    sub = cc.add_subparsers(dest="claude_code_command", required=True)
    profile = sub.add_parser(
        "profile", allow_abbrev=False, help="Print the profile entries marked [share:: hook].",
        description="Reads the same local profile as looper profile show (4.5 s at most). Exit codes: "
                    "0 printed, 1 unavailable or empty, 2 usage, 4 inside an agent run. "
                    "With --hook: print SessionStart JSON or nothing, never write stderr, always exit 0.")
    profile.add_argument("--hook", action="store_true", help="Claude Code SessionStart hook mode.")
    for name, help_text in (("install", "Add the SessionStart hook and retrieval MCP server after confirmation."),
                            ("uninstall", "Remove the SessionStart hook and retrieval MCP server after confirmation.")):
        command = sub.add_parser(name, allow_abbrev=False, help=help_text)
        # Python 3.11 argparse rejects [] with nargs="*", choices=["hook", "mcp"]. Validate in run instead.
        command.add_argument("parts", nargs="*", help="What to change: hook, mcp (default: every part).")
        command.add_argument("--yes", action="store_true", help="Write without asking (review --dry-run first).")
        command.add_argument("--dry-run", action="store_true", help="Show the change; write nothing.")
        command.add_argument("--claude", default=shutil.which("claude"), help="Claude Code executable path.")
        _add_location_flags(command)
    mcp = sub.add_parser("mcp", allow_abbrev=False,
        help="Serve read-only retrieval tools over MCP on stdin/stdout (install mcp registers it).")
    _add_location_flags(mcp)
    status = sub.add_parser("status", allow_abbrev=False, help="Show what is installed and whether it works.")
    status.add_argument("--claude", default=shutil.which("claude"), help="Claude Code executable path.")
    for command in (profile, status):
        _add_location_flags(command)


def _add_msgflow_parser(commands: argparse._SubParsersAction) -> None:
    # Only argparse here: `looper version` must not import the agent system (its code is loaded when the command runs).
    msgflow = commands.add_parser("msgflow", allow_abbrev=False, help="Work on the message stream.",
                                  description="One-off work on the message stream.")
    sub = msgflow.add_subparsers(dest="msgflow_command", required=True)
    imp = sub.add_parser(
        "import", allow_abbrev=False, help="Import the last N days from an outside collector's files.",
        description="Read the source's bridge directory from the start of every file and store the messages sent in "
                    "the last N days (a message already stored is left as it is). --dry-run stores nothing and "
                    "prints what it would store. If the server is writing the source at that moment it says so and "
                    "exits; run it again.")
    imp.add_argument("--days", type=int, required=True, help="How many days back to import (1 to 3650).")
    imp.add_argument("--dry-run", action="store_true", help="Count what would be stored; store nothing.")
    imp.add_argument("--per-file", action="store_true", help="Also print one reconciliation line per file.")
    imp.add_argument("--source", help="The source id (default: the only one).")
    _add_location_flags(imp)
    parity = sub.add_parser("parity", allow_abbrev=False, help="Read an independent frozen-window parity report.",
        description="Read local bridge-reference and collection identities without calling the platform or changing state.")
    parity.add_argument("--source", help="The source id (default: the only one).")
    parity.add_argument("--session", help="A positive decimal parity session id (default: latest).")
    parity.add_argument("--json", action="store_true", help="Print the closed versioned JSON report.")
    parity.add_argument("--limit", type=int, default=100, help="Bucket page size (1 to 200).")
    parity.add_argument("--cursor", help="A cursor from the preceding report page.")
    _add_location_flags(parity)
    delete = sub.add_parser("delete", allow_abbrev=False, help="Delete one message after reviewing its limits.",
        description="Preview a message deletion, list copies it cannot reach, then type delete to confirm. "
                    "A tombstone prevents a later import from restoring the message.")
    delete.add_argument("--message", required=True, help="The exact message_id to delete.")
    delete.add_argument("--source", help="The source id (default: the only one).")
    delete.add_argument("--dry-run", action="store_true", help="Show the preview without asking to delete.")
    _add_location_flags(delete)

    backfill = sub.add_parser(
        "leads-backfill", allow_abbrev=False, help="Count, or turn into leads, the history before a leads subscription.",
        description="Count the in-scope messages of the last N days up to where the leads subscription started, their "
                    "windows and what they would cost (a dry run, the default: nothing is written). --run --budget-usd "
                    "X runs them oldest first through the subscription's processor and stores the leads, keeping its "
                    "progress after each window and stopping before a window would pass the budget; run again, it "
                    "resumes.")
    backfill.add_argument("--days", type=int,
                          help="How many days back (1 to 365); retry uses the saved range, or requires this for legacy progress.")
    backfill.add_argument("--retry-skipped", action="store_true",
                          help="Retry hook-skipped windows per chat; never resubmit a chat blocked again.")
    backfill.add_argument("--schedule", help="The leads subscription's schedule id (default: the only one).")
    backfill.add_argument("--run", action="store_true", help="Run the windows (needs --budget-usd).")
    backfill.add_argument("--budget-usd", type=float, help="With --run: the most the backfill may spend.")
    backfill.add_argument("--claude", help="The Claude Code executable for a profile that names none (default: claude).")
    _add_location_flags(backfill)
    why = sub.add_parser(
        "why", allow_abbrev=False, help="Say why a stored message was or was not reported.",
        description="Answer why one stored message was or was not told to you. The message is a Lark message id, "
                    "a message link, or its numeric seq. Reads the database directly, so it works with the service "
                    "stopped. Exit codes: 0 answered, 2 usage, 3 triage is off, 5 no such message, 6 database unusable.")
    why.add_argument("message", help="A Lark message id, a message link, or a numeric seq.")
    why.add_argument("--json", action="store_true", help="Print the typed answer as JSON.")
    _add_location_flags(why)


def _add_ledger_parser(commands: argparse._SubParsersAction) -> None:
    ledger = commands.add_parser(
        "ledger", allow_abbrev=False, help="Read and write the Manager's ledger.",
        description="The ledger lists what waits for you, what was decided and who does what. It reads and writes the "
                    "database directly, so it works with the service stopped. A write is yours: it is recorded as "
                    "you, from the session named by --session, and is refused inside an agent Looper started. "
                    "Exit codes: 0 done, 1 nothing listed, 2 usage, 3 ledger not enabled, 4 refused, 5 no such item, "
                    "6 database unusable.")
    sub = ledger.add_subparsers(dest="ledger_command", required=True)
    listing = sub.add_parser("list", allow_abbrev=False, help="List items (default: the open ones).")
    listing.add_argument("--status", default="open",
                         choices=["open", "all", "done", "cancelled", "expired", "superseded"])
    listing.add_argument("--kind", choices=["pending", "decision", "work_item"])
    listing.add_argument("--owner", help="user, manager, chat, or task:<id>.")
    listing.add_argument("--project", help="A project's id or name.")
    listing.add_argument("--limit", type=int, default=20, help="1 to 50 (default 20).")
    listing.add_argument("--json", action="store_true")
    show = sub.add_parser("show", allow_abbrev=False, help="An item with all its events.")
    show.add_argument("item", help="L-0012, L-12 or 12.")
    show.add_argument("--json", action="store_true")
    add = sub.add_parser("add", allow_abbrev=False, help="Add an item as yourself.")
    add.add_argument("--kind", required=True, choices=["pending", "decision", "work_item"])
    add.add_argument("--title", required=True, help="Up to 200 characters; it must make sense alone.")
    add.add_argument("--detail")
    add.add_argument("--quote", help="The words that were said, kept on the event.")
    add.add_argument("--due", help="YYYY-MM-DD, or an ISO 8601 time (this machine's zone when none is given).")
    add.add_argument("--project", help="A project's id or name.")
    add.add_argument("--ref", action="append", help="L-<number> or <kind>:<ref> (task, gate, pr, doc, vault, url); "
                                                    "up to 10.")
    close = sub.add_parser("close", allow_abbrev=False, help="Close an own pending or work item as done.")
    close.add_argument("item")
    close.add_argument("--cancel", action="store_true", help="Cancel it instead (any kind).")
    confirm = sub.add_parser("confirm", allow_abbrev=False, help="Confirm a decision that was only relayed.")
    confirm.add_argument("item")
    for command in (add, close, confirm):
        command.add_argument("--session", help="Required: the interactive session this is run from, such as "
                                               "'<tool> <date> <topic>'.")
    for command in (close, confirm):
        command.add_argument("--note")
    for command in (listing, show, add, close, confirm):
        _add_location_flags(command)


def _add_leads_parser(commands: argparse._SubParsersAction) -> None:
    leads = commands.add_parser(
        "leads", allow_abbrev=False, help="Search and administer sourced message leads.",
        description="Read and write message leads directly in PostgreSQL, also with the service stopped. "
                    "Exit codes: 0 done, 1 no results, 2 usage, 3 disabled, 4 refused (inside an agent run, or an "
                    "export that could be committed), 5 no such lead, 6 database unusable.")
    sub = leads.add_subparsers(dest="leads_command", required=True)
    search = sub.add_parser("search", allow_abbrev=False, help="Search unconfirmed message leads.")
    search.add_argument("words", nargs="*")
    search.add_argument("--chat")
    search.add_argument("--person")
    dates = search.add_mutually_exclusive_group()
    dates.add_argument("--since", help="YYYY-MM-DD, from midnight in this machine's zone.")
    dates.add_argument("--days", type=int, help="1 to 3650 days back.")
    search.add_argument("--kind", help="Lead kind (decision, commitment, request, status, issue, fact).")
    search.add_argument("--state", default="active", help="Lead state, or all (default active).")
    search.add_argument("--limit", type=int, default=10, help="1 to 50 (default 10).")
    search.add_argument("--json", action="store_true")
    mark = sub.add_parser("mark", allow_abbrev=False, help="Mark a lead inaccurate.")
    mark.add_argument("lead", help="lead-123 or 123.")
    mark.add_argument("--inaccurate", action="store_true", required=True)
    mark.add_argument("--note", help="Up to 500 characters.")
    delete = sub.add_parser("delete", allow_abbrev=False, help="Delete a lead and its sources.")
    delete.add_argument("lead", help="lead-123 or 123.")
    export = sub.add_parser(
        "eval-export", allow_abbrev=False, help="Write the leads check's eval set to a local JSONL file.",
        description="Every lead marked inaccurate, and a random sample of active ones, with the text of their source "
                    "messages, one JSON object per line; for `python -m evals.processor --cases-file`. The file must "
                    "be outside any git work tree or ignored by git (evals/runs/ is).")
    export.add_argument("--out", required=True, help="The JSONL file to write (mode 600).")
    export.add_argument("--sample", type=int, default=20, help="Active leads to add, 0 to 500 (default 20).")
    export.add_argument("--chat", help="Chat id or a uniquely matching name; requires --days and --intents.")
    export.add_argument("--days", type=int, help="1 to 30 days for intents (default horizon 30); requires --chat and --intents.")
    export.add_argument("--intents", action="store_true", help="Export anonymous intent windows and labels; requires --chat and --days.")
    for command in (search, mark, delete, export):
        _add_location_flags(command)


def _add_knowledge_parser(commands: argparse._SubParsersAction) -> None:
    knowledge = commands.add_parser("knowledge", allow_abbrev=False, help="Migrate project documents to the vault.")
    sub = knowledge.add_subparsers(dest="knowledge_command", required=True)
    migrate = sub.add_parser("migrate", allow_abbrev=False,
                             help="Preview a project knowledge export; --execute backs up and writes it.")
    migrate.add_argument("--project", required=True, help="Project name.")
    migrate.add_argument("--execute", action="store_true", help="Back up the source rows and commit the export.")
    _add_location_flags(migrate)


def _add_memory_parser(commands: argparse._SubParsersAction) -> None:
    memory = commands.add_parser(
        "memory", allow_abbrev=False, help="Read and manage memory candidates; check what a write needs.",
        description="Read memory candidates (what Looper may write to the knowledge vault once the operator confirms "
                    "it) directly in PostgreSQL, also with the service stopped. Confirming is the dashboard's or the "
                    "operator's direct chat's only. Exit codes: 0 done, 1 nothing found or a check failed, 2 usage, "
                    "3 not enabled, 4 refused (inside an agent run), 5 no such candidate, 6 database unusable, "
                    "7 state does not allow the action.")
    sub = memory.add_subparsers(dest="memory_command", required=True)
    listing = sub.add_parser("list", allow_abbrev=False, help="List memory candidates, newest first.")
    listing.add_argument("--state", default="open",
                         help="open (default: not written, rejected or dropped), all, or one state.")
    listing.add_argument("--kind", help="preference, feedback, decision, lesson, fact, commitment, person or project.")
    listing.add_argument("--limit", type=int, default=50, help="1 to 200 (default 50).")
    listing.add_argument("--json", action="store_true")
    show = sub.add_parser("show", allow_abbrev=False,
                          help="Show a candidate: its current revision's changes, its sources and events.")
    show.add_argument("candidate", help="M-0042 or M-42.")
    show.add_argument("--json", action="store_true")
    check = sub.add_parser("check", allow_abbrev=False,
                           help="Check what a write needs now (setting, git, branch, worktree folder); changes nothing.")
    check.add_argument("--json", action="store_true")
    lessons = sub.add_parser("lessons", allow_abbrev=False, help="List project lessons and their counters.")
    lessons.add_argument("--project")
    lessons.add_argument("--state", default="all")
    lessons.add_argument("--limit", type=int, default=50)
    lessons.add_argument("--before", help="Continue before this M-id.")
    lessons.add_argument("--json", action="store_true")
    writes = []
    for name, help_text in (("reject", "Reject an unwritten memory candidate."),
                            ("retry", "Retry a blocked write, preserving its confirmed content."),
                            ("revoke", "Revoke an active project lesson and retain its fingerprint tombstone."),
                            ("renew", "Renew an active project lesson's validity."),
                            ("delete", "Delete a candidate, leaving its fingerprint tombstone and vault notes.")):
        command = sub.add_parser(name, allow_abbrev=False, help=help_text)
        command.add_argument("candidate", help="M-0042 or M-42.")
        if name in {"reject", "revoke"}:
            command.add_argument("--reason", help="Why this memory is not useful (at most 300 characters).")
        writes.append(command)
    for command in (listing, show, check, lessons, *writes):
        _add_location_flags(command)


def _add_decisions_parser(commands: argparse._SubParsersAction) -> None:
    decisions = commands.add_parser(
        "decisions", allow_abbrev=False, help="Replay a task's decision snapshots.",
        description="Decision snapshots record what a task's dispatch passes and its Planner's step decisions saw and "
                    "decided, while the system setting decision_snapshots.enabled is true. This reads them from the "
                    "database directly, so it works with the service stopped, and writes nothing. Exit codes: 0 every "
                    "snapshot replays to its recorded decision, 1 none recorded, 3 some differ, 6 database unusable.")
    sub = decisions.add_subparsers(dest="decisions_command", required=True)
    replay = sub.add_parser("replay", allow_abbrev=False,
                            help="Run the decision code again on each snapshot's inputs and compare.")
    replay.add_argument("task", help="The task's id.")
    replay.add_argument("--json", action="store_true")
    _add_location_flags(replay)


def _add_location_flags(command: argparse.ArgumentParser) -> None:
    command.add_argument("--runtime-root", help="The state directory (default ~/.looper).")
    command.add_argument("--config", help="The ops file (default <runtime root>/ops/server.toml).")


def _add_browser_parser(commands: argparse._SubParsersAction) -> None:
    browser = commands.add_parser(
        "browser",
        allow_abbrev=False,
        help="Operate the unified embedded browser control plane (tabs, snapshots, console, network, intercept, verify).",
    )
    browser.add_argument("--server", help="Looper server base URL (default http://127.0.0.1:8767).")
    _add_location_flags(browser)
    sub = browser.add_subparsers(dest="browser_command", required=True)

    open_cmd = sub.add_parser("open", allow_abbrev=False, help="Open an embedded browser tab at an allowed URL.")
    open_cmd.add_argument("url", help="Target URL to open.")
    open_cmd.add_argument("--worktree", default="default", help="Worktree key to bind this tab to.")
    open_cmd.add_argument("--profile", default="default", help="Isolated browser profile ID.")
    open_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    tabs_cmd = sub.add_parser("tabs", allow_abbrev=False, help="List embedded browser tabs.")
    tabs_cmd.add_argument("--worktree", help="Filter by worktree key.")
    tabs_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    snap_cmd = sub.add_parser("snapshot", allow_abbrev=False, help="Capture an @eN accessibility snapshot.")
    snap_cmd.add_argument("tab", help="Tab ID.")
    snap_cmd.add_argument("--delta", action="store_true", help="Return compact line-level delta when unchanged URL.")
    snap_cmd.add_argument("--max-chars", type=int, help="Maximum characters to return.")
    snap_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    click_cmd = sub.add_parser("click", allow_abbrev=False, help="Click an @eN element ref.")
    click_cmd.add_argument("tab", help="Tab ID.")
    click_cmd.add_argument("ref", help="Element ref (@eN or eN).")
    click_cmd.add_argument("--expect-url", help="Abort with url_mismatch if tab navigated away from this URL/glob.")
    click_cmd.add_argument("--purpose", help="Short operator-facing purpose description.")
    click_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    fill_cmd = sub.add_parser("fill", allow_abbrev=False, help="Fill form fields by @eN ref.")
    fill_cmd.add_argument("tab", help="Tab ID.")
    fill_cmd.add_argument("--field", action="append", required=True, help="Field assignment in @eN=value format.")
    fill_cmd.add_argument("--submit", help="Optional submit button ref (@eM).")
    fill_cmd.add_argument("--expect-url", help="Abort with url_mismatch if tab navigated away from this URL/glob.")
    fill_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    shot_cmd = sub.add_parser("screenshot", allow_abbrev=False, help="Capture a password-masked screenshot.")
    shot_cmd.add_argument("tab", help="Tab ID.")
    shot_cmd.add_argument("--full-page", action="store_true", help="Capture full scrollable page height.")
    shot_cmd.add_argument("--ref", help="Optional element ref (@eN).")
    shot_cmd.add_argument("--out", help="Write PNG output to this path.")
    shot_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    console_cmd = sub.add_parser("console", allow_abbrev=False, help="Read captured console entries for a tab.")
    console_cmd.add_argument("tab", help="Tab ID.")
    console_cmd.add_argument("--level", choices=["all", "debug", "log", "info", "warn", "error", "pageerror"], default="all")
    console_cmd.add_argument("--since", type=int, default=0, help="Only entries with seq > since.")
    console_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    net_cmd = sub.add_parser("network", allow_abbrev=False, help="Read captured network entries for a tab.")
    net_cmd.add_argument("tab", help="Tab ID.")
    net_cmd.add_argument("--status-gte", type=int, help="Filter to status >= N or failed requests.")
    net_cmd.add_argument("--url-contains", help="Filter to URLs containing substring.")
    net_cmd.add_argument("--since", type=int, default=0, help="Only entries with seq > since.")
    net_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    intercept_cmd = sub.add_parser("intercept", allow_abbrev=False, help="Manage tab-scoped network intercept rules.")
    isub = intercept_cmd.add_subparsers(dest="intercept_command", required=True)
    iadd = isub.add_parser("add", allow_abbrev=False, help="Add a mock/block/delay intercept rule.")
    iadd.add_argument("tab", help="Tab ID.")
    iadd.add_argument("url_pattern", help="Explicit-host URL or glob pattern.")
    iadd.add_argument("--action", choices=["mock", "block", "delay"], required=True)
    iadd.add_argument("--method", help="Optional HTTP method filter.")
    iadd.add_argument("--status", type=int, help="HTTP status code for mock action.")
    iadd.add_argument("--content-type", default="application/json", help="Content-Type for mock action.")
    iadd.add_argument("--body", default="", help="Response body for mock action.")
    iadd.add_argument("--delay-ms", type=int, help="Delay in ms (1..10000) for delay action.")
    iadd.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    ilist = isub.add_parser("list", allow_abbrev=False, help="List active intercept rules.")
    ilist.add_argument("tab", help="Tab ID.")
    ilist.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    irem = isub.add_parser("remove", allow_abbrev=False, help="Remove one or all intercept rules on a tab.")
    irem.add_argument("tab", help="Tab ID.")
    irem.add_argument("--rule-id", help="Specific rule ID to remove (omit to clear all).")
    irem.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    verify_cmd = sub.add_parser("verify", allow_abbrev=False, help="Run full-stack page self-verification.")
    verify_cmd.add_argument("tab", help="Tab ID.")
    verify_cmd.add_argument("--url", required=True, help="Target URL to verify.")
    verify_cmd.add_argument("--expect-no-console-errors", action="store_true", default=True)
    verify_cmd.add_argument("--expect-no-5xx", action="store_true", default=True)
    verify_cmd.add_argument("--assert-text", action="append", default=[], help="Assert text is present on the page (repeatable).")
    verify_cmd.add_argument("--attach-package", help="Attach resulting verification evidence to a ChangePackage ID.")
    verify_cmd.add_argument("--full-page", action="store_true", help="Capture full-page screenshot evidence.")
    verify_cmd.add_argument("--json", action="store_true", help="Print machine-readable JSON.")

    cookies_cmd = sub.add_parser("cookies", allow_abbrev=False, help="Manage domain-scoped browser cookies.")
    csub = cookies_cmd.add_subparsers(dest="cookies_command", required=True)
    cimp = csub.add_parser("import-chrome", allow_abbrev=False, help="Import domain-scoped cookies from local Chrome.")
    cimp.add_argument("--profile", default="default", help="Target isolated browser profile ID.")
    cimp.add_argument("--domain", action="append", required=True, help="Explicit non-wildcard domain to import.")
    cimp.add_argument("--chrome-profile", help="Optional Chrome profile directory name (e.g. Default).")
    cimp.add_argument("--json", action="store_true", help="Print machine-readable JSON.")


def _populate_desktop_subcommands(sub: argparse._SubParsersAction) -> None:
    serve_cmd = sub.add_parser("serve", allow_abbrev=False, help="Run the resident desktop RPC listener.")
    serve_cmd.add_argument("--socket", help="AF_UNIX socket path (default ~/.looper/desktop-service/desktop.sock).")
    serve_cmd.add_argument("--state-dir", help="State and lease directory (default ~/.looper/desktop-service).")
    serve_cmd.add_argument("--audit-dir", help="Audit and redacted screenshot directory (default <state-dir>/audit).")
    serve_cmd.add_argument("--idle-timeout", type=float, default=1800.0,
                           help="Idle session timeout in seconds (default 1800).")
    serve_cmd.add_argument("--fake-driver", action="store_true",
                           help="Use the in-memory simulated desktop driver instead of the native macOS driver.")

    status_cmd = sub.add_parser("status", allow_abbrev=False, help="Query the desktop service health and lease.")
    status_cmd.add_argument("--socket", help="AF_UNIX socket path.")
    status_cmd.add_argument("--json", action="store_true", help="Print status as JSON.")

    stop_cmd = sub.add_parser("stop", allow_abbrev=False, help="Emergency-stop active desktop session and revoke lease.")
    stop_cmd.add_argument("--socket", help="AF_UNIX socket path.")
    stop_cmd.add_argument("--state-dir", help="State and lease directory.")
    stop_cmd.add_argument("--json", action="store_true", help="Print result as JSON.")

    plist_cmd = sub.add_parser(
        "print-launchd-plist",
        allow_abbrev=False,
        help="Print the macOS Aqua LaunchAgent plist XML for com.looper.desktop.",
    )
    plist_cmd.add_argument("--label", default="com.looper.desktop", help="LaunchAgent label (default com.looper.desktop).")
    plist_cmd.add_argument("--socket", help="AF_UNIX socket path written into the plist.")
    plist_cmd.add_argument("--state-dir", help="State directory written into the plist.")
    plist_cmd.add_argument("--looper-bin", help="Path to the looper executable written into the plist.")
    plist_cmd.add_argument("--app-bundle", help="Override path to Looper Computer Use.app.")

    doctor_cmd = sub.add_parser(
        "doctor",
        allow_abbrev=False,
        help="Run the 7-point health check for the com.looper.desktop Aqua LaunchAgent.",
    )
    doctor_cmd.add_argument("--label", default="com.looper.desktop", help="LaunchAgent label (default com.looper.desktop).")
    doctor_cmd.add_argument("--socket", help="AF_UNIX socket path.")
    doctor_cmd.add_argument("--state-dir", help="State and lease directory.")
    doctor_cmd.add_argument("--plist-path", help="Override LaunchAgent plist path.")
    doctor_cmd.add_argument("--app-bundle", help="Override path to Looper Computer Use.app.")
    doctor_cmd.add_argument(
        "--prompt",
        action="store_true",
        help="Trigger native macOS TCC permission registration before running checks.",
    )
    doctor_cmd.add_argument("--json", action="store_true", help="Print diagnostics as JSON.")

    install_cmd = sub.add_parser(
        "install-agent",
        allow_abbrev=False,
        help="Install and bootstrap the com.looper.desktop Aqua LaunchAgent.",
    )
    install_cmd.add_argument("--label", default="com.looper.desktop", help="LaunchAgent label (default com.looper.desktop).")
    install_cmd.add_argument("--socket", help="AF_UNIX socket path written into the plist.")
    install_cmd.add_argument("--state-dir", help="State directory written into the plist.")
    install_cmd.add_argument("--looper-bin", help="Path to the looper executable written into the plist.")
    install_cmd.add_argument("--app-bundle", help="Override path to Looper Computer Use.app.")
    install_cmd.add_argument("--plist-path", help="Override LaunchAgent plist destination path.")
    install_cmd.add_argument("--no-load", action="store_true", help="Write the plist without calling launchctl bootstrap.")
    install_cmd.add_argument("--json", action="store_true", help="Print result as JSON.")

    uninstall_cmd = sub.add_parser(
        "uninstall-agent",
        allow_abbrev=False,
        help="Unload and remove the com.looper.desktop Aqua LaunchAgent.",
    )
    uninstall_cmd.add_argument("--label", default="com.looper.desktop", help="LaunchAgent label (default com.looper.desktop).")
    uninstall_cmd.add_argument("--plist-path", help="Override LaunchAgent plist path.")
    uninstall_cmd.add_argument("--json", action="store_true", help="Print result as JSON.")

    restart_cmd = sub.add_parser(
        "restart",
        allow_abbrev=False,
        help="Restart the com.looper.desktop Aqua LaunchAgent via launchctl kickstart.",
    )
    restart_cmd.add_argument("--label", default="com.looper.desktop", help="LaunchAgent label (default com.looper.desktop).")
    restart_cmd.add_argument("--socket", help="AF_UNIX socket path.")
    restart_cmd.add_argument("--state-dir", help="State and lease directory.")
    restart_cmd.add_argument("--plist-path", help="Override LaunchAgent plist path.")
    restart_cmd.add_argument("--json", action="store_true", help="Print result as JSON.")

    req_perm_cmd = sub.add_parser(
        "request-permissions",
        allow_abbrev=False,
        help="Register Looper Computer Use in macOS Accessibility & Screen Recording settings.",
    )
    req_perm_cmd.add_argument("--socket", help="AF_UNIX socket path.")
    req_perm_cmd.add_argument("--state-dir", help="State and lease directory.")
    req_perm_cmd.add_argument("--app-bundle", help="Override path to Looper Computer Use.app.")
    req_perm_cmd.add_argument("--json", action="store_true", help="Print result as JSON.")

    smoke_cmd = sub.add_parser(
        "smoke",
        allow_abbrev=False,
        help="Run the safe read-only, zero-foreground-steal Mode C desktop smoke suite.",
    )
    smoke_cmd.add_argument("--label", default="com.looper.desktop", help="LaunchAgent label (default com.looper.desktop).")
    smoke_cmd.add_argument("--socket", help="AF_UNIX socket path to probe.")
    smoke_cmd.add_argument("--state-dir", help="State and lease directory.")
    smoke_cmd.add_argument("--plist-path", help="Override LaunchAgent plist path.")
    smoke_cmd.add_argument(
        "--target-bundle",
        default="com.apple.finder",
        help="Read-only macOS target bundle ID (default com.apple.finder).",
    )
    smoke_cmd.add_argument("--json", action="store_true", help="Print smoke report as JSON.")


def _add_desktop_service_parser(commands: argparse._SubParsersAction) -> None:
    desktop_service = commands.add_parser(
        "desktop-service",
        allow_abbrev=False,
        help="Run or inspect the standalone Mode C machine-wide desktop service (com.looper.desktop).",
        description=(
            "Operate the standalone resident desktop service for Mode C computer-use, independent of "
            "`looper serve` (designed to run as an Aqua LaunchAgent)."
        ),
    )
    _populate_desktop_subcommands(
        desktop_service.add_subparsers(dest="desktop_service_command", required=True)
    )

    desktop_alias = commands.add_parser(
        "desktop",
        allow_abbrev=False,
        help="Operate and diagnose the Mode C desktop service (com.looper.desktop).",
        description=(
            "Operate and diagnose the standalone resident Mode C desktop service "
            "(doctor, install-agent, uninstall-agent, restart, status, stop, serve)."
        ),
    )
    _populate_desktop_subcommands(
        desktop_alias.add_subparsers(dest="desktop_command", required=True)
    )


def _add_relay_parser(commands: argparse._SubParsersAction) -> None:
    relay = commands.add_parser(
        "relay",
        allow_abbrev=False,
        help="Run and manage an optional self-hosted Looper Relay node (looper-relay/v1).",
        description=(
            "Operate an optional lightweight reverse-tunnel Relay node for remote access behind NAT. "
            "Supports zero-config Docker volume mode (--data-dir) and static declarative YAML mode (--config)."
        ),
    )
    sub = relay.add_subparsers(dest="relay_command", required=True)

    serve_cmd = sub.add_parser("serve", allow_abbrev=False, help="Run the HTTP/1.1 + WebSocket relay server.")
    serve_cmd.add_argument("--domain", help="Base domain for <slug>.<domain> (or RELAY_DOMAIN env / relay.yaml).")
    serve_cmd.add_argument("--control-host", help="Control-plane host (default: relay.<domain>; may equal --domain for single-host routing).")
    serve_cmd.add_argument("--base-path", help="Optional custom URL path prefix, e.g. /relay (or RELAY_BASE_PATH env).")
    serve_cmd.add_argument("--tunnel-path", help="Optional custom tunnel endpoint path (default: <base-path>/v1/tunnel).")
    serve_cmd.add_argument("--enroll-path", help="Optional custom enroll endpoint path (default: <base-path>/v1/enroll).")
    serve_cmd.add_argument("--default-slug", help="Optional default slug for single-host data routing under <base-path>/* (or RELAY_DEFAULT_SLUG env).")
    serve_cmd.add_argument("--listen", help="Bind HOST:PORT (default: 127.0.0.1:8080).")
    serve_cmd.add_argument("--tls-cert", help="Path to TLS certificate PEM file for direct HTTPS/WSS termination.")
    serve_cmd.add_argument("--tls-key", help="Path to TLS private key PEM file (must be paired with --tls-cert).")
    serve_cmd.add_argument("--tls-self-signed", action="store_true", help="Generate/load a persistent self-signed TLS certificate for direct HTTPS/WSS termination.")
    serve_cmd.add_argument("--data-dir", help="Directory for zero-config relay-state.json (volume mode).")
    serve_cmd.add_argument("--config", help="Path to read-only declarative relay.yaml (static mode).")
    serve_cmd.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="Allow HTTP without X-Forwarded-Proto: https (only permitted on loopback bind addresses).",
    )
    serve_cmd.add_argument(
        "--no-trust-proxy-headers",
        action="store_true",
        help="Do not trust X-Forwarded-Proto / X-Forwarded-For from an upstream reverse proxy.",
    )
    serve_cmd.add_argument("--max-streams", type=int, help="Max concurrent streams per tunnel (default: 64).")
    serve_cmd.add_argument("--max-body-bytes", type=int, help="Max request body bytes (default: 33554432).")
    serve_cmd.add_argument("--stream-window-bytes", type=int, help="Per-stream flow-control window bytes (default: 524288).")
    serve_cmd.add_argument("--verbose", action="store_true", help="Enable debug logging.")

    token_cmd = sub.add_parser(
        "token-create",
        allow_abbrev=False,
        help="Generate a per-slug looper_rly_ token and its sha256 digest for static relay.yaml.",
    )
    token_cmd.add_argument("--slug", required=True, help="Target subdomain slug.")
    token_cmd.add_argument("--json", action="store_true", help="Print JSON output.")

    list_cmd = sub.add_parser("list", allow_abbrev=False, help="List registered tunnels.")
    list_cmd.add_argument("--data-dir", help="Volume state directory (default: RELAY_DATA_DIR or ~/.looper/relay).")
    list_cmd.add_argument("--config", help="Static relay.yaml path.")
    list_cmd.add_argument("--json", action="store_true", help="Print JSON output.")

    revoke_cmd = sub.add_parser("revoke", allow_abbrev=False, help="Revoke a registered tunnel slug (volume mode).")
    revoke_cmd.add_argument("--slug", required=True, help="Slug to revoke.")
    revoke_cmd.add_argument("--data-dir", help="Volume state directory (default: RELAY_DATA_DIR or ~/.looper/relay).")
    revoke_cmd.add_argument("--json", action="store_true", help="Print JSON output.")

    rotate_cmd = sub.add_parser(
        "rotate-join-secret",
        allow_abbrev=False,
        help="Rotate the enrollment join secret without disrupting existing tunnels (volume mode).",
    )
    rotate_cmd.add_argument("--data-dir", help="Volume state directory (default: RELAY_DATA_DIR or ~/.looper/relay).")
    rotate_cmd.add_argument("--domain", help="Relay domain for formatting the printed join command.")
    rotate_cmd.add_argument("--base-path", help="Optional custom URL path prefix for formatting the printed join command.")
    rotate_cmd.add_argument("--tunnel-path", help="Optional custom tunnel endpoint path for formatting the printed join command.")
    rotate_cmd.add_argument("--json", action="store_true", help="Print JSON output.")

    join_cmd = sub.add_parser(
        "join-command",
        allow_abbrev=False,
        help="Print a copyable `loopercli remote-access relay-join` command.",
    )
    join_cmd.add_argument("--data-dir", help="Volume state directory (default: RELAY_DATA_DIR or ~/.looper/relay).")
    join_cmd.add_argument("--domain", help="Relay domain (default: RELAY_DOMAIN env).")
    join_cmd.add_argument("--control-host", help="Optional control host (default: relay.<domain>).")
    join_cmd.add_argument("--base-path", help="Optional custom URL path prefix (default: RELAY_BASE_PATH env).")
    join_cmd.add_argument("--tunnel-path", help="Optional custom tunnel endpoint path.")
    join_cmd.add_argument("--slug", default="<your-slug>", help="Slug placeholder or target slug.")
    join_cmd.add_argument(
        "--rotate",
        action="store_true",
        help="Rotate the join secret and include the newly generated secret in the command.",
    )
    join_cmd.add_argument("--json", action="store_true", help="Print JSON output.")


def _add_provider_pool_parser(commands: argparse._SubParsersAction) -> None:
    pool = commands.add_parser(
        "provider-pool",
        allow_abbrev=False,
        help="Manage multi-account OAuth login pools for CLI runtimes (agy, claude-code, codex, grok).",
    )
    sub = pool.add_subparsers(dest="pool_command", required=True)

    list_cmd = sub.add_parser("list", allow_abbrev=False, help="List pooled login accounts and quota status.")
    list_cmd.add_argument("--provider", help="Filter by provider ID (e.g. prov-agy-login).")
    list_cmd.add_argument("--json", action="store_true", help="Output JSON.")
    _add_location_flags(list_cmd)

    import_cmd = sub.add_parser("import-host", allow_abbrev=False, help="Import the host machine's active login.")
    import_cmd.add_argument("--provider", required=True, help="OAuth provider ID (e.g. prov-agy-login).")
    import_cmd.add_argument("--label", help="Display label for the account.")
    import_cmd.add_argument("--priority", type=int, default=100, help="Selection priority (lower runs first).")
    import_cmd.add_argument("--json", action="store_true", help="Output JSON.")
    _add_location_flags(import_cmd)

    login_cmd = sub.add_parser(
        "login",
        allow_abbrev=False,
        help="Sign in an additional account in an isolated temp home without touching host Keychain.",
    )
    login_cmd.add_argument("--provider", required=True, help="OAuth provider ID (e.g. prov-agy-login).")
    login_cmd.add_argument("--label", help="Display label for the account.")
    login_cmd.add_argument("--priority", type=int, default=100, help="Selection priority (lower runs first).")
    login_cmd.add_argument("--no-browser", action="store_true", help="Pass --no-browser when supported (agy).")
    login_cmd.add_argument("--json", action="store_true", help="Output JSON.")
    _add_location_flags(login_cmd)

    poll_cmd = sub.add_parser("poll", allow_abbrev=False, help="Poll real-time quota windows for pooled accounts.")
    poll_cmd.add_argument("--provider", help="Filter by provider ID.")
    poll_cmd.add_argument("--account", help="Poll one account ID.")
    poll_cmd.add_argument("--json", action="store_true", help="Output JSON.")
    _add_location_flags(poll_cmd)

    update_cmd = sub.add_parser("update", allow_abbrev=False, help="Update a pooled account's label, priority or status.")
    update_cmd.add_argument("account_id", help="Pooled account ID.")
    update_cmd.add_argument("--label", help="New display label.")
    update_cmd.add_argument("--priority", type=int, help="New priority (lower runs first).")
    update_cmd.add_argument("--status", choices=("active", "paused"), help="New status.")
    update_cmd.add_argument("--json", action="store_true", help="Output JSON.")
    _add_location_flags(update_cmd)

    clear_cmd = sub.add_parser("clear-cooldown", allow_abbrev=False, help="Clear rate-limit cooldowns for an account.")
    clear_cmd.add_argument("account_id", help="Pooled account ID.")
    clear_cmd.add_argument("--quota-group", choices=("all", "gemini", "3p"), help="Optional single quota group.")
    clear_cmd.add_argument("--json", action="store_true", help="Output JSON.")
    _add_location_flags(clear_cmd)

    remove_cmd = sub.add_parser("remove", allow_abbrev=False, help="Remove a pooled account and wipe its credentials.")
    remove_cmd.add_argument("account_id", help="Pooled account ID.")
    remove_cmd.add_argument("--json", action="store_true", help="Output JSON.")
    _add_location_flags(remove_cmd)


def _add_env_parser(commands: argparse._SubParsersAction) -> None:
    env_cmd = commands.add_parser(
        "env",
        allow_abbrev=False,
        help="Manage remote execution hosts, run `looper env doctor`, and reap orphan instances.",
        description=(
            "Register named execution hosts (local, ssh_devbox, container_runner, recipe), "
            "run 6-point remote environment diagnostics, and clean up orphaned workspace instances."
        ),
    )
    sub = env_cmd.add_subparsers(dest="env_command", required=True)

    host_cmd = sub.add_parser("host", allow_abbrev=False, help="Register, list, or remove named execution hosts.")
    host_sub = host_cmd.add_subparsers(dest="env_host_command", required=True)

    host_add = host_sub.add_parser("add", allow_abbrev=False, help="Register or update a named execution host.")
    host_add.add_argument("name", help="Unique host name used with `--on <name>`.")
    host_add.add_argument(
        "--kind",
        required=True,
        choices=("local", "ssh_devbox", "container_runner", "recipe"),
        help="Execution host driver kind.",
    )
    host_add.add_argument("--ssh-host", default="", help="SSH destination (user@host or SSH alias).")
    host_add.add_argument("--ssh-port", type=int, help="Optional SSH port (1..65535).")
    host_add.add_argument("--ssh-config", default="", help="Optional custom SSH config file (-F).")
    host_add.add_argument("--identity-file", default="", help="Optional SSH private key file (-i).")
    host_add.add_argument("--proxy-jump", default="", help="Optional SSH ProxyJump hop(s) (-J).")
    host_add.add_argument(
        "--transport-wrapper",
        default="",
        help="Optional custom transport wrapper command prefix (quoted argv tokens, direct exec).",
    )
    host_add.add_argument("--remote-workdir", default="", help="Default remote working directory.")
    host_add.add_argument("--container-image", default="", help="OCI container image for container_runner.")
    host_add.add_argument("--max-concurrent-runs", type=int, default=4, help="Max concurrent runs (1..64).")
    host_add.add_argument(
        "--no-broker-tunnel",
        action="store_true",
        help="Do not require a Credential Broker tunnel (local hosts only recommended).",
    )
    host_add.add_argument("--json", action="store_true", help="Output JSON.")
    _add_location_flags(host_add)

    host_list = host_sub.add_parser("list", allow_abbrev=False, help="List registered execution hosts.")
    host_list.add_argument(
        "--kind",
        choices=("local", "ssh_devbox", "container_runner", "recipe"),
        help="Optional filter by host_kind.",
    )
    host_list.add_argument("--json", action="store_true", help="Output JSON.")
    _add_location_flags(host_list)

    host_rm = host_sub.add_parser("remove", allow_abbrev=False, help="Remove a registered execution host.")
    host_rm.add_argument("name", help="Execution host name or host_id.")
    host_rm.add_argument("--json", action="store_true", help="Output JSON.")
    _add_location_flags(host_rm)

    doc_cmd = sub.add_parser(
        "doctor",
        allow_abbrev=False,
        help="Run 6-point diagnostics (SSH, toolchain, Broker tunnel, disk, hooks, orphans).",
    )
    doc_cmd.add_argument("--host", default="local", help="Target host name or host_id (default: local).")
    doc_cmd.add_argument("--project", help="Optional project ID to validate workspace hooks.")
    doc_cmd.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    _add_location_flags(doc_cmd)

    reap_cmd = sub.add_parser(
        "reap",
        allow_abbrev=False,
        help="Scan and reap orphaned remote workspace environment instances.",
    )
    reap_cmd.add_argument("--host", help="Optional host name or host_id filter.")
    reap_cmd.add_argument("--all", dest="reap_all", action="store_true", help="Scan all hosts.")
    reap_cmd.add_argument("--stale-minutes", type=int, default=60, help="Stale age threshold in minutes (default 60).")
    reap_cmd.add_argument("--dry-run", action="store_true", help="Report orphan candidates without destroying them.")
    reap_cmd.add_argument("--force", action="store_true", help="Bypass retry backoff and reap immediately.")
    reap_cmd.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    _add_location_flags(reap_cmd)


def _run_env_command(args: argparse.Namespace) -> int:
    import asyncio
    from . import ops_config
    from .db import connection, execution_hosts as db_execution_hosts, projects as db_projects
    from .agents import env_doctor, env_provider, env_reaper, remote_exec

    async def _execute() -> int:
        root, _warning = ops_config.runtime_root(getattr(args, "runtime_root", None))
        loaded = ops_config.load(
            ops_config.Flags(runtime_root=str(root), config=getattr(args, "config", None))
        )
        dsn = loaded.database_url
        if not dsn:
            print("error: database.url is not configured; run `looper config init-ops` first", file=sys.stderr)
            return 1
        await connection.init_pool(dsn)
        try:
            as_json = bool(getattr(args, "json", False))
            if args.env_command == "host":
                if args.env_host_command == "add":
                    recipe_cfg: dict[str, Any] = {}
                    if getattr(args, "ssh_port", None) is not None:
                        recipe_cfg["ssh_port"] = int(args.ssh_port)
                    if getattr(args, "ssh_config", ""):
                        recipe_cfg["ssh_config_file"] = str(args.ssh_config).strip()
                    if getattr(args, "identity_file", ""):
                        recipe_cfg["identity_file"] = str(args.identity_file).strip()
                    if getattr(args, "proxy_jump", ""):
                        recipe_cfg["proxy_jump"] = str(args.proxy_jump).strip()
                    if getattr(args, "transport_wrapper", ""):
                        recipe_cfg["transport_wrapper"] = list(
                            env_provider.validate_transport_wrapper(args.transport_wrapper)
                        )
                    if args.kind == "ssh_devbox" or args.ssh_host:
                        env_provider.validate_ssh_host(args.ssh_host)
                        env_provider.parse_ssh_transport_options(recipe_cfg)
                    if args.kind == "container_runner":
                        env_provider.validate_container_image(args.container_image)
                    remote_workdir = args.remote_workdir
                    if remote_workdir:
                        remote_workdir = env_provider.validate_remote_workdir(remote_workdir)
                    saved = await db_execution_hosts.upsert_host(
                        name=args.name,
                        host_kind=args.kind,
                        ssh_host=args.ssh_host,
                        remote_workdir=remote_workdir,
                        container_image=args.container_image,
                        recipe_config_json=recipe_cfg,
                        broker_tunnel_required=not bool(args.no_broker_tunnel),
                        max_concurrent_runs=int(args.max_concurrent_runs),
                    )
                    if as_json:
                        print(json.dumps({"ok": True, "host": saved}, indent=2, ensure_ascii=False))
                    else:
                        print(f"Registered execution host {saved['name']} ({saved['host_id']}, kind={saved['host_kind']}).")
                    return 0

                if args.env_host_command == "list":
                    hosts = await db_execution_hosts.list_hosts(host_kind=args.kind)
                    remote_enabled = await db_execution_hosts.is_remote_execution_enabled()
                    if as_json:
                        print(
                            json.dumps(
                                {"ok": True, "remote_execution_enabled": remote_enabled, "hosts": hosts},
                                indent=2,
                                ensure_ascii=False,
                            )
                        )
                    else:
                        print(f"remote_execution.enabled = {str(remote_enabled).lower()}")
                        if not hosts:
                            print("No execution hosts registered.")
                        for h in hosts:
                            target = h["ssh_host"] or h["container_image"] or h["remote_workdir"] or "-"
                            print(
                                f"- {h['name']} ({h['host_id']}) kind={h['host_kind']} "
                                f"target={target} doctor={h['last_doctor_status']}"
                            )
                    return 0

                # remove
                deleted = await db_execution_hosts.delete_host(args.name)
                if not deleted:
                    print(f"error: execution host not found: {args.name}", file=sys.stderr)
                    return 1
                if as_json:
                    print(json.dumps({"ok": True, "deleted": True, "name": args.name}, indent=2))
                else:
                    print(f"Removed execution host {args.name}.")
                return 0

            if args.env_command == "doctor":
                project_work_dir = None
                if args.project:
                    proj = await db_projects.get_project(args.project)
                    if proj is None:
                        print(f"error: project not found: {args.project}", file=sys.stderr)
                        return 1
                    project_work_dir = str(proj.get("work_dir") or "")
                report = await env_doctor.run_env_doctor(
                    host_ref=args.host,
                    project_id=args.project,
                    project_work_dir=project_work_dir,
                    persist=True,
                )
                if as_json:
                    print(json.dumps(report, indent=2, ensure_ascii=False))
                else:
                    checks = report["checks"]
                    n_pass = sum(1 for c in checks if c["status"] == "pass")
                    n_warn = sum(1 for c in checks if c["status"] == "warn")
                    n_fail = sum(1 for c in checks if c["status"] == "fail")
                    print(
                        f"looper env doctor [{report['host_name']} / {report['host_kind']}]: "
                        f"{report['status'].upper()} ({n_pass} pass, {n_warn} warn, {n_fail} fail; {report['duration_ms']}ms)"
                    )
                    for chk in checks:
                        print(f"  [{chk['status'].upper():4s}] {chk['check_id']}: {chk['summary']}")
                        if chk.get("fix_hint"):
                            print(f"         fix: {chk['fix_hint']}")
                return 0 if report["status"] != "fail" else 1

            # reap
            host_id = None
            if args.host and not getattr(args, "reap_all", False):
                host_row = await db_execution_hosts.get_host(args.host)
                if host_row is None:
                    print(f"error: execution host not found: {args.host}", file=sys.stderr)
                    return 1
                host_id = host_row["host_id"]
            report = await env_reaper.reap_orphan_instances(
                host_id=host_id,
                stale_minutes=args.stale_minutes,
                trigger_reason="operator_manual",
                dry_run=bool(args.dry_run),
                force=bool(args.force),
            )
            if as_json:
                print(json.dumps(report, indent=2, ensure_ascii=False))
            else:
                mode = "DRY-RUN" if report["dry_run"] else "REAP"
                print(
                    f"looper env reap ({mode}): scanned={report['scanned']} "
                    f"reaped={report['reaped']} failed={report['failed']} "
                    f"skipped={report['skipped']} escalated={report['escalated']}"
                )
            return 0 if report["failed"] == 0 else 1
        except (env_provider.EnvProviderError, remote_exec.RemoteExecutionError, remote_exec.RemoteHostNotFoundError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        finally:
            await connection.close_pool()

    return asyncio.run(_execute())


def _add_service_parser(commands: argparse._SubParsersAction) -> None:
    service = commands.add_parser(
        "service",
        allow_abbrev=False,
        help="Run `looper serve` as a background service: started at login and again after a crash.",
        description=(
            "Run `looper serve` as a background service: a launchd LaunchAgent on macOS, a systemd user unit on "
            "Linux. It starts at login, starts again after a crash, and logs to <runtime root>/logs/serve.log."
        ),
    )
    service_commands = service.add_subparsers(dest="service_command", required=True)
    install = service_commands.add_parser(
        "install", allow_abbrev=False, help="Install (or update) the service and start it.",
        description=(
            "Write the unit and (re)start the service, then wait until it serves. The unit runs this looper in the "
            "current directory with the ops file and the runtime root (absolute --config and --runtime-root; "
            "--port when given, else the installed unit's port when server.port is unset), and with the variables "
            "it needs copied from this environment: PATH, locale, "
            "time zone, proxy and certificate settings, the runtimes' directories and logins (CLAUDE_CONFIG_DIR, "
            "CODEX_HOME, GROK_HOME, ANTHROPIC_API_KEY and the others an agent gets), LOOPER_TELEGRAM_BOT_TOKEN, and "
            "each --env NAME. No deployment setting is copied: the ops file names it (run `looper config init-ops` "
            "first). The unit file is private (mode 0600) because it can hold API keys. Running it again updates "
            "the unit and restarts the service."
        ),
    )
    install.add_argument("--port", type=int,
                         help="Port for `looper serve`, written into the unit (default: the ops file's, else 8767).")
    _add_location_flags(install)
    probe = service_commands.add_parser(
        "probe", allow_abbrev=False,
        help="Check once whether the service answers and alert through Lark when it has not for a while "
             "(run by the probe unit every minute).",
    )
    probe.add_argument("--port", type=int, help="Port to check (default: the ops file's server.port, else 8767).")
    _add_location_flags(probe)
    install.add_argument("--env", action="append", default=[], metavar="NAME",
                         help="Also copy this environment variable into the unit (repeatable).")
    restart = service_commands.add_parser(
        "restart", allow_abbrev=False, help="Stop and start the service; wait until it serves.")
    for command in (install, restart):
        command.add_argument("--timeout", type=float, default=120.0,
                             help="Seconds to wait for the service to answer (default 120).")
    upgrade = service_commands.add_parser(
        "upgrade", allow_abbrev=False, help="Plan, drain, install and restart the changed components.")
    upgrade.add_argument("--dry-run", action="store_true", help="Print the upgrade plan only.")
    upgrade.add_argument("--full-sync", action="store_true",
                         help="Run the dependency sync while the service is stopped even when the target's "
                              "lock and environment match (default off).")
    upgrade.add_argument("--backup-before-stop", action="store_true",
                         help="Take a verified migration backup before draining (default off). Writes after its "
                              "snapshot are absent; reuse expires after 15 minutes. Registry upgrades still back up at startup.")
    upgrade.add_argument("--skip-ops-check", action="store_true",
                         help="Do not check the service's ops file with the target's own reader before draining "
                              "(default off). Use only when the target is too old to offer that check.")
    upgrade.add_argument("--to", metavar="REF_OR_WHEEL", help="Target Git ref (default origin/main) or wheel path.")
    upgrade.add_argument("--start-timeout", "--timeout", dest="timeout", type=float, default=300.0,
                         metavar="SECONDS", help="Seconds to wait for the restarted service to answer (default 300).")
    upgrade.add_argument("--turns-timeout", type=float, default=180.0,
                         help="Seconds to wait once only turns block a control-plane upgrade; "
                              "resets if a non-keepable run reappears (default 180, capped by --drain-timeout).")
    upgrade.add_argument("--preflight-wait", type=float, default=0.0,
                         help="With --no-force on a control-plane upgrade, wait for non-keepable runs "
                              "before draining, polling every 15 seconds (default 0, disabled).")
    upgrade.add_argument("--drain-runs", action="store_true",
                         help="Wait for all active runs (including keepable runs) to reach a step boundary "
                              "before stopping (default off).")
    restart.add_argument("--drain", action="store_true", help="Drain active runs before restarting.")
    for command in (upgrade, restart):
        command.add_argument("--drain-timeout", type=float, default=1200.0,
                             help="Seconds to drain before stopping (default 1200).")
        command.add_argument("--no-force", action="store_true", help="Cancel the drain at its deadline.")
    status = service_commands.add_parser(
        "status", allow_abbrev=False,
        help="Show whether the service is installed and running, its PID, last exit and log, and POST /api/v1/system/status.",
        description="Exits 0 when the service runs and answers on its port, else 1.")
    uninstall = service_commands.add_parser(
        "uninstall", allow_abbrev=False, help="Stop the service and remove its unit.")
    for command in (install, restart, upgrade, status, uninstall):
        command.add_argument("--label", default="com.looper.serve",
                             help="Service name: the launchd label or systemd unit name (default com.looper.serve).")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    args = parser.parse_args(argv)
    subcommand = next((value for name, value in vars(args).items() if name.endswith("_command")), None)
    if (code := task_manager_guard(args.command, subcommand, hook=getattr(args, "hook", False),
                                   task=getattr(args, "task", None))) is not None:
        return code
    if args.command == "version":
        payload = {"ok": True, "schema_version": "looper_version_v0", "name": "looper", "version": __version__}
        print(json.dumps(payload, indent=2) if args.format == "json" else f"looper {__version__}")
        return 0
    if args.command == "auth":
        from .agents import auth_commands
        from .ops_config import runtime_root

        root, warning = runtime_root(args.runtime_root)
        if warning:
            print(f"warning: {warning}", file=sys.stderr)
        if args.auth_command == "set-password":
            if args.generate:
                if os.environ.get(child_env.AGENT_RUN_ENV):
                    print("error: looper auth set-password --generate is the operator's own; run it in your own "
                          "terminal", file=sys.stderr)
                    return 4
                return auth_commands.generate_password(root, args.user)
            return auth_commands.set_password(root, args.user or "admin")
        if args.auth_command == "show-password":
            if os.environ.get(child_env.AGENT_RUN_ENV):
                print("error: looper auth show-password is the operator's own; run it in your own terminal",
                      file=sys.stderr)
                return 4
            return auth_commands.show_password(root)
        return (auth_commands.clear_password(root) if args.auth_command == "clear-password"
                else auth_commands.sign_out_everywhere(root))
    if args.command == "dashboard":
        if os.environ.get(child_env.AGENT_RUN_ENV):
            print("error: looper dashboard is the operator's own; run it in your own terminal", file=sys.stderr)
            return 4
        from .agents import dashboard_commands
        from .ops_config import runtime_root

        root, warning = runtime_root(args.runtime_root)
        if warning:
            print(f"warning: {warning}", file=sys.stderr)
        return dashboard_commands.run(root, show=args.print_link)
    if args.command == "doctor":
        from .agents.self_check import doctor

        ops = _load_ops(args)
        return 1 if ops is None else doctor(ops)
    if args.command == "config":
        return _init_ops(args)
    if args.command == "service":
        return _service(args)
    if args.command == "browser":
        from .agents.browser import cli_commands as browser_cli_commands

        return browser_cli_commands.run(args)
    if args.command in ("desktop-service", "desktop"):
        from .agents.browser.desktop import cli_commands as desktop_service_commands

        return desktop_service_commands.run(args)
    if args.command == "relay":
        from .relay import cli_commands as relay_commands

        return relay_commands.run(args)
    if args.command == "provider-pool":
        from .agents import pool_cli

        return pool_cli.run(args)
    if args.command == "env":
        return _run_env_command(args)
    if args.command == "msgflow":
        from .agents import msgflow_commands

        return msgflow_commands.run(args, _load_ops)
    if args.command == "ledger":
        from .agents import ledger_commands

        return ledger_commands.run(args, _load_ops)
    if args.command == "leads":
        from .agents import leads_commands

        return leads_commands.run(args, _load_ops)
    if args.command == "knowledge":
        from .agents import knowledge_commands

        return knowledge_commands.run(args, _load_ops)
    if args.command == "memory":
        from .agents import memory_commands

        return memory_commands.run(args, _load_ops)
    if args.command == "decisions":
        from .agents import decision_commands

        return decision_commands.run(args, _load_ops)
    if args.command == "profile":
        from .agents import profile_commands

        return profile_commands.show(args)
    if args.command == "claude-code":
        from .agents import claude_code_entry

        return claude_code_entry.run(args)
    if args.command == "mcp-server":
        from .agents import mcp_server

        return mcp_server.main()
    # Imported here so that `looper version` and `--version` stay instant.
    from .agents.serve import serve_agent

    serve_agent(
        host=args.host,
        port=args.port,
        runtime_root=Path(args.runtime_root) if args.runtime_root else None,
        config=Path(args.config) if args.config else None,
        work_dir=Path.cwd(),
        verbose=args.verbose,
        skip_backup=args.skip_backup,
        tls_cert=Path(args.tls_cert) if args.tls_cert else None,
        tls_key=Path(args.tls_key) if args.tls_key else None,
        tls_self_signed=args.tls_self_signed,
    )
    return 0


def _load_ops(args: argparse.Namespace, port: int | None = None, *, require_database: bool = True) -> OpsConfig | None:
    """The ops settings for this command's --runtime-root, --config (and ``port``), with their warnings printed; None
    (the error printed) when they cannot be used."""
    from . import ops_config

    try:
        ops = ops_config.load(ops_config.Flags(runtime_root=args.runtime_root, config=args.config, port=port),
                              require_database=require_database)
    except ops_config.OpsConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    for warning in ops.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    return ops


def _init_ops(args: argparse.Namespace) -> int:
    from . import ops_config

    try:
        ops, notes = ops_config.init_file(ops_config.Flags(runtime_root=args.runtime_root, config=args.config))
    except (ops_config.OpsConfigError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    lines = [f"wrote {ops.path} (mode 0600); `looper serve` reads it at every start"]
    lines += ["  values taken (not shown):", *(f"    {note}" for note in notes)] if notes else []
    print("\n".join(lines))
    return 0


def _service(args: argparse.Namespace) -> int:
    if os.environ.get("LOOPER_CONTAINER") == "1":
        print("error: looper service requires a host service manager. Use docker compose up, stop, restart or logs. "
              "See https://github.com/foolzzz/looper/blob/main/docs/deploy/docker.md", file=sys.stderr)
        return 1
    if args.service_command == "probe":
        from .agents import probe

        ops = _load_ops(args, port=args.port, require_database=False)
        if ops is None:
            return 1
        try:
            return probe.run(ops, ops.runtime_root)
        except OSError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    from .agents import service

    host = service.Host.current()
    try:
        if args.service_command == "install":
            ops = _load_ops(args, port=args.port)
            if ops is None:
                return 1
            print(service.install(host, ops, label=args.label, port=args.port, extra_env=args.env,
                                  timeout=args.timeout))
        elif args.service_command == "upgrade":
            print(service.upgrade(host, label=args.label, to=args.to, dry_run=args.dry_run,
                                  timeout=args.timeout, drain_timeout=args.drain_timeout,
                                  turns_timeout=args.turns_timeout, no_force=args.no_force,
                                  preflight_wait=args.preflight_wait, backup_before_stop=args.backup_before_stop,
                                  skip_ops_check=args.skip_ops_check, full_sync=args.full_sync,
                                  drain_runs=args.drain_runs))
        elif args.service_command == "restart":
            print(service.restart(host, label=args.label, timeout=args.timeout, drain=args.drain,
                                  drain_timeout=args.drain_timeout, no_force=args.no_force))
        elif args.service_command == "uninstall":
            print(service.uninstall(host, label=args.label))
        else:
            code, report = service.status(host, label=args.label)
            print(report)
            return code
    except (service.ServiceError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
