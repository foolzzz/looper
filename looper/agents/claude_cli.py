"""Helpers for running the Claude Code CLI as a subprocess and recording its runs."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from uuid import uuid4

from . import failures, live_runs, output_gate, proc_tree
from .live_runs import LiveRun
from .run_usage import CostStatus, Price, Usage, compaction, reported_totals, request_context, request_tokens, run_usage, turn_tokens
from .system_prompt_mode import SystemPromptMode

if TYPE_CHECKING:
    from .mode_selection import ChoiceSource
    from ..db.llm_records import RecordStatus
    from .profile_registry import ProviderSpec
    from .agent_settings import Launch
    from .knowledge import AgentKnowledge
    from .library import AgentLibrary
    from .runtimes import RunCost, RuntimeAdapter, StopMethod
    from .runtimes.cancel import TurnCancel
    from .runtimes.pricing import RunSpend
    from .system_prompt import SystemPrompt

logger = logging.getLogger(__name__)

# A resumed session's totals fell and the turn's own output is this small a part of the reported total: see
# ``ResidentClaude._reset_usage``.
_RESET_OUTPUT_FACTOR = 4
_RESET_OUTPUT_MARGIN = 2000


# --- What an agent's Claude Code loads ---
#
# An agent sees what Looper composes and the project's own CLAUDE.md, not the
# personal Claude Code configuration of whoever runs Looper. Verified against
# Claude Code 2.1.285:
# - "--setting-sources project" leaves out the user and local settings and,
#   with them, user and local memory (~/.claude/CLAUDE.md and its @imports,
#   CLAUDE.local.md), user hooks, skills, custom agents, output styles,
#   plugins (their skills, agents and hooks too) and user MCP servers. The
#   project's .claude/settings.json and its CLAUDE.md still load.
# - "--strict-mcp-config" also drops MCP servers from other sources, such as
#   claude.ai connectors.
# - Claude Code reads CLAUDE.md, .claude/CLAUDE.md and .claude/rules/ in every
#   directory from the working directory up to "/" as project memory, so a
#   directory under $HOME still loads ~/.claude/CLAUDE.md; "claudeMdExcludes"
#   leaves out everything above the repository.
# - Where a project has no CLAUDE.md of its own, Claude Code reads its AGENTS.md
#   files instead, from the same directories (its built-in default, the
#   "instructionFiles" setting "claude-md-or-agents-md"), so an AGENTS.md above
#   the repository came in too: "claudeMdExcludes" leaves those out as well. An
#   excluded CLAUDE.md does not keep the project's own AGENTS.md out
#   (runtimes.instructions).
# - "autoMemoryEnabled": false turns off the per-directory auto memory under
#   ~/.claude/projects/.
# - "crossSessionInbound": "refuse" turns away the messages the operator's
#   other Claude Code sessions send it (SendMessage over the local socket each
#   session listens on). Unset, Claude Code delivers one when both sessions
#   bypass permissions, as every agent but a Planner does. What an agent may
#   send to those sessions is in ``peer_args``.
# Authentication is unaffected. "--bare" and a separate CLAUDE_CONFIG_DIR were
# rejected: both lose the operator's login.
#
# What an agent has comes from the capability catalog instead
# (looper/agents/library.py): the plugins and skills installed for its role,
# globally or in its project, each a "--plugin-dir" (library_args). Verified against Claude Code 2.1.285: with
# the flags above, "--plugin-dir" in --print mode loads a plugin's skills
# (named <plugin>:<skill>), agents, commands and hooks; a plugin needs no more
# than a directory (a manifest names it). The operator's own hooks, such as a
# UserPromptSubmit hook in ~/.claude/settings.json, still do not run.
# The MCP servers installed for the run come in one "--mcp-config" file
# (looper/agents/mcp.py). Verified against Claude Code 2.1.285 in --print
# stream-json mode with the flags above: a file {"mcpServers": {<name>:
# {"type": "stdio", "command", "args", "env"} or {"type": "http" | "sse",
# "url", "headers"}}} loads each server beside --strict-mcp-config (init lists
# it with source "dynamic", its tools as mcp__<name>__<tool>, and the model
# calls them without a prompt); --strict-mcp-config still drops every other
# source, claude.ai connectors and a plugin's own MCP servers (a --plugin-dir
# with .mcp.json) included, so a plugin's servers never load.

# Names this flag set in every run's record (prompt_layers.isolation); change
# it whenever the flags change.
ISOLATION_ID = "personal-config-off/v3"


def repository_root(directory: Path) -> Path:
    """The nearest directory at or above ``directory`` holding ``.git``; ``directory`` without one."""
    for candidate in (directory, *directory.parents):
        if (candidate / ".git").exists():
            return candidate
    return directory


def _outside_memory(cwd: Path, *, repository: bool = True) -> list[str]:
    """The memory files Claude Code would read from outside the project.

    That is, from every directory above the repository root (the work
    directory itself when it is not in a repository, or with ``repository``
    False), and the operator's user memory wherever the repository is.
    """
    patterns: list[str] = []

    def add(directory: Path, *names: str) -> None:
        base = str(directory).rstrip("/")
        for name in names:
            if (pattern := f"{base}/{name}") not in patterns:
                patterns.append(pattern)

    # Both spellings of a path through a symbolic link.
    for directory in dict.fromkeys((cwd.absolute(), cwd.resolve())):
        for parent in (repository_root(directory) if repository else directory).parents:
            add(parent, "CLAUDE.md", ".claude/CLAUDE.md", ".claude/rules/**", "AGENTS.md", ".claude/AGENTS.md")
    config_dirs = [Path.home() / ".claude"]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        config_dirs.append(Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser())
    for config_dir in config_dirs:
        add(config_dir.absolute(), "CLAUDE.md", "rules/**", "AGENTS.md")
    return patterns


def clear_private_settings(runtime_root: Path) -> int:
    """Discard regenerated settings, including old versions that persisted upstream credentials."""
    directory = runtime_root / '.local/prompts/claude-settings'
    removed = 0
    for path in directory.iterdir() if directory.exists() else ():
        if path.is_file() or path.is_symlink():
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def _private_settings_file(settings_dir: Path, content: str) -> Path:
    """Atomically write content-addressed launch settings, readable only by their owner."""
    settings_dir = settings_dir.absolute()
    settings_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = settings_dir / f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}.json"
    fd, temporary = tempfile.mkstemp(prefix=".settings-", dir=settings_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(content)
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return target


def operator_settings_args(settings_dir: Path, content: Mapping[str, Any]) -> list[str]:
    """The ``--settings`` file of a task Manager's direct session: ``content`` (``task_manager_sandbox``) as private,
    content-addressed JSON, so the file's name changes when any pinned value does."""
    return ["--settings", str(_private_settings_file(
        settings_dir, json.dumps(content, ensure_ascii=False, separators=(",", ":"))))]


def isolation_args(cwd: str | os.PathLike[str], *, env: dict[str, str] | None = None,
                   settings_dir: Path | None = None, sealed: bool = False,
                   hooks: dict[str, Any] | None = None,
                   sandbox: Mapping[str, Any] | None = None,
                   read_deny: Sequence[str] = ()) -> list[str]:
    """The flags that keep the operator's personal Claude Code configuration out of an agent run in ``cwd``.

    Every agent's command carries them, so the agents cannot diverge. A run
    with no tools (the processor's) is ``sealed``: no settings file loads
    (``--setting-sources ""``), so no project's hooks, every hook is off
    (``disableAllHooks``), and every ``CLAUDE.md`` and ``AGENTS.md`` above its
    directory is excluded even when the runtime root is in a checkout.
    Verified against Claude Code 2.1.328 in ``--print`` stream-json mode: a
    project's UserPromptSubmit hook that writes a file ran, with the prompt
    on its stdin, under ``--setting-sources project``, and ran under neither
    ``--setting-sources ""`` nor ``disableAllHooks``; a hook from the
    administrator's managed settings ran in each case (``disableAllHooks``
    does not turn those off).
    The explicit ``env`` pins runtime-owned variables over project settings;
    it carries only a local route token, never an upstream provider credential.
    The result depends only on those values, ``cwd`` and where the operator's
    configuration lives, so a resident agent's command stays the same between turns.
    ``hooks`` (the outbound review's, ``outbound_hook``) go in the settings, and then no settings file loads:
    verified against 2.1.329, under ``--setting-sources project`` a ``.claude/settings.json`` the run writes with
    ``disableAllHooks`` turns them off at once, and under ``--setting-sources ""`` it does not.
    ``sandbox`` (the Manager's optional shell sandbox, ``task_manager_sandbox.ShellSandbox.settings``) goes in the
    settings too, which then are a private file, and no settings file loads: a project's hooks run outside the
    sandbox. ``disableAllHooks`` would also turn off the outbound review's hook, so it is not used for this.
    ``read_deny`` adds Claude Code ``permissions.deny`` rules for sensitive runtime paths (such as the managed
    browser profile directory) and disables project setting sources so the workspace cannot weaken them.
    """
    settings: dict[str, Any] = {"autoMemoryEnabled": False,
                                "claudeMdExcludes": _outside_memory(Path(cwd), repository=not sealed),
                                "crossSessionInbound": "refuse", **({"disableAllHooks": True} if sealed else {})}
    if env is not None:
        settings["env"] = env
    if hooks is not None:
        settings["hooks"] = hooks
    if sandbox is not None:
        settings.update(sandbox)
    deny_rules: list[str] = []
    for raw_path in read_deny:
        clean = str(Path(raw_path).resolve()).rstrip("/")
        if not clean:
            continue
        for tool_name in ("Read", "Edit", "Write", "Glob", "Grep"):
            deny_rules.append(f"{tool_name}(/{clean})")
            deny_rules.append(f"{tool_name}(/{clean}/**)")
    if deny_rules:
        existing_perms = dict(settings.get("permissions") or {}) if isinstance(settings.get("permissions"), Mapping) else {}
        existing_deny = list(existing_perms.get("deny") or ())
        existing_perms["deny"] = list(dict.fromkeys((*existing_deny, *deny_rules)))
        settings["permissions"] = existing_perms
    content = json.dumps(settings, ensure_ascii=False, separators=(",", ":"))
    if env is not None or sandbox is not None:
        if settings_dir is None:
            raise ValueError("runtime settings with environment values require a private settings directory")
        content = str(_private_settings_file(settings_dir, content))
    elif deny_rules and settings_dir is not None:
        content = str(_private_settings_file(settings_dir, content))
    return [
        "--setting-sources", "" if sealed or hooks is not None or sandbox is not None or bool(deny_rules) else "project",
        "--strict-mcp-config",
        "--settings", content,
    ]


def library_args(library: AgentLibrary) -> list[str]:
    """The flags that load the items installed for an agent run: one ``--plugin-dir`` per plugin directory, and
    ``--mcp-config`` with the file of its MCP servers when it has any.

    Every agent's launch carries them (``agent_settings.Launch.args``), so the
    agents cannot diverge. The generated skill plugins come after the
    plugins: ``personal`` and then a project's own skills, ``project``.
    Verified against Claude Code 2.1.285 with the isolation flags above: the
    init event lists a generated plugin's skills as ``<plugin>:<name>``, the
    model invokes one with the Skill tool from a read-only directory, and two
    plugins of the same name both load, their skills listed under the one
    prefix.
    """
    return [*(arg for directory in library.plugin_dirs for arg in ("--plugin-dir", directory)),
            *(["--mcp-config", library.mcp_config] if library.mcp_config else [])]


def knowledge_args(knowledge: AgentKnowledge) -> list[str]:
    """The flags that mount a run's project knowledge: one ``--add-dir`` per directory.

    Every agent's launch carries them (``agent_settings.Launch.args``); only a
    task agent's launch has knowledge, so the Manager's adds nothing. Verified
    against Claude Code 2.1.285 with the isolation flags above: the agent reads
    files in an added directory, and a CLAUDE.md in it or above it is not
    loaded. ``--add-dir`` takes several values, so each directory gets its own.
    """
    return [arg for directory in knowledge.add_dirs for arg in ("--add-dir", directory)]


# --- What an agent may do ---
#
# The Manager, the Workers and the Reviewers have every tool but the ones that
# reach the operator's other Claude Code sessions (``peer_args``) and run without
# permission prompts (RFC decision 8): ``permission_args``. A Planner runs
# read-only (decision 8 as revised for the Planner, the Planner read-only RFC):
# ``read_only_args`` in their place. The flags reach every command through
# agent_settings.Launch.args, beside the library's. Verified against Claude
# Code 2.1.285 in --print mode with the isolation flags above and a
# --plugin-dir: with permission_args the init event reports permissionMode
# "bypassPermissions", and Bash, Write and a plugin skill that declares
# allowed-tools all run without a denial, where the default mode denies the
# Write and the skill. The isolation --settings (claudeMdExcludes,
# autoMemoryEnabled, crossSessionInbound) leave permissions alone. Since the
# Manager can run any command on this machine, the chat channels that reach it
# pass on only the senders they list (channels/allowlist.py).


def budget_args(max_budget_usd: float | None) -> list[str]:
    """The flag that caps one Claude Code process's spend, for an agent whose settings set one.

    Verified against Claude Code 2.1.285 in ``--print`` stream-json mode: Claude checks the cap after each
    API request, so a turn may overrun it by one request, and the turn that crosses it ends with a ``result``
    of subtype ``error_max_budget_usd`` and no reply text. The cap counts this process's spend only (not
    what a resumed session spent before), and every later turn of the process ends the same way at once.
    """
    if max_budget_usd is None:
        return []
    from .project_execution import format_usd

    return ["--max-budget-usd", format_usd(max_budget_usd)]


BUDGET_SUBTYPE = "error_max_budget_usd"
# Marks the result Looper ends a run with when it stops the run at its soft cap (``soft_cap_result``).
SOFT_CAP = "looper_soft_cap"
# Marks the result a user turn ends with when the user stopped it (``user_stop_result``).
USER_STOP = "looper_user_stop"


def budget_error(result_event: dict[str, Any] | None) -> str | None:
    """Why a run stopped at its spend cap (``--max-budget-usd``, or Looper's soft cap); None when it did not."""
    if not result_event or result_event.get("subtype") != BUDGET_SUBTYPE:
        return None
    errors = result_event.get("errors")
    detail = "; ".join(str(e) for e in errors) if isinstance(errors, list) and errors else "budget reached"
    if result_event.get(SOFT_CAP):
        return f"Looper stopped the run at its per-run spend cap: {detail}"
    return f"Claude Code stopped at its per-run spend cap (--max-budget-usd): {detail}"


# --- Looper's own per-run spend cap ---
#
# With a provider that Looper prices itself (runtimes.pricing), --max-budget-usd would count Claude's prices,
# so Looper adds up the run's usage events as they stream and stops the run once it is over its cap: a soft cap,
# since the request that crosses it is already made. A run stopped this way ends with ``soft_cap_result``, which
# ``budget_error`` reads like Claude Code's own. The stream carries the main loop's requests; a subagent's
# requests and Claude Code's side requests appear only in the result's totals, so they count toward the run's
# recorded cost (or leave it unknown for an inherited session) but not toward stopping it.


@dataclass(frozen=True)
class CapStop:
    """A run that went over its soft cap: the result it ends with, and what it spent until then."""

    result_event: dict[str, Any]
    usage: Usage


def soft_cap_result(spent: float, cap: float) -> dict[str, Any]:
    """The result a run stopped at its soft cap ends with."""
    from .project_execution import format_usd

    return {"type": "result", "subtype": BUDGET_SUBTYPE, "is_error": True, "result": "", SOFT_CAP: True,
            "errors": [f"${format_usd(spent)} at the provider's prices is over the ${format_usd(cap)} cap"]}


