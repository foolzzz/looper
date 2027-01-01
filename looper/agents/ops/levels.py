"""Where each Looper tool's calls reach (the outbound-review RFC, section 4.2): an ``ActionLevel`` per tool, or a
function of the call's arguments and turn where they decide it. A read action (``Tool.read_actions``) is always
``inside``.

The levels are declared here, by each tool's exact name, and not on ``Tool``: the upgrade probe reads ``Tool``'s
declaration and the room's and vault's tool constructors by their exact shape (``looper/_component_probe.py``), so
neither can take a field. Every tool of every agent has an entry (``tests/test_tool_levels.py``): a new tool does not
pass the tests until it declares one, and a tool with none is ``unknown`` here.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from ..action_levels import ActionLevel, schedule_level, schedule_reach
from . import Tool, Turn

LevelOf = Callable[[Mapping[str, Any], Turn], Awaitable[ActionLevel]]

INSIDE, OPERATOR, ORIGIN, MACHINE = ActionLevel.INSIDE, ActionLevel.OPERATOR, ActionLevel.ORIGIN, ActionLevel.MACHINE
EXTERNAL = ActionLevel.EXTERNAL


async def _projects(arguments: Mapping[str, Any], turn: Turn) -> ActionLevel:
    # move renames the project's directory on this machine and leaves a link at the old place
    return MACHINE if arguments.get("action") == "move" else INSIDE


async def _settings(arguments: Mapping[str, Any], turn: Turn) -> ActionLevel:
    # the local gateway listens on this machine; the knowledge vault is a directory of the operator's, or an obs-srv
    # service: one that is not on this machine makes the notes leave it
    from .. import vault_obs_srv

    action = arguments.get("action")
    if action == "knowledge_vault":
        body = arguments.get("knowledge_vault")
        if isinstance(body, Mapping) and body.get("backend") == "obs-srv" and not vault_obs_srv.is_loopback_url(
                body.get("obs_srv_url") if isinstance(body.get("obs_srv_url"), str) else None):
            return EXTERNAL
        return MACHINE
    return MACHINE if action == "gateway" else INSIDE


async def _vault_write(arguments: Mapping[str, Any], turn: Turn) -> ActionLevel:
    """A note written into a directory of this machine is ``machine``; into an obs-srv service that is not on this
    machine it leaves it (``external``). A vault setting that cannot be read is ``unknown``: it is reviewed."""
    from .. import vault, vault_obs_srv

    try:
        config = await vault.active()
    except Exception:
        return ActionLevel.UNKNOWN
    if config is not None and config.backend == vault.OBS_SRV and not vault_obs_srv.is_loopback_url(config.obs_url):
        return EXTERNAL
    return MACHINE


async def _schedules(arguments: Mapping[str, Any], turn: Turn) -> ActionLevel:
    """Where a schedule reaches (``action_levels.schedule_level``): a new one by its fields; enabling or running one
    by what it has stored, changing one by that with the change; one Looper cannot find is ``unknown``."""
    from .schedules import _schedule

    action = arguments.get("action")
    fields = arguments.get("fields") if isinstance(arguments.get("fields"), Mapping) else {}
    if action in ("update", "enable", "run"):
        try:
            row = await _schedule(arguments)
        except Exception:
            return ActionLevel.UNKNOWN
        fields = {**schedule_reach(row), **(fields if action == "update" else {})}
    elif action != "create":
        return INSIDE  # disable, delete, reset_planner_session
    return await schedule_level(fields, channel=turn.channel, chat=turn.chat, sender=turn.sender, group=turn.group)


async def _gates(arguments: Mapping[str, Any], turn: Turn) -> ActionLevel:
    # a reply or an end goes into the gate's discussion, which its courier posts to the task's chat
    return ORIGIN if arguments.get("action") in ("reply", "end") else INSIDE


TOOL_LEVELS: Mapping[str, ActionLevel | LevelOf] = {
    # A task Manager reads its own task or versions its requirement inside Looper.
    "task_status": INSIDE, "task_requirement_set": INSIDE,
    # The Manager's (and an API client's)
    # Chat task operations stay inside Looper; task agents are reviewed where they run.
    "looper_chat_tasks": INSIDE, "looper_chat_task_create": INSIDE,
    "looper_chat_task_control": INSIDE, "looper_chat_task_instruct": INSIDE,
    "looper_overview": INSIDE, "looper_tasks": INSIDE, "looper_costs": INSIDE,
    "looper_config_export": INSIDE,  # written under the runtime root
    "looper_task_create": INSIDE,  # its task's agents' own calls are reviewed where they run
    "looper_task_control": INSIDE, "looper_task_instruct": INSIDE, "looper_task_update": INSIDE,
    "looper_concurrency": INSIDE,
    "looper_task_hold": INSIDE,  # changes only the task engine state; operator identity is checked separately
    "looper_task_gate_reply": ORIGIN,  # the Planner's answer goes back to the chat the task came from
    "looper_projects": _projects,
    "looper_agent_profiles": INSIDE, "looper_models": INSIDE,
    "looper_providers": MACHINE,  # where the account's runs send the model's traffic
    "looper_catalog": MACHINE,  # an MCP server is a command on this machine
    "looper_settings": _settings,
    "looper_schedules": _schedules,
    # Runs the call the user confirmed, which was reviewed when it asked (RFC D7): not again.
    "looper_confirm": INSIDE,
    "looper_ledger_add": INSIDE, "looper_ledger_update": INSIDE,
    "looper_skill_propose": INSIDE,  # stores only a proposal row in Looper's own database
    "looper_memory_propose": INSIDE,  # stores only a seed row in Looper's own database
    "looper_bot_memory_read": INSIDE,  # reads this Bot's operational memory ledger
    "looper_bot_memory_write": MACHINE,  # updates this Bot's operational memory and local Markdown mirror
    "looper_leads_search": INSIDE,  # reads message leads stored by Looper, including full-text search
    "looper_intents_recognize": OPERATOR,
    # A row in Looper's own reminder table (or an intent's own state); no source changes, nothing leaves Looper.
    "looper_attention_ack": INSIDE, "looper_attention_undo": INSIDE,
    "looper_attention_list": INSIDE,  # reads Looper's own needs-you summary; no text other people wrote
    "looper_delegate": INSIDE,  # typed peer Digital Employee handoff inside Looper
    "looper_route_session": INSIDE,  # session-level Bot routing & bounded handoff inside Looper
    "looper_session_consult": INSIDE,  # cross-Bot consult request inside Looper
    # Async Bot Mail & peer directory tools stay inside Looper.
    "looper_bot_list": INSIDE,
    "looper_bot_mail_send": INSIDE,
    "looper_bot_mail_reply": INSIDE,
    "looper_bot_work_item_read": INSIDE,
    # Multi-Bot Group Room tools stay inside Looper.
    "looper_bot_room_post": INSIDE,
    "looper_bot_room_read": INSIDE,
    "looper_bot_room_members": INSIDE,
    # Duplex live worker coordination and completion stay inside Looper.
    "looper_worker_start": INSIDE, "looper_worker_send": INSIDE, "looper_worker_list": INSIDE,
    "looper_worker_read": INSIDE, "looper_worker_stop": INSIDE, "looper_task_finish": INSIDE,
    "looper_specialist_list": INSIDE,
    "looper_worker_done": INSIDE,
    "looper_session_search": INSIDE,  # reads earlier conversations stored by Looper
    "looper_reminder_list": INSIDE,
    # Reminder writes affect delivery only to the operator's own direct chat.
    "looper_reminder_create": OPERATOR, "looper_reminder_cancel": OPERATOR,
    # An API client's own
    "looper_task_pipeline": INSIDE,
    "looper_gates": _gates,
    # A task's Planner's
    "looper_task_profiles": INSIDE, "looper_task_roles": INSIDE, "looper_task_profile_set": INSIDE,
    "looper_task_advisor_init": INSIDE,
    "looper_task_role_set": INSIDE,
    "looper_task_concurrency": ORIGIN,  # a fixed notice goes to the chat the task came from
    # A step's run's room, inside its task
    "looper_room_roster": INSIDE, "looper_room_post": INSIDE, "looper_room_inbox": INSIDE,
    "looper_room_read": INSIDE, "looper_room_watch": INSIDE,
    # Bounded read-only children and their results stay within this task.
    "looper_agent_spawn": INSIDE, "looper_agent_wait": INSIDE, "looper_agent_cancel": INSIDE,
    # The knowledge vault: reading, or writing and committing the operator's notes (never pushed); a write to an
    # obs-srv service that is not on this machine leaves it. A read sends only its query and stays inside.
    "looper_vault_search": INSIDE, "looper_vault_read": INSIDE, "looper_vault_write": _vault_write,
    # Secret-redacted read-only LLM trace self-debug tools stay inside Looper.
    "looper_trace_search": INSIDE, "looper_trace_get_request": INSIDE, "looper_trace_diff_turns": INSIDE,
}


async def level_of(tool: Tool, arguments: Mapping[str, Any], turn: Turn) -> ActionLevel:
    """Where this call of ``tool`` reaches: ``inside`` for a read action, else its declared level; ``unknown`` for
    a tool that declares none."""
    if arguments.get("action") in tool.read_actions:
        return INSIDE
    declared = TOOL_LEVELS.get(tool.name)
    if declared is None:
        from . import optional_capabilities

        if optional_capabilities.is_browser_tool(tool.name):
            return await optional_capabilities.browser_tool_level_async(tool.name, arguments)
        if optional_capabilities.is_desktop_tool(tool.name):
            return optional_capabilities.desktop_tool_level(tool.name, arguments)
        return ActionLevel.UNKNOWN
    return declared if isinstance(declared, ActionLevel) else await declared(arguments, turn)