def user_stop_result() -> dict[str, Any]:
    """The result a user turn the user stopped ends with."""
    return {"type": "result", "subtype": "error_user_stop", "is_error": True, "result": "", USER_STOP: True,
            "errors": ["stopped by the user"]}


def _request_usage(event: dict[str, Any], requests: dict[Any, dict[str, Any]],
                   seen: set[str]) -> dict[str, Any] | None:
    """The internal usage event of the model request ``event`` ends, if it ends one.

    Verified against Claude Code 2.1.285 with ``--include-partial-messages``:
    each request streams a ``message_start`` (its model and its usage so far),
    a ``message_delta`` with the final usage and a ``message_stop``; an
    assistant event's usage is a snapshot with its output still at 0. The
    requests of the main loop and of each subagent (``parent_tool_use_id``)
    are told apart. Without partial events, assistant usage is the available
    observation. Message ids prevent replayed messages from being charged twice.
    """
    from .runtimes.pricing import usage_event

    key = event.get("parent_tool_use_id")
    if event.get("type") == "assistant" and key not in requests:
        message = event.get("message") if isinstance(event.get("message"), dict) else {}
        message_id = message.get("id")
        if isinstance(message_id, str) and message_id not in seen and isinstance(message.get("usage"), dict):
            seen.add(message_id)
            return usage_event(message.get("model"), request_tokens(message.get("usage")), parent_tool_use_id=key)
    if event.get("type") != "stream_event" or not isinstance(event.get("event"), dict):
        return None
    inner, key = event["event"], event.get("parent_tool_use_id")
    kind = inner.get("type")
    if kind == "message_start":
        message = inner.get("message") if isinstance(inner.get("message"), dict) else {}
        usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
        requests[key] = {"id": message.get("id"), "model": message.get("model"), "usage": dict(usage)}
    elif kind == "message_delta" and key in requests and isinstance(inner.get("usage"), dict):
        requests[key]["usage"].update({k: v for k, v in inner["usage"].items() if v is not None})
    elif kind == "message_stop" and key in requests:
        request = requests.pop(key)
        if isinstance(message_id := request["id"], str):
            if message_id in seen:
                return None
            seen.add(message_id)
        model = request["model"] if isinstance(request["model"], str) else None
        return usage_event(model, request_tokens(request["usage"]), parent_tool_use_id=key)
    return None


def permission_args() -> list[str]:
    """The flags that let an agent use every tool without asking; every launch but a Planner's or a consult's
    carries them."""
    return ["--dangerously-skip-permissions"]


# The permission mode of a run that must not change files (``read_only_args``): Claude Code 2.1.285's name for its
# default mode, pinned so that a project's settings (``permissions.defaultMode``) cannot loosen it, and with no one to
# answer its permission prompts, so that whatever would prompt is refused.
READ_ONLY_MODE = ("--permission-mode", "manual", "--permission-prompts", "none")
# The tools such a run does not have.
WRITE_TOOLS = ("Edit", "Write", "NotebookEdit")
# A consult has only these built-in reading tools, with no shell.
CONSULT_TOOLS = ("Read", "Glob", "Grep")
READ_ONLY_ALLOWED = ("Skill", "WebFetch", "WebSearch")
WEB_TOOLS = ("WebFetch", "WebSearch")
# How much of a refused call's input its record keeps.
DENIAL_INPUT_CHARS = 200


def mcp_rule(server: str) -> str:
    """The permission rule that allows every tool of the MCP server ``server``: Claude Code names its tools
    ``mcp__<server>__<tool>``, with each character of the server's name that is not a letter, a digit, ``_`` or
    ``-`` replaced by ``_``."""
    return "mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", server)


def read_only_args(library: AgentLibrary, *, cwd: str | os.PathLike[str], add_dirs: tuple[str, ...] = (),
                   web: bool = True) -> list[str]:
    """The flags of a run that must not change files (a Planner's, ``Launch.read_only``), in place of
    ``permission_args``: Claude Code's default permission mode, pinned and with no one to answer its prompts
    (``READ_ONLY_MODE``), so that in ``--print`` mode it refuses every tool call it would ask about; without the
    shell and file-editing tools (``WRITE_TOOLS``); and with what the run may use without asking: file reads and
    searches under its repository and ``add_dirs`` (knowledge and step worktrees), its skills, web reads and the
    MCP servers installed for it, Looper's own among them (``mcp_rule``).
    A plugin's own MCP servers never load
    (``--strict-mcp-config``), so none needs a rule.

    Read, Glob and Grep remain available to the model; Bash is removed so it cannot choose ``cat`` and abandon
    a document after a permission denial, or inherit a project's permission to run a writing shell command.
    """
    from .library import ItemKind

    servers = [mcp_rule(item.name) for item in library.items if item.kind is ItemKind.MCP]
    # A bare tool allow overrides Claude Code's outside-directory permission ask. Use absolute path rules
    # (the leading // is Claude Code's absolute-path syntax), limited to the repository and supplied directories.
    # Keep the lexical repository root only if it names the actual repository. A symlink inside an unrelated
    # repository must not grant that outer tree; its own spelling still allows documents through the link.
    real_root = repository_root(Path(cwd).resolve())
    spelling = Path(cwd).absolute()
    lexical_root = repository_root(spelling)
    if lexical_root.resolve() == real_root:
        spelling = lexical_root
    roots = dict.fromkeys((real_root, spelling,
                          *(root for path in add_dirs for root in (Path(path).resolve(), Path(path).absolute()))))
    paths = [re.sub(r"([\\*?\[\]{}()])", r"\\\1", root.as_posix().rstrip("/")) for root in roots]
    reads = [f"{tool}(/{path}/**)" for path in paths for tool in CONSULT_TOOLS]
    # A run without web (a research Planner's) has neither web tool, allowed or not.
    allowed = READ_ONLY_ALLOWED if web else tuple(tool for tool in READ_ONLY_ALLOWED if tool not in WEB_TOOLS)
    return [*READ_ONLY_MODE, "--disallowedTools",
            ",".join(("Bash", *WRITE_TOOLS, "EnterWorktree", *(() if web else WEB_TOOLS))),
            "--allowedTools", ",".join((*reads, *allowed, *servers))]


# The tools that reach the operator's other Claude Code sessions on this machine: ListAgents lists them (with a
# run's own subagents and teammates), SendMessage messages one by name or socket address, and a teammate by name.
LIST_PEERS = "ListAgents"
SEND_MESSAGE = "SendMessage"


def peer_args(agent_teams: bool) -> list[str]:
    """The flag that keeps an agent from reaching the operator's other Claude Code sessions: every launch carries it
    beside its permissions. It denies ListAgents, and SendMessage unless the run has agent teams
    (``Launch.agent_teams``), whose lead and teammates message each other with it; such a run can still message a
    session whose name or socket it knows, which only that session's own ``crossSessionInbound`` keeps out
    (``isolation_args`` sets it for Looper's own agents). A second ``--disallowedTools`` adds to a read-only run's.

    Verified against Claude Code 2.1.285 in ``--print`` stream-json mode with the isolation flags: the init event
    lists neither denied tool (a Planner's lists none of its denied tools either), a model asked to call
    ListAgents finds no such tool, and a run with agent teams starts a named teammate, messages it and gets its reply.
    """
    return ["--disallowedTools", ",".join((LIST_PEERS, *(() if agent_teams else (SEND_MESSAGE,))))]


# The flags of a run with no tools (the processor's), in place of its permissions, plugins, knowledge and MCP
# servers. Verified against Claude Code 2.1.328 in --print stream-json mode with the isolation flags: its init event
# lists 23 tools without --tools "" and none with it, 55 slash commands and 19 skills without
# --disable-slash-commands and none with it, and no MCP server (--strict-mcp-config, no --mcp-config); a
# transcript under ~/.claude/projects is written without --no-session-persistence and none with it. --tools takes
# several values, so a flag must follow its "". Claude Code's own built-in plugins are still listed (they add no
# tool, command or skill); its settings and hooks are sealed off by ``isolation_args(sealed=True)``. No permission
# prompt can be answered (READ_ONLY_MODE), though no tool is left to ask for one.
NO_TOOLS_ARGS = (*READ_ONLY_MODE, "--tools", "", "--disable-slash-commands", "--no-session-persistence")


def consult_args() -> list[str]:
    """The flags of a consult: ``--tools`` leaves only the built-in reading tools, the allow rule lets them run
    without a prompt, and Bash and the writing tools are refused besides. MCP tools are not allowed, so manual
    mode with no prompts refuses them. Not verified on a real run yet (2.1.285 lists ``--tools`` in its help).
    """
    tools = ",".join(CONSULT_TOOLS)
    return [*READ_ONLY_MODE, "--tools", tools, "--allowedTools", tools,
            "--disallowedTools", ",".join(("Bash", *WRITE_TOOLS))]


def permission_denials(result_event: dict[str, Any] | None) -> list[dict[str, str]]:
    """The tool calls Claude Code refused in a run, from its result's ``permission_denials``: each one's tool, its
    input (a Bash call's command), shortened to ``DENIAL_INPUT_CHARS``, and the id of its ``tool_use``."""
    denials = []
    for raw in (result_event or {}).get("permission_denials") or []:
        if not isinstance(raw, dict):
            continue
        tool_input = raw.get("tool_input") if isinstance(raw.get("tool_input"), dict) else {}
        shown = tool_input.get("command") if isinstance(tool_input.get("command"), str) else json.dumps(
            tool_input, ensure_ascii=False)
        denials.append({"tool": str(raw.get("tool_name") or "?"), "input": shown[:DENIAL_INPUT_CHARS],
                        "id": str(raw.get("tool_use_id") or "")})
    return denials


def system_prompt_args(prompt_file: Path, mode: SystemPromptMode = SystemPromptMode.APPEND) -> list[str]:
    """Append or replace the system prompt in ``prompt_file`` (``SystemPrompt.write_file``).

    By default Claude Code keeps the system prompt of a session's first
    request and sends it again on every resume, ignoring a changed file; the
    snapshot is turned off so that a restarted resident agent runs with the
    prompt its record names.
    """
    flag = "--system-prompt-file" if mode is SystemPromptMode.REPLACE else "--append-system-prompt-file"
    return [flag, str(prompt_file), "--system-prompt-snapshot", "off"]

_READ_CHUNK = 64 * 1024


async def iter_lines(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
    """Yield the stream's lines, each with its newline, with no length limit.

    ``StreamReader.readline()`` fails on lines longer than the reader's limit,
    and Claude's stream-json lines (the tool and skill list, large tool
    results) have no fixed bound. A final line without a newline is yielded
    as is.
    """
    pending = bytearray()
    # While the control plane cannot confirm its lock, nothing is read or handed on (output_gate): the persist
    # that follows would be refused and dropped. The child blocks on a full pipe instead. A kept run's stream
    # waits itself (``KeptStream.wait_at_gate``): it learns how much was read and not handed on yet.
    wait_at_gate = getattr(stream, "wait_at_gate", None)

    async def gate(held: int) -> None:
        await (output_gate.wait_open() if wait_at_gate is None else wait_at_gate(held))

    while True:
        await gate(len(pending))
        if not (chunk := await stream.read(_READ_CHUNK)):
            break
        search_from = len(pending)  # earlier bytes were already searched
        pending += chunk
        start = 0
        while (end := pending.find(b"\n", search_from)) != -1:
            await gate(len(pending) - start)
            yield bytes(pending[start:end + 1])
            start = search_from = end + 1
        del pending[:start]
    if pending:
        yield bytes(pending)


async def stream_events(stream: asyncio.StreamReader) -> AsyncIterator[dict[str, Any]]:
    """Claude's stream-json events on ``stream``, in order, each model request followed by its internal usage
    event (``_request_usage``); a line that is not a JSON object is skipped."""
    requests: dict[Any, dict[str, Any]] = {}
    seen: set[str] = set()
    async for raw_line in iter_lines(stream):
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            if blocked := prompt_block(event, ""):
                # Hooks can echo the full input; discard it before callbacks or run records see it.
                event["content"] = f"UserPromptSubmit operation blocked by hook: {blocked.reason}"
            yield event
            if (usage := _request_usage(event, requests, seen)) is not None:
                yield usage


async def write_user_turn(stdin: asyncio.StreamWriter, text: str, *, uuid: str | None = None) -> None:
    """One user message in Claude's stream-json input format; Claude keeps the ``uuid`` given."""
    message: dict[str, Any] = {"type": "user", "message": {"role": "user", "content": text}}
    if uuid is not None:
        message["uuid"] = uuid
    line = json.dumps(message, ensure_ascii=False)
    stdin.write(line.encode("utf-8") + b"\n")
    await stdin.drain()


def write_control(stdin: asyncio.StreamWriter, request: dict[str, Any]) -> str:
    """One control request in Claude's stream-json input format (the Agent SDK's); returns its ``request_id``.
    The caller drains ``stdin``."""
    request_id = str(uuid4())
    line = json.dumps({"type": "control_request", "request_id": request_id, "request": request}, ensure_ascii=False)
    stdin.write(line.encode("utf-8") + b"\n")
    return request_id


# How long a resident Claude may take to end its turn after an interrupt request before it is killed.
INTERRUPT_GRACE_SEC = 5.0
# Stay below the Manager's 60-second preparation settlement deadline.
RESERVED_INPUT_WAIT_SEC = 30.0
# How long a control request between turns may take to be answered, and how long the first one after the process
# started may (it queues behind the CLI's own startup).
CONTROL_TIMEOUT_SEC = 5.0
CONTROL_STARTUP_SEC = 30.0
_CONTROL_POLL_SEC = 0.25  # how often a waiting control request checks that its process still runs
# How long a stopping resident Claude may take to exit after its stdin closes before it is ended.
STOP_GRACE_SEC = 5.0
# How long the rest of an exited Claude's output may take to be read.
_DRAIN_SEC = 2.0
# How many events written between turns are kept for the turn Claude may run on its own next.
_BETWEEN_LIMIT = 2_000


# --- Which turn an event belongs to ---
#
# A resident Claude also runs turns that answer no user message. Verified
# against Claude Code 2.1.285 (recorded in tests/fixtures/claude_stream/
# background_*.jsonl):
# - A user message written with a "uuid" keeps it. Claude writes a
#   "command_lifecycle" event for it ("command_uuid") in state "queued" when it
#   reads the message, "started" when it begins the message's turn and
#   "completed" right after the turn's result. Then come the turn's
#   system/init and, with --replay-user-messages, the message's replay
#   ("isReplay", the same uuid). The result names the message in
#   "user_message_uuid" and "user_message_uuids". Without
#   --replay-user-messages only the replay is missing.
# - Background work a turn starts (a Bash command or a subagent run in the
#   background) ends later. If no turn is running then, Claude writes
#   system/task_notification and runs a turn of its own: system/init up to a
#   result that names no message and carries an "origin" ({"kind":
#   "task-notification", ...}), with no lifecycle event and no replay. A
#   background subagent's own events ("parent_tool_use_id") come before it. A
#   message that arrives meanwhile is "queued" at once but "started" only
#   after that result.
# - Work that ends during a user turn is folded into that turn (a replayed
#   <task-notification> message with an "origin") and answered by its result.
# So a user turn starts at its message's "started" event (or its replay) and
# ends at the next result; an event outside it is part of a turn Claude runs
# on its own, which runs from a system/init (or a lone result) to a result.

# The input recorded for a turn Claude ran on its own.
AUTONOMOUS_INPUT = "(no user message: Claude Code ran this turn on its own after background work it had started ended)"


class TurnBlocked(Exception):
    """A prompt rejected by a Claude Code hook, before the model can answer."""

    def __init__(self, reason: str, work_dir: str) -> None:
        self.reason = reason
        self.work_dir = work_dir
        super().__init__(
            f"Claude Code's hook blocked the prompt in {work_dir}: {reason}. "
            "This is your organization's policy, not a Looper error; "
            "run this project from a directory the policy allows."
        )


def prompt_block(event: dict[str, Any], work_dir: str) -> TurnBlocked | None:
    """Recognize the prompt hook's informational event, never tool-hook failures or assistant prose."""
    prefix = "UserPromptSubmit operation blocked by hook:"
    content = event.get("content")
    if (event.get("type") == "system" and event.get("subtype") == "informational"
            and isinstance(content, str) and content.startswith(prefix)):
        reason = re.split(r"(?m)^Original prompt:", content[len(prefix):].strip(), maxsplit=1)[0].strip()[:300]
        return TurnBlocked(reason or "no reason given", work_dir)
    return None


@dataclass(frozen=True)
class ResidentTurn:
    """How one turn on a resident Claude ended.

    ``result_event`` is the turn's ``result``, or None when Claude exited
    before writing it; then ``exit_code`` is the reaped process's exit code.
    ``session_started`` says whether Claude began the turn with its
    ``system/init`` event, as every turn it actually runs does. Without one,
    Claude never got a session going: told to ``--resume`` a session it no
    longer has, it answers only with an error result (``num_turns`` 0,
    "No conversation found" in ``errors``) or exits without a word.
    ``usage`` is the turn's own cost and tokens (``ResidentClaude.turn_usage``).
    """

    result_event: dict[str, Any] | None
    exit_code: int | None = None
    session_started: bool = True
    usage: Usage = field(default_factory=Usage)
    stopped: StopMethod | None = None  # how the user's stop ended the turn, if it did
    usage_complete: bool = True  # False: the runtime reports no usage before a turn's end, so a stopped turn's is unknown
    prompt_sent: bool = False  # the turn's message reached the runtime (a stopped turn that never sent it can be replayed)
    stderr: str = ""  # the final attempt's bounded stderr, used to classify a failure
    stderr_detail: str = ""  # diagnostics across attempts, when a runtime retried the turn


def exit_note(exit_code: int | None) -> str:
    """`` (exit code N)`` when Claude exited with one, else nothing."""
    return f" (exit code {exit_code})" if exit_code is not None else ""


class AutonomousTurn(Protocol):
    """What an owner does with one turn its Claude ran on its own."""

    async def event(self, event: dict[str, Any]) -> None:
        """One of the turn's events, in order; the events written since the last turn come first."""

    async def end(self, turn: ResidentTurn) -> None:
        """The turn ended: with its result, or without one when Claude stopped or moved on first."""


# Called when Claude begins a turn of its own, with the ``tag`` of the user turn it ran last (None before any).
AutonomousHandler = Callable[[Any], Awaitable[AutonomousTurn]]


def _is_replay(event: dict[str, Any]) -> bool:
    return event.get("type") == "user" and event.get("isReplay") is True


def _is_init(event: dict[str, Any]) -> bool:
    return event.get("type") == "system" and event.get("subtype") == "init"


class _InputPhase(Enum):
    OPEN = "open"
    GENERATING = "generating"
    COMPLETE = "complete"


class ReservedInputTimeout(RuntimeError):
    """A preceding native input did not finish; admitting another prompt could repeat its effects."""


@dataclass
class _QueuedInput:
    uuid: str
    message_id: str
    text: str
    events: deque[dict[str, Any]] = field(default_factory=deque)
    buffering: bool = False
    withdrawn: bool = False
    completed: asyncio.Event = field(default_factory=asyncio.Event)
    on_unfolded: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    settling: asyncio.Task[None] | None = None


@dataclass(eq=False)
class _UserTurn:
    """A user message written to Claude, and its turn once Claude starts it."""

    uuid: str
    text: str
    tag: Any
    on_event: Callable[[dict[str, Any]], Awaitable[None]]
    done: asyncio.Future[dict[str, Any] | None]
    started: bool = False
    session_started: bool = False
    usage: Usage = field(default_factory=Usage)
    stop: Callable[[], CapStop | None] | None = None  # asked after each event: end the turn at its soft cap?
    capped: CapStop | None = None  # the turn was ended at its soft cap
    stopping: bool = False  # the user's stop was asked of Claude; its next result ends the turn
    answered: bool = False  # its result had come when the stop was asked: that result is a whole turn's
    result_received: bool = False  # before on_event awaits: its input window has already closed
    input_phase: _InputPhase = _InputPhase.OPEN
    input_receipts: dict[str, asyncio.Future[bool]] = field(default_factory=dict)
    input_owners: dict[str, _QueuedInput] = field(default_factory=dict)
    note_init: Callable[[], Awaitable[None]] | None = None  # snapshot when init arrives after a stop

    def observe_input(self, event: dict[str, Any]) -> bool:
        """Observe native input ownership before callbacks; close admission at every fold boundary."""
        if event.get("parent_tool_use_id") is not None:
            return False
        kind = event.get("type")
        if self.input_receipts and _is_replay(event) and (receipt := self.input_receipts.get(event.get("uuid"))) is not None:
            if not receipt.done():
                receipt.set_result(True)
            self.input_phase = _InputPhase.GENERATING
        if kind == "user":
            message = event.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list) and any(
                    isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
                self.input_phase = _InputPhase.GENERATING
        if kind == "stream_event":
            inner = event.get("event") if isinstance(event.get("event"), dict) else {}
            if inner.get("type") in {"message_start", "content_block_start", "content_block_delta"}:
                self.input_phase = _InputPhase.GENERATING
        elif kind == "assistant":
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            content = message.get("content") if isinstance(message.get("content"), list) else []
            self.input_phase = (_InputPhase.OPEN if any(
                isinstance(block, dict) and block.get("type") == "tool_use" for block in content
            ) else _InputPhase.GENERATING)
        elif kind == "result":
            self.input_phase = _InputPhase.COMPLETE
            consumed = event.get("user_message_uuids")
            consumed = {uuid for uuid in consumed if isinstance(uuid, str)} if isinstance(consumed, list) else set()
            for uuid, receipt in self.input_receipts.items():
                if not receipt.done():
                    receipt.set_result(uuid in consumed)
        return False

    def starts_with(self, event: dict[str, Any]) -> bool:
        """Claude began this message's turn: its "started" lifecycle event, or its replay."""
        if event.get("type") == "command_lifecycle":
            return event.get("command_uuid") == self.uuid and event.get("state") == "started"
        if not _is_replay(event):
            return False
        message = event.get("message")
        return event.get("uuid") == self.uuid or (isinstance(message, dict) and message.get("content") == self.text)

    def owns(self, event: dict[str, Any]) -> bool:
        """One of this message's lifecycle events ("queued" before its turn starts)."""
        return event.get("type") == "command_lifecycle" and event.get("command_uuid") == self.uuid


class _Output:
    """One resident process's output, read while it runs: each event goes to the turn it belongs to."""

    def __init__(self, claude: ResidentClaude, stdout: asyncio.StreamReader, autonomous: AutonomousHandler | None) -> None:
        self._claude = claude
        self._stdout = stdout
        self._autonomous = autonomous
        self._task: asyncio.Task[None] | None = None
        self.ended = False  # the output ended, or reading it failed
        self.turn: _UserTurn | None = None  # the user message waiting for, or in, its turn
        self._last_tag: Any = None  # the tag of the user turn Claude ran last
        # Whether this Claude has marked a user turn (lifecycle events, replays). Until it has (the
        # first events of a process, a stand-in), the pending message's turn starts with the next event.
        self._marks_turns = False
        self.seen_init = False  # this process has emitted system/init; later turns are warm
        self._between: deque[dict[str, Any]] = deque(maxlen=_BETWEEN_LIMIT)  # events outside any turn
        self._own_open = False  # a turn of Claude's own is running
        self._own: AutonomousTurn | None = None  # its owner's handler, if any
        self._pending_jobs: dict[str, str | None] = {}  # task id -> launching tool id
        self._untracked_jobs: set[str] = set()  # background launches not yet assigned a task id
        self._idle_unknown = False  # malformed lifecycle events cannot prove quiescence
        self._seen_result = False
        self._capped = False  # a user turn was ended at its soft cap: the rest of the output belongs to no turn
        self.discard = False  # Claude was killed mid-turn: what it writes as it dies belongs to no turn
        self.queued: dict[str, _QueuedInput] = {}  # written inputs reserved for the next caller by message id
        self._buffering: _QueuedInput | None = None

    def read(self) -> None:
        """Start reading, once."""
        if self._task is None:
            self._task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            async for event in stream_events(self._stdout):
                await self._dispatch(event)
        except Exception as exc:
            # Reading failed, or the owner's handling of a user turn's event did: that turn fails with it.
            turn, self.turn = self.turn, None
            if turn is not None and not turn.done.done():
                turn.done.set_exception(exc)
            else:
                logger.warning("%s: reading Claude's output failed", self._claude.label, exc_info=True)
        finally:
            self.ended = True
            turn, self.turn = self.turn, None
            if turn is not None and not turn.done.done():
                turn.done.set_result(None)  # Claude's output ended before the turn's result
        await self.close_own("Claude Code's output ended")

    async def _dispatch(self, event: dict[str, Any], *, replaying: bool = False) -> None:
        if self._capped or self.discard:
            return  # what Claude writes before it is killed: the turn has ended
        if _is_init(event):
            self.seen_init = True
        if not replaying:
            self._track_jobs(event)
        if event.get("type") == "control_response":
            logger.debug("%s: control response: %s", self._claude.label, event)
            response = event.get("response")
            if isinstance(response, dict):
                waiter = self._claude._controls.get(response.get("request_id"))
                if waiter is not None and not waiter.done():
                    waiter.set_result(response)
            return
        if not replaying and self._buffering is None:
            for queued in self.queued.values():
                if ((_is_replay(event) and event.get("uuid") == queued.uuid)
                        or (event.get("type") == "command_lifecycle"
                            and event.get("command_uuid") == queued.uuid and event.get("state") == "started")):
                    self._buffering = queued
                    queued.buffering = True
                    break
        if not replaying and self._buffering is not None:
            # The next native turn can start before Manager has delivered A.
            # Reserve its output for B, rather than treating it as autonomous.
            owner = self._buffering
            owner.events.append(event)
            if event.get("type") == "result" and event.get("parent_tool_use_id") is None:
                owner.completed.set()
                self._buffering = None  # later native turns must never enter B's buffer
            if owner.on_unfolded is not None:
                await owner.on_unfolded(event)
            return
        if event.get("type") == "command_lifecycle" or _is_replay(event):
            self._marks_turns = True
        turn = self.turn
        # Prompt submission can be rejected before Claude emits "started", init or a replay.
        if turn is not None and not turn.stopping and (blocked := prompt_block(event, self._claude._cwd)):
            await turn.on_event(event)
            raise blocked
        if turn is not None and not turn.started:
            if turn.starts_with(event) or not self._marks_turns:
                await self.close_own("Claude Code began the next message")
                if self._between:
                    logger.debug("%s: %d events between turns belong to no turn", self._claude.label,
                                 len(self._between))
                    self._between.clear()
                turn.started = True
                self._last_tag = turn.tag
            elif turn.owns(event):
                if not turn.stopping:
                    await turn.on_event(event)  # "queued", maybe while Claude runs a turn of its own
                return
        if turn is not None and turn.started:
            turn.observe_input(event)
            if event.get("type") == "result" and self._marks_turns:
                for uuid, owner in turn.input_owners.items():
                    if not turn.input_receipts[uuid].result() and not owner.withdrawn:
                        self.queued[owner.message_id] = owner
            if _is_init(event):
                turn.session_started = True
                # A stop drops the event, but a cold start's tools are in the tree only once init arrives.
                if turn.stopping and turn.note_init is not None:
                    await turn.note_init()
            if event.get("type") == "result":
                turn.result_received = True
            if not turn.stopping:
                await turn.on_event(event)  # (R1: a stopped turn's events go nowhere; its result still ends it)
            if event.get("type") == "result":
                turn.usage = self._claude.turn_usage(event)
                self.turn = None
                if not turn.done.done():  # else the turn was given up (cancelled) meanwhile
                    turn.done.set_result(event)
            elif not turn.stopping and turn.stop is not None and (capped := turn.stop()) is not None:
                # (Not while an interrupt is under way: it ends the turn itself, with Claude's result or a kill.)
                turn.capped, self.turn, self._capped = capped, None, True
                if not turn.done.done():
                    turn.done.set_result(capped.result_event)
            return
        if event.get("type") == "command_lifecycle":
            return  # the "completed" of a message whose turn has ended
        await self._outside(event)

    @property
    def idle(self) -> bool:
        """No admitted turn, autonomous turn, unhandled output or unfinished job."""
        return (self._seen_result and not self.ended and self.turn is None and not self._own_open
                and not self._between and not self.queued and not self._pending_jobs and not self._untracked_jobs
                and not self._idle_unknown)

    def _track_jobs(self, event: dict[str, Any]) -> None:
        """Track structured runtime lifecycles, including the gap before an own turn.

        A user result does not finish its background Bash/Agent/teammate jobs.
        Missing lifecycle identifiers retain the process rather than guessing
        from tool-result prose. A completion outside a turn remains in
        ``_between`` until Claude has handled its notification.
        """
        if event.get("type") == "result":
            self._seen_result = True
        message = event.get("message")
        if event.get("type") == "assistant" and isinstance(message, dict):
            content = message.get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                arguments = block.get("input")
                if isinstance(arguments, dict) and arguments.get("run_in_background") is True:
                    tool_id = block.get("id")
                    if isinstance(tool_id, str) and tool_id:
                        self._untracked_jobs.add(tool_id)
                    else:
                        self._idle_unknown = True
        if event.get("type") == "user" and isinstance(message, dict):
            content = message.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error") is True:
                    tool_id = block.get("tool_use_id")
                    if isinstance(tool_id, str):
                        # A failed launch has no task_started; already started jobs stay tracked.
                        self._untracked_jobs.discard(tool_id)
        if event.get("type") != "system":
            return
        subtype = event.get("subtype")
        if subtype == "background_tasks_changed":
            # Some versions omit the snapshot. Their task_started/notification
            # events still carry the identifiers; never infer completion here.
            tasks = event.get("tasks")
            if isinstance(tasks, list):
                for task in tasks:
                    task_id = task.get("task_id") if isinstance(task, dict) else None
                    if isinstance(task_id, str) and task_id:
                        self._pending_jobs.setdefault(task_id, None)
                    else:
                        self._idle_unknown = True
            return
        if subtype not in {"task_started", "task_notification", "task_updated"}:
            return
        task_id, tool_id = event.get("task_id"), event.get("tool_use_id")
        if not isinstance(task_id, str) or not task_id:
            self._idle_unknown = True
            return
        if subtype == "task_started":
            self._pending_jobs[task_id] = tool_id if isinstance(tool_id, str) else None
            if isinstance(tool_id, str):
                self._untracked_jobs.discard(tool_id)
            return
        patch = event.get("patch")
        status = patch.get("status") if subtype == "task_updated" and isinstance(patch, dict) else event.get("status")
        if isinstance(status, str) and status in {"completed", "failed", "stopped"}:
            launched_by = self._pending_jobs.pop(task_id, None)
            self._untracked_jobs.discard(launched_by)
            if isinstance(tool_id, str):
                self._untracked_jobs.discard(tool_id)
        else:
            self._pending_jobs.setdefault(task_id, tool_id if isinstance(tool_id, str) else None)

    async def _outside(self, event: dict[str, Any]) -> None:
        """An event of no user turn: part of a turn Claude runs on its own, or written between turns."""
        if not self._own_open:
            if not (_is_init(event) or event.get("type") == "result"):
                self._between.append(event)
                return
            await self._begin_own()
        await self._to_own("event", event)
        if event.get("type") == "result":
            # Every result moves the session's running totals, so this turn's share is taken here, in order.
            await self._end_own(ResidentTurn(event, usage=self._claude.turn_usage(event)))

    async def _begin_own(self) -> None:
        self._own_open = True
        logger.info("%s: Claude Code began a turn of its own", self._claude.label)
        if self._autonomous is not None:
            try:
                self._own = await self._autonomous(self._last_tag)
            except Exception:
                logger.warning("%s: could not take a turn of Claude's own", self._claude.label, exc_info=True)
        held = list(self._between)
        self._between.clear()
        for event in held:
            await self._to_own("event", event)

    async def _to_own(self, method: str, value: Any) -> None:
        """Hand ``value`` to the open own turn's handler; its failure never stops the reading."""
        if self._own is None:
            return
        try:
            await getattr(self._own, method)(value)
        except Exception:
            logger.warning("%s: handling a turn of Claude's own failed", self._claude.label, exc_info=True)

    async def _end_own(self, turn: ResidentTurn) -> None:
        await self._to_own("end", turn)
        self._own, self._own_open = None, False

    async def close_own(self, why: str) -> None:
        """End a turn of Claude's own that has no result and will get none."""
        if self._own_open:
            logger.warning("%s: a turn of Claude's own ended without a result: %s", self._claude.label, why)
            await self._end_own(ResidentTurn(None))

    def drop_turn(self) -> None:
        """Hand nothing more to the pending user turn."""
        turn, self.turn = self.turn, None
        if turn is not None and not turn.done.done():
            turn.done.set_result(None)

    async def finish(self) -> None:
        """Once the process has exited: read the rest of its output, then close what it left open."""
        task = self._task
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=_DRAIN_SEC)
            if not task.done():
                task.cancel()
                await asyncio.wait({task})
        await self.close_own("Claude Code stopped")
        self._between.clear()


# A check of a resident process before a user turn: the process and ``launch``, ``resume`` or ``turn``.
TurnGuard = Callable[["ResidentClaude", str], Awaitable[None]]


class ControlUnavailable(Exception):
    """A control request got no usable answer (no process, closing stdin, a timeout or an error response)."""

    def __init__(self, subtype: str, detail: str) -> None:
        super().__init__(f"{subtype}: {detail}")
        self.subtype = subtype
        self.detail = detail


class ResidentClaude:
    """One long-lived ``claude --input-format stream-json`` process, fed one user turn at a time.

    The owner builds the command (flags, system prompt, ``--resume``,
    ``--replay-user-messages``) and serializes turns. The process's output is
    read for as long as it runs, so a turn Claude runs on its own (after
    background work ends) is read when Claude writes it: its events go to the
    ``autonomous`` handler the owner started the process with, never to a
    user turn. A user turn's events start when Claude starts its message and
    end at the next result. A process that exited, whose output ended, or
    whose ``signature`` (what it was started with) no longer matches, is
    stale: the owner stops it and starts a new one, which resumes the session.

    Claude reports the session's running totals (cost and tokens) on every
    result, and a resumed session's totals carry on from what it spent
    before. The process keeps the totals of its last result, starting from
    the totals the owner saved for the session it resumes, so each turn's own
    share, a turn of Claude's own included, is the difference
    (``turn_usage``), taken in the order Claude wrote the results.
    """

    def __init__(self, *, label: str) -> None:
        self._label = label  # names the owner in logs
        self._process: asyncio.subprocess.Process | None = None
        self._output: _Output | None = None
        self._command: list[str] = []
        self._signature: Any = None
        self._totals = Usage()  # the session's running totals at its last result
        self._user_turn: _UserTurn | None = None  # the user turn being run
        self._cancel: TurnCancel | None = None  # its cancel (what ``interrupt`` requests)
        self._interrupting: asyncio.Task[StopMethod] | None = None  # the stop of the running turn, once asked
        self._tree: proc_tree.TurnTree | None = None  # the process's tree, followed while it runs
        # Cleanup owners and the signal that skips their remaining stdin-close grace.
        self._ending: dict[asyncio.Task[None], asyncio.Event] = {}
        self._ending_processes: dict[asyncio.Task[None], asyncio.subprocess.Process] = {}
        self._background_ending: set[asyncio.Task[None]] = set()
        self._price: Price | None = None  # prices the totals at the provider's prices, if Looper prices them
        self._idle_stopping = False
        self._cwd = ""
        self._controls: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._withdrawals: dict[str, asyncio.Task[bool]] = {}
        self._stderr_tail = b""
        self._stderr_reader: asyncio.Task[None] | None = None
        self._guard: TurnGuard | None = None  # checks the process before each user turn
        self._guard_passed = False

    @property
    def label(self) -> str:
        return self._label

    @property
    def shares_bridge(self) -> bool:
        return True

    @property
    def can_interrupt(self) -> bool:
        return True

    @property
    def started(self) -> bool:
        return self._process is not None

    @property
    def running(self) -> bool:
        """True while the process runs and its output has not ended."""
        process = self._process
        return process is not None and process.returncode is None and not (self._output is not None and self._output.ended)

    async def gone(self, grace: float) -> bool:
        """True when no process runs, or one whose stdin is closed has been reaped within ``grace`` seconds.

        A process that exits closes its stdin before the loop reaps it, so ``running`` can still be true for a
        moment after a control request failed on the closed pipe."""
        if not self.running:
            return True
        process = self._process
        if process is None or process.stdin is None or not process.stdin.is_closing():
            return False
        try:
            async with asyncio.timeout(grace):
                await process.wait()
        except TimeoutError:
            return not self.running
        return True

    @property
    def command(self) -> list[str]:
        """The running process's command; empty when none runs."""
        return self._command

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def totals(self) -> Usage:
        """The session's running totals as of its last result; the owner saves them beside the session id."""
        return self._totals

    def stale(self, signature: Any) -> bool:
        """True when a process was started but has exited, its output ended, or it was started with another
        ``signature``."""
        if any(p.returncode is None for task, p in self._ending_processes.items()
               if task in self._background_ending):
            return True  # a timed-out replacement must not resume beside its old main pid
        process = self._process
        return process is not None and (
            process.returncode is not None or self._signature != signature
            or (self._output is not None and self._output.ended)
            or (process.stdin is not None and process.stdin.is_closing())
        )

    async def start(
        self, command: list[str], *, cwd: str, signature: Any, env: dict[str, str] | None = None,
        totals: Usage | None = None, autonomous: AutonomousHandler | None = None, price: Price | None = None,
        capture_stderr: bool = False, guard: TurnGuard | None = None,
    ) -> None:
        """Start the process (with ``env``, else the server's environment); raises ``OSError`` when it cannot run.

        ``totals`` are the saved running totals of the session the command
        resumes; a new session starts from none. ``autonomous`` takes each
        turn Claude runs on its own; without it, such a turn only counts
        toward the totals. ``price`` prices the totals' tokens at the
        provider's prices (``Launch.price``); without it, their cost is
        Claude Code's ``total_cost_usd``. ``guard`` is awaited before each user turn's message is written, with
        ``launch`` or ``resume`` the first time and ``turn`` after; when it raises, the process is killed, the
        message is not written and the error propagates.
        """
        process = await proc_tree.spawn(
            *command,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE if capture_stderr else asyncio.subprocess.DEVNULL,
        )
        self._stderr_tail = b""
        self._stderr_reader = asyncio.create_task(self._read_stderr(process.stderr)) if process.stderr else None
        assert process.stdout is not None
        self._process, self._command, self._signature = process, command, signature
        self._guard, self._guard_passed = guard, False
        self._cwd = cwd
        self._totals, self._price = totals or Usage(), price
        self._output = _Output(self, process.stdout, autonomous)
        try:
            tree = await asyncio.to_thread(proc_tree.track, process, label=self._label)
        except BaseException:
            if self._process is process or self._process is None:
                await self.stop(kill=True)
            else:
                await proc_tree.end(process, label=self._label)
            raise
        if self._process is not process:
            await tree.end()
            raise RuntimeError("resident stopped while starting")
        self._tree = tree
        self._tree.start_ticker()
        logger.info("%s started Claude Code (pid=%s)", self._label, process.pid)

    async def _read_stderr(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(4096):
            self._stderr_tail = (self._stderr_tail + chunk)[-8192:]

    async def stderr_tail(self) -> str:
        """Bounded diagnostics for opt-in owners; existing residents still discard stderr."""
        if self._stderr_reader and self._process and self._process.returncode is not None:
            await self._stderr_reader
        lines = self._stderr_tail.decode("utf-8", "replace").strip().splitlines()
        return lines[-1][-1024:] if lines else ""

    async def run_turn(
        self,
        text: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        tag: Any = None,
        stop: Callable[[], CapStop | None] | None = None,
        cancel: TurnCancel | None = None,
    ) -> ResidentTurn:
        """Write ``text`` as one user turn and hand each of its events to ``on_event``, up to its result.

        ``stop`` is asked after each event whether the turn went over its soft
        cap (``ClaudeRunRecorder.cap_stop``): then the turn ends with the
        cap's result and what it spent, Claude is killed at once and the
        session's totals move on by that spend, so the next process, which
        resumes the session, counts only its own.

        ``cancel`` is the one way to stop the turn by the user: once it is
        requested, Claude is asked to interrupt the turn with a control
        request and given ``INTERRUPT_GRACE_SEC`` to end it with its result
        (``CONTROL``; the process stays, and what Claude leaves running with
        the interrupt is its own, unless preemption requires this turn's children
        to be cleaned); else Claude is killed with its tree
        (``KILL``; the turn returns ``user_stop_result``). A turn stopped
        before its message was written writes nothing and leaves the process
        alone. From the request on, the turn's events are not handed to
        ``on_event``.

        The message carries a uuid of its own, so Claude's start of its turn
        is told apart from a turn Claude runs on its own meanwhile. ``tag`` is
        handed to the ``autonomous`` handler of a turn Claude runs on its own
        after this one. A Claude that exits before the result (its output
        ends, or it closed stdin) is reaped, so the next turn starts a new
        process. Any exception, cancellation included, kills and reaps the
        process before it propagates: a turn that was given up must not leave
        Claude running.
        """
        from .runtimes import StopMethod
        from .runtimes.cancel import StopCleanup, TurnCancel

        process, output = self._process, self._output
        assert process is not None and process.stdin is not None and output is not None
        cancel = cancel or TurnCancel.never()
        message_id = getattr(tag, "message_id", None)
        # A FIFO completion or a replacement can run before the written input's
        # owner. Settle that native turn before admitting a different prompt.
        await self.settle_reserved_inputs(keep_message_id=message_id)
        if self._process is not process:
            raise RuntimeError("resident ended while settling an unclaimed input")
        if cancel.requested:
            await self.discard_reserved_input(message_id)
            return ResidentTurn(user_stop_result(), stopped=StopMethod.KILL, prompt_sent=False, usage=Usage())
        # An input already written into the process (``queued``) belongs to a turn that was checked.
        if self._guard is not None and output.queued.get(message_id) is None:
            phase = "turn" if self._guard_passed else "resume" if "--resume" in self._command else "launch"
            try:
                await self._guard(self, phase)
            except BaseException:
                await self.stop(kill=True)
                raise
            self._guard_passed = True
            if cancel.requested:
                return ResidentTurn(user_stop_result(), stopped=StopMethod.KILL, prompt_sent=False, usage=Usage())
        checkpoint: frozenset[int] | None = None
        checkpoint_taken = False
        early: frozenset[int] | None = None

        async def take_init_checkpoint() -> None:
            nonlocal checkpoint, checkpoint_taken
            if checkpoint_taken:
                return
            checkpoint_taken = True
            # Cold-start stdio tools belong to the resident, before this turn's work.
            checkpoint = await self._tree.checkpoint() if self._tree is not None else None

        async def tracked_event(event: dict[str, Any]) -> None:
            if _is_init(event):
                await take_init_checkpoint()
            await on_event(event)

        queued = output.queued.get(getattr(tag, "message_id", None))
        turn = _UserTurn(uuid=queued.uuid if queued is not None else str(uuid4()), text=text, tag=tag,
                         on_event=on_event if cancel.cleanup is StopCleanup.NONE else tracked_event,
                         done=asyncio.get_running_loop().create_future(), stop=stop)
        if cancel.cleanup is not StopCleanup.NONE:
            turn.note_init = take_init_checkpoint
        input_lost = False
        self._user_turn, self._cancel, self._interrupting = turn, cancel, None
        unregister = cancel.on_request(self._on_stop)  # (called at once if the request came meanwhile)
        try:
            output.turn = turn
            if output.ended:
                output.drop_turn()  # nothing more will come
            output.read()
            try:
                if queued is None and output.seen_init and cancel.cleanup is not StopCleanup.NONE:
                    # Warm: startup tools are already in the tree. Used only when init never supplies one.
                    early = await self._tree.checkpoint() if self._tree is not None else None
                if queued is None:
                    await write_user_turn(process.stdin, text, uuid=turn.uuid)
                else:
                    # Already sent once as mid-turn input; consume its reserved output.
                    # New events stay buffered while callbacks replay the earlier ones.
                    while queued.events:
                        await output._dispatch(queued.events.popleft(), replaying=True)
                    if output._buffering is queued:
                        output._buffering = None
                    output.queued.pop(queued.message_id, None)
                cancel.sent()
            except (BrokenPipeError, ConnectionResetError):
                # Claude closed its stdin, so it is exiting; what it already wrote decides the turn.
                logger.warning("%s: Claude closed stdin before the turn was sent", self._label)
                input_lost = True
                await proc_tree.end(process, label=self._label)
            result_event = await turn.done
            # A stop resolves the turn first; the turn is over only once its process tree is gone.
            while pending := set(self._ending) - self._background_ending:
                await asyncio.gather(*(asyncio.shield(task) for task in pending))
            method = await self._stopped_by_user()
            if method is StopMethod.CONTROL and cancel.cleanup is StopCleanup.REQUIRED:
                boundary = checkpoint if checkpoint_taken else early
                if self._tree is None or not await self._tree.end_since(boundary):
                    logger.warning("%s: cannot isolate the preempted turn's children; killing the resident", self._label)
                    await self.stop(kill=True)
                    method = StopMethod.KILL
        except BaseException as exc:
            self._user_turn, self._cancel, self._interrupting = None, None, None
            if output.turn is turn:
                # Its unread events still belong to the abandoned user turn, even after stop drops it.
                output.discard = True
            try:
                await self.stop(kill=True)
            except asyncio.CancelledError:
                # Cleanup still reaped the process. A deadline arriving meanwhile must not hide a known block.
                if not isinstance(exc, TurnBlocked):
                    raise
            raise
        finally:
            unregister()
        self._user_turn, self._cancel, self._interrupting = None, None, None
        sent = cancel.prompt_sent
        if method is StopMethod.CONTROL and result_event is not None:
            # Claude's result for an interrupted turn reports no spend for the request it aborted; a result queued
            # right behind the request is no answer either.
            return ResidentTurn(result_event, session_started=turn.session_started, usage=turn.usage,
                                stopped=StopMethod.CONTROL, usage_complete=turn.answered, prompt_sent=sent)
        if method is not None:
            self._totals = self._totals.plus(turn.usage)
            return ResidentTurn(user_stop_result(), session_started=turn.session_started, usage=turn.usage,
                                stopped=StopMethod.KILL, prompt_sent=sent)
        if turn.capped is not None:
            await self.stop(kill=True)
            self._totals = self._totals.plus(turn.capped.usage)
            return ResidentTurn(turn.capped.result_event, session_started=turn.session_started,
                                usage=turn.capped.usage, prompt_sent=sent,
                                stopped=StopMethod.KILL if turn.capped.result_event.get(USER_STOP) else None)
        if result_event is None or input_lost:
            await self.stop()
        return ResidentTurn(
            result_event,
            None if result_event is not None else process.returncode,
            session_started=turn.session_started,
            usage=turn.usage,
            prompt_sent=sent,
        )

    def reserved_input_text(self, message_id: str) -> str | None:
        owner = self._output.queued.get(message_id) if self._output is not None else None
        return owner.text if owner is not None else None

    async def settle_reserved_inputs(self, *, keep_message_id: str | None = None) -> None:
        """Settle earlier native work before a different caller publishes its tool binding."""
        output = self._output
        for message_id in tuple(output.queued) if output is not None else ():
            # Completed output is already settled: keep it for its owner's
            # later claim rather than writing that message into the transcript twice.
            if (message_id != keep_message_id and (owner := output.queued.get(message_id)) is not None
                    and not owner.completed.is_set()):
                try:
                    async with asyncio.timeout(RESERVED_INPUT_WAIT_SEC):
                        await owner.completed.wait()
                except TimeoutError as exc:
                    error = f"native input {message_id} did not complete within {RESERVED_INPUT_WAIT_SEC:g}s"
                    logger.error("%s: %s; refusing to interrupt or rewrite it", self._label, error)
                    raise ReservedInputTimeout(error) from exc

    async def discard_reserved_input(self, message_id: str | None) -> None:
        """A token ended without claiming: bounded withdrawal before this resident is reused."""
        output = self._output
        owner = output.queued.get(message_id) if output is not None else None
        if owner is None:
            return
        if owner.settling is None:
            owner.settling = asyncio.create_task(self._discard_reserved_input(owner, output))
        await asyncio.shield(owner.settling)

    async def _discard_reserved_input(self, owner: _QueuedInput, output: _Output) -> None:
        pending = _UserTurn(owner.uuid, owner.text, None, None, asyncio.get_running_loop().create_future())
        pending.done.set_result(None)  # only B's own result or an explicit control receipt can settle it
        try:
            if not owner.completed.is_set():
                await self._withdraw_mid_turn(owner, pending, output)
        finally:
            owner.withdrawn = True
            output.queued.pop(owner.message_id, None)
            if output._buffering is owner:
                output._buffering = None
            owner.events.clear()
            self._withdrawals.pop(owner.uuid, None)
            if owner.on_unfolded is not None:
                await owner.on_unfolded({"type": "reservation_discarded"})

    async def write_mid_turn(self, text: str, *, message_id: str | None = None,
                             on_unfolded: Callable[[dict[str, Any]], Awaitable[None]] | None = None) -> bool:
        """Wait for native consumption; optionally reserve an unfurled next turn for its caller.

        A keyed input that misses this turn keeps its UUID and resident: the next
        ``run_turn(tag=envelope)`` claims it without writing the message twice.
        Unkeyed advisory inputs are withdrawn instead of becoming user turns.
        """
        process, output, turn, cancel = self._process, self._output, self._user_turn, self._cancel
        if not (process is not None and process.returncode is None and process.stdin is not None
                and not process.stdin.is_closing() and output is not None and not output.ended
                and not output.discard and turn is not None and output.turn is turn and turn.started
                and not turn.result_received and not turn.done.done() and turn.input_phase is _InputPhase.OPEN
                and not turn.stopping and cancel is not None and cancel.prompt_sent and not cancel.requested):
            return False
        uuid = str(uuid4())
        receipt = asyncio.get_running_loop().create_future()
        turn.input_receipts[uuid] = receipt
        owner = _QueuedInput(uuid, message_id or uuid, text, on_unfolded=on_unfolded)
        turn.input_owners[uuid] = owner
        written = merged = False
        try:
            try:
                async with asyncio.timeout(5):
                    await write_user_turn(process.stdin, text, uuid=uuid)
                written = True
            except (OSError, TimeoutError):
                if receipt.done() and receipt.result():
                    merged = True
                    return True
                # drain can fail after stdin.write succeeded. Retrying without
                # withdrawing this UUID would leave the original queued too.
                await self._withdraw_mid_turn(owner, turn, output)
                if receipt.done() and receipt.result():
                    merged = True
                    return True
                raise
            await asyncio.wait({receipt, turn.done}, return_when=asyncio.FIRST_COMPLETED)
            merged = receipt.done() and receipt.result()
            if not merged and turn.result_received:
                await asyncio.shield(turn.done)
            if not merged:
                if cancel.requested:
                    if (interrupting := self._interrupting) is not None:
                        await asyncio.shield(interrupting)
                    if output.queued.get(owner.message_id) is owner:
                        await self._withdraw_mid_turn(owner, turn, output)
                elif message_id is not None and message_id in output.queued:
                    logger.info("%s: binding unconfirmed input %s to its next turn", self._label, uuid)
                elif written:
                    await self._withdraw_mid_turn(owner, turn, output)
            return merged
        except asyncio.CancelledError:
            if not receipt.done() or not receipt.result():
                await self._withdraw_mid_turn(owner, turn, output)
            raise
        finally:
            turn.input_receipts.pop(uuid, None)
            turn.input_owners.pop(uuid, None)
            if (withdrawal := self._withdrawals.get(uuid)) is not None and withdrawal.done():
                self._withdrawals.pop(uuid, None)

    async def _withdraw_mid_turn(self, owner: _QueuedInput, turn: _UserTurn, output: _Output) -> None:
        if owner.completed.is_set():
            output.queued.pop(owner.message_id, None)
            return
        if await self._cancel_async_input(owner.uuid, turn):
            owner.withdrawn = True
            output.queued.pop(owner.message_id, None)
            if output._buffering is owner:
                output._buffering = None
            return
        receipt = turn.input_receipts.get(owner.uuid)
        if receipt is not None and receipt.done() and receipt.result():
            return  # folded while cancellation was in flight: it belongs to A
        process = self._process
        if process is None or process.stdin is None:
            return
        request_id: str | None = None
        completed: asyncio.Task[bool] | None = None
        try:
            async with asyncio.timeout(INTERRUPT_GRACE_SEC):
                # A cancellation can lose the dequeue race. Interrupt the active
                # native turn gently and clear anything it put back in its queue.
                request_id = write_control(process.stdin, {"subtype": "interrupt", "cancel_queued": True,
                                                           "spare_background_tasks": True})
                receipt = asyncio.get_running_loop().create_future()
                self._controls[request_id] = receipt
                await process.stdin.drain()
                if owner.buffering:
                    await owner.completed.wait()
                elif not turn.done.done():
                    await asyncio.shield(turn.done)
                else:
                    # A's completed result does not settle B. The interrupt's
                    # explicit cancelled list or B's own result must do that.
                    completed = asyncio.create_task(owner.completed.wait())
                    await asyncio.wait({receipt, completed}, return_when=asyncio.FIRST_COMPLETED)
                    if not completed.done():
                        response = receipt.result()
                        body = response.get("response")
                        cancelled = body.get("cancelled") if isinstance(body, dict) else None
                        if not (response.get("subtype") == "success" and isinstance(cancelled, list)
                                and owner.uuid in cancelled):
                            await completed
            output.queued.pop(owner.message_id, None)
            if output._buffering is owner:
                output._buffering = None
            return
        except (OSError, TimeoutError):
            logger.warning("%s: cannot bind, withdraw or interrupt input %s; retiring resident", self._label, owner.uuid)
            if self._process is process:
                await self.stop(kill=True)
        finally:
            if request_id is not None:
                self._controls.pop(request_id, None)
            if completed is not None and not completed.done():
                completed.cancel()
                await asyncio.gather(completed, return_exceptions=True)

    async def _cancel_async_input(self, uuid: str, turn: _UserTurn) -> bool:
        # A guard's finally may cancel a caller already waiting on withdrawal.
        # Keep that exact request alive and reuse it during cancellation cleanup.
        pending = self._withdrawals.get(uuid)
        if pending is None:
            pending = asyncio.create_task(self._request_cancel_input(uuid))
            self._withdrawals[uuid] = pending
        return await asyncio.shield(pending)

    async def exited(self, timeout: float) -> bool:
        """Whether the process has exited, waiting up to ``timeout`` seconds for it."""
        if self._process is None:
            return True
        try:
            async with asyncio.timeout(timeout):
                await self._process.wait()
        except TimeoutError:
            return False
        return True

    async def control(self, request: dict[str, Any], *, timeout: float = CONTROL_TIMEOUT_SEC) -> dict[str, Any]:
        """Send one control request and return the body of its success response.

        Raises ``ControlUnavailable`` when no process runs, its stdin is closing, no answer comes within
        ``timeout`` or the answer is an error. Only for use between turns."""
        subtype = str(request.get("subtype", ""))
        assert self._user_turn is None, "control() must not be called while a user turn runs"
        process = self._process
        if (process is None or process.stdin is None or process.returncode is not None
                or process.stdin.is_closing()):
            raise ControlUnavailable(subtype, "no running process")
        if self._output is not None:
            self._output.read()  # the answer is read from the process's output, which a turn would otherwise start
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[dict[str, Any]] = loop.create_future()
        request_id = ""
        deadline = loop.time() + timeout
        try:
            try:
                request_id = write_control(process.stdin, request)
                self._controls[request_id] = waiter
                async with asyncio.timeout(timeout):
                    await process.stdin.drain()
                while not waiter.done():
                    # A process that exits answers nothing: stop waiting for it as soon as it is gone.
                    if process.returncode is not None or (self._output is not None and self._output.ended):
                        raise ControlUnavailable(subtype, "the process exited")
                    if (left := deadline - loop.time()) <= 0:
                        raise TimeoutError
                    await asyncio.wait({waiter}, timeout=min(left, _CONTROL_POLL_SEC))
                response = waiter.result()
            except TimeoutError:
                raise ControlUnavailable(subtype, f"no answer within {timeout:g} s") from None
            except OSError as exc:
                raise ControlUnavailable(subtype, f"stdin failed: {type(exc).__name__}") from None
        finally:
            self._controls.pop(request_id, None)
        body = response.get("response")
        if response.get("subtype") != "success" or not isinstance(body, dict):
            error = response.get("error")
            raise ControlUnavailable(subtype, f"error response: {str(error)[:200]}" if error else "error response")
        return body

    async def _request_cancel_input(self, uuid: str) -> bool:
        """Claude Code's stream-json per-UUID withdrawal (2.1.331), bounded by the control grace."""
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            return False
        try:
            request_id = write_control(process.stdin, {"subtype": "cancel_async_message", "message_uuid": uuid})
        except OSError:
            return False
        waiter = asyncio.get_running_loop().create_future()
        self._controls[request_id] = waiter
        try:
            async with asyncio.timeout(INTERRUPT_GRACE_SEC):
                await process.stdin.drain()
                await asyncio.shield(waiter)
                if waiter.done():
                    response = waiter.result()
                    body = response.get("response")
                    return (response.get("subtype") == "success" and isinstance(body, dict)
                            and body.get("cancelled") is True)
        except (OSError, TimeoutError):
            pass
        finally:
            self._controls.pop(request_id, None)
        return False

    async def _stopped_by_user(self) -> StopMethod | None:
        """How the user's stop of the running turn ended it, once it has (bounded); None when none was asked."""
        from .runtimes import StopMethod

        task = self._interrupting
        if task is None:
            return None
        bound = (2 * INTERRUPT_GRACE_SEC + proc_tree.TERM_GRACE_SEC + proc_tree.REAP_SEC + _DRAIN_SEC)
        await asyncio.wait({task}, timeout=bound)
        if task.done() and not task.cancelled() and task.exception() is None:
            return task.result()
        logger.warning("%s: the stopped turn's interrupt did not finish in %.1fs", self._label, bound)
        return StopMethod.KILL

    @property
    def can_write_mid_turn(self) -> bool:
        """Only the direct stream-json transport is verified; a keeper's KeptProcess is excluded."""
        return isinstance(self._process, asyncio.subprocess.Process)

    def turn_usage(self, result_event: dict[str, Any] | None) -> Usage:
        """A turn's own cost and tokens: its result's running totals less the previous ones."""
        own = run_usage(result_event, before=self._totals, price=self._price)
        if result_event is not None:
            reported = reported_totals(result_event, self._price)
            if (reset := self._reset_usage(result_event, reported)) is not None:
                own = reset
            self._totals = self._totals.updated(reported)
        return own

    def _reset_usage(self, result_event: dict[str, Any], reported: Usage) -> Usage | None:
        """The turn's own usage when a resumed session reported totals below the previous ones, else None.

        ``Usage.since`` reads a lower total as "counted from zero again", which holds for a fresh session but not for
        a resume that brought back only part of the history: the whole total would be billed to this turn. A reset
        is: some reported total field below its previous value, and the reported output more than
        ``_RESET_OUTPUT_FACTOR`` times the turn's own ``result.usage`` output and ``_RESET_OUTPUT_MARGIN`` above it
        (a fresh session's first turn reports about its own output). Then the turn is its own main-loop tokens priced
        as the single model of ``modelUsage``; sub-agent and compaction spend inside the turn is therefore
        under-counted, and ``cost_reset`` on the result keeps the reported numbers. With several models, no price or
        no own usage, nothing is changed.
        """
        before = self._totals
        models = result_event.get("modelUsage")
        own = turn_tokens(result_event)
        if (self._price is None or not isinstance(models, dict) or len(models) != 1 or own.output_tokens is None
                or reported.output_tokens is None or not before.output_tokens):
            return None
        fell = any(now is not None and prev and now < prev for prev, now in (
            (getattr(before, name), getattr(reported, name)) for name in
            ("cost_usd", "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")))
        if not (fell and reported.output_tokens > _RESET_OUTPUT_FACTOR * own.output_tokens
                and reported.output_tokens - own.output_tokens > _RESET_OUTPUT_MARGIN):
            return None
        cost = self._price(str(next(iter(models))), own)
        if cost is None:
            return None
        result_event["cost_reset"] = {"reported_total": reported.cost_usd, "previous_total": before.cost_usd}
        logger.warning("%s: the session's reported totals fell (cost %s -> %s); recording the turn's own usage",
                       self.label, before.cost_usd, reported.cost_usd)
        return replace(own, cost_usd=cost)

    def _on_stop(self) -> None:
        """The running turn's cancel was requested: interrupt it (once). The turn is ``run_turn``'s until it returns,
        also once its result was dispatched (the output has forgotten it by then)."""
        output, process, turn = self._output, self._process, self._user_turn
        if (turn is None or turn.stopping or self._interrupting is not None or output is None or process is None
                or process.stdin is None):
            return
        turn.stopping = True
        self._interrupting = asyncio.ensure_future(self._interrupt_turn(turn, process, output))

    async def _interrupt_turn(
        self, turn: _UserTurn, process: asyncio.subprocess.Process, output: _Output,
    ) -> StopMethod:
        """Ask Claude to interrupt ``turn`` and wait up to ``INTERRUPT_GRACE_SEC`` for its result (``CONTROL``: the
        turn is over and no process is signalled); else, or when the request cannot be
        written, kill Claude with its whole tree (``KILL``). A turn Claude has not yet begun (no output so far) is
        stopped the same way, so a silent Claude cannot hang the turn."""
        from .runtimes import StopMethod

        assert process.stdin is not None
        answered = (turn.done.done() and not turn.done.cancelled() and turn.done.exception() is None
                    and turn.done.result() is not None)
        # A result can settle receipts before /stop gets scheduled; false is
        # still an outstanding native write, unlike a confirmed fold (true).
        pending_inputs = [(uuid, turn.input_owners.get(uuid)) for uuid, receipt in turn.input_receipts.items()
                          if not receipt.done() or not receipt.result()]
        withdrawals = await asyncio.gather(*(self._cancel_async_input(uuid, turn) for uuid, _ in pending_inputs))
        clear_queued = not all(withdrawals)
        for (_, owner), withdrawn in zip(pending_inputs, withdrawals):
            if withdrawn and owner is not None:
                owner.withdrawn = True
                output.queued.pop(owner.message_id, None)
        if turn.done.done() and not turn.done.cancelled() and turn.done.exception() is None:
            for (_, owner), withdrawn in zip(pending_inputs, withdrawals):
                if not withdrawn and owner is not None and output.queued.get(owner.message_id) is owner:
                    await self._withdraw_mid_turn(owner, turn, output)
            turn.answered = answered
            return StopMethod.CONTROL if self._process is process else StopMethod.KILL
        try:
            async with asyncio.timeout(INTERRUPT_GRACE_SEC):  # the write, the drain and the wait share one grace
                request: dict[str, Any] = {"subtype": "interrupt"}
                if clear_queued:
                    request["cancel_queued"] = True
                write_control(process.stdin, request)
                await process.stdin.drain()
                await asyncio.wait({turn.done})
            if not turn.done.cancelled() and turn.done.exception() is None and turn.done.result() is not None:
                for _, owner in pending_inputs:
                    if owner is not None:
                        output.queued.pop(owner.message_id, None)
                return StopMethod.CONTROL
        except (BrokenPipeError, ConnectionResetError):
            logger.warning("%s: Claude closed stdin before the interrupt was sent", self._label)
        except TimeoutError:
            logger.warning("%s: Claude did not end the interrupted turn in %ss", self._label, INTERRUPT_GRACE_SEC)
        if self._process is process:
            output.discard = True
            await self.stop(kill=True)
        return StopMethod.KILL

    async def interrupt(self) -> StopMethod | None:
        """Request the running user turn's cancel and wait for its stop: ``CONTROL`` or ``KILL`` (see ``run_turn``).
        None when no user turn runs."""
        cancel, turn = self._cancel, self._user_turn
        if cancel is None or turn is None:
            return None
        cancel.request()
        task = self._interrupting
        if task is None:
            return None
        return await asyncio.shield(task)

    @property
    def idle(self) -> bool:
        return bool(not self._idle_stopping and self._process is not None
                    and self._output is not None and self._output.idle
                    and self._user_turn is None and not self._ending and self._interrupting is None)

    async def try_stop_if_idle(self) -> bool:
        """Claim and close a quiescent process without disturbing its session totals.

        The owner holds its lifecycle gate across this call. The check, claim
        and ``stop``'s detachment run without an await gap, so admissions cannot
        write to a closing pipe. Failed cleanup keeps the original resident
        state available for retry (or stale-process recovery on the next turn).
        """
        if not self.idle:
            return False
        self._idle_stopping = True
        resident = self._process, self._output, self._command, self._signature, self._tree
        try:
            await self.stop()
        except BaseException:
            if self._process is None:
                self._process, self._output, self._command, self._signature, self._tree = resident
            raise
        finally:
            self._idle_stopping = False
        return True

    async def stop(self, *, kill: bool = False, wait_tree: bool = True) -> None:
        """End the process, if any, and forget it.

        Its stdin is closed, which ends a healthy Claude; then Claude, if it
        is still running after ``STOP_GRACE_SEC`` (at once with ``kill``),
        and whatever it started are ended (``proc_tree.end``). The process is
        always reaped, and what it wrote meanwhile is still read: a turn of
        Claude's own that ends then is handled; one that does not is closed
        without a result. A turn waiting on the stop returns only after that
        reading is over.
        With ``kill=True, wait_tree=False``, only the main pid exiting is awaited;
        its descendant cleanup stays tracked, and a later default stop joins it.
        Cleanup has its own tracked task: cancelling a caller skips the stdin grace and waits for cleanup before
        propagating. A later stop joins it even after the process was forgotten; ``kill`` skips its grace too.
        """
        if not wait_tree and not kill:
            raise ValueError("a replacement stop requires kill=True")
        process, output, tree = self._process, self._output, self._tree
        self._process, self._output, self._command, self._signature, self._tree = None, None, [], None, None
        if process is not None:
            hurry = asyncio.Event()
            if kill:
                hurry.set()
            task = asyncio.create_task(self._stop_process(process, output, tree, hurry=hurry))
            self._ending[task] = hurry
            self._ending_processes[task] = process
            task.add_done_callback(self._process_ended)
        elif tree is not None:
            await tree.stop_ticker()
            if wait_tree:
                await tree.end()
            else:
                task = asyncio.create_task(tree.end())
                self._ending[task] = asyncio.Event()
                self._background_ending.add(task)
                task.add_done_callback(self._process_ended)
        ending = dict(self._ending)
        if kill:
            for hurry in ending.values():
                hurry.set()
        if not wait_tree:
            self._background_ending.update(ending)
            if process is not None and process.returncode is None:
                # Signal the owned main pid before any process-tree inspection.
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            # returncode is set by asyncio's child watcher, without ps. Process.wait()
            # can also wait for inherited output pipes held open by descendants.
            while any(p.returncode is None for p in self._ending_processes.values()):
                await asyncio.sleep(0.01)
            return
        cancelled = False
        while any(not task.done() for task in ending):
            try:
                await asyncio.wait(ending)
            except asyncio.CancelledError:
                cancelled = True
                for hurry in ending.values():
                    hurry.set()
        if cancelled:
            raise asyncio.CancelledError
        for task in ending:
            task.result()

    def _process_ended(self, task: asyncio.Task[None]) -> None:
        self._ending.pop(task, None)
        process = self._ending_processes.get(task)
        if process is None or process.returncode is not None:
            self._ending_processes.pop(task, None)
            self._background_ending.discard(task)
        if not task.cancelled() and (problem := task.exception()) is not None:
            if self._idle_stopping:
                logger.error("%s: idle resident cleanup failed (%s)", self._label, type(problem).__name__)
            else:
                logger.error("%s: resident cleanup failed", self._label, exc_info=problem)

    async def _stop_process(self, process: asyncio.subprocess.Process, output: _Output | None,
                            tree: proc_tree.TurnTree | None, *, hurry: asyncio.Event) -> None:
        if output is not None:
            output.drop_turn()
        try:
            if tree is not None and process.returncode is None:
                # What Claude started since the last tick, before its stdin closes and it exits; recorded when it
                # is let exit on its own, so a server that dies meanwhile has the rest ended at its next start.
                with contextlib.suppress(Exception):
                    await (tree.refresh(force=True) if hurry.is_set() else tree.begin_end())
            if process.stdin is not None and not process.stdin.is_closing():
                process.stdin.close()
            if process.returncode is None and not hurry.is_set():
                exited = asyncio.create_task(process.wait())
                hurried = asyncio.create_task(hurry.wait())
                try:
                    await asyncio.wait({exited, hurried}, timeout=STOP_GRACE_SEC,
                                       return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for waiter in (exited, hurried):
                        waiter.cancel()
                    await asyncio.gather(exited, hurried, return_exceptions=True)
        finally:
            # From the snapshot followed while Claude ran: what it started is re-parented once it exits.
            if tree is not None:
                await tree.end()
            else:
                await proc_tree.end(process, label=self._label)
            if output is not None:
                # Read to its end, or cut off: an event a stopped turn's owner still handles is over with it.
                await output.finish()
        logger.info("%s stopped Claude Code (pid=%s, exit code %s)", self._label, process.pid, process.returncode)


def answer_text(result_event: dict[str, Any] | None, texts: list[str]) -> str:
    """What a turn answered: its result's ``result``, the text of the turn's last top-level assistant message, as
    Claude Code reports it and the Codex and OMP adapters write it. What Claude wrote before its tool calls ("checking
    the logs now…") is not part of it. When the result has no text (the turn ended on a tool call, or without a
    result), the turn's top-level ``texts``, joined, so nothing it said is lost."""
    return str((result_event or {}).get("result") or "") or "".join(texts)


class AutonomousRun:
    """A turn Claude ran on its own, recorded as a run of its own (``recorder``).

    When it ends, ``on_end`` gets what Claude answered in it (``answer_text``; empty when it ended without a
    result) and how it ended.
    """

    def __init__(
        self, recorder: ClaudeRunRecorder, on_end: Callable[[str, ResidentTurn], Awaitable[None]],
    ) -> None:
        self._recorder = recorder
        self._on_end = on_end
        self._text: list[str] = []

    async def event(self, event: dict[str, Any]) -> None:
        await self._recorder.record(event)
        if event.get("type") != "assistant" or event.get("parent_tool_use_id") is not None:
            return  # a subagent's words are not Claude's own
        message = event.get("message")
        for block in message.get("content", []) if isinstance(message, dict) else []:
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                self._text.append(str(block["text"]))

    async def end(self, turn: ResidentTurn) -> None:
        result = turn.result_event
        text = answer_text(result, self._text) if result is not None else ""
        await self._recorder.finish(
            output_text=text or None, result_event=result, usage=turn.usage,
            error=None if result is not None else "Claude Code stopped before this turn of its own ended",
        )
        await self._on_end(text, turn)


# How often a running record's heartbeat (last_output_at) is written.
_HEARTBEAT_INTERVAL = 10.0
# How long closing a run's record may take, a second try after a database error included. A caller cancelled
# meanwhile (its run being stopped) does not stop the write; the limit keeps a stopping server from waiting on a
# database that does not answer.
CLOSE_TIMEOUT_SEC = 5.0
# How long the close waits before it tries the database again.
_CLOSE_RETRY_SEC = 0.5
# The record writes under way, held until each ends.
_closing: set[asyncio.Task[None]] = set()


def ended_by(exc: BaseException | None) -> RecordStatus:
    """How a run that ``exc`` ended ends: ``failed`` after an error, ``interrupted`` when it was cancelled (Looper
    stopped it: a kill, its task or the server stopping)."""
    from ..db.llm_records import RecordStatus

    return RecordStatus.FAILED if isinstance(exc, Exception) else RecordStatus.INTERRUPTED


def _clock() -> float:
    return time.monotonic()

# Fields of Claude's init event that list every tool, skill or server; kept as
# counts so a transcript stays readable.
_INIT_LIST_LIMIT = 2_000


def _is_thinking_progress(event: dict[str, Any]) -> bool:
    """Claude emits one of these about every second while it thinks."""
    return event.get("type") == "system" and event.get("subtype") == "thinking_tokens"


def _compact_event(event: dict[str, Any]) -> dict[str, Any]:
    if event.get("type") != "system" or event.get("subtype") != "init":
        return event
    compact: dict[str, Any] = {}
    for key, value in event.items():
        if isinstance(value, list) and len(json.dumps(value)) > _INIT_LIST_LIMIT:
            compact[key] = f"<{len(value)} items>"
        else:
            compact[key] = value
    return compact


class RecordNotResumable(Exception):
    """A detached run's record is missing or has already ended."""


class ClaudeRunRecorder:
    """Record one Claude CLI run in ``llm_records``.

    The record opens as ``running`` with the launch command, the system
    prompt Looper appended (its text, its sha256 and its layers' sources), the
    model and its source, the names of the environment variables Looper set
    (their values hashed) and the working directory, gets every stream-json event as it arrives
    (partial text deltas excepted: the full message follows), and closes with
    the outcome, the run's own cost and tokens, its context size at the end
    (the prompt of its last main-loop request) and the compactions it went
    through. Recording is observability: a database error is logged and never
    fails the run.

    Used with ``async with``, it opens the record and, however the block ends,
    closes a record the run left open (``end_left_open``). A record closes
    once, and a cancellation that arrives while it closes does not stop it.
    """

    def __init__(
        self,
        *,
        agent_id: str,
        task_id: str | None,
        command: list[str],
        cwd: str,
        input_text: str,
        session_id: str | None = None,
        step_id: str | None = None,
        pid: int | None = None,
        system_prompt: SystemPrompt | None = None,
        launch: Launch | None = None,
        autonomous: bool = False,
        whole_process: bool = False,
        pid_of: Callable[[], int | None] | None = None,
        keep: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        run_kind: str | None = None,
        parent_record_id: int | None = None,
        keep_output: bool = True,
        schedule_id: str | None = None,
        spend: RunSpend | None = None,
        choice_source: ChoiceSource | None = None,
    ) -> None:
        self._choice_source = choice_source
        self._agent_id = agent_id
        # What kind of run it is (None: what its agent id says) and the run that started it (``llm_records``).
        self._run_kind = run_kind
        self._parent_record_id = parent_record_id
        self._schedule_id = schedule_id
        # What the record keeps of each event: the event to store, or None for nothing (None: each one but usage
        # and partial deltas, whole); every event is still counted.
        self._keep = keep
        self._keep_output = keep_output  # False: the record never holds the run's output text
        self._autonomous = autonomous
        # A fresh whole process reports its own totals; a fork/resume also reports its inherited history.
        self._whole_process = whole_process
        self._result: dict[str, Any] | None = None  # that result, once it came
        self._launch = launch
        self._inherited_session = self._runtime().type == "claude-code" and (
            (launch is not None and launch.consult) or
            (whole_process and any(flag in command for flag in ("--resume", "--continue", "--fork-session"))))
        self._task_id = task_id or None
        self._command = command
        self._cwd = cwd
        self._input_text = input_text
        self._session_id = session_id
        self._step_id = step_id
        self._pid = pid
        self._pid_of = pid_of  # the pid of the process serving the run, while it runs (the dashboard lists it)
        self._live: LiveRun | None = None  # the run while the dashboard lists it (``live_runs``)
        self._system_prompt = system_prompt
        self._record_id: int | None = None
        self._closed = False
        self._detached = False
        self._resumed = False
        self._seq = 0
        # seq of the row holding the current thinking phase's progress, if it is the latest row
        self._thinking_seq: int | None = None
        self._model: str | None = None
        self._model_display: str | None = None
        self._model_reported: str | None = None
        self._models_reported: list[str] = []
        self._context_tokens: int | None = None  # the prompt of the run's latest main-loop request
        self._compactions: list[dict[str, Any]] = []
        self._request_observed = False
        self._streamed = Usage()  # the tokens of the run's model requests so far, from its usage events
        # What its stream said about how it may fail, and what its close classifies (``failures``).
        self._evidence = failures.Evidence()
        self._failure_basis: tuple[dict[str, Any] | None, str | None, failures.Failure | None] | None = None
        self._finished_status: str | None = None
        self._finished_outcome: str | None = None
        self._admission_reported = False
        self._admission_quota_reported = False
        self._admission_report_version = 0
        self._result_only_usage = False  # side requests whose full usage is absent from the request stream
        self._compacting = False  # an unresolved attempt may have made a hidden summary request
        self._started = _clock()
        self._last_heartbeat = float("-inf")
        # Called when a record write failed and was dropped; the owner marks the run's handle not clean.
        self.on_persist_failure: Callable[[], None] | None = None
        # What the run spent so far at its provider's prices, from its usage events, against its per-run cap;
        # None when its runtime's own figure is its cost.
        self._spend: RunSpend | None = None
        price = launch.price if launch is not None else None
        if self._inherited_session and price is None:
            from .runtimes.pricing import pricer

            price = pricer(launch.settings.resolved_model, catalog=launch.settings.pricing_catalog) \
                if launch is not None else pricer(self._provider())
        if price is not None:
            from .runtimes.pricing import RunSpend

            self._spend = RunSpend(price, launch.model if launch is not None else "",
                                   launch.max_budget_usd if launch is not None else None)
        if spend is not None:
            self._spend = spend
        # Worker processes can outlive their controller. Keep their reported bill on the same DB row,
        # independently of the final settlement and its per-run soft cap.
        self._checkpoint_spend: RunSpend | None = None
        self._checkpoint_result: tuple[Usage, Usage] | None = None
        self._checkpoint_runtime_cost = False
        if whole_process and launch is not None and launch.role in ("worker", "reviewer"):
            from .runtimes.pricing import RunSpend, pricer

            self._checkpoint_spend = RunSpend(
                launch.price or pricer(launch.settings.resolved_model, catalog=launch.settings.pricing_catalog),
                launch.model, None)

    @classmethod
    async def resume(
        cls, record_id: int, *, agent_id: str, task_id: str | None, command: list[str], cwd: str,
        step_id: str | None, launch: Launch, max_budget_usd: float | None,
    ) -> ClaudeRunRecorder:
        """Continue a running record; replay rebuilds usage without writing its events again."""
        from ..db import llm_records
        from .runtimes.pricing import RunSpend

        state = await llm_records.record_state(record_id)
        if state is None or state["status"] != llm_records.RecordStatus.RUNNING.value:
            raise RecordNotResumable(f"record {record_id} is not running")
        recorder = cls(agent_id=agent_id, task_id=task_id, command=command, cwd=cwd, input_text="",
                       step_id=step_id, launch=launch, whole_process=True)
        recorder._record_id = record_id
        recorder._seq = await llm_records.max_event_seq(record_id)
        recorder._started = _clock() - (datetime.now(timezone.utc) - state["created_at"]).total_seconds()
        if launch.price is not None:
            recorder._spend = RunSpend(launch.price, launch.model, max_budget_usd)
        recorder._resumed = True
        recorder._track(state["created_at"])
        return recorder

    @property
    def record_id(self) -> int | None:
        return self._record_id

    @property
    def task_id(self) -> str | None:
        return self._task_id

    def _given_instructions(self) -> list[dict[str, Any]]:
        given = self._system_prompt.project_instructions if self._system_prompt is not None else None
        if given is not None:
            return list(given)
        return self._launch.runtime.given_instructions(self._cwd, self._command)

    async def start(self) -> None:
        from ..db import llm_records
        from . import admission, cost_guard

        role = getattr(self._launch, "role", None)
        kind = self._run_kind or ("consult" if getattr(self._launch, "consult", False) else
                                 role.value if role is not None else llm_records.run_kind_of(self._agent_id))
        # Review reservations must persist before classification; recorder errors must not swallow this boundary.
        reservation = await cost_guard.before_run(launch=self._launch, run_kind=kind, task_id=self._task_id,
                                                  schedule_id=self._schedule_id,
                                                  **({'step_id': self._step_id} if self._step_id is not None and
                                                     cost_guard.current().config.mode is cost_guard.settings.Mode.ENFORCE else {}))
        if (reservation is not None and cost_guard.current().config.mode is cost_guard.settings.Mode.ENFORCE
                and reservation.currency is cost_guard.Currency.EQUIVALENT and self._launch is not None
                and any(scope.limit_usd is not None for scope in reservation.scopes)):
            from .runtimes import CostSource
            from .runtimes.pricing import RunSpend, pricer

            if self._spend is None:
                price = pricer(self._launch.settings.resolved_model, catalog=self._launch.settings.pricing_catalog)
                if price is not None:
                    self._spend = RunSpend(price, self._launch.model, reservation.usd,
                                           runtime_billed=self._launch.cost_source is CostSource.RUNTIME)
            elif self._spend.cap is None or self._spend.cap > reservation.usd:
                self._spend.cap = reservation.usd
        self._track(datetime.now(timezone.utc))
        try:
            from .mode_selection import record_launch

            with record_launch(self._launch, self._choice_source):
                self._record_id = await llm_records.start_record(
                    agent_id=self._agent_id,
                    task_id=self._task_id,
                    session_id=self._session_id,
                    input_text=self._input_text,
                    run_kind=self._run_kind,
                    parent_record_id=self._parent_record_id,
                    metadata={
                        "command": self._command,
                        **admission.record_metadata(),
                        # What Looper composed to append (project instructions it adds for a runtime are named below);
                        # Claude Code's own prompt is not included.
                        **(self._system_prompt.record() if self._system_prompt is not None else {}),
                        # The model asked for and where it came from; the variables' names, not their values.
                        **(await asyncio.to_thread(self._launch.record) if self._launch is not None else {}),
                        # The project's own instruction files this run is given, and how.
                        **({"project_instructions": self._given_instructions()} if self._launch is not None else {}),
                        "cwd": self._cwd,
                        # The task step a Worker or Reviewer ran, so its run stays tied to that step.
                        **({"step_id": self._step_id} if self._step_id else {}),
                        # The resident process that served this turn, for a long-lived agent.
                        **({"pid": self._pid} if self._pid is not None else {}),
                        # A turn Claude ran on its own, answering no user message (input_text says so too).
                        **({"autonomous": True} if self._autonomous else {}),
                        **(reservation.metadata() if reservation is not None else {}),
                    },
                )
            admission.bind_record(self._record_id)
            from .llmrec import LlmrecRoute
            from .llmrec.control import bind

            if self._launch is not None and isinstance(self._launch.llmrec, LlmrecRoute):
                bind(self._launch.llmrec.id, self._record_id)
            if reservation is not None:
                await cost_guard.bind(reservation, self._record_id)
        except Exception as exc:
            logger.warning("could not open llm record for %s", self._agent_id, exc_info=True)
            if self._record_id is not None:
                await self.end_left_open(exc)
            if reservation is not None:
                await cost_guard.abandon(reservation)
                if kind == "outbound_check":
                    raise RuntimeError("the review reservation could not be recorded") from None
        except BaseException as exc:
            if self._record_id is not None:
                try:
                    await asyncio.shield(self.end_left_open(exc))
                except BaseException:
                    pass
            if reservation is not None:
                try:
                    await asyncio.shield(cost_guard.abandon(reservation))
                except BaseException:
                    pass
            raise

    async def __aenter__(self) -> ClaudeRunRecorder:
        if not self._resumed:
            await self.start()
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        await self.end_left_open(exc)

    async def record(self, event: dict[str, Any]) -> None:
        self.account(event)
        if self._checkpoint_spend is not None and event.get("type") in ("usage", "result"):
            await self._checkpoint_usage()
        await self.persist(event)

    def account(self, event: dict[str, Any], *, replayed: bool = False) -> None:
        """What ``event`` tells the run (its usage, so its cap, its model and session), at once; ``persist`` writes
        it to the record, which may wait on the database. A ``replayed`` event (a resumed run's output read again)
        rebuilds the run's usage but is not new: its tokens are not counted in the run's TPM again."""
        self._evidence.observe(event)
        self._request_observed = self._request_observed or self._runtime().is_model_event(event)
        runtime = self._runtime()
        reported_model = runtime.reported_model(event)
        self._model_reported = reported_model or self._model_reported
        if (reported_model and runtime.type == "claude-code" and event.get("parent_tool_use_id") is None
                and reported_model not in self._models_reported):
            self._models_reported.append(reported_model)
        if event.get("type") == "system" and event.get("subtype") == "status":
            if event.get("status") == "compacting":
                self._compacting = True
            elif event.get("compact_result") in ("success", "failed"):
                # A failed attempt without a boundary made no hidden request; other usage gaps stay sticky.
                self._compacting = False
        if event.get("type") == "system" and (
            event.get("subtype") == "compact_boundary"
            or (event.get("subtype") == "status" and event.get("compact_result") == "success")
            or (event.get("subtype") == "task_started" and event.get("task_type") == "local_agent")
        ):
            self._result_only_usage = True
        if event.get("usage_complete") is False:
            self._result_only_usage = True
        if event.get("type") == "usage":  # internal: counted, not part of the transcript
            from .runtimes.pricing import event_usage

            found = event_usage(event)
            if found is not None and self._live is not None and not replayed:
                self._live.window.add(found[1])
            if self._spend is not None:
                self._spend.add(event)
            elif found is not None:
                self._streamed = self._streamed.plus(found[1])
            if self._checkpoint_spend is not None and found is not None and found[1] != Usage():
                # A partial bill prices reported requests even when the stream cannot cover the whole run.
                self._checkpoint_spend.add({**event, "usage_complete": True})
            return
        if event.get("type") == "stream_event":
            return
        if self._whole_process and event.get("type") == "result":
            self._result = event
            if (self._checkpoint_spend is not None and not self._inherited_session
                    and not event.get(SOFT_CAP) and not event.get(USER_STOP)):
                totals = run_usage(event, price=self._launch.price)
                self._checkpoint_result = totals, self._checkpoint_spend.usage
                self._checkpoint_runtime_cost = self._launch.price is None and totals.cost_usd is not None
        if event.get("type") == "system" and event.get("subtype") == "init":
            self._model = event.get("model") or self._model
            self._model_display = event.get("model_display") or self._model_display
            self._session_id = event.get("session_id") or self._session_id
        if self._live is not None:
            self._live.model = self._model_reported or self._model or self._live.model
        if (context := request_context(event)) is not None:
            self._context_tokens = context
        if (compacted := compaction(event)) is not None:
            self._compactions.append(compacted)

    async def persist(self, event: dict[str, Any]) -> None:
        """Write ``event``, once ``account`` has taken it, to the run's record.

        Every runtime's consumer writes run output here, so this is where it waits while the control plane cannot
        confirm its lock (``output_gate``): the consumer stops taking events, and nothing it read is dropped."""
        from . import limit_signals

        await output_gate.wait_open()
        if limit_signals.is_signal(event):
            await limit_signals.observe(event, self._provider().id, self._record_id)
        if event.get("type") == limit_signals.CODEX_EVENT:
            return
        await self._heartbeat()
        if self._record_id is None or event.get("type") in ("usage", "stream_event"):
            return
        if self._keep is not None and (event := self._keep(event)) is None:
            return
        from asyncpg import UniqueViolationError

        from ..db import llm_records

        compact = _compact_event(event)
        thinking = _is_thinking_progress(event)
        record_id, seq = self._record_id, self._seq
        try:
            if thinking and self._thinking_seq is not None and self._thinking_seq == seq:
                # One row per thinking phase: keep its latest token estimate.
                await output_gate.durable(lambda: llm_records.update_event(record_id, seq, compact))
                return
            self._seq = seq = seq + 1
            self._thinking_seq = seq if thinking else None
            # Retried with the same seq if the degraded state began while it was under way; a key conflict on
            # the retry means the first attempt committed before its connection was ended.
            await output_gate.durable(lambda: llm_records.append_events(record_id, [(seq, compact)]),
                                      stored_if=UniqueViolationError)
        except Exception:
            logger.warning("could not record event for %s", self._agent_id, exc_info=True)
            if self.on_persist_failure is not None:
                self.on_persist_failure()

    @property
    def cap_stop(self) -> CapStop | None:
        """Once the run is over its per-run cap at its provider's prices (Looper's soft cap): the result it ends
        with and what it spent. An observed-root budget also stops when its usage cannot be verified.
        None until then, and always for a run without a cap or priced by its runtime."""
        spend = self._spend
        if spend is None or spend.cap is None or not (spend.exceeded or spend.budget_unverifiable):
            return None
        result = soft_cap_result(spend.budget_cost_usd or 0, spend.cap)
        if spend.usage.cost_usd is None:
            result.update(usage_complete=False, root_usage_complete=spend.budget_verifiable,
                          cost_basis="observed", observed_cost_usd=spend.observed_cost_usd)
        if spend.budget_unverifiable:
            result["errors"] = ["Cannot verify the configured budget: " + (
                "price unknown for model(s): " + ", ".join(sorted(spend.unknown_models)) if spend.unknown_models
                else "root step usage is missing or unpriced")]
        return CapStop(result, spend.usage)

    def _track(self, started_at: datetime) -> None:
        """List the run as running now (``live_runs``), from ``started_at``: a run for one of the four roles or a
        consult."""
        launch = self._launch
        if self._live is not None or launch is None:
            return
        try:
            role = "consult" if launch.consult else launch.role.value if launch.role is not None else None
            if role is None:
                return
            self._live = LiveRun(
                agent_id=self._agent_id, role=role, task_id=self._task_id, step_id=self._step_id,
                runtime=launch.runtime.label, model=launch.model or None,
                streams_usage=launch.runtime.streams_usage, started_at=started_at,
                pid_of=self._pid_of if self._pid_of is not None else (lambda: self._pid) if self._pid is not None else None)
        except Exception:  # listing the run is observability too: it never fails the run
            logger.warning("could not list the run of %s as running", self._agent_id, exc_info=True)
            return
        live_runs.track(self._live)

    def track_pid(self, pid_of: Callable[[], int | None]) -> None:
        """Read the pid of the process serving the run from ``pid_of`` (an owner that has it only once the run
        resumed)."""
        self._pid_of = pid_of
        if self._live is not None:
            self._live.pid_of = pid_of

    def _untrack(self) -> None:
        if self._live is not None:
            live_runs.untrack(self._live)

    def _runtime(self) -> RuntimeAdapter:
        """The runtime the recorded run went through (Claude Code for a record without a launch)."""
        from .runtimes import CLAUDE_CODE

        return self._launch.runtime if self._launch is not None else CLAUDE_CODE

    def _provider(self) -> ProviderSpec:
        """The provider the recorded run's agent used (Claude Code's own login without a launch)."""
        from .profile_registry import BUILTIN_PROVIDER

        return self._launch.profile.provider if self._launch is not None else BUILTIN_PROVIDER

    async def _after_run(self) -> None:
        """Tell the operator what the run left wrong in its runtime's own state, as a warning in the log and an
        ``error`` row in the task's activity."""
        if self._launch is None:
            return
        try:
            warnings = await self._launch.runtime.after_run(self._launch, self._command)
        except Exception:
            logger.warning("could not check what the run of %s left behind", self._agent_id, exc_info=True)
            return
        from ..db import activity

        for warning in warnings:
            logger.warning("%s: %s", self._agent_id, warning)
            if self._task_id:
                try:
                    await activity.insert_activity(task_id=self._task_id, worker=self._agent_id, kind="error", category=activity.ActivityCategory.PROGRESS,
                                                   summary=f"Warning: {warning}"[:500])
                except Exception:
                    logger.warning("could not record the warning for %s", self._agent_id, exc_info=True)

    async def _heartbeat(self) -> None:
        """Any output, partial deltas included, shows the run is not stuck."""
        now = _clock()
        if self._record_id is None or now - self._last_heartbeat < _HEARTBEAT_INTERVAL:
            return
        self._last_heartbeat = now
        from ..db import llm_records

        record_id = self._record_id
        try:
            await output_gate.durable(lambda: llm_records.touch_record(record_id))
        except Exception:
            logger.warning("could not record heartbeat for %s", self._agent_id, exc_info=True)
            if self.on_persist_failure is not None:
                self.on_persist_failure()

    @property
    def _usage_so_far(self) -> Usage:
        """What the run's usage events added up to: its tokens, and their cost when Looper prices the run."""
        usage = self._spend.usage if self._spend is not None else self._streamed
        if self._inherited_session and (self._result_only_usage or self._compacting):
            # The stream is only a lower bound; the result includes inherited spend, so neither is a bill.
            return replace(usage, cost_usd=None)
        return usage

    def _interrupted_bill(self) -> RunCost:
        """The last reported totals plus requests since them, using the existing frozen price scope."""
        from .runtimes import CostSource, RunCost

        assert self._checkpoint_spend is not None
        usage = self._checkpoint_spend.usage
        if self._checkpoint_result is not None:
            totals, baseline = self._checkpoint_result
            usage = totals.filled_from(baseline).plus(usage.since(baseline))
        return RunCost(usage, CostSource.RUNTIME if self._checkpoint_runtime_cost else CostSource.PROVIDER_PRICE)

    async def _checkpoint_usage(self) -> None:
        from ..db import llm_records

        if self._record_id is None or self._closed:
            return
        bill = self._interrupted_bill()
        if bill.usage == Usage():
            return
        record_id = self._record_id
        try:
            await output_gate.durable(lambda: llm_records.checkpoint_usage(record_id, bill.usage, bill.source.value))
        except Exception:
            logger.warning("could not checkpoint llm usage for %s", self._agent_id, exc_info=True)

    async def finish(
        self,
        *,
        output_text: str | None,
        result_event: dict[str, Any] | None,
        error: str | None = None,
        usage: Usage | None = None,
        outcome: str | None = None,
        status: RecordStatus | None = None,
        failure: failures.Failure | None = None,
    ) -> None:
        """Close with the run's own ``usage``, or its result totals for a fresh process.
        A whole process inheriting a Claude session uses only its streamed request usage, leaving cost unknown
        when side requests make that stream incomplete.
        ``outcome`` is how a Worker's report or a Reviewer's verdict read (``worker.RunOutcome``); ``status``,
        when given, replaces the one its result gives (``ended_by``, for a run that was stopped). The tool calls
        the runtime refused (``RuntimeAdapter.permission_denials``) are kept as ``permission_denials``. ``failure`` is
        why it failed when Looper itself knows (it could not start, it timed out); with failure typing on, a failed
        run's close records its class (``failures.classify``).

        Claude reports the running totals of its session, so a run that is
        one turn of a longer-lived session passes its own share
        (``ResidentClaude.turn_usage``). What the run left wrong in its
        runtime's own state (``RuntimeAdapter.after_run``: a forked Codex
        login) goes to the server log and the task's activity first.
        """
        from ..db.llm_records import RecordStatus

        if self._detached:
            return
        await self._after_run()
        self._failure_basis = result_event, outcome, failure
        result = result_event or {}
        succeeded = error is None and result.get("subtype") == "success" and not result.get("is_error")
        if self._inherited_session:
            # Never fill missing fields from a result that includes another run's history.
            usage = self._usage_so_far
        elif usage is None:
            usage = run_usage(result_event, price=self._launch.price if self._launch is not None else None)
        if result_event is None or result.get(SOFT_CAP) or result.get(USER_STOP):
            # No result reported the run's spend: what its usage events add up to is what is known.
            usage = usage.filled_from(self._usage_so_far)
        if result.get("usage_complete") is False:
            usage = replace(usage, cost_usd=None)
        notes: dict[str, Any] = {}
        if denials := self._runtime().permission_denials(result_event):
            notes["permission_denials"] = denials
        notes.update(self._runtime().result_notes(result_event))
        if isinstance(reset := result.get("cost_reset"), dict):
            notes["cost_reset"] = reset  # set by ResidentClaude.turn_usage: the turn's usage is not the reported total
        await self._close(
            status or (RecordStatus.COMPLETED if succeeded else RecordStatus.FAILED),
            output_text=output_text, session_id=result.get("session_id"), usage=usage,
            error=error or (None if succeeded else f"Claude run ended: {result.get('subtype') or 'no result'}"),
            outcome=outcome, metadata=notes,
        )

    def failure_signal(self) -> failures.Failure:
        """Classify the observed run without waiting for recording or reading settings.

        A quota probe must retain its message even when the record's bounded
        close times out. Callers choose whether this signal controls a run;
        failure typing still independently controls what the record stores.
        """
        result, outcome, given = self._failure_basis or (self._result, None, None)
        return failures.classify(self._runtime(), result, self._evidence, outcome=outcome, given=given)

    def network_unavailable(self) -> bool:
        """Structured model-transport evidence, independently of failure typing."""
        result, _, given = self._failure_basis or (self._result, None, None)
        return failures.network_unavailable(self._runtime(), result, self._evidence, given=given)

    def network_endpoint(self) -> dict | None:
        from .network_pause import endpoint
        return endpoint(self._launch) if self._launch is not None else None

    def execution_signal(self) -> dict[str, Any] | None:
        """The finished execution's typed facts; callers must first check act mode.

        This reads the same evidence as recording, without a record readback or a
        second admission report. Detached and interrupted runs have no result.
        """
        if self._detached or self._finished_status in (None, "interrupted"):
            return None
        outcome = self._finished_outcome or "run_failed"
        failed = self._finished_status == "failed" or outcome in failures.REPORT_OUTCOMES
        found = self.failure_signal() if failed else None
        return {"record_id": self.record_id,
                "provider_id": self._launch.profile.provider.id if self._launch is not None else None,
                "outcome": outcome,
                "failure": ({"class": found.cls.value, "cause": found.cause.value,
                             **found.metadata()} if found is not None else None)}

    async def report_admission(self, found: failures.Failure | None, *, interrupted: bool = False) -> None:
        """Apply one run's signal once, allowing a probe's quota evidence to upgrade an untyped result.

        A timed-out writer can finish after its caller already protected the
        message and an operator cleared the account. It must not freeze it again.
        """
        from . import admission

        if not admission.enabled():
            return
        quota = found is not None and found.cls is failures.FailureClass.QUOTA
        if self._admission_reported and (not quota or self._admission_quota_reported):
            return
        previous = self._admission_reported, self._admission_quota_reported
        self._admission_reported = True
        self._admission_quota_reported |= quota
        self._admission_report_version += 1
        version = self._admission_report_version
        try:
            pool_account = getattr(self._launch, "pool_account", None)
            if pool_account is not None:
                await admission.recorded(
                    self._provider().id,
                    self._agent_id,
                    self._record_id,
                    found,
                    interrupted=interrupted,
                    pool_account=pool_account,
                )
            else:
                await admission.recorded(
                    self._provider().id,
                    self._agent_id,
                    self._record_id,
                    found,
                    interrupted=interrupted,
                )
        except BaseException:
            if self._admission_report_version == version:
                self._admission_reported, self._admission_quota_reported = previous
            raise

    async def annotate(self, metadata: dict[str, Any]) -> None:
        """Add ``metadata``'s keys to the run's record once it ended; a database error is logged and never fails
        the run."""
        if self._record_id is None or not metadata:
            return
        from ..db import llm_records

        try:
            await llm_records.add_metadata(self._record_id, metadata)
        except Exception:
            logger.warning("could not annotate llm record for %s", self._agent_id, exc_info=True)

    def detach(self) -> None:
        """Leave the running record for the next control plane to resume."""
        self._detached = self._closed = True
        self._untrack()

    async def end_left_open(self, exc: BaseException | None = None, *, output_text: str | None = None) -> None:
        """Close the record if the run left it open, ended as ``ended_by(exc)`` says, with what the run's usage
        events added up to, or, for a fresh whole process whose result came, what that result reports; nothing for a
        record closed already. ``output_text`` retains what the owner handled before being interrupted."""
        if self._detached:
            return
        ended = "the run had ended with its result; " if self._result is not None else ""
        if isinstance(exc, Exception):
            why = f"{ended}Looper stopped following the run after an error: {type(exc).__name__}: {exc}"
        elif ended:
            why = f"{ended}Looper was stopped while it handled the result"
        elif exc is not None:
            why = "the run was stopped before it ended: it was killed, or its task or the server stopped"
        else:
            why = "the run ended without its outcome recorded"
        usage = self._usage_so_far
        if self._result is not None and not self._inherited_session:
            usage = run_usage(self._result, price=self._launch.price if self._launch is not None else None) \
                .filled_from(usage)
        await self._close(ended_by(exc), output_text=output_text, session_id=(self._result or {}).get("session_id"),
                          usage=usage, error=why)

    async def _close(self, status: RecordStatus, *, output_text: str | None, session_id: str | None, usage: Usage,
                     error: str | None, outcome: str | None = None, metadata: dict[str, Any] | None = None) -> None:
        """Write the record's end once, with ``usage`` priced as the run's runtime prices it, and ``metadata``'s keys
        added to the record's when there are any.

        The write goes on when the caller is cancelled meanwhile (its run being
        stopped). Waiting is bounded by ``CLOSE_TIMEOUT_SEC`` even if the database
        ignores cancellation; a failed write is logged.
        """
        if self._finished_status is None:
            self._finished_status, self._finished_outcome = status.value, outcome
        self._untrack()
        if self._record_id is None or self._closed:
            return
        self._closed = True
        from ..db.llm_records import RecordStatus

        # A run that failed, or whose own report says its step failed, gets a failure class; one Looper stopped
        # does not.
        settlement = self._failure_basis or (self._result, outcome, None)
        basis = settlement if status is RecordStatus.FAILED or outcome in failures.REPORT_OUTCOMES else None
        if not self._keep_output:
            output_text = None
        from .llmrec.control import release

        release(self._record_id, end_route=self._whole_process)
        if self._whole_process and self._launch is not None:
            from . import credential_broker

            await credential_broker.release_broker_route(self._launch, reason="run_finished")
        try:
            cost = (self._interrupted_bill() if status is RecordStatus.INTERRUPTED and self._checkpoint_spend is not None
                    else self._runtime().cost(usage, self._provider()))
            if self._inherited_session:
                from .runtimes import CostSource

                cost = replace(cost, source=CostSource.PROVIDER_PRICE)
            usage = cost.usage
            has_call_evidence = (self._request_observed or usage.cost_usd is not None
                                 or any(usage.to_dict().values()))
            if self._spend is not None and self._spend.unknown_models:
                from .runtimes import CostSource

                # Catalog estimates cannot replace a runtime's own reported bill.
                metadata = {"catalog_cost_status": CostStatus.UNKNOWN.value,
                            "catalog_unknown_price_models": sorted(self._spend.unknown_models), **(metadata or {})}
                if cost.source is not CostSource.RUNTIME:
                    usage = replace(usage, cost_usd=None)
            if usage.cost_status is CostStatus.UNKNOWN and (usage != Usage() or self._request_observed):
                metadata = {"cost_status": usage.cost_status.value, **(metadata or {})}
                if self._spend is not None and self._spend.unknown_models:
                    metadata["unknown_price_models"] = sorted(self._spend.unknown_models)
            if self._model_reported:
                metadata = {"model_reported": self._model_reported, **(metadata or {})}
            if self._models_reported:
                # Copy so a later reader cannot append to the recorder's own list.
                metadata = {**(metadata or {}), "models_reported": list(self._models_reported)}
            if self._model_display:
                metadata = {"model_display": self._model_display, **(metadata or {})}
            launch_model = self._launch.model if self._launch is not None else None
            if self._model and launch_model and self._model != launch_model:
                from .runtimes.pricing import account_aliases, base_model

                resolved = account_aliases(self._provider()).get(base_model(launch_model))
                if resolved is None or base_model(self._model) != base_model(resolved):
                    logger.info("%s: runtime init model %r differs from launch model %r for record %s",
                                self._agent_id, self._model, launch_model, self._record_id)
            fields = {
                "status": status.value,
                "output_text": output_text,
                "session_id": session_id or self._session_id,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
                "cache_creation_tokens": usage.cache_creation_tokens,
                "cost_usd": usage.cost_usd,
                "cost_source": cost.source.value,
                "context_tokens": self._context_tokens,
                "compactions": self._compactions,
                "duration_ms": int((_clock() - self._started) * 1000),
                "model": self._model or self._model_reported or (launch_model if has_call_evidence else None),
                "error": error,
                "outcome": outcome,
                **({"metadata": metadata} if metadata else {}),
            }
            write = asyncio.ensure_future(asyncio.wait_for(self._write_end(fields, basis), CLOSE_TIMEOUT_SEC))
        except Exception:  # recording never fails the run; the next start ends the record
            logger.warning("could not close llm record for %s", self._agent_id, exc_info=True)
            return
        _closing.add(write)
        write.add_done_callback(self._closed_write)
        # wait_for can outlive its timeout when the database suppresses cancellation.
        done, _ = await asyncio.wait({write}, timeout=CLOSE_TIMEOUT_SEC)
        if not done:
            logger.warning("timed out closing llm record for %s", self._agent_id)

    async def _write_end(self, fields: dict[str, Any],
                         basis: tuple[dict[str, Any] | None, str | None, failures.Failure | None] | None = None) -> None:
        """``finish_record``, tried once more after a database error; a failed run's ``basis`` (its result, outcome
        and what Looper knows) gives the failure class to record with it, while failure typing is on."""
        from ..db import llm_records
        from .llmrec import LlmrecRoute, RouteKind
        from .llmrec.control import controller

        found = None
        if basis is not None:
            result_event, outcome, given = basis
            found = await failures.recorded(self._runtime(), result_event, self._evidence, outcome=outcome, given=given)
            if found is not None:
                fields.update(failure_class=found.cls.value, failure_cause=found.cause.value,
                              metadata={**(fields.get("metadata") or {}), "failure": found.metadata()})

        await self.report_admission(found, interrupted=fields.get("status") == "interrupted")

        route = self._launch.llmrec if self._launch is not None else None
        owner = controller()
        if isinstance(route, LlmrecRoute) and route.kind == RouteKind.TRANSLATE and owner is not None:
            if await owner.cache_reported(route.id, self._record_id) is False:
                # Claude Code synthesizes zero cache counts even when upstream omitted them.
                fields.update(cache_read_tokens=None, cache_creation_tokens=None)

        from . import cost_guard

        try:
            try:
                await llm_records.finish_record(self._record_id, **fields)
            except Exception:
                logger.warning("could not close llm record for %s; trying again", self._agent_id, exc_info=True)
                await asyncio.sleep(_CLOSE_RETRY_SEC)
                await llm_records.finish_record(self._record_id, **fields)
        except (Exception, asyncio.CancelledError):
            cost_guard.defer_finish(self._record_id, fields)
            raise

        from .runtimes import AuthKind
        from .run_usage import Usage

        settled_usage = Usage(input_tokens=fields.get("input_tokens"), output_tokens=fields.get("output_tokens"),
                              cache_read_tokens=fields.get("cache_read_tokens"),
                              cache_creation_tokens=fields.get("cache_creation_tokens"))
        await cost_guard.finish(self._record_id, cost_usd=fields.get("cost_usd"),
                                cost_source=fields.get("cost_source"),
                                model=self._model_reported or fields.get("model"),
                                unknown_models=(fields.get("metadata") or {}).get("unknown_price_models", ()),
                                usage=settled_usage,
                                price=self._launch.price if self._launch is not None else None,
                                subscription=self._provider().auth is AuthKind.OAUTH)

    def _closed_write(self, write: asyncio.Task[None]) -> None:
        _closing.discard(write)
        if not write.cancelled() and (problem := write.exception()) is not None:
            logger.warning("could not close llm record for %s", self._agent_id, exc_info=problem)
